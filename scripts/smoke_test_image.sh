#!/usr/bin/env bash
# Start a built image and check that it actually runs: the API answers, the
# web UI is served and the tools the downloads need are inside.
#
# Usage: scripts/smoke_test_image.sh IMAGE
set -euo pipefail

image=${1:?usage: $0 IMAGE}
name=yubal-smoke-$$
port=${SMOKE_PORT:-18000}

# Volumes, not bind mounts: the entrypoint chowns them to PUID, which the
# host user may then be unable to delete
cleanup() {
    docker rm -f "$name" >/dev/null 2>&1 || true
    docker volume rm "$name-config" "$name-data" >/dev/null 2>&1 || true
}
trap cleanup EXIT

fail() {
    echo "FAIL: $*" >&2
    echo "--- container logs ---" >&2
    docker logs "$name" >&2 || true
    exit 1
}

docker run -d --name "$name" -p "$port:8000" \
    -v "$name-config:/app/config" -v "$name-data:/app/data" \
    "$image" >/dev/null

echo "waiting for /api/health"
for _ in $(seq 1 60); do
    if [ "$(docker inspect -f '{{.State.Running}}' "$name")" != true ]; then
        fail "container exited"
    fi
    if curl -fs "http://localhost:$port/api/health" | grep -q '"healthy"'; then
        break
    fi
    sleep 2
done
curl -fs "http://localhost:$port/api/health" | grep -q '"healthy"' \
    || fail "/api/health did not report healthy within 120s"
echo "ok: api healthy"

curl -fs "http://localhost:$port/" | grep -qi '<div id="root"' \
    || fail "web UI is not served at /"
echo "ok: web UI served"

curl -fs "http://localhost:$port/api/subscriptions" >/dev/null \
    || fail "/api/subscriptions failed (database?)"
echo "ok: database reachable"

docker exec "$name" python -c "import yubal, yubal_api, yt_dlp, ytmusicapi" \
    || fail "python packages missing from the venv"
echo "ok: python packages import"

for tool in ffmpeg ffprobe; do
    docker exec "$name" "$tool" -version >/dev/null || fail "$tool missing"
done
echo "ok: ffmpeg and ffprobe"

if [ "$(docker image inspect -f '{{.Architecture}}' "$image")" = amd64 ]; then
    docker exec "$name" rsgain --version >/dev/null || fail "rsgain missing"
    echo "ok: rsgain"
fi

echo "smoke test passed for $image"
