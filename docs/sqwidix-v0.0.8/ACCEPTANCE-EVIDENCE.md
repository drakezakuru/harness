# Sqwidix v0.0.8 — приёмка

**Статус: `PLANNED` (ожидает выполнения `V8-P0` .. `V8-P5`).** База: `v0.0.7` (`9d83fc4`). Ветка: `v0.0.8-work`.

Правило фиксации фактов: только реальные команды, хосты, UTC, SHA, числа и пути к логам/артефактам.

## Матрица v0.0.8

| Фаза | Что проверяется | Статус | Доказательство (заполняется по мере прохождения) |
|---|---|---|---|
| `V8-P0` | `.deb` AppArmor (`22.04`/`24.04`), AppStream `--strict`, авто-`Draft Release` в CI, удаление `h_rust_supervisor` и `33` `*.bak-*`, `'v*-work'`, `SWARMDECK_SHIM_REQUIRED=1`, `vps-sync-and-test.sh` | ⏳ запланировано | — |
| `V8-P1` | фикс `HarnessActuator` (`write_requires_approval_channel`), CI `server-and-pg` (`postgres:16`, `server_deps`, `35` файлов `backend/tests/`, Alembic), PG crash-recovery и `ChildBridge.cancel` | ⏳ запланировано | — |
| `V8-P2` | явный `503` fail-closed + тесты; полный бенчмарк `[model.mini]` (`free/deepseek/deepseek-v4.1-flash-1017:free`) против Hermes и Gemini CLI (`MINI-BENCHMARK.md`) | ⏳ запланировано | — |
| `V8-P3` | `"waiting_children"` в 3 валидаторах, `sidecar.py` (`wait_window_s` + `child.*`), `reducer.ts`/`StatusCard.tsx` (`summary`, `401`/`403`/`503`), Desktop UX (`fallback`, `FirstRunChecklist`, планировщик), `ServerChat` + E2E | ⏳ запланировано | — |
| `V8-P4` | `-p no:asyncio`, перевод `161` файла `harness/tests/` на `sqwidix.*`, переаттестация `31` файла `secret_scan`, снижение `rename-baseline.json`, `0` deprecation warnings | ⏳ запланировано | — |
| `V8-P5` | `apt-get install`/`remove` smoke (`x64` + `arm64`), bump `0.0.8` в 6 файлах, полная VPS-матрица (`0` skips), 4 local guards, CI + Sigstore `Verified OK` + Draft Release `v0.0.8` | ⏳ запланировано | — |
