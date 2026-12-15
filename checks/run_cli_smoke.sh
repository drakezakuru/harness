#!/usr/bin/env bash
# 0.1.4.5 W045-17: CLI smoke of the first five minutes on a scripted mock provider.
#
# Usage: checks/run_cli_smoke.sh [PYTHON] [-- extra pytest args]
# Runs harness/tests/test_v0145_cli_smoke.py: init -> doctor -> run (careful/ultra,
# --non-interactive) -> status -> sessions list/show/card -> chat (/btw, /undo, /status).
# Offline: the mock listens on 127.0.0.1 only, HOME is temporary, no keys are read.
# PYTHON needs pytest; by default python3. Budget: < 60 s.
set -euo pipefail
umask 077

root=$(cd "$(dirname "$0")/.." && pwd)
python=${1:-python3}
[ "$#" -gt 0 ] && shift
[ "${1:-}" = "--" ] && shift

cd "$root/harness"
start=$(date +%s)
PYTHONPATH="$root/harness/src:$root/harness-remote/src${PYTHONPATH:+:$PYTHONPATH}" \
  "$python" -m pytest -q -p no:cacheprovider tests/test_v0145_cli_smoke.py "$@"
elapsed=$(( $(date +%s) - start ))
printf 'cli-smoke: ok in %ss\n' "$elapsed"
if [ "$elapsed" -ge 60 ]; then
  printf 'cli-smoke: FAIL budget 60 s exceeded (%ss)\n' "$elapsed" >&2
  exit 1
fi
