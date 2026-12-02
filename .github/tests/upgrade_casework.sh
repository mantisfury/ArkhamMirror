#!/usr/bin/env bash
# Run on a Linux Docker host with Node 20+ and Chrome or Chromium installed.
set -euo pipefail
umask 077
source .github/tests/file_worker.sh
previous=ghcr.io/mantisfury/arkhammirror@sha256:06f96da05c1cacb1dced4a75ec7708d961a9af51559dc4ad004ef03c72c43bdc
candidate=${1:-shattered:local}
postgres=${2:-shattered-postgres:local}
export CHROME_PATH=${CHROME_PATH:-$(command -v google-chrome || command -v chromium || command -v chromium-browser)}
test -x "$CHROME_PATH"
random_secret() { od -An -N32 -tx1 /dev/urandom | tr -d ' \n'; }
suffix=$(random_secret)
id=arkham-case-${suffix:0:24}
net=$id-net
pg=$id-pg
app=$id-app
export ARKHAM_TEST_OWNER_PASSWORD=$(random_secret)
db_password=$(random_secret)
signing_secret=$(random_secret)

cleanup() {
    docker rm -fv "$app" "$pg" >/dev/null 2>&1 || true
    stop_worker "$id"
    docker network rm "$net" >/dev/null 2>&1 || true
    docker volume rm "$id-files" >/dev/null 2>&1 || true
    docker volume rm "$id-restored" >/dev/null 2>&1 || true
}
trap cleanup EXIT

healthy() {
    for ((attempt=0; attempt<150; attempt++)); do
        if [[ $(docker inspect --format '{{.State.Health.Status}}' "$1") == healthy ]]; then return; fi
        if [[ $(docker inspect --format '{{.State.Running}}' "$1") != true ]]; then break; fi
        sleep 2
    done
    echo "Container $1 failed to become healthy." >&2
    return 1
}
start_app() {
    local socket=() database=${2:-arkhamdb} files=${3:-$id-files}
    if [[ "$1" == "$candidate" ]]; then
        socket=(-v "$id-socket:/run/arkham-worker:ro")
    fi
    docker run -d "${socket[@]}" --name "$app" --network "$net" --health-interval=2s \
        -e DATABASE_URL="postgresql://arkham:$db_password@database:5432/$database" \
        -e AUTH_SECRET_KEY="$signing_secret" -e ARKHAM_SERVE_SHELL=true \
        -e ARKHAM_OFFLINE_MODE=true -e HF_HUB_OFFLINE=1 \
        -v "$files:/app/data_silo" \
        -v "$PWD/.github/tests/casework_smoke.py:/qa/casework_smoke.py:ro" \
        -v "$PWD/.github/tests/upgrade_casework.py:/qa/upgrade_casework.py:ro" "$1" >/dev/null
    healthy "$app"
}
phase() {
    docker exec -e UPGRADE_STATE -e ARKHAM_TEST_OWNER_PASSWORD -e ARKHAM_TEST_SETUP_TOKEN \
        "$app" python /qa/upgrade_casework.py "$1"
}

docker network create --internal "$net" >/dev/null
docker volume create "$id-files" >/dev/null
docker run -d --name "$pg" --network "$net" --network-alias database \
    -e POSTGRES_DB=arkhamdb -e POSTGRES_USER=arkham -e POSTGRES_PASSWORD="$db_password" \
    --health-cmd='pg_isready -q -h 127.0.0.1 -U arkham -d arkhamdb' --health-interval=2s \
    "$postgres" >/dev/null
start_worker "$id" "$candidate"
healthy "$id-worker"
healthy "$pg"
if [[ ${3:-} == team ]]; then
    start_app "$candidate"
    export ARKHAM_TEST_PASSWORD="$ARKHAM_TEST_OWNER_PASSWORD"
    ARKHAM_TEST_SETUP_TOKEN=$(docker exec "$app" python -m arkham_frame.auth.bootstrap)
    export ARKHAM_TEST_SETUP_TOKEN
    docker exec -i -e ARKHAM_TEST_SETUP_TOKEN -e ARKHAM_TEST_PASSWORD "$app" python - seed < .github/tests/team_smoke.py
    unset ARKHAM_TEST_SETUP_TOKEN
    ip=$(docker inspect --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$app")
    node .github/tests/browser/team.cjs "$ip"
    docker restart "$app" >/dev/null
    healthy "$app"
    docker exec -i -e ARKHAM_TEST_PASSWORD "$app" python - verify < .github/tests/team_smoke.py
    exit 0
fi
start_app "$previous"
ARKHAM_TEST_SETUP_TOKEN=$(docker exec "$app" python -m arkham_frame.auth.bootstrap)
export ARKHAM_TEST_SETUP_TOKEN
UPGRADE_STATE=$(phase seed)
export UPGRADE_STATE
unset ARKHAM_TEST_SETUP_TOKEN
export ARKHAM_TEST_PASSWORD="$ARKHAM_TEST_OWNER_PASSWORD"
docker exec -i -e ARKHAM_TEST_PASSWORD "$app" python - legacy < .github/tests/team_smoke.py
docker stop "$app" >/dev/null
docker rm -v "$app" >/dev/null

# Simulate an old upload with only a filename to identify the format.
docker exec "$pg" psql -U arkham -d arkhamdb -v ON_ERROR_STOP=1 -c \
    "UPDATE arkham_frame.documents SET mime_type=NULL WHERE filename='newer-01.pdf'" >/dev/null
start_app "$candidate"
phase held
docker stop "$app" >/dev/null
project=$(node -p 'JSON.parse(process.env.UPGRADE_STATE).project')
tenant=$(node -p 'JSON.parse(process.env.UPGRADE_STATE).tenant')
docker cp scripts/recover_project_owner.sql "$pg:/tmp/recover_project_owner.sql"
docker exec "$pg" psql -U arkham -d arkhamdb -v record_id="$project" -v tenant_id="$tenant" \
    -f /tmp/recover_project_owner.sql >/dev/null
docker start "$app" >/dev/null
healthy "$app"
phase recovered

# The app and database stay on an internal network with no published ports.
ip=$(docker inspect --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$app")
node .github/tests/browser/upgrade_casework.cjs "$ip"
docker restart "$app" >/dev/null
healthy "$app"
phase restart
docker exec -i -e ARKHAM_TEST_PASSWORD -e UPGRADE_STATE "$app" python - upgrade < .github/tests/team_smoke.py

# Rehearse restoration of activated team rules from matching snapshots.
# No earlier installation is modified. Use a fresh database and file volume.
docker stop "$app" >/dev/null
docker rm -v "$app" >/dev/null
docker exec "$pg" createdb -U arkham restored
docker exec "$pg" pg_dump -U arkham -Fc arkhamdb | \
    docker exec -i "$pg" pg_restore -U arkham -d restored --exit-on-error
docker volume create "$id-restored" >/dev/null
docker run --rm --network none -v "$id-files:/files:ro" --entrypoint tar \
    "$candidate" -C /files -cf - . | \
    docker run --rm -i --network none -v "$id-restored:/app/data_silo" \
        --entrypoint tar "$candidate" -C /app/data_silo -xf -
signing_secret=$(random_secret)
start_app "$candidate" restored "$id-restored"
docker exec -i -e ARKHAM_TEST_PASSWORD -e UPGRADE_STATE "$app" python - restore < .github/tests/team_smoke.py
docker exec -e PYTHONPATH=/qa -e UPGRADE_STATE "$app" python -c \
    'import asyncio, json, os, upgrade_casework; asyncio.run(upgrade_casework.verify_originals(json.loads(os.environ["UPGRADE_STATE"])))'
echo "Both original case files verified after team restore."
