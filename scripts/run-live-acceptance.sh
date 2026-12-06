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

retry_delays_raw=${SQWIDIX_LIVE_RETRY_DELAYS-'15 30'}
read -r -a retry_delays <<<"$retry_delays_raw"

log_file=$(mktemp)
trap 'rm -f -- "$log_file"' EXIT

is_non_transient_failure() {
  local rc=$1 file=$2
  if [[ "$rc" -eq 2 || "$rc" -eq 3 || "$rc" -eq 4 || "$rc" -eq 5 ]]; then
    return 0
  fi
  grep -Eiq '(HTTP[[:space:]]*40[13]|\b401\b|\b403\b|unauthorized|forbidden|invalid[_ ]api[_ ]key|ConfigError|Invalid [A-Z_]*LIVE_CONFIG|Live eval requires|must point outside the checkout|must be an external mode-0600)' "$file"
}

cd "$repo/harness"
status=0
attempt=0
max_retries=${#retry_delays[@]}
while true; do
  : > "$log_file"
  status=0
  "$python" -m pytest -q --tb=short -m live_eval tests/test_roles_eval_benchmark.py >"$log_file" 2>&1 || status=$?
  cat "$log_file"
  if [[ "$status" -eq 0 ]]; then
    break
  fi
  if is_non_transient_failure "$status" "$log_file"; then
    break
  fi
  if (( attempt >= max_retries )); then
    break
  fi
  delay=${retry_delays[$attempt]}
  attempt=$((attempt + 1))
  if [[ -n "$delay" && "$delay" != "0" ]]; then
    sleep "$delay"
  fi
done

printf 'utc=%s base_url=%s model=%s status=%s\n' "$(date -u +%FT%TZ)" "$base_url" "$model" "$status"
exit "$status"
