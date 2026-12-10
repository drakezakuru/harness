#!/usr/bin/env bash
# REPO-04 runner: prove the actual network isolation scope.
#
# Usage:
#   scripts/run-repo04.sh SOURCE_DIR [OUT_JSON]
#
# The runner records its own netns inode, runs
# `backend/scripts/code_action_scenario.py` inside `sudo unshare -n --`, and
# compares the inode the scenario reports:
#   different inode  -> namespace=true, the direct network action must give ENETUNREACH;
#   same inode       -> namespace=false, the report keeps the exact unshare error
#                       and the python-socket-denial limitation with a retry condition.
#
# Env: SQWIDIX_PYTHON (interpreter with backend imports), TMPDIR (disk-backed).
# Exit: 0 scenario PASS with proven namespace or a documented limitation;
#       1 scenario FAIL or the network probe contradicts the namespace claim;
#       2 bad arguments or missing scenario.
set -uo pipefail
umask 077

usage() { sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'; }

if [[ $# -lt 1 ]]; then usage >&2; exit 2; fi
source_dir=$1
out=${2:-$PWD/repo04.json}
python=${SQWIDIX_PYTHON:-python3}
scenario="$source_dir/backend/scripts/code_action_scenario.py"
[[ -f "$scenario" ]] || { echo "repo04: no $scenario" >&2; exit 2; }
[[ -d "$source_dir/harness" && -d "$source_dir/backend" ]] || { echo "repo04: SOURCE_DIR is not a checkout" >&2; exit 2; }

tmp=${TMPDIR:-/tmp}
raw=$(mktemp -p "$tmp" repo04-scenario.XXXXXX.json) || exit 2
runner_inode=$(stat -Lc %i /proc/self/ns/net 2>/dev/null || echo "")
[[ -n "$runner_inode" ]] || { echo "repo04: cannot read /proc/self/ns/net" >&2; exit 2; }

export PYTHONPATH="$source_dir/backend:$source_dir/harness/src:$source_dir"
namespace=0
unshare_error=""
if command -v unshare >/dev/null && sudo -n true 2>/dev/null; then
  if sudo -n unshare -n -- env TMPDIR="$tmp" PYTHONPATH="$PYTHONPATH" \
       "$python" "$scenario" --out "$raw" >"$tmp/repo04-stdout.txt" 2>"$tmp/repo04-stderr.txt"; then
    namespace=1
  else
    unshare_error=$(tail -c 600 "$tmp/repo04-stderr.txt" | tr '\n' ' ')
  fi
else
  unshare_error="sudo -n unshare not available"
fi
if [[ "$namespace" != 1 ]]; then
  "$python" "$scenario" --out "$raw" >"$tmp/repo04-stdout.txt" 2>>"$tmp/repo04-stderr.txt" || true
fi

"$python" - "$raw" "$out" "$runner_inode" "$namespace" "$unshare_error" "$scenario" <<'PY'
import json
import pathlib
import sys
from importlib.util import module_from_spec, spec_from_file_location

raw_path, out_path, runner_inode, namespace, unshare_error, scenario_path = sys.argv[1:7]
report = json.loads(pathlib.Path(raw_path).read_text(encoding="utf-8"))
spec = spec_from_file_location("code_action_scenario", scenario_path)
module = module_from_spec(spec)
spec.loader.exec_module(module)
isolation = module.build_isolation(int(runner_inode), report.get("netns_inode"),
                                    report.get("direct_network") or {})
if namespace != "1":
    isolation["namespace"] = False
    if unshare_error:
        isolation["unshare_error"] = unshare_error
    if "network_scope=python-socket-denial" not in isolation["limitations"]:
        isolation["limitations"].append("network_scope=python-socket-denial")
    isolation["retry_condition"] = "host with CAP_SYS_ADMIN or unprivileged userns enabled"
report["isolation"] = isolation
pathlib.Path(out_path).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(f"REPO-04 {report['verdict']} namespace={str(isolation['namespace']).lower()} "
      f"runner_inode={runner_inode} scenario_inode={report.get('netns_inode')} "
      f"network={isolation['network'].get('errno_name')} "
      f"limitations={','.join(isolation['limitations']) or 'none'}")
ok = report["verdict"] == "PASS" and (
    not isolation["namespace"] or isolation["network"].get("errno_name") == "ENETUNREACH")
sys.exit(0 if ok else 1)
PY
rc=$?
rm -f "$raw"
exit "$rc"
