#!/usr/bin/env bash
# Keep WebKit and its sandbox helpers from the same system package set as the DEB.
set -euo pipefail
if [[ $# != 3 || $1 != /* || $2 != /* || $3 != /*.AppImage ]]; then
    printf '%s\n' 'Usage: repack-appimage.sh /absolute/package.deb /absolute/linuxdeploy-plugin-appimage.AppImage /absolute/Sqwidix.AppImage' >&2
    exit 2
fi
package=$1
plugin=$2
output=$3
test ! -e "$output"
umask 022
work=$(mktemp -d)
trap 'rm -r -- "$work"' EXIT
mkdir "$work/deb" "$work/appdir" "$work/output"
dpkg-deb --extract "$package" "$work/deb"
appdir=$work/appdir
cp -a "$work/deb/usr" "$appdir/usr"
install -m 0644 "$appdir/usr/share/applications/Sqwidix.desktop" "$appdir/Sqwidix.desktop"
install -m 0644 "$appdir/usr/share/icons/hicolor/256x256/apps/sqwidix-desktop.png" "$appdir/sqwidix-desktop.png"
cp "$appdir/sqwidix-desktop.png" "$appdir/.DirIcon"
cat > "$appdir/AppRun" <<'SH'
#!/bin/sh
set -eu
root=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
export XDG_DATA_DIRS="$root/usr/share:${XDG_DATA_DIRS:-/usr/local/share:/usr/share}"
exec "$root/usr/bin/sqwidix-desktop" "$@"
SH
chmod 0755 "$appdir/AppRun"
test -z "$(find "$appdir" -type f -perm /6000 -print -quit)"
# Do not run linuxdeploy's GTK relocator: it rewrites WebKit's /usr paths to
# relative paths, including bwrap and xdg-dbus-proxy. This app uses system WebKit.
(cd "$work/output"; APPIMAGE_EXTRACT_AND_RUN=1 "$plugin" --appdir "$appdir")
shopt -s nullglob
images=("$work/output"/*.AppImage)
test "${#images[@]}" = 1
install -m 0755 "${images[0]}" "$output"
