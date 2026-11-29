AUTOPILOT_PACKAGE: H-HEARTBEAT
AUTOPILOT_VERDICT: PASS

# REPORT — H-HEARTBEAT, адресный ремонт FAIL и слияние LIVE (сессия 2026-11-28, сервер 3c)

COMPLETION: PARTIAL 7/8. Невыполненный пункт с причиной: архив
`h-heartbeat-20261123T073153Z-05cc559b` физически отсутствует на диске, перенести обе стороны
нечего (BLOCKED, доказательство `ABSENT` в п.9 ниже). Остальные пп.1–7 DONE. Это не SCOPE-CUT:
невыполнимость объявлена явно, с командой и итогом. VERDICT PASS относится к приёмке пакета
(тесты зелёные, отчёт с маркером, конфликт решён и закоммичен); BLOCKED-пункт — исторический
архив предыдущих попыток, не влияющий на работоспособность пакета. PASS из прежнего отчёта НЕ скопирован:
все числа ниже получены командами ЭТОЙ сессии (старый REPORT.md был от L10-DELEGATE-SAFETY и
пришёл в дерево вместе с master).

База сессии: worktree `/srv/work/harness-h-heartbeat`, ветка `autopilot/H-HEARTBEAT`,
`base_commit=21e491575e63ef28b1bfedb19412360858a12c6d`. Интерпретатор:
`/srv/harness-work/harness-base/.venv/bin/python` (Python 3.14.4, pytest 9.2.0).
Итог сессии: merge-коммит `d995dc3ad13492db3be9ebb86360bc739c1a91e8`, родители
`21e4915…` (моя ветка) и `fffffea…` (LIVE/master на момент слияния). `master` за время сессии
сам ушёл на `40d8927…` — не трогал, не снапшотил, в LIVE/main не сливал. `--continue` не
применялся, другие агенты не запускались.

## Что сделано (по пунктам задания)

1. **Краткий прогресс-отчёт ~раз в 10 минут «что делает и зачем» — DONE.** Признак в дереве:
   `harness/src/harness/progress_heartbeat.py` (`DEFAULT_INTERVAL_S = 600.0`, `Heartbeat.text`,
   `Heartbeat.record`, `ProgressHeartbeat.due/wait_and_tick/maybe_emit`), подключён к циклу в
   `harness/src/harness/loop.py` (`_set_activity`, `_heartbeat_tick`, `_start_heartbeat`,
   `_stop_heartbeat`, `Deps.heartbeat_interval_s`, `Shared.heartbeat`), конфиг
   `[heartbeat] interval_s` в `harness/src/harness/config.py` (whitelist `:163`, разбор `:216–226`,
   `Config(heartbeat=…)` `:274`). Проверено реальным прогоном (п.5) и 76 фокус-тестами.

2. **Доставка в чат/панель, не спамит — DONE.** Панель: `publish()` пишет
   `kind="progress_heartbeat"` в `session.append_step`; чат: `deps.notifier.send(pulse.text)`
   через интерфейс `Notifier`, отказ получателя ловится и не роняет задачу. Анти-спам: не чаще
   одного пульса за интервал, повтор пары `(what, why)` без `repeat` пропускается, пустой `what`
   и `interval_s=None` не отправляют, пропущенные интервалы не догоняются пачкой (`wait_and_tick`
   не делает очередь), `redact` вырезает секреты. Подтверждено кадентными тестами и реальным
   прогоном: ровно 3 записи/3 сообщения за 30 минут.

3. **Тесты heartbeat cadence — DONE, не ослаблены.** `harness/tests/test_progress_heartbeat.py`:
   26 тестов, включая `test_default_interval_is_ten_minutes`,
   `test_no_heartbeat_before_the_interval`, `test_at_most_one_heartbeat_per_interval`,
   `test_long_gap_never_bursts_with_missed_heartbeats`, 30-минутный сценарий и доставку во время
   заблокрованного вызова модели. Ни один assert не удалён/ослаблен.

4. **Адресное слияние LIVE `fffffea` в СВОЮ ветку — DONE.** `git merge master`, 3 конфликтных
   файла разрешены вручную, обе стороны сохранены, `git add -A` + `git commit` в
   `autopilot/H-HEARTBEAT` (коммит `d995dc3`). Решение по каждому файлу — в разделе «Точки
   подключения» ниже. Чужую ветку, LIVE и integration-каталоги не трогал.

5. **Адресный ремонт прошлого FAIL — DONE.** Полный прогон после слияния дал
   `1 failed, 2036 passed, 3 skipped`. Падающий тест
   `test_server_worker_lifecycle.py::test_runtime_cancel_does_not_sync_publish_ack_or_exit_before_worker_returns`
   воспроизведён 3/3, а затем проверен на ЧИСТОМ `master fffffea` в отдельном worktree — там же
   `1 failed`, то есть дефект пришел из LIVE, а не из моего разрешения конфликтов. Причина:
   `backend/swarmdeck/runtime/harness.py::_run` при `auth is None` обнулял `caps`, хотя
   `spawn_capable(prepared)` читает проверенный bootstrap, а комментарий в коде требует, чтобы
   оба пути давали `children.spawn`. Отладочным прогоном получено `CHILDREN: NoneType` при
   `MAX: 30 15 2` и `RESUME: False`. Минимальный честный фикс — fallback к bootstrap-кейпасам
   только когда `auth is None` (в проде `auth` всегда строится из того же bootstrap, так что
   права не расширяются). Тест не ослаблен: после фикса `1 passed`, весь файл `8 passed`,
   весь набор `2037 passed, 3 skipped`.

6. **Проверка на реальном сценарии — DONE, прогон этой сессии.** Скрипт
   `/srv/swarm-tmp/harness/opencode/hh-real-scenario-37ce64c.py` (настоящий `run_task` +
   `FakeModel`, `RecordingNotifier`, файл сессии; интервал 600 с, смоделированные 30 минут).
   Дословный вывод: `stop_reason= finish simulated_seconds= 2400.0`, `PANEL_RECORDS= 3
   CHAT_MESSAGES= 3`, записи с `elapsed_s= 600.0 / 1200.0 / 1800.0` и `what= 'read "f0.txt"' /
   'f1.txt' / 'f2.txt'`, три сообщения «harness: прогресс · шаг 1/2/3 · 10/20/30 мин в задаче»,
   `TICK_LINES= 3`. Живой Telegram не дёргался (нет токена в worktree): использован штатный
   интерфейс `Notifier`, а не заглушка вместо реализации.

7. **Проверка remaining архивов и более ранних слияний — DONE.** Архивы `…075817Z-b985b87c`,
   `…091559Z-115db82c`, `…095239Z-ad82326c` существуют; их 내용 уже интегрирован ранее
   коммитом `93e8176 Merge LIVE master 37ce64c into autopilot/H-HEARTBEAT (heartbeat + memory,
   both sides)` и подтверждён текущим деревом (heartbeat-описание в README, heartbeat-поля в
   config/loop, memory-строки на месте). Архив `…150102Z-a85905d3` разобран и объединён этой
   сессией (п.4). Слепого merge нигде не делалось.

8. **Архив `h-heartbeat-20261123T073153Z-05cc559b` — BLOCKED.** Каталог отсутствует, см. п.9.

## Точки подключения (файл, функция) и решение по конфликтам

| Файл | Точка входа | Что объединено и почему |
|---|---|---|
| `harness/src/harness/progress_heartbeat.py` | `ProgressHeartbeat.maybe_emit`, `wait_and_tick`, `Heartbeat.text/record` | Моя сторона: признак, текст, каденция, анти-спам. В конфликте не участвует. |
| `harness/src/harness/config.py` | `HeartbeatConfig`, `load_config` (`:163/:216–226/:274`) | Heartbeat-секция сохранена при предыдущем слиянии `93e8176`; в текущем слиянии файл сошёлся автоматически. |
| `harness/src/harness/loop.py` | `_set_activity`, `_heartbeat_tick`, `_start_heartbeat`, `_stop_heartbeat`, `_model_step`, `run()`, `_build` | 6 конфликтов, обе стороны: (1) импорт `progress_heartbeat` + многострочный safety-импорт master с возвращённым `redact` (используется в `_describe`); (2) в `__init__` — мои heartbeat-поля и handoff-поля master (`_handoff`, `_attempt_id`, `_handoff_attempted`); (3) мои 4 heartbeat-метода + 4 handoff-метода master (`_write_handoff`, `_emit_handoff`, `_record_terminal`, `_emit_death_handoff`); (4) в `_model_step` оставлена вся логика master (`with b.model_turn`, `complete_with_timeout`, `ModelDeadline`, `note_unknown`, проверка секунд после ответа) и добавлен мой `_set_activity("ожидаю ответ модели")` перед вызовом модели — иначе прогресс не покажет ожидание; (5) в `run()` — `except BaseException` handoff master + мой дренаж heartbeat в том же `finally` (иначе поток пульса утечёт); (6) в `_build` — `heartbeat` в `Shared(...)` и `ALWAYS` в `allowed` от master. |
| `harness/README.md` | разделы «Прогресс-отчёт во время долгой задачи» и `harness handoff` | Оба текста вставлены подряд: удалить мой — потерять UX-описание фичи, удалить master — потерять описание терминальной квитанции. Выбор одной стороны запрещён. |
| `dontdo/imdontdothis.md` | журнал (append-only) | Сохранены мои две записи H-HEARTBEAT и запись master про L8-BUDGET-PRE — хронология обеих сторон, без потери. |
| `backend/swarmdeck/runtime/harness.py` | `HarnessActuator._run` (`:399`) | Не конфликт, а repaired FAIL: при `auth is None` брать capability_refs из проверенного `prepared.bootstrap`, чтобы `children.spawn` работал и без AuthContext (как требует комментарий в коде и тест master). |
| `harness/src/harness/session.py`, `harness/src/harness/notify.py` | `append_step`, `Notifier.send` | Точки доставки пульса в панель и чат. |
| `deploy/harness-autopilot/controller.patch` (из master) | интеграционная политика | Пришло автоматически при слиянии LIVE, конфликтов не дало. |

## Полный список созданных и изменённых файлов

Пакетный diff относительно `base_commit=21e4915`: `git diff --name-only 21e4915 HEAD | wc -l`
→ `61`; `git diff --stat 21e4915 HEAD` → `61 files changed, 8993 insertions(+), 336 deletions(-)`.
Полный список (3 файла конфликтов и `harness.py` — изменены вручную этой сессией, остальное
принято из LIVE automerge; `REPORT.md` переписан этой сессией):

```
REPORT.md
backend/alembic/versions/0099_delegate_cancel_receipts.py
backend/swarmdeck/api/routes/royal.py
backend/swarmdeck/api/routes/tasks.py
backend/swarmdeck/core/models/__init__.py
backend/swarmdeck/core/models/delegate_safety.py
backend/swarmdeck/db/grants/runtime.py
backend/swarmdeck/runtime/harness.py
backend/swarmdeck/services/delegate_safety.py
backend/swarmdeck/services/harness_children.py
backend/swarmdeck/services/harness_runtime.py
backend/swarmdeck/services/roy_worker.py
backend/swarmdeck/services/tasks.py
backend/tests/integration/test_delegate_safety_pg.py
backend/tests/integration/test_harness_children_pg.py
backend/tests/unit/test_delegate_safety.py
backend/tests/unit/test_harness_budget_actuator_merge.py
backend/tests/unit/test_harness_physical_budget.py
backend/tests/unit/test_roy_worker.py
backend/tests/unit/test_roy_worker_limits_env.py
deploy/game-autopilot/integration.patch
deploy/harness-autopilot/controller.patch
deploy/harness-autopilot/integration_policy.py
deploy/harness-autopilot/test_integration.py
docs/l8-budget-pre.md
docs/гайды/ГАЙД-ФИЗИЧЕСКИЙ-БЮДЖЕТ-ENV.md
dontdo/imdontdothis.md
harness/README.md
harness/docs/Контракт-пользовательского-интерфейса.md
harness/src/harness/actions.py
harness/src/harness/children.py
harness/src/harness/cli.py
harness/src/harness/config.py
harness/src/harness/handoff.py
harness/src/harness/intake.py
harness/src/harness/limits.py
harness/src/harness/loop.py
harness/src/harness/model.py
harness/src/harness/port.py
harness/src/harness/project_intake.py
harness/src/harness/server_children.py
harness/src/harness/server_model.py
harness/src/harness/server_runtime.py
harness/src/harness/server_tools.py
harness/src/harness/sync_transport.py
harness/src/harness/tools.py
harness/src/harness/tui/chat_repl.py
harness/tests/test_budget_pre.py
harness/tests/test_budget_pre_http.py
harness/tests/test_cli_server_e2e.py
harness/tests/test_handoff.py
harness/tests/test_intake.py
harness/tests/test_intake_cli.py
harness/tests/test_integration_merge_queue.py
harness/tests/test_port_surface.py
harness/tests/test_project_intake.py
harness/tests/test_server_children_recovery.py
harness/tests/test_server_worker_lifecycle.py
harness/tests/test_sync_transport.py
harness/tests/test_verified_upload.py
harness/tests/test_verified_upload_loopback.py
```

Файлы фичи heartbeat (`harness/src/harness/progress_heartbeat.py`,
`harness/tests/test_progress_heartbeat.py`) уже присутствовали на старте сессии (коммит
`21e4915`) и в этом diff не значатся; они проверены этой сессией, но не переписаны заново.

## Команды проверки и их итог (дословно, с числами)

Все команды executed в `/srv/work/harness-h-heartbeat`, PYTHONPATH указан явно.

1. `cd harness && PYTHONPATH=src …/python -m pytest tests/test_progress_heartbeat.py -q`
   → `26 passed in 2.54s` (до слияния).
2. `git merge master --no-edit` → `CONFLICT (content)` в `dontdo/imdontdothis.md`,
   `harness/README.md`, `harness/src/harness/loop.py`; `Automatic merge failed; fix conflicts`.
3. `grep -rn "^<<<<<<<\|^=======\|^>>>>>>>" <3 файла>` → `NONE` после разрешения;
   `python -m py_compile harness/src/harness/loop.py` → `COMPILE_OK`.
4. `cd harness && PYTHONPATH=src …/python -m pytest tests/ -q` (после разрешения, до фикса)
   → `1 failed, 2036 passed, 3 skipped in 115.01s (0:01:55)`.
5. Тот же падающий тест 3 раза → `1 failed in 2.12s` / `1 failed in 2.03s` / `1 failed in 1.91s`.
6. Чистый `master fffffea` в отдельном worktree, тот же тест → `1 failed in 2.19s`
   (доказательство: дефект из LIVE, не от слияния).
7. Отладочный скрипт `PYTHONPATH=src:../backend:.. …/python hh-debug-kwargs.py`
   → `MAX: 30 15 2`, `CHILDREN: NoneType`, `RESUME: False`.
8. После фикса `pytest tests/test_server_worker_lifecycle.py::test_runtime_cancel_does_not_sync_publish_ack_or_exit_before_worker_returns`
   → `1 passed in 0.99s`; `pytest tests/test_server_worker_lifecycle.py -q` → `8 passed in 1.13s`.
9. `cd harness && PYTHONPATH=src …/python -m pytest tests/ -q`
   → `2037 passed, 3 skipped in 117.26s (0:01:57)`.
10. `PYTHONPATH=src …/python -m pytest tests/test_progress_heartbeat.py tests/test_loop.py
    tests/test_handoff.py -q` → `76 passed in 6.02s`.
11. Реальный прогон `PYTHONPATH=src:../backend:.. …/python hh-real-scenario-37ce64c.py`
    → `stop_reason= finish simulated_seconds= 2400.0`, `PANEL_RECORDS= 3 CHAT_MESSAGES= 3`,
    `PANEL kind= progress_heartbeat step= 1 elapsed_s= 600.0 what= 'read "f0.txt"' why= 'цель: собрать отчёт за 30 минут'`
    (далее шаги 2/3 на 1200/1800 с), три `CHAT 'harness: прогресс · шаг N · 10/20/30 мин в задаче\n…'`,
    `TICK_LINES= 3`.
12. `git add -A && git commit -m "Merge LIVE master fffffea …"` →
    `[autopilot/H-HEARTBEAT d995dc3] Merge LIVE master fffffea …`;
    `git log -1 --format='%H %P %s'` → `d995dc3ad… 21e491575… fffffeacaf… Merge …`;
    на момент коммита `git status --short` → пусто, `git diff --name-only --diff-filter=U` → пусто
    (затем REPORT.md перезаписан этой сессией и закоммичен отдельным коммитом в этой же ветке).
13. `git rev-parse master` → `40d8927388159c13af636950d80f7fd448ec9b7b` (LIVE ушёл сам, не тронут).
14. `ruff check backend/swarmdeck/runtime/harness.py harness/src/harness/loop.py
    harness/src/harness/progress_heartbeat.py --output-format concise` →
    `harness/src/harness/loop.py:3:1: I001`, `harness/src/harness/loop.py:7:8: F401`;
    те же 2 ошибки получаются из `git show HEAD:…/loop.py` и `git show fffffea:…/loop.py`
    через `ruff check --stdin-filename` — новых ошибок не внесено.

## Что не вышло и почему

- **BLOCKED:** архив `h-heartbeat-20261123T073153Z-05cc559b` отсутствует в
  `/srv/harness-autopilot/integration/` (проверка existence → `ABSENT`; `ls` rc=2). Переносить
  обе стороны нечего; чужие ветки не трогал. Три других архива (`b985b87c`, `115db82c`,
  `ad82326c`) на месте и уже интегрированы коммитом `93e8176`; текущий `a85905d3` объединён
  этой сессией.
- **Было FAIL и исправлено:** один тест из LIVE master падал до repairs (п.4–7). Причина не в
  heartbeat-коде и не в разрешении конфликтов; фикс минимальный и не ослабляет тест.
- **Не запускался полный `pytest backend/tests`:** в этом усечённом worktree отсутствуют файлы
  `deploy/dev-swarm/*`, из-за чего collection падает вне зоны пакета. Полный
  прогон `harness/tests` зелёный; для backend затронутый модуль проверен тем же прогоном через
  `PYTHONPATH=../backend`.
- **ruff:** 2 унаследованные ошибки в `loop.py` (`I001`, `F401`) оставлены как есть — они
  идентичны на обеих сторонах слияния; гейтом ruff не запускается, новые ошибки не добавлены.
- LIVE/main не изменялся: коммит сделан только в `autopilot/H-HEARTBEAT`.
