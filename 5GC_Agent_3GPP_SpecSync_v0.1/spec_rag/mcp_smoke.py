"""Verify an independent MCP connection against the TC-18 official sample."""

import argparse
import asyncio
import json
from pathlib import Path

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client


TOOL = "search_3gpp_clauses"
PROTOCOL = "2026-07-28"
BASELINE = Path(__file__).resolve().parents[1] / "docs" / "benchmarks" / "3gpp_smoke_manifest.json"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


async def validate(client: Client, baseline: dict) -> dict:
    spec = baseline["spec_id"]
    version = baseline["version"]
    release = baseline["release"]
    clause = "4.2.2.2.2"
    fixed = {"mode": "version", "version": version}
    target = {"mode": "active", "release": release}

    async def call(scope, query, limit=5):
        return await client.call_tool(TOOL, {"spec_id": spec, "scope": scope, "query": query, "limit": limit})

    async def search(scope, query, limit=5):
        response = await call(scope, query, limit)
        require(not response.is_error, f"Tool error for {scope}: {response.content}")
        data = response.structured_content
        require(data is not None and data["schema_version"] == 1, "Missing structured content v1")
        require((data["spec_id"], data["release"], data["resolved_version"]) == (spec, release, version),
                "The server returned a version different from the smoke baseline")
        for hit in data["hits"]:
            require((hit["spec_id"], hit["release"], hit["version"]) == (spec, release, version),
                    "Hit crosses a specification/version boundary")
            require(hit["source_url"] == baseline["source_url"], "Hit URL differs from the official sample")
            require(any((hit["document"], hit["document_sha256"]) == (doc["path"], doc["sha256"])
                        for doc in baseline["files"]), "Hit document digest differs from the official sample")
            require(bool(hit["excerpt"].strip()), "Hit lacks an excerpt")
        return data

    tools = (await client.list_tools()).tools
    require([tool.name for tool in tools] == [TOOL], "Missing or unexpected MCP tools")
    tool = tools[0]
    require(tool.annotations is not None and tool.annotations.read_only_hint is True, "Missing read-only hint")
    require(set(tool.input_schema["required"]) == {"spec_id", "scope", "query"}, "Input schema differs")
    require(tool.output_schema is not None and "resolved_version" in tool.output_schema["properties"],
            "Missing output schema")

    exact = await search(fixed, clause, 1)
    require([(hit["clause"], hit["title"]) for hit in exact["hits"]] == [(clause, "General Registration")],
            "Exact clause lookup disagrees with TC-18")
    keyword = await search(target, "general registration")
    require(any(hit["clause"] == clause for hit in keyword["hits"]), "Keyword lookup misses TC-18 Top 5")
    empty = await search(fixed, "zz3gppunmatchableevidence999")
    require(empty["hits"] == [], "The no-hit fixture unexpectedly returned a clause")
    missing_version = await call({"mode": "version", "version": "999.0.0"}, clause)
    missing_active = await call({"mode": "active", "release": 999}, clause)
    invalid = await call({"mode": "version", "version": version, "release": release}, clause)
    for result, code in ((missing_version, "VERSION_NOT_INDEXED"), (missing_active, "NO_ACTIVE_VERSION")):
        require(result.is_error and any(code in getattr(block, "text", "") for block in result.content),
                f"Expected {code}")
    require(invalid.is_error, "Mixed scopes must be rejected")
    return {
        "mcp_protocol_version": client.protocol_version,
        "tool": TOOL,
        "resolved_version": version,
        "exact_clause": clause,
        "keyword_rank": next(i for i, hit in enumerate(keyword["hits"], start=1) if hit["clause"] == clause),
        "source_url": exact["hits"][0]["source_url"],
        "document_sha256": exact["hits"][0]["document_sha256"],
        "empty_result_and_errors": "PASS",
    }


async def smoke(url: str, baseline: dict | None = None) -> dict:
    if baseline is None:
        baseline = json.loads(BASELINE.read_text(encoding="utf-8"))["specifications"]["23.502@17.15.0"]
    async with httpx2.AsyncClient(timeout=5.0, trust_env=False) as http_client:
        transport = streamable_http_client(url, http_client=http_client)
        async with Client(transport, mode=PROTOCOL, read_timeout_seconds=5.0) as client:
            return await validate(client, baseline)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8765/mcp")
    args = parser.parse_args(argv)
    print(json.dumps(asyncio.run(smoke(args.url)), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
