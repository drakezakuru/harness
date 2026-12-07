# Sqwidix v0.0.9 — подтверждённые дефекты и техдолг на входе

## 1. Корневые причины `7` исключённых тестов в `backend/tests/` (`.github/workflows/acceptance.yml:115`)

1. **`backend/tests/unit/test_harness_autopilot_status.py:54,75,86` (3 теста):**
   - `load_publisher()` (`16-23`) загружает несуществующий файл `deploy/harness-autopilot-status` (в `deploy/` есть только `deploy/harness-autopilot/`). При этом `backend/swarmdeck/services/harness_autopilot_status.py:15-43` только читает JSON-снимок и покрыт тестом `test_collect_marks_fresh_stale_and_missing` (`96-108`).
2. **`backend/tests/integration/test_harness_cli_pg.py:152-198` (`test_run_upload_events_result_then_conflict_apply_rollback_with_real_backend`):**
   - `cli_run(["run", ...])` (`158`) вызывает `download_run_result(..., reuse_existing=True)` (`harness/src/harness/client_session.py:394-397`), создавая `.harness-staging/downloads/<stage_id>`. Повторный `cli_run(["sync", "download", "--staging-id", stage_id, ...])` (`177-178`) вызывает `cli.py:1147-1148` без `reuse_existing=True` и падает в `sync_transport.py:1233-1245` (`local download staging already exists; use a new staging id`).
3. **Двойная проекция `steer_applied` (`2 == 1` в `test_harness_cli_pg.py:235` и `test_harness_control_pg.py:354`):**
   - `loop.py:714-715` пишет `kind="steer_applied"` в журнал (`Session._observe` -> `EventBridge.emit` в `backend/swarmdeck/runtime/harness.py:423` -> `source="runtime"`), а `acknowledge_applied` (`backend/swarmdeck/services/harness_control.py:93-97`) также вызывает `harness_events.project(..., kind="steer_applied", source="server")`. Из-за разных `source` дедупликация по `(run_id, source, source_seq)` (`harness_events.py:79-83`) не объединяет их.
4. **`backend/tests/integration/test_harness_runtime_budget_pg.py:184-209` (`test_concurrent_runs_cannot_both_reserve_past_the_shared_paid_limit`):**
   - Тест задаёт лимит `"0.03"` (`188`), предполагая `upper_bound_usd ~ 0.0205`. Но `pricing.upper_bound_usd` (`backend/swarmdeck/gateway/pricing.py:17-36`) считает `input_bytes * 2 / 1_000_000 + max_tokens(2048) * 10 / 1_000_000`, а текущий `system_prompt("coder", ...)` (`loop.py:105-131`) весит `4807` символов / `7905` байт UTF-8, поэтому один вызов превышает `"0.03"` и обе задачи отклоняются до создания `BudgetReservation` (`len(reservations) == 0` на `206`).

## 2. Находки бенчмарка `v0.0.8` (`MINI-BENCHMARK.md`) и пробелы `loop.py` / `cli.py`

1. **Хрупкость `parse_action` (`harness/src/harness/loop.py:87-102`):** `MAX_PROTOCOL_ERRORS = 5` (`69`). `parse_action` снимает только внешние markdown-ограждения (`FENCE`) и падает на `<think>...</think>` или пояснительном тексте вокруг JSON, что дало `protocol_errors` в `T1-fix-bug` на рассуждающей модели `deepseek-v4.1-flash-1017:free`.
2. **Неполный `usage` и отсутствие `usage` в `turn.failed`:**
   - `Report` (`loop.py:134-147`) хранит только `usd` и `steps` без `tokens_in`, `tokens_out`, `unknown_usage_calls`, хотя `self.s.budget` (`limits.py:102-133`) их считает.
   - `cli.py:937-938` зашивает `input_tokens: 0, output_tokens: 0, usage_known: False` даже в локальном режиме, а `turn.failed` (`976-978`) вообще не включает `"usage"`.
   - `client_session.py:589-593` в серверном режиме выдаёт `ZERO_USAGE` в `turn.completed` и пропускает `"usage"` в `turn.failed`.

## 3. Пробелы архитектуры субагентов (`docs/review/ОЦЕНКА-СУБАГЕНТОВ.md`)

1. `model_orchestrator.py` (`Tier`, `Complexity`, `TierRegistry`, `ModelOrchestrator`) присутствует только в архиве `docs/full-review-2026-11-29/harness-base/`, но отсутствует в `harness/src/harness/`.
2. `loop.py:270-282` роутит только `resolve_model` + жёсткую ветку `role == "researcher" and shared.mini_route is not None`.
3. `children.py:17-29` дублирует `ROLES` вместо `SubagentRegistry.allowed_tools(..., is_root=False)`; `ActionSpec("spawn")` (`actions.py:37`) и `LocalPort.spawn` (`tools.py:425-434`) не принимают `model` и `worktree`.
4. `ChildStrategy` (`children.py:42-51`) не имеет per-child handle API (`status`/`cancel`/`wait_one`), а `ChildManager.wait_children` (`171-179`) сериализует writer-детей на общем workspace без `worktree`-изоляции.
5. `SubagentRegistry._SERVER_ROLES` (`subagent_registry.py:22`) и `SERVER_ROLES` (`backend/swarmdeck/services/harness_runtime.py:48`) ограничены `{"coder", "researcher"}`, исключая `roles/local/*.md` (`13` ролей) и `browser`.

## 4. Сценарии `checks/*.py` и legacy-инвентарь (`scripts/rename-baseline.json`)

- Ни один из 4 сценариев (`checks/real_scenario.py`, `checks/real_scenario_patch.py`, `checks/self_dev_scenario.py`, `backend/scripts/code_action_scenario.py`) не запускает `sqwidix` CLI и не вызывает реальную модель (`real_scenario_patch.py` ставит заглушку `no_journal` на `JournalingPort` и зашит на `/srv/swarm-tmp`).
- В `scripts/rename-baseline.json` зафиксировано `509` файлов (`2036` вхождений): `docs/` (`289`), `harness/` (`111`), `backend/` (`41`), `harness-app/` (`37`), `meta/` (`14`), `dontdo/` (`6`), `scripts/` (`3`), `.github/` (`2`), `deploy/` (`2`), `checks/` (`1` — `self_dev_scenario.py`), `controller/` (`1` — `autopilot.py`), `reference/` (`1`), `tests/` (`1`).
- В git остаются старые отслеживаемые артефакты `.distgate-artifacts/` и `.distgate-verify/`, а корневой `AGENTS.md` и `docs/состояние` местами отстают от фактического кода.

## 5. Баги TUI / `chat_repl.py`, `skills`, `code_search`, `review`, `intake`

- **`harness/src/harness/tui/chat_repl.py`:**
  - `/model` задаёт `state.model_override` (`423-430`), но `run_chat_repl` (`356`) и `/resume` (`616`) передают `state.cfg` без применения `model_override`;
  - `/resume` (`616-618`) не защищён `try ... except KeyboardInterrupt` и не обновляет `state.last_report`;
  - `ServerChat._launch` (`822-846`) меняет `_starting`/`_retry_id`/`_chat_session` из daemon-потока без `_lifecycle_lock`, а `_watch` (`726-728`) молча завершается на любом non-`OwnerClientError` исключении;
  - локальный `/skills` (`432-451`) не поддерживает `install`, в `ServerChat._command` (`911-1034`) нет `/skills`.
- **`intake.py` / `project_intake.py`:** `intake_turn` (`chat_repl.py:273-279`) передаёт пустой Enter в `IntakeSkill.answer()` (`intake.py:306-307`), падая вместо подстановки `question.default` или повторного запроса; `ProjectIntake.resolve` (`project_intake.py:56`) теряет многострочные ответы.
- **`skills_progressive.py` / `skills_marketplace.py` / `code_search.py` / `review_cli.py`:**
  - `SkillsProgressiveIndex._scan` (`60`) молча отбрасывает дубликаты имён скиллов, `render_index` (`94-95`) режет без маркера усечения; `install_marketplace_skill` (`258`) не обновляет `skills-index.json` для non-sqwidix целей при `target="all"`, `fetch_marketplace_index` (`157` + `122`) дважды вызывает `_validate_url`;
  - `code_search.py`: `_extract_brace_symbols` (`143-144`) считает `{`/`}` внутри строк/комментариев, `sniper_search` (`295`) добавляет `stem_tokens` к каждому окну и глотает ошибки чтения (`277`);
  - `review_cli.py`: `feedback` без `--client` (`30-35`) превращает `None` в `"none"`, `_export_code` (`12-19`) пишет неатомарно без `mkdir(parents=True)`, а `review.py:316` заменяет все глобальные вхождения `target` без проверки неоднозначности.

## 6. Паритет Electron ↔ Tauri и Desktop UX (`harness-app/`)

- **Заглушки `flow.start` в Tauri (`harness-app/src-tauri/src/bridge.rs:1181-1200` vs `bridge.ts:606-650`):** `FlowUpload` не запускает `sync.upload` и не шлёт `BridgeEvent::Progress`, `FlowDownload` пропускает `sync.download` + нативное подтверждение, `FlowRun` — пустая заглушка.
- **Баги `model.*` в `bridge.rs` (`328-354, 400-437, 1391-1394`):** `model.stageKey`/`model.pickKey` не инкрементируют `st.model_revision`; `model.save` создаёт `provider-*.key` до валидации `fallbackBaseUrl`/`fallbackModel`/`waitWindowS` (утечка файла при ошибке); `model_probe` возвращает `None` на non-Linux.
- **`StatusCard.tsx` (`156-188`) и `reducer.ts` (`108-117, 164, 173`):** статусы детей (`completed`/`partial`/`failed`/`stopped`) схлопываются в `"Ended"`, не выводится `sa.summary` и `sa.background`, не отображаются `activeCycle.modelsUsed` и раздельная статистика `tokens_in`/`tokens_out`.
- **`ModelConnectionForm.tsx` (`142-155, 204`), `ModelsPolicySection.tsx` (`57`), `CycleArtifacts.tsx` (`17-23`):** в `errorMessage()` отсутствуют Tauri-коды (`model_profile_write_failed`, `model_key_write_failed`, `config_write_failed`, `invalid_wait_window`, `invalid_model`, `invalid_model_url`); `loadResources()` глушит ошибку через `.catch(() => {})`; `CycleArtifacts` показывает сырой `err.message`.
- **Пробел E2E:** в `e2e-tauri/cycle-real-sidecar.mjs` нет сценариев `401/503/429`, и ни в Electron, ни в Tauri E2E нет теста на `provider.fallback` и `child.started`/`child.finished` в UI.
