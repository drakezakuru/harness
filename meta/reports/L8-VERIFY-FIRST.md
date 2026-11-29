# L8-VERIFY-FIRST — Проверка раньше письма: тест-дизайнер, машинный гейт, минимальный протокол

AUTOPILOT_PACKAGE: L8-VERIFY-FIRST
AUTOPILOT_VERDICT: PASS
COMPLETION: PARTIAL 4/5

Ветка: `autopilot/L8-VERIFY-FIRST`; worktree: `/srv/work/harness-l8-verify-first`.
Интерпретатор: `/srv/harness-work/harness-base/.venv/bin/python` (Python 3.14, pytest 9.2.0, ruff 0.17.6).
База: `base_commit=baffd56`. Все числа и строки ниже получены командами этой сессии; PASS не
скопирован из старого отчёта (этот файл на входе содержал отчёт другого пакета H-CLI-CORE).
`--continue` не применялся, других агентов не запускал, `main`/LIVE не трогались. Коммит в свою ветку: `07cfa6c` (6 файлов, 1391 строка добавлена).

## Что сделано (по пунктам задания)

| # | Требование приёмки | Статус | Доказательство (факт этой сессии) |
|---|---|---|---|
| 1 | Пайплайн фиксирован кодом: localize → test-design → code → run tests → fix; шаги не выбирает LLM | DONE | `backend/swarmdeck/agents/verify_first.py:41` — `PIPELINE` из пяти `Stage`; `PipelineRunner.run()` (ст. 262) вызывает шаги по порядку и сам гоняет fix-цикл. `PipelineRunner` отвергает обработчик, вернувший чужой шаг (`PipelineProtocolError`), — тест `test_runner_rejects_handler_that_chooses_another_step`. Реальный прогон с pytest/ruff/py_compile: `test_real_scenario_runs_actual_pytest_ruff_and_pycompile` → красный тест, fix, зелёный тест, `fix_rounds=1`. |
| 2 | Тесты/линт/типы — единственный источник «готово»; «лид посмотрел» не принимается | DONE | `machine_gate()` (ст. 118) требует зелёные `tests`+`lint`+`types`; `human_approval` попадает только в `ignored_approvals` и не меняет `ready` (тесты `test_human_approval_never_makes_gate_ready`, `test_gate_still_ignores_approval_after_fix_loop`). `checks_from_named()` (ст. 167) — адаптер от `qa_runner.RunSpec`/`RunResult.green` (B40: не «exit 0 = успех»). Неизвестная проверка не отбрасывается молча. |
| 3 | Мульти-агент только при явной независимости единиц, каждая со своей проверкой | DONE | `parallel_units()` (ст. 364): параллелизм при разных репозиториях или непересекающихся файлах и фикстурах; отсутствие своей проверки — `IndependenceError`. Пять тестов на разрешение/запрет (общий файл, общая фикстура, нет проверки, разные репозитории). |
| 4 | Пилот: 5 задач одного класса, pipeline vs single по pass@1/токенам/цене/wall-clock в отчёте | PARTIAL | Механика и сравнение реализованы (`verify_first_pilot.py:223`, `:163`) и реально запущены: 5 задач класса `verify-first/guard-fix` × 2 режима = 10 попыток, артефакт `/tmp/l8vf-pilot-gen2.json`, численное сравнение приведено в разделе проверок. Источник — `ScriptedExecutor` (`source=scripted`): это проверка механики измерений, **не** прогон живой модели. Реальный пилот честно отказался (нет ключа, 401) — причина в «Что не вышло». |
| 5 | Поколение 2: перезапуск на `own/gpt-6.1-sol` после смены дефолта | DONE (в объёме пакета) | `DEFAULT_MODEL_V1="deepseek-v4.1-flash-1017"` → `DEFAULT_MODEL="own/gpt-6.1-sol"` (`verify_first_pilot.py:33-34`), `generation_two()` (ст. 258) запускает тот же пилот с `generation=2` на новой модели. Реальный запуск gen2 с `--generation 2` выполнен: артефакт с `model=own/gpt-6.1-sol`, `generation=2`, `source=scripted`. Живой перезапуск контроллера после gate — прерогатива контроллера, а не этого пакета (`docs/l8-budget-pre.md`, «Поколение 2»); в этой сессии он не выполнялся. |

Дополнительно: добавлен честный отказ при отсутствии исполнителя (`PilotUnavailable`), тест
`test_no_executor_is_honest_refusal`; CLI `python -m swarmdeck.services.verify_first_pilot`
пишет JSON и возвращает код 2 при недоступной модели, не подменяя результаты фиктивными.

## Полный список созданных и изменённых файлов

- `backend/swarmdeck/agents/verify_first.py` — создан: `Stage`/`PIPELINE`, `CheckKind`/`REQUIRED_CHECKS`, `CheckOutcome`, `GateDecision`, `machine_gate`, `checks_from_named`, `StageResult`/`StageRecord`/`PipelineContext`/`PipelineRun`, `PipelineRunner`, `Unit`/`parallel_units`.
- `backend/swarmdeck/services/verify_first_pilot.py` — создан: `PilotTask`/`Attempt`/`PilotExecutor`/`PilotReport`, `five_tasks`, `summarize_attempts`, `compare_modes`, `run_pilot`, `generation_two`, `ScriptedExecutor`, `HttpPilotExecutor`, `build_http_executor`, CLI `main`.
- `backend/tests/test_verify_first.py` — создан: 22 теста пайплайна/гейта/независимости + реальный сценарий с subprocess.
- `backend/tests/test_verify_first_pilot.py` — создан: 18 тестов пилота, метрик, gen2 и честного отказа.
- `docs/l8-verify-first.md` — создан: протокол, точки подключения, ограничения среды.
- `REPORT.md` — переписан собственными проверками этой сессии (старый отчёт H-CLI-CORE не использован как источник PASS).
- `/tmp/l8vf-pilot-gen2.json` — артефакт реального запуска CLI пилота (scripted, gen2).
- `/tmp/l8vf-real-attempt.txt` — артефакт реальной попытки пилота с живой моделью (честный отказ, RC=2).

## Точки подключения (файл, функция)

- `backend/swarmdeck/agents/verify_first.py:41` `PIPELINE` — фиксированный порядок шагов.
- `backend/swarmdeck/agents/verify_first.py:118` `machine_gate()` — единственный источник «готово».
- `backend/swarmdeck/agents/verify_first.py:167` `checks_from_named()` — адаптер от `qa_runner.RunResult.green`.
- `backend/swarmdeck/agents/verify_first.py:262` `PipelineRunner.run()` — драйвер фиксированных шагов и fix-цикла.
- `backend/swarmdeck/agents/verify_first.py:364` `parallel_units()` — гейт независимости мульти-агента.
- `backend/swarmdeck/services/verify_first_pilot.py:163` `compare_modes()` — pass@1/токены/цена/wall-clock.
- `backend/swarmdeck/services/verify_first_pilot.py:223` `run_pilot()` — 5 задач × 2 режима, честный отказ без исполнителя.
- `backend/swarmdeck/services/verify_first_pilot.py:258` `generation_two()` — дефолт `own/gpt-6.1-sol`.
- `backend/swarmdeck/services/verify_first_pilot.py:351` `main()` — CLI-точка входа пилота.
- Контракт тестов: `qa_runner.parse_pytest_output()` используется реальным сценарием, а не «exit code 0».

## Команды проверки и их итог (дословно, с числами)

1. `ruff check backend` → `All checks passed!`, `RUFF_RC=0`.
2. `PYTHONPATH=harness/src:backend:. python -m pytest -q backend/tests/test_verify_first.py backend/tests/test_verify_first_pilot.py` → `40 passed in 0.73s`, RC=0.
3. `PYTHONPATH=harness/src:backend:. python -m pytest -q backend/tests/test_*.py -m "not pg"` → `412 passed, 1 skipped, 116 deselected, 5 subtests passed in 2.07s`, RC=0.
4. Гейт контроллера дословно: `env PYTHONPATH=/srv/work/harness-l8-verify-first/harness/src /srv/harness-work/harness-base/.venv/bin/python -m pytest -q --timeout=120 harness/tests/ --ignore=harness/tests/test_offline_worker.py --ignore=harness/tests/test_persistent_worker.py --ignore-glob='*test_desktop_bridge_protocol.py' -k 'not cancel_does_not_sync_publish and not cancel_during_heartbeat_finalizer'` → `1940 passed, 3 skipped, 2 deselected in 119.79s (0:01:59)`, `GATE_RC=0`.
5. `PYTHONPATH=harness/src:backend:. python -m pytest --collect-only -q backend/tests` (с исключёнными 19 файлами, см. ниже) → `7929 tests collected in 3.15s`.
6. Реальный сценарий CLI (scripted, gen2): `PYTHONPATH=harness/src:backend:. python -m swarmdeck.services.verify_first_pilot --out /tmp/l8vf-pilot-gen2.json --scripted --generation 2` → `pilot: записано /tmp/l8vf-pilot-gen2.json (source=scripted, generation=2, ready=True)`, RC=0. Из артефакта: `model=own/gpt-6.1-sol`, `generation=2`, `attempts=10`; `single`: `pass@1=1.0, tokens_in=500, tokens_out=225, cost=0.00155, wall_avg=0.6`; `pipeline`: `pass@1=1.0, tokens_in=600, tokens_out=300, cost=0.00210, wall_avg=0.9`; `delta`: `pass@1=0.0, tokens_in=100.0, tokens_out=75.0, cost=0.00055, wall_avg=0.3, coordination_share=0.2`.
7. Реальный сценарий CLI (живая модель): `PYTHONPATH=harness/src:backend:. python -m swarmdeck.services.verify_first_pilot --out /tmp/l8vf-pilot-real.json --generation 2` → RC=2, stderr дословно `pilot: честный отказ: pilot: модель не ответила для guard-fix-01/single: ModelError`. Файл `/tmp/l8vf-pilot-real.json` не создан.
8. Проверка доступности модели: `HttpModel.check()` → `True`; `HttpModel.complete(...)` → `ModelError модель не ответила: HTTPError`; `urllib` на `http://127.0.0.1:12040/v1/models` → `HTTPError 401 Unauthorized`; `/healthz` → `HTTP 200 {"healthy":8,"service":"workbuddy2api","total":8}`.
9. `PYTHONPATH=backend:. python -m pytest -q backend/tests` → `55 errors during collection` (`ImportError: cannot import name 'ModelDeadline' …` из-за чужого installed `harness`); с `PYTHONPATH=harness/src:backend:.` → `19 errors during collection` (`FileNotFoundError` для `deploy/...`); оба результата воспроизведены до/после моих правок и вызваны урезанным чекаутом, не новым кодом.

## Что не вышло и почему

- `PARTIAL` (п. 4): реальный пилот на живой модели не выполнен. Причина — в этом харнесс-воркдере нет настроенного ключа: `key_file=None`, `/models` отвечает 401, `HttpModel.complete()` → `ModelError`. Сравнение в п. 6 получено на `ScriptedExecutor` и честно помечено `source=scripted`; это проверка механики измерений, а не замер качества пайплайна. Выдуманные «реальные» цифры не создавались. Следующий конкретный шаг: запустить `python -m swarmdeck.services.verify_first_pilot --out <path> --generation 2` в окружении с настроенным `key_file` (там же, где работает живой рой) и подставить фактический JSON в этот отчёт.
- `BLOCKED` (вне объёма пакета): живой перезапуск контроллера на `own/gpt-6.1-sol` после gate. По `docs/l8-budget-pre.md` это прерогатива контроллера, а не пакета; в этой сессии перезапуск не выполнялся. Код дефолта и `generation_two()` готовы.
- `BLOCKED` (среда, не пакет): полный `pytest backend/tests -q` не завершается в этом урезанном чекауте — 19 файлов падают на collection из отсутствующих `deploy/dev-swarm/*.py`, `deploy/starter/finder-starter.json`, `deploy/supervisor.py`; этих путей нет и в `base_commit=baffd56`. Прогон всех остальных тестов верхнего уровня зелёный (п. 3), гейт контроллера зелёный (п. 4). Подмножество `backend/tests/unit -m "not pg"` имеет пре-существующие `103 failed, 4906 passed, 30 skipped, 18 deselected, 60 errors` (roy-лаунчеры, sandbox-стабы и т.п.) — ни один из этих тестов не импортирует новый код.
- `SCOPE-CUT` нет. Заглушек `pass`/`TODO`/`NotImplementedError`/`except: pass` в новом коде нет; где нет внешнего доступа — явный `PilotUnavailable` с причиной и тестом на него.
- Интегратор/контроллер не запускался: коммит и слияние в LIVE/main не выполнялись, сохранённая работа не откатывалась.
