#!/usr/bin/env bash
# Stage locked Debian 13 libraries. Keep ARM64 as the default for Mac releases.
set -euo pipefail
cd "$(dirname "$0")/../../.."
umask 077
out=${1:?provide a new absolute staging directory}
[[ $out = /* ]]
case ${2:-arm64} in
    arm64) arch=arm64; cpu=aarch64; hash=43e84cb7971d8a4d8870cab6204e998ea4f23ee1339bb0ff556dd881bac82d25 ;;
    amd64) arch=amd64; cpu=x86_64; hash=72b7a1a33c48f3195efeb044111b34ae684b1e640bb6495c832443b798601cd5 ;;
    *) exit 2 ;;
esac
mkdir -- "$out"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
mkdir -p "$work"/{adapter,parser,wheels,runtime}
git -C ../bigqmt-adapter archive 4bcf894a5a408a3b5d7e39380940d9d24ec78206 pyproject.toml README.md LICENSE src | tar -xC "$work/adapter"
git -C ../qmt-parser archive 1db0508d84024f7235f8f60188299b8370827d77:python pyproject.toml README.md qmt_parser | tar -xC "$work/parser"
for pkg in adapter parser; do
    uv build --python 3.12 --wheel --no-build-logs -o "$work/wheels" "$work/$pkg"
done
uv export --locked --no-dev --no-emit-local -o "$work/requirements.txt" >/dev/null
install=(uv pip install --python-version 3.12 --python-platform "${cpu}-manylinux_2_36" --target "$work/runtime/site" --quiet)
"${install[@]}" --require-hashes -r "$work/requirements.txt"
"${install[@]}" --no-deps "$work"/wheels/*-none-any.whl
curl -fsSL --retry 2 "https://deb.debian.org/debian/pool/main/g/gcc-14/libgomp1_14.2.0-19_${arch}.deb" -o "$work/gomp.deb"
echo "$hash  $work/gomp.deb" | sha256sum -c -
dpkg-deb -x "$work/gomp.deb" "$work/deb"
cp -a "$work/deb/usr/lib/$cpu-linux-gnu" "$work/runtime/libs"
tar -C "$work/runtime" -cf - site libs | gzip -1 > "$out/runtime.tar.gz"
(cd "$out" && sha256sum runtime.tar.gz > runtime.sha256)
