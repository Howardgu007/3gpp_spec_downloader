import asyncio
import contextlib
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from spec_rag.index import index_path, open_index, search_version
from spec_rag.mcp_server import TOOL_NAME, create_app, create_server


PORT = 8765
URL = f"http://127.0.0.1:{PORT}/mcp"
SPEC = "23.502"
OLD = "17.15.0"
NEW = "17.16.0"
A = "a" * 64
B = "b" * 64
CLAUSE = "4.2.2.2.2"
FIXED = {"mode": "version", "version": OLD}
ACTIVE = {"mode": "active", "release": 17}


def seed_version(conn, version, marker, digest):
    file_name = {"17.15.0": "23502-hf0", "17.16.0": "23502-hg0"}[version]
    source = f"https://www.3gpp.org/ftp/Specs/archive/23_series/23.502/{file_name}.zip"
    conn.execute("INSERT INTO clauses VALUES (?,?,?,?,?,?,?,?,?)", (
        "General Registration", "Registration Request " + marker, CLAUSE, SPEC, 17, version,
        source, file_name + ".docx", digest,
    ))
    conn.execute("INSERT INTO approved_versions VALUES (?,?,?,?,?,?)", (SPEC, 17, version, digest, "fixture", 1))


@contextlib.asynccontextmanager
async def connect(root):
    app = create_app(root, port=PORT)
    async with app.router.lifespan_context(app), httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), timeout=4.0, trust_env=False,
    ) as http:
        async with Client(streamable_http_client(URL, http_client=http), mode="2026-07-28",
                          read_timeout_seconds=4.0) as client:
            yield client, http


class McpAcceptanceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        with contextlib.closing(open_index(self.root)) as writer, writer:
            seed_version(writer, OLD, "Alpha", A)
            writer.execute("INSERT INTO active_versions VALUES (?,?,?)", (SPEC, 17, OLD))

    async def call(self, client, scope=FIXED, query=CLAUSE, **options):
        params = {"spec_id": SPEC, "scope": scope, "query": query}
        params.update(options)
        return await client.call_tool(TOOL_NAME, params)

    def assert_error(self, result, code):
        self.assertTrue(result.is_error)
        self.assertIsNone(result.structured_content)
        self.assertTrue(any(code in getattr(block, "text", "") for block in result.content), result.content)

    def assert_hit(self, result, version, digest, marker):
        self.assertFalse(result.is_error, result.content)
        data = result.structured_content
        self.assertEqual((data["schema_version"], data["spec_id"], data["release"], data["resolved_version"]),
                         (1, SPEC, 17, version))
        self.assertEqual(len(data["hits"]), 1)
        hit = data["hits"][0]
        self.assertEqual((hit["spec_id"], hit["release"], hit["version"], hit["clause"], hit["document_sha256"]),
                         (SPEC, 17, version, CLAUSE, digest))
        self.assertIn(marker, hit["excerpt"])
        return hit

    async def test_discover_and_compare_pinned_results_with_cli(self):
        async with connect(self.root) as (client, _):
            self.assertEqual(client.protocol_version, "2026-07-28")
            tool, = (await client.list_tools()).tools
            self.assertEqual(tool.name, TOOL_NAME)
            self.assertTrue(tool.annotations.read_only_hint)
            self.assertIn("oneOf", tool.input_schema["properties"]["scope"])
            self.assertIn("hits", tool.output_schema["properties"])
            actual = self.assert_hit(await self.call(client, limit=1), OLD, A, "Alpha")
            self.assertEqual(actual, search_version(self.root, SPEC, OLD, CLAUSE, 1)[0])

    async def test_active_keyword_empty_results_and_unknown_versions(self):
        async with connect(self.root) as (client, _):
            self.assert_hit(await self.call(client, ACTIVE, "general registration"), OLD, A, "Alpha")
            empty = await self.call(client, query="zz3gppunmatchableevidence999")
            self.assertFalse(empty.is_error)
            self.assertEqual(empty.structured_content["hits"], [])
            self.assertEqual(empty.structured_content["resolved_version"], OLD)
            self.assert_error(await self.call(client, {"mode": "version", "version": NEW}), "VERSION_NOT_INDEXED")
            self.assert_error(await self.call(client, {"mode": "active", "release": 18}), "NO_ACTIVE_VERSION")

    async def test_reject_invalid_parameters_without_writing(self):
        initial = index_path(self.root).read_bytes()
        async with connect(self.root) as (client, _):
            for params in ({"scope": {"mode": "version", "version": OLD, "release": 17}},
                           {"scope": {"mode": "active"}}, {"scope": {}}, {"scope": {"mode": "active", "release": True}},
                           {"spec_id": "../23.502"}, {"limit": 51}, {"limit": True}, {"query": "x" * 513}):
                with self.subTest(params=params):
                    self.assertTrue((await self.call(client, **params)).is_error)
            self.assert_error(await self.call(client, query=" \n "), "INVALID_ARGUMENT")
            self.assert_error(await self.call(client, query=" ".join(map(str, range(33)))), "INVALID_ARGUMENT")
        self.assertEqual(index_path(self.root).read_bytes(), initial)
        self.assertFalse((self.root / "data" / "manifests").exists())

    async def test_unavailable_databases_and_invalid_origin(self):
        for name in ("missing", "corrupt", "empty"):
            with self.subTest(name=name):
                root = self.root / name
                if name != "missing":
                    database = index_path(root)
                    database.parent.mkdir(parents=True)
                    database.write_bytes(b"invalid database" if name == "corrupt" else b"")
                async with connect(root) as (client, http):
                    self.assert_error(await self.call(client), "INDEX_UNAVAILABLE")
                    self.assert_error(await self.call(client, ACTIVE), "INDEX_UNAVAILABLE")
                    denied = await http.post(URL, headers={"Origin": "http://untrusted.invalid"}, json={})
                    self.assertEqual(denied.status_code, 403)
                if name == "missing":
                    self.assertFalse(root.exists())

    async def test_version_switch_keeps_reads_consistent_and_history_searchable(self):
        async with connect(self.root) as (client, _):
            with contextlib.closing(open_index(self.root)) as writer, writer:
                writer.execute("BEGIN IMMEDIATE")
                seed_version(writer, NEW, "Beta", B)
                writer.execute("UPDATE active_versions SET version=?", (NEW,))
                reads = await asyncio.gather(*(self.call(client, ACTIVE) for _ in range(3)))
                for response in reads:
                    self.assert_hit(response, OLD, A, "Alpha")
            self.assert_hit(await self.call(client, ACTIVE), NEW, B, "Beta")
            self.assert_hit(await self.call(client), OLD, A, "Alpha")

    async def test_lock_fails_promptly_and_retry_works_after_restart(self):
        with contextlib.closing(sqlite3.connect(index_path(self.root))) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            async with connect(self.root) as (client, _):
                started = monotonic()
                self.assert_error(await self.call(client), "TEMPORARILY_UNAVAILABLE")
                self.assertLess(monotonic() - started, 2.0)
            writer.rollback()
        async with connect(self.root) as (client, _):
            self.assert_hit(await self.call(client), OLD, A, "Alpha")

    async def test_rate_limit_returns_a_retryable_tool_error(self):
        async with Client(create_server(self.root, burst=1, rate_per_minute=1)) as client:
            self.assert_hit(await self.call(client), OLD, A, "Alpha")
            self.assert_error(await self.call(client), "TEMPORARILY_UNAVAILABLE")
