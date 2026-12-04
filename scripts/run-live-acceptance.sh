#!/usr/bin/env bash
set -euo pipefail
repo=$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
config=${SQWIDIX_LIVE_CONFIG:-${HARNESS_LIVE_CONFIG:-}}
if [[ -z "$config" || ! -f "$config" ]]; then
  printf '%s\n' 'Set a private external SQWIDIX_LIVE_CONFIG before opting into live validation.' >&2
  exit 2
fi
export SQWIDIX_LIVE_CONFIG="$config"
python=${PYTHON:-python3}
cd "$repo/harness"
status=0
"$python" -m pytest -q --tb=short -m live_eval tests/test_roles_eval_benchmark.py || status=$?
printf 'utc=%s model=%s status=%s\n' "$(date -u +%FT%TZ)" 'free/deepseek/deepseek-v4.1-flash-1017:free' "$status"
exit "$status"
