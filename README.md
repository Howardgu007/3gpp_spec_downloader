# 3GPP Spec Downloader & Clause Retrieval

A **versioned 3GPP specification service**: subscribe to official Release-17 specs,
validate every download, index clauses into SQLite FTS5, gate each new version behind a
golden regression suite, and expose versioned clause search over **MCP**.

Every retrieved clause carries full provenance — `spec_id / release / version / clause /
document / document_sha256 / source_url` — so downstream agents can audit what they cite.

## Architecture

```mermaid
flowchart TD
    A["3GPP official archive"] --> B["Watcher<br/>poll & select version"]
    B --> C["Download & validate<br/>ZIP CRC / SHA-256 / path"]
    C --> D["Outbox<br/>version event"]
    D --> E["HMAC-signed Webhook<br/>(±300s window)"]
    E --> F["Subscriber inbox<br/>verify signature + dedupe"]
    F --> G["Worker<br/>parse DOCX → clauses"]
    G --> H[("SQLite FTS5<br/>clauses")]

    H --> I{"Golden regression"}
    I -->|"pass"| J["Approve + activate version"]
    I -->|"fail"| K["Keep previous active version"]

    J --> L["MCP server<br/>search_3gpp_clauses"]
    K --> L
    L --> M["Client<br/>exact clause / keyword / active version"]
```

## Pipeline stages

| Stage | Responsibility |
| --- | --- |
| **Subscribe** | Poll a spec + release, select versions (highest first, then ascending), persist a fixed-version schedule. |
| **Download & validate** | Resume with `Range`/`If-Range`, check ZIP CRC + boundary paths + per-file SHA-256, keep a manifest for re-verification. |
| **Deliver** | Persist a version event to an outbox, deliver via an HMAC-signed webhook (timestamp + body), dedupe by `event_id` in the inbox for at-least-once idempotency. |
| **Index** | Parse DOCX headings → numbered clauses (plus simple tables) into SQLite FTS5. |
| **Query** | Exact clause-number lookup (`COLLATE NOCASE`) or keyword FTS5 (`MATCH`, title-first, BM25 3.0/1.0). |
| **Publish** | Worker re-verifies the source, builds a *candidate* index, runs the golden regression suite inside one transaction, then commits `approved_versions` and the `active_versions` pointer — or rolls back and keeps the old active version. |
| **Serve** | `search_3gpp_clauses` over MCP (Streamable HTTP), with `version` and `active` scopes and structured errors. |

## Version governance

- A new version only becomes *active* after its candidate index passes the golden
  regression suite; on failure the previous active version keeps serving.
- Historical versions remain queryable by full version.
- Reads of the active pointer and its clauses share one SQLite transaction, so a request
  never sees a half-switched version.

## Repository layout

```
5GC_Agent_3GPP_SpecSync_v0.1/
  ingestion/     downloader, version watcher, webhook subscriber
  spec_rag/      DOCX clause parser, FTS5 index & query, worker, gate, MCP server
  tests/         download / subscription / retrieval tests (+ golden suites)
  docs/          requirement, implementation and test-case specs
deploy/          Dockerfile, compose.yaml, bootstrap, serve, smoke
.githooks/       pre-push regression runner
```

## Getting started

Python 3.10+ with SQLite FTS5. First run needs access to the 3GPP archive.

```bash
cd 5GC_Agent_3GPP_SpecSync_v0.1
data_root="$HOME/.local/share/3gpp-rag"

python3 -m ingestion.download_specs --root "$data_root" download \
  --spec 23.502 --release 17 --version 17.15.0
python3 -m spec_rag --root "$data_root" index --spec 23.502 --version 17.15.0
python3 -m spec_rag --root "$data_root" search \
  --spec 23.502 --version 17.15.0 --query '4.2.2.2.2'
```

Verified sample: TS 23.502 V17.15.0 → **859 index records**, exact hit on
`4.2.2.2.2 General Registration`.

## Testing

The [PR regression workflow](.github/workflows/ci.yml) runs the core and MCP
contract suites on Python 3.12 for pull requests to `main` and pushes to
`main`. It uses synthetic archives and local test fixtures. Run the same
checks from the repository root with:

```bash
cd 5GC_Agent_3GPP_SpecSync_v0.1
python3 -m pip install -r requirements-mcp.txt
python3 -B -m unittest discover -s tests -v
python3 -B -m unittest discover -s tests_mcp -v
```

The official-archive and Docker checks use the separate demo commands above.

## Related

Hybrid retrieval (dense vectors + RRF) and the clause-level evaluation benchmark live in
the companion repository
[`Howardgu007/5GC_troubleshooting_agent`](https://github.com/Howardgu007/5GC_troubleshooting_agent).

## License

[MIT](LICENSE)
