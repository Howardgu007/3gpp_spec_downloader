import hashlib
import hmac
import io
import json
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from contextlib import closing
from email.message import Message
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from ingestion import download_specs as d
from ingestion import spec_watcher as w
from ingestion import spec_subscriber as sub


def zipped(name="23502-h10.docx", content=b"example"):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr(name, content)
    return data.getvalue()


def listing(*versions):
    return "".join(f'<a href="23502-{v}.zip">spec</a>' for v in versions)


def candidate(code="h10"):
    return d.parse_listing("23.502", listing(code))[0]


class Response(io.BytesIO):
    def __init__(self, data, status=200, headers=None):
        super().__init__(data)
        self.status = status
        self.headers = Message()
        for k, v in (headers or {}).items():
            self.headers[k] = str(v)


class Client:
    def __init__(self, data, versions=("h10",)):
        self.data = data
        self.versions = versions
        self.calls = []

    def listing(self, spec):
        return listing(*self.versions)

    def retry(self, fn):
        return fn()

    def open(self, url, headers=None):
        self.calls.append(headers or {})
        return Response(self.data, headers={"Content-Length": len(self.data), "ETag": '"abc"'})


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_version_order_and_release(self):
        rows = d.parse_listing("23.502", listing("h90", "ha0", "g40", "i00"))
        self.assertEqual(d.select_version(rows, 17).version, "17.10.0")
        self.assertEqual(d.select_version(rows, 16).version, "16.4.0")

    def test_directory_filters(self):
        rows = d.parse_listing("23.502", listing("h10") +
            '<a href="https://example.org/23502-h20.zip">bad</a>'
            '<a href="../23.501/23502-h30.zip">bad</a>'
            '<a href="23502-h10.zip">dup</a>')
        self.assertEqual(len(rows), 1)

    def test_download_verify_idempotent(self):
        client = Client(zipped())
        a = d.download(client, self.root, candidate())
        b = d.download(client, self.root, candidate())
        self.assertEqual(a, b)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(d.verify(self.root), 0)

    def test_corrupt_extraction_repaired_without_download(self):
        c = Client(zipped())
        rec = d.download(c, self.root, candidate())
        path = self.root / rec["extracted_path"] / rec["files"][0]["path"]
        path.write_bytes(b"tampered")
        self.assertEqual(d.verify(self.root), 1)
        d.download(c, self.root, candidate())
        self.assertEqual(len(c.calls), 1)
        self.assertEqual(d.verify(self.root), 0)

    def test_zip_slip(self):
        arc = self.root / "bad.zip"
        arc.write_bytes(zipped("../escape.txt"))
        with self.assertRaises(d.DownloadError):
            d.extract_zip(arc, self.root / "output")
        self.assertFalse((self.root / "escape.txt").exists())

    def test_windows_path_rejected(self):
        for name in ("C:/Windows/x", "folder\\x", "NUL.txt", "file:stream", "/abs.txt"):
            with self.subTest(name=name), self.assertRaises(d.DownloadError):
                d.safe_member(name)

    def test_invalid_zip_not_committed(self):
        c = Client(b"html error page")
        with self.assertRaises(d.DownloadError):
            d.download(c, self.root, candidate())
        self.assertFalse(d.manifest_path(self.root).exists())

    def test_resume_valid_range(self):
        blob = zipped()
        target = self.root / "spec.zip"
        part = target.with_suffix(".zip.part")
        part.write_bytes(blob[:20])
        d.write_json(part.with_suffix(".part.json"), {"url": candidate().source_url, "validator": '"abc"'})
        c = Client(blob)
        def open_range(url, headers):
            self.assertEqual(headers["Range"], "bytes=20-")
            self.assertEqual(headers["If-Range"], '"abc"')
            return Response(blob[20:], 206, {"ETag": '"abc"', "Content-Range": f"bytes 20-{len(blob)-1}/{len(blob)}"})
        c.open = open_range
        self.assertEqual(d.stream_download(c, candidate(), target), hashlib.sha256(blob).hexdigest())
        self.assertFalse(part.exists())

    def test_resume_ignored_range_restarts(self):
        blob = zipped()
        target = self.root / "spec.zip"
        part = target.with_suffix(".zip.part")
        part.write_bytes(blob[:20])
        d.write_json(part.with_suffix(".part.json"), {"url": candidate().source_url, "validator": '"abc"'})
        c = Client(blob)
        d.stream_download(c, candidate(), target)
        self.assertEqual(target.read_bytes(), blob)
        self.assertEqual(c.calls[0]["Range"], "bytes=20-")

    def test_resume_without_validator_restarts(self):
        blob = zipped()
        target = self.root / "spec.zip"
        target.with_suffix(".zip.part").write_bytes(b"stale")
        c = Client(blob)
        d.stream_download(c, candidate(), target)
        self.assertEqual(c.calls[0], {})
        self.assertEqual(target.read_bytes(), blob)

    def test_subscription_bootstrap_and_new_versions(self):
        client = Client(zipped(), ("h80", "h90"))
        with closing(w.open_outbox(self.root)) as conn, patch("builtins.print"):
            self.assertEqual(w.poll_once(client, conn, self.root, ["23.502"], [17]), 0)
            self.assertEqual(conn.execute("SELECT version FROM events").fetchall(), [("17.9.0",)])
            self.assertEqual(len(client.calls), 1)
            client.versions = ("hb0", "h80", "h90", "ha0")
            self.assertEqual(w.poll_once(client, conn, self.root, ["23.502"], [17]), 0)
            self.assertEqual(w.poll_once(client, conn, self.root, ["23.502"], [17]), 0)
            self.assertEqual(conn.execute("SELECT version FROM events ORDER BY seq").fetchall(),
                             [("17.9.0",), ("17.10.0",), ("17.11.0",)])
        self.assertEqual(len(client.calls), 3)

    def test_bootstrap_recovers_pending_version_before_new_release_listing(self):
        for scenario, versions, denied_write in (
            ("old-listed", ("hg0", "hf0"), (sqlite3.SQLITE_INSERT, "events")),
            ("old-absent", ("hg0",), (sqlite3.SQLITE_INSERT, "events")),
            ("listing-unavailable", ("hg0",), (sqlite3.SQLITE_INSERT, "events")),
            ("pending-delete-failed", ("hg0",), (sqlite3.SQLITE_DELETE, "pending_versions")),
        ):
            def fail_write(action, table, _column, _database, _trigger):
                if (action, table) == denied_write:
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            with self.subTest(scenario=scenario), patch("builtins.print"):
                root = self.root / scenario
                client = Client(zipped(), ("hf0",))
                with closing(w.open_outbox(root)) as conn:
                    conn.set_authorizer(fail_write)
                    self.assertEqual(w.poll_once(client, conn, root, ["23.502"], [17]), 1)
                    self.assertEqual(conn.execute("SELECT version FROM events").fetchall(), [])
                    self.assertEqual(conn.execute("SELECT version FROM pending_versions").fetchall(),
                                     [("17.15.0",)])

                manifest = d.load_json(d.manifest_path(root))["specifications"]
                self.assertEqual(manifest["23.502@17.15.0"]["status"], "complete")
                client.versions = versions

                with closing(w.open_outbox(root)) as conn:
                    if scenario == "listing-unavailable":
                        with patch.object(client, "listing", side_effect=OSError("listing unavailable")):
                            self.assertEqual(w.poll_once(client, conn, root, ["23.502"], [17]), 1)
                        self.assertEqual(conn.execute("SELECT version FROM events").fetchall(),
                                         [("17.15.0",)])
                        self.assertEqual(len(client.calls), 1)
                    self.assertEqual(w.poll_once(client, conn, root, ["23.502"], [17]), 0)
                    self.assertEqual(w.poll_once(client, conn, root, ["23.502"], [17]), 0)
                    self.assertEqual(conn.execute("SELECT version FROM events ORDER BY seq").fetchall(),
                                     [("17.15.0",), ("17.16.0",)])
                    self.assertEqual(conn.execute("SELECT version FROM pending_versions").fetchall(), [])
                self.assertEqual(len(client.calls), 2)

    def test_download_failure_preserves_selected_version(self):
        client = Client(zipped(), ("he0", "hf0"))
        selected = candidate("hf0")
        with closing(w.open_outbox(self.root)) as conn, patch("builtins.print"):
            with patch.object(client, "open", side_effect=OSError("archive unavailable")):
                self.assertEqual(w.poll_once(client, conn, self.root, ["23.502"], [17]), 1)
            self.assertEqual(conn.execute(
                "SELECT version,filename,source_url FROM pending_versions"
            ).fetchall(), [(selected.version, selected.filename, selected.source_url)])
            self.assertEqual(conn.execute("SELECT version FROM events").fetchall(), [])

        client.versions = ("hg0",)
        with closing(w.open_outbox(self.root)) as conn, patch("builtins.print"):
            self.assertEqual(w.poll_once(client, conn, self.root, ["23.502"], [17]), 0)
            self.assertEqual(conn.execute("SELECT version FROM events ORDER BY seq").fetchall(),
                             [("17.15.0",), ("17.16.0",)])
            self.assertEqual(conn.execute("SELECT version FROM pending_versions").fetchall(), [])

    def test_webhook_failure_retries_without_duplicate_event(self):
        c = Client(zipped())
        conn = w.open_outbox(self.root)
        self.addCleanup(conn.close)
        with patch("builtins.print"):
            w.poll_once(c, conn, self.root, ["23.502"], [17])
        with patch.object(w, "push", side_effect=OSError("unavailable")):
            self.assertEqual(w.deliver(conn, "rag", "https://example.org", "secret"), 1)
        with patch.object(w, "push") as push:
            self.assertEqual(w.deliver(conn, "rag", "https://example.org", "secret"), 0)
            self.assertEqual(w.deliver(conn, "rag", "https://example.org", "secret"), 0)
            self.assertEqual(push.call_count, 1)
        self.assertEqual(conn.execute("SELECT attempts FROM deliveries").fetchone()[0], 2)

    def test_actual_http_webhook_to_durable_inbox(self):
        path = self.root / "inbox.sqlite3"
        with closing(w.open_outbox(self.root)) as outbox, closing(sub.inbox(path)) as inbox:
            with patch("builtins.print"):
                self.assertEqual(w.poll_once(Client(zipped()), outbox, self.root, ["23.502"], [17]), 0)
            event_id, payload = outbox.execute("SELECT event_id,payload FROM events").fetchone()
            handler = sub.make_handler(path, "secret")
            statuses = []

            class RecordingHandler(handler):
                def send_response(self, code, message=None):
                    statuses.append(code)
                    super().send_response(code, message)

            server = ThreadingHTTPServer(("127.0.0.1", 0), RecordingHandler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/spec-events"
                self.assert_invalid_webhook_requests(url, event_id, payload)
                self.assertEqual(inbox.execute("SELECT event_id FROM inbox").fetchall(), [])

                real_push = w.push

                def lose_ack(*args):
                    real_push(*args)
                    raise OSError("receipt lost after accepted delivery")

                delivery = (outbox, "rag", url, "secret", 5)
                with patch.object(w, "push", side_effect=lose_ack), patch("builtins.print"):
                    self.assertEqual(w.deliver(*delivery), 1)
                self.assertEqual(outbox.execute("SELECT attempts,delivered_at FROM deliveries").fetchone(),
                                 (1, None))
                self.assertEqual(inbox.execute("SELECT event_id,state FROM inbox").fetchall(),
                                 [(event_id, "pending")])

                with patch.object(w, "push", wraps=real_push) as push, patch("builtins.print"):
                    self.assertEqual(w.deliver(*delivery), 0)
                    self.assertEqual(w.deliver(*delivery), 0)
                    self.assertEqual(push.call_count, 1)
                self.assertEqual(outbox.execute(
                    "SELECT attempts,delivered_at IS NOT NULL,last_error FROM deliveries"
                ).fetchone(), (2, 1, None))
                self.assertEqual(inbox.execute("SELECT event_id,state FROM inbox").fetchall(),
                                 [(event_id, "pending")])
                self.assertEqual(statuses, [401, 401, 400, 202, 202])
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

    def assert_invalid_webhook_requests(self, url, event_id, payload):
        with self.assertRaises(urllib.error.HTTPError) as error:
            w.push(url, "wrong-secret", payload, 5)
        with error.exception as response:
            self.assertEqual(response.code, 401)

        body = payload.encode("utf-8")
        current = int(time.time())
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for header_id, timestamp, expected_status in (
            (event_id, current - 301, 401),
            ("wrong-event-id", current, 400),
        ):
            with self.subTest(status=expected_status):
                stamp = str(timestamp)
                signature = hmac.new(b"secret", stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
                request = urllib.request.Request(url, data=body, method="POST", headers={
                    "Content-Type": "application/json",
                    "X-Spec-Event-ID": header_id,
                    "X-Spec-Timestamp": stamp,
                    "X-Spec-Signature": "sha256=" + signature,
                })
                with self.assertRaises(urllib.error.HTTPError) as error:
                    opener.open(request, timeout=5)
                with error.exception as response:
                    self.assertEqual(response.code, expected_status)

    def test_webhook_signature(self):
        payload = '{"event_id":"test"}'
        with patch("ingestion.spec_watcher.urllib.request.build_opener") as opener, patch("ingestion.spec_watcher.time.time", return_value=123):
            opener.return_value.open.return_value = Response(b"", status=204)
            w.push("https://example.org/hook", "secret", payload, 10)
            req = opener.return_value.open.call_args.args[0]
            expected = hmac.new(b"secret", b"123." + payload.encode(), hashlib.sha256).hexdigest()
            self.assertEqual(req.get_header("X-spec-signature"), "sha256=" + expected)


    def test_webhook_proxy_routing(self):
        from urllib.request import AbstractHTTPHandler
        from urllib.response import addinfourl

        payload = '{"event_id":"test"}'
        proxy = "http://proxy.invalid:3128"
        cases = (
            ("http://127.0.0.1:8810/spec-events", "127.0.0.1:8810"),
            ("http://localhost:8810/spec-events", "localhost:8810"),
            ("http://[::1]:8810/spec-events", "[::1]:8810"),
            ("https://localhost:8810/spec-events", "localhost:8810"),
            ("https://example.org/hook", "proxy.invalid:3128"),
        )

        def reply(_connection_type, request, **_kwargs):
            status = 204 if request.host == expected_peer else 500
            response = addinfourl(io.BytesIO(), Message(), request.full_url, status)
            response.msg = "No Content" if status == 204 else "Unexpected route"
            return response

        with (
            patch("urllib.request.getproxies", return_value={"http": proxy, "https": proxy}),
            patch("urllib.request.proxy_bypass", return_value=False),
            patch.object(AbstractHTTPHandler, "do_open", side_effect=reply) as transport,
        ):
            for url, expected_peer in cases:
                with self.subTest(url=url):
                    w.push(url, "secret", payload, 5)
            self.assertEqual(transport.call_count, len(cases))


if __name__ == "__main__":
    unittest.main()
