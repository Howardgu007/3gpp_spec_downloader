"""Poll official 3GPP releases and publish durable version events to subscriber clients."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .download_specs import (
    ArchiveClient, CORE_SPECS, DownloadError, SpecVersion, download, now, parse_listing,
)


def open_outbox(root: Path) -> sqlite3.Connection:
    path = root / "data" / "manifests" / "spec_events.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS events(
      seq INTEGER PRIMARY KEY AUTOINCREMENT,
      event_id TEXT UNIQUE NOT NULL,
      spec_id TEXT NOT NULL,
      release INTEGER NOT NULL,
      version TEXT NOT NULL,
      payload TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS pending_versions(
      spec_id TEXT NOT NULL,
      release INTEGER NOT NULL,
      version TEXT NOT NULL,
      filename TEXT NOT NULL,
      source_url TEXT NOT NULL,
      PRIMARY KEY(spec_id, release)
    );
    CREATE TABLE IF NOT EXISTS deliveries(
      event_id TEXT NOT NULL REFERENCES events(event_id),
      subscriber_id TEXT NOT NULL,
      attempts INTEGER NOT NULL DEFAULT 0,
      delivered_at TEXT,
      last_error TEXT,
      PRIMARY KEY(event_id, subscriber_id)
    );
    """)
    return conn


def event_for(record: dict) -> dict:
    identity = f"{record['spec_id']}@{record['version']}:{record['sha256']}"
    return {
        "event_id": hashlib.sha256(identity.encode()).hexdigest(),
        "event_type": "spec.version.available",
        "schema_version": 1,
        "occurred_at": now(),
        "spec_id": record["spec_id"],
        "release": record["release"],
        "version": record["version"],
        "sha256": record["sha256"],
        "source_url": record["source_url"],
        "archive_path": record["archive_path"],
        "extracted_path": record["extracted_path"],
        "files": record["files"],
        "index_status": "pending",
    }


def pending_version(conn, spec, release):
    row = conn.execute(
        "SELECT version,filename,source_url FROM pending_versions WHERE spec_id=? AND release=?",
        (spec, release),
    ).fetchone()
    return SpecVersion(spec, *row) if row else None


def publish_version(client, conn, root, entry):
    # Keep the selected version across restarts, even if the listing changes.
    scope = (entry.spec_id, entry.release)
    with conn:
        conn.execute(
            """INSERT INTO pending_versions(spec_id,release,version,filename,source_url)
               VALUES(?,?,?,?,?) ON CONFLICT(spec_id,release) DO NOTHING""",
            (*scope, entry.version, entry.filename, entry.source_url),
        )
        if pending_version(conn, *scope) != entry:
            raise DownloadError(f"Another version is pending for {entry.spec_id}/Rel-{entry.release}")

    record = download(client, root, entry)
    event = event_for(record)
    with conn:
        cursor = conn.execute(
            """INSERT INTO events(event_id,spec_id,release,version,payload)
               VALUES(?,?,?,?,?) ON CONFLICT(event_id) DO NOTHING""",
            (event["event_id"], *scope, entry.version, json.dumps(event, ensure_ascii=False)),
        )
        conn.execute(
            "DELETE FROM pending_versions WHERE spec_id=? AND release=? AND version=?",
            (*scope, entry.version),
        )
    if cursor.rowcount:
        print(json.dumps({"seq": cursor.lastrowid, **event}, ensure_ascii=False), flush=True)


def poll_once(client, conn, root, specs, releases):
    failures = 0
    for spec in dict.fromkeys(specs):
        ready_releases = []
        for release in dict.fromkeys(releases):
            try:
                queued = pending_version(conn, spec, release)
                if queued is not None:
                    publish_version(client, conn, root, queued)
            except Exception as exc:
                failures += 1
                print(f"Recovery failed {spec}/Rel-{release}: {exc}", file=sys.stderr)
            else:
                ready_releases.append(release)
        if not ready_releases:
            continue

        try:
            versions = parse_listing(spec, client.listing(spec))
        except Exception as exc:
            failures += 1
            print(f"Listing failed for {spec}: {exc}", file=sys.stderr)
            continue
        for release in ready_releases:
            try:
                candidates = [v for v in versions if v.release == release]
                if not candidates:
                    raise DownloadError(f"No Release {release} ZIP found")
                old = conn.execute(
                    "SELECT version FROM events WHERE spec_id=? AND release=?",
                    (spec, release),
                ).fetchall()
                # Initial subscription bootstraps latest within the selected Release.
                # Later polls process every higher version in numeric order.
                high = max((tuple(map(int, row[0].split("."))) for row in old), default=None)
                new_versions = [v for v in candidates if v.numbers > high] if high else candidates[-1:]
                for entry in new_versions:
                    publish_version(client, conn, root, entry)
            except Exception as exc:
                failures += 1
                print(f"Poll failed {spec}/Rel-{release}: {exc}", file=sys.stderr)
    return failures


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def push(client_url, secret, payload, timeout):
    p = urllib.parse.urlsplit(client_url)
    loopback = p.hostname in {"localhost", "127.0.0.1", "::1"}
    if (not p.hostname or p.username or p.password or p.fragment or
            (p.scheme != "https" and not (p.scheme == "http" and loopback))):
        raise ValueError("Webhook must use HTTPS or loopback HTTP, without embedded credentials")
    body = payload.encode("utf-8")
    stamp = str(int(time.time()))
    signature = hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    event = json.loads(payload)
    request = urllib.request.Request(client_url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "X-Spec-Event-ID": event["event_id"],
        "X-Spec-Timestamp": stamp,
        "X-Spec-Signature": "sha256=" + signature,
    })
    # Never forward signed event headers to a redirect target.
    handlers = [NoRedirect()]
    if loopback:
        handlers.append(urllib.request.ProxyHandler({}))
    with urllib.request.build_opener(*handlers).open(request, timeout=timeout) as response:
        if not 200 <= response.status < 300:
            raise DownloadError(f"Webhook status {response.status}")


def deliver(conn, subscriber_id, url, secret, timeout=15):
    rows = conn.execute("""
        SELECT e.event_id,e.payload FROM events e
        LEFT JOIN deliveries d ON d.event_id=e.event_id AND d.subscriber_id=?
        WHERE d.delivered_at IS NULL ORDER BY e.seq
    """, (subscriber_id,)).fetchall()
    failures = 0
    for event_id, payload in rows:
        with conn:
            conn.execute("""
                INSERT INTO deliveries(event_id,subscriber_id,attempts) VALUES(?,?,1)
                ON CONFLICT(event_id,subscriber_id) DO UPDATE SET attempts=attempts+1
            """, (event_id, subscriber_id))
        try:
            push(url, secret, payload, timeout)
        except Exception as exc:
            failures += 1
            with conn:
                conn.execute("UPDATE deliveries SET last_error=? WHERE event_id=? AND subscriber_id=?",
                             (str(exc)[:500], event_id, subscriber_id))
            # Maintain version delivery order; retry this event next pass.
            print(f"Webhook delivery pending ({event_id[:12]}): {type(exc).__name__}", file=sys.stderr)
            break
        else:
            with conn:
                conn.execute("""UPDATE deliveries SET delivered_at=?,last_error=NULL
                              WHERE event_id=? AND subscriber_id=?""", (now(), event_id, subscriber_id))
            print(f"Delivered {event_id[:12]} to {subscriber_id}", file=sys.stderr)
    return failures


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    sub = ap.add_subparsers(dest="command", required=True)
    watch = sub.add_parser("watch")
    watch.add_argument("--spec", nargs="+", default=list(CORE_SPECS))
    watch.add_argument("--release", type=int, nargs="+", required=True)
    watch.add_argument("--interval", type=int, default=21600, help="seconds between polls")
    watch.add_argument("--once", action="store_true")
    for p in (watch, sub.add_parser("deliver")):
        p.add_argument("--webhook", help="Explicit subscriber URL, HTTPS or loopback HTTP")
        p.add_argument("--subscriber", default="rag-indexer")
    events = sub.add_parser("events")
    events.add_argument("--after", type=int, default=0)
    args = ap.parse_args(argv)
    root = args.root.resolve()
    if getattr(args, "webhook", None) and not os.getenv("SPEC_WEBHOOK_SECRET"):
        ap.error("Set SPEC_WEBHOOK_SECRET before enabling webhook delivery")
    if args.command == "deliver" and not args.webhook:
        ap.error("deliver requires --webhook")
    if args.command == "watch" and not args.once and args.interval < 900:
        ap.error("Poll interval must be >= 900 seconds")
    conn = open_outbox(root)
    try:
        if args.command == "events":
            for seq, payload in conn.execute("SELECT seq,payload FROM events WHERE seq>? ORDER BY seq", (args.after,)):
                print(json.dumps({"seq": seq, **json.loads(payload)}, ensure_ascii=False))
            return 0
        if args.command == "deliver":
            return int(bool(deliver(conn, args.subscriber, args.webhook, os.environ["SPEC_WEBHOOK_SECRET"])))
        client = ArchiveClient()
        while True:
            failed = poll_once(client, conn, root, args.spec, args.release)
            if args.webhook:
                failed += deliver(conn, args.subscriber, args.webhook, os.environ["SPEC_WEBHOOK_SECRET"])
            if args.once:
                return int(bool(failed))
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 130
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
