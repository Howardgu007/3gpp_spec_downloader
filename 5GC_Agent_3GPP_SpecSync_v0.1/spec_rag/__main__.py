"""Index or query a downloaded 3GPP specification version."""

import argparse
import json
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from ingestion.download_specs import SpecVersion, extracted_ok, load_json, manifest_path
from .docx import CLAUSE_ID, parse_docx


CREATE_INDEX = """
CREATE VIRTUAL TABLE IF NOT EXISTS clauses USING fts5(
    title, body, clause UNINDEXED, spec_id UNINDEXED, release UNINDEXED,
    version UNINDEXED, source_url UNINDEXED, document UNINDEXED, document_sha256 UNINDEXED
)
"""
TERMS = re.compile(r"[^\W_]+")


def index_path(root: Path) -> Path:
    return root / "data" / "index" / "spec_clauses.sqlite3"


def index_version(root: Path, spec: str, version: str) -> dict:
    key = f"{spec}@{version}"
    manifest = load_json(manifest_path(root), {"specifications": {}})
    row = manifest["specifications"].get(key)
    if not row or row.get("status") != "complete":
        raise ValueError(f"No completed download for {key}")

    entry = SpecVersion(spec, version, row["filename"], row["source_url"])
    entry.validate()
    directory = root / "data" / "raw" / "3gpp" / spec / version / "extracted"
    if (
        directory.relative_to(root).as_posix() != row["extracted_path"]
        or not directory.resolve().is_relative_to(root)
        or not extracted_ok(directory, row["files"])
    ):
        raise ValueError(f"Extracted files do not match the manifest for {key}")

    rows = []
    for document in row["files"]:
        name = document["path"]
        if Path(name).suffix.lower() != ".docx":
            continue
        for clause in parse_docx(directory / name):
            rows.append((
                clause.title, clause.text, clause.number, spec, entry.release,
                version, entry.source_url, name, document["sha256"],
            ))
    if not rows:
        raise ValueError(f"No DOCX clauses found for {key}")

    database = index_path(root)
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute(CREATE_INDEX)
        conn.execute("DELETE FROM clauses WHERE spec_id=? AND version=?", (spec, version))
        conn.executemany("INSERT INTO clauses VALUES (?,?,?,?,?,?,?,?,?)", rows)
    return {"spec_id": spec, "release": entry.release, "version": version, "clauses": len(rows)}


def search_version(root: Path, spec: str, version: str, query: str, limit: int) -> list[dict]:
    database = index_path(root)
    if not database.is_file():
        raise ValueError("Clause index missing; run index first")
    terms = list(dict.fromkeys(TERMS.findall(query.casefold())))
    if not 1 <= len(terms) <= 32:
        raise ValueError("Search requires between 1 and 32 distinct terms")
    if not 1 <= limit <= 50:
        raise ValueError("Limit must be between 1 and 50")

    columns = "spec_id, release, version, clause, title, source_url, document, document_sha256"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        exists = conn.execute(
            "SELECT 1 FROM clauses WHERE spec_id=? AND version=? LIMIT 1", (spec, version)
        ).fetchone()
        if exists is None:
            raise ValueError(f"Version is not indexed: {spec}@{version}")
        if CLAUSE_ID.fullmatch(query.strip()):
            hits = conn.execute(
                f"""SELECT {columns}, substr(body, 1, 700) AS excerpt
                    FROM clauses WHERE spec_id=? AND version=? AND clause=? COLLATE NOCASE
                    ORDER BY document, rowid LIMIT ?""",
                (spec, version, query.strip(), limit),
            )
        else:
            expression = " AND ".join(f'"{term}"' for term in terms)
            hits = conn.execute(
                f"""SELECT {columns}, snippet(clauses, 1, '', '', ' … ', 32) AS excerpt
                    FROM clauses WHERE clauses MATCH ? AND spec_id=? AND version=?
                    ORDER BY bm25(clauses, 3.0, 1.0), clause, document, rowid LIMIT ?""",
                (expression, spec, version, limit),
            )
        return [dict(hit) for hit in hits]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    commands = parser.add_subparsers(dest="command", required=True)
    index = commands.add_parser("index", help="Index a completed version from the download manifest")
    search = commands.add_parser("search", help="Search exact clause IDs or English keywords")
    for command in (index, search):
        command.add_argument("--spec", required=True)
        command.add_argument("--version", required=True)
    search.add_argument("--query", required=True)
    search.add_argument("--limit", type=int, default=5)
    args = parser.parse_args(argv)

    root = args.root.resolve()
    try:
        if args.command == "index":
            result = index_version(root, args.spec, args.version)
        else:
            result = {"hits": search_version(root, args.spec, args.version, args.query, args.limit)}
    except (OSError, ValueError, KeyError, IndexError, BadZipFile, ParseError, sqlite3.Error) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
