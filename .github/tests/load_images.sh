#!/usr/bin/env bash
# Run after archiving and on the publishing runner. Do not rebuild these images.
set -euo pipefail
dir=$1
revision=$2
docker load --input "$dir/images.tar.gz"
docker image inspect --format '{{.Id}}' shattered:local shattered-postgres:local > "$dir/loaded-ids"
diff -u "$dir/image-ids" "$dir/loaded-ids"
for image in shattered:local shattered-postgres:local; do
    test "$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")" = "$revision"
    test "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$image")" = linux/amd64
done
