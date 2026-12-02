#!/usr/bin/env bash
# Run from the repository root. All databases, networks and volumes are disposable.
set -euo pipefail
umask 077
source .github/tests/file_worker.sh

previous_image=ghcr.io/mantisfury/arkhammirror@sha256:a9ec6a63735aef68173ae0b8c03c5df4daab2942b6b353bb576743792144e6e5
previous_database_image=pgvector/pgvector@sha256:e0b617fffc06dd37323ee99873c7a8683f19f1dce34633670262b0113ce32638
candidate_image=${1:-shattered:local}
candidate_database_image=${2:-shattered-postgres:local}
up_work=$(mktemp -d)
up_id=arkham-upgrade-${up_work##*.}
up_net=$up_id-net
up_pg=$up_id-pg
up_app=$up_id-app
random_secret() {
    od -An -N32 -tx1 /dev/urandom | tr -d ' \n'
}
db_password=$(random_secret)
login_password=$(random_secret)
signing_secret=$(random_secret)
fixture=.github/tests/upgrade_fixture.py

cleanup_upgrade() {
    docker rm -f "$up_app" "$up_pg" >/dev/null 2>&1 || true
    stop_worker "$up_id"
    docker network rm "$up_net" >/dev/null 2>&1 || true
    for kind in live-db live-files restored-db restored-files; do
        docker volume rm "$up_id-$kind" >/dev/null 2>&1 || true
    done
    rm -rf -- "$up_work"
}
trap cleanup_upgrade EXIT

await_healthy() {
    local name=$1
    for ((attempt=0; attempt<160; attempt++)); do
        if [[ $(docker inspect --format '{{.State.Health.Status}}' "$name") == healthy ]]; then return; fi
        if [[ $(docker inspect --format '{{.State.Running}}' "$name") != true ]]; then break; fi
        sleep 2
    done
    docker logs --tail 40 "$name" >&2
    return 1
}

start_upgrade_db() {
    local volume=$1 image=$2
    docker run -d --name "$up_pg" --network "$up_net" --network-alias database \
        -e POSTGRES_DB=arkhamdb -e POSTGRES_USER=arkham -e POSTGRES_PASSWORD="$db_password" \
        --health-cmd='pg_isready -q -h 127.0.0.1 -U arkham -d arkhamdb' --health-interval=2s \
        -v "$volume:/var/lib/postgresql/data" "$image" >/dev/null
    await_healthy "$up_pg"
}

start_upgrade_app() {
    local volume=$1 image=$2
    local socket=()
    if [[ "$image" == "$candidate_image" ]]; then
        socket=(-v "$up_id-socket:/run/arkham-worker:ro")
    fi
    docker run -d "${socket[@]}" --name "$up_app" --network "$up_net" \
        -e DATABASE_URL="postgresql://arkham:$db_password@database:5432/arkhamdb" \
        -e AUTH_SECRET_KEY="$signing_secret" -e ARKHAM_SERVE_SHELL=true \
        -e ARKHAM_OFFLINE_MODE=true -e HF_HUB_OFFLINE=1 \
        --health-cmd="python -c 'import http.client; c = http.client.HTTPConnection(\"127.0.0.1\", 8100, timeout=5); c.request(\"GET\", \"/health\"); raise SystemExit(c.getresponse().status != 200)'" --health-interval=2s \
        -v "$volume:/app/data_silo" "$image" >/dev/null
    await_healthy "$up_app"
}

seed_upgrade() {
    docker network create --internal "$up_net" >/dev/null
    for kind in live-db live-files restored-db restored-files; do
        docker volume create "$up_id-$kind" >/dev/null
    done
    start_upgrade_db "$up_id-live-db" "$previous_database_image"
    start_upgrade_app "$up_id-live-files" "$previous_image"
    docker exec -i -e UPGRADE_LOGIN_PASSWORD="$login_password" "$up_app" python - seed < "$fixture" > "$up_work/account.json"
    docker stop "$up_app" >/dev/null
    docker rm "$up_app" >/dev/null
    # Seed the legacy storage service with its normal metadata cache under a
    # single writer. A concurrent copy could overwrite that cache on shutdown.
    docker run --rm -i --network "$up_net" --entrypoint python \
        -v "$up_id-live-files:/app/data_silo" \
        -e DATABASE_URL="postgresql://arkham:$db_password@database:5432/arkhamdb" \
        -e UPGRADE_STATE="$(cat "$up_work/account.json")" "$previous_image" - seed-file \
        < "$fixture" > "$up_work/state.json"
    docker exec "$up_pg" pg_dump -U arkham -d arkhamdb --format=custom > "$up_work/database.dump"
    docker run --rm --network none -v "$up_id-live-files:/files:ro" --entrypoint tar \
        "$previous_image" -C /files -cf - . > "$up_work/files.tar"
    docker stop "$up_pg" >/dev/null
    docker rm "$up_pg" >/dev/null
    echo 'Seeded and backed up the previous release.'
}

run_upgrade_check() {
    local volume=$1 phase=$2
    docker run --rm --network none --user 0 --entrypoint sh -v "$volume:/app/data_silo" \
        "$candidate_image" -ec 'find /app/data_silo -xdev -exec chown -h 10001:10001 {} +'
    start_upgrade_app "$volume" "$candidate_image"
    test "$(docker exec "$up_app" id -u)" = 10001
    docker exec -i -e UPGRADE_LOGIN_PASSWORD="$login_password" -e UPGRADE_STATE="$(cat "$up_work/state.json")" \
        "$up_app" python - "$phase" < "$fixture"
    docker stop "$up_app" >/dev/null
    docker rm "$up_app" >/dev/null
}

verify_upgrade() {
    docker image inspect "$candidate_image" "$candidate_database_image" >/dev/null
    start_worker "$up_id" "$candidate_image"
    await_healthy "$up_id-worker"
    start_upgrade_db "$up_id-live-db" "$candidate_database_image"
    run_upgrade_check "$up_id-live-files" upgrade
    docker stop "$up_pg" >/dev/null
    docker rm "$up_pg" >/dev/null
    start_upgrade_db "$up_id-restored-db" "$candidate_database_image"
    docker exec -i "$up_pg" pg_restore -U arkham -d arkhamdb --exit-on-error < "$up_work/database.dump"
    docker run --rm -i --network none -v "$up_id-restored-files:/files" --entrypoint tar \
        "$previous_image" -C /files -xf - < "$up_work/files.tar"
    run_upgrade_check "$up_id-restored-files" restore
    echo 'Passed populated upgrade and independent recovery from database and file backups.'
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
    seed_upgrade
    verify_upgrade
fi
