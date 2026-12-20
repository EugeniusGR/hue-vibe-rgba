#!/bin/sh
# Makes dist/hue-vibe-rgba-VERSION.tar.gz. Owner names and times are left out of the archive.
set -eu
cd "$(dirname -- "$0")"
name=hue-vibe-rgba-${1:?usage: ./build.sh VERSION}
mkdir -p dist
tar --sort=name --owner=0 --group=0 --numeric-owner --mtime='2000-01-01 UTC' \
    --transform "s,^,$name/," -cf - LICENSE README.md install.sh uninstall.sh hue_vibe_rgba.py | gzip -9n > "dist/$name.tar.gz"
cd dist && sha256sum "$name.tar.gz" > "$name.tar.gz.sha256" && cat "$name.tar.gz.sha256"
