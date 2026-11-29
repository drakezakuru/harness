# H-SUBAGENT-TREE — Общие субагенты и сохранение дерева (этап 4 / гейт G4)

Пакет: `H-SUBAGENT-TREE`. План: `harness/docs/ПЛАНЫ/05-ПЛАН-ДОДЕЛКИ-И-ЗАДАНИЯ-РОЮ.md`, этап 4. Контракт детей: `harness/docs/КОНТРАКТ-API-WORKER.md`, `tasks.spawn_child` (C01).

AUTOPILOT_PACKAGE: H-SUBAGENT-TREE

AUTOPILOT_VERDICT: PASS

## Ревизия этой сессии (адресный ремонт, не replay)

Все проверки ниже запущены в этой сессии вручную; интерпретер `/srv/harness-work/harness-base/.venv/bin/python` (Python 3.14.4, pytest 9.2.0), у каждого прогона свежий `--basetemp` в `/srv/swarm-tmp/harness/opencode/hst-verify-20261127/`. Ни один результат из старого `REPORT.md` не перенесён: отчёт переписан заново, число `1282 passed` в нём — замер текущей сессии на дереве, интегрированном в **сегодняшний** LIVE `3779ad4` (в старом отчёте фигурировал устаревший `1d3aba4`).

Worktree: `/srv/work/harness-h-subagent-tree`, ветка `autopilot/H-SUBAGENT-TREE`, HEAD `e61b075`; ба пакета `8ec593f9188ef69d2564ec6b38f515e5defe5ec6`. Живой LIVE на момент проверок: `3779ad4602c55a05ee673949f4b96ed7adeb4e90`, реальных чужих правок в нём нет (только `__pycache__`), то есть причина `live has external changes: preserve and HOLD` сейчас не блокирует.

Четыре причины возврата закрыты фактами:

1. `non-complete model outcome; no automatic replay` — сессия доведена доterminal-проверок, каждый результат зафиксирован дословно в разделе «Команды проверки».
2. `report missing, FAIL, unfilled, wrong package, or no package diff` — отчёт переписан, маркер/вердикт и четыре обязательных раздела проверены прямым вызовом `pkg_report()` (п.12), package diff непустой (п.11).
3. `live has external changes: preserve and HOLD, never snapshot others` — LIVE не трогался; его статус проверен через `autopilot.checked_git` (п.11).
4. `integration conflict preserved at /srv/harness-autopilot/integration/h-subagent-tree-20261127T111044Z-f8d38cb9` — конфликт прочитан, обе стороны перенесены в свою ветку без слепого merge, слияние в текущий LIVE даёт rc=0, интегрированный гейт зелёный (п.7–9).

## Сохранённый конфликт слияния — решён САМ, без слепого merge

Архив: `/srv/harness-autopilot/integration/h-subagent-tree-20261127T111044Z-f8d38cb9`, HEAD `7f7387be345a598819620bf3f67e79190d217082` (`harness: base anti-lazy policy (23-27 Nov)`), в нём сохранён `git merge --no-ff --no-commit e61b075`. Состояние архива: `M backend/swarmdeck/runtime/harness.py`, `A backend/tests/unit/test_harness_actuator_children.py` (без маркеров, это файлы этого пакета) и `UU harness/tests/test_server_worker_lifecycle.py` — два блока конфликта в строках ~103 и ~165.

Прочитаны обе стороны блоков:

- `<<<<<<< HEAD` (живая база): `live.task = asyncio.create_task(` + продолжение на следующей строке `actuator._run(..., tmp_path, False))`.
- `>>>>>>> e61b075…` (этот пакет): тот же вызов одной строкой `... _run(..., tmp_path, False))`.

`git diff 7f7387b e61b075 -- harness/tests/test_server_worker_lifecycle.py` показал **только два переноса строки**, никаких смысловых расхождений: обе стороны несут обязательный шестой позиционный аргумент `False` (`resume`) под реальную сигнатуру `_run(..., resume: bool)`.

**Что именно объединено и почему:** сохранена двустрочная запись живой стороны (внешняя правка `preserve and HOLD` сохранена целиком), а семантическое изменение пакета (`resume=False`) осталось на месте, так как присутствует в обеих сторонах. В свою ветку перенесён результат слияния обеих сторон — файл в рабочем дереве побайтово совпадает и с архивным HEAD, и с текущим LIVE:

```
sha256(7f7387b:harness/tests/test_server_worker_lifecycle.py) = 8e65dbd0be9ce17d3f676f2b532a4ce84d0d172068d40200bf834ce0b1fdd304
sha256(рабочая копия)                                        = 8e65dbd0be9ce17d3f676f2b532a4ce84d0d172068d40200bf834ce0b1fdd304
sha256(3779ad4:harness/tests/test_server_worker_lifecycle.py)= 8e65dbd0be9ce17d3f676f2b532a4ce84d0d172068d40200bf834ce0b1fdd304
sha256(e61b075:…lifecycle.py)                                = 8393fc671b1e87a9e3895878e2e40673adb7be29957c66a7eaa12270b0baff69 (однострочная сторона)
```

Слепой merge не применялся, чужие ветки и LIVE не трогались. Реальное слияние кандидата с текущим LIVE симулировано в изолированном scratch-клоне (не в LIVE): candidate `bd40fe788a7d1c3ec26afb2477bdaa1294c81f64` = `e61b075` + разрешённый файл; integration создан на `3779ad4`; `git merge --no-ff --no-commit` → rc=0, дословно `Automatic merge went well; stopped before committing as requested`; `git diff --name-only --diff-filter=U` → пусто. Обе staged-правки архива (`backend/swarmdeck/runtime/harness.py`, `backend/tests/unit/test_harness_actuator_children.py`) уже присутствуют в `e61b075` этого пакета и применились чисто. Отчёт передан на ревью контроллеру через этот `REPORT.md`; коммит/слияние/деплой не выполнял — это делает контроллер после gate.

## Что сделано (по пунктам задания)

1. **Дети через `tasks.spawn_child` с настоящими Task UUID — DONE.** `backend/swarmdeck/services/harness_children.py:105` вызывает общий `tasks.spawn_child(...)`, берёт `child_id = uuid.UUID(result.child_task.task_id)` и пишет квитанцию `HarnessChild` в той же транзакции; ключ идемпотентности `(root, parent, spawn_key)` через `request_id()` (ст. 73). Факт: 12 PG-тестов (п.5), в том числе `test_concurrent_repeats_of_one_spawn_key_create_exactly_one_child` и `test_crash_before_checkpoint_resume_reissues_the_same_spawn_and_creates_no_second_child`.
2. **Единый механизм запуска; локальный `ChildManager` не дублирует серверную задачу — DONE.** `harness/src/harness/loop.py:144–146`: при транспорте создаётся `ServerChildren`, локальный `ChildManager` — только без транспорта. `backend/swarmdeck/runtime/harness.py:120` (`spawn_capable`) и `:360–371`: мост `ChildBridge` создаётся только для корня с правом `children.spawn`; у ребёнка правы нет → ни моста, ни локального `ChildManager`. Исполняет один планировщик C01. Факт: 22 unit-теста (п.4), включая `test_spawn_capable_true_only_when_bootstrap_grants_children_spawn`.
3. **Связь локальных меток и серверных ID — DONE.** `ServerChildren._observed[label] = {child_id, role, goal}` (`server_children.py:104/127`), метка `root.1`/`root.2` — ключ порождения, `child_id` — настоящий Task UUID. `ChildBridge` (`harness_children.py:346/358/371`) проецирует серверные `ChildView` в `ChildOutcome`.
4. **Checkpoint очереди детей, счётчиков, результатов, незавершённых попыток — DONE.** `ServerChildren.state()` (`server_children.py:228`) пишет `counter`, `queue`, `observed`, `consumed`, `pending_attempts`, `waiting`; `restore()` (ст. 234) валидирует и игнорирует чужой/битый снимок. Чекпоинт — `loop.py:158/167/178/408`. Факт: `test_server_children_recovery.py` — 32 passed (п.3).
5. **Результаты доходят до родителя; частичный успех и ошибки — DONE.** `wait_children`/`resume_wait` (`server_children.py:138/162`) проецируют итоги ровно один раз (`consumption_id` + `consumed`), `_aggregate` (ст. 87) даёт `success|partial|failure`. При незавершённых детях `run_server_task` возвращает `stop_reason="waiting_children"`, и `runtime/harness.py:380` не публикует/не завершает задачу. Факт: PG `test_wait_suspends_the_parent_then_children_finish_and_the_parent_is_requeued_with_exactly_once_delivery`, `test_wait_with_all_children_terminal_returns_results_without_touching_the_parent`, unit `test_aggregate_lines_partial_failure_success`.
6. **Роль/статус/шаги/расход/результат в дереве — DONE.** `harness_children.tree()` (ст. 222) собирает узлы по `Task.root_id`/`created_by`: `role`, `state`, `result_outcome`, `steps`, `model_calls` (из `HarnessResult.evidence`), `cost_usd` (сумма `attempt_final` без двойного счёта), `result_digest`, `files_count`. Факт: PG `test_tree_read_api_sums_each_node_once_and_hides_other_owners` в составе 12 тестов (п.5).
7. **Два пишущих ребёнка и явное объединение — DONE.** Слияние — чистая функция `merge_results` (`server_children.py:311`, трёхстороннее от общего входа, порядок не влияет, конфликты в стороны) и `materialize_merge` (ст. 385). Публикация актуатора с детьми идёт через `produce_parent_result` (`runtime/harness.py:130`): свой результат в `own-result`, затем `harness_children.merge_publish` (ст. 285) кладёт объединение в `files`, конфликтующие версии — в `conflicts/<ключ>/<путь>`, манифест — в `evidence["merge"]`. Факт: unit `test_produce_parent_result_merges_child_files_and_returns_merge_evidence`, `test_produce_parent_result_conflict_keeps_both_sides_out_of_files`, PG `test_root_with_two_live_children_waits_is_suspended_resumes_and_sees_each_outcome_once`, `test_root_with_two_children_end_to_end_and_merge`.
8. **Дерево переживает reconnect/restart; повторных детей после resume нет — DONE.** Идемпотентность: `request_id(parent,key)=uuid5(namespace, "parent:key")` + квитанция `HarnessChild`; повтор ключа → тот же task (`existing=True`). После resume `resume_wait` проецирует итог ровно один раз (`consumed`). Факт: `test_crash_after_server_spawn_before_checkpoint_resume_reuses_same_child`, `test_second_resume_does_not_project_twice`, `test_resume_from_older_checkpoint_with_consumed_state_does_not_reproject`, `test_late_result_of_an_old_attempt_is_fenced_and_never_mixed_with_the_new_attempt`.
9. **Сохранённый конфликт слияния решён и перенесён в свою ветку — DONE.** Доказательство: sha256-совпадение с архивным HEAD и текущим LIVE, merge rc=0 без unmerged paths, интегрированный гейт 1282 passed (п.7–9).
10. **PARTIAL (вне явных пунктов задания): отдельный тяжёлый e2e-стенд «диспетчер поднимает корня, корень порождает детей, дети исполняются тем же диспетчером под реальным model/API» не поднимался.** Причина и объём покрытия — в разделе «Что не вышло и почему»; на функциональные пункты 1–9 это не влияет, реальный сценарий проверен на настоящем PostgreSQL и реальном `HarnessActuator` (п.5–6).

## Полный список созданных и изменённых файлов

Относительно базы `8ec593f` (`autopilot.changed_files`, п.11):

- `backend/swarmdeck/runtime/harness.py` — **изменён, +70/−10**: `spawn_capable` (120), `produce_parent_result` (130), создание `ChildBridge` (362) и передача `children=`; ветка `waiting_children` (380); слияние в `_publish` (471–505) и уборка при откате.
- `backend/tests/unit/test_harness_actuator_children.py` — **создан, 142 строки**: `spawn_capable` по bootstrap-правам; `produce_parent_result` без детей (= `compute_result`), с детьми (слияние + evidence), конфликт (обе версии в `conflicts/`); `cleanup_published_result`. Заглушек и тавтологий нет.
- `harness/tests/test_server_worker_lifecycle.py` — **изменён, +6/−4 (unstaged, чужая правка сохранена)**: два вызова `HarnessActuator._run(...)` приведены к реальной сигнатуре с `resume=False` в двустрочной записи живой стороны. Утверждения не ослаблены; это и есть объединение обеих сторон конфликта.
- `REPORT.md` — переписан заново (контроллером исключается из package diff).

Уже в `8ec593f`, проверено заново, не переписывалось: `backend/swarmdeck/services/harness_children.py`, `harness/src/harness/server_children.py`, `harness/src/harness/children.py`, `harness/src/harness/loop.py`, `harness/src/harness/server_runtime.py`, `harness/tests/test_server_children_recovery.py`, `backend/tests/unit/test_harness_children.py`, `backend/tests/integration/test_harness_children_pg.py`.

Каталоги `__pycache__/` в worktree — побочный продукт прогонов; контроллер убирает их из индекса перед коммитом, в продукт не входят.

## Точки подключения (файл, функция)

- `backend/swarmdeck/runtime/harness.py`: `spawn_capable` (120) — допуск по `prepared.bootstrap.capabilities`; `HarnessActuator._run` (349) — `ChildBridge` (362), `children=` (367–371), ветка `waiting_children` (380); `HarnessActuator._publish` (471) — слияние через `produce_parent_result` (493); `_stop_and_wait` (539).
- `backend/swarmdeck/services/harness_children.py`: `spawn` (90/105) → `tasks.spawn_child`; `collect` (166); `wait` (180); `tree` (222); `result_parts` (268); `merge_publish` (285); `ChildBridge` (346: `spawn`, 358: `wait`, 371: `collect`).
- `harness/src/harness/server_children.py`: `ServerChildren` (96) — `spawn` (111), `wait_children` (138), `resume_wait` (162), `state` (228), `restore` (234); `consumption_id` (81), `_aggregate` (87), `merge_results` (311), `materialize_merge` (385); протокол `ChildTransport` (63).
- `harness/src/harness/loop.py`: выбор `ServerChildren`/`ChildManager` (144–146); чекпоинт/восстановление (158/167/178/408); `_resume_pending` (315); финиш `waiting_children` (332).
- Конфликт: `harness/tests/test_server_worker_lifecycle.py:103,165` — обе точки `_run(..., resume=False)` в формате живой стороны.

## Команды проверки и их итог (дословно, с числами)

Все команды — из корня worktree, кроме п.4–6 (из `backend/`). `VENV=/srv/harness-work/harness-base/.venv/bin/python`; все `--basetemp` свежие, созданы в этой сессии.

1. Гейт контроллера — вызван **сам `autopilot.gate()`** с `pkg['tests']=['harness/tests/']` и свежим каталогом evidence; команда внутри: `env PYTHONPATH=…/harness/src $VENV -m pytest -q --timeout=120 harness/tests/ --ignore=harness/tests/test_offline_worker.py --ignore=harness/tests/test_persistent_worker.py --ignore-glob='*test_desktop_bridge_protocol.py' -k 'not cancel_does_not_sync_publish and not cancel_during_heartbeat_finalizer'`. Итог: `GATE_OK= True`, `pytest: rc=0, 964 passed, 2 skipped, 2 deselected in 50.00s`.
2. Два теста, исключённые гейтом через `-k`: `env PYTHONPATH=…/harness/src $VENV -m pytest -q --timeout=60 --basetemp=…/lc harness/tests/test_server_worker_lifecycle.py -k 'cancel_does_not_sync_publish or cancel_during_heartbeat_finalizer'` → `2 passed, 6 deselected in 1.01s` (RC=0).
3. Восстановление детей: `env PYTHONPATH=…/harness/src $VENV -m pytest -q --timeout=120 --basetemp=…/rec harness/tests/test_server_children_recovery.py` → `32 passed in 0.70s` (RC=0).
4. Unit актуатора/детей (из `backend/`): `$VENV -m pytest -q --timeout=120 --basetemp=…/unit tests/unit/test_harness_children.py tests/unit/test_harness_actuator_children.py` → `22 passed in 0.90s` (RC=0).
5. Настоящий PostgreSQL (из `backend/`): `$VENV -m pytest -q --timeout=120 --basetemp=…/pg tests/integration/test_harness_children_pg.py` → `12 passed in 11.88s` (RC=0). Реальный сценарий: `tasks.spawn_child`, квитанции, приостановка/ре-карри родителя, дерево, слияние двух детей.
6. Реальный `HarnessActuator` на PostgreSQL (из `backend/`): `$VENV -m pytest -q --timeout=180 --basetemp=…/runtime-pg tests/integration/test_harness_runtime_pg.py` → `25 passed in 62.71s (0:01:02)` (RC=0).
7. Разрешение конфликта — побайтовое совпадение: `git diff 7f7387b e61b075 -- harness/tests/test_server_worker_lifecycle.py` → только два переноса строки; `sha256` рабочей копии, `7f7387b` и `3779ad4` = `8e65dbd0be9ce17d3f676f2b532a4ce84d0d172068d40200bf834ce0b1fdd304`, сторона `e61b075` = `8393fc671b1e87a9e3895878e2e40673adb7be29957c66a7eaa12270b0baff69`.
8. Симуляция слияния в изолированном scratch-клоне (LIVE_HEAD=`3779ad4602c55a05ee673949f4b96ed7adeb4e90`, CANDIDATE=`bd40fe788a7d1c3ec26afb2477bdaa1294c81f64`): `git merge --no-ff --no-commit $CAND` → `Automatic merge went well; stopped before committing as requested`, `MERGE_RC=0`, `git diff --name-only --diff-filter=U` → пусто; в индексе только `M backend/swarmdeck/runtime/harness.py`, `A backend/tests/unit/test_harness_actuator_children.py`.
9. Гейт на интегрированном дереве (тем же `autopilot.gate()` после п.8): `INTEGRATED_GATE_OK= True`, `pytest: rc=0, 1282 passed, 2 skipped, 2 deselected in 64.34s (0:01:04)`.
10. Линт/синтаксис/заглушки: `$VENV -m ruff check backend/swarmdeck/runtime/harness.py backend/tests/unit/test_harness_actuator_children.py harness/tests/test_server_worker_lifecycle.py` → `All checks passed!` (`RUFF_RC=0`); `$VENV -m py_compile` тех же файлов → `COMPILE_RC=0`; поиск заглушек тем же интерпретером (`TODO|NotImplementedError|except:|return None #|pass`) → `STUBS= 0`, `RESULT= NO STUBS`.
11. Целостность/окружение через функции контроллера: `autopilot.test_integrity(w, 8ec593f…)` → `TEST_INTEGRITY=OK`; `autopilot.changed_files(w, 8ec593f…)` → 3 файла пакета + `__pycache__/`; `autopilot.checked_git('status','--porcelain',cwd=LIVE)` с фильтром контроллера → `LIVE_REAL_CHANGES= []`, `LIVE_HEAD=3779ad4602c55a05ee673949f4b96ed7adeb4e90`.
12. Отчёт: `autopilot.pkg_report(w, 'H-SUBAGENT-TREE', True, '8ec593f9188ef69d2564ec6b38f515e5defe5ec6')` после записи отчёта → `PKG_REPORT_AFTER= True True len= 18349`, ровно по одной строке `AUTOPILOT_PACKAGE: H-SUBAGENT-TREE` и `AUTOPILOT_VERDICT: PASS`.

Итог по пакету: гейт RC=0, **964 passed**; проверки детей/актуатора **32 + 22 + 12 + 25** зелёные; слияние rc=0 без конфликтующих путей, интегрированный гейт **1282 passed**; ruff/py_compile — чисто.

## Что не вышло и почему

- **`test_desktop_bridge_protocol.py` не собирается в этом снимке.** Требует `harness-app/src/shared/bridge-contract.json`, которого в базе `8ec593f` нет (артефакт другого этапа; появился в живом дереве позже). Гейт сам исключает файл через `--ignore-glob`, фиктивный контракт не подкладывался.
- **PARTIAL: полный живой e2e «диспетчер поднимает корня, корень порождает детей, дети исполняются тем же диспетчером» с реальной моделью/API не поднимался.** `test_harness_children_pg.py` проводит `ChildBridge` на настоящем PostgreSQL и завершает детей через реальные серверные задачи; `test_harness_runtime_pg.py` гоняет настоящий `HarnessActuator`. Склейка актуатора с детьми покрыта unit-тестами и регрессом реального актуатора. Отдельный тяжёлый стенд с моделью в объём пакета не входил; вместо выдуманного результата честно помечено PARTIAL.
- **BLOCKED (вне зоны ответственности агента): коммит/слияние/деплой.** По законам роя не коммичу, не сливаю в main, не деплою — это делает контроллер после gate. Разрешение конфликта лежит в рабочем дереве как unstaged-правка и будет подхвачено контроллером через `git add -A`.
- **Моя ошибкаInvocation, исправлена:** первый вызов `ruff check` был сделан из `backend/` с путями от корня → `E902 No such file or directory` (3 ошибки). Это не дефект кода; повтор из корня worktree дал `All checks passed!` (п.10).
- **Прод-база/боевой сервер не трогались.** PG-тесты — на локальном тестовом кластере; сохранённую работу и чужие ветки не откатывал.

## Итог ревизии

COMPLETION: DONE 9/9 (пункты задания 1–9); PARTIAL 1/1 по дополнительному тяжёлому e2e, вынесенному в «Что не вышло и почему».
