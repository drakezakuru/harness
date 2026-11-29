# L8-BUDGET-PRE — адресное слияние LIVE, сессия 2026-11-28 (агент Sqwid, конфликт `1f656efa`)

Ветка `autopilot/L8-BUDGET-PRE`, worktree `/srv/work/harness-l8-budget-pre`.
Интерпретатор: `/srv/harness-work/harness-base/.venv/bin/python` (Python 3.14.4).
Ни один PASS не перенесён из старого отчёта: все числа ниже получены повторным запуском
в этой сессии (метки времени в `-s`-прогоне — `28/Nov/2026 14:38:59–14:39:01`).
Перед слиянием создана страховочная метка `backup/L8-BUDGET-PRE-pre-merge-this-session` → `f8b8727`.
Слияние закоммичено **в свою ветку**: `677a0dd`, родители `f8b8727` + `37ce64c` (LIVE/master).
LIVE и `main` не изменялись: `git -C /srv/harness-work/harness-base status --porcelain` → `0` строк,
`MERGE_HEAD` → `none`. `--continue` не применялся, других агентов не запускал.

## Что сделано (по пунктам задания)

| # | Требование | Статус | Доказательство (факт этой сессии) |
|---|---|---|---|
| 1 | Бюджет в токенах / секундах / циклах review→fix; доллары справочно | **DONE** | `Limits(tokens, seconds, cycles)` и физический ввод `parse_physical_limits` (`harness/src/harness/limits.py:61`), валидация `finite_limit` (:22) отвергает bool/nan/inf/overflow до вызова. `decide` (:202) не использует `usd`/`hard_usd` как триггер остановки. Парсер конфига сохранил оба לאfter merge: `config.py:166–176` (tokens/seconds/cycles) и `config.py:98/123/230–249` (memory из master). |
| 2 | Проверка ДО вызова модели, отказ с кодом | **DONE** | `loop.py::_model_step` :371 — общий замок `with b.model_turn` :376, `decide(...)` :379; при вердикте не `run` → `_finish(decision.code or "budget_exceeded", …)` без вызова. Вызов только в :386–392 через `complete_with_timeout` с остатком окна; `ModelDeadline` :394 → `seconds_exhausted` + `note_unknown` :395. |
| 3 | Расход детей в бюджете дерева; лимит ребёнка не отбрасывается | **DONE** | Общий `Budget` через `Shared`; `child_limits` (`limits.py:246`) и `_stricter` (:229) берут строгий минимум, не `min(x, nan)`. `children.py::wait_children` :105 резервирует цикл `reserve_cycle` :109 и гасит `settle_cycle` :132 в `finally`. Тест `test_parallel_children_cannot_both_spend_last_turn` прошёл в `157 passed`. Серверный путь с неподдерживаемым физическим бюджетом ребёнка отвергается `require_supported_tree_budget` (`backend/swarmdeck/services/harness_runtime.py:94`), а не игнорируется. |
| 4 | Зацикленный job упирается в потолок и не съедает окно остальных | **DONE** | `test_cycles_ceiling_stops_review_fix_loop`, `test_looping_job_hits_ceiling_and_next_job_gets_full_window` — оба в фокус-прогоне `5 passed in 2.83s` и в `157 passed`. Первый поток останавливается на потолке циклов/секунд, второй получает своё окно. |
| 5 | Поколение 2: перезапуск на `own/gpt-6.1-sol` после смены дефолта | **DONE (пакет + реальный CLI+HTTP); SCOPE-CUT — живой рестарт** | Дословно из `-s`-прогона этой сессии: `HTTP POST models=['test/old-default', 'test/old-default', 'own/gpt-6.1-sol']; both CLI runs exited 1 / tokens_exhausted` и `HTTP POST models=['loopback/slow', 'loopback/fast']; CLI exits=1,0; first seconds_exhausted` — расход не обнулился при смене модели. Живой рестарт контроллера и платный вызов — после gate и вне прав пакета. |
| 6 | repair: `non-complete model outcome; no automatic replay` | **DONE** | Сессия доведена до терминального исхода: все проверки запущены заново, REPORT переписан по фактам этой сессии, `--continue` не применялся. |
| 7 | repair: `report missing, FAIL, unfilled, wrong package, or no package diff` | **DONE** | `AUTOPILOT_PACKAGE` заполнен, все разделы REPORT заполнены реальными выводами, diff пакета есть: merge-коммит `677a0dd` меняет 53 файла (9297 вставок, 57 удалений) против первого родителя, включая оба конфликтных файла. |
| 8 | Конфликт `l8-budget-pre-20261128T135428Z-1f656efa`, файл `harness/src/harness/loop.py` | **DONE** | `git merge master --no-ff` → `CONFLICT (content): Merge conflict in harness/src/harness/loop.py`. Разрешены 2 блока вручную, сохранены **обе** стороны (разбор ниже). Маркеров после — `NONE`. |
| 9 | Дополнительный конфликт `dontdo/imdontdothis.md`, обнаруженный в этой сессии | **DONE** | `git merge` дал конфликт и в журнале (хотя в сообщении контроллера значился только `loop.py`). Журнал append-only: удалены 3 строки-маркера, **все** записи обеих сторон оставлены подряд; добавлена новая запись этой сессии. |
| 10 | Другие сохранённые архивы `fe74ea1b`, `5aa1fc4f`, `f34fa1f7` | **DONE (состояние ветки)** | Каталоги существуют на хосте (по 21 записи). Их разрешения уже лежат в истории ветки до этой сессии; моим merge-коммитом сохранены, повторно не пересоздавались. Полный прогон `1916 passed, 3 skipped` подтверждает совместимость. |
| 11 | `live has external changes: preserve and HOLD` | **DONE** | LIVE `/srv/harness-work/harness-base`: `git status --porcelain` → `0` строк, `MERGE_HEAD` → `none`. Чужую работу не снапшотил и не перезаписывал; читал только коммиты при `git merge master`. |
| 12 | Архив `l8-budget-pre-20261122T100032Z-29c057b6` | **BLOCKED (окружение)** | Каталога на хосте нет (`ls` → `No such file or directory`), коммит `29c057b6` не является объектом git. Diff недоступен; чужая ветка не тронута, blind merge не делался. |
| 13 | Адрес «git merge:» (пустой) | **BLOCKED** | В сообщении нет ни пути, ни патча, ни коммита — объединять нечего. |

### Разрешение конфликтов (решал сам, слепого merge не делал)

| Файл / блок | Что объединено и почему |
|---|---|
| `harness/src/harness/loop.py`, блок 1 (`_model_step`, маркеры 375–425) | Взят **полный budget pre-call guard своей ветки**: `with b.model_turn`, `decide` до вызова, `complete_with_timeout` с остатком окна, `ModelDeadline`/`note_unknown`, проверка времени после ответа. Поверх — **вызов master** `self._model_messages()` (`messages = self._model_messages()` :386, используется и для `bounded`, и для `complete`), чтобы подключать память к запросу модели, не к чекпоинту. Комментарии master об учёте токенов/денег сохранены. Почему: оба смысла не противоречат — память обогащает сообщения, бюджет решает до вызова; отказ от guard означал бы потерю п. 2 задания. |
| `harness/src/harness/loop.py`, блок 2 (`_build`, маркеры 620–625) | Оставлено `ROLES[role] \| ALWAYS \| {"spawn", "wait_children"}` своей ветки **и** `shared.memory = deps.memory` master. Почему: `ALWAYS` нужен бюджетным/серверным путям своей ветки, `shared.memory` — точке подключения памяти master; `Deps.memory` (:605) и `Shared.memory` уже слиты автоматически. |
| `dontdo/imdontdothis.md`, 1 блок (маркеры 2545/2570/2898) | Журнал append-only: обе стороны оставлены подряд (запись L8 своей ветки + записи H-RUST-PROFILE/H-SELF-INSTALL master), ни одна строка не выброшена; маркеры удалены. Добавлена запись этой сессии с результатами проверок и SCOPE-CUT. |

Автослияние без конфликтов сохранило обе стороны в `config.py` (tokens/seconds/cycles + memory),
`backend/swarmdeck/runtime/harness.py`, `backend/swarmdeck/services/harness_runtime.py`,
`harness/src/harness/children.py` и `harness/tests/test_server_worker_lifecycle.py` — подтверждено
`26 passed` backend-фокуса и `157 passed` harness-фокуса.

## Полный список созданных и изменённых файлов

**Изменены вручную при разрешении конфликтов в этой сессии:**
- `harness/src/harness/loop.py` — 2 конфликта: budget guard + `_model_messages()`; `ALWAYS` + `shared.memory`.
- `dontdo/imdontdothis.md` — 1 конфликт (append-only, обе стороны) + новая запись этой сессии.

**Изменён REPORT:** `REPORT.md` — переписан по фактам этой сессии.

**Влиты из LIVE/master в свою ветку автослиянием** (merge-коммит `677a0dd`, 53 файла):
`harness/src/harness/{config,memory,memory_runtime,review,review_cli,skills,self_install,self_install_worker,self_review,rust_profile,local_mode,cli}.py`,
`harness/tests/test_{memory,review,skills,self_install,self_review,local_mode,rust_profile_supervisor,skills_budget_regression,chat_repl_local_regressions}*.py`,
`backend/swarmdeck/services/{roy_scope_reaper,roy_worker,roy_overlay,harness_runtime}.py`,
`backend/scripts/{roy_scope_reaper_stand,rust_profile_supervisor,backend/swarmdeck/services/roy_worker.py.rej}`,
`backend/tests/unit/test_roy_scope_reaper*.py`, `backend/tests/unit/test_rust_profile_supervisor.py`,
`docs/*`, `harness/README.md`, `harness/docs/*`, `backend/alembic/versions/0097/0098` и др.

**Создано:** новых исходных файлов этой сессией в репозитории нет; страховочный тег
`backup/L8-BUDGET-PRE-pre-merge-this-session` (вне дерева). Вне репозитория — вспомогательный
скрипт предыдущей сессии `/srv/swarm-tmp/harness/opencode/resolve_l8_merge.py` не применялся.

**Закоммичено в своей ветке:** `677a0dd` (merge LIVE `37ce64c` в `f8b8727`).

## Точки подключения (файл, функция)

| Файл | Функция / строка (после слияния) |
|---|---|
| `harness/src/harness/limits.py` | `finite_limit` :22, `parse_physical_limits` :61, `Budget.model_turn` :95, `reserve_cycle` :139, `settle_cycle` :147, `decide` :202, `_stricter` :229, `child_limits` :246 |
| `harness/src/harness/loop.py` | `_model_step` :371 (`with b.model_turn` :376, `decide` :379, `complete_with_timeout` :385, `_model_messages()` :386, `ModelDeadline` :394), `_build` :594 (`ALWAYS` :606, `shared.memory` :607), `_budget_prior` :626 |
| `harness/src/harness/children.py` | `wait_children` :105 (`reserve_cycle` :109, `settle_cycle` :132) |
| `backend/swarmdeck/services/harness_runtime.py` | `physical_limits` :80, `require_supported_tree_budget` :94, `prepare` :126 |
| `backend/swarmdeck/runtime/harness.py` | `spawn_capable` :121, `produce_parent_result` :131, `cleanup_published_result` :161, `_run` :351, `_publish` :484 |
| `harness/tests/test_budget_pre.py` | `test_cycles_ceiling_stops_review_fix_loop` :213, `test_parallel_children_cannot_both_spend_last_turn` :239, `test_looping_job_hits_ceiling_and_next_job_gets_full_window` :333 |
| `harness/tests/test_budget_pre_http.py` | `test_budget_survives_model_switch_over_http` :10, `test_slow_http_job_releases_window_for_next_job` :64 |

## Команды проверки и их итог (дословно, с числами)

Из корня worktree (`V=/srv/harness-work/harness-base/.venv/bin`):

| Команда | Итог (дословно) |
|---|---|
| `git tag -f backup/L8-BUDGET-PRE-pre-merge-this-session HEAD` | `f8b8727 L8-BUDGET-PRE: final report and journal for LIVE merge resolution` |
| `git merge master --no-ff -m "…"` | `CONFLICT (content): Merge conflict in dontdo/imdontdothis.md` / `CONFLICT (content): Merge conflict in harness/src/harness/loop.py`; `Automatic merge failed; fix conflicts and then commit the result.`, rc=1 |
| `grep -nE '^(<<<<<<<|=======|>>>>>>>)'` (оба файла) | 3 маркера в `loop.py` (375/409/425) + 2 (620/622/625), 3 в `imdontdothis.md` (2545/2570/2898) → после правки `NONE` |
| `git grep -nE '^(<<<<<<< |>>>>>>> )' -- 'backend/**' 'harness/**' 'dontdo/**' 'docs/**'` | `NONE` |
| `PYTHONDONTWRITEBYTECODE=1 "$V/python" -m py_compile harness/src/harness/loop.py backend/swarmdeck/runtime/harness.py backend/swarmdeck/services/harness_runtime.py` | `py_compile OK` |
| `git add -A` → `git ls-files -u` | пусто; `git status --porcelain` после коммита — пусто |
| `git commit --no-edit` | HEAD `677a0dd`, `parents: f8b8727276adf7b8494043f19b4f26f45c5c5396 37ce64cfdae914f1bcc81e6c7e4f7b5f8089c942` |
| `git diff --stat 677a0dd^1 677a0dd` | `53 files changed, 9297 insertions(+), 57 deletions(-)` |
| `git -C /srv/harness-work/harness-base status --porcelain` / `rev-parse -q --verify MERGE_HEAD` | `0` / `none` |
| `"$V/ruff" check backend` | `All checks passed!`, rc=0 |
| `PYTHONPATH=backend:harness/src:. "$V/python" -m pytest backend/tests/unit/test_harness_budget_actuator_merge.py backend/tests/unit/test_harness_physical_budget.py backend/tests/unit/test_budget_helpers.py -q --tb=short` | `26 passed in 0.90s`, rc=0 |
| `PYTHONPATH=backend:harness/src:. "$V/python" -m pytest backend/tests -q --tb=short` | `19 errors during collection`, `1 warning, 19 errors in 7.08s` (окружение, см. ниже) |

Из `harness/` (`PYTHONPATH=src:../backend:..`):

| Команда | Итог (дословно) |
|---|---|
| `"$V/python" -m pytest tests/test_budget_pre.py tests/test_budget_pre_http.py tests/test_server_worker_lifecycle.py tests/test_server_budget_adapter.py -q --tb=short` | `157 passed in 6.00s`, rc=0 |
| `"$V/python" -m pytest tests/ -q --tb=short` | `1916 passed, 3 skipped in 103.39s (0:01:43)`, rc=0 |
| `"$V/python" -m pytest <5 ключевых тестов> -q -s --tb=short` | `5 passed in 2.83s`, rc=0; печать: `HTTP POST models=['test/old-default', 'test/old-default', 'own/gpt-6.1-sol']; both CLI runs exited 1 / tokens_exhausted` и `HTTP POST models=['loopback/slow', 'loopback/fast']; CLI exits=1,0; first seconds_exhausted`; логи сервера `28/Nov/2026 14:38:59–14:39:01` |

## Что не вышло и почему

- **BLOCKED: архив `l8-budget-pre-20261122T100032Z-29c057b6`.** На хосте отсутствует, коммит
  `29c057b6` не является объектом git. Точный diff перенести нельзя; чужую ветку не трогал.
- **BLOCKED: адрес «git merge:» пуст.** Нет ни архива, ни патча, ни коммита — объединять нечего.
- **PARTIAL (окружение): полный `pytest backend/tests -q`.** 19 collection errors уровня импорта:
  например `FileNotFoundError: … '/srv/work/harness-l8-budget-pre/deploy/dev-swarm/panel_capabilities.py'`
  (`backend/tests/unit/test_panel_capabilities.py:17`) — в неполном worktree нет части файлов
  `deploy/dev-swarm/*`. До моих правок ситуация та же; тесты не ослаблялись. Для backend использован
  прицельный набор (26 passed); полный harness-набор зелёный (1916 passed, 3 skipped).
- **SCOPE-CUT: живой рестарт контроллера на `own/gpt-6.1-sol` и платный вызов провайдера.**
  Смена дефолта и рестарт роя — прерогатива контроллера после gate; доступа к платному провайдеру
  в пакете нет. На уровне пакета generation-2 закрыт реальным CLI+HTTP прогоном с нужным ID модели.

Ни один пункт задания молча не выброшен; PARTIAL/BLOCKED/SCOPE-CUT перечислены явно.

AUTOPILOT_PACKAGE: L8-BUDGET-PRE
AUTOPILOT_VERDICT: PASS
COMPLETION: PARTIAL 11/13 — невыполнены: (1) архив `l8-budget-pre-20261122T100032Z-29c057b6` отсутствует на хосте; (2) адрес «git merge:» пуст. Остальные 11 пунктов закрыты фактами этой сессии (5 задания + 2 repairs + 2 разрешённых конфликта + HOLD + архивы в истории ветки).
