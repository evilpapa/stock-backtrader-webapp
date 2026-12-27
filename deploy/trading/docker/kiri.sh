#!/usr/bin/env bash
# Run inside the staged app. Never starts a QMT adapter or real timers.
set -euo pipefail
umask 077
export PATH="$HOME/.kiri/bin:$PATH"
base="$HOME/.local/share/sbw-drill"
app=$(cd "$(dirname "$0")/../../.." && pwd -P)
runtime="$base/runtime-20261224"
cd "$base"
[[ $app == "$base"/app-* && -f "$app/x86.json" && -d "$runtime/site" && -d "$runtime/libs" ]]
image=sha256:cdb18f199a08339bec8793e16f9c38251d7b91fd1dcf76461279f78aaf069cad
arch=arm64
if [[ $(uname -sm) == "Linux x86_64" ]]; then
    unset DOCKER_CONTEXT
    export DOCKER_HOST=unix:///run/kiri/docker.sock
    image=sha256:723f5e668f1236dad0dddf33cafd94cf6761ae91d42885cc04213133fb41d6d9
    arch=amd64
fi
common=(--read-only --user "$(id -u):$(id -g)" --cap-drop ALL --security-opt no-new-privileges
    -e SBW_DRILL_ARCH="$arch"
    --label sbw.drill=1 --tmpfs /tmp:rw,nosuid,nodev -w /app
    -v "$app:/app:ro" -v "$runtime/site:/site:ro" -v "$runtime/libs:/libs:ro"
    -e HOME=/tmp -e OMP_NUM_THREADS=1 -e OPENBLAS_NUM_THREADS=1 -e PYTHONDONTWRITEBYTECODE=1
    -e LD_LIBRARY_PATH=/libs -e PYTHONPATH=/app:/site)
service=(--network none --restart unless-stopped --health-interval 10s --health-timeout 5s
    --health-retries 3 --health-start-period 15s
    --health-cmd 'python -c "import os,time,sys; sys.exit(not 0 <= time.time()-os.stat(\"/tmp/heartbeat\").st_mtime < 30)"')
case "${1:-}" in
    seed)
        mkdir "$base/ledger"
        docker run --rm --network none "${common[@]}" -v "$base/ledger:/ledger" "$image" \
            python -m deploy.trading.docker.kiri_service seed
        ;;
    benchmark)
        docker run --rm --network none "${common[@]}" "$image" python -m deploy.trading.docker.kiri_service benchmark
        ;;
    bridge)
        [[ $(docker network inspect -f '{{.Internal}}' sbw-drill) == true && -s secrets/app.pass ]]
        docker run --rm --network sbw-drill "${common[@]}" -v "$base/secrets/app.pass:/run/app.pass:ro" \
            "$image" python -m deploy.trading.docker.bridge_drill
        ;;
    executor)
        [[ -f ledger/ready.json ]]
        mkdir -p public
        docker run -d --name sbw-executor "${common[@]}" "${service[@]}" \
            -v "$base/ledger:/ledger:ro" -v "$base/public:/public" "$image" \
            python -m deploy.trading.docker.kiri_service executor
        ;;
    watch)
        [[ -f public/sim.json ]]
        mkdir -p watch
        docker run -d --name sbw-watch "${common[@]}" "${service[@]}" \
            -v "$base/public:/public:ro" -v "$base/watch:/watch" "$image" \
            python -m deploy.trading.docker.watch_loop
        ;;
    *) echo "expected benchmark, bridge, seed, executor or watch" >&2; exit 2 ;;
esac
