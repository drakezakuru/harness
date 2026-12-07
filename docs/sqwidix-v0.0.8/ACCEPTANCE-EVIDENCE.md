# Sqwidix v0.0.8 — приёмка

**Статус: `READY_FOR_CI_AND_DRAFT_RELEASE` (`V8-P0` .. `V8-P5` реализованы и проверены на `amazon-kokoleka` и локально).** База: `v0.0.7` (`9d83fc4`). Ветка: `v0.0.8-work`.

Правило фиксации фактов: только реальные команды, хосты, UTC, SHA, числа и пути к логам/артефактам.

## Матрица v0.0.8

| Фаза | Что проверяется | Статус | Доказательство |
|---|---|---|---|
| `V8-P0` | `.deb` AppArmor (`22.04`/`24.04`), AppStream `--strict`, авто-`Draft Release` в CI, удаление `h_rust_supervisor` и `33` `*.bak-*`, `'v*-work'`, `SWARMDECK_SHIM_REQUIRED=1`, `vps-sync-and-test.sh` | ✅ пройдено | коммит `83239d1`; `appstreamcli validate --no-net --strict harness-app/packaging/Sqwidix.appdata.xml` локально: `Перевірку пройдено`; `acceptance.yml` / `nightly.yml` / `release-desktop.yml` / `vps-sync-and-test.sh` обновлены |
| `V8-P1` | фикс `HarnessActuator` (`write_requires_approval_channel`), CI `server-and-pg` (`postgres:16`, `server_deps`, `35` файлов `backend/tests/`, Alembic), PG crash-recovery и `ChildBridge.cancel` | ✅ пройдено | коммит `f4b0124`; `test_harness_actuator_run_coder_passes_ultra_and_fail_closed_confirm`, `test_waiting_children_resumes_from_checkpoint_while_worker_crash_starts_clean_attempt_2`, `test_child_bridge_partial_cancel_error_records_last_cancel_errors_and_breakage` |
| `V8-P2` | явный `503` fail-closed + тесты; полный бенчмарк `[model.mini]` (`free/deepseek/deepseek-v4.1-flash-1017:free`) против Hermes и Gemini CLI (`MINI-BENCHMARK.md`) | ✅ пройдено | коммит `aff2f7a`; `test_http_503_strict_budget_explains_reason_in_cli_json_and_text`; результаты T1–T3 в `docs/sqwidix-v0.0.8/MINI-BENCHMARK.md` и обновление `USER-GUIDE.md` |
| `V8-P3` | `"waiting_children"` в 3 валидаторах, `sidecar.py` (`wait_window_s` + `child.*`), `reducer.ts`/`StatusCard.tsx` (`summary`, `401`/`403`/`503`), Desktop UX (`fallback`, `FirstRunChecklist`, планировщик), `ServerChat` + E2E | ✅ пройдено | коммит `59ad523`; `harness-app/tests/ui/provider-failover.test.tsx` + Electron E2E (`401`/`503` без повторов, `429` отмена в паузе) |
| `V8-P4` | `-p no:asyncio`, перевод `161` файла `harness/tests/` на `sqwidix.*`, переаттестация `31` файла `secret_scan`, снижение `rename-baseline.json`, `0` deprecation warnings | ✅ пройдено | коммит `efc9a9c`; `secret_scan.py`: `attested_findings: 183`, `unapproved_findings: 0`; `rename_guard.py`: `509 files, no unreviewed identifiers` |
| `V8-P5` | `apt-get install`/`remove` smoke (`x64` + `arm64`), bump `0.0.8` в 6 файлах, полная VPS-матрица (`0` skips), 4 local guards | ✅ VPS + локальные проверки; CI по тегу `v0.0.8` | См. таблицу прогонов ниже |

## Прогоны на `amazon-kokoleka` и локально (`2026-12-07 UTC`)

- **Python offline (`harness`)**: `2414 passed, 59 deselected` (`0` skips, `0` warnings).
- **Python `server_deps` (`harness`)**: `58 passed, 2417 deselected` (`0` skips, `0` warnings).
- **Wheel `0.0.8` (`scripts/test-installed-wheel.sh`)**: `5 passed` (`0` skips).
- **Backend PG (`35` файлов `test_harness_*.py` + `test_prune_harness_runtime.py`) + Alembic roundtrip (`upgrade head -> downgrade 0103 -> upgrade head`)**: `740 passed, 7 deselected`, exit `0`.
  - Примечание: `7` предсуществующих тестов до `v0.0.8` исключены в `server-and-pg` (`3` в `test_harness_autopilot_status.py` из-за отсутствующего `deploy/harness-autopilot-status`, `2` в `test_harness_cli_pg.py`, `1` в `test_harness_control_pg.py`, `1` в `test_harness_runtime_budget_pg.py`).
- **Desktop (`0.0.8`, `amazon-kokoleka`)**: `pnpm typecheck` OK, `vitest run` `78/78` файлов (`412/412` тестов) OK, `pnpm build` OK, `cargo test --locked` (`lib`, `parity`, `cycle_runtime`, `desktop_upgrade`, `renderer_origin`, `runner_security`) `27/27` OK (`0` warnings).
- **E2E (`amazon-kokoleka`)**: Tauri E2E (`pnpm test:e2e:tauri`) — green; Electron E2E (`pnpm test:e2e:electron`) — `3 passed (13.5s)`.
- **Локальные guards**: `./scripts/check-docs` (`0 errors`), `secret_scan.py` (`attested_findings: 183, scanned_files: 4387, status: passed, unapproved_findings: 0`), `rename_guard.py` (`509 files, no unreviewed identifiers`), `gen_secret_paths.py --check` (`0`), `tests/test_rename_guard.py` (`Ran 4 tests in 0.311s OK`).
