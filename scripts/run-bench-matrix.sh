#!/usr/bin/env bash
# Executable bench-matrix recipe (the v0.1.2 recipe as code).
#
# Usage:
#   scripts/run-bench-matrix.sh WORK_DIR --sha SHA [--print-plan]
#
# Environment:
#   SQWIDIX_MATRIX_PYTHON        python with harness deps for core/wheel/frontend (default python3)
#   SQWIDIX_MATRIX_FULL_PYTHON   python with backend deps for server/backend/pg (default $SQWIDIX_MATRIX_PYTHON)
#   SQWIDIX_MATRIX_PNPM          pnpm launcher (default: pnpm from PATH)
#   SQWIDIX_RUST_BIN_DIR         directory with cargo/rustc (optional)
#   SQWIDIX_TAURI_DRIVER_DIR     directory with tauri-driver (optional)
#   SQWIDIX_MATRIX_JOBS          parallel suite jobs for cargo (default 3)
#   SQWIDIX_BENCH_PROFILE        key profile for the optional repo05/repo06/smoke suites
#   SQWIDIX_PROMPTFOO            promptfoo executable for repo05
#   SQWIDIX_MATRIX_NODE          node executable for repo05 (otherwise detected)
#
# The snapshot is `git archive SHA` into WORK_DIR/{source,wheel,engine-src}; the
# wheel suite and every python venv use TMPDIR on disk, never tmpfs /tmp.
# `--print-plan` prints the suites and commands without extracting or running.
set -uo pipefail
umask 077

usage() { sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; }

if [[ $# -lt 1 ]]; then usage >&2; exit 2; fi
work_dir=$1; shift
sha=""
print_plan=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --sha) [[ $# -ge 2 ]] || { echo "matrix: --sha needs a value" >&2; exit 2; }; sha=$2; shift 2 ;;
    --print-plan) print_plan=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "matrix: unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done
[[ -n "$sha" ]] || { echo "matrix: --sha SHA is required" >&2; exit 2; }

repo=$(cd "$(dirname "$0")/.." && pwd)
git -C "$repo" cat-file -e "${sha}^{commit}" 2>/dev/null || {
  echo "matrix: unknown commit $sha in $repo" >&2
  exit 2
}
sha_full=$(git -C "$repo" rev-parse "${sha}^{commit}")

src="$work_dir/source"
logs="$work_dir/matrix"
python=${SQWIDIX_MATRIX_PYTHON:-python3}
full=${SQWIDIX_MATRIX_FULL_PYTHON:-$python}
profile=${SQWIDIX_BENCH_PROFILE:-}
node_bin=${SQWIDIX_MATRIX_NODE:-}
promptfoo=${SQWIDIX_PROMPTFOO:-}
pg_dsn=${SQWIDIX_MATRIX_PG_DSN:-postgresql://ubuntu@/postgres?host=/var/run/postgresql}

suite_names=(core wheel server backend pg_roundtrip frontend desktop_engine rust electron tauri)
optional_names=()
[[ -n "$profile" ]] && optional_names+=(repo05 repo06 smoke)

# Node for REPO-05: promptfoo 0.127.0 requires ^22.22.2 || ^24.15.0 || >=26.
node_ok() {
  local candidate=$1 version major minor patch
  [[ -x "$candidate" ]] || return 1
  version=$("$candidate" --version 2>/dev/null | sed 's/^v//')
  [[ "$version" =~ ^([0-9]+)\.([0-9]+)\.([0-9]+) ]] || return 1
  major=${BASH_REMATCH[1]} minor=${BASH_REMATCH[2]} patch=${BASH_REMATCH[3]}
  if (( major == 22 )); then (( minor > 22 || (minor == 22 && patch >= 2) )); return; fi
  if (( major == 24 )); then (( minor > 15 || (minor == 15 && patch >= 0) )); return; fi
  (( major >= 26 ))
}
find_node() {
  local candidate
  for candidate in "${SQWIDIX_MATRIX_NODE:-}" "$(command -v node 2>/dev/null)" \
                   "$HOME/.npm/_npx/"*/node_modules/node/bin/node \
                   "$HOME"/.cache/node/*/bin/node; do
    [[ -n "$candidate" ]] || continue
    node_ok "$candidate" && { printf '%s' "$candidate"; return 0; }
  done
  return 1
}

if [[ "$print_plan" == 1 ]]; then
  echo "bench-matrix plan"
  echo "  repo:     $repo"
  echo "  sha:      $sha_full"
  echo "  work:     $work_dir"
  echo "  source:   $src (git archive)"
  echo "  wheel:    $work_dir/wheel (git archive, TMPDIR=$work_dir/tmp)"
  echo "  engine:   $work_dir/engine-src (git archive, separate tree)"
  echo "  python:   $python"
  echo "  full:     $full"
  echo "  pg:       $pg_dsn"
  echo "  suites:   ${suite_names[*]}"
  if find_node >/dev/null; then
    echo "  node:     $(find_node) ($("$(find_node)" --version)) — REPO-05 supported"
  else
    echo "  node:     none matching ^22.22.2 || ^24.15.0 || >=26 — repo05 would stop before model eval"
  fi
  if "$python" -c 'import playwright.sync_api' 2>/dev/null; then
    echo "  browser:  Playwright present in $python — browser_artifacts run in core"
  else
    echo "  browser:  Playwright missing in $python — core needs it for browser_artifacts"
  fi
  echo "  optional: ${optional_names[*]:-none} (need SQWIDIX_BENCH_PROFILE, SQWIDIX_PROMPTFOO)"
  echo "  commands:"
  echo "    core           cd source/harness && $python -m pytest -m 'not server_deps and not live_eval' --ignore=tests/test_installed_package.py -q"
  echo "    wheel          cd wheel && TMPDIR=$work_dir/tmp PYTHON=$python bash scripts/test-installed-wheel.sh"
  echo "    server         cd source/harness && $full -m pytest -m server_deps -q"
  echo "    backend        cd source/backend && $full -m pytest \$(find tests -name 'test_harness_*.py') -q"
  echo "    pg_roundtrip   cd source/backend && $full -m alembic upgrade head && downgrade 0103 && upgrade head"
  echo "    frontend       cd source/harness-app && pnpm install --frozen-lockfile && pnpm typecheck && vitest && pnpm build && playwright install chromium && pnpm test:e2e"
  echo "    desktop_engine $python -m venv desktop-engine && pip install engine-src/harness"
  echo "    rust           cd source/harness-app/src-tauri && cargo check/test/build --locked"
  echo "    electron       xvfb-run pnpm test:e2e:electron (apparmor userns profile)"
  echo "    tauri          sudo unshare --fork --pid --mount-proc pnpm test:e2e:tauri (apparmor profile)"
  if [[ -n "$profile" ]]; then
    echo "    repo05         promptfoo eval on the live route (Node checked first)"
    echo "    repo06         bash source/scripts/run-live-acceptance.sh"
    echo "    smoke          bash source/checks/run_smoke.sh"
  fi
  exit 0
fi

mkdir -p "$work_dir" "$logs" "$work_dir/bin" "$work_dir/tmp"
for tree in source wheel engine-src; do
  rm -rf "${work_dir:?}/$tree"
  mkdir -p "$work_dir/$tree"
  git -C "$repo" archive "$sha_full" | tar -x -C "$work_dir/$tree" || {
    echo "matrix: git archive of $sha_full into $work_dir/$tree failed" >&2
    exit 2
  }
done
printf '%s\n' "$sha_full" > "$work_dir/sha"

export TMPDIR="$work_dir/tmp"
export PYTEST_DEBUG_TEMPROOT="$work_dir/tmp"
export SQWIDIX_COMPONENT_STAGE="$work_dir"
export CARGO_BUILD_JOBS=${SQWIDIX_MATRIX_JOBS:-3}
export CARGO_PROFILE_DEV_DEBUG=0 CARGO_PROFILE_TEST_DEBUG=0
export PROMPTFOO_DISABLE_TELEMETRY=1
path_prefix="$work_dir/bin"
if [[ -n "${SQWIDIX_RUST_BIN_DIR:-}" ]]; then path_prefix="$path_prefix:$SQWIDIX_RUST_BIN_DIR"; fi
if [[ -n "${SQWIDIX_TAURI_DRIVER_DIR:-}" ]]; then path_prefix="$path_prefix:$SQWIDIX_TAURI_DRIVER_DIR"; fi
export PATH="$path_prefix:$PATH"
if [[ -n "${SQWIDIX_MATRIX_PNPM:-}" ]]; then
  printf '#!/bin/bash\nexec %s "$@"\n' "$SQWIDIX_MATRIX_PNPM" > "$work_dir/bin/pnpm"
  chmod 700 "$work_dir/bin/pnpm"
fi
repo_imports="$src/harness/src:$src/backend:$src/dontdo/src"
state="$logs/state"
: > "$state"

core() (
  cd "$src/harness" || return 1
  export PYTHONPATH="$repo_imports" SWARMDECK_SHIM_REQUIRED=1
  "$python" -c 'import playwright.sync_api' 2>/dev/null || {
    echo "core: browser_artifacts requires Playwright in $python (pip install playwright && playwright install --with-deps chromium)" >&2
    return 1
  }
  "$python" -m pytest -m 'not server_deps and not live_eval' --ignore=tests/test_installed_package.py -q --tb=short -rs &&
    "$python" -m pytest tests/test_self_install*.py tests/test_rust_profile_supervisor.py -q --junitxml="$logs/scope.xml" &&
    "$python" -I -c 'import sys; from xml.etree import ElementTree as ET; r = ET.parse(sys.argv[1]); assert r.findall(".//testcase") and not r.findall(".//skipped")' "$logs/scope.xml"
)
wheel() (
  cd "$work_dir/wheel" || return 1
  TMPDIR="$work_dir/tmp" PYTHON="$python" bash scripts/test-installed-wheel.sh
)
server() (
  cd "$src/harness" || return 1
  export PYTHONPATH="$repo_imports"
  "$full" -m pytest -m server_deps -q
)
backend() (
  cd "$src/backend" || return 1
  export PYTHONPATH="$repo_imports" SWARMDECK_TEST_PG_ADMIN_DSN="$pg_dsn"
  mapfile -t target_tests < <(find tests -maxdepth 2 -type f \( -name 'test_harness_*.py' -o -name 'test_prune_harness_runtime.py' \) | sort)
  test "${#target_tests[@]}" -eq 35 &&
    "$full" -m pytest "${target_tests[@]}" -q
)
pg_roundtrip() (
  cd "$src/backend" || return 1
  export PYTHONPATH="$repo_imports"
  db="sqwidix_v013_roundtrip_$$"
  createdb "$db" || return 1
  trap 'dropdb --if-exists "$db"' EXIT
  export SWARMDECK_MIGRATION_DSN="${SQWIDIX_MATRIX_ROUNDTRIP_DSN:-postgresql://ubuntu@/$db?host=/var/run/postgresql}"
  "$full" -m alembic -c alembic.ini upgrade head &&
    "$full" -m alembic -c alembic.ini downgrade 0103 &&
    "$full" -m alembic -c alembic.ini upgrade head
)
frontend() (
  cd "$src/harness-app" || return 1
  pnpm install --frozen-lockfile &&
    pnpm typecheck &&
    pnpm exec vitest run --no-file-parallelism &&
    pnpm build &&
    pnpm exec playwright install chromium &&
    pnpm test:e2e
)
desktop_engine() (
  rm -rf "$work_dir/desktop-engine"
  "$python" -m venv "$work_dir/desktop-engine" &&
    "$work_dir/desktop-engine/bin/pip" install -q "$work_dir/engine-src/harness"
)
rust() (
  cd "$src/harness-app/src-tauri" || return 1
  cargo --version &&
    cargo check --locked &&
    cargo test --locked --lib --test parity --test cycle_runtime --test desktop_upgrade --test renderer_origin --test runner_security &&
    cargo build --locked
)
electron() (
  cd "$src/harness-app" || return 1
  test -f dist/main/index.cjs || return 1
  node node_modules/electron/install.js || return 1
  binary=$(realpath node_modules/electron/dist/electron)
  test -x "$binary" || return 1
  profile_file=$(mktemp)
  printf 'abi <abi/4.0>,\ninclude <tunables/global>\nprofile sqwidix-electron-v013 "%s" flags=(unconfined) {\n  userns,\n}\n' "$binary" > "$profile_file"
  sudo -n apparmor_parser -r "$profile_file" || return 1
  trap 'sudo -n apparmor_parser -R "$profile_file"; rm -f "$profile_file"' EXIT
  # The Electron specs pass DISPLAY through to the app, so the session needs one
  # even when the caller is a non-interactive shell (CI runners already have it).
  if [[ -z "${DISPLAY:-}" ]]; then
    command -v xvfb-run >/dev/null || { echo "electron: no DISPLAY and no xvfb-run" >&2; return 1; }
    wrapper=(xvfb-run -a -s "-screen 0 1680x1050x24")
  else
    wrapper=()
  fi
  "${wrapper[@]}" env SQWIDIX_E2E_ELECTRON="$binary" HARNESS_E2E_ELECTRON="$binary" \
    HARNESS_CLI="$work_dir/desktop-engine/bin/sqwidix" pnpm test:e2e:electron
)
tauri() (
  cd "$src/harness-app" || return 1
  binary="$PWD/src-tauri/target/debug/sqwidix-desktop"
  test -x "$binary" || return 1
  profile_file=$(mktemp)
  sed "s|/usr/bin/sqwidix-desktop|$binary|" packaging/sqwidix-tauri.apparmor > "$profile_file"
  sudo -n apparmor_parser -r "$profile_file" || return 1
  trap 'sudo -n apparmor_parser -R "$profile_file"; rm -f "$profile_file"' EXIT
  # scripts/test-e2e-tauri.mjs starts its own Xvfb+D-Bus, but the spec asserts that
  # DISPLAY and DBUS_SESSION_BUS_ADDRESS exist in the parent, so provide them when
  # the caller has none (CI runners already export both).
  display=${DISPLAY:-}
  dbus=${DBUS_SESSION_BUS_ADDRESS:-}
  if [[ -z "$display" || -z "$dbus" ]]; then
    display=:99
    Xvfb "$display" -screen 0 1680x1050x24 >/dev/null 2>&1 &
    xvfb_pid=$!
    trap 'kill "$xvfb_pid" 2>/dev/null; sudo -n apparmor_parser -R "$profile_file"; rm -f "$profile_file"' EXIT
    sleep 2
    [[ -n "$dbus" ]] || dbus="unix:path=/run/user/$(id -u)/bus"
  fi
  sudo -n unshare --fork --pid --mount-proc --kill-child=SIGKILL -- \
    setpriv --reuid="$(id -u)" --regid="$(id -g)" --init-groups \
    env HOME="$HOME" PATH="$PATH" DISPLAY="$display" DBUS_SESSION_BUS_ADDRESS="$dbus" \
    SQWIDIX_CLI="$work_dir/desktop-engine/bin/sqwidix" \
    SQWIDIX_E2E_TAURI_APP="$binary" pnpm test:e2e:tauri
)
repo05() (
  local node
  if ! node=$(find_node); then
    echo "REPO-05 stopped before model eval: no Node.js matching ^22.22.2 || ^24.15.0 || >=26 (promptfoo 0.127.0)" >&2
    return 2
  fi
  [[ -n "$promptfoo" && -x "$promptfoo" ]] || {
    echo "REPO-05 stopped before model eval: set SQWIDIX_PROMPTFOO to the promptfoo executable" >&2
    return 2
  }
  cd "$src" || return 1
  export PYTHONPATH="$repo_imports"
  echo "REPO-05 node=$node ($("$node" --version))" >&2
  PATH="$(dirname "$node"):$PATH" "$python" - "$src" "$profile" "$promptfoo" "$logs" <<'PY'
import os
import pathlib
import subprocess
import sys
from sqwidix.config import MODEL_KEY, read_secret_file

source, profile, promptfoo, logs = sys.argv[1:5]
out = pathlib.Path(logs)
cfg = (pathlib.Path(source) / "deploy/promptfoo/backlog-is-json.yaml").read_text(encoding="utf-8")
if "  - id: echo\n    label: backlog-v2-contract" not in cfg:
    raise SystemExit("repo05: canonical echo provider is missing from the promptfoo config")
from sqwidix.live_provider import LIVE_BASE_URL, LIVE_MODEL
yaml_path = out / "repo05.yaml"
yaml_path.write_text(cfg.replace(
    "  - id: echo\n    label: backlog-v2-contract",
    "  - id: \"openai:chat:" + LIVE_MODEL + "\"\n    config:\n"
    "      apiBaseUrl: " + LIVE_BASE_URL + "\n      apiKeyEnvar: SQWIDIX_PROMPTFOO_KEY\n"
    "      showThinking: false\n      max_tokens: 8192"), encoding="utf-8")
import tomllib
route = tomllib.loads(pathlib.Path(profile).read_text(encoding="utf-8"))["model"]
model_key = read_secret_file(pathlib.Path(route["key_file"]), required_key=MODEL_KEY)[MODEL_KEY]
env = dict(os.environ, SQWIDIX_PROMPTFOO_KEY=model_key)
sys.exit(subprocess.call([promptfoo, "eval", "-c", str(yaml_path), "--no-cache",
                          "--max-concurrency", "1", "--output", str(out / "repo05.json")], env=env))
PY
)
repo06() (
  cd "$src" || return 1
  export PYTHONPATH="$repo_imports" PYTHON="$python" SQWIDIX_LIVE_CONFIG="$profile"
  bash scripts/run-live-acceptance.sh
)
smoke() (
  cd "$src" || return 1
  export PYTHONPATH="$repo_imports" BROWSER_PYTHON="${BROWSER_PYTHON:-$python}" SQWIDIX_SMOKE_SHA="$sha_full"
  bash checks/run_smoke.sh "$src" "$profile" "$logs/smoke" "$python"
)

run() {
  local suite=$1 rc=0
  printf '%s START %s\n' "$(date -u +%FT%TZ)" "$suite" | tee -a "$state"
  "$suite" >"$logs/$suite.log" 2>&1 || rc=$?
  printf '%s END %s rc=%s\n' "$(date -u +%FT%TZ)" "$suite" "$rc" | tee -a "$state"
  return "$rc"
}

run core & core_pid=$!
run wheel & wheel_pid=$!
run server & server_pid=$!
run backend & backend_pid=$!
run pg_roundtrip & pg_pid=$!
run frontend & frontend_pid=$!
run desktop_engine & engine_pid=$!
rc=0
wait "$frontend_pid" || rc=1
wait "$engine_pid" || rc=1
if [[ "$rc" == 0 ]]; then
  (run rust && run tauri) & tauri_pid=$!
  run electron & electron_pid=$!
  wait "$electron_pid" || rc=1
  wait "$tauri_pid" || rc=1
fi
for pid in "$core_pid" "$wheel_pid" "$server_pid" "$backend_pid" "$pg_pid"; do
  wait "$pid" || rc=1
done
if [[ -n "$profile" ]]; then
  run repo05 || rc=1
  run repo06 || rc=1
  run smoke || rc=1
fi
printf 'MATRIX-FINAL rc=%s sha=%s\n' "$rc" "$sha_full" | tee -a "$state"
exit "$rc"
