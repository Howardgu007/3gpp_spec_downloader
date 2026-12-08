"""Versioned clause storage and approved-version reads."""

import hashlib
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from time import monotonic

from ingestion.download_specs import SpecVersion, extracted_ok, load_json, manifest_path, sha256
from .docx import CLAUSE_ID, parse_docx


CREATE_INDEX = """
CREATE VIRTUAL TABLE IF NOT EXISTS clauses USING fts5(
    title, body, clause UNINDEXED, spec_id UNINDEXED, release UNINDEXED,
    version UNINDEXED, source_url UNINDEXED, document UNINDEXED, document_sha256 UNINDEXED
);
CREATE TABLE IF NOT EXISTS approved_versions(
    spec_id TEXT NOT NULL, release INTEGER NOT NULL, version TEXT NOT NULL,
    archive_sha256 TEXT NOT NULL, regression_id TEXT NOT NULL, clause_count INTEGER NOT NULL,
    PRIMARY KEY(spec_id, release, version)
);
CREATE TABLE IF NOT EXISTS active_versions(
    spec_id TEXT NOT NULL, release INTEGER NOT NULL, version TEXT NOT NULL,
    PRIMARY KEY(spec_id, release),
    FOREIGN KEY (spec_id, release, version) REFERENCES approved_versions
);
CREATE TABLE IF NOT EXISTS indexed_events(
    event_id TEXT PRIMARY KEY NOT NULL,
    spec_id TEXT NOT NULL, release INTEGER NOT NULL, version TEXT NOT NULL,
    FOREIGN KEY (spec_id, release, version) REFERENCES approved_versions
);
"""
TERMS = re.compile(r"[^\W_]+")
HIT_COLUMNS = "spec_id, release, version, clause, title, source_url, document, document_sha256"


class SourcePending(ValueError):
    """The watcher has yet to finish the artifact manifest."""


class IndexUnavailable(ValueError):
    """The clause database is missing or does not contain an index."""


class VersionNotIndexed(ValueError):
    """The requested full version has no indexed clauses."""


class NoActiveVersion(ValueError):
    """The requested Release has no approved active version."""


def index_path(root: Path) -> Path:
    return root / "data" / "index" / "spec_clauses.sqlite3"


def open_index(root: Path) -> sqlite3.Connection:
    path = index_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        tables = conn.execute(
            """SELECT COUNT(*) FROM sqlite_master WHERE type='table'
               AND name IN ('clauses', 'approved_versions', 'active_versions', 'indexed_events')"""
        ).fetchone()[0]
        if tables != 4:
            conn.executescript("BEGIN IMMEDIATE;\n" + CREATE_INDEX + "\nCOMMIT;")
    except sqlite3.Error:
        conn.close()
        raise
    return conn


def load_source(root: Path, spec: str, version: str) -> tuple[SpecVersion, dict]:
    key = f"{spec}@{version}"
    manifest = load_json(manifest_path(root), {"specifications": {}})
    row = manifest["specifications"].get(key)
    if not row or row.get("status") != "complete":
        raise SourcePending(f"No completed download for {key}")
    entry = SpecVersion(spec, version, row["filename"], row["source_url"])
    entry.validate()
    return entry, row


def version_directory(root: Path, entry: SpecVersion) -> Path:
    return root / "data" / "raw" / "3gpp" / entry.spec_id / entry.version


def verify_archive(root: Path, entry: SpecVersion, row: dict) -> None:
    archive = version_directory(root, entry) / entry.filename
    if (
        archive.relative_to(root).as_posix() != row.get("archive_path")
        or archive.is_symlink()
        or not archive.resolve().is_relative_to(root.resolve())
        or not archive.is_file()
        or sha256(archive) != row.get("sha256")
    ):
        raise ValueError(f"Archive does not match the manifest for {entry.spec_id}@{entry.version}")


def verify_extraction(root: Path, entry: SpecVersion, row: dict) -> Path:
    directory = version_directory(root, entry) / "extracted"
    if (
        directory.relative_to(root).as_posix() != row["extracted_path"]
        or not directory.resolve().is_relative_to(root.resolve())
        or not extracted_ok(directory, row["files"])
    ):
        raise ValueError(f"Extracted files do not match the manifest for {entry.spec_id}@{entry.version}")
    return directory


def clause_rows(root: Path, entry: SpecVersion, row: dict) -> list[tuple]:
    directory = verify_extraction(root, entry, row)
    rows = []
    for document in row["files"]:
        name = document["path"]
        if Path(name).suffix.lower() != ".docx":
            continue
        path = directory / name
        content = path.read_bytes()
        if len(content) != document["bytes"] or hashlib.sha256(content).hexdigest() != document["sha256"]:
            raise ValueError(f"DOCX changed after manifest verification: {name}")
        for clause in parse_docx(path, content=content):
            rows.append((
                clause.title, clause.text, clause.number, entry.spec_id, entry.release,
                entry.version, entry.source_url, name, document["sha256"],
            ))
    if not rows:
        raise ValueError(f"No DOCX clauses found for {entry.spec_id}@{entry.version}")
    return rows


def replace_clauses(conn: sqlite3.Connection, entry: SpecVersion, rows: list[tuple]) -> None:
    conn.execute("DELETE FROM clauses WHERE spec_id=? AND version=?", (entry.spec_id, entry.version))
    conn.executemany("INSERT INTO clauses VALUES (?,?,?,?,?,?,?,?,?)", rows)


def approved_version(conn: sqlite3.Connection, entry: SpecVersion) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM approved_versions WHERE spec_id=? AND release=? AND version=?",
        (entry.spec_id, entry.release, entry.version),
    ).fetchone()


def check_approval_hash(entry: SpecVersion, approved: sqlite3.Row, archive_hash: str | None) -> None:
    if approved["archive_sha256"] != archive_hash:
        raise ValueError(f"Archive hash conflicts with approved {entry.spec_id}@{entry.version}")


def index_version(root: Path, spec: str, version: str) -> dict:
    entry, row = load_source(root, spec, version)
    with closing(open_index(root)) as conn:
        approval = approved_version(conn, entry)
        if approval is None:
            rows = clause_rows(root, entry, row)
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                approval = approved_version(conn, entry)
                if approval is None:
                    replace_clauses(conn, entry, rows)
        if approval is not None:
            check_approval_hash(entry, approval, row.get("sha256"))
            verify_archive(root, entry, row)
            verify_extraction(root, entry, row)
            count = approval["clause_count"]
        else:
            count = len(rows)
    return {"spec_id": spec, "release": entry.release, "version": version, "clauses": count}


def search_terms(query: str) -> list[str]:
    terms = list(dict.fromkeys(TERMS.findall(query.casefold())))
    if not 1 <= len(terms) <= 32:
        raise ValueError("Search requires between 1 and 32 distinct terms")
    return terms


def query_clauses(conn: sqlite3.Connection, spec: str, version: str, query: str, limit: int) -> list[dict]:
    terms = search_terms(query)
    if not 1 <= limit <= 50:
        raise ValueError("Limit must be between 1 and 50")

    exists = conn.execute(
        "SELECT 1 FROM clauses WHERE spec_id=? AND version=? LIMIT 1", (spec, version)
    ).fetchone()
    if exists is None:
        raise VersionNotIndexed(f"Version is not indexed: {spec}@{version}")
    if CLAUSE_ID.fullmatch(query.strip()):
        hits = conn.execute(
            f"""SELECT {HIT_COLUMNS}, substr(body, 1, 700) AS excerpt
                FROM clauses WHERE spec_id=? AND version=? AND clause=? COLLATE NOCASE
                ORDER BY document, rowid LIMIT ?""",
            (spec, version, query.strip(), limit),
        )
    else:
        expression = " AND ".join(f'"{term}"' for term in terms)
        title_query = " ".join(query.split())
        hits = conn.execute(
            f"""SELECT {HIT_COLUMNS}, snippet(clauses, 1, '', '', ' … ', 32) AS excerpt
                FROM clauses WHERE clauses MATCH ? AND spec_id=? AND version=?
                ORDER BY CASE WHEN title = ? COLLATE NOCASE THEN 0 ELSE 1 END,
                         bm25(clauses, 3.0, 1.0), clause, document, rowid LIMIT ?""",
            (expression, spec, version, title_query, limit),
        )
    return [dict(hit) for hit in hits]


def open_reader(root: Path, *, max_seconds: float | None = None) -> sqlite3.Connection:
    database = index_path(root)
    if not database.is_file():
        raise IndexUnavailable("Clause index missing; run index first")
    deadline = monotonic() + max_seconds if max_seconds is not None else None
    timeout = 5.0 if max_seconds is None else min(0.25, max_seconds)
    conn = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout)
    conn.row_factory = sqlite3.Row
    if deadline is not None:
        conn.set_progress_handler(lambda: monotonic() >= deadline, 1000)
        try:
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='clauses'"
            ).fetchone()
            if table is None:
                raise IndexUnavailable("Clause index schema missing")
        except (sqlite3.Error, IndexUnavailable):
            conn.close()
            raise
    return conn


def active_version(conn: sqlite3.Connection, spec: str, release: int) -> str | None:
    row = conn.execute(
        "SELECT version FROM active_versions WHERE spec_id=? AND release=?", (spec, release)
    ).fetchone()
    return row["version"] if row is not None else None


def search_version(
    root: Path, spec: str, version: str, query: str, limit: int, *, max_seconds: float | None = None,
) -> list[dict]:
    with closing(open_reader(root, max_seconds=max_seconds)) as conn:
        return query_clauses(conn, spec, version, query, limit)


def search_active(
    root: Path, spec: str, release: int, query: str, limit: int, *, max_seconds: float | None = None,
) -> dict:
    missing = f"No active version for {spec} Release {release}"
    if not index_path(root).is_file():
        raise IndexUnavailable(missing)
    with closing(open_reader(root, max_seconds=max_seconds)) as conn, conn:
        conn.execute("BEGIN")
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='active_versions'"
        ).fetchone()
        version = active_version(conn, spec, release) if has_table else None
        if version is None:
            raise NoActiveVersion(missing)
        return {
            "spec_id": spec, "release": release, "version": version,
            "hits": query_clauses(conn, spec, version, query, limit),
        }
