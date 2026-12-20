#!/bin/sh
# Makes dist/wizdisco-VERSION.tar.gz. Owner names and times are left out of the archive.
set -eu
cd "$(dirname -- "$0")"
name=wizdisco-${1:?usage: ./build.sh VERSION}
mkdir -p dist
tar --sort=name --owner=0 --group=0 --numeric-owner --mtime='2000-01-01 UTC' \
    --transform "s,^,$name/," -cf - README.md install.sh uninstall.sh wizdisco.py | gzip -9n > "dist/$name.tar.gz"
cd dist && sha256sum "$name.tar.gz" > "$name.tar.gz.sha256" && cat "$name.tar.gz.sha256"
