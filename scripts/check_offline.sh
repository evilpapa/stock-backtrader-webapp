#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "$0")/.."
quality_dir=$(mktemp -d)
trap 'rm -rf -- "$quality_dir"' EXIT

uv export --frozen --no-emit-project --no-emit-package bigqmt-adapter \
    --output-file "$quality_dir/requirements.txt" --quiet
uv run --no-project --isolated --python 3.12 \
    --with-requirements "$quality_dir/requirements.txt" \
    python -m pytest -q --ignore=tests/integration "$@"
