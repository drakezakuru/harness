#!/bin/sh
# Optional no-FUSE launcher for a verified Sqwidix AppImage.
set -eu

usage() {
    printf '%s\n' 'Usage: sh Sqwidix-…-run.sh [--extract-and-run] /absolute/path/to/Sqwidix.AppImage'
}

case ${1:-} in
    -h|--help) usage; exit 0 ;;
esac
extract=false
if [ "${1:-}" = --extract-and-run ]; then
    extract=true
    shift
fi
if [ "$#" -ne 1 ]; then
    usage >&2
    exit 2
fi
case $1 in
    /*.AppImage) image=$1 ;;
    *) usage >&2; exit 2 ;;
esac
if [ "$(id -u)" -eq 0 ] || [ ! -f "$image" ] || [ ! -x "$image" ] || [ -u "$image" ] || [ -g "$image" ]; then
    printf '%s\n' 'Use a verified executable Sqwidix AppImage without set-ID bits as a regular user.' >&2
    exit 2
fi
if [ "$extract" = true ]; then
    exec "$image" --appimage-extract-and-run
fi
exec "$image"
