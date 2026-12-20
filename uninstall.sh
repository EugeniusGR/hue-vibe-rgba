#!/bin/sh
# Removes WiZ Disco. Saved settings stay in ~/.config/wizdisco unless you pass --settings.
set -eu
data=${XDG_DATA_HOME:-$HOME/.local/share}
config=${XDG_CONFIG_HOME:-$HOME/.config}
rm -rf "$data/wizdisco"
rm -f "$data/applications/wizdisco.desktop" "$config/autostart/wizdisco.desktop"
[ "${1:-}" = "--settings" ] && rm -rf "$config/wizdisco"
echo "Removed."
