# Worker for the candidate only. Use separate volumes for each disposable run.
start_worker() {
    local prefix=$1 image=$2
    docker volume create --opt type=tmpfs --opt device=tmpfs \
        --opt o=size=1m,uid=10001,gid=10001,mode=0700,nosuid,nodev,noexec \
        "$prefix-socket" >/dev/null
    docker run -d --name "$prefix-worker" --network none --read-only --init \
        --cap-drop ALL --security-opt no-new-privileges:true \
        --tmpfs /tmp:rw,nosuid,nodev,noexec,size=512m,mode=1777 \
        --memory 2g --cpus 2 --pids-limit 64 \
        --health-cmd='python -m arkham_frame.file_worker health' --health-interval=5s \
        --entrypoint python -v "$prefix-socket:/run/arkham-worker" \
        "$image" -m arkham_frame.file_worker serve >/dev/null
}

stop_worker() {
    docker rm -fv "$1-worker" >/dev/null 2>&1 || true
    docker volume rm "$1-socket" >/dev/null 2>&1 || true
}
