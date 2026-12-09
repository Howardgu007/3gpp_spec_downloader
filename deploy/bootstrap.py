"""Seed the Docker volume through the existing download and approval pipeline."""

import json
import os
from pathlib import Path

from ingestion.download_specs import ArchiveClient, SpecVersion, download, load_json
from ingestion.spec_subscriber import enqueue, inbox_path
from ingestion.spec_watcher import event_for
from spec_rag.index import search_active, search_version
from spec_rag.worker import run_worker

BASELINE = Path("docs/benchmarks/3gpp_smoke_manifest.json")
GOLDEN = Path("tests/golden")
SPEC = "23.502"
VERSION = "17.15.0"
CLAUSE = "4.2.2.2.2"


def bootstrap(root: Path, client: ArchiveClient) -> dict:
    expected = load_json(BASELINE)["specifications"][f"{SPEC}@{VERSION}"]
    entry = SpecVersion(SPEC, VERSION, expected["filename"], expected["source_url"])
    record = download(client, root, entry)
    if (record["sha256"], record["files"]) != (expected["sha256"], expected["files"]):
        raise ValueError(f"Downloaded archive or DOCX does not match the pinned {SPEC} V{VERSION} baseline")

    event = event_for(record)
    enqueue(inbox_path(root), json.dumps(event))
    result = run_worker(root, GOLDEN, retry_event=event["event_id"])
    if result["failed"]:
        raise RuntimeError(f"Cannot approve pinned baseline: {result['items']}")

    hits = search_version(root, SPEC, VERSION, CLAUSE, 1)
    hashes = {item["path"]: item["sha256"] for item in expected["files"]}
    if not hits or hits[0]["document_sha256"] != hashes.get(hits[0]["document"]):
        raise RuntimeError(f"Pinned clause {CLAUSE} could not be verified in the index")
    active = search_active(root, SPEC, entry.release, CLAUSE, 1)
    return {"spec_id": SPEC, "pinned_version": VERSION, "active_version": active["version"], "clause": CLAUSE}


if __name__ == "__main__":
    root = Path(os.environ["SPEC_DATA_ROOT"])
    print(json.dumps(bootstrap(root, ArchiveClient())))
