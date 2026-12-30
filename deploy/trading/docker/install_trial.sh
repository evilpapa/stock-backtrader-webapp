#!/usr/bin/env bash
# Linux desktop launchers only. Both use the same verified Kiri launcher.
set -euo pipefail
umask 077
home="$HOME/.local/share/sbw-trial"
command="$HOME/.local/bin/sbw-trial"
desktop=$(xdg-user-dir DESKTOP)
menu="$HOME/.local/share/applications"
[[ -x $command && -d $desktop && $desktop != "$HOME" && -x /usr/bin/konsole && -x /usr/bin/kdialog ]]
mkdir -p "$menu"
for host in mac local; do
    title=Mac
    flag=''
    if [[ $host == local ]]; then
        title=本机
        flag=' --local'
    fi
    name="sbw-trial-$host.desktop"
    printf '%s\n' '[Desktop Entry]' 'Type=Application' "Name=正式环境试跑 · $title" \
        'Comment=勾选合成检查和影子策略，禁止真实买卖及撤单' 'Icon=preferences-system' \
        "Exec=/usr/bin/konsole --hold -e \"$command\" choose$flag" \
        'Terminal=false' 'Categories=Utility;' 'X-SBW-Trial=true' > "$home/$name"
    desktop-file-validate "$home/$name"
    for dest in "$menu" "$desktop"; do
        path="$dest/$name"
        [[ ! -L $path ]]
        if [[ -e $path ]]; then grep -qx 'X-SBW-Trial=true' "$path"; fi
        install -m 700 "$home/$name" "$path"
    done
done
