#!/bin/sh
# Installs WiZ Disco for the current user. No root needed.
#   ./install.sh               install, with an entry in the app menu
#   ./install.sh --autostart   also start it in the tray at login
set -eu
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
data=${XDG_DATA_HOME:-$HOME/.local/share}
config=${XDG_CONFIG_HOME:-$HOME/.config}
app=$data/wizdisco/wizdisco.py

if ! python3 -c 'import numpy, PyQt6.QtNetwork, PyQt6.QtWidgets' 2>/dev/null; then
    echo "WiZ Disco needs Python 3 with PyQt6 and NumPy. Install them first:" >&2
    echo "  Arch, CachyOS:   sudo pacman -S python-pyqt6 python-numpy" >&2
    echo "  Debian, Ubuntu:  sudo apt install python3-pyqt6 python3-numpy" >&2
    echo "  Fedora:          sudo dnf install python3-pyqt6 python3-numpy" >&2
    exit 1
fi
command -v grim >/dev/null || echo "Note: install grim to use \"Follow screen\"."
command -v parec >/dev/null || echo "Note: install parec (libpulse or pulseaudio-utils) to use \"Follow music\"."
command -v openrgb >/dev/null || echo "Note: install openrgb to use \"Sync with PC\"."

entry() {  # $1: extra arguments
    cat <<END
[Desktop Entry]
Type=Application
Name=WiZ Disco
Comment=Control WiZ lights
Exec=python3 "$app"$1
Icon=preferences-desktop-color
Terminal=false
Categories=Utility;
END
}

mkdir -p "$data/wizdisco" "$data/applications"
install -m755 "$here/wizdisco.py" "$app"
entry "" > "$data/applications/wizdisco.desktop"
if [ "${1:-}" = "--autostart" ]; then
    mkdir -p "$config/autostart"
    entry " --minimized" > "$config/autostart/wizdisco.desktop"
fi
echo "Installed. Open WiZ Disco from your app menu."
