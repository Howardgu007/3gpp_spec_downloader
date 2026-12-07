import json
import sqlite3
import threading
import unittest
from contextlib import closing, redirect_stdout
from http.server import ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ingestion import download_specs as dl
from ingestion import spec_subscriber as subscriber
from ingestion import spec_watcher as watcher
from spec_rag import index as idx
from spec_rag import worker
from spec_rag.__main__ import main
from test_spec_ingestion import Client, candidate, zipped
from test_spec_rag import synthetic_docx


class WorkerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.golden = self.root / "golden"
        self.golden.mkdir()
        self.spec = "23.502"

    def archive(self, code, marker):
        name = f"23502-{code}.docx"
        document = self.root / name
        synthetic_docx(document, marker)
        return zipped(name, document.read_bytes())

    def download(self, code, marker):
        return dl.download(Client(self.archive(code, marker)), self.root, candidate(code))

    def enqueue(self, record):
        event = watcher.event_for(record)
        subscriber.enqueue(subscriber.inbox_path(self.root), json.dumps(event))
        return event["event_id"]

    def suite(self, *, version=None, keyword="registration request"):
        name = "23.502-rel17" + (f"-{version}" if version else "")
        path = self.golden / f"{name}.json"
        dl.write_json(path, {
            "id": name,
            "cases": [
                {"id": "exact", "query": "4.2.2.2.2", "clause": "4.2.2.2.2",
                 "title": "General Registration", "top_k": 1},
                {"id": "keyword", "query": keyword, "clause": "4.2.2.2.2", "top_k": 1},
                {"id": "no-match", "query": "fixtureabsent9999", "empty": True, "top_k": 5},
            ],
        })
        return path

    def worker(self, retry_event=None):
        return worker.run_worker(self.root, self.golden, retry_event)

    def lookup(self):
        return idx.search_active(self.root, self.spec, 17, "4.2.2.2.2", 5)

    def status(self, event_id):
        with closing(subscriber.inbox(subscriber.inbox_path(self.root))) as queue:
            return queue.execute(
                "SELECT state,attempts,last_error,last_attempt_at FROM inbox WHERE event_id=?",
                (event_id,),
            ).fetchone()

    def test_migrates_old_inbox_and_fts_without_losing_history(self):
        old = self.download("hf0", "Alpha")
        new = self.download("hg0", "Beta")
        entry, source = idx.load_source(self.root, self.spec, old["version"])
        index = idx.index_path(self.root)
        index.parent.mkdir(parents=True)
        with closing(sqlite3.connect(index)) as conn, conn:
            conn.execute(idx.CREATE_INDEX.split("CREATE TABLE", 1)[0])
            idx.replace_clauses(conn, entry, idx.clause_rows(self.root, entry, source))
        event = watcher.event_for(new)
        with closing(sqlite3.connect(subscriber.inbox_path(self.root))) as queue, queue:
            queue.execute("CREATE TABLE inbox (event_id TEXT PRIMARY KEY, payload TEXT, state TEXT)")
            queue.execute("INSERT INTO inbox VALUES (?, ?, 'pending')", (event["event_id"], json.dumps(event)))

        with self.assertRaisesRegex(ValueError, "No active version"):
            self.lookup()
        self.suite()
        self.assertEqual(self.worker()["failed"], 0)
        self.assertEqual(self.worker()["processed"], 0)
        self.assertEqual(self.status(event["event_id"])[:3], ("indexed", 1, None))
        self.assertEqual(self.lookup()["version"], new["version"])
        history = idx.search_version(self.root, self.spec, old["version"], "4.2.2.2.2", 1)
        self.assertIn("Alpha", history[0]["excerpt"])

    def test_blocks_event_mismatches_and_changed_artifacts(self):
        self.suite()
        record = self.download("hf0", "Alpha")
        altered = {
            "version": "17.16.0",
            "release": 16,
            "source_url": "https://example.org/23502-hf0.zip",
            "sha256": "1" * 64,
            "archive_path": "elsewhere/23502-hf0.zip",
            "extracted_path": "../outside",
            "files": [],
        }
        path = subscriber.inbox_path(self.root)
        for field, value in altered.items():
            with self.subTest(field=field):
                event = watcher.event_for(record)
                event[field] = value
                if field in {"sha256", "version"}:
                    event["event_id"] = watcher.event_for(event)["event_id"]
                subscriber.enqueue(path, json.dumps(event))
                result = self.worker()
                self.assertEqual(result["failed"], 1)
                self.assertEqual(result["items"][0]["state"], "blocked")
                with closing(subscriber.inbox(path)) as conn, conn:
                    conn.execute("DELETE FROM inbox WHERE event_id=?", (event["event_id"],))

        event_id = self.enqueue(record)
        archive = self.root / record["archive_path"]
        original = archive.read_bytes()
        archive.write_bytes(b"changed archive")
        self.assertEqual(self.worker()["items"][0]["state"], "blocked")
        self.assertIn("Archive does not match", self.status(event_id)[2])
        archive.write_bytes(original)
        doc = self.root / record["extracted_path"] / record["files"][0]["path"]
        doc.write_bytes(b"changed document")
        self.assertEqual(self.worker(event_id)["items"][0]["state"], "blocked")
        self.assertIn("Extracted files do not match", self.status(event_id)[2])
        with self.assertRaisesRegex(ValueError, "No active version"):
            self.lookup()

    def test_same_version_different_archive_keeps_approved_evidence(self):
        self.suite()
        first = self.download("hf0", "Alpha")
        self.enqueue(first)
        self.assertEqual(self.worker()["failed"], 0)
        (self.root / first["archive_path"]).write_bytes(b"force download to replace the archive")
        replacement = self.download("hf0", "Beta")
        event_id = self.enqueue(replacement)
        self.assertEqual(self.worker()["failed"], 1)
        self.assertIn("conflicts with approved", self.status(event_id)[2])
        with self.assertRaisesRegex(ValueError, "conflicts with approved"):
            idx.index_version(self.root, self.spec, first["version"])
        hit = self.lookup()["hits"][0]
        self.assertIn("Alpha", hit["excerpt"])
        self.assertEqual(hit["document_sha256"], first["files"][0]["sha256"])

    def test_switches_newer_version_once_and_serves_history(self):
        self.suite()
        alpha = self.download("hf0", "Alpha")
        beta = self.download("hg0", "Beta")
        first, second = self.enqueue(alpha), self.enqueue(beta)
        result = self.worker()
        self.assertEqual((result["processed"], result["failed"]), (2, 0))
        self.assertEqual([row["active_version"] for row in result["items"]], ["17.15.0", "17.16.0"])
        self.assertEqual(self.enqueue(beta), second)
        self.assertEqual(self.worker()["processed"], 0)
        self.assertEqual(self.status(first)[:3], ("indexed", 1, None))
        self.assertEqual(self.status(second)[:3], ("indexed", 1, None))
        with closing(idx.open_index(self.root)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM indexed_events").fetchone()[0], 2)
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main([
                "--root", str(self.root), "search", "--spec", self.spec, "--release", "17",
                "--active", "--query", "4.2.2.2.2",
            ]), 0)
        active = json.loads(output.getvalue())
        self.assertEqual(active["version"], beta["version"])
        self.assertEqual(active["hits"][0]["document_sha256"], beta["files"][0]["sha256"])
        old = idx.search_version(self.root, self.spec, alpha["version"], "4.2.2.2.2", 5)
        self.assertIn("Alpha", old[0]["excerpt"])
        self.assertIn("Beta", active["hits"][0]["excerpt"])

    def test_failed_regression_rolls_back_and_leaves_active_version(self):
        self.suite()
        self.enqueue(self.download("hf0", "Alpha"))
        self.worker()
        self.suite(version="17.16.0", keyword="missingword")
        event_id = self.enqueue(self.download("hg0", "Beta"))
        self.assertEqual(self.worker()["failed"], 1)
        self.assertIn("Regression keyword failed", self.status(event_id)[2])
        self.assertEqual(self.lookup()["version"], "17.15.0")
        with self.assertRaisesRegex(ValueError, "Version is not indexed"):
            idx.search_version(self.root, self.spec, "17.16.0", "registration request", 5)

    def test_missing_suite_blocks_then_explicit_retry_can_approve(self):
        event_id = self.enqueue(self.download("hf0", "Alpha"))
        result = self.worker()
        self.assertEqual((result["items"][0]["state"], result["failed"]), ("blocked", 1))
        self.assertIn("No regression suite", self.status(event_id)[2])
        with self.assertRaisesRegex(ValueError, "No active version"):
            self.lookup()
        self.suite()
        self.assertEqual(self.worker()["processed"], 0)
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main([
                "--root", str(self.root), "worker", "--once", "--retry-event", event_id,
                "--golden-dir", str(self.golden),
            ]), 0)
        self.assertEqual(json.loads(output.getvalue())["failed"], 0)
        self.assertEqual(self.status(event_id)[:3], ("indexed", 2, None))

    def test_restart_repairs_inbox_from_receipt_after_index_commit(self):
        self.suite()
        event_id = self.enqueue(self.download("hf0", "Alpha"))
        with patch.object(worker, "finish_event", side_effect=SystemExit("before inbox commit")):
            with self.assertRaises(SystemExit):
                self.worker()
        self.assertEqual(self.status(event_id)[:2], ("pending", 1))
        self.assertEqual(self.lookup()["version"], "17.15.0")
        with patch.object(worker, "clause_rows", side_effect=AssertionError("already indexed")):
            self.assertEqual(self.worker()["failed"], 0)
        self.assertEqual(self.status(event_id)[:3], ("indexed", 2, None))
        with closing(idx.open_index(self.root)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM indexed_events").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM clauses").fetchone()[0], 2)

    def test_older_arrival_is_queryable_without_rolling_back_active(self):
        self.suite()
        self.enqueue(self.download("hg0", "Beta"))
        self.worker()
        self.enqueue(self.download("hf0", "Alpha"))
        self.assertEqual(self.worker()["failed"], 0)
        self.assertEqual(self.lookup()["version"], "17.16.0")
        self.assertIn("Alpha", idx.search_version(self.root, self.spec, "17.15.0", "4.2.2.2.2", 1)[0]["excerpt"])

    def test_reader_sees_consistent_active_version_before_and_after_commit(self):
        self.suite()
        self.enqueue(self.download("hf0", "Alpha"))
        self.worker()
        self.enqueue(self.download("hg0", "Beta"))
        before = []
        verify = worker.verify_regressions

        def inspect_pending(*args):
            before.append(self.lookup())
            verify(*args)

        with patch.object(worker, "verify_regressions", side_effect=inspect_pending):
            self.assertEqual(self.worker()["failed"], 0)
        self.assertEqual(before[0]["version"], "17.15.0")
        self.assertEqual(before[0]["hits"][0]["version"], "17.15.0")
        self.assertIn("Alpha", before[0]["hits"][0]["excerpt"])
        self.assertEqual(self.lookup()["hits"][0]["version"], "17.16.0")
        self.assertIn("Beta", self.lookup()["hits"][0]["excerpt"])

    def test_worker_continues_later_events_when_manifest_is_incomplete(self):
        self.suite()
        alpha = self.download("hf0", "Alpha")
        alpha_id = self.enqueue(alpha)
        self.enqueue(self.download("hg0", "Beta"))
        path = dl.manifest_path(self.root)
        manifest = dl.load_json(path)
        manifest["specifications"]["23.502@17.15.0"]["status"] = "downloaded"
        dl.write_json(path, manifest)

        result = self.worker()
        self.assertEqual((result["processed"], result["failed"]), (2, 1))
        self.assertEqual(self.status(alpha_id)[:2], ("pending", 1))
        self.assertEqual(self.lookup()["version"], "17.16.0")
        manifest["specifications"]["23.502@17.15.0"]["status"] = "complete"
        dl.write_json(path, manifest)
        self.assertEqual(self.worker()["failed"], 0)
        self.assertEqual(self.status(alpha_id)[:3], ("indexed", 2, None))
        self.assertEqual(self.lookup()["version"], "17.16.0")
        self.assertEqual(idx.index_version(self.root, self.spec, "17.15.0")["clauses"], 2)

    def test_busy_index_keeps_event_pending_and_retryable(self):
        self.suite()
        event_id = self.enqueue(self.download("hf0", "Alpha"))

        def no_wait(root):
            conn = idx.open_index(root)
            conn.execute("PRAGMA busy_timeout=0")
            return conn

        with closing(idx.open_index(self.root)) as locker, locker:
            locker.execute("BEGIN IMMEDIATE")
            with patch.object(worker, "open_index", side_effect=no_wait):
                self.assertEqual(self.worker()["failed"], 1)
            self.assertEqual(self.status(event_id)[:2], ("pending", 1))
            self.assertIn("locked", self.status(event_id)[2])
        self.assertEqual(self.worker()["failed"], 0)
        self.assertEqual(self.status(event_id)[:3], ("indexed", 2, None))

    def test_two_version_loopback_pipeline(self):
        self.suite()
        path = subscriber.inbox_path(self.root)
        server = ThreadingHTTPServer(("127.0.0.1", 0), subscriber.make_handler(path, "secret"))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/spec-events"
            client = Client(b"", ())
            with closing(watcher.open_outbox(self.root)) as outbox:
                for code, marker, version in (("hf0", "Alpha", "17.15.0"), ("hg0", "Beta", "17.16.0")):
                    client.data = self.archive(code, marker)
                    client.versions = ("hf0",) if code == "hf0" else ("hg0", "hf0")
                    self.assertEqual(watcher.poll_once(client, outbox, self.root, [self.spec], [17]), 0)
                    failed = watcher.deliver(outbox, "rag", url, "secret", 5)
                    self.assertEqual(failed, 0, outbox.execute("SELECT last_error FROM deliveries").fetchall())
                    delivery_payload = outbox.execute("SELECT payload FROM events ORDER BY seq DESC LIMIT 1").fetchone()[0]
                    watcher.push(url, "secret", delivery_payload, 5)
                    self.assertEqual(self.worker()["failed"], 0)
                    self.assertEqual(self.lookup()["version"], version)
            with closing(subscriber.inbox(path)) as queue:
                self.assertEqual(queue.execute("SELECT COUNT(*) FROM inbox").fetchone()[0], 2)
            self.assertIn("Alpha", idx.search_version(self.root, self.spec, "17.15.0", "4.2.2.2.2", 5)[0]["excerpt"])
            self.assertIn("Beta", self.lookup()["hits"][0]["excerpt"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == "__main__":
    unittest.main()
