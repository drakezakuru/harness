#!/usr/bin/env bash
# Run one canonical CAN scenario on the bench with the approved ZakAPI route.
#
# Usage:
#   checks/run_can.sh SOURCE_DIR KEY_PROFILE OUT_ROOT PROFILE SCENARIO [PYTHON]
#     SOURCE_DIR    checkout root (contains harness/)
#     KEY_PROFILE   TOML with [model] base_url/model/key_file for the approved route
#     OUT_ROOT      directory for case directories
#     PROFILE       model | model+mini
#     SCENARIO      CAN-01 | CAN-02 | CAN-03
#     PYTHON        python with the sqwidix package importable (default: python3)
#
# Env: SQWIDIX_CAN_CASE_PREFIX prefixes the case directory (used by run_corpus.sh
# for retry-* directories); SQWIDIX_CAN_SECONDS/STEPS/MODEL_TIMEOUT set the limits.
#
# Each attempt gets its own case directory with prompt, profile, events, cli log,
# run.json metadata and result.json from checks/corpus.py report.
set -euo pipefail
umask 077

source_dir=$1
key_profile=$2
out_root=$3
profile=$4
scenario=$5
python=${6:-python3}
browser_python=${BROWSER_PYTHON:-$python}

root=$(cd "$(dirname "$0")/.." && pwd)
manifest="$root/checks/corpus/can-corpus.json"
seconds=${SQWIDIX_CAN_SECONDS:-240}
steps=${SQWIDIX_CAN_STEPS:-8}
# The key profile may pin the model call limits itself, including "off" (no cap):
# the corpus runner then passes those values through unchanged. It may also ask
# for streaming (SSE) and a retry window for transient provider errors.
profile_timeout=$(sed -n 's/^timeout = \(.*\)$/\1/p' "$key_profile" | head -1)
profile_max_out=$(sed -n 's/^max_output_tokens = \(.*\)$/\1/p' "$key_profile" | head -1)
profile_stream=$(sed -n 's/^stream = \(.*\)$/\1/p' "$key_profile" | head -1)
profile_wait=$(sed -n 's/^wait_window_s = \(.*\)$/\1/p' "$key_profile" | head -1)
model_timeout=${profile_timeout:-${SQWIDIX_CAN_MODEL_TIMEOUT:-230}}
max_output=${profile_max_out:-16384}
can_stream=${profile_stream:-false}
can_wait_window=${profile_wait:-0}

prompt=$(python3 - "$manifest" "$scenario" <<'PY'
import json, sys
manifest, scenario = json.loads(open(sys.argv[1]).read()), sys.argv[2]
print(manifest["scenarios"][scenario]["prompt"], end="")
PY
)
case_dir="$out_root/${SQWIDIX_CAN_CASE_PREFIX:-}$profile-$scenario-$(date -u +%H%M%S)"
mkdir -p "$case_dir/work" "$case_dir/sessions"

models=$(sed -n 's/^model = "\(.*\)"/\1/p' "$key_profile" | head -1)
base_url=$(sed -n 's/^base_url = "\(.*\)"/\1/p' "$key_profile" | head -1)
key_file=$(sed -n 's/^key_file = "\(.*\)"/\1/p' "$key_profile" | head -1)
{
  printf '[model]\nbase_url = "%s"\nmodel = "%s"\nkey_file = "%s"\ntimeout = %s\nstream = %s\n' \
    "$base_url" "$models" "$key_file" "$model_timeout" "$can_stream"
  [[ "$max_output" != off ]] && printf 'max_output_tokens = %s\n' "$max_output"
  if [[ "$profile" == "model+mini" ]]; then
    printf '\n[model.mini]\nbase_url = "%s"\nmodel = "%s"\nkey_file = "%s"\n' "$base_url" "$models" "$key_file"
    # Only mirror limits the key profile pinned explicitly; without them the mini
    # route keeps the engine defaults, exactly as before.
    [[ -n "$profile_timeout" ]] && printf 'timeout = %s\n' "$profile_timeout"
    [[ -n "$profile_max_out" ]] && printf 'max_output_tokens = %s\n' "$profile_max_out"
    [[ -n "$profile_stream" ]] && printf 'stream = %s\n' "$profile_stream"
  fi
  printf '\n[workspace]\nroot = "%s/work"\n[session]\ndir = "%s/sessions"\ncheckpoint_every = 1\n' "$case_dir" "$case_dir"
  # Owner decision 2026-12-11: "off" means no budget at all for this case.
  limits=()
  [[ "$seconds" != off ]] && limits+=("seconds = $seconds")
  [[ "$steps" != off ]] && limits+=("steps = $steps")
  if [[ ${#limits[@]} -gt 0 ]]; then
    printf '[limits]\n'
    printf '%s\n' "${limits[@]}"
  fi
} > "$case_dir/profile.toml"
printf '%s' "$prompt" > "$case_dir/prompt.txt"

sha=${SQWIDIX_CAN_SHA:-$(git -C "$source_dir" rev-parse HEAD 2>/dev/null || echo uncommitted)}
version=$(cd "$source_dir/harness" && PYTHONPATH=src "$python" -m sqwidix.cli --version 2>/dev/null | tail -1 || echo unknown)
python3 - "$case_dir" "$sha" "$version" "$scenario" "$profile" "$seconds" "$steps" "$model_timeout" "$max_output" "$can_wait_window" "$can_stream" "$prompt" <<'PY'
import hashlib, json, sys
case, sha, version, scenario, profile, seconds, steps, model_timeout, max_output, can_wait_window, can_stream, prompt = sys.argv[1:13]
def _limit(raw):
    raw = str(raw)
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        raw = raw[1:-1]
    if raw == "off":
        return None
    return int(raw) if raw.isdigit() else raw
json.dump({
    "captured_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
    "sha": sha, "version": version, "scenario": scenario, "profile": profile,
    "variant": "canonical",
    "flags": ["run", "--offline", "--non-interactive", "--mode", "ultra", "--wait-window", str(_limit(can_wait_window)),
              "--json"],
    "limits": {"seconds": _limit(seconds), "steps": _limit(steps), "model_timeout_s": _limit(model_timeout),
               "max_output_tokens": _limit(max_output), "stream": can_stream == "true"},
    "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
}, open(f"{case}/run.json", "w"), ensure_ascii=False, indent=1)
PY

printf '%s START %s %s\n' "$(date -u +%FT%TZ)" "$profile" "$scenario" | tee "$case_dir/outcome.txt"
rc=0
start=$SECONDS
cd "$source_dir/harness"
if [[ "$seconds" == off ]]; then
  PYTHONPATH="$PWD/src" "$python" -m sqwidix.cli run \
    --offline --non-interactive --mode ultra --wait-window "$can_wait_window" \
    --config "$case_dir/profile.toml" --json "$prompt" \
    </dev/null >"$case_dir/events.jsonl" 2>"$case_dir/cli.log" || rc=$?
else
  PYTHONPATH="$PWD/src" timeout -k 5 $((seconds + 10)) "$python" -m sqwidix.cli run \
    --offline --non-interactive --mode ultra --wait-window "$can_wait_window" \
    --config "$case_dir/profile.toml" --json "$prompt" \
    </dev/null >"$case_dir/events.jsonl" 2>"$case_dir/cli.log" || rc=$?
fi
printf '%s END %s cli_exit=%s wall=%ss\n' "$(date -u +%FT%TZ)" "$scenario" "$rc" "$((SECONDS - start))" | tee -a "$case_dir/outcome.txt"

PYTHONPATH="$root" "$browser_python" "$root/checks/corpus.py" report \
  --case "$case_dir" --scenario "$scenario" --shot-dir "$case_dir/shots" --json > "$case_dir/result.json"
python3 - "$case_dir" <<'PY'
import json, sys
result = json.load(open(f"{sys.argv[1]}/result.json"))
cli, check, spend = result["cli"], result["artifact_check"], result["spend"]
print(f"{result['scenario']} profile={result['profile']} cli_exit={cli['exit_code']} "
      f"stop={cli['stop_reason']} protocol_errors={cli['protocol_errors']} "
      f"artifact={'ok' if check['passed'] else check['reason']} "
      f"steps={spend['steps']} tokens={spend['input_tokens']}/{spend['output_tokens']} "
      f"unknown={spend['unknown_usage_calls']}")
PY
exit "$rc"
