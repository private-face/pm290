#!/bin/sh
# Build the pm290-cups noarch RPM into ./dist. Needs rpmbuild (e.g. inside a
# toolbox/distrobox container). Install on Silverblue with:
#   rpm-ostree install ./dist/pm290-cups-*.noarch.rpm && systemctl reboot
set -eu
here=$(cd "$(dirname "$0")/.." && pwd)
top=$(mktemp -d)
trap 'rm -rf "$top"' EXIT
mkdir -p "$top/SOURCES"
cp "$here/pm290.py" "$here/cups/pm290-backend" "$here/cups/pm290.ppd" "$here/cups/pm290-cups.cil" \
   "$here/LICENSE" "$here/THIRD_PARTY_NOTICES" "$top/SOURCES/"
rpmbuild -bb \
    --define "_topdir $top" \
    --define "dist .fc44" \
    --define "_binary_payload w9.gzdio" \
    "$here/packaging/pm290-cups.spec"
mkdir -p "$here/dist"
find "$top/RPMS" -name '*.rpm' -exec cp {} "$here/dist/" \;
ls -l "$here/dist"
