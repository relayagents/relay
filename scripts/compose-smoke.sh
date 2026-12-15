#!/usr/bin/env bash
# With no argument, build the checkout. CI passes the tag of the image it just built.
set -euo pipefail
cd "$(dirname "$0")/.."
project="relay-smoke-$(python3 -c 'import uuid; print(uuid.uuid4().hex[:12])')"
image=${1:-"$project:local"}
built=false

compose() {
    # Ignore the developer's .env, compose overrides, model keys and Slack settings.
    env -i HOME="$HOME" PATH="$PATH" DOCKER_CONFIG="${DOCKER_CONFIG:-$HOME/.docker}" \
        DOCKER_HOST="${DOCKER_HOST:-}" DOCKER_CONTEXT="${DOCKER_CONTEXT:-}" \
        POSTGRES_PASSWORD=smoke REDIS_PASSWORD=smoke RELAY_IMAGE="$image" \
        RELAY_EXTRACTION_MODEL=keyword RELAY_EMBEDDING_MODEL= \
        docker compose -p "$project" --env-file /dev/null \
        -f docker-compose.yml -f tests/compose.smoke.yml "$@"
}

cleanup() {
    status=$?
    if (( status != 0 )); then
        compose ps -a || true
        compose logs --no-color --tail 100 || true
    fi
    compose down --volumes --timeout 10
    if [[ $built == true ]]; then
        docker image rm "$image" >/dev/null
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ -z ${1:-} ]]; then
    compose build relay-api
    built=true
fi
compose pull --policy missing postgres redis
compose up --wait --wait-timeout 150 --no-build --pull never relay-api relay-workers
compose cp fixtures/transcript_sample.json relay-api:/tmp/transcript.json
compose exec -T relay-api python - < tests/compose_smoke.py
