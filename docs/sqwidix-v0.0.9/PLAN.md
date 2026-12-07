# Sqwidix v0.0.9 — план реализации

База: `v0.0.8` (`cebfb33`). Рабочая ветка: `v0.0.9-work`.

## Фазы

### `V9-P0` — Сквозной проход по харнессу и закрытие `7` исключений в `server-and-pg`
- **Самостоятельный проход агента по всему CLI (`cli.py:148-515`, `_cycle_entry.py:11-43`) и Desktop на `amazon-kokoleka`:**
  - Проверить все 21 группу команд: `doctor`, `init`, `run`, `local` (`init`/`doctor`/`run`), `chat` (`run_chat_repl`: `/help`, `/status`, `/mode`, `/branch`, `/dict`, `/agents`, `/undo`, `/clear`, `/new`, `/resume`, двойной `Ctrl-C`; `ServerChat`: `ProjectIntake`, `/approve`/`/reject`, `/answer`, `/steer`, `/pause`/`/unpause`/`/cancel`, detach), `sidecar`, `cycle` (`snapshot`/`diff`/`rollback`/`rewind-points`/`ls`/`stop-all`/`export`), `diagnostics`, `server` (`status`/`worker`/`check`/`clean`), `sessions`, `sync`, `review` (`start`/`feedback`/`show`/`integrate`), `skills` (`search`/`install`/`list` + 20 KiB индекс), `code-search` (`sniper_search` Python + TS/Rust/Go), `parity`, `desktop-resources`, `execution-policy`, `plan ingest`, `handoff`, `surfaces` + Desktop Electron/Tauri smoke.
  - Зафиксировать и исправить найденные ошибки CLI/контрактов/вывода.
- **Паритет `bridge.rs` (Tauri) с `bridge.ts` (Electron):**
  - Портировать `executeFlow` (`bridge.ts:606-650`) в `bridge.rs:1181-1200` (`FlowUpload`, `FlowDownload`, `FlowRun` с `BridgeEvent::Progress` и нативным подтверждением).
  - Починить в `bridge.rs:328-354,400-437,1391-1394` инкремент `model_revision`, валидацию `model.save` до записи `provider-*.key` (без утечки файла) и cross-platform HTTP probe.
- **Убрать `-k "not (...)"` из `.github/workflows/acceptance.yml:115` (`server-and-pg`):**
  1. `test_harness_autopilot_status.py:54,75,86` — удалить устаревшие тесты несуществующего `deploy/harness-autopilot-status` (оставив `test_collect_marks_fresh_stale_and_missing`) либо восстановить/перенести публикатор под `deploy/harness-autopilot/`.
  2. `steer_applied` (`test_harness_cli_pg.py:235`, `test_harness_control_pg.py:354`) — убрать дублирующую runtime-проекцию `steer_applied` (`harness_control.py:187-202,225-236` / `loop.py:714`), оставив единую `source="server"` из `acknowledge_applied` (`harness_control.py:93-97`).
  3. `test_harness_cli_pg.py:177-178` — согласовать контракт `sync download --staging-id` при повторе (`reuse_existing=True` в `cli.py:1147-1148` либо явный новый `staging_id` в тесте).
  4. `test_harness_runtime_budget_pg.py:188,206` — привести лимит `paid_global` (`"0.07"`–`"0.08"` или `max_tokens=256`) в соответствие с фактическим `upper_bound_usd` от `system_prompt("coder", ...)` (`7905` байт).
  5. Подтвердить прогон `35/35` файлов в `server-and-pg` с `0` deselected и `0` skips.

### `V9-P1` — Устойчивость протокола к рассуждающим моделям и честный `usage`
- **Hardening `parse_action` (`harness/src/harness/loop.py:87-102`):** вырезать `<think>...</think>` блоки и извлекать единственный валидный JSON-объект действия при обрамлении текстом рассуждений (отклоняя неоднозначные несколько объектов и невалидную схему).
- **Полный `usage` в `Report`, `cli.py` и `client_session.py`:**
  - Добавить `tokens_in`, `tokens_out`, `unknown_usage_calls`, `usage_known` в `Report` (`loop.py:134-147`) из `self.s.budget` (`_finish` на `608` и `_emit_death_handoff` на `591`).
  - Заполнять реальный `usage` в `cli.py:937-938` и передавать `"usage": usage` в `turn.failed` (`976-978`).
  - Передавать фактический серверный `usage` (когда доступен) в `client_session.py:589-593` для `turn.completed` и `turn.failed`.
- **Исправления TUI / `chat_repl.py`, `intake`, `review_cli` и `StatusCard.tsx`:**
  - Применять `state.model_override` в `run_chat_repl` (`356`) и `/resume` (`616`), обернуть `/resume` в `KeyboardInterrupt` + обновлять `state.last_report`, защитить `ServerChat._launch` (`822-846`) `_lifecycle_lock`, сообщать об ошибке при падении `_watch` (`726-728`), добавить `question.default` fallback в `intake_turn` (`273-279`) и поддержку многострочных ответов в `project_intake.py:56`.
  - В `review_cli.py:12-35` и `review.py:316`: явная ошибка при отсутствии `--client`, атомарная запись `_export_code` с `mkdir(parents=True)`, проверка неоднозначности `target` при интеграции.
  - В `StatusCard.tsx:156-188`: раздельные статусы субагентов + `sa.summary` + `sa.background`, отображение `activeCycle.modelsUsed` и `tokens_in`/`tokens_out`.

### `V9-P2` — Развитие субагентов и `[model.mini]` (`ОЦЕНКА-СУБАГЕНТОВ.md`)
- Перенести/реализовать `harness/src/harness/model_orchestrator.py` (`Tier`, `Complexity`, `ModelSpec`, `TierRegistry`, `ModelOrchestrator`) и подключить тиринг + эскалацию к `AgentLoop.__init__` (`loop.py:270-282`) вместо жёсткой ветки `role == "researcher"`.
- Пробросить `model` и `worktree: bool = False` через `ActionSpec("spawn")` (`actions.py:37`), `LocalPort.spawn` (`tools.py:425-434`), `ChildManager.spawn` (`children.py:85`) в `AgentLoop._run_child` (`loop.py:381-388`); при `worktree=True` изолировать writer-детей через `execution_base.plan_worktree` / `distributed/worktree.py` вместо сериализации.
- Расширить `ChildStrategy` (`children.py:42-51`) и `ServerChildren` (`server_children.py:115`) per-child handle API (`child_status`, `cancel_child`, `wait_child`).
- Убрать дубликат `ROLES` в `children.py:17-29` в пользу `SubagentRegistry.allowed_tools(..., is_root=False)` и расширить `_SERVER_ROLES` (`subagent_registry.py:22`) / `SERVER_ROLES` (`harness_runtime.py:48`) на allowlist-роли из `roles/local/*.md` (`reviewer`, `implementer`, `qa-engineer`, `security-auditor`, `finder`).

### `V9-P3` — Реальный бенчмарк через Sqwidix Harness (`BENCHMARK-CORPUS.md`)
- Прогнать через реальный `sqwidix` (`run` / `chat`, без выдуманных тестов):
  - Канонические публичные промпты (`CAN-01-pelican-svg`, `CAN-02-ogre-scene`, `CAN-03-clock-canvas`) с валидацией XML/HTML и рендером в headless Chromium / Playwright.
  - Существующие сценарии репозитория (`checks/real_scenario.py`, `checks/real_scenario_patch.py` с заменой `/srv/swarm-tmp` на `tempfile`, `checks/self_dev_scenario.py`, `backend/scripts/code_action_scenario.py`) + сквозной CLI-вариант через `sqwidix`.
  - Сравнение `Sqwidix [model]`, `Sqwidix [model]+[model.mini]` и `Hermes CLI` (плюс `Gemini CLI`, если разблокирован ключ).
- Зафиксировать результаты, артефакты и метрики в `docs/sqwidix-v0.0.9/BENCHMARK-RESULTS.md`.

### `V9-P4` — Сокращение legacy-инвентаря (`rename-baseline.json`), чистка и полировка UX/E2E
- Убрать legacy-вхождения в однофайловых/малых точках: `checks/self_dev_scenario.py` (7), `controller/autopilot.py` (12), `deploy/harness-autopilot/` (14), `.github/workflows/` (3), `scripts/` (3).
- Перевести `backend/` (`41` файл, `108` вхождений) на `sqwidix.*` и снизить число `DeprecationWarning` в `backend/tests/` (с `344` до `0` для импортов).
- Удалить старые отслеживаемые `.distgate-artifacts/` и `.distgate-verify/` из git, провести аудит артефактов (`live-run-*`, `evidence/`) и актуализировать корневой `AGENTS.md` / `docs/состояние`.
- Исправить краевые случаи в `skills_progressive.py` (`_scan`, маркер усечения), `skills_marketplace.py` (`skills-index.json` для `target="all"`, двойной `_validate_url`) и `code_search.py` (`_extract_brace_symbols`, `stem_tokens`, логирование ошибок чтения).
- В `harness-app/`: добавить Tauri-коды ошибок в `ModelConnectionForm.tsx:142-155` и выбор `fallbackKeyFile`, показать ошибку `loadResources()` в `ModelsPolicySection.tsx:57` и `RpcError`-коды в `CycleArtifacts.tsx:17-23`; добавить сценарии `401/503/429` в `e2e-tauri/cycle-real-sidecar.mjs` и тесты `provider.fallback` + `child.started`/`child.finished` в `e2e-electron/` и `e2e-tauri/`.
- Закрыть UX-замечания по итогам сквозного прохода `V9-P0` и бенчмарка `V9-P3` (замороженный Desktop IPC не трогать).

### `V9-P5` — Приёмка и релиз `v0.0.9`
- Bump версии до `0.0.9` в 6 файлах (`package.json`, `Cargo.toml`, `Cargo.lock`, `tauri.conf.json`, `harness/pyproject.toml`, `harness/src/harness/__init__.py`).
- Полная матрица на `amazon-kokoleka` (`offline`, `server_deps`, `pg` 35/35 без исключений, `wheel`, `desktop`, Tauri E2E, Electron E2E) + 4 локальных guard.
- Зелёные `acceptance.yml`, `nightly.yml` и `release-desktop.yml` (`x64`/`arm64`, `sign`, `publish-release`, `14/14 OK` + `cosign verify-blob` `Verified OK`).
