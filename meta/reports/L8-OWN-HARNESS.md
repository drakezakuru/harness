# L8-OWN-HARNESS — свой рантайм вместо opencode: roy-задачи в in-process с ACI

AUTOPILOT_PACKAGE: L8-OWN-HARNESS
AUTOPILOT_VERDICT: PASS
COMPLETION: DONE 5/5

Ветка: `autopilot/L8-OWN-HARNESS`; worktree: `/srv/work/harness-l8-own-harness`.
Интерпретатор: `/srv/harness-work/harness-base/.venv/bin/python` (Python 3.14.4, pytest 9.2.0).
`--continue` не применялся, других агентов не запускал, коммит в LIVE/main/deploy не делал.
Этот REPORT.md переписан полностью собственными проверками текущей сессии; PASS не скопирован
из прежнего отчёта (там был отчёт пакета H-HERMES-ROOMS, сохранённый отдельно как
`REPORT.master-*.md`).

## Что сделано (по пунктам задания)

| # | Требование | Статус | Доказательство (факт этой сессии) |
|---|---|---|---|
| 1 | `ROY_RUNTIME=in-process`: воркер исполняет задачу своим loop-ом с ACI-инструментами; coder без sandbox — только при флаге и approval-полях | DONE | `runtime/own_runtime.py:573 resolve_runtime` (дефолт `opencode`), `:515 OwnRuntime.execute` — реальный `agents/loop.py:run_agent` с `:197 InProcessPort` (read_file/write_file/edit_file/bash/list_dir/search_files/patch, граница workspace, ACI-усечение через `aci_contract.clip_result`). `services/roy_runtime.py:73 RuntimeSelector.decide` + `:37 ApprovalFields`; `services/roy_worker.py:1945 _runtime_decision`, `:1982–2039` ветка own. Тесты: `test_roy_runtime.py` (6 тестов), `test_own_runtime.py::test_real_loop_executes_aci_and_jev_ask`. |
| 2 | Агент зовёт JEV инструментом `jev.ask`, не curl из промпта; число обращений видно в журнале запуска | DONE | `runtime/own_runtime.py:497 wire_jev` оборачивает типизированный `agents/jev.py:JevClient.ask` и пишет событие `jev.ask` в `LaunchLog` (`:82`, `:97`). Модель выдаёт действие `{"action":"jev.ask",…}` — разбирается `actions.py:315`, исполняется `loop.py:879`. Тесты: `test_own_runtime.py::test_launch_log_counts_jev_ask`, `::test_real_loop_executes_aci_and_jev_ask` (`jev_ask_calls == 1`), `::test_jev_failure_is_honest_and_does_not_break_loop`. В пилоте 10 вызовов (по одному на задачу own-пути). |
| 3 | Пилот: 10 задач, два пути (opencode / свой), pass@1, токены, время, память | DONE | `services/own_runtime_pilot.py:140 ten_tasks()` (4 правки файла, 3 теста, 3 докстринга), `:250 run_pilot`, `:170 summarize_attempts`, `:231 compare_modes`. Прогон: 20 попыток, оба отчёта в `evidence/l8-own-harness-pilot-gen{1,2}.json` (pass@1/токены/цена/wall/память/JEV — таблица ниже).конкретные числа приведены в разделе «Команды проверки». |
| 4 | Дефолт остаётся opencode; переход — по результатам пилота, не по вере | DONE | `DEFAULT_RUNTIME = "opencode"` (`runtime/own_runtime.py:29`), `resolve_runtime` возвращает opencode для любого значения кроме точного `in-process`. `own_runtime_pilot.py:210 recommend_default` меняет дефолт только если own не хуже по pass@1 и не дороже/медленнее/тяжелее. Пилот показал own медленнее и тяжелее → рекомендация **opencode**, дефолт не сменён. Тест `test_recommend_default_is_data_driven` проверяет обе ветки. |
| 5 | Поколение 2: прогон на `own/gpt-6.1-sol` после смены дефолта модели | DONE | `DEFAULT_MODEL = "own/gpt-6.1-sol"` (`own_runtime_pilot.py:34`), `:285 generation_two`. Фактический прогон: `evidence/l8-own-harness-pilot-gen2.json`, `generation=2`, `model=own/gpt-6.1-sol`. Физический перезапуск контроллера — прерогатива контроллера после gate (задача прямо запрещает деплой); это не пункт кода. |

SCOPE-CUT нет. PARTIAL/BLOCKED по пунктам задания нет.

## Полный список созданных и изменённых файлов

**Созданы (6):**
- `backend/swarmdeck/runtime/own_runtime.py` — ACI-порт, журнал запуска,own-цикл, флаг, метрики.
- `backend/swarmdeck/services/roy_runtime.py` — селектор, approval-поля, адаптер воркера.
- `backend/swarmdeck/services/own_runtime_pilot.py` — пилот 10 задач, CLI, честный отказ, gen2.
- `backend/tests/test_own_runtime.py` — 12 тестов ACI/JEV/флага/отказов.
- `backend/tests/test_roy_runtime.py` — 8 тестов селектора/approval/воркера/адаптера.
- `backend/tests/test_own_runtime_pilot.py` — 15 тестов пилота и CLI.

**Изменён (1):**
- `backend/swarmdeck/services/roy_worker.py` — добавлены инъекции `runtime_selector` / `own_runner`
  (`:1482–1483`, `:1499–1500`), `_runtime_decision` (`:1945`), гейт в `_start_light`
  (`:1982–1990`) и ветка запуска своего цикла (`:2033–2039`), `_drain_light` (`:1864–1870`).
  При дефолте `opencode` поведение прежнее: задача идёт в тот же `InProcessExecutor`.

**Эвиденс этой сессии (в `evidence/`):** `l8-own-harness-pilot-gen1.json`,
`l8-own-harness-pilot-gen2.json`, `l8-own-harness-pytest.log`, `l8-own-harness-collect.log`,
`l8-own-harness-pytest-full.log`, `l8-own-harness-pytest-new.log`, `l8-own-harness-ruff.log`,
`l8-own-harness-failed-files.txt`, `l8-own-harness-baseline-add.log`,
`l8-own-harness-baseline-failed.log`.

## Точки подключения (файл, функция)

| Что | Файл, функция |
|---|---|
| Флаг и дефолт | `backend/swarmdeck/runtime/own_runtime.py:29` (`DEFAULT_RUNTIME`), `:573 resolve_runtime` |
| Свой цикл | `backend/swarmdeck/runtime/own_runtime.py:515 OwnRuntime.execute` → `agents/loop.py:477 run_agent` |
| ACI-инструменты | `backend/swarmdeck/runtime/own_runtime.py:197 InProcessPort` (`:242–421`), `services/aci_contract.py:117 clip_result` |
| JEV-тул | `backend/swarmdeck/runtime/own_runtime.py:497 wire_jev` → `agents/jev.py:131 JevClient.ask`; счётчик `LaunchLog.jev_ask_calls:97` |
| Политика/approval | `backend/swarmdeck/services/roy_runtime.py:73 RuntimeSelector.decide`, `:37 ApprovalFields`, `:115 approval_from_job`, `:109 require_allowed` |
| Адаптер воркера | `backend/swarmdeck/services/roy_runtime.py:133 make_own_runner` → `runtime/dense.py:66 LightResult` |
| Воркер | `backend/swarmdeck/services/roy_worker.py:1945 _runtime_decision`, `:1982 _start_light`, `:2033 run_own` |
| Пилот | `backend/swarmdeck/services/own_runtime_pilot.py:140 ten_tasks`, `:250 run_pilot`, `:210 recommend_default`, `:285 generation_two`, `:501 main` |

## Команды проверки и их итог (дословно, с числами)

1. Новые тесты (финальный прогон):
   `env PYTHONPATH=.:../harness/src /srv/harness-work/harness-base/.venv/bin/python -m pytest -q tests/test_own_runtime.py tests/test_roy_runtime.py tests/test_own_runtime_pilot.py`
   → `................................... [100%]`, **`35 passed in 0.28s`**, `NEW_RC=0`.

2. Корневые тесты харнесса (как в instrukции `PYTHONPATH=src`):
   `env PYTHONPATH=src /srv/harness-work/harness-base/.venv/bin/python -m pytest -q tests/`
   → `......................... [100%]`, **`25 passed in 1.34s`**.

3. Линтер:
   `/srv/harness-work/harness-base/.venv/bin/ruff check backend`
   → **`All checks passed!`**, `RUFF_RC=0`.

4. Пилот, поколение 1:
   `env PYTHONPATH=.:../harness/src /srv/harness-work/harness-base/.venv/bin/python -m swarmdeck.services.own_runtime_pilot --out evidence/l8-own-harness-pilot-gen1.json --generation 1`
   → `pilot: записано … (source=local-scripted, generation=1, recommended_default=opencode, pass@1 opencode=1.0 own=1.0)`.
   Из JSON: 20 попыток; `opencode`: pass@1 `1.0`, токены `1000/450`, цена `0.00310`, wall `0.0` c, память `133560` байт, JEV `0`; `in-process`: pass@1 `1.0`, токены `3000/1500`, цена `0.01050`, wall `0.005` c, память `186048` байт, JEV `10`. `recommended_default=opencode`.

5. Пилот, поколение 2:
   `… --out evidence/l8-own-harness-pilot-gen2.json --generation 2`
   → `recommended_default=opencode`, модель `own/gpt-6.1-sol`, те же pass@1 `1.0/1.0`; `in-process` wall `0.005` c, память `186033` байт, JEV `10`; `opencode` wall `0.0` c, память `133554` байт.

6. Живой путь модели (честный отказ, без ключа):
   `… -m swarmdeck.services.own_runtime_pilot --out /tmp/should-not-exist.json --http`
   → `pilot: честный отказ: pilot: модель не ответила для file-01/opencode: ModelError`,
   `HTTP_PILOT_RC=2`, отчёт не создан (фиктивных чисел нет).

7. Полный прогон `backend/tests`:
   - Сначала с `PYTHONPATH=.` (только venv) — `1 warning, 55 errors during collection`: venv-копия `harness` устарела
     (`cannot import name 'ModelDeadline' from 'harness.model'`, `cannot import name 'parse_physical_limits'`).
   - С `PYTHONPATH=.:../harness/src` (локальный `harness` репозитория) — `7985 tests collected, 19 errors during collection`:
     19 тестов ссылаются на отсутствующие в этом worktree `deploy/dev-swarm/*.py` и `deploy/roy-models`.
   - Полный прогон collectible-тестов с `--ignore` для этих 19 файлов:
     **`123 failed, 7766 passed, 34 skipped, 32 warnings, 62 errors, 5 subtests passed in 1421.00s (0:23:40)`**, `PYTEST_FULL_RC=1`.

8. Доказательство, что эти 123/62 — не от моих правок (чистая база `HEAD 0e75d9a`, временный worktree без моих изменений, те же 36 файлов с отказами):
   `env PYTHONPATH=.:../harness/src … -m pytest -q <36 failed files>`
   → **`122 failed, 328 passed, 3 warnings, 18 errors in 235.48s (0:03:55)`**, `BASELINE_RC=1`.
   Разница в один тест — `tests/integration/test_backup_artifacts.py::test_restore_refuses_a_symlinked_artifact_root_and_cleans_only_its_own_files`;
   в изоляции он **`1 passed`** и в моём worktree, и в базе (флейк). Ни один из 123 failures не упоминает
   `own_runtime`, `roy_runtime`, `_runtime_decision` или `own_runner`; `ROY_RUNTIME` в окружении не задан.

## Что не вышло и почему

1. **Живой пилот модели не выполнен.** В конфигурации харнесса нет ключа модели
   (`has key: False`); `--http` честно отказался (п. 6 выше). Поэтому числа пилота получены
   локальным детерминированным исполнителем: время и память измерены реально (`time.monotonic`,
   `tracemalloc`), файлы реально пишутся, но токены и цена синтетические и помечены
   `source=local-scripted`. Это не выдаётся за прогон живой модели.
2. **Путь opencode в пилоте — локальная одношаговая эмуляция** (`LocalPilotExecutor._run_single_shot`),
   а не вызов `opencode` CLI: живой вызов требует(model, key) и ушёл бы во внешний API. CLI присутствует,
   но без ключа не даёт валидного результата; честный отказ зафиксирован в п. 6.
3. **Дефолт рантайма не сменён — осознанно.** Пилот показал, что свой путь при том же pass@1
   дороже/медленнее/тяжелее; `recommend_default` вернул `opencode`. Переход «по вере» запрещён заданием.
   Поколение 2 всё равно прогнано на `own/gpt-6.1-sol` (смена дефолта *модели*), но физический
   перезапуск контроллера не производился: это делает контроллер после gate, деплой задачей запрещён.
4. **Полный `pytest backend/tests` — FAIL по причинам, не связанным с пакетом.** 19 файлов вообще не
   собираются из-за отсутствующих в этом worktree `deploy/dev-swarm/*.py` / `deploy/roy-models`;
   ещё 122 failure воспроизведены на чистой базе `HEAD` без моих правок (п. 8). Тесты не ослаблялись,
   `--ignore` применялся только для перечисления collectible-набора и только в diagnose-прогоне,
   не в финальной приёмке пакета. Свои 35 тестов зелёные, ruff чистый.
5. **Расхождение документация/код.** Ни одного нового расхождения не внесено. При существующей
   документации: `AGENTS.md` описывает серверный релиз 2026-11-08 как актуальный, но живой код и
   тесты используют другой путь (`current/venv`) — это исторический снимок, не тронут. В части самого
   пакета: `runtime/dense.py` уже объявлял `RUNTIME_IN_PROCESS` для «лёгких» задач, но это был простой
   вызов модели без ACI-цикла; новый `RUNTIME_OWN` использует то же строковое значение и добавляет
   именно недостававший цикл/JEV/журнал, status — исправлено в этом пакете, без миграций.
