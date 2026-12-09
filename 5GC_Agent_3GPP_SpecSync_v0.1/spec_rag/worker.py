"""Consume the subscriber inbox and approve verified clause indexes."""

import re
import sqlite3
from contextlib import closing
from pathlib import Path, PurePosixPath
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from ingestion.download_specs import SpecVersion, now
from ingestion.spec_subscriber import decode_event, inbox, inbox_path
from .gate import regression_suite, verify_regressions
from .index import (
    SourcePending, active_version, approved_version, check_approval_hash, clause_rows,
    load_source, open_index, replace_clauses, verify_archive,
)


def verified_source(root: Path, event_id: str, payload: str) -> tuple[SpecVersion, dict]:
    event = decode_event(payload)
    if type(event.get("schema_version")) is not int or event["schema_version"] != 1:
        raise ValueError("Unsupported event schema")
    for field in ("spec_id", "version", "source_url", "sha256", "archive_path", "extracted_path"):
        if not isinstance(event.get(field), str):
            raise ValueError(f"Invalid event field {field}")
    if event["event_id"] != event_id or not re.fullmatch(r"[0-9a-f]{64}", event["sha256"]):
        raise ValueError("Invalid event identity or archive hash")
    filename = PurePosixPath(event["archive_path"]).name
    entry = SpecVersion(event["spec_id"], event["version"], filename, event["source_url"])
    entry.validate()
    if type(event.get("release")) is not int or event["release"] != entry.release:
        raise ValueError("Event release does not match version")
    source_entry, source = load_source(root, entry.spec_id, entry.version)
    if source_entry != entry:
        raise ValueError("Event archive name or URL does not match the manifest")
    for field in ("spec_id", "release", "version", "sha256", "archive_path", "extracted_path", "files"):
        if field not in event or field not in source or event[field] != source[field]:
            raise ValueError(f"Event {field} does not match the manifest")
    verify_archive(root, entry, source)
    return entry, source


def read_receipt(conn: sqlite3.Connection, event_id: str) -> dict | None:
    row = conn.execute(
        """SELECT a.* FROM indexed_events e
           JOIN approved_versions a USING(spec_id, release, version) WHERE e.event_id=?""",
        (event_id,),
    ).fetchone()
    if row is None:
        return None
    result = dict(row)
    result["active_version"] = active_version(conn, row["spec_id"], row["release"])
    return result


def approve_event(conn: sqlite3.Connection, root: Path, golden: Path, event_id: str, payload: str,
                  *, load_rows=clause_rows) -> dict:
    receipt = read_receipt(conn, event_id)
    if receipt is not None:
        return receipt

    entry, source = verified_source(root, event_id, payload)
    scope = (entry.spec_id, entry.release)
    archive_hash = source["sha256"]
    approval = approved_version(conn, entry)
    if approval is not None:
        check_approval_hash(entry, approval, archive_hash)
    rows = load_rows(root, entry, source)
    suite = regression_suite(golden, entry)

    with conn:
        conn.execute("BEGIN IMMEDIATE")
        receipt = read_receipt(conn, event_id)
        if receipt is not None:
            return receipt
        approval = approved_version(conn, entry)
        if approval is not None:
            check_approval_hash(entry, approval, archive_hash)
        else:
            replace_clauses(conn, entry, rows)
            verify_regressions(conn, entry, source, suite)
            conn.execute(
                """INSERT INTO approved_versions
                   (spec_id, release, version, archive_sha256, regression_id, clause_count)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (*scope, entry.version, archive_hash, suite["id"], len(rows)),
            )
            active = active_version(conn, *scope)
            if active is None or entry.numbers > tuple(map(int, active.split("."))):
                conn.execute(
                    """INSERT INTO active_versions(spec_id, release, version) VALUES (?, ?, ?)
                       ON CONFLICT(spec_id, release) DO UPDATE SET version=excluded.version""",
                    (*scope, entry.version),
                )
        conn.execute(
            "INSERT INTO indexed_events(event_id, spec_id, release, version) VALUES (?, ?, ?, ?)",
            (event_id, *scope, entry.version),
        )
        return read_receipt(conn, event_id)


def finish_event(conn: sqlite3.Connection, event_id: str, state: str, error: str | None) -> None:
    with conn:
        conn.execute(
            "UPDATE inbox SET state=?, last_error=? WHERE event_id=? AND state<>'indexed'",
            (state, error, event_id),
        )


def process_event(queue: sqlite3.Connection, conn: sqlite3.Connection, root: Path, golden: Path,
                  event_id: str, payload: str, *, load_rows=clause_rows) -> dict:
    with queue:
        cursor = queue.execute(
            """UPDATE inbox SET attempts=attempts+1, last_attempt_at=?, state='pending'
               WHERE event_id=? AND state<>'indexed'""",
            (now(), event_id),
        )
        attempts = queue.execute("SELECT attempts FROM inbox WHERE event_id=?", (event_id,)).fetchone()[0]
    result = {"event_id": event_id, "attempts": attempts}
    if not cursor.rowcount:
        return {**result, "state": "indexed"}

    try:
        result.update(approve_event(conn, root, golden, event_id, payload, load_rows=load_rows))
    except (SourcePending, FileNotFoundError) as exc:
        state, error = "pending", str(exc)
    except sqlite3.OperationalError as exc:
        code = getattr(exc, "sqlite_errorcode", 0) & 0xff
        busy = code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or "locked" in str(exc).lower()
        state, error = ("pending" if busy else "blocked"), str(exc)
    except (OSError, RuntimeError, ValueError, KeyError, IndexError, TypeError, AttributeError, BadZipFile, ParseError) as exc:
        state, error = "blocked", str(exc)
    else:
        state, error = "indexed", None

    finish_event(queue, event_id, state, error)
    return {**result, "state": state, "error": error}


def run_worker(root: Path, golden: Path, retry_event: str | None = None, *, load_rows=clause_rows) -> dict:
    items = []
    with closing(inbox(inbox_path(root))) as queue:
        if retry_event is None:
            events = queue.execute(
                "SELECT event_id, payload FROM inbox WHERE state='pending' ORDER BY rowid"
            ).fetchall()
        else:
            row = queue.execute(
                "SELECT event_id, payload, state FROM inbox WHERE event_id=?", (retry_event,)
            ).fetchone()
            if row is None:
                raise ValueError(f"Unknown event {retry_event}")
            events = [row[:2]] if row[2] != "indexed" else []
        if events:
            with closing(open_index(root)) as conn:
                for event_id, payload in events:
                    try:
                        item = process_event(queue, conn, root, golden, event_id, payload, load_rows=load_rows)
                    except sqlite3.Error as exc:
                        item = {"event_id": event_id, "state": "pending", "error": str(exc)}
                    items.append(item)
    return {"processed": len(items), "failed": sum(item["state"] != "indexed" for item in items), "items": items}
