#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
image=${1:?Usage: bash deploy/test-rollout.sh LOCAL_IMAGE}
baseline_id=$(docker image inspect --format '{{.Id}}' "$image")
project="spec-cd-$$-$RANDOM-$RANDOM"
probe_container="$project-query"
bad_image="$project-bad:local"
base_tag="$project-base:local"
data_mount="type=volume,src=$project,dst=/var/lib/spec-sync"

cleanup() {
    local status=$?
    if (( status != 0 )); then
        docker logs "$probe_container" >&2 || true
    fi
    docker rm -f "$probe_container" >/dev/null 2>&1 || true
    docker volume rm "$project" >/dev/null || true
    docker image rm "$bad_image" "$base_tag" >/dev/null 2>&1 || true
}
docker volume create "$project" >/dev/null
trap cleanup EXIT

docker run --rm --pull never --network none --read-only --tmpfs /tmp \
    --mount "$data_mount" --env PYTHONPATH=/app/tests "$baseline_id" python -m deploy.rehearsal seed

start_query() {
    docker run -d --pull never --name "$probe_container" --network none --read-only --tmpfs /tmp \
        --mount "$data_mount,readonly" "$1" >/dev/null
    for _ in {1..30}; do
        if docker exec "$probe_container" python -c \
            "import socket; socket.create_connection(('127.0.0.1', 8765), 1).close()" 2>/dev/null; then
            return 0
        fi
        sleep 1
    done
    printf '%s\n' 'The query container never became reachable on TCP.' >&2
    return 1
}

probe_mcp() {
    docker exec "$probe_container" python -m deploy.rehearsal probe
}

start_query "$baseline_id"
before=$(probe_mcp)
printf '%s\n' "$before"

# Leave SQLite read-only and replace only the application process with a reachable HTTP server.
docker tag "$baseline_id" "$base_tag"
docker build --pull=false --build-arg "BASE=$base_tag" -t "$bad_image" - <<'DOCKERFILE'
ARG BASE
FROM ${BASE}
CMD ["python", "-m", "http.server", "8765", "--bind", "127.0.0.1"]
DOCKERFILE
bad_id=$(docker image inspect --format '{{.Id}}' "$bad_image")
[[ "$bad_id" != "$baseline_id" ]]
docker rm -f "$probe_container" >/dev/null
start_query "$bad_id"
docker exec "$probe_container" python -m deploy.rehearsal reject-http

docker rm -f "$probe_container" >/dev/null
start_query "$baseline_id"
[[ "$(docker inspect --format '{{.Image}}' "$probe_container")" == "$baseline_id" ]]
after=$(probe_mcp)
[[ "$before" == "$after" ]]
printf '%s\n' 'PASS rejected a reachable bad image and restored the active version and document SHA-256'
