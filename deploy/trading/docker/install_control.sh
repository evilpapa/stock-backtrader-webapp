#!/usr/bin/env bash
# Linux control point only. Keep the deployed controller independent of the checkout.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
root="$HOME/.local/share/sbw-drill"
bin="$HOME/.local/bin"
desktop=$(xdg-user-dir DESKTOP)
menu="$HOME/.local/share/applications"
[[ -d "$root/daily-v1/state" && -d "$desktop" && $desktop != "$HOME" && -x /usr/bin/konsole ]]
mkdir -p "$bin" "$root/controller" "$menu"
if [[ -e "$bin/sbw-env" || -L "$bin/sbw-env" ]]; then
    [[ $(readlink "$bin/sbw-env") == "$root/controller/sbw_env.py" ]]
else
    ln -s "$root/controller/sbw_env.py" "$bin/sbw-env"
fi
install -m 600 standby_history.py "$root/controller/"
install -m 700 sbw_env.py "$root/controller/"
for action in status local mac stop; do
    case $action in
        status) title=查看状态; icon=utilities-system-monitor ;;
        local) title=本机接管; icon=computer ;;
        mac) title=切回Mac; icon=computer-laptop ;;
        stop) title=全部停止; icon=media-playback-stop ;;
    esac
    entry="$root/controller/sbw-$action.desktop"
    printf '%s\n' '[Desktop Entry]' 'Type=Application' "Name=策略演练 · $title" \
        'Comment=仅控制 Kiri 合成演练，保留急停，不控制 QMT' "Icon=$icon" \
        "Exec=/usr/bin/konsole --hold -e \"$bin/sbw-env\" $action" \
        'Terminal=false' 'Categories=Utility;' 'X-SBW-Drill=true' > "$entry"
    desktop-file-validate "$entry"
    for dest in "$menu" "$desktop"; do
        path="$dest/sbw-$action.desktop"
        [[ ! -L $path ]]
        if [[ -e $path ]]; then grep -qx 'X-SBW-Drill=true' "$path"; fi
        install -m 700 "$entry" "$path"
    done
done
