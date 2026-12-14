#!/usr/bin/env bash
set -euo pipefail

UUID="quota-meters@tim.kunisky"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="$SCRIPT_DIR/extension"
DEST_DIR="$HOME/.local/share/gnome-shell/extensions/$UUID"

action="${1:-install}"

case "$action" in
  install)
    mkdir -p "$(dirname "$DEST_DIR")"
    if [ -L "$DEST_DIR" ] || [ -e "$DEST_DIR" ]; then
      rm -rf "$DEST_DIR"
    fi
    ln -s "$SRC_DIR" "$DEST_DIR"
    chmod +x "$SRC_DIR/quota_fetch.py"
    echo "Linked $DEST_DIR -> $SRC_DIR"
    if command -v gnome-extensions >/dev/null 2>&1; then
      gnome-extensions enable "$UUID" 2>/dev/null || true
    fi
    echo "Done. If GNOME Shell hasn't discovered the new extension yet (X11), press Alt+F2, type 'r', and press Enter."
    ;;
  uninstall)
    if command -v gnome-extensions >/dev/null 2>&1; then
      gnome-extensions disable "$UUID" 2>/dev/null || true
    fi
    rm -rf "$DEST_DIR"
    echo "Removed $DEST_DIR"
    ;;
  *)
    echo "Usage: $0 [install|uninstall]" >&2
    exit 1
    ;;
esac
