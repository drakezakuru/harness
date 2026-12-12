#!/usr/bin/env bash
# Run the canonical CAN corpus (and the EDIT-01 code-editing scenario).
#
# Usage:
#   checks/run_corpus.sh SOURCE_DIR KEY_PROFILE OUT_ROOT
#     [--profile model|model+mini] [--scenario CAN-01|CAN-02|CAN-03|EDIT-01]
#     [--sandbox local|docker] [--retry-failed] [--dry-run] [--python PY]
#     [--browser-python BP]
#
# Env: SQWIDIX_CAN_SHA, SQWIDIX_CAN_SECONDS, SQWIDIX_CAN_STEPS,
#      SQWIDIX_CAN_MODEL_TIMEOUT, SQWIDIX_LLM_HEALTH=0|1 (default 1),
#      SQWIDIX_EDIT_SANDBOX=local|docker (default local), BROWSER_PYTHON.
#
# EDIT-01 is the code-editing scenario: it runs once with the `model` profile,
# takes one model attempt plus at most one second chance, and is judged by
# green tests + diff guard (calc.py only). Docker is never a silent fallback:
# an unavailable daemon is recorded as `sandbox_unavailable`.
#
# Health gate: `corpus.py health --config KEY_PROFILE` runs before every case;
# an unavailable provider skips the case without spending tokens and logs
# `provider_unavailable` to the orchestrator log only.
#
# --retry-failed repeats only cases that stopped with `model_error` and a
# confirmed external classification (`server_error`), once, in a `retry-*`
# directory. The original record is never replaced.
#
# Exit: 0 all cases finish; 1 some case is unfinished; 2 bad arguments/config.
set -uo pipefail
umask 077

usage() {
  sed -n '2,27p' "$0" | sed 's/^# \{0,1\}//'
}

if [[ $# -lt 3 ]]; then
  usage >&2
  exit 2
fi

source_dir=$1
key_profile=$2
out_root=$3
shift 3

profiles=()
scenarios=()
profiles_explicit=0
retry_failed=0
dry_run=0
python=python3
browser_python=${BROWSER_PYTHON:-}
sandbox=${SQWIDIX_EDIT_SANDBOX:-local}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --profile) [[ $# -ge 2 ]] || { echo "run_corpus: --profile needs a value" >&2; exit 2; }; profiles+=("$2"); profiles_explicit=1; shift 2 ;;
    --scenario) [[ $# -ge 2 ]] || { echo "run_corpus: --scenario needs a value" >&2; exit 2; }; scenarios+=("$2"); shift 2 ;;
    --sandbox) [[ $# -ge 2 ]] || { echo "run_corpus: --sandbox needs a value" >&2; exit 2; }; sandbox=$2; shift 2 ;;
    --retry-failed) retry_failed=1; shift ;;
    --dry-run) dry_run=1; shift ;;
    --python) [[ $# -ge 2 ]] || { echo "run_corpus: --python needs a value" >&2; exit 2; }; python=$2; shift 2 ;;
    --browser-python) [[ $# -ge 2 ]] || { echo "run_corpus: --browser-python needs a value" >&2; exit 2; }; browser_python=$2; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "run_corpus: unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

[[ -n "$browser_python" ]] || browser_python=$python
[[ ${#profiles[@]} -gt 0 ]] || profiles=(model model+mini)
[[ ${#scenarios[@]} -gt 0 ]] || scenarios=(CAN-01 CAN-02 CAN-03)

manifest="$source_dir/checks/corpus/can-corpus.json"
runner="$source_dir/checks/run_can.sh"
corpus_tool="$source_dir/checks/corpus.py"
code_edit_tool="$source_dir/checks/code_edit.py"
[[ -d "$source_dir/harness" ]] || { echo "run_corpus: SOURCE_DIR has no harness/: $source_dir" >&2; exit 2; }
[[ -f "$manifest" ]] || { echo "run_corpus: no corpus manifest: $manifest" >&2; exit 2; }
[[ -x "$runner" || -f "$runner" ]] || { echo "run_corpus: no checks/run_can.sh in $source_dir" >&2; exit 2; }
[[ -f "$corpus_tool" ]] || { echo "run_corpus: no checks/corpus.py in $source_dir" >&2; exit 2; }
[[ -f "$key_profile" ]] || { echo "run_corpus: no key profile: $key_profile" >&2; exit 2; }
for profile in "${profiles[@]}"; do
  case "$profile" in
    model|model+mini) ;;
    *) echo "run_corpus: unknown profile: $profile (model|model+mini)" >&2; exit 2 ;;
  esac
done
for scenario in "${scenarios[@]}"; do
  case "$scenario" in
    CAN-01|CAN-02|CAN-03|EDIT-01) ;;
    *) echo "run_corpus: unknown scenario: $scenario (CAN-01..CAN-03|EDIT-01)" >&2; exit 2 ;;
  esac
  if [[ "$scenario" == "EDIT-01" ]]; then
    [[ -f "$code_edit_tool" ]] || { echo "run_corpus: no checks/code_edit.py in $source_dir" >&2; exit 2; }
    [[ -f "$source_dir/checks/fixtures/code-edit/calc.py" ]] || {
      echo "run_corpus: no checks/fixtures/code-edit fixture in $source_dir" >&2; exit 2; }
    if [[ "$profiles_explicit" == 1 ]]; then
      for profile in "${profiles[@]}"; do
        if [[ "$profile" != "model" ]]; then
          echo "run_corpus: EDIT-01 runs once with profile model (got $profile)" >&2
          exit 2
        fi
      done
    fi
  fi
done
case "$sandbox" in
  local|docker) ;;
  *) echo "run_corpus: unknown sandbox: $sandbox (local|docker)" >&2; exit 2 ;;
esac

seconds=${SQWIDIX_CAN_SECONDS:-240}
steps=${SQWIDIX_CAN_STEPS:-8}
for value in "$seconds" "$steps"; do
  if [[ "$value" != off && ! "$value" =~ ^[0-9]+$ ]]; then
    echo "run_corpus: limits must be a positive integer or 'off': $value" >&2
    exit 2
  fi
done
model_timeout=${SQWIDIX_CAN_MODEL_TIMEOUT:-230}
sha=${SQWIDIX_CAN_SHA:-$(git -C "$source_dir" rev-parse --short HEAD 2>/dev/null || echo uncommitted)}
health_enabled=${SQWIDIX_LLM_HEALTH:-1}

plan_lines=()
for profile in "${profiles[@]}"; do
  for scenario in "${scenarios[@]}"; do
    # EDIT-01 is one run on the single `model` route (Q6: an additional scenario,
    # CAN KPI are untouched); skip the duplicated mini profile silently.
    if [[ "$scenario" == "EDIT-01" && "$profile" != "model" ]]; then
      continue
    fi
    plan_lines+=("$profile $scenario")
  done
done

if [[ "$dry_run" == 1 ]]; then
  echo "corpus dry-run"
  echo "  source:   $source_dir"
  echo "  profile:  $key_profile"
  echo "  out:      $out_root"
  echo "  sha:      $sha"
  echo "  limits:   seconds=$seconds steps=$steps model_timeout=$model_timeout"
  echo "  sandbox:  $sandbox"
  echo "  health:   $([[ "$health_enabled" == 1 ]] && echo on || echo off)"
  echo "  retry:    $([[ "$retry_failed" == 1 ]] && echo on || echo off)"
  echo "  cases:    ${#plan_lines[@]}"
  for line in "${plan_lines[@]}"; do
    echo "    - $line"
  done
  exit 0
fi

mkdir -p "$out_root" || { echo "run_corpus: cannot create $out_root" >&2; exit 2; }
log="$out_root/orchestrator.log"
: > "$log"

log_line() {
  printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" | tee -a "$log"
}

run_case() {
  local profile=$1 scenario=$2 prefix=$3
  local started rc
  started=$(date -u +%FT%TZ)
  log_line "START profile=$profile scenario=$scenario prefix=${prefix:-none}"
  if [[ "$scenario" == "EDIT-01" ]]; then
    local case_dir
    case_dir="$out_root/${prefix:-}${profile}-${scenario}-$(date -u +%H%M%S)"
    SQWIDIX_CAN_SHA="$sha" "$python" "$code_edit_tool" run \
      --case "$case_dir" --profile "$key_profile" --source "$source_dir" \
      --seconds "$seconds" --steps "$steps" --sandbox "$sandbox" \
      --model-timeout "$model_timeout" >> "$log" 2>&1
    rc=$?
  else
    SQWIDIX_CAN_CASE_PREFIX="$prefix" SQWIDIX_CAN_SHA="$sha" \
      SQWIDIX_CAN_SECONDS="$seconds" SQWIDIX_CAN_STEPS="$steps" \
      SQWIDIX_CAN_MODEL_TIMEOUT="$model_timeout" BROWSER_PYTHON="$browser_python" \
      bash "$runner" "$source_dir" "$key_profile" "$out_root" "$profile" "$scenario" "$python" >> "$log" 2>&1
    rc=$?
  fi
  log_line "END profile=$profile scenario=$scenario rc=$rc started=$started"
  return "$rc"
}

sandbox_gate() {
  [[ "$1" != "EDIT-01" || "$sandbox" != "docker" ]] ||
    timeout 10 docker image inspect python:3.14-slim >/dev/null 2>&1
}

health_gate() {
  if [[ "$health_enabled" != 1 ]]; then
    return 0
  fi
  local payload
  if payload=$("$python" "$corpus_tool" health --config "$key_profile" --json 2>&1); then
    return 0
  fi
  log_line "provider_unavailable $(printf '%s' "$payload" | tr '\n' ' ' | cut -c1-400)"
  return 1
}

unfinished=0
skipped=0
for profile in "${profiles[@]}"; do
  for scenario in "${scenarios[@]}"; do
    # EDIT-01 is a single run on the `model` route (see plan_lines).
    if [[ "$scenario" == "EDIT-01" && "$profile" != "model" ]]; then
      continue
    fi
    if ! sandbox_gate "$scenario"; then
      skipped=$((skipped + 1))
      log_line "SKIP profile=$profile scenario=$scenario reason=sandbox_unavailable"
      continue
    fi
    if ! health_gate; then
      skipped=$((skipped + 1))
      log_line "SKIP profile=$profile scenario=$scenario reason=provider_unavailable"
      continue
    fi
    if ! run_case "$profile" "$scenario" ""; then
      unfinished=$((unfinished + 1))
    fi
  done
done

if [[ "$retry_failed" == 1 ]]; then
  retry_plan=$("$python" - "$out_root" <<'PY'
import json
import pathlib
import sys

root = pathlib.Path(sys.argv[1])
for case in sorted(path for path in root.iterdir() if path.is_dir() and not path.name.startswith("retry-")):
    result_path = case / "result.json"
    if not result_path.is_file():
        continue
    try:
        result = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        continue
    cli = result.get("cli") or {}
    summary = str(cli.get("summary") or "")
    if result.get("stop_reason") == "model_error" and "server_error" in summary:
        print(f"{result.get('profile')}\t{result.get('scenario')}")
PY
)
  while IFS=$'\t' read -r profile scenario; do
    [[ -n "${profile:-}" && -n "${scenario:-}" ]] || continue
    if ! sandbox_gate "$scenario"; then
      log_line "RETRY-SKIP profile=$profile scenario=$scenario reason=sandbox_unavailable"
      continue
    fi
    if ! health_gate; then
      log_line "RETRY-SKIP profile=$profile scenario=$scenario reason=provider_unavailable"
      continue
    fi
    log_line "RETRY profile=$profile scenario=$scenario reason=model_error"
    run_case "$profile" "$scenario" "retry-" || true
  done <<< "$retry_plan"
fi

summary_rc=0
"$python" "$corpus_tool" summary --root "$out_root" --json-out "$out_root/summary.json" >> "$log" 2>&1 || summary_rc=$?

counts=$("$python" - "$out_root" <<'PY'
import json
import pathlib
import sys

root = pathlib.Path(sys.argv[1])
total = finish = 0
for case in sorted(path for path in root.iterdir() if path.is_dir()):
    result_path = case / "result.json"
    if not result_path.is_file():
        continue
    try:
        result = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        total += 1
        continue
    total += 1
    if result.get("scenario") == "EDIT-01":
        # EDIT-01 is judged by green tests + diff guard, not by the final reply.
        if (result.get("artifact_check") or {}).get("passed") is True:
            finish += 1
    elif result.get("stop_reason") == "finish" and (result.get("cli") or {}).get("exit_code") == 0:
        finish += 1
print(f"{total} {finish}")
PY
)
read -r total finish <<< "$counts"
echo "CORPUS total=${total} finish=${finish} skipped=${skipped} unfinished=$((total - finish))"
echo "CORPUS summary: $out_root/summary.json"

if [[ "$summary_rc" == 2 ]]; then
  echo "run_corpus: summary reported unreadable result.json" >&2
  exit 2
fi
if [[ "$total" -gt 0 && "$finish" -eq "$total" ]]; then
  exit 0
fi
exit 1
