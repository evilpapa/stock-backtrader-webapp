#!/usr/bin/env bash
# No network, broker credentials or existing account mounts.
set -euo pipefail
umask 077
export PATH="$HOME/.kiri/bin:$PATH"
cd "$HOME/.local/share/sbw-drill"
app="$PWD/app-20261224-r3"
runtime="$PWD/runtime-20261224"
base="$PWD/daily-v1"
image=sha256:cdb18f199a08339bec8793e16f9c38251d7b91fd1dcf76461279f78aaf069cad
if [[ $(uname -sm) == "Linux x86_64" ]]; then
    unset DOCKER_CONTEXT
    export DOCKER_HOST=unix:///run/kiri/docker.sock
    image=sha256:723f5e668f1236dad0dddf33cafd94cf6761ae91d42885cc04213133fb41d6d9
fi
(cd "$app" && shasum -a 256 -c --quiet files.sha256)
(cd "$base" && shasum -a 256 -c --quiet jobs.sha256)
[[ -d $runtime/site && -d $runtime/libs && -d $base/state ]]
command=run
mode=${1:-}
case "$mode" in
    smoke)
        trial=$(mktemp -d "$base/smoke.XXXXXXXX")
        options=(--rm -v "$trial:/daily") ;;
    run|standby)
        options=(--name sbw-daily --restart unless-stopped -v "$base/state:/daily"
            --health-interval 10s --health-timeout 5s --health-retries 3 --health-start-period 30s
            --health-cmd 'python -c "import json,time; d=json.load(open(\"/daily/heartbeat.json\"));exit(not (0<=time.time()-d[\"time\"]<=30 and d[\"state\"] in (\"waiting\",\"running\",\"complete\")))"')
        if [[ $mode == standby ]]; then
            command=create
            mode=run
        else
            options+=(-d)
        fi ;;
    *) exit 2 ;;
esac
docker "$command" "${options[@]}" --network none --read-only --user "$(id -u):$(id -g)" \
    --cap-drop ALL --security-opt no-new-privileges --label sbw.drill=1 --tmpfs /tmp:rw,nosuid,nodev \
    -w /app -v "$app:/app:ro" -v "$base/jobs:/jobs:ro" -v "$runtime/site:/site:ro" -v "$runtime/libs:/libs:ro" \
    -e HOME=/tmp -e OMP_NUM_THREADS=1 -e OPENBLAS_NUM_THREADS=1 -e PYTHONDONTWRITEBYTECODE=1 \
    -e LD_LIBRARY_PATH=/libs -e PYTHONPATH=/app:/jobs:/site "$image" python -m deploy.trading.docker.daily_drill "$mode"
