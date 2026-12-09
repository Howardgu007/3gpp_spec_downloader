#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
export SPEC_MCP_PORT="${SPEC_MCP_PORT:-18765}"
compose=(docker compose --project-name "spec-smoke-$$-$RANDOM")

cleanup() {
    local status=$?
    if (( status != 0 )); then
        "${compose[@]}" logs --no-color >&2 || true
    fi
    "${compose[@]}" down --volumes >/dev/null || true
}
docker version --format '{{.Server.Version}}'
trap cleanup EXIT

query() {
    "${compose[@]}" exec -T query python -m spec_rag.mcp_smoke \
        --url "http://127.0.0.1:${SPEC_MCP_PORT}/mcp"
}

"${compose[@]}" up -d --build --wait --wait-timeout 420 query
query

# Replace only the query container, keeping the initialized volume and skipping the bootstrap.
"${compose[@]}" up -d --no-deps --force-recreate --wait --wait-timeout 90 query
query

published=$("${compose[@]}" port query "$SPEC_MCP_PORT")
[[ "$published" == "127.0.0.1:$SPEC_MCP_PORT" ]]
curl --noproxy '*' --silent --show-error --max-time 8 --output /dev/null "http://127.0.0.1:$SPEC_MCP_PORT/mcp"
container=$("${compose[@]}" ps -q query)
volume_writable=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/var/lib/spec-sync"}}{{.RW}}{{end}}{{end}}' "$container")
[[ "$volume_writable" == "false" ]]

# Exercise the existing rollback case against an isolated synthetic index.
"${compose[@]}" exec -T query python -m unittest discover -s tests -p test_spec_worker.py \
    -k failed_regression_rolls_back_and_leaves_active_version -v

printf '%s\n' 'PASS cold start, persistence, read-only exposure, and candidate rollback'
