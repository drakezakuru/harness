#!/usr/bin/env bash
# Sync local repo to VPS ($SQWIDIX_VPS_HOST:$SQWIDIX_VPS_DIR/repo) and run verification suites.
set -euo pipefail

repo=$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
vps_host=${SQWIDIX_VPS_HOST:-amazon-kokoleka}
vps_dir=${SQWIDIX_VPS_DIR:-sqwidix}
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

discover_dir() {
  local override=$1 candidate
  shift
  if [[ -n "$override" && -d "$override" ]]; then
    printf '%s\n' "$override"
    return 0
  fi
  for candidate in "$@"; do
    if [[ -d "$candidate" ]]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  return 1
}

rust_bin=$(discover_dir "${SQWIDIX_RUST_BIN:-}" "$vps_dir/rust/bin" "$vps_dir/tools/rust/bin" "$HOME/.cargo/bin" || true)
if [[ -z "$rust_bin" ]]; then
  rust_bin=$(find "$HOME" -maxdepth 3 -path '*/rust/bin' -type d -print -quit 2>/dev/null || true)
fi
cargo_home=$(discover_dir "${SQWIDIX_CARGO_HOME:-}" "$vps_dir/cargo" "$vps_dir/tools/cargo" "${rust_bin:+$(dirname "$rust_bin")/../cargo}" "$HOME/.cargo" || true)
node_bin=$(discover_dir "${SQWIDIX_NODE_BIN:-}" "$vps_dir/node/bin" "$vps_dir/tools/node/node_modules/.bin" || true)
if [[ -z "$node_bin" ]]; then
  node_bin=$(find "$HOME" -maxdepth 4 -path '*/tools/node/node_modules/.bin' -type d -print -quit 2>/dev/null || true)
fi
driver_bin=$(discover_dir "${SQWIDIX_DRIVER_BIN:-}" "$vps_dir/driver/bin" "$vps_dir/tools/driver/bin" || true)
if [[ -z "$driver_bin" ]]; then
  driver_bin=$(find "$HOME" -maxdepth 3 -path '*/driver/bin' -type d -print -quit 2>/dev/null || true)
fi

export PATH="$vps_dir/venv/bin${rust_bin:+:$rust_bin}${node_bin:+:$node_bin}${driver_bin:+:$driver_bin}:$PATH"
if [[ -n "$cargo_home" ]]; then
  export CARGO_HOME="$cargo_home"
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
  pg)
    export SWARMDECK_TEST_PG_ADMIN_DSN="${SWARMDECK_TEST_PG_ADMIN_DSN:-postgresql://$USER@/postgres?host=/var/run/postgresql}"
    if [[ -z "${PYTEST_DEBUG_TEMPROOT:-}" ]]; then
      if sudo -n true 2>/dev/null; then
        sudo install -d -m 0700 -o "$USER" /srv/swarmdeck-pytest
        export PYTEST_DEBUG_TEMPROOT=/srv/swarmdeck-pytest
      else
        mkdir -m 0700 -p "$HOME/.pytest_safe"
        export PYTEST_DEBUG_TEMPROOT="$HOME/.pytest_safe"
      fi
    fi
    cd "$vps_dir/repo/backend"
    mapfile -t target_tests < <(find tests -maxdepth 2 -type f \( -name 'test_harness_*.py' -o -name 'test_prune_harness_runtime.py' \) | sort)
    "$py" -m pytest "${target_tests[@]}" -q
    "$py" -c "import os, psycopg; c = psycopg.connect(os.environ['SWARMDECK_TEST_PG_ADMIN_DSN'], autocommit=True); c.execute('DROP DATABASE IF EXISTS alembic_roundtrip'); c.execute('CREATE DATABASE alembic_roundtrip')"
    rt_dsn=$(echo "$SWARMDECK_TEST_PG_ADMIN_DSN" | sed 's|/postgres|/alembic_roundtrip|')
    SWARMDECK_MIGRATION_DSN="$rt_dsn" "$py" -m alembic -c alembic.ini upgrade head
    SWARMDECK_MIGRATION_DSN="$rt_dsn" "$py" -m alembic -c alembic.ini downgrade 0103
    SWARMDECK_MIGRATION_DSN="$rt_dsn" "$py" -m alembic -c alembic.ini upgrade head
    ;;
  wheel)
    cd "$vps_dir/repo"
    PYTHON="$py" bash scripts/test-installed-wheel.sh
    ;;
  desktop)
    cd "$vps_dir/repo/harness-app"
    pnpm install --frozen-lockfile
    pnpm typecheck && pnpm test && pnpm build
    cd src-tauri
    cargo test --locked --lib --test parity --test cycle_runtime --test desktop_upgrade --test renderer_origin --test runner_security
    ;;
  e2e)
    cd "$vps_dir/repo/harness-app"
    pnpm install --frozen-lockfile
    pnpm build
    (cd src-tauri && cargo build --locked)
    SQWIDIX_CLI="$vps_dir/venv/bin/sqwidix" \
      SQWIDIX_E2E_TAURI_APP="$vps_dir/repo/harness-app/src-tauri/target/debug/sqwidix-desktop" \
      pnpm test:e2e:tauri
    ;;
  *)
    echo "Unknown mode: $mode (use quick|python|server|pg|wheel|desktop|e2e)" >&2
    exit 2
    ;;
esac
REMOTE
