#!/bin/sh
# Removes Hue Vibe RGBA. Saved settings stay in ~/.config/hue-vibe-rgba unless you pass --settings.
set -eu
data=${XDG_DATA_HOME:-$HOME/.local/share}
config=${XDG_CONFIG_HOME:-$HOME/.config}
rm -rf "$data/hue-vibe-rgba"
rm -f "$data/applications/hue-vibe-rgba.desktop" "$config/autostart/hue-vibe-rgba.desktop"
[ "${1:-}" = "--settings" ] && rm -rf "$config/hue-vibe-rgba"
echo "Removed."
