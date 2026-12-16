#!/usr/bin/env bash
set -euo pipefail

uuid=ai-quota-meters@local
root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
data="${XDG_DATA_HOME:-$HOME/.local/share}"
action="${1:-install}"
desktop="${2:-}"

usage() {
    echo "Usage: $0 [install|uninstall] [cinnamon|gnome]" >&2
    exit 2
}

[[ $# -le 2 && ($action == install || $action == uninstall) ]] || usage
if [[ -z $desktop ]]; then
    case "${XDG_CURRENT_DESKTOP:-${DESKTOP_SESSION:-}}" in
        *[Cc]innamon*) desktop=cinnamon ;;
        *GNOME*|*gnome*|ubuntu*) desktop=gnome ;;
        *)
            # A terminal reached via SSH may have no desktop environment variables.
            if command -v cinnamon >/dev/null && ! command -v gnome-shell >/dev/null; then
                desktop=cinnamon
            elif command -v gnome-shell >/dev/null && ! command -v cinnamon >/dev/null; then
                desktop=gnome
            else
                echo "Choose the desktop explicitly." >&2
                usage
            fi
            ;;
    esac
fi

case "$desktop" in
    cinnamon) dest="$data/cinnamon/applets/$uuid" ;;
    gnome) dest="$data/gnome-shell/extensions/$uuid" ;;
    *) usage ;;
esac

src="$root/$desktop"
linked=false
if [[ -L $dest || -e $dest ]]; then
    if [[ ! -L $dest || ! $dest -ef $src ]]; then
        echo "Refusing to replace or remove an unrelated installation at $dest" >&2
        exit 1
    fi
elif [[ $action == install ]]; then
    mkdir -p "$(dirname "$dest")"
    ln -sT "$src" "$dest"
    linked=true
    echo "Linked $dest -> $src"
else
    echo "Already uninstalled from $desktop."
    exit 0
fi

if [[ $desktop == cinnamon ]]; then
    if ! /usr/bin/python3 "$src/panel.py" "$action" "$uuid"; then
        if [[ $linked == true ]]; then
            unlink "$dest"
        fi
        exit 1
    fi
elif [[ $action == install ]]; then
    # Older GNOME installs used a different UUID and linked to extension/.
    for old in "${dest%/*}"/quota-meters@*; do
        if [[ -L $old && $old -ef $src ]]; then
            if command -v gnome-extensions >/dev/null; then
                gnome-extensions disable "${old##*/}" || true
            fi
            unlink "$old"
        fi
    done
    if ! command -v gnome-extensions >/dev/null || ! gnome-extensions enable "$uuid"; then
        echo "Linked only. In GNOME Shell 3.36, reload the shell and run gnome-extensions enable $uuid." >&2
    fi
elif command -v gnome-extensions >/dev/null; then
    gnome-extensions disable "$uuid" || true
fi

if [[ $action == uninstall ]]; then
    unlink "$dest"
    echo "Removed $dest"
fi
