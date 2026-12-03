# Sqwidix v0.0.2 — Acceptance Evidence

- **Branch:** `ui/harness-studio-redesign` (no git commit/push/reset/AppImage install performed per `PLAN.md §7`)
- **Date:** 2026-12-02
- **Feature flag (`D24`):** Real engine cycles stay **opt-in / off by default** (`localStorage["sqwidix:cycles_real"] === "true"`; default `"false"` runs offline `FakeCycleTransport` cleanly).
- **Quarantine & clean-room boundary:** Root `roles/*.md` and `roles/manifest.json` remain untouched (`git diff --stat -- roles/manifest.json` is empty). All clean-room MIT local roles live in `roles/local/`.
- **Deferred/excluded per owner decision:** `LATE-04` (`board-narrator`) remains **`NOT STARTED`** (`D23`: no consumer in v0.0.2). `remote_mode.py` is opt-in and never creates `server_mode.py` or a metrics endpoint.

---

## Verified Gate Matrix

| Gate | Command | Working Dir | Exit | Result | Notes |
|---|---|---|---|---|---|
| **Docs consistency (`DOC-01`)** | `./scripts/check-docs` | repo root | `0` | **PASS** (23+ markdown files, 0 errors) | Re-run after final docs/evidence update |
| **Secret paths parity (`N1`)** | `harness/.venv/bin/python ./scripts/gen_secret_paths.py --check` | repo root | `0` | **PASS** | Syncs Python, TS (`secretPaths.generated.ts`), and Rust (`secret_paths_generated.rs`) |
| **Canonical v0.0.2 Python gate suite (Phases 1–7)** | `/home/deck/Desktop/sqwidix/harness/.venv/bin/pytest -q <61 canonical files>` | `harness/` | `0` | **434 passed, 1 skipped** (50.72s) | Skipped: 1 offline `live_eval` guard (`test_roles_eval_benchmark.py`); all safety, ledger, sidecar, lifecycle, phase 6 late, license/integration suites pass |
| **Full Python tree check** | `/home/deck/Desktop/sqwidix/harness/.venv/bin/pytest --ignore=tests/test_offline_worker.py --ignore=tests/test_persistent_worker.py --ignore=tests/test_server_worker_lifecycle.py --ignore=tests/test_port_surface.py --tb=short -q` | `harness/` | `1` | **2176 passed, 44 failed, 5 skipped** (180.54s) *(before `cycle.py` string & `cli.py:1741` fixes; `test_self_install*` re-verified after fix -> 15 passed)* | Remaining pre-v0.0.2 tests require uninstalled `pydantic`/`sqlalchemy` (4 files ignored), removed legacy doc `harness/docs/КОНТРАКТ-ПОВЕДЕНИЯ.md`, pre-Phase-2.5 `test_skills.py:105` (`skill_view`), or legacy CLI invocations without `--mode careful\|ultra` |
| **TypeScript typecheck** | `pnpm run typecheck` | `harness-app/` | `0` | **PASS** | `tsc --noEmit -p tsconfig.json && tsc --noEmit -p tsconfig.node.json` |
| **Desktop Vitest suite (Phases 0.5, 3b, 4)** | `./node_modules/.bin/vitest run --no-file-parallelism` | `harness-app/` | `0` | **70 files passed, 375 tests passed** | Covers fake-core, cycle UI cards/stores, 10 settings sections, permissions, IPC/bridge/Tauri surface parity |
| **Production Electron/Renderer build** | `pnpm run build` | `harness-app/` | `0` | **PASS** (`build-verify: ok`) | Verifies relative assets, sandboxed main (`contextIsolation:true`, `nodeIntegration:false`, `sandbox:true`), `contextBridge` preload |
| **Playwright Chromium E2E suite** | `pnpm run test:e2e` | `harness-app/` | `0` | **71 passed** (1.8m) | Includes existing Studio/scroll/layout specs plus `cycle-*` & `global-stop.spec.ts` |
| **Tauri Rust parity tests (`src-tauri`)** | `cargo test --test parity` | `harness-app/src-tauri/` | `NOT RUN` | **`NOT RUN`** (`cargo`/`rustc` unavailable on host) | Broken symlinks in `~/.local/bin/`; parity code & `tests/parity.rs` implemented and static surface checked via Vitest (`tauri-surface-parity.test.ts`, `electron-tauri-parity.test.ts`) |
| **WebKitGTK desktop window smoke** | — | — | `NOT RUN` | **`NOT RUN`** (no GUI WebKitGTK binary runner) | Deferred to desktop/CI environment |

---

## Feature Flag & Usage Instructions (`D24`)

1. **Default behavior (safe offline):** Cycle UI runs against deterministic in-memory `FakeCycleTransport` (`EngineBadge` displays `Fake core` + `Network: denied`). No local sidecar process or external network request is spawned without opt-in.
2. **Opting into real local sidecar cycles:** Set `window.localStorage.setItem("sqwidix:cycles_real", "true")` (or switch Engine mode via native host desktop build where Electron/Tauri `window.harnessDesktop` bridge is present) and reload/reopen Studio. Note: local project folders require explicit native folder selection (`folder.select`) and per-action grant (`cycle.grant`).

## Known Host Limitations & Troubleshooting

- **Missing Rust toolchain (`cargo`/`rustc`):** Run `cargo test --test parity` in CI (`.github/workflows/acceptance-v002.yml`) or on a host with `rustup`/`cargo` installed.
- **Node PATH on this host:** `/home/deck/.local/bin/node` is broken; Node 24 binaries live under `/home/deck/.nvm/versions/node/v24.22.3/bin`.
- **Optional server dependencies:** `backend/` integration tests requiring `sqlalchemy` and `pydantic` are not installed in `harness/.venv` (`pytest` excludes `test_offline_worker.py`, `test_persistent_worker.py`, `test_server_worker_lifecycle.py`, `test_port_surface.py`).
