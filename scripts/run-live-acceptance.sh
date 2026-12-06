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
# Endpoint and model come from sqwidix.live_provider; the environment only names the profile.
# The checkout path keeps this working before `pip install -e ./harness`.
export PYTHONPATH="$repo/harness/src${PYTHONPATH:+:$PYTHONPATH}"
read -r base_url model <<<"$("$python" -c 'from sqwidix.live_provider import LIVE_BASE_URL, LIVE_MODEL; print(LIVE_BASE_URL, LIVE_MODEL)')"
cd "$repo/harness"
status=0
"$python" -m pytest -q --tb=short -m live_eval tests/test_roles_eval_benchmark.py || status=$?
if [[ "$status" -ne 0 ]]; then
  sleep 5
  status=0
  "$python" -m pytest -q --tb=short -m live_eval tests/test_roles_eval_benchmark.py || status=$?
fi
printf 'utc=%s base_url=%s model=%s status=%s\n' "$(date -u +%FT%TZ)" "$base_url" "$model" "$status"
exit "$status"
