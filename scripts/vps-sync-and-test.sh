#!/usr/bin/env bash
# Sync local repo to amazon-kokoleka:~/sqwidix-v007/repo and run verification suites.
set -euo pipefail

repo=$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
vps_host=${SQWIDIX_VPS_HOST:-amazon-kokoleka}
vps_dir=${SQWIDIX_VPS_DIR:-sqwidix-v007}
mode=${1:-quick}

ssh -o BatchMode=yes "$vps_host" "mkdir -p \"$vps_dir/repo\""

rsync -az --delete \
  --exclude '.git' \
  --exclude 'node_modules' \
  --exclude 'target' \
  --exclude '.venv' \
  --exclude '__pycache__' \
  "$repo/" "$vps_host:$vps_dir/repo/"

ssh -o BatchMode=yes "$vps_host" bash -s -- "$vps_dir" "$mode" <<'REMOTE'
set -euo pipefail
vps_dir=$1
mode=$2
if [[ "$vps_dir" != /* ]]; then
  vps_dir="$HOME/$vps_dir"
fi
py="$vps_dir/venv/bin/python"
if [[ ! -x "$py" ]]; then
  echo "Missing $py — bootstrap venv first." >&2
  exit 2
fi

case "$mode" in
  quick)
    "$py" -c "import sqwidix; print('sqwidix:', sqwidix.__version__)"
    ;;
  python)
    cd "$vps_dir/repo/harness"
    "$py" -m pytest -m "not server_deps and not live_eval" --ignore=tests/test_installed_package.py -q
    ;;
  server)
    cd "$vps_dir/repo/harness"
    "$py" -m pytest -m server_deps -q
    ;;
  wheel)
    cd "$vps_dir/repo"
    PYTHON="$py" bash scripts/test-installed-wheel.sh
    ;;
  desktop)
    d="$HOME/sqwidix-v004.K8CshT"
    export PATH="$vps_dir/venv/bin:$HOME/sqwidix-v003.dpoBqc/tools/node/node_modules/.bin:$d/rust/bin:$PATH"
    export CARGO_HOME="$d/cargo"
    cd "$vps_dir/repo/harness-app"
    pnpm typecheck && pnpm test && pnpm build
    cd src-tauri
    cargo test --locked --lib --test parity --test cycle_runtime --test desktop_upgrade --test renderer_origin --test runner_security
    ;;
  *)
    echo "Unknown mode: $mode (use quick|python|server|wheel|desktop)" >&2
    exit 2
    ;;
esac
REMOTE
