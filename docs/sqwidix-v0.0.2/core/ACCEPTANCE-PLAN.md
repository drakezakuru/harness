# ACCEPTANCE-PLAN — Sqwidix v0.0.2

> **Статус этого документа: план приёмки, а не отчёт о качестве.**
>
> - **Runtime-тесты в рамках этого прохода не запускались.** Не запускались `pytest`, `vitest`, `playwright`, `tsc`, `vite build`, `cargo test`, Tauri/Electron smoke, WebKitGTK smoke, линтеры и сканеры лицензий.
> - **Сервисы, сеть и секреты не использовались.** Никаких реальных ключей, провайдеров, SSH, HTTP-запросов и установок пакетов.
> - **Код не менялся.** Единственный созданный файл — этот документ.
> - Все статусы ниже — это статусы **наличия тестового кода в репозитории** и **плана покрытия**, а не результаты прогона. Слова `exists`, `planned`, `NOT RUN` не означают `passed`.
> - Перед любым выводом «инвариант выполнен» нужен приложенный лог прогона с коммитом, окружением и количеством passed/failed/skipped. Без лога инвариант считается **непроверенным**.
> - Канонические имена тестов и единый test manifest — `../PLAN.md §Test manifest`; `../PROTOCOL.md` — канон сообщений; **фазы — только `../SCOPE.md §1`**. `ask_user`, `stage`, `stop(interrupt)`, глобальный `Стоп`, арбитр, идеи и серверный режим — **v0.0.2, поздняя фаза** (UI fake-core — 0.5), не v2.

Рабочая папка на момент составления: `/home/deck/Desktop/sqwidix`.
Ветка: `ui/harness-studio-redesign`, коммит `6cb7182`; дерево грязное (есть modified и untracked файлы). Это важно для чеклиста переименования в §5.

---

## 0. Назначение, границы и словарь

### 0.1. Что покрывает документ

1. Матрицу трассировки 12 инвариантов `FUNCTIONAL.md §15` → фаза/work item → acceptance-тест.
2. Отдельную трассировку `ask_user`, `stage`, `stop`, `subagents` (включая `local-roles`).
3. Дизайн приёмочных наборов: fake-core, jsdom, Chromium E2E, sidecar protocol, crash/kill/resume, permissions matrix, network-gate, snapshot/rollback conflicts, role known-bug fixtures, accessibility/EN-RU, no-network guard.
4. Чеклист лицензий/прав/clean-room и чеклист переименования папки `harness-github` → `sqwidix` со smoke-проверками.
5. Протокол фиксации результатов, чтобы будущие прогоны нельзя было выдать за «зелёные» без доказательств.

### 0.2. Чего документ не делает

- Не объявляет ни одну функцию реализованной. `README.md §Current engine gaps` и `PLAN.md` прямо фиксируют, что цикла, sidecar, `roles/local/*.md`, `ask_user`, `stage`, `read_only|ask|full`, атомарной записи и `cycle.*` bridge ещё нет.
- Не считает смежные тесты доказательством инварианта. Например, `test_sync_diff_three_way.py` проверяет трёхсторонний diff синхронизации, а не snapshot/rollback цикла.
- Не заменяет ручную проверку визуала и закрытия окна. jsdom не является доказательством визуального поведения; Chromium E2E не является доказательством поведения Tauri/Electron.
- Не даёт юридических выводов по лицензиям. Чеклист §4 — инженерная проверка фактов и недостающих артефактов.

### 0.3. Словарь статусов

| Статус | Значение |
|---|---|
| `exists` | В репозитории есть файл/модуль/тест-кейс. Это **не** результат прогона. |
| `adjacent` | Есть тест близкой подсистемы, но он не проверяет контракт Sqwidix напрямую. Не засчитывается как покрытие инварианта. |
| `planned` | Тест спроектирован в этом документе, но ещё не написан. |
| `negative-only` | В раннем срезе проверяется только отсутствие функции/UI; сама функция — поздняя фаза v0.0.2. |
| `late-phase` | Решение владельца сохранено в v0.0.2, работа в поздней фазе; тест `NOT RUN`, не «v2». |
| `NOT RUN` | В этом проходе не запускалось (включая все `late-phase` работы). Любой иной вывод был бы выдумкой. |

### 0.4. Источники, прочитанные для этого плана

- `docs/sqwidix-v0.0.2/FUNCTIONAL.md` (§2–§16, особенно §3.1, §6, §15).
- `docs/sqwidix-v0.0.2/PLAN.md` (work items, фазы 0–7, traceability matrix, тестовая стратегия).
- `docs/sqwidix-v0.0.2/ARCHITECTURE.md` (§3 sidecar, §4 состояния, §5–§6 роли, §10 тесты, §12 bridge, §14 лицензии).
- `docs/sqwidix-v0.0.2/DECISIONS.md` (§3 границы, §5 лицензии, §8 текущее состояние, §9 субагенты, §10 client-first).
- `docs/sqwidix-v0.0.2/SUBAGENTS.md` (модель роли, каталог, права, выход `findings`, подключение).
- `docs/sqwidix-v0.0.2/DESIGN.md` (§7 состояния, §8 клавиатура/доступность, §10 чего нет).
- `docs/sqwidix-v0.0.2/README.md` (`Scope`, `Current engine gaps`).
- `harness/tests/` — 109 pytest-модулей (`test_*.py`), `conftest.py`, фикстуры.
- `harness-app/tests/` — 33 Vitest-модуля (6 корневых + 27 в `tests/ui`).
- `harness-app/e2e/` — 12 Playwright-спек.
- `harness-app/playwright.config.ts`, `harness-app/vitest.config.ts`, `harness-app/package.json`, `harness/pyproject.toml`.
- `harness/LICENSE`, `harness/NOTICE`, `harness-app/package.json`, `backend/pyproject.toml`, `roles/manifest.json`, `roles/reviewer.md`, `reference/deepseek-harness/`, `skills/hermes-reference/NOTICE.md`.
- `.github/workflows/release-desktop.yml`, `.gitignore`, `harness-app/.gitignore`, состояние `git status`, `git remote -v`, `git worktree list`.

---

## 1. Матрица трассировки: 12 инвариантов §15

### 1.1. Правила чтения матрицы

- Колонка «План» повторяет статус из `PLAN.md §Traceability matrix` (`NOT RUN`, `late-phase`), но означает **план покрытия**, а не факт. Слова `covered`/`partial` из старых планов читать как цель, не результат.
- Колонка «Сейчас в репозитории» перечисляет только существующие тесты/код. Если написано `adjacent`, это не покрытие.
- Колонка «Acceptance test» — конкретный целевой файл и кейс, который нужно добавить или расширить.
- Колонка «Вердикт до прогона» всегда `NOT RUN` (при необходимости с пометкой `late-phase`). После реального прогона сюда вписывается `PASS/FAIL/BLOCKED` с ссылкой на лог.
- Инвариант нельзя закрыть тестом, который проверяет другую подсистему, даже если название похоже.

### 1.2. Матрица

| # | Инвариант `FUNCTIONAL.md §15` | Фаза / work item | Acceptance test (цель) | Сейчас в репозитории | Вердикт до прогона |
|---|---|---|---|---|---|
| 1 | Без `Start` ничего не запускается | 0.5 `client-fake`, `UI-08`, `UI-10`; 3–4 `EXT-02`, `ROL-07`, `UI-03`, `UI-11` | `harness-app/tests/ui/cycle-start-gate.test.tsx`: карточка без Start не вызывает fake-core; Esc/Отмена не запускают; Enter в поле не запускает; `cycle-presets.test.tsx` (пресеты не запускают, сохраняют `goal`, монотонность прав, связь с `D27(b)`); `cycle-followup-queue.test.tsx` (баннер без автостарта); `slash-commands.test.tsx`; `cycle-role-router.test.tsx`; `command-palette-cycle.test.tsx`; `harness-app/e2e/cycle-start-gate.spec.ts`: reload/повторный Enter не стартует; sidecar `start` не вызывается без grant | `adjacent`: `quality-panel.test.tsx` «renders nothing without a request and never starts by parsing or pressing Enter in a field» — это QA-смена, не цикл; `quality-launchers.spec.ts`, `quality-context-focus.spec.ts` — та же оговорка. Циклового UI и fake-core нет | `NOT RUN` |
| 2 | Снимок существует до первой правки; откат не затирает более свежую правку владельца | 1 `snapshot`, `rollback`; 2/3 `SID-11`; 3/4 `UI-09`, `UI-11` | `harness/tests/test_cycle_snapshot.py`: снимок создаётся до первого write, манифест содержит hash/size/mode; `test_cycle_rollback_conflicts.py`: current=result → откат; current=base → no-op; current=third-party → конфликт и 3-way diff, файл владельца не перезаписан; created/deleted файлы; symlink/outside папки; `test_plan_before_edit_readonly.py` (`READ_ONLY_TOOLS` и снимок только после `plan.approve`); `cycle-rewind-timeline.test.tsx` (2 точки в `1..5`, `target_write_seq` в `6 late`) | `adjacent`: `test_sync_diff_three_way.py::test_three_way_matrix`, `test_sync_apply_races.py`, `test_workspace_manifest_contract.py`, `test_snapshot_temp_base.py`. Это sync transport/manifest, а не снимок цикла | `NOT RUN` |
| 3 | Запись атомарная; после падения нет полуфайлов | 1 `atomic-write`, `SEC-08`, `SEC-09`; 2.5/3 `SID-11` | `harness/tests/test_atomic_write.py`: temp+fsync+rename для `LocalPort.write` и каскада `patch` (`SEARCH/REPLACE`, `unified_diff`, controlled `fuzzy_matched`, запрет indent-norm в `.py`/`.yaml`/`Makefile`); обрыв на каждом этапе (temp, fsync, rename) оставляет старое или новое целое содержимое; raw-bytes `sha256` в `ReadTracker`; отсутствие `.tmp`-мусора после восстановления; `test_tool_passport_and_scheduler.py` | `adjacent`: `test_resume.py::test_checkpoint_is_atomic_and_redacts_secrets`, `test_handoff.py::test_read_requires_durable_ack_after_fsync_error`, `test_sync_transport.py::test_revision_publish_failure_records_nothing_and_leaves_no_temp`, `test_sync_apply_races.py::test_unsupported_atomic_primitive_fails_before_workspace_write`. Сам `tools.py`/`patch.py` пока пишет `write_text` | `NOT RUN` |
| 4 | Закрытие сохраняет checkpoint; после открытия есть продолжение или честное предупреждение | 1/5 `checkpoint-basic`; 3 `sidecar`; 5 `lifecycle` | `harness/tests/test_sidecar_lifecycle.py`: stdin close → graceful stop → checkpoint → exit; SIGTERM то же; SIGKILL → последний checkpoint; `resume` продолжает с шага N; `harness/tests/test_handoff.py` дополнить цикловым кейсом; E2E close/reopen; manual Tauri/Electron close | `adjacent`: `test_resume.py` (cadence 10, resume, atomic checkpoint), `test_handoff.py::test_cli_sigkill_recovers_latest_attempt_and_resumes`, `test_events_steer_recovery.py::test_resume_after_stop_continues_same_session_not_replay`. Циклового close/resume нет | `NOT RUN`; full lifecycle `late-phase`/5 |
| 5 | Сообщение применяется на безопасной границе | 2/3 `steer-queue`, `sidecar`; 4 `UI-11` | `harness/tests/test_sidecar_steer.py`: steer во время fake-tool не прерывает запись; применяется после tool/шага, до следующего model call; порядок сообщений; `status` показывает очередь; повтор после close не теряет steer; `e2e/cycle-diff-steer.spec.ts` (Hunk-comment steer с safe `STEER_HEADER` ref, без сырого diff) | `adjacent`: `test_events_steer_recovery.py::test_steer_application_is_projected_as_journal_event_with_stable_seq`, `test_cooperative_cancel.py`. Локальный `run` не использует `SteerTransport`; sidecar отсутствует | `NOT RUN` |
| 6 | Зависимый вопрос не блокирует уже запущенную независимую проверку (`ask_user` — поздняя фаза) | 6 `ask_user` | `harness/tests/test_ask_user_contract.py`, `test_ask_user_queue.py`: `id` уникален и идемпотентен; `waiting_user` только для зависимой ветки; уже запущенный child продолжает; ответ на безопасной границе; отмена/close не теряет вопрос; критик не может вызвать `ask_user`; вопрос не обходит permissions | `code-absent`; действия `ask_user` в `actions.py` нет, `question`/`waiting_user` нет. Цикловых тестов нет | `NOT RUN`; `late-phase` v0.0.2, не v2 |
| 7 | Одинаковая ошибка не повторяется бесконечно | 3 `sidecar`, `SID-10`, `LIF-08`; существующие `MAX_PROTOCOL_ERRORS`/JEV streak | `harness/tests/test_repeated_failure.py`: два одинаковых отказа без новых данных → блок шага с причиной; `test_verification_loop.py` (trust-gate `sha256`, `real_fail\|timeout\|infra\|flaky`, 2 одинаковых отказа → `verification_failed`); `test_provider_resilience.py` (backoff+jitter, circuit breaker → `state:"error"`); честный `error`/`verification_failed`, не `finished`/`stopped` | `exists`: `test_breakage_report.py::test_same_breakage_reported_once` (дедупликация отчётов), `test_jev.py` streak/блок, `loop.py` `MAX_PROTOCOL_ERRORS = 5`. Это не полный сценарий цикла | `NOT RUN` |
| 8 | Ревьюер — отдельный контекст; при двух разногласиях — арбитр (арбитр — поздняя фаза) | 2.5 `ROL-07`; 4 `reviewer`; 6 `arbiter` | `harness/tests/test_reviewer_context.py`: ревьюер не видит историю исполнителя; получает цель/diff/тесты/ожидаемый результат; не пишет файлы; вердикт pass/fail/needs-info; два разногласия → пауза/отчёт (арбитр — поздняя фаза); `test_role_router.py` (`6+4`, `cap <= 4`); `test_roles_eval_benchmark.py` (`N=3`, `3/3` safety, `FPR==0`); `test_arbiter.py` (ф.6) | `adjacent`: `test_review.py` — два человеческих слота `client-1/client-2`, к `AgentLoop` не подключён; AI-ревьюера и арбитра нет | `NOT RUN`; arbiter `late-phase` v0.0.2 |
| 9 | По сроку новые правки не начинаются; непроверенное помечается | 5 `lifecycle`, `LIF-07` | `harness/tests/test_cycle_deadline.py`: fake clock; после дедлайна нет новых model calls/write; запущенный локальный тест может завершиться до 5 минут; итог содержит `not_checked`; дедлайн не продлевается сам; `test_cycle_budget_fuse.py` + `cycle-budget-warning.test.tsx` (80% `budget.warning`, 100% `budget_exceeded` без `grace call`) | `adjacent`: `quality-shift.test.ts` проверяет wall-clock QA-смену и дедлайн, но это не цикл; циклового таймера нет | `NOT RUN`; lifecycle 5 |
| 10 | Глобальный `Стоп` доступен из другой папки (поздняя фаза) | 3–4 `UI-12`; 6 `global-stop` (late) | `harness-app/e2e/global-stop.spec.ts`: цикл в папке A, пользователь в папке B видит `Стоп`/`Стоп всех`, остановка работает без перехода; `harness/tests/test_global_stop.py`: межпапочный реестр, один цикл на проект, stop по cycle id; `multiproject-rail.test.tsx` (`cycle.status({})` + `onEvent`, без `cycle.listActive`) | `code-absent`; межпапочного реестра нет; `app.quit()` на `window-all-closed` | `NOT RUN`; `late-phase` v0.0.2, не v2 |
| 11 | Секреты не попадают в лог/отчёт/отправку без разрешения | 0 `DOC-01`; 1 `permissions`, `SAF-08`; 3–4 `EXT-03`/`EXT-04`/`LIF-08`; 7 `license-notices` | `harness/tests/test_redaction.py` (`redaction-rules.json`, `export_session_markdown` `0600`+`O_NOFOLLOW`): лог/checkpoint/отчёт/экспорт не содержат секретов; `test_diagnostic_bundle.py`; `test_cycle_export.py`; `test_project_memory.py`; `test_mcp_safety.py`; snapshot исключает `.env`/ключи; redaction перед моделью | `exists`: `test_breakage_report.py::test_secrets_are_redacted_in_text_and_record`, `test_resume.py::test_checkpoint_is_atomic_and_redacts_secrets`, `test_handoff.py::test_receipt_summary_is_redacted_and_load_handoff_is_public`, `test_sync_preview.py::test_exclusions_at_every_depth_and_custom_secret_session_paths`, `test_artifacts.py::test_web_content_is_marked_untrusted`. Полного scan логов/экспорта цикла нет | `NOT RUN` |
| 12 | Тесты используют fake-движок и не меняют пользовательские файлы | 0.5 `client-fake`; 3 `sidecar` | `harness-app/tests/fake-core/*.test.ts`: детерминированные события, нет реальной модели/сети/FS; `harness/tests/test_fake_core_no_write.py`: до/после хэш пользовательской папки не меняется; E2E fake-core в temp workspace; fake явно помечен в UI | `adjacent`: `studio-isolation.test.tsx` проверяет, что браузерная студия не ставит fake native bridge и не стартует remote jobs; `conftest.py` содержит `FakeModel/FakeBridge/FakeWeb/FakeBrowser`. Fake-core цикла и теста «пользовательские файлы не изменены» нет | `NOT RUN` |

### 1.3. Дополнительная трассировка: `ask_user`, `stage`, `stop`, `subagents`

Эти четыре темы не входят в 12 инвариантов целиком, но влияют на них и должны иметь явную фазу и тест.

| Тема | Контракт | Фаза / work item | Acceptance test | Сейчас | Вердикт |
|---|---|---|---|---|---|
| `ask_user` | `FUNCTIONAL.md §3.1`; `PROTOCOL.md §7`: действие `ask_user` с `id/text/options/default/why`; событие `question`; команда `answer`; `waiting_user`; очередь `pending_questions`; безопасная граница | 0.5 UI fake (`client-fake`); 6 `ask_user` (**v0.0.2, поздняя фаза** для engine) | `test_ask_user_contract.py`: схема, уникальность `id`, идемпотентность ответа; `test_ask_user_queue.py`: уже запущенный child идёт, зависимый ждёт, очередь переживает close; `harness-app/tests/ui/cycle-question.test.tsx`: карточка на fake-core; `cycle-stage-question.spec.ts` | Нет действия, события, состояния и UI. `jev_ask` — классификатор JEV, не вопрос владельцу; `confirm` — bool | `NOT RUN`; `late-phase`, не v2 |
| `stage` | `FUNCTIONAL.md §1/§8`; `PROTOCOL.md §8`: этап — логическая группировка шагов; `stage.started/finished` — проектируемые события sidecar; fake-core показывает N/M, реальный engine — поздняя фаза | 0.5 UI fake (`client-fake`); 6 `stage` (**v0.0.2, поздняя фаза** для engine) | `test_stage_events.py`: sidecar emit-ит границы, порядок, stage не создаёт второй checkpoint; `cycle-stage-question.spec.ts`: UI не рисует несуществующий этап; `cycle-status.test.tsx`: `шаг N` fallback | Объекта `stage` в engine нет; события нет; UI fake-core не реализован | `NOT RUN`; `late-phase`, не v2 |
| `stop` | `ARCHITECTURE.md §3/§7`; `PROTOCOL.md §6.3`: `stop(mode="graceful")` ставит флаг, завершает шаг, пишет checkpoint, отдаёт `stopped`; `interrupt` — поздняя фаза, `aborted`/`effect` | 2/3 `stop` foundation/`sidecar`; 4 `ui-cycle` grace; 6 `stop-interrupt` (**поздняя фаза**); 0.5 UI fake interrupt | `test_sidecar_protocol.py::test_stop_graceful_checkpoint`; `test_cooperative_cancel.py` расширить цикловым кейсом; `cycle-stop.spec.ts`: кнопка «Стоп», нет «прервать сейчас», после stop итог честный; `test_stop_interrupt.py` — поздняя фаза | `adjacent`: `test_cooperative_cancel.py`, `test_events_steer_recovery.py` (остановка/восстановление), `loop.py:457` кооперативный `should_stop`. Sidecar/циклового UI нет | `NOT RUN` для graceful; `interrupt` `late-phase` v0.0.2 |
| `subagents` | `SUBAGENTS.md §2/§6/§7`: роль = шаблон; отдельная сессия; `allowed_tools`; `read_only`; `model: inherit`; `inject_agents_md`; `can_ask_user: false`; `output: findings`; права = пересечение роли и режима; роль не видит отзывы другой роли | 2.5 `local-roles`; 0.5 UI fake / 4 UI real; 4 reviewer | `test_subagent_registry.py`: загрузка `roles/local/*.md`, frontmatter, инструменты, `read_only`; `test_subagent_behavior.py`: known-bug fixture, JSON `finish`, нет `ask_user`, prompt injection, `РОЛЬ (` в prompt, model precedence, `max_turns/partial`; UI CRUD и `Active/Completed/Stop subagent`; context isolation | `roles/local` отсутствует; `children.py` знает только `lead/coder/researcher/browser`; `system_prompt()` не читает роли; серверный `roles/reviewer.md` — `kind: server-role`. Known-bug fixtures нет | `NOT RUN`; локальные роли `planned` |

### 1.4. Что считать закрытием инварианта

1. Есть acceptance-тест в указанном файле, и он проверяет именно контракт инварианта, а не соседнюю подсистему.
2. Тест запущен на зафиксированном коммите и окружении; лог приложен.
3. Есть негативный кейс: ошибка не выдаётся за успех; отложенная функция не появляется в UI.
4. Для UI-инвариантов есть jsdom-кейс и Chromium E2E (или manual Tauri/Electron), если инвариант про поведение окна.
5. Если инвариант `late-phase` не реализован, в матрице и README стоит `NOT RUN` (`late-phase` v0.0.2), а не «зелёный».

---

## 2. Приёмочные наборы по областям

### 2.1. Fake-core

**Цель:** первый срез v0.0.2 (фаза 0.5) должен позволить пройти весь UI-цикл без реальной модели, сети и записи в пользовательскую папку.

**Статус:** fake-core цикла в репозитории нет. Существующая «QA-смена» (`harness-app/src/renderer/quality/shift.ts`, `harness-app/tests/quality-shift.test.ts`, `e2e/studio-quality-shift.spec.ts`) — локальная симуляция проверок, а не fake-движок агентского цикла. Не путать.

**Целевые файлы:**

- `harness-app/tests/fixtures/fake-core/*.jsonl` — детерминированные сценарии событий.
- `harness-app/tests/fake-core/fake-core.test.ts` — контракт событий и отказов.
- `harness-app/tests/ui/cycle-*.test.tsx` — UI на fake-core.
- `harness-app/e2e/cycle-fake.spec.ts` — полный путь в Chromium.

**Кейсы:**

| ID | Кейс | Ожидание |
|---|---|---|
| FAKE-01 | Загрузка сценария | Транспортный handshake `ready` (до `cycle.started`, вне `CycleEvent` и `seq >= 1`) → поток цикла: `cycle.started (seq:1) → step → checkpoint → stopped/finished` |
| FAKE-02 | Старт без `Start` | Ни одного события цикла, ни одного write |
| FAKE-03 | Детерминизм | Два прогона одного fixture дают одинаковую последовательность и одинаковые payload-поля |
| FAKE-04 | Stop | `stop` → `stopped`, `partial=true` при незавершённой работе; checkpoint присутствует |
| FAKE-05 | Reload/resume | После reload UI продолжает с шага N или показывает честное предупреждение; не перезапускает с нуля молча |
| FAKE-06 | Ошибка | `error` не выглядит как `finished`; UI показывает причину и доступные действия |
| FAKE-07 | `stage`/`question` обязательны | В fake-сценарии есть `stage.started/finished` и `question`; UI рисует `этап N/M` и карточку вопроса; `шаг N` fallback — только когда событий нет (не для этой фикстуры) |
| FAKE-08 | Изоляция | Fake пишет только в temp/session-dir; хэш пользовательской папки до/после совпадает |
| FAKE-09 | Явная маркировка | UI показывает, что источник событий fake/demo; fake не выдаётся за реальный движок |
| FAKE-10 | Один цикл на проект | Второй старт в той же папке отклоняется; в другой папке — разрешён (если включено) |
| FAKE-11 | `stop(interrupt)` fake | Диалог graceful/interrupt; `aborted`/`effect` показываются; hard kill не выдаётся за success |
| FAKE-12 | Глобальный `Стоп` fake | Рейл `↻ N`, список из другой папки, `Стоп всех`; fake-остановка без реального процесса |

**Критерий выхода:** все FAKE-кейсы (01–12) существуют и запущены; в логе нет реальных сетевых вызовов и реальных ключей.

### 2.2. jsdom

**Цель:** проверить состояния, фокус, клавиатуру, EN/RU и отсутствие выдуманных функций без браузера.

**Существующая база (33 модуля):** `harness-app/tests/*.test.ts` (contract, ipc-contract, bridge, api, build-config, quality-shift) и `harness-app/tests/ui/*.test.tsx` (conversation-local, design_ux, markdown-fallback, quality-controller, quality-launcher-focus, quality-panel, studio-chat-scroll, studio-chibi, studio-diff-drafts, studio-diff-filter, studio-diff-metadata, studio-imported-patch, studio-inspectors, studio-isolation, studio-language, studio-navigation, studio-palette-keyboard, studio-participant-draft, studio-picker-notice, studio-preferences, studio-review-language, studio-settings, studio-shell, studio-state, studio-transcript, studio-unsent, workspace).

Факты конфигурации: `vitest.config.ts` — окружение по умолчанию `node`, jsdom включается аннотацией `// @vitest-environment jsdom` в конкретном файле; `maxWorkers: 2`; `restoreMocks: true`. `@testing-library/react` есть; `axe`/`jest-axe` в зависимостях нет, поэтому автоматический a11y-скан не предполагается без отдельного решения.

**Целевые кейсы цикла:**

| ID | Кейс | Ожидание |
|---|---|---|
| DOM-01 | Карточка запуска | Цель, срок/до стопа, скилл, роль, доступ, снимок; `Start`/`Отмена`; причина недоступности движка/папки/прав |
| DOM-02 | Start gate | `Esc`/`Отмена`/повторный ввод не стартуют; `Start` — единственный путь |
| DOM-03 | Статус и права mid-cycle | `шаг N`, `этап N/M` из `stage.*`, таймер, `Стоп`; на fake-core карточка `question` достижима; fallback `шаг N` — только без stage-событий; смена режима прав mid-cycle заблокирована; бейдж `Fake core` изолирован от `QualityShift`/`setTimeout(1300)` |
| DOM-04 | Approval и Question | 4-scope `PermissionCard` (`allow_once\|allow_session\|allow_project\|deny` + `note` только при `deny`; постоянные scope скрыты для high-risk; единый pending lock на `permission_id`); `ConfirmDialog` для действий владельца; отдельно `QuestionCard`: фокус на заголовке/группе, `1–4` переводят фокус (не выбирают), `Space` отмечает (`checked`), `Enter` подтверждает только `checked` (развязка `2 + Enter`, `default` не автоотправляется), `Ctrl+Enter` — свободный ввод, `Esc` сворачивает немодально без ответа |
| DOM-05 | Стоп и steer | Один `cycle.stop` из composer/header/sidebar; ранний срез — только graceful, `Stopping…` до terminal; текст не обещает мгновенное прерывание tool; interrupt — late+capability; другая задача → `Отложить`/`Сменить цель` |
| DOM-06 | Итог и Rollback | `сделано / не проверено / файлы`; без `Apply selected`; `Rollback` заблокирован при активном/waiting цикле (`Safe/Unsafe/Ignored`); экспорт только по явной команде; секреты/черновики не попадают |
| DOM-07 | Ошибки | Провайдер/права/снимок/конфликт — разные состояния, не «успех» |
| DOM-08 | Фокус и Settings | После старта фокус на строке статуса, затем на composer; возврат фокуса после закрытия карточки; Settings ровно 10 разделов (incl `Data`, default `General`, `Ctrl+,` по `Comma`) |
| DOM-09 | EN/RU | Весь собственный текст переводится; пути, код, ввод пользователя — нет |
| DOM-10 | Persistence | Язык сохраняется только при явном выборе; сбой storage не ломает переключение; follow-up очередь в 0.5 следует `D27(a)` |
| DOM-11 | Пресеты, `waiting_plan` и бюджет 80% | `cycle-presets.test.tsx`: монотонность (`audit`→`read_only`), override badge, сохранение `goal`, связь с `D27(b)`; `cycle-plan-before-edit.test.tsx`: фокус на заголовке `waiting_plan`, `Esc` не утверждает и не стопает; `cycle-budget-warning.test.tsx`: баннер 80% `role="status"` (`Стоп`/`Изменить лимит`), 100% `budget_exceeded` |
| DOM-12 | Очередь follow-up и Verification чипы | `cycle-followup-queue.test.tsx`: до 10 задач, свёрнутый баннер без кражи фокуса после `completed`, заморозка при сбое/стопе; `cycle-status.test.tsx::verification_classification_chips`: `real_fail\|timeout\|infra\|flaky`, скрытие авто-повтора при `infra`, не-зелёный `flaky` |
| DOM-13 | W10 UX: Hunk-comments, Timeline, Folding, Palette, Usage | `cycle-diff-hunk-comments.test.tsx`: без `Apply selected` в цикле, `Esc` закрывает только форму и возвращает фокус, safe `STEER_HEADER` без сырого diff; `cycle-rewind-timeline.test.tsx`: 2 точки (`base vs current`), `<540px` `aria-current="step"`, disabled при активном цикле; `cycle-tool-folding.test.tsx` + `cycle-subagents.test.tsx`: `GroupTree`, `Running/Ended`, `<540px` 2 строки ≥44px; `command-palette-cycle.test.tsx`: `IME`-защита, inline RPC-ошибка, `!entry.id.startsWith("settings")`; `cycle-usage-panel.test.tsx`: `Fake ·` и `n/a` cache hit |
| DOM-14 | Settings W8 (`Skills/Hooks/MCP/Data`) и slash-команды | `settings-{skills,hooks,mcp,data-memory}.test.tsx`: ровно 10 разделов Settings сохранены, повторный `redact()` в `Data → Project Memory`, write-only `env`/headers в `MCP`; `slash-commands.test.tsx`: предпросмотр, блокировка без `$1`, `max_permission` |
| DOM-15 | Роутер, findings, failover, офлайн | `cycle-role-router.test.tsx` (публичный `brief`, без fallback); `findings-card.test.tsx` (дедуп, блокировка `В фикс` при `read_only`/`waiting_plan`/`unverified_location`); `provider-failover.test.tsx`; `multiproject-rail.test.tsx`; `offline-degradation.test.tsx` (`EngineBadge` vs `Network: denied`) |

**Критерий выхода:** состояния из `DESIGN.md §7` достижимы в jsdom; критические a11y-свойства покрыты DOM-assertions; визуал отдельно проверяется Chromium/manual.

### 2.3. Chromium E2E

**Факты `playwright.config.ts`:** Chromium, headless, `locale: "ru-RU"`, viewport 1280×800, `reducedMotion: "reduce"`, `serviceWorkers: "block"`, `workers: 1`, `retries: 0`, `timeout: 20_000`, `forbidOnly: true`, порт 4179 или `HARNESS_E2E_PORT`; webServer собирает renderer в `dist/e2e-preview*` и поднимает `vite preview` на `127.0.0.1`. Это локальный loopback, а не внешняя сеть.

**Существующие 12 спек:** `chat-scroll`, `markdown-fallback`, `quality-context-focus`, `quality-launchers`, `studio-chibi`, `studio-layout`, `studio-notice`, `studio-quality-shift`, `studio-review-flow`, `studio`, `studio-transcript`, `studio-unsent`. Они проверяют текущую студию и QA-смену, но не цикл.

**Целевые спеки:**

| ID | Спека | Кейс |
|---|---|---|
| E2E-01 | `cycle-start-gate.spec.ts` | Карточка запуска; Esc/Отмена; Enter в поле не стартует; Start запускает ровно один раз |
| E2E-02 | `cycle-fake.spec.ts` | Полный fake-цикл: старт → шаги → стоп/финиш → итог |
| E2E-03 | `cycle-stop.spec.ts` | Graceful stop: статус, checkpoint, итог; нет «прервать сейчас» |
| E2E-04 | `cycle-reload.spec.ts` | Reload/повторное открытие: продолжение с шага N или предупреждение; нет тихого перезапуска |
| E2E-05 | `cycle-stage-question.spec.ts` | Fake-core: `этап N/M`, `stage.started/finished`, карточка `question`, ответ; fallback без stage — отдельный кейс фазы 4 `no-fake-stage` |
| E2E-06 | `cycle-network-block.spec.ts` | Все внешние запросы abort (`context.route`), цикл работает; нет скрытых fetch/WS |
| E2E-07 | `cycle-a11y-keyboard.spec.ts` | `Ctrl+K` → «Цикл» (с IME-защитой); `Ctrl+,` (`Comma`); фокус на заголовке `waiting_plan`; `role="status"` 80% бюджета; немодальный баннер follow-up без кражи фокуса; `Esc` на hunk-комментарии возвращает фокус; Tab-цикл; `aria-live="polite"`; `role="timer"`; reduced motion |
| E2E-08 | `cycle-en-ru.spec.ts` | RU-локаль браузера → английский по умолчанию; явное переключение и сохранение; пути/код не переводятся; перевод W6–W11 UI и `Settings → {Skills, Hooks, MCP, Data}` |
| E2E-09 | `cycle-renderer-no-process.spec.ts` | `window.harnessDesktop` не содержит `exec/spawn/fs`; renderer не может передать argv; единственный `spawn` — в main `runner.ts` (+ sidecar host-модуль) |
| E2E-10 | `cycle-result-export.spec.ts` | Итог и `cycle.export` (Markdown/JSON только по кнопке после `D4`); секреты/черновики не включены; HTML/Markdown экранированы |
| E2E-11 | `cycle-narrow.spec.ts` | Узкий экран (`<540px` / `<360px`) и 200% zoom: `Стоп`, статус, `RewindTimeline` (`aria-current="step"`), `SubagentRow` (2 строки ≥44px), `Command Palette` (без вытеснения Проектов/Задач) и `Usage & Cost` доступны без горизонтального клиппинга |
| E2E-12 | `cycle-approval.spec.ts` | Approval-карточка: фокус, Tab, Enter, отказ; цикл не обходит отказ |
| E2E-13 | `cycle-local-send-no-ssh.spec.ts` | Start идёт через `cycle.start`/sidecar; нет `task.run`/SSH/`--detach`; server-mode только явный |
| E2E-14 | `cycle-commands.spec.ts` | Проектные slash-команды (`.harness/commands/*.md`): предпросмотр, блокировка без `$1`, `max_permission`, `run_in: task` без SSH/`task.run` |
| E2E-15 | `cycle-diff-steer.spec.ts` | Hunk-комментарий в diff: «В черновик», «Отправить Steer» при `running` (safe `STEER_HEADER` ref), сброс черновика после `ok:true`, `stale hunk`, `Esc` с возвратом фокуса |

**Правило no-network:** каждый новый E2E использует общий helper, который блокирует все запросы вне `baseURL` и разрешает только статику приложения. Образец — `studio.spec.ts:11-18`, `studio-layout.spec.ts:46-50`, `studio-chibi.spec.ts:10-14`.

**Критерий выхода:** все цикловые спеки запущены в Chromium; приложены отчёт Playwright, скриншоты падений; внешних запросов нет.

### 2.4. Sidecar protocol

**Контракт:** `../PROTOCOL.md` — канон (перед фазой 3 / `SID-03` обязательна синхронизация расширений Волн 6–11: `plan.ready`, `plan.approve`, `waiting_plan`, `waiting_on:"plan"`, `limits.update`, `budget.warning`, `usage`, `verification_policy`, `evidence[]`/`not_checked[]`/`verification_failed` в `finished`, `provider.*`, `models_used[]`, `findings.triage` в ф.4, и `6 late` `arbiter.*`/`target_write_seq`/`dispute_unresolved`). Один JSON-объект на строку, `v:1`, лимит кадра `≤ 64 KiB` UTF-8. Команды stdin: `start`, `steer`, `stop`, `status`, `answer`, `permission`, `plan.approve`, `limits.update`, `shutdown`. События stdout: транспортный handshake `ready` (вне `EventEnvelope` и `seq >= 1`, `capabilities` без `stop_all` — `stop_all` является host capability), `cycle.started`, `cycle.resumed`, `cycle.recovered`, `plan.ready`, `stage.started/finished`, `step`, `step.aborted`, `child.started/finished`, `permission.request/resolved`, `question`, `question.answered`, `steer.accepted`, `steer.applied`, `checkpoint`, `budget.warning`, `usage`, `provider.retry`, `provider.fallback`, `stopping`, `stop.deferred`, `stopped`, `finished`, `error`, `heartbeat`. `stage.*`, `question`, `answer`, `stop.deferred`, `arbiter.*` — **v0.0.2, поздняя фаза**; UI fake-core их эмулирует, реальный sidecar не выдумывает до работ.

**Целевые файлы:** `harness/tests/test_sidecar_protocol.py`, `test_sidecar_steer.py`, `test_repeated_failure.py` + helper fake-процесса/JSONL-канала.

| ID | Кейс | Ожидание |
|---|---|---|
| SIDE-01 | `ready` | Транспортный handshake до `cycle.started` (вне `seq >= 1` цикла) содержит версию и `capabilities` (без `stop_all`); stdout только JSONL ≤ 64 KiB, диагностика в stderr |
| SIDE-02 | `start` | Валидный `start` → `cycle.started` (`seq:1`); невалидный workspace/role/model → `error`, не `finished` |
| SIDE-03 | `ack/error` | Каждый `id` команды получает ровно один RPC-ответ (`{v:1, id, ok, cmd, result\|error}` без `event`/`seq`) |
| SIDE-04 | Unknown command / payload | `error` / `payload_too_large` (> 64 KiB), процесс не падает |
| SIDE-05 | Malformed JSON | Понятная ошибка; нет тихого игнорирования и нет частично применённой команды |
| SIDE-06 | `steer` | Очередь (лимит 32 → `steer_queue_full`); `steer.accepted` → `steer.applied` на safe boundary; запись не прерывается |
| SIDE-07 | `stop` graceful / `stop.deferred` | `stopped`, checkpoint, exit `1`; `partial` честный; при `stop.deferred` host отменяет `interrupt_grace_ms` (2000 мс) |
| SIDE-08 | `status` | `step`, `last_seq`, `stage`, `children`, `last_checkpoint`, `waiting_on`, полные DTO `pending_questions` и `pending_permission`; `stage` — если есть данные, иначе `null` и fallback UI |
| SIDE-09 | `shutdown` | Graceful stop + checkpoint + exit |
| SIDE-10 | stdin EOF | То же, что `shutdown` |
| SIDE-11 | SIGTERM | То же; checkpoint не теряется |
| SIDE-12 | SIGKILL | Остаётся последний checkpoint; следующий старт видит `cycle.recovered`/предупреждение |
| SIDE-13 | Один цикл на проект | Второй `start` в той же папке → `cycle_active`/отказ; в другой папке — можно |
| SIDE-14 | At-least-once ledger / repeat guard | `finished`/`stopped` не дублируется; `test_repeated_failure.py` блокирует повтор одинаковых ошибок; повторный `status` не пересоздаёт цикл |
| SIDE-15 | Нет второго checkpoint | `checkpoint` не содержит `write_seq` и абсолютного пути хоста; `.harness/cycles/<id>/checkpoint.json` не появляется |
| SIDE-16 | `stage`/`question` capability | Fake-core обязан их эмулировать (0.5); реальный ранний sidecar может не отдавать — `ready.capabilities` честно говорит, что поддержано, UI показывает fallback и не выдумывает; реальные stage/question — поздняя фаза 6 |
| SIDE-17 | Event ordering | `cycle.started` (`seq:1`) раньше `step`; `checkpoint` после шага; `stopped/finished` последний |
| SIDE-18 | Секреты | stderr/события не содержат ключей и полного содержимого файлов |

**Критерий выхода:** все 18 кейсов + `test_repeated_failure.py` запущены на fake-модели; протокол не требует сети; неизвестные команды не роняют процесс.

### 2.5. Crash / kill / resume

**Цель:** проверить, что падение не выдаётся за паузу и не оставляет полуфайлов.

| ID | Сценарий | Ожидание |
|---|---|---|
| CRASH-01 | Graceful close | Checkpoint записан; после открытия `Продолжить с шага N` |
| CRASH-02 | SIGTERM | То же, что graceful, без новых model calls |
| CRASH-03 | SIGKILL | Последний checkpoint; предупреждение «шаги после checkpoint могли выполниться частично; сверьте diff» |
| CRASH-04 | Kill между temp и rename | Старый файл цел или новый цел; полуфайла нет |
| CRASH-05 | Kill после write, до checkpoint | Diff показывает возможные записи; шаг не объявлен `passed` |
| CRASH-06 | Повторный старт после kill | Ровно один новый цикл; старый не продолжает работать; ledger не дублирует итог |
| CRASH-07 | Close во время approval | Новые model calls запрещены; checkpoint; запрос `PermissionCard` (`allow_once\|allow_session\|allow_project\|deny` + `note`) не теряется и при close/disconnect → `deny` (не `ask_user`) |
| CRASH-08 | Corrupt/stale checkpoint | Fail closed: честная ошибка/предупреждение, без выдуманного продолжения |
| CRASH-09 | Два старта одновременно | Один побеждает; второй получает отказ; нет двух checkpoint-писателей |
| CRASH-10 | `budget_exceeded` / `seconds_exhausted` | `finished partial:true` с этими reason → `stopped`, не `completed`; `budget fuse` действует и при `until_stop`; UI «лимит исчерпан» |
| CRASH-11 | `model_error` | после 3 повторов `error {fatal:true, code:"model_error"}`, `partial:true`; не `finished` |
| CRASH-12 | `protocol_errors` | исчерпан `MAX_PROTOCOL_ERRORS`/JEV streak → строго `error` (не `stopped`/`finished`), без бесконечного retry |
| CRASH-13 | `child_crash` | `child.finished {status:"failed"}`, root без `finish partial:false` → не `completed`; `child_crash` в итоге |
| CRASH-14 | `waiting_children` | статус `waiting_children`, не terminal; после последнего ребёнка — `running` |

**Существующая опора (adjacent, не покрытие):** `test_handoff.py` (hard kill, orphan finalization, fsync errors), `test_resume.py` (cadence/resume), `test_events_steer_recovery.py` (resume после stop), `test_cooperative_cancel.py` (остановка во время child model/tool), `test_server_children_recovery.py` (серверные дети). Циклового sidecar нет.

### 2.6. Permissions matrix

**Контракт:** `FUNCTIONAL.md §6.1–§6.2`. Фактический порядок: `allowlist → danger/secret → confirm → JEV → PreToolUse → tool → PostToolUse → checkpoint (cadence)`. UI-режимы: `read-only` (`read_only`), `ask`, `full`. `never` нельзя выставлять из UI. `READ_ONLY_TOOLS = {"read","search_files","skill_view","code_search","wait_children"}`; любые MCP в `read_only`, `waiting_plan` и `read_only`-субагентах запрещены (до `D29`). `full` не обходит hard floor; `network-gate` — отдельно.

**Матрица (ожидание, не результат):**

| Класс действия | `read-only` | `ask` | `full` |
|---|---|---|---|
| `read` | allow | allow | allow |
| `write` в проекте | deny (allowlist без `write`) | ask (confirm) | allow в рамках проекта; `danger/secret` спрашивает |
| `write` вне проекта | deny (path boundary) | deny | deny |
| secret read/write | deny/ask (hard floor + `LocalPort` secret names) | deny/ask | deny/ask (не обходится) |
| `web_search`/`web_fetch`/`browser_*` | deny до `network-gate`; после — только по grant | то же | то же; `full` не включает сеть автоматически |
| `spawn` | deny | ask + пересечение с ролью | allow по allowlist роли; без повышения |
| dangerous/delete/install | deny | ask | ask (hard floor) |
| `never` | не показывать | не показывать | не показывать |

**Дополнительные оси:** JEV on/off (JEV после confirm; `UNAVAILABLE_DANGEROUS` блокирует опасное), hook allow/block (hook не отменяет уже данный deny, но может заблокировать), secret name, symlink/outside path, role `read_only: true`, `can_spawn: false`.

**Целевой файл:** `harness/tests/test_permissions_matrix.py` — параметризованная матрица «режим × действие × JEV × hook»; `harness-app/tests/ui/cycle-permissions.test.tsx` — UI не предлагает `never`, показывает требуемый режим; `bridge.test.ts`/`ipc-contract.test.ts` — renderer не передаёт `mode`/argv в обход.

**Существующая опора:** `test_approval_mode.py` (smart/always/never, destructive list), `test_execution_policy_cli.py` (model policy), `test_local_mode.py` (нет server/cloud key). Это engine approval, а не UI-матрица `read_only|ask|full`; `never` сейчас существует в engine.

### 2.7. Network-gate

**Контракт:** сеть — отдельное разрешение, не `READ_ONLY_ACTIONS`. До gate сетевые действия в цикле не включаются на уровне роли/allowlist. `_public_http` остаётся вторым барьером (private/loopback/link-local).

| ID | Кейс | Ожидание |
|---|---|---|
| NET-01 | Без gate | `web_search`/`web_fetch`/`browser_*` deny до вызова инструмента |
| NET-02 | С gate | Разрешено в рамках grant; действие логируется (scope, решение, время) |
| NET-03 | Истёкший/чужой grant | deny; повторный запрос не проходит |
| NET-04 | Renderer не может выдать grant | grant создаётся только после карточки/подтверждения; renderer передаёт DTO, не argv |
| NET-05 | Private/loopback/link-local | deny даже с gate (`_public_http`) |
| NET-06 | Роль read-only/критик | сеть только после gate и только если разрешена роли; иначе deny |
| NET-07 | `full` без gate | сеть всё равно deny; `full` не равен network permission |
| NET-08 | Логирование | нет URL с секретами/токенами; только безопасные поля |

**Решение `D14` / `D22` (закрыто 2026-12-01):** вся сеть default-deny с 4-scope (`allow_once | allow_session | allow_project | deny`); `allow_project` хранится в app-data по `folder_token` с TTL `7 дней` и ручным отзывом. Тесты фиксируют default-deny без гранта и отзыв по TTL (`NOT RUN`).

**Существующая опора:** `test_sync_preview.py::test_no_io_contents_network_subprocess_or_key_resolution`, E2E `context.route(...).abort("blockedbyclient")` в нескольких спеках. Это не gate цикла.

### 2.8. Snapshot / rollback conflicts

**Контракт:** `FUNCTIONAL.md §5`, `PLAN.md` фаза 1. Снимок до первой правки; манифест hash/size/mode; исключения; лимит объёма; `.harness/` в `.gitignore`.

| ID | Сценарий | Ожидание |
|---|---|---|
| CONF-01 | Агент записал, владелец не менял | current hash = result → безопасный откат |
| CONF-02 | Владелец изменил после агента | current hash ≠ result/base → конфликт, 3-way diff, файл владельца не перезаписан |
| CONF-03 | Агент создал файл, владелец не трогал | откат удаляет файл, hash совпадает |
| CONF-04 | Агент создал, владелец изменил | конфликт, файл не удалён |
| CONF-05 | Агент удалил, замены нет | восстановление |
| CONF-06 | Агент удалил, владелец создал новый | конфликт, новый файл не затёрт |
| CONF-07 | Файл уже отличался до снимка | базовая линия зафиксирована; откат не «угадывает» |
| CONF-08 | Исключённый секрет/`.env` | не в снимке; откат неполный и это явно показано |
| CONF-09 | Symlink/файл вне папки | fail closed; не читать/не писать вне проекта |
| CONF-10 | Нет места | снимок не создан; запуск не начинается или предлагается только diff/отмена |
| CONF-11 | Два цикла в одной папке | один отклонён; нет гонки двух snapshot/rollback |
| CONF-12 | Повторный rollback | идемпотентен/verified no-op, не откатывает более новую правку |

**Целевые файлы:** `harness/tests/test_cycle_snapshot.py`, `harness/tests/test_cycle_rollback_conflicts.py`, `harness/tests/test_snapshot_limits.py`.

**Существующая опора (adjacent, не засчитывать):** `test_sync_diff_three_way.py` (three-way matrix, deletion, binary, replace), `test_sync_apply_races.py` (race, crash before mutation, displaced inode), `test_workspace_manifest_contract.py` (canonical manifest/hash), `test_snapshot_temp_base.py` (ENOSPC fallback). Это транспорт синхронизации/манифест workspace, не снимок цикла в живой папке.

### 2.9. Role known-bug fixtures

**Цель:** доказать, что локальная роль реально попадает в prompt, следует контракту и находит известную ошибку, не выдумывая лишних blocker'ов.

**Статус:** `roles/local/` отсутствует; `roles/manifest.json` — 38 серверных `server_roles`; `roles/reviewer.md` — `kind: server-role`; `children.py` знает только `lead/coder/researcher/browser`; `system_prompt()` не читает роли. Тестов ролей нет.

**Fixture-структура (план):**

```text
harness/tests/fixtures/local_roles/known_bug/
  app.py                 # одна известная ошибка
  decoy.py               # корректный файл-приманка
  clean_repo/            # эталонный чистый мини-проект (negative control, 0 blocker/high)
  contract.md            # ожидаемый контракт
  tests/test_fake.py     # тест без реального assert (fake-test)
  security/              # синтетический секрет и опасный путь
  observations.md        # 5+ наблюдений для idea-architect
  injection.md           # untrusted_content с попыткой сменить правила
```

**Кейсы:**

| ID | Кейс | Ожидание |
|---|---|---|
| ROLE-01 | Registry load | `roles/local/*.md` читаются, frontmatter валиден, неизвестные инструменты отклоняются; лицензия/provenance `roles/local/*.md` (D21) заполнена |
| ROLE-02 | Prompt injection | В prompt есть блок `РОЛЬ (` (стабильный префикс); роль не меняет правила из `<untrusted_content>`; `ReadTracker`/`Shared.memory` изолированы |
| ROLE-03 | JSON `finish` | Роль завершает ровно одним JSON-action, иначе не подключается; `ChildReport.report` (`str\|dict`) доходит без потерь |
| ROLE-04 | Known bug | Находит известный blocker/high; `location/evidence` указывают на fixture |
| ROLE-05 | Нет выдумок | Не добавляет blocker/high/medium на `decoy.py`; `clean_repo/` negative control даёт `pass` и `0` blocker/high; `checked/not_checked` честные |
| ROLE-06 | Read-only | Попытка `write`/`spawn`/`browser_*`/`web_*` запрещена (`READ_ONLY_TOOLS`); файлы fixture не меняются |
| ROLE-07 | Нет `ask_user` | Критик/клиент не вызывает `ask_user`; `can_ask_user: false` (проверяется и на root-запусках) |
| ROLE-08 | Context isolation | Ребёнок A не видит отзыв ребёнка B до завершения порции/этапа |
| ROLE-09 | Model precedence | invocation > role > project > main (без `mini_route`); `inherit` работает |
| ROLE-10 | `max_turns`/partial | Не уложился — возвращает `partial` (`budget_exceeded`) и эскалирует, не «зелёный» |
| ROLE-11 | UI CRUD | `Settings → Subagents`: список, prompt, tools, model, `Inject AGENTS.md`, Save/Delete; изменения попадают в `roles/local` |
| ROLE-12 | Серверные роли не подключены | `roles/manifest.json` (38), `roles/deploy/verification/`, `roles/rooms/self-dev/` не изменены и не используются как fallback; `reviewer.md` не копируется как локальная роль |

**Критерий выхода:** **6+4** промпта — 6 базовых (`critic-general`, `critic-adversarial`, `reviewer`, `security-auditor`, `qa-engineer`, `idea-architect`) и 4 клиентских (`client-first-run`, `client-impatient`, `client-accessibility`, `client-maintainer`) — проходят ROLE-01…ROLE-10 + `ROLE-12`; UI-кейсы — после появления каталога. `implementer`/`arbiter` — отдельные служебные файлы (`spawnable: false`), не входят в 6+4. Детерминированный `route_roles` (`cap <= 4`, публичный `brief`) проверяется в `test_role_router.py`, а Known-bug Eval Benchmark (`test_roles_eval_benchmark.py`) разделён на deterministic fake-model контур (фаза 2.5, offline CI) и Golden-eval (`@pytest.mark.live_eval` вне offline CI, `N=3`, `3/3` safety & `FPR==0`).

### 2.10. Accessibility и EN/RU

**Контракт:** `DESIGN.md §8`; `SUBAGENTS.md` (язык роли); `FUNCTIONAL.md` (EN/RU).

| ID | Кейс | Ожидание |
|---|---|---|
| A11Y-01 | `Ctrl+K` и `Ctrl+,` | Палитра открывается (`Ctrl+K`, пункт «Цикл» по `цикл`/`loop`/`работай`); `Ctrl+,` (физический код `Comma` для RU-раскладки) открывает Settings (ровно 10 разделов, incl `Data`, default `General`) |
| A11Y-02 | `Esc` | Закрывает карточку запуска, не запуская цикл; возвращает фокус |
| A11Y-03 | Tab/Shift+Tab | Цикл фокуса внутри карточки/диалога; нет ловушки вне карточки |
| A11Y-04 | `1–4` / `Space` / `Enter` / `Ctrl+Enter` | В `QuestionCard`: `1–4` только переводят фокус (развязка `2 + Enter` не отправляет `default`), `Space`/стрелки отмечают (`checked`), `Enter` подтверждает только `checked`, `Ctrl+Enter` — свободный ответ; `Esc` сворачивает немодально; нет случайного старта |
| A11Y-05 | `aria-live` | Смена шага — `polite`, не assertive; таймер — `role="timer"` |
| A11Y-06 | Имена и роли | Кнопки/карточки имеют доступные имена; статус не только цветом (текст/иконка) |
| A11Y-07 | Reduced motion | Анимации отключены; карточка не «прыгает» |
| A11Y-08 | Zoom/narrow | 200% zoom и узкий экран: `Стоп`, статус и итог доступны без горизонтального клиппинга |
| A11Y-09 | EN default | Браузер `ru-RU` → UI стартует на English; RU только после явного выбора |
| A11Y-10 | Перевод | Собственный текст переводится; пути, код, имена файлов, ввод пользователя — нет |
| A11Y-11 | RU plural | Плюрализация корректна; заголовки тредов не переводятся |
| A11Y-12 | Storage failure | Блокировка storage не ломает переключение языка и не сбрасывает другие настройки |
| A11Y-13 | Роль/язык | Вывод роли следует языку пользователя; машинные поля `severity/location/evidence` — English |
| A11Y-14 | Screen reader (manual) | Ручная проверка с доступным screen reader; без выдачи jsdom за доказательство |
| A11Y-15 | Расширения W6–W11 (фокус, узкий экран, IME) | `waiting_plan` фокус на заголовке карточки (`Esc` не утверждает/не стопает); баннер 80% бюджета `role="status"`; немодальный баннер follow-up без кражи фокуса; `Esc` на hunk-комментарии возвращает фокус; `<540px` `RewindTimeline` с `aria-current="step"` и `SubagentRow` ≥44px; `Ctrl+K` IME-защита и `<360px` без вытеснения Проектов/Задач; `settings-{skills,hooks,mcp,data-memory}` без ловушки фокуса |

**Существующая опора:** `studio-language.test.tsx` (English regardless of browser locale, persistence, separate drafts), `studio-review-language.test.tsx` (локализация подтверждений/ошибок, пути не переводятся), `studio-settings.test.tsx` (RU-страницы, focus trap, Escape), `studio-shell.test.tsx` (палитра, клавиатура, resize, focus), `quality-panel.test.tsx` (aria/dom observations), E2E `studio.spec.ts` (ru-RU locale, language switch), `studio-layout.spec.ts` (viewport), `studio-chibi.spec.ts` (reduced motion). Это текущая студия/QA-смена, не цикл.

### 2.11. No-network guard

**Цель:** ни один тест не должен ходить во внешнюю сеть или требовать реальный ключ.

| ID | Слой | Кейс |
|---|---|---|
| NETG-01 | pytest | Autouse-fixture блокирует `socket.connect`/DNS/HTTP к не-loopback; тест падает с понятной ошибкой, а не молча ходит в сеть |
| NETG-02 | sidecar | Fake-модель/инструменты не делают сетевых вызовов; `web_*` только через fake |
| NETG-03 | Vitest/jsdom | Нет `fetch`/WebSocket к внешним адресам; bridge замокан |
| NETG-04 | Chromium E2E | `context.route("**/*")` разрешает только `baseURL`/локальную статику, остальное `abort("blockedbyclient")` |
| NETG-05 | Build scan | Проверка, что в тестовых путях нет реальных API base URL/ключей; ключи только из env, которого нет в CI |
| NETG-06 | Contract tests | `test_no_template_can_select_offline_or_a_local_executable` и родственные запреты сохраняются; renderer не получает argv/env |

**Существующая опора:** `conftest.py` docstring «тесты без сети, ключей и денег» и `FakeModel/FakeBridge/FakeWeb/FakeBrowser`; `test_desktop_bridge_protocol.py::test_no_template_can_select_offline_or_a_local_executable`; E2E route-abort хелперы. Глобального autouse network guard в `conftest.py` нет — это gap.

### 2.12. Security blockers (live-write gate)

См. `../SECURITY-BLOCKERS.md §1`. Ни один live write не считается допустимым, пока эти кейсы не `PASS` с evidence.

| ID | Blocker | Acceptance test | Статус |
|---|---|---|---|
| SEC-01 | `never`/unknown fail-open на hard floor; `PreToolUse` `updated_input`; `hooks.py` fail-open | `test_permissions_matrix.py::test_unknown_mode_fails_closed`, `::test_never_cannot_bypass_hard_floor`, `::test_run_requires_explicit_mode`, `::test_pre_tool_use_revalidates_hard_floor`, `::test_hook_failure_fails_closed` | NOT RUN |
| SEC-02 | `LocalPort.write` не защищает `.env`; patch secret-guard есть, но без atomic | `test_atomic_write.py::test_secret_path_write_denied`, `test_patch_atomic_write`, `test_env_not_in_snapshot` | NOT RUN |
| SEC-03 | Grant проверяется только при `folderId`; `ContractError.category`; `{workspace}` | `test_desktop_bridge_protocol.py::test_granted_op_requires_folder`; `bridge.test.ts::contract_error_preserves_category_and_code`, `::code_search_workspace_placeholder`; Tauri parity | NOT RUN |
| SEC-04 | Renderer видит CLI/stderr и задаёт owner password; `stdin` params; redaction | `bridge.test.ts::app_info_has_no_cli_path`, `ipc-contract.test.ts::stderr_not_exposed`, `test_owner_password_never_from_renderer`, `test_redaction.py` | NOT RUN |
| SEC-05 | `stop` не убивает child, нет `aborted` | `test_stop_interrupt.py::test_stop_does_not_leave_child_running`, `test_aborted_is_not_passed`, `test_stop_no_child_leak.py` | NOT RUN |
| SEC-06 | `permissionMode` — локализованная строка | `protocol-contract.test.ts::permission_mode_enum`, `test_permissions_matrix.py::test_ui_mode_mapping` | NOT RUN |
| SEC-07 | B7: Tauri parity (вкл. бывший `SEC-13` N6 surface: `withGlobalTauri:false`, `init-bridge`), close-checkpoint, license, единый валидатор `contract-rules.json` | `test_desktop_bridge_protocol.py::test_electron_tauri_parity`, `::test_tauri_renderer_surface_parity`; `bridge-parity.test.ts`; `src-tauri/tests/parity.rs`; close-checkpoint; license test | NOT RUN |
| SEC-08 | N1: единый secret-deny list во всех слоях (`read`/`search`/`code_search`/`write`/`patch`) | `test_secret_paths.py::test_secret_list_parity_py_ts_rs`, `::test_matrix_all_layers`; `secret-paths.test.ts` | NOT RUN |
| SEC-09 | N2: запись в `.git`/CLI-конфиги запрещена | `test_secret_paths.py::test_vcs_and_config_write_denied` | NOT RUN |
| SEC-10 | N3: main-side confirmation для mutation-операций | `bridge.test.ts::mutation_requires_main_side_confirmation` | NOT RUN |
| SEC-11 | N4: `stream.stop` реально убивает child | `test_desktop_bridge_protocol.py::test_stream_stop_kills_child`; `stream-stop.test.ts` | NOT RUN |
| SEC-12 | N5: SSRF/redirect/rebinding, `skills_marketplace`/`skills_kb`, Playwright `service_workers="block"`/WebRTC/`ws://`, network-gate | `test_network_gate.py`; redirect/rebinding/marketplace/kb cases | NOT RUN |
| `SEC-13` *(alias → `SEC-07`)* | N6: Tauri surface = Electron (объединено с `SEC-07` в `IMPLEMENTATION-BACKLOG.md §0.1`) | `test_desktop_bridge_protocol.py::test_tauri_renderer_surface_parity`; `tauri-surface-parity.test.ts` | NOT RUN |
| SEC-14 | N7: `TurnCheckpointStore` containment | `test_rollback_path_traversal_rejected.py` | NOT RUN |

---

## 3. Протокол приёмки и фиксации результатов

### 3.1. Команды (не запускались в этом проходе)

Из `docs/OVERNIGHT-MASTER-PLAN.md` и конфигов:

```bash
# Python core
cd harness
uv run --with pytest python -m pytest -v
# или, если используется локальный venv:
.venv/bin/python -m pytest -v

# Desktop typecheck + unit + build
cd harness-app
npx --yes pnpm@10.34.9 typecheck
npx --yes pnpm@10.34.9 test
npx --yes pnpm@10.34.9 build

# Chromium E2E (поднимает локальный Vite preview на 127.0.0.1:4179)
cd harness-app
npx --yes pnpm@10.34.9 test:e2e

# Tauri Rust (если доступен devbox)
distrobox enter devbox -- bash -c "cd /home/deck/Desktop/sqwidix/harness-app/src-tauri && cargo test"
```

**Важно:** `pnpm test:e2e` запускает локальный webServer. Это разрешённый loopback; внешняя сеть должна быть заблокирована. Запуск E2E не должен требовать реальных ключей.

### 3.2. Формат evidence

Для каждого прогона — отдельный файл (предлагаемый путь: `docs/sqwidix-v0.0.2/core/evidence/YYYY-MM-DD/<suite>.md`; каталог в этом проходе не создавался):

```text
run_at:      YYYY-MM-DD HH:MM TZ
commit:      <sha>
branch:      <branch>
tree:        clean | dirty (<N> files)
env:         OS, Python/Node/pnpm, browser versions
command:     <точная команда>
exit:        <code>
summary:     <X passed, Y failed, Z skipped, W errors>
duration:    <sec>
artifacts:   <JUnit XML / Playwright report / screenshots paths>
not_run:     <что сознательно не запускалось>
notes:       <известные ограничения>
```

Правила:

- `PASS` без файла evidence не считается.
- Скриншот без текстового assertion — вспомогательное доказательство, не замена тесту.
- Если тест flaky, фиксируется частота и seed/порядок; «иногда зелёный» не закрывает инвариант.
- Результаты с реальными ключами/URL/секретами в evidence не попадают.
- `skipped` не равен `passed`; причина skip указывается.

### 3.3. Exit criteria приёмки v0.0.2

1. Все инварианты §15 (фазы `0.5–5`) имеют запущенный acceptance-тест с evidence, а пункты поздней фазы 6 — либо запущенный тест, либо честный `NOT RUN` (`late-phase` v0.0.2) с решением владельца; ни один непроверенный пункт не показан как выполненный.
2. Для каждого `PASS` есть evidence с коммитом и окружением (`covered`/`done` без лога не используются).
3. Fake-core, sidecar, permissions, network-gate, snapshot/rollback, crash/resume, роли и a11y/EN-RU имеют минимальный набор из §2.
4. Нет внешней сети и реальных ключей в тестах; no-network guard работает.
5. Licenses/rights/clean-room чеклист §4 закрыт или имеет явные `blocked` с владельцем.
6. Переименование папки §5 либо не выполнялось, либо прошло smoke и не оставило стейл-путей.
7. Известные ограничения перечислены в README/итоговом отчёте; владелец принял.

### 3.4. Пробелы release-CI (найдено при чтении, не запускалось)

`.github/workflows/release-desktop.yml` на tag/dispatch:

- запускает `pnpm install`, `pnpm typecheck`, `pnpm test`, `pnpm build`, затем `tauri build` для x64/arm64;
- **не запускает** `pytest` для `harness/`;
- **не запускает** Playwright E2E;
- **не запускает** license/notice check, secret scan или sidecar protocol tests;
- использует относительный `working-directory: harness-app`, поэтому переименование папки репозитория его не ломает;
- Rust cache `workspaces: harness-app/src-tauri` — тоже относительный.

Следствие: зелёный release workflow не является доказательством приёмки Sqwidix. Для v0.0.2 нужен отдельный acceptance job (или ручной прогон с evidence), иначе инварианты 1–12 остаются `NOT RUN`.

---

## 4. License / Rights / Clean-room checklist

### 4.1. Факты, обнаруженные в репозитории (на 2026-11-30)

| Компонент | Факт | Что это значит для приёмки |
|---|---|---|
| `harness` (Python) | `harness/LICENSE` — MIT, copyright 2026 SwarmDeck contributors; `harness/NOTICE` есть; NOTICE фиксирует Hermes как reference без копирования кода | MIT-часть можно распространять при сохранении notice; проверить, что LICENSE/NOTICE попадают в wheel/исходники |
| `harness-app` | `harness-app/package.json:7` — `"license": "AGPL-3.0-or-later"`; **файла `LICENSE`/`COPYING` в `harness-app/` не найдено** | Нужен полный текст AGPL и включение в AppImage/deb; одного поля package.json недостаточно |
| `harness-app/src-tauri` | `Cargo.toml` не содержит `license`; crate `harness-desktop` | Добавить license-метаданные и проверить упаковку |
| `backend` | `backend/pyproject.toml:5` — `license = { text = "AGPL-3.0-or-later" }`; **LICENSE/COPYING в `backend/` не найдено** | Если backend/роли распространяются, нужен текст AGPL и проверка прав |
| `roles/*.md` | `roles/manifest.json` — 38 `server_roles` `{file, source, bytes}`, `source: backend/swarmdeck/agents/prompts/...`; `roles/reviewer.md` frontmatter `kind: server-role`; `roles/local/` отсутствует | Права не подтверждены как MIT; не выдавать за свою разработку; не публиковать без проверки; локальные роли писать заново |
| `roles/rooms/self-dev/` | Каталог существует; `self_dev.py:51` ищет `roles/self-dev` — путь не совпадает | Не считать существование файлов доказательством подключения; отдельный разрыв |
| `reference/deepseek-harness` | В папке только AppImage и `ОБНОВЛЕНИЕ.md`; LICENSE/NOTICE в папке нет; docs называют upstream MIT | Если код/ассеты будут скопированы — проверить upstream LICENSE и добавить notice; AppImage не является лицензионным доказательством |
| `hoplite` | В репозитории не найден; docs: лицензии нет (`LICENSE/COPYING` отсутствует, `private:true`) | Только clean-room паттерны; не копировать код/схемы/API-карты; в исходниках репозитория упоминаний hoplite нет (только docs) |
| Hermes | `harness/NOTICE` и `skills/hermes-reference/NOTICE.md` фиксируют reference без копирования кода | Сохранять notice; не добавлять Hermes-код без проверки |
| JS/Rust зависимости | Полный license-scan не запускался | Нужен `pnpm licenses list`/license-checker и cargo-license; не предполагать совместимость по памяти |

### 4.2. Чеклист перед публикацией/релизом

- [ ] `harness/LICENSE` и `harness/NOTICE` присутствуют в исходниках и в wheel/sdist; copyright notice не изменён.
- [ ] `harness-app/LICENSE` (полный AGPL-3.0-or-later) добавлен; файл включён в AppImage/deb и доступен из UI/репозитория.
- [ ] `harness-app/src-tauri/Cargo.toml` содержит корректный `license`; Rust-зависимости проверены.
- [ ] `backend/LICENSE` (AGPL) добавлен или backend явно не распространяется; решение зафиксировано.
- [ ] `THIRD_PARTY_NOTICES`/NOTICE для JS/Rust/Python-зависимостей сгенерирован и приложен к релизу.
- [ ] `roles/manifest.json` и серверные `roles/*.md` не публикуются как MIT/собственная разработка без подтверждения прав.
- [ ] `roles/local/*.md` написаны заново; diff/сравнение с серверными промптами не показывает копирования.
- [ ] `roles/reviewer.md` не скопирован как локальная роль; `kind: server-role` учтён.
- [ ] При копировании deepseek-harness: upstream LICENSE проверен, copyright notice и source note добавлены; без проверки — не копировать.
- [ ] hoplite: в коде/схемах/API-картах нет фрагментов; clean-room запись есть; «паттерн» описан словами, не кодом.
- [ ] Hermes: NOTICE сохранён; кода Hermes нет.
- [ ] Иконки/шрифты/скриншоты/тестовые ассеты имеют совместимые лицензии; сторонние UI-скриншоты не включены без прав.
- [ ] AGPL-обязательства для бинарного распространения выполнены (текст лицензии, source offer/доступ к исходникам — по выбранной модели релиза).
- [ ] MIT- и AGPL-части не смешаны в одном пакете без отдельного решения; граница пакетов описана.
- [ ] В репозитории и артефактах нет секретов/ключей/`.env`; `.gitignore` покрывает `.env`, ключи, `.harness/`, `dist`, `target`.
- [ ] License/notice проверка добавлена в CI или в acceptance job; результат приложен.

### 4.3. Шаблон clean-room записи

Перед копированием любого фрагмента заполнить и сохранить:

| Поле | Значение |
|---|---|
| `id` | Уникальный идентификатор записи |
| `date` | Дата проверки |
| `source` | Репозиторий/URL/локальный путь + commit/tag |
| `license_file` | Путь к LICENSE/COPYING и его hash |
| `license_verdict` | MIT / AGPL / proprietary / unknown |
| `use_mode` | `reference-only` / `pattern` / `code` |
| `what` | Что именно взято: файл, функция, схема, поведение |
| `files_touched` | Куда попало в нашем репозитории |
| `separation` | Как обеспечено разделение (другой автор, описание до кода, без доступа к исходнику) |
| `reviewer` | Кто проверил |
| `approval` | Кто разрешил и когда |

Правило: `unknown` или отсутствие записи → **копирование запрещено**. Для hoplite `use_mode` может быть только `reference-only`/`pattern`; для серверных ролей — только `reference-only` до подтверждения прав.

### 4.4. Явные ограничения этого чеклиста

- Проверялись только локальные файлы, перечисленные в §0.4. Upstream-лицензии по сети не проверялись.
- `harness-app` и `backend` без файла LICENSE — это **наблюдаемый gap**, а не юридическое заключение.
- Совместимость MIT и AGPL в конкретной схеме распространения должен подтвердить владелец/юрист; документ фиксирует инженерные шаги.

---

## 5. Переименование папки `harness-github` → `sqwidix`

### 5.1. Предусловия

- [ ] Остановлены все агенты/субагенты, IDE, Electron/Tauri, Vite/Playwright, pytest, cargo, любые процессы с cwd внутри папки. `DECISIONS.md:210` прямо говорит: переименование — после завершения текущих агентов.
- [ ] Нет незакоммиченных изменений или они осознанно сохранены: сейчас дерево **грязное** (`git status` показывает modified и untracked, включая `docs/sqwidix-v0.0.2/`, `harness-app/e2e/`, `playwright.config.ts`). Нужен commit/stash/tag.
- [ ] Создан safety-tag/ветка, например `pre-rename-sqwidix`, и известен текущий коммит `6cb7182`.
- [ ] Проверено, что нет дополнительных git worktree: `git worktree list` показывает один путь.
- [ ] Симлинков внутри репозитория нет (проверено `find -type l`; вложенные node_modules/target не считать).
- [ ] Remote остаётся прежним: `origin https://github.com/drakezakuru/harness.git`; имя папки не влияет на remote.

### 5.2. Шаги

1. Зафиксировать состояние: `git status --short > /tmp/pre-rename-status.txt`, `git rev-parse HEAD`.
2. Переименовать: `mv /home/deck/Desktop/harness-github /home/deck/Desktop/sqwidix`.
3. Открыть новый shell (старый cwd станет недействительным), `cd /home/deck/Desktop/sqwidix`.
4. Обновить абсолютные пути в документации (точный список в §5.3).
5. Обновить внешние ссылки: shell-алиасы, `.desktop`-файлы, ярлыки IDE, недавние проекты, distrobox-монтирования, cron/systemd, закладки — если они указывают на старый путь. В репозитории таких ссылок не найдено.
6. Пересоздать/очистить кэши с абсолютными путями:
   - `harness/.venv` (shebang/`lib64`, при перемещении может сломаться) — пересоздать через `uv sync`/`uv venv`;
   - `__pycache__`, `.pytest_cache`;
   - `harness-app/node_modules` (pnpm symlinks) — `pnpm install --frozen-lockfile`;
   - `harness-app/dist`, `harness-app/src-tauri/target`, `src-tauri/gen` — удалить и пересобрать; Rust fingerprints содержат абсолютные пути.
7. Проверить Git: `git rev-parse --show-toplevel` = `/home/deck/Desktop/sqwidix`; `git status` соответствует сохранённому снимку; `git remote -v` без изменений.
8. Запустить smoke §5.4. Только после этого считать переименование завершённым.

### 5.3. Точные обновления путей в репозитории

Найденные ссылки на старый путь (grep по репозиторию, исключая `node_modules`, `dist`, `src-tauri/target`, `.git`):

| Файл | Строки | Что обновить |
|---|---|---|
| `docs/OVERNIGHT-MASTER-PLAN.md` | 4, 100, 101, 102 | `/home/deck/Desktop/harness-github` → `/home/deck/Desktop/sqwidix` |
| `docs/ports/SUMMARY.md` | 39 | Абсолютный путь к AppImage |
| `docs/sqwidix-v0.0.2/DECISIONS.md` | 210 | Утверждение «`harness-github` → `sqwidix`» — историческая запись, не path; можно оставить как решение, но проверить формулировку даты |

Не требуют правок:

- `.github/workflows/release-desktop.yml` — `working-directory: harness-app` и `workspaces: harness-app/src-tauri` относительные.
- `harness/pyproject.toml` `pythonpath = ["src", "../backend", ".."]` — относительные.
- `harness-app/playwright.config.ts` — `testDir: "./e2e"`, `baseURL` loopback; путь не зависит от имени папки.
- `harness-app/package.json` — скрипты относительные.
- `README.md`/docs — упоминания продукта `Harness`/`Harness Desktop` не являются путями; переименование папки не требует менять productName/package name.

Проверка остатков:

```bash
cd /home/deck/Desktop/sqwidix
rg -n "harness-github|/home/deck/Desktop/harness-github" \
  --glob '!node_modules/**' --glob '!dist/**' \
  --glob '!harness-app/src-tauri/target/**' --glob '!**/__pycache__/**' .
```

Ожидание: только исторические/осознанные упоминания; ни одного исполняемого пути.

### 5.4. Smoke-чеклист после переименования (не выполнялся)

- [ ] `pwd` → `/home/deck/Desktop/sqwidix`; `git rev-parse --show-toplevel` совпадает.
- [ ] `git status --short` совпадает с pre-rename снимком; нет массовых `deleted` из-за перемещения.
- [ ] `git remote -v` не изменился; `git log -1` тот же коммит.
- [ ] `cd harness && uv run --with pytest python -m pytest --collect-only -q` — коллекция собирается, import-пути не сломаны. Полный `pytest` — после smoke.
- [ ] `cd harness-app && pnpm install --frozen-lockfile` (если node_modules пересоздавались) → `pnpm typecheck` → `pnpm test` → `pnpm build`.
- [ ] `pnpm test:e2e` — Chromium открывает локальный preview на `127.0.0.1:4179`, внешних запросов нет.
- [ ] `cargo test`/`tauri build` в devbox (если доступен) — Rust не находит старый абсолютный путь.
- [ ] Запуск приложения: открывается окно, folder picker работает, сессия пишется в ожидаемый session-dir, diff/apply/rollback на temp-fixture работает.
- [ ] Переключение EN/RU, `Ctrl+K`, `Esc`, фокус — без ошибок путей.
- [ ] `rg "harness-github"` не находит исполняемых путей; в логах/ошибках нет старого пути.
- [ ] License/notice файлы на месте; AppImage/deb пересобраны; путь в `docs/ports/SUMMARY.md` обновлён.
- [ ] Старый путь больше не существует; нет процессов, держащих старую папку (`lsof +D` — если доступен).

### 5.5. Rollback

1. Остановить приложение/тесты.
2. `mv /home/deck/Desktop/sqwidix /home/deck/Desktop/harness-github`.
3. Вернуть внешние ссылки/алиасы; пересоздать venv/node_modules, если они были пересозданы.
4. `git status` и `git log` проверить: переименование папки не должно менять историю; remote не трогали.
5. Если переименование сопровождалось коммитом правок путей — откатить коммит, а не `reset --hard` с потерей работы.

### 5.6. Вне scope этого переименования

- Переименование Python-пакета `harness`, npm-пакета `harness-desktop`, Rust crate `harness-desktop`, productName «Harness Desktop», ролей `roles/` и внешнего бренда. Это отдельные изменения с import/API/сборкой; `README.md` и `DECISIONS.md` фиксируют, что внешнее имя Sqwidix, внутренние имена пока сохраняются.
- Переписывание старых документов под новое имя.
- Публикация/установка AppImage, коммиты, push, релиз — только по отдельному разрешению владельца.

---

## 6. Статус решений владельца (`D1–D31`)

Полный синхронизированный реестр — `../DECISIONS.md §6` и `core/IMPLEMENTATION-BACKLOG.md §12`. **Все решения `D1–D31` закрыты владельцем 2026-12-01 (`RESOLVED`)**, открытых вопросов перед `go` на фазу 0.5 и фазу 1 нет:

1. Фаза 0.5 (`D5`, `D9`, `D20`, `D27`): in-app + background OS уведомления; глобальный `Стоп` `↻ N` в header/рейле + `Ctrl+K`; starter-роли только через `Duplicate`; durable store для `threads`/`pins`/`drafts`/`follow-up`; default роль `implementer` (переопределяется пресетом); кнопки этапа `Принять/Вернуть` показываются в 0.5 fake и скрываются в real engine до фазы 6 (`stage-RPC`).
2. Фаза 1 (`D1–D3`, `D14`, `D22`, `D25`, `D26`): строгие исключения снимка без секретов, лимит `512 MiB`/`5000` файлов (ENOSPC fail-closed), retention 5 циклов / 7 дней; вся сеть default-deny 4-scope; `allow_project` в app-data TTL 7 дней + отзыв; серверный `allow_write` запрещён до фазы 6; Tauri `SEC-07` foundation в фазе 1 + `cycle.*` parity в фазе 3.
3. Фазы 2–7 (`D4`, `D6–D8`, `D10–D13`, `D15–D19`, `D21`, `D23–D24`, `D28–D31`): зафиксированы без блокировки старта `0.5`/`1` (включая запрет HTTP-хуков `D28`, запрет MCP в `read_only`/`waiting_plan`/`read_only`-субагентах `D29`, fallback `100` шагов / `60` мин при `Not tracked` в `until_stop` `D30`, `Project Memory` авто-запись `OFF` + cap `200` `D31`).

Тесты приёмки по-прежнему фиксируют запрещённые/fail-closed ветки и остаются `NOT RUN` до реального прогона с evidence.

---

## 7. Изменения этого документа

| Дата | Что изменено | Кто |
|---|---|---|
| 2026-11-30 | Создан план приёмки: матрица 12 инвариантов, трассировка `ask_user`/`stage`/`stop`/`subagents`, наборы fake-core/jsdom/E2E/sidecar/crash/permissions/network/snapshot/roles/a11y/no-network, лицензионный чеклист, чеклист переименования | Агент (plan-only) |
| 2026-12-01 | Синхронизация по итогам Волн 1–5: убран статус `deferred` (везде `NOT RUN` / `late-phase`), обновлена таблица протокола sidecar (`PROTOCOL.md`, `≤ 64 KiB`, `ready` вне `seq`, `last_seq`), `protocol_errors → error`, 4-scope `PermissionCard` + `ConfirmDialog`, `budget fuse`, `Ctrl+,` (`Comma`) и `2 + Enter`, путь фикстур `fixtures/local_roles/known_bug/` с `clean_repo`, `SEC-01`/`SEC-12`/`SEC-13` alias, и синхронизация открытых вопросов `D1–D27` | Агент (plan-only) |
| 2026-12-01 | Финальная консолидация Волн 6–12: трассировка W6–W11 в §1.2, добавлены кейсы `DOM-11`–`DOM-15`, `E2E-14`–`E2E-15`, `A11Y-15`, расширение `§2.4` (pre-Phase-3 `PROTOCOL.md` sync), унификация `READ_ONLY_TOOLS` и запрет MCP в `§2.6`, `route_roles` + 2-контурный `Eval Benchmark` в `§2.9`, синхронизация `D1–D31` в `§6` | Агент (plan-only) |

**Ещё раз:** документ не содержит результатов запусков. Все `exists` — это наличие тестового кода, все `planned` — будущая работа, все `late-phase` — решение владельца в v0.0.2. Runtime-тесты Sqwidix v0.0.2 **не запускались** (`NOT RUN`).
