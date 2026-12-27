#!/usr/bin/env bash
# On the Mac, launch two disposable offline containers. The session can disconnect immediately.
set -euo pipefail
umask 077
export PATH="$HOME/.kiri/bin:$PATH"
here=$(cd "$(dirname "$0")" && pwd -P)
cd "$HOME/.local/share/sbw-drill"
run=${1:?new identifier, e.g. test01}
[[ $run =~ ^[a-z0-9]{1,24}$ ]]
app="$PWD/app-20261224-r3"
runtime="$PWD/runtime-20261224"
image=sha256:cdb18f199a08339bec8793e16f9c38251d7b91fd1dcf76461279f78aaf069cad
[[ -d "$runtime/site" && -d "$runtime/libs" && -f "$here/recovery_drill.py" ]]
(cd "$app" && shasum -a 256 -c --quiet files.sha256)
root="$PWD/recovery-$run"
mkdir "$root"
mkdir "$root"/{ledger,public,watch}
touch "$root/watch/alerts.jsonl"
cp "$here/recovery_drill.py" "$root/runner.py"
common=(--network none --read-only --user "$(id -u):$(id -g)" --cap-drop ALL
    --security-opt no-new-privileges --label "sbw.recovery=$run" --tmpfs /tmp:rw,nosuid,nodev
    -w /app -v "$app:/app:ro" -v "$runtime/site:/site:ro" -v "$runtime/libs:/libs:ro"
    -e HOME=/tmp -e OMP_NUM_THREADS=1 -e OPENBLAS_NUM_THREADS=1 -e PYTHONDONTWRITEBYTECODE=1
    -e LD_LIBRARY_PATH=/libs -e PYTHONPATH=/app:/site)
docker run -d --name "sbw-observe-$run" "${common[@]}" -v "$root/public:/public:ro" \
    -v "$root/watch:/watch" "$image" sh -c 'until test -s /public/sim.json; do sleep 1; done; exec python -m deploy.trading.docker.watch_loop'
docker run -d --name "sbw-recover-$run" --restart on-failure:1 "${common[@]}" \
    -v "$root/ledger:/drill" -v "$root/public:/public" -v "$root/watch/alerts.jsonl:/observed/alerts.jsonl:ro" \
    -v "$root/runner.py:/runner.py:ro" "$image" sh -c 'if ! test -f /drill/start.json; then sleep 12; fi; exec python /runner.py'
