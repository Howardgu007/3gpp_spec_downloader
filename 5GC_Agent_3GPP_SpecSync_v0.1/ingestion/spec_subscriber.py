"""Minimal local subscriber/inbox. Queues verified events; does not build a RAG index."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MAX_BODY = 2 * 1024**2


def verify_signature(secret, stamp, signature, body, current=None):
    try:
        if abs((time.time() if current is None else current) - int(stamp)) > 300:
            return False
        expected = "sha256=" + hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature)
    except (ValueError, TypeError):
        return False


def inbox(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE IF NOT EXISTS inbox (
        event_id TEXT PRIMARY KEY, payload TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending'
    )""")
    conn.commit()
    return conn


def enqueue(path, payload):
    event = json.loads(payload)
    if event.get("event_type") != "spec.version.available":
        raise ValueError("Unsupported event")
    key = f"{event['spec_id']}@{event['version']}:{event['sha256']}"
    if event.get("event_id") != hashlib.sha256(key.encode()).hexdigest():
        raise ValueError("Invalid event ID")
    conn = inbox(path)
    try:
        with conn:
            cursor = conn.execute("INSERT INTO inbox(event_id,payload) VALUES(?,?) ON CONFLICT(event_id) DO NOTHING",
                                  (event["event_id"], payload))
            return bool(cursor.rowcount)
    finally:
        conn.close()


def make_handler(path, secret):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/spec-events":
                self.send_error(404)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= MAX_BODY:
                    self.send_error(413)
                    return
                self.connection.settimeout(15)
                body = self.rfile.read(size)
                if len(body) != size:
                    self.send_error(400)
                    return
                if not verify_signature(secret, self.headers.get("X-Spec-Timestamp", ""),
                                        self.headers.get("X-Spec-Signature", ""), body):
                    self.send_error(401)
                    return
                payload = body.decode("utf-8")
                event = json.loads(payload)
                if event.get("event_id") != self.headers.get("X-Spec-Event-ID"):
                    self.send_error(400)
                    return
                enqueue(path, payload)
            except (ValueError, KeyError, TypeError, AttributeError):
                self.send_error(400)
                return
            except (OSError, sqlite3.Error):
                self.send_error(503)
                return
            # ACK only after durable inbox commit, not after indexing.
            self.send_response(202)
            self.end_headers()
    return Handler


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    subs = p.add_subparsers(dest="command", required=True)
    serve = subs.add_parser("serve")
    serve.add_argument("--port", type=int, default=8810)
    subs.add_parser("list")
    args = p.parse_args()
    path = args.root.resolve() / "data" / "manifests" / "spec_inbox.sqlite3"
    if args.command == "list":
        conn = inbox(path)
        try:
            for event, payload, state in conn.execute("SELECT event_id,payload,state FROM inbox ORDER BY rowid"):
                print(json.dumps({"inbox_state": state, **json.loads(payload)}, ensure_ascii=False))
        finally:
            conn.close()
        return
    secret = os.getenv("SPEC_WEBHOOK_SECRET")
    if not secret:
        p.error("Set SPEC_WEBHOOK_SECRET")
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(path, secret))
    try:
        print(f"Listening on http://127.0.0.1:{args.port}/spec-events")
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
