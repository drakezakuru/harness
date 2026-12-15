#!/usr/bin/env bash
# Preview (default) or remove stale gitignored E2E build folders harness-app/dist/e2e-*.
#
# Usage: scripts/cleanup-e2e-dist.sh [--apply] [--root REPO]
#   default   dry run: list what would be removed, with sizes; nothing is deleted
#   --apply   remove the listed folders
# Safety: only direct children harness-app/dist/e2e-* that are real directories (no
# symlinks), resolve inside harness-app/dist/, are ignored by git (git check-ignore)
# and contain no tracked files. Anything else is reported and skipped.
set -euo pipefail

apply=0
root=$(cd "$(dirname "$0")/.." && pwd -P)
while [ "$#" -gt 0 ]; do
  case "$1" in
    --apply) apply=1 ;;
    --root) shift; root=$(cd "${1:?--root needs a path}" && pwd -P) ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
  shift
done

git -C "$root" rev-parse --is-inside-work-tree >/dev/null
dist="$root/harness-app/dist"
if [ -L "$dist" ]; then
  printf 'refuse: %s is a symlink\n' "$dist" >&2
  exit 1
fi
if [ ! -d "$dist" ]; then
  printf 'nothing to do: %s does not exist\n' "$dist"
  exit 0
fi
dist_real=$(cd "$dist" && pwd -P)

found=0
removed=0
skipped=0
shopt -s nullglob
for candidate in "$dist"/e2e-*; do
  rel=${candidate#"$root"/}
  if [ -L "$candidate" ] || [ ! -d "$candidate" ]; then
    printf 'skip %s: not a real directory\n' "$rel"; skipped=$((skipped + 1)); continue
  fi
  real=$(cd "$candidate" && pwd -P)
  if [ "$(dirname "$real")" != "$dist_real" ]; then
    printf 'skip %s: resolves outside harness-app/dist/\n' "$rel"; skipped=$((skipped + 1)); continue
  fi
  if ! git -C "$root" check-ignore -q -- "$rel/"; then
    printf 'skip %s: not ignored by git\n' "$rel"; skipped=$((skipped + 1)); continue
  fi
  if [ -n "$(git -C "$root" ls-files -- "$rel" | head -n 1)" ]; then
    printf 'skip %s: contains tracked files\n' "$rel"; skipped=$((skipped + 1)); continue
  fi
  found=$((found + 1))
  size=$(du -sh -- "$candidate" 2>/dev/null | cut -f1)
  if [ "$apply" -eq 1 ]; then
    rm -rf --one-file-system -- "$candidate"
    removed=$((removed + 1))
    printf 'removed %s (%s)\n' "$rel" "$size"
  else
    printf 'would remove %s (%s)\n' "$rel" "$size"
  fi
done

if [ "$apply" -eq 1 ]; then
  printf 'removed %d, skipped %d\n' "$removed" "$skipped"
else
  printf 'dry run: %d to remove, %d skipped; rerun with --apply to delete\n' "$found" "$skipped"
fi
