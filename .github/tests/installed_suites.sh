#!/usr/bin/env bash
# Stage test dependencies *before* joining the isolated application network.
set -euo pipefail
harness=$(mktemp -d)
toolbox=$(docker create --entrypoint pip shattered:local install --target=/tmp/harness pytest==9.2.0 pytest-asyncio==1.5.0)
cleanup() {
    docker rm -fv "$toolbox" >/dev/null 2>&1 || true
    rm -rf -- "$harness"
}
trap cleanup EXIT
docker start -a "$toolbox"
test "$(docker inspect --format '{{.State.ExitCode}}' "$toolbox")" = 0
docker cp "$toolbox:/tmp/harness" "$harness/"
docker compose exec -T postgres createdb -U arkham arkham_release_tests
# Unit suites also exercise the underlying file operations directly. No host
# files other than read-only test sources/tools are mounted. Installed UI/API
# tests run separately with worker isolation required and the real socket.
docker run --rm --network "container:$(docker compose ps -q app)" \
    --entrypoint python -w /review -v "$PWD:/review:ro" -v "$harness/harness:/harness:ro" \
    -e ARKHAM_TEST_DATABASE_URL=postgresql://arkham:release_test_disposable@postgres:5432/arkham_release_tests \
    -e ARKHAM_FILE_WORKER= -e PYTHONPATH=/harness \
    -e ARKHAM_OFFLINE_MODE=true -e HF_HUB_OFFLINE=1 shattered:local .github/tests/all_packages.py
