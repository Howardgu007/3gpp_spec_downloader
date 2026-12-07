"""Index or query a downloaded 3GPP specification version."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from .index import index_version, search_active, search_version
from .worker import run_worker


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    commands = parser.add_subparsers(dest="command", required=True)
    index = commands.add_parser("index", help="Index a completed version from the download manifest")
    index.add_argument("--spec", required=True)
    index.add_argument("--version", required=True)

    search = commands.add_parser("search", help="Search exact clause IDs or English keywords")
    search.add_argument("--spec", required=True)
    scope = search.add_mutually_exclusive_group(required=True)
    scope.add_argument("--version")
    scope.add_argument("--active", action="store_true", help="Use the approved active version")
    search.add_argument("--release", type=int, help="Required with --active")
    search.add_argument("--query", required=True)
    search.add_argument("--limit", type=int, default=5)

    worker = commands.add_parser("worker", help="Process pending specification events")
    worker.add_argument("--once", action="store_true", required=True)
    worker.add_argument("--retry-event", metavar="EVENT_ID")
    worker.add_argument("--golden-dir", type=Path, default=Path(__file__).resolve().parents[1] / "tests" / "golden")
    args = parser.parse_args(argv)
    if args.command == "search" and args.active != (args.release is not None):
        parser.error("--release is required with --active and must be omitted with --version")

    root = args.root.resolve()
    exit_code = 0
    try:
        if args.command == "index":
            result = index_version(root, args.spec, args.version)
        elif args.command == "worker":
            result = run_worker(root, args.golden_dir, args.retry_event)
            exit_code = int(bool(result["failed"]))
        elif args.active:
            result = search_active(root, args.spec, args.release, args.query, args.limit)
        else:
            result = {"hits": search_version(root, args.spec, args.version, args.query, args.limit)}
    except (OSError, ValueError, KeyError, IndexError, BadZipFile, ParseError, sqlite3.Error) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
