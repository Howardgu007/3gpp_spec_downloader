"""Evaluate version-scoped retrieval assertions before approval."""

import json
import sqlite3
from pathlib import Path

from ingestion.download_specs import SpecVersion
from .docx import CLAUSE_ID
from .index import query_clauses


def regression_suite(directory: Path, entry: SpecVersion) -> dict:
    scope = f"{entry.spec_id}-rel{entry.release}"
    override = directory / f"{scope}-{entry.version}.json"
    path = override if override.is_file() else directory / f"{scope}.json"
    try:
        suite = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"No regression suite for {entry.spec_id}@{entry.version}") from exc
    except ValueError as exc:
        raise ValueError(f"Invalid regression suite {path.name}: {exc}") from exc
    if not isinstance(suite, dict) or not isinstance(suite.get("id"), str) or not suite["id"].strip():
        raise ValueError(f"Missing suite ID in {path.name}")
    if not isinstance(suite.get("cases"), list) or not suite["cases"]:
        raise ValueError(f"Missing regression cases in {path.name}")

    modes, ids = set(), set()
    for case in suite["cases"]:
        if not isinstance(case, dict) or not isinstance(case.get("id"), str) or not case["id"].strip():
            raise ValueError(f"Missing case ID in {path.name}")
        case_id, query, limit = case["id"], case.get("query"), case.get("top_k")
        if case_id in ids or not isinstance(query, str) or not query.strip() or type(limit) is not int:
            raise ValueError(f"Invalid query, Top-K or duplicate ID in regression {case_id}")
        ids.add(case_id)
        if "title" in case and (not isinstance(case["title"], str) or not case["title"].strip()):
            raise ValueError(f"Invalid title expectation in regression {case_id}")
        if case.get("empty") is True and "clause" not in case and "title" not in case:
            modes.add("empty")
        elif "empty" not in case and isinstance(case.get("clause"), str) and CLAUSE_ID.fullmatch(case["clause"]):
            modes.add("exact" if CLAUSE_ID.fullmatch(query.strip()) else "keyword")
        else:
            raise ValueError(f"Invalid expectation in regression {case_id}")
    if modes != {"exact", "keyword", "empty"}:
        raise ValueError(f"Suite {suite['id']} requires exact, keyword and empty-result regressions")
    return suite


def verify_regressions(conn: sqlite3.Connection, entry: SpecVersion, source: dict, suite: dict) -> None:
    documents = {doc["path"]: doc["sha256"] for doc in source["files"]}
    for case in suite["cases"]:
        try:
            hits = query_clauses(conn, entry.spec_id, entry.version, case["query"], case["top_k"])
        except ValueError as exc:
            raise ValueError(f"Regression {case['id']}: {exc}") from exc
        if case.get("empty"):
            matched = not hits
        else:
            matched = any(
                hit["clause"] == case["clause"]
                and ("title" not in case or hit["title"] == case["title"])
                for hit in hits
            )
        if not matched:
            actual = [hit["clause"] for hit in hits]
            raise ValueError(
                f"Regression {case['id']} failed for {entry.spec_id}@{entry.version}. "
                f"Top {case['top_k']} clauses: {actual}"
            )

        for hit in hits:
            if (
                (hit["spec_id"], hit["release"], hit["version"], hit["source_url"])
                != (entry.spec_id, entry.release, entry.version, entry.source_url)
                or hit["document"] not in documents
                or hit["document_sha256"] != documents[hit["document"]]
                or not hit["excerpt"].strip()
            ):
                raise ValueError(f"Regression {case['id']} returned invalid source evidence")
