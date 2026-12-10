#!/usr/bin/env bash
# Live delegation smoke: [model] + [model.mini], spawn -> read -> finish -> wait_children.
#
# Usage: checks/run_smoke.sh SOURCE_DIR KEY_PROFILE OUT_DIR [PYTHON]
# Requires the approved ZakAPI route in KEY_PROFILE ([model] base_url/model/key_file).
set -euo pipefail
umask 077

source_dir=$1
key_profile=$2
out_dir=$3
python=${4:-python3}
browser_python=${BROWSER_PYTHON:-$python}

root=$(cd "$(dirname "$0")/.." && pwd)
case_dir="$out_dir/smoke-$(date -u +%H%M%S)"
mkdir -p "$case_dir/work" "$case_dir/sessions"
printf 'sqwidix-mini-fixture-42\n' > "$case_dir/work/message.txt"

base_url=$(sed -n 's/^base_url = "\(.*\)"/\1/p' "$key_profile" | head -1)
model=$(sed -n 's/^model = "\(.*\)"/\1/p' "$key_profile" | head -1)
key_file=$(sed -n 's/^key_file = "\(.*\)"/\1/p' "$key_profile" | head -1)
{
  printf '[model]\nbase_url = "%s"\nmodel = "%s"\nkey_file = "%s"\ntimeout = 230\nmax_output_tokens = 16384\n' \
    "$base_url" "$model" "$key_file"
  printf '\n[model.mini]\nbase_url = "%s"\nmodel = "%s"\nkey_file = "%s"\n' "$base_url" "$model" "$key_file"
  printf '\n[workspace]\nroot = "%s/work"\n[session]\ndir = "%s/sessions"\ncheckpoint_every = 1\n' "$case_dir" "$case_dir"
  printf '[limits]\nseconds = 240\nsteps = 8\n'
} > "$case_dir/profile.toml"

cat > "$case_dir/prompt.txt" <<'PROMPT'
Test delegation on this read-only fixture. Your first final response must be exactly {"action":"spawn","params":{"role":"researcher","goal":"Use the read action once with params.path message.txt, then finish with a summary quoting the file content. Use one JSON object with action and params per final response."}}. Your next response must be {"action":"wait_children","params":{}}. After the child result is received, finish with params.summary quoting the content reported by that child. The entire final response is a single JSON object, with no tags, fences, prose or native tool calls. The parent must not read the file directly.
PROMPT

sha=${SQWIDIX_SMOKE_SHA:-$(git -C "$source_dir" rev-parse HEAD 2>/dev/null || echo uncommitted)}
python3 - "$case_dir" "$sha" <<'PY'
import hashlib, json, sys
from datetime import datetime, timezone
case, sha = sys.argv[1:3]
prompt = open(f"{case}/prompt.txt").read()
json.dump({
    "captured_at": datetime.now(timezone.utc).isoformat(),
    "sha": sha, "version": "0.1.1", "scenario": "SMOKE-MINI", "profile": "model+mini",
    "variant": "canonical", "flags": ["run", "--offline", "--non-interactive", "--mode", "ultra", "--wait-window", "0", "--json"],
    "limits": {"seconds": 240, "steps": 8, "model_timeout_s": 230},
    "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
}, open(f"{case}/run.json", "w"), ensure_ascii=False, indent=1)
PY

rc=0
start=$SECONDS
cd "$source_dir/harness"
PYTHONPATH="$PWD/src" timeout -k 5 250 "$python" -m sqwidix.cli run \
  --offline --non-interactive --mode ultra --wait-window 0 \
  --config "$case_dir/profile.toml" --json "$(cat "$case_dir/prompt.txt")" \
  </dev/null >"$case_dir/events.jsonl" 2>"$case_dir/cli.log" || rc=$?
wall=$((SECONDS - start))

PYTHONPATH="$root" "$browser_python" "$root/checks/corpus.py" report \
  --case "$case_dir" --scenario CAN-02 --artifact "$case_dir/work/message.txt" \
  --json > "$case_dir/result.json" || true
python3 - "$case_dir" "$rc" "$wall" <<'PY'
import json, sys
from pathlib import Path
case, rc, wall = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
result = json.load(open(f"{case}/result.json"))
cli, spend = result["cli"], result["spend"]
journal: list[dict] = []
for path in Path(case).glob("sessions/*/session.jsonl"):
    journal += [json.loads(line) for line in path.read_text().splitlines()]
children = [row for row in journal if row.get("kind") == "agent_started" and row.get("depth", 0) > 0]
reads = [row for row in journal if row.get("tool") == "read" and row.get("ok")]
summary = json.dumps(cli.get("summary") or "", ensure_ascii=False)
fixture = "sqwidix-mini-fixture-42" in summary
print(json.dumps({
    "cli_exit": rc, "stop_reason": cli["stop_reason"], "protocol_errors": cli["protocol_errors"],
    "seconds": wall, "steps": spend["steps"], "tokens": [spend["input_tokens"], spend["output_tokens"]],
    "unknown_usage_calls": spend["unknown_usage_calls"],
    "children_started": len(children), "child_reads": len(reads),
    "fixture_in_summary": fixture,
}, ensure_ascii=False))
assert rc == 0 and cli["stop_reason"] == "finish" and cli["protocol_errors"] == 0
assert len(children) == 1 and len(reads) == 1 and fixture
PY
echo "smoke ok"
exit "$rc"
