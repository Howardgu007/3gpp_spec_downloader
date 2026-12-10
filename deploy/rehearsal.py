"""Seed and probe a disposable, synthetic target for the image rollback rehearsal."""

import argparse
import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp.shared.exceptions import MCPError

from ingestion.download_specs import download
from ingestion.spec_subscriber import enqueue, inbox_path
from ingestion.spec_watcher import event_for
from spec_rag.mcp_smoke import smoke
from spec_rag.worker import run_worker


def seed(root: Path, fixture: Path):
    # Reuse the test archive and transport. Never download or seed into an existing corpus.
    from test_spec_ingestion import Client, candidate, zipped
    from test_spec_rag import synthetic_docx

    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    if any(data.iterdir()):
        raise RuntimeError("The synthetic rehearsal requires an empty data directory")
    entry = candidate("hf0")
    with TemporaryDirectory() as temp:
        doc = Path(temp) / entry.filename.replace(".zip", ".docx")
        synthetic_docx(doc, "synthetic image rollback")
        record = download(Client(zipped(doc.name, doc.read_bytes())), root, entry)
    event = event_for(record)
    enqueue(inbox_path(root), json.dumps(event))
    result = run_worker(root, Path("tests/golden"), retry_event=event["event_id"])
    if result["processed"] != 1 or result["failed"]:
        raise RuntimeError(f"Synthetic baseline did not pass the publication gate: {result}")
    fixture.write_text(json.dumps(record), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("seed", "probe", "reject-http"))
    args = parser.parse_args()
    root = Path(os.environ["SPEC_DATA_ROOT"])
    fixture = root / "data" / "smoke-baseline.json"
    if args.action == "seed":
        seed(root, fixture)
        return
    url = f"http://127.0.0.1:{os.environ['SPEC_MCP_PORT']}/mcp"
    baseline = json.loads(fixture.read_text(encoding="utf-8"))
    if args.action == "probe":
        print(json.dumps(asyncio.run(smoke(url, baseline)), sort_keys=True))
        return
    try:
        asyncio.run(smoke(url, baseline))
    except* MCPError:
        print("PASS the reachable HTTP candidate was rejected by MCP")
    else:
        raise RuntimeError("The invalid candidate passed the MCP readiness probe")


if __name__ == "__main__":
    main()
