#!/usr/bin/env bash
# D06 local cross-architecture check. No privileged containers or binfmt changes.
set -euo pipefail
cd "$(dirname "$0")/../../.."
[[ $(uname -sm) == "Linux x86_64" ]] || { echo 'Requires an x86_64 Linux host' >&2; exit 2; }
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
scripts=deploy/trading/docker
adapter=4bcf894a5a408a3b5d7e39380940d9d24ec78206
parser=1db0508d84024f7235f8f60188299b8370827d77
mkdir -p "$work"/{app,adapter,parser,wheels}
git -C ../bigqmt-adapter archive "$adapter" pyproject.toml README.md LICENSE src | tar -xC "$work/adapter"
git -C ../qmt-parser archive "$parser:python" pyproject.toml README.md qmt_parser | tar -xC "$work/parser"
for pkg in adapter parser; do
    uv build --python 3.12 --wheel --no-build-logs -o "$work/wheels" "$work/$pkg"
done
# Include the replay imports but never bind the repository, data directories or user config.
cp --parents \
    src/{__init__,atomic_file,backtest_ohlcv,broker_contracts,execution_targets,strategy_catalog,strategy_evaluation}.py \
    src/datahub/{__init__,bootstrap,config,duckdb_frames,exceptions,factory,mock,models,normalizer,provider,realtime,resource_lifecycle,router,service,storage,ticker}.py \
    src/datahub/providers/{__init__,local_cache,tushare,xtquant}.py \
    src/trading/{__init__,allocation,deployment,execution,models,ownership,paper,portfolio,risk,strategies}.py \
    src/utils/{__init__,commission,datahub_client,logs,processing,schemas}.py \
    scripts/trading_preflight.py "$scripts/replay.py" "$work/app"
printf 'app HEAD %s + staged source hash\n' "$(git rev-parse HEAD)"
(cd "$work/app" && find . -type f -print0 | sort -z | xargs -0 sha256sum | sha256sum)
sha256sum uv.lock
uv export --locked --no-dev --no-emit-local -o "$work/requirements.txt" >/dev/null

fetch_deb() {
    if [[ -f ${D06_DEBS:-/nonexistent}/$2.deb ]]; then
        cp "$D06_DEBS/$2.deb" "$work/$2.deb"
    else
        curl -fsSL --retry 2 "https://deb.debian.org/debian/pool/main/$1" -o "$work/$2.deb"
    fi
    echo "$3  $work/$2.deb" | sha256sum -c -
    dpkg-deb -x "$work/$2.deb" "$work/$2"
}

run_target() {
    local arch=$1 cpu=$2 image="python@sha256:$3" gomp_hash=$4
    local -a options=() emulator=()
    if [[ $arch == arm64 ]]; then
        fetch_deb 'q/qemu/qemu-user_10.0.13+ds-0+deb13u1+b1_amd64.deb' qemu \
            cefc7dcd60f40603cce1bc5b94e8b931eea34f0e07b7e61fec450ed62e2641ba
        options=(-v "$work/qemu/usr/bin/qemu-aarch64:/qemu:ro" -v "$work/amd64.json:/input.json:ro" -e D06_QEMU=1)
        emulator=(/qemu)
    fi
    fetch_deb "g/gcc-14/libgomp1_14.2.0-19_${arch}.deb" "$arch" "$gomp_hash"
    local -a install=(uv pip install --python-version 3.12 --python-platform "${cpu}-manylinux_2_36"
                      --target "$work/$cpu" --quiet)
    "${install[@]}" --require-hashes -r "$work/requirements.txt"
    "${install[@]}" --no-deps "$work"/wheels/*-none-any.whl
    docker run --rm --platform "linux/$arch" --network none --read-only --tmpfs /tmp \
        -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 -e PYKX_UNLICENSED=true \
        -e OMP_NUM_THREADS=1 -e OPENBLAS_NUM_THREADS=1 -e MKL_NUM_THREADS=1 -e NUMEXPR_NUM_THREADS=1 \
        -v "$work/app:/app:ro" -v "$work/$cpu:/site:ro" -e PYTHONPATH=/app:/site \
        -v "$work/$arch/usr/lib/$cpu-linux-gnu:/libs:ro" -e LD_LIBRARY_PATH=/libs \
        "${options[@]}" "$image" "${emulator[@]}" /usr/local/bin/python "/app/$scripts/replay.py" "$arch" \
        > "$work/$arch.json"
}

# python:3.12-slim-trixie platform-specific manifests
run_target amd64 x86_64 c0f2c86bffc717a7b42cb53ff6022ff5f51f25f355ef496fca4b06b316e78fcd \
    72b7a1a33c48f3195efeb044111b34ae684b1e640bb6495c832443b798601cd5
run_target arm64 aarch64 94f81d83e0b4004eac3b36d9895112740bd9d5524a2981fe6fb7b3e4324f7170 \
    43e84cb7971d8a4d8870cab6204e998ea4f23ee1339bb0ff556dd881bac82d25
python3 "$scripts/compare.py" "$work/amd64.json" "$work/arm64.json"
if [[ -n ${D06_OUTPUT:-} ]]; then
    # Export only a matched pair. Never overwrite an earlier drill.
    mkdir -m 700 -- "$D06_OUTPUT"
    cp -- "$work"/{amd64,arm64}.json "$D06_OUTPUT/"
fi
