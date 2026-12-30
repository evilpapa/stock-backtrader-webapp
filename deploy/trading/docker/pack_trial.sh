#!/usr/bin/env bash
# Build a self-contained release for the existing Kiri runtime. No user config or data.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../../.."
out=${1:?new absolute directory}
[[ $out = /* ]]
mkdir "$out"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
bash deploy/trading/docker/pack_drill.sh "$work/package"
mv "$work/package/app" "$out/release"
rm "$out/release/"{x86.json,fixture.txt,deploy/trading/docker/kiri.sh}
cp --parents src/datahub/providers/qmt_fixture.py scripts/trading_trial.py deploy/trading/live-trial.toml docs/trading/examples/d18/kiri/{fixture.txt,x86.json} "$out/release"
install -m 700 deploy/trading/docker/trial_control.py "$out/control.py"
(
    cd "$out/release"
    find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum > ../files.sha256
)
(
    cd "$out"
    tar -czf trial.tar.gz release control.py files.sha256
    sha256sum trial.tar.gz > trial.sha256
)
