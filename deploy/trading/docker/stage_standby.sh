#!/usr/bin/env bash
# Stage only the pinned synthetic application and jobs, with Linux launch support.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../../.."
[[ $(uname -sm) == "Linux x86_64" ]]
root="$HOME/.local/share/sbw-drill"
mkdir -p "$root"
app="$root/app-20261224-r3"
daily="$root/daily-v1"
[[ ! -e $app && ! -e $daily ]]
tmp=$(mktemp -d "$root/.release-XXXXXXXX")
trap 'rm -rf -- "$tmp"' EXIT
mkdir "$tmp/app" "$tmp/daily" "$tmp/daily/state"
remote=(ssh -o HostName=192.168.2.200 -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=6 mac)
"${remote[@]}" 'cat .local/share/sbw-drill/app-20261224-r3/files.sha256' > "$tmp/mac.sha256"
echo "a03396f9adc02e0f3fa54257f04b40d4ced2b7de674f8981289cc8e723d9ad40  $tmp/mac.sha256" | sha256sum -c -
# All names come from the pinned manifest. Do not fetch runtime or credential directories.
cut -c67- "$tmp/mac.sha256" | "${remote[@]}" 'cd .local/share/sbw-drill/app-20261224-r3 && COPYFILE_DISABLE=1 tar -cf - -T -' > "$tmp/release.tar"
python3 - "$tmp" <<'PY'
from pathlib import Path
import sys, tarfile
root = Path(sys.argv[1])
names = {s[66:] for s in (root / 'mac.sha256').read_text().splitlines()}
with tarfile.open(root / 'release.tar') as stream:
    for member in stream:
        if not member.isfile() or member.name not in names:
            raise ValueError('unexpected release member')
        names.remove(member.name)
        stream.extract(member, root / 'app', filter='data')
    if names:
        raise ValueError('missing release members')
PY
(cd "$tmp/app" && sha256sum --quiet -c "$tmp/mac.sha256")
cp deploy/trading/docker/{kiri_service.py,kiri.sh} "$tmp/app/deploy/trading/docker/"
chmod 700 "$tmp/app/deploy/trading/docker/record_alert.py"
(cd "$tmp/app" && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum > ../files.sha256)
mv "$tmp/files.sha256" "$tmp/app/"
mkdir "$tmp/daily/jobs"
cp --parents deploy/trading/docker/{daily_drill,recovery_drill}.py "$tmp/daily/jobs/"
(cd "$tmp/daily" && sha256sum jobs/deploy/trading/docker/{daily_drill,recovery_drill}.py > jobs.sha256)
echo "9941064dcfdbbe1e646958f2a1ef90679933019838498656de0d8d2eb74cc056  $tmp/daily/jobs.sha256" | sha256sum -c -
mv -T "$tmp/app" "$app"
mv -T "$tmp/daily" "$daily"
