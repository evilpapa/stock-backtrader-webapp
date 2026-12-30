#!/usr/bin/env bash
# Run on the Linux controller from a trusted checkout.
set -euo pipefail
umask 077
root="$(cd "$(dirname "$0")/../../.." && pwd -P)"
[[ -x "$root/.venv/bin/python" ]]
mkdir -p "$HOME/.local/bin" "$HOME/.local/share/sbw-live"
target="$HOME/.local/bin/sbw-live"
if [[ -e "$target" || -L "$target" ]]; then
    grep -qx '# sbw-live readonly v1' "$target" || exit 1
fi
tmp=$(mktemp "$HOME/.local/bin/.sbw-live.XXXXXXXX")
{
    printf '%s\n' '#!/usr/bin/env bash' '# sbw-live readonly v1' 'set -eu' 'unset PYTHONPATH PYTHONHOME' 'export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1'
    printf 'cd %q\n' "$root"
    printf '%s\n' 'exec .venv/bin/python -B -m deploy.trading.live.control "$@"'
} > "$tmp"
chmod 700 "$tmp"
mv -T "$tmp" "$target"
