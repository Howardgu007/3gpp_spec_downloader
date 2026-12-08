"""Expose the existing 3GPP clause index through one read-only MCP tool."""

import argparse
import logging
import sqlite3
from pathlib import Path
from time import monotonic
from typing import Annotated, Literal

import uvicorn
from anyio import to_thread
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .index import (
    IndexUnavailable, NoActiveVersion, VersionNotIndexed, search_active, search_terms, search_version,
)


LOGGER = logging.getLogger(__name__)
TOOL_NAME = "search_3gpp_clauses"
READ_TIMEOUT = 2.0
SpecID = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9]{2}\.[0-9]{3}$", max_length=6)]
Version = Annotated[str, StringConstraints(
    strict=True, pattern=r"^[1-9][0-9]{0,8}\.[0-9]+\.[0-9]+$", max_length=32,
)]
Release = Annotated[int, Field(strict=True, ge=1, le=999_999_999)]


class VersionScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["version"]
    version: Version


class ActiveScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["active"]
    release: Release


Scope = Annotated[VersionScope | ActiveScope, Field(discriminator="mode")]


class ClauseHit(BaseModel):
    spec_id: str
    release: int
    version: str
    clause: str
    title: str
    excerpt: str
    source_url: str
    document: str
    document_sha256: str


class SearchResult(BaseModel):
    schema_version: Literal[1] = 1
    spec_id: str
    release: int
    resolved_version: str
    hits: list[ClauseHit]


class SearchBudget:
    """Process-wide limits, accessed from the server's event loop."""

    def __init__(self, max_in_flight: int, rate_per_minute: int, burst: int):
        self.max_in_flight = max_in_flight
        self.refill_per_second = rate_per_minute / 60
        self.burst = burst
        self.tokens = float(burst)
        self.updated_at = monotonic()
        self.in_flight = 0

    def acquire(self):
        now = monotonic()
        self.tokens = min(self.burst, self.tokens + (now - self.updated_at) * self.refill_per_second)
        self.updated_at = now
        if self.tokens < 1 or self.in_flight >= self.max_in_flight:
            raise ToolError("TEMPORARILY_UNAVAILABLE: Local search capacity reached. Retry later.")
        self.tokens -= 1
        self.in_flight += 1

    def release(self):
        self.in_flight -= 1


def read_clauses(root: Path, spec_id: str, scope: Scope, query: str, limit: int) -> SearchResult:
    try:
        search_terms(query)
        if isinstance(scope, VersionScope):
            version = scope.version
            release = int(version.split(".", 1)[0])
            hits = search_version(root, spec_id, version, query, limit, max_seconds=READ_TIMEOUT)
        else:
            active = search_active(root, spec_id, scope.release, query, limit, max_seconds=READ_TIMEOUT)
            version, release, hits = active["version"], active["release"], active["hits"]
    except VersionNotIndexed as exc:
        raise ToolError(f"VERSION_NOT_INDEXED: {exc}") from exc
    except NoActiveVersion as exc:
        raise ToolError(f"NO_ACTIVE_VERSION: {exc}") from exc
    except (IndexUnavailable, OSError) as exc:
        raise ToolError("INDEX_UNAVAILABLE: The clause index is missing or unreadable.") from exc
    except sqlite3.Error as exc:
        code = getattr(exc, "sqlite_errorcode", 0) & 0xff
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_INTERRUPT):
            raise ToolError("TEMPORARILY_UNAVAILABLE: The clause index is busy or timed out.") from exc
        if code in (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB,
                    sqlite3.SQLITE_IOERR, sqlite3.SQLITE_PERM, sqlite3.SQLITE_AUTH):
            raise ToolError("INDEX_UNAVAILABLE: The clause index is missing or unreadable.") from exc
        raise
    except ValueError as exc:
        raise ToolError(f"INVALID_ARGUMENT: {exc}") from exc
    return SearchResult(spec_id=spec_id, release=release, resolved_version=version, hits=hits)


def create_server(root: Path, *, max_in_flight: int = 4, rate_per_minute: int = 120, burst: int = 20) -> MCPServer:
    server = MCPServer("3GPP Clause Retrieval", version="0.1.0")
    budget = SearchBudget(max_in_flight, rate_per_minute, burst)

    @server.tool(name=TOOL_NAME, annotations=ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False,
    ))
    async def search_3gpp_clauses(
        spec_id: SpecID,
        scope: Scope,
        query: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=512)],
        ctx: Context,
        limit: Annotated[int, Field(strict=True, ge=1, le=50)] = 5,
    ) -> SearchResult:
        """Search 3GPP clauses by ID or English keywords. Results carry the version and source."""
        started = monotonic()
        status = "internal_error"
        resolved = None
        hit_count = None
        acquired = False
        try:
            budget.acquire()
            acquired = True
            result = await to_thread.run_sync(read_clauses, root, spec_id, scope, query, limit)
            status, resolved, hit_count = "ok", result.resolved_version, len(result.hits)
            return result
        except ToolError as exc:
            status = str(exc).partition(":")[0]
            raise
        finally:
            if acquired:
                budget.release()
            LOGGER.info("request_id=%r spec=%s mode=%s version=%s hits=%s status=%s elapsed_ms=%.1f",
                        ctx.request_id, spec_id, scope.mode, resolved, hit_count, status,
                        (monotonic() - started) * 1000)

    return server


def create_app(root: Path, *, port: int = 8765):
    hosts = [f"127.0.0.1:{port}", f"localhost:{port}"]
    security = TransportSecuritySettings(
        allowed_hosts=hosts,
        allowed_origins=[f"http://{host}" for host in hosts],
    )
    return create_server(root).streamable_http_app(
        stateless_http=True, json_response=True, transport_security=security, max_request_body_size=64 * 1024,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Root used by the 3GPP index worker")
    parser.add_argument("--host", choices=("127.0.0.1",), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run(create_app(args.root.resolve(), port=args.port), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
