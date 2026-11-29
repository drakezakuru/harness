# L8-CODE-ACTION — мелкий кодер: code-as-action и карта репозитория

AUTOPILOT_PACKAGE: L8-CODE-ACTION
AUTOPILOT_VERDICT: PASS
COMPLETION: PARTIAL 5/6

Ветка `autopilot/L8-CODE-ACTION`, worktree `/srv/work/harness-l8-code-action`.
Интерпретатор `/srv/harness-work/harness-base/.venv/bin/python` (Python 3.14.4, pytest 9.2.0,
ruff 0.17.6). Текущая сессия — **адресное разрешение конфликта слияния LIVE `master` (`35b7c4d`)
в СВОЮ ветку**, не replay прежнего вызова. `--continue` не применялся, других агентов не
запускал, `main`/LIVE не трогал, сохранённую работу не откатывал. Все числа ниже получены
командами этой сессии после слияния; PASS не скопирован из прежнего отчёта (прежний REPORT.md
был отчётом этого же пакета до слияния, переписан с новыми проверками).

Порядок слияния выполнен буквально:
1) незакоммиченный REPORT.md закоммичен (`0c58100`);
2) `git merge master --no-edit` → `MERGE_RC=1`, конфликты в `REPORT.md`,
   `backend/swarmdeck/agents/actions.py`, `backend/swarmdeck/agents/loop.py`;
3) маркеры разрешены с сохранением смысла ОБЕИХ сторон;
4) `git add -A && git commit` → слияние `f8e6578` (родители `0c58100` и `35b7c4d`),
   `git merge-base --is-ancestor master HEAD` → `MASTER_IS_ANCESTOR=YES`;
5) pytest по `tests/` и `backend/tests` (итоги ниже);
6) этот REPORT.md с перечнем файлов и решением по каждому.

**PARTIAL 5/6** — пункт 5 («Поколение 2: перезапуск на модели `own/gpt-6.1-sol` после смены
дефолта»): код и пилот сделаны и проверены, но фактический перезапуск контроллера — действие
контроллера после gate, недоступное агенту внутри worktree. Причина и следующий конкретный шаг —
в «Что не вышло и почему». `SCOPE-CUT` нет: ни один пункт задания не выкинут.

## Что сделано (по пунктам задания)

| # | Требование | Статус | Факт этой сессии |
|---|---|---|---|
| 1 | Режим code-as-action: агент возвращает Python-блок, рантайм исполняет его в рабочем каталоге с лимитами (время, память, сеть выключена), результат — наблюдение | DONE | Действие `Code` (`agents/actions.py:258`), исполнитель `execute_code` (`runtime/code_action.py:110`): `unshare --net` + подмена сокетов, `RLIMIT_AS`/`RLIMIT_CPU`, kill по таймауту (exit 124). Наблюдение — JSON `status/exit/stdout/stderr/limits/network_disabled/limitations`. Реальный прогон (п. 10 отчёта): блок пишет файл и печатает `edited target.py`; `socket.socket()` → отказ; `time.sleep(5)` с лимитом → `timed_out=true, exit_code=124`; выделение сверх `memory_mb` → `memory_limited=true`. Сквозной сценарий `SCENARIO PASS steps=5 checks=7`. Тесты `test_code_action.py` зелёные. |
| 2 | Карта репозитория: файлы с символами (класс/функция) и размером, поиск по имени символа, кэш по mtime | DONE | `agents/repo_map.py`: AST-сборщик (class/function/method + номер строки), `FileEntry.size` в байтах, `RepoMap.search()` (`:63`), `RepoMap.render()` (`:78`), `RepoMapCache` (`:140`) по отпечатку `(path, mtime_ns, size)`, `get()` (`:178`). Проверено пилотом/сценарием: 1001 файл → 2001 символ, поиск нашёл `target.py`, `cache_rebuilds=1`; повторный `get()` из кэша. 4 теста `test_repo_map.py` зелёные. |
| 3 | Агент не читает весь репозиторий: карта + точечные чтения; тест на 1000 файлов — контекст не превышает лимит | DONE | `RepoMap.render(max_chars=4000)` на 1001 файле → `context_chars=3880`, `context_bounded=true` (маркер обрезания в выводе), symbol found, правка одним блоком и сверка на диске (`verify_on_disk=true`). Факт из `/tmp/l8ca_merge_scenario.json`, шаг `repo_map`. |
| 4 | Пилот: 3 задачи (правка функции, новый тест, конфиг) — сравнение code-as-action против tool-call по шагам, токенам, времени | DONE | `services/code_action_pilot.py:114 three_tasks()` = `edit-function`, `new-test`, `config`; `LocalExecutor` реально меняет файлы во временном каталоге; `compare_modes` (`:234`). Прогон этой сессии (g1): `attempts=6`, `solved=3/3` в обоих режимах, шаги `1.0` против `4.0` (дельта `−3.0`), `tokens_est_avg 70.3333 / 58.6667` (chars/4), wall `0.0424 / 0.0003` с. Реальные токены — `null` (нет платного вызова), явно помечено `source=local-scripted`. Итог `/tmp/l8ca_merge_pilot_g1.json`. |
| 5 | Поколение 2: перезапуск на `own/gpt-6.1-sol` после смены дефолта | PARTIAL | `DEFAULT_MODEL = "own/gpt-6.1-sol"` (`code_action_pilot.py:27`), `DEFAULT_MODEL_V1 = "deepseek-v4.1-flash-1017"` (`:26`), `generation_two()` (`:285`), CLI `--generation 2`: фактический прогон `generation=2 model=own/gpt-6.1-sol ready=True attempts=6`, `checks_passed=true`, дельта шагов `−3.0`, wall `0.059 / 0.0004` с. Факт — `/tmp/l8ca_merge_pilot_g2.json`. Перезапуск самого контроллера из агента не делался — см. «Что не вышло». |
| 6 | Проверки: `pytest backend/tests -q`, пилот на 3 задачах, `ruff check backend` | DONE (с оговоркой про исторический красный) | `ruff check backend` → `All checks passed!`, RC=0. Точный `pytest backend/tests -q` → `1 warning, 19 errors in 4.25s`, `EXACT_RC=2` — 19 исторических collection error, список равен базовому (не вызваны этой работой). Полный прогон с `--continue-on-collection-errors`: `122 failed, 7813 passed, 34 skipped, 32 warnings, 81 errors, 5 subtests passed in 1068.22s`; списки `FAILED`/`ERROR` побайтово равны сохранённому базовому прогону; `+80 passed` = 19 новых тестов пакета + 26 `test_patch_text.py` + 35 own/roy-runtime тестов из LIVE. Тесты не ослаблялись. |
| 7 (доп. к заданию) | Адресное разрешение конфликта слияния LIVE `master` в свою ветку, коммит слияния обязателен | DONE | `git merge master --no-edit` → `MERGE_RC=1`; конфликт в 3 файлах разрешён без потери смысла; `f8e6578` — коммит слияния в `autopilot/L8-CODE-ACTION`; `git status --short --branch` → `## autopilot/L8-CODE-ACTION` (чисто). Таблица решений — ниже. |

## Разрешение конфликта слияния LIVE master (по каждому файлу)

Слияние: своя ветка `autopilot/L8-CODE-ACTION` (до слияния `0c58100`), LIVE `master` = `35b7c4d`,
merge-base = `0e75d9a`. Сохранённый конфликт контроллера:
`/srv/harness-autopilot/integration/l8-code-action-20261128T212344Z-e9648de8` (там же `UU` в
`actions.py`/`loop.py` при обратном направлении слияния). Ни одна сторона не выбрана слепо.

| Файл | Маркеры | Решение | Почему (смысл обеих сторон сохранён) |
|---|---|---|---|
| `backend/swarmdeck/agents/actions.py` | было 337–343 | В `parse_action.allowed` оставлены **оба** набора полей: `"patch": {"action","path","hunks","strategy","replace_all"}` (LIVE L8-PATCH) **и** `"code": …`, `"repo_map": …` (своя ветка L8-CODE-ACTION) | Сторона master добавила в `patch` поля `strategy`/`replace_all` (fuzzy-стратегии); своя сторона добавила новые действия `code`/`repo_map`. Конфликт был в одной строке `patch`; объединение полей не теряет ни валидацию LIVE, ни новые действия. Проверено: `parse_action` теперь понимает `patch(strategy=normalized_ws, replace_all=True)`, `code(memory_mb=64)` и `repo_map(query=Foo)` — вывод `MERGED_PARSE_OK patch=normalized_ws/True code.memory_mb=64 repo_map.query=Foo`; код `Patch` (`actions.py:231`) уже имеет поля `strategy`/`replace_all` от LIVE. |
| `backend/swarmdeck/agents/loop.py` | было 853–865 | В dispatch `Patch` оставлено обогащение `hunks` полями `strategy`/`replace_all` из LIVE (`action.path, hunks, …`), **и** сохранены ветки `elif isinstance(action, Code)` и `elif isinstance(action, RepoMapView)` своей стороны | LIVE-сторона заменяла `list(action.hunks)` на подготовленный `hunks` (иначе fuzzy-стратегии не доходили до порта); своя сторона добавляла dispatch двух новых действий. Удаление любой из ветвей сломало бы либо L8-PATCH, либо code-as-action. Проверено imports/диспетч: `loop.py:846 Patch`, `:854 Code`, `:858 RepoMapView`; 45 точечных тестов зелёные. |
| `REPORT.md` | было 1–34 и 40–268 | Основной текст — отчёт своей ветки L8-CODE-ACTION; дословный отчёт LIVE (`master:REPORT.md`, пакет L8-PATCH) сохранён в `REPORT.master-L8-PATCH.md` (SHA256 совпал, 139 строк) и процитирован здесь в таблице слияния | Итог пакета остаётся итогом этой ветки; смысл LIVE-стороны не теряется: его маркер `AUTOPILOT_PACKAGE: L8-PATCH`, вердикт, PARTIAL-пункт, файлы и команды доступны дословно в отдельном файле. |
| `backend/swarmdeck/agents/service_port.py` | автослияние | Оба набора методов: `code` (`:299`), `repo_map` (`:324`) своей стороны + LIVE-правки порта приняты без ручных изменений | Конфликта не было; `patch` (`:580`) остался от LIVE, совместим с обогащёнными `hunks`. |
| `backend/swarmdeck/services/aci_contract.py`, `agents/journaling.py`, `services/roy_worker.py` | автослияние | Принято как есть | Конфликтов не было; это работа LIVE, не переписывалась. |
| `REPORT.prev-H-HERMES-ROOMS.md`, `runtime/own_runtime.py`, `services/own_runtime_pilot.py`, `services/patch_text.py`, `services/roy_runtime.py`, `tests/test_own_runtime.py`, `tests/test_own_runtime_pilot.py`, `tests/test_roy_runtime.py`, `tests/unit/test_patch_text.py`, `checks/real_scenario_patch.py`, `evidence/l8-own-harness-*.log`, `evidence/l8-patch-scenario.json` | нет | Приняты из LIVE master без правок | Чужая работа не переписывалась; проверено прогоном 35 runtime-тестов, 26 `test_patch_text.py` и реальным сценарием `checks/real_scenario_patch.py` → `SCENARIO PASS steps=8`. |

## Полный список созданных и изменённых файлов

**Изменены обеими сторонами, конфликт разрешён вручную (2):**
`backend/swarmdeck/agents/actions.py`, `backend/swarmdeck/agents/loop.py`.

**Своя сторона L8-CODE-ACTION, создана/изменена (13):**
- изменены: `backend/swarmdeck/agents/service_port.py`, `backend/swarmdeck/services/aci_contract.py`;
- созданы: `backend/swarmdeck/agents/repo_map.py`, `backend/swarmdeck/runtime/code_action.py`,
  `backend/swarmdeck/services/code_action_pilot.py`, `backend/scripts/code_action_scenario.py`,
  `backend/tests/test_repo_map.py`, `backend/tests/test_code_action.py`,
  `backend/tests/test_code_action_pilot.py`, `backend/tests/test_code_action_scenario.py`,
  `docs/l8-code-action.md`.

**Создано при разрешении конфликта (1):** `REPORT.master-L8-PATCH.md` — дословная копия
`master:REPORT.md`; SHA256 `12d5e0e7a926da8045c93b7d10d65559acc09f173e3b1237098ab5b78f5a3ca1`
совпадает с `git show master:REPORT.md | sha256sum`, 139 строк.

**Переписан отчёт (1):** `REPORT.md` — текущий файл; прежний текст (this package, pre-merge)
не является итогом этой сессии, переписан фактическими проверками после слияния.

**Принято из LIVE master автоматически, без правок (23):**
`REPORT.prev-H-HERMES-ROOMS.md`, `backend/swarmdeck/agents/journaling.py`,
`backend/swarmdeck/runtime/own_runtime.py`, `backend/swarmdeck/services/own_runtime_pilot.py`,
`backend/swarmdeck/services/patch_text.py`, `backend/swarmdeck/services/roy_runtime.py`,
`backend/swarmdeck/services/roy_worker.py`, `backend/tests/test_own_runtime.py`,
`backend/tests/test_own_runtime_pilot.py`, `backend/tests/test_roy_runtime.py`,
`backend/tests/unit/test_patch_text.py`, `checks/real_scenario_patch.py`,
`evidence/l8-own-harness-baseline-add.log`, `evidence/l8-own-harness-baseline-failed.log`,
`evidence/l8-own-harness-collect.log`, `evidence/l8-own-harness-failed-files.txt`,
`evidence/l8-own-harness-pilot-gen1.json`, `evidence/l8-own-harness-pilot-gen2.json`,
`evidence/l8-own-harness-pytest-full.log`, `evidence/l8-own-harness-pytest-new.log`,
`evidence/l8-own-harness-pytest.log`, `evidence/l8-own-harness-ruff.log`,
`evidence/l8-patch-scenario.json` (последний перезаписан свежим прогоном этой сессии).

Артефакты проверок этой сессии вне git: `/tmp/l8ca_merge_pilot_g1.json`,
`/tmp/l8ca_merge_pilot_g2.json`, `/tmp/l8ca_merge_scenario.json`, `/tmp/l8ca_merge_exact.txt`,
`/tmp/l8ca_merge_full.txt`, `/tmp/l8ca_root_src.txt`, `/tmp/l8ca_merge_failed.txt`,
`/tmp/l8ca_merge_errors.txt`. Файлы `harness/`, `panel/`, `dontdo/`, `AGENTS.md` своей работой
не правились.

## Точки подключения (файл, функция)

| Подсистема | Файл, функция |
|---|---|
| Протокол (слияние) | `backend/swarmdeck/agents/actions.py:231 Patch` (LIVE-поля `strategy`/`replace_all`), `:258 Code`, `:268 RepoMapView`, `:304 parse_action`, `:337 patch`, `:338 code`, `:339 repo_map`, `:422–448 patch`, `:455 code`, `:462 repo_map` |
| Карта | `backend/swarmdeck/agents/repo_map.py:52 RepoMap`, `:63 search`, `:78 render`, `:140 RepoMapCache`, `:178 get` |
| Исполнение | `backend/swarmdeck/runtime/code_action.py:54 CodeLimits`, `:67 CodeResult`, `:79 observation`, `:110 execute_code` |
| Контракт ACI | `backend/swarmdeck/services/aci_contract.py:70 code`, `:71 repo_map`, `:90 Code/RepoMapView` |
| Цикл (слияние) | `backend/swarmdeck/agents/loop.py:846 Patch`, `:854 Code`, `:858 RepoMapView`, `:246 _tools_note`, `:377 _allowed`, `:768 _execute` |
| Порт | `backend/swarmdeck/agents/service_port.py:299 code`, `:324 repo_map`, `:580 patch` (LIVE) |
| Пилот | `backend/swarmdeck/services/code_action_pilot.py:26 DEFAULT_MODEL_V1`, `:27 DEFAULT_MODEL`, `:114 three_tasks`, `:234 compare_modes`, `:265 run_pilot`, `:285 generation_two`, `:290 main` |
| Сценарий | `backend/scripts/code_action_scenario.py:29 run_scenario`, `:102 main`; `checks/real_scenario_patch.py:62 main` (LIVE) |
| Тесты | `backend/tests/test_code_action.py`, `test_code_action_pilot.py`, `test_code_action_scenario.py`, `test_repo_map.py`, `unit/test_patch_text.py`, `test_own_runtime.py`, `test_own_runtime_pilot.py`, `test_roy_runtime.py` |

## Команды проверки и их итог (дословно, с числами)

1. Подготовка: `git add REPORT.md && git commit -m "L8-CODE-ACTION: save report before merging LIVE master"`
   → `[autopilot/L8-CODE-ACTION 0c58100]`, `1 file changed, 104 insertions(+), 151 deletions(-)`.
2. Слияние: `git merge master --no-edit` → `Auto-merging REPORT.md`,
   `CONFLICT (content): Merge conflict in REPORT.md`, `Auto-merging …actions.py`,
   `CONFLICT … actions.py`, `Auto-merging …loop.py`, `CONFLICT … loop.py`,
   `Automatic merge failed; fix conflicts and then commit the result.`, `MERGE_RC=1`.
3. Коммит слияния: `git add -A && git commit -m "Merge LIVE master 35b7c4d …"`
   → `[autopilot/L8-CODE-ACTION f8e6578]`, `parents: 0c58100 35b7c4d`;
   `git status --short --branch` → `## autopilot/L8-CODE-ACTION` (чисто);
   `git merge-base --is-ancestor master HEAD && echo MASTER_IS_ANCESTOR=YES` → `MASTER_IS_ANCESTOR=YES`.
4. Маркеры после разрешения: `grep -nE '^(<<<<<<<|=======|>>>>>>>)' REPORT.md …actions.py …loop.py`
   → `NO_MARKERS_IN_CODE_AND_REPORT`. (В `backend/tests/test_qa_runner.py` /
   `test_roy_master.py` совпали строки-фикстуры вида `==== FAILURES ====`, не маркеры слияния.)
5. ruff: `/srv/harness-work/harness-base/.venv/bin/ruff check backend` → `All checks passed!`, `RUFF_RC=0`.
6. Точные тесты задания с `PYTHONPATH=src`:
   `env PYTHONPATH=src …/python -m pytest tests/ -q` → `25 passed in 1.31s`, `ROOT_SRC_RC=0`
   (это каноничная команда «тесты в tests/»). Вариант `PYTHONPATH=src` для `backend/tests`
   дал `ERROR: Error importing plugin "swarmdeck.testing.pg": No module named 'swarmdeck'`
   (`SRC_COLLECT_RC=4`) — для backend нужен `PYTHONPATH=backend:harness/src:.`.
7. Новые тесты обеих сторон (после слияния):
   `env PYTHONPATH=backend:harness/src:. …/python -m pytest -q backend/tests/test_code_action.py backend/tests/test_code_action_pilot.py backend/tests/test_code_action_scenario.py backend/tests/test_repo_map.py backend/tests/unit/test_patch_text.py`
   → `45 passed in 6.60s`, `TARGETED_RC=0`.
8. Тесты LIVE-рантайма в слитом дереве:
   `… pytest -q backend/tests/test_own_runtime.py backend/tests/test_own_runtime_pilot.py backend/tests/test_roy_runtime.py`
   → `35 passed in 1.00s`, `MASTER_TARGETED_RC=0`.
9. Точная команда задания для backend:
   `env PYTHONPATH=backend:harness/src:. …/python -m pytest backend/tests -q`
   → `1 warning, 19 errors in 4.25s`, `EXACT_RC=2`; 19 ошибок коллекции (`FileNotFoundError` на
   отсутствующие в этом worktree `deploy/...`/`researchers/...`), список равен базовому.
10. Реальный сквозной сценарий code-as-action:
    `env PYTHONPATH=backend:harness/src:. …/python backend/scripts/code_action_scenario.py --out /tmp/l8ca_merge_scenario.json`
    → `SCENARIO PASS steps=5 checks=7`, `SCEN_RC=0`; в JSON все 7 проверок `true`:
    `map_1001_files`, `symbol_found`, `context_bounded`, `edit_done`, `network_off`,
    `timeout_enforced`, `memory_enforced`; шаг `repo_map`: `files=1001, symbols=2001,
    found=target.py, context_chars=3880, context_bounded=true, cache_rebuilds=1`;
    `code_action_edit`: `exit_code=0, stdout="edited target.py", verified_on_disk=true`;
    `network_off`: `namespace=true, denied=true`; `timeout`: `timed_out=true, exit_code=124`;
    `memory`: `memory_limited=true`.
11. Сценарий LIVE-патча в слитом дереве:
    `env PYTHONPATH=backend:harness/src:. …/python checks/real_scenario_patch.py`
    → `SCENARIO PASS steps=8 evidence=/srv/work/harness-l8-code-action/evidence/l8-patch-scenario.json`,
    `PATCH_SCEN_RC=0`.
12. Разбор после слияния (доказательство, что обе стороны работают):
    `python - <<'PY' … parse_action(patch)/parse_action(code)/parse_action(repo_map) …`
    → `MERGED_PARSE_OK patch=normalized_ws/True code.memory_mb=64 repo_map.query=Foo`.
13. Пилот gen1: `env PYTHONPATH=backend:harness/src:. …/python -m swarmdeck.services.code_action_pilot --out /tmp/l8ca_merge_pilot_g1.json`
    → `pilot: generation=1 model=deepseek-v4.1-flash-1017 ready=True attempts=6 source=local-scripted`, `G1_RC=0`;
    в JSON `solved=3/3` в каждом режиме, `steps_avg 1.0 / 4.0`, `tokens_est_avg 70.3333 / 58.6667`,
    `wall_sec_avg 0.0424 / 0.0003`, `delta steps −3.0`, `tokens_real_avg null`, `checks_passed true`.
14. Пилот gen2: `… --generation 2 --out /tmp/l8ca_merge_pilot_g2.json`
    → `pilot: generation=2 model=own/gpt-6.1-sol ready=True attempts=6 source=local-scripted`, `G2_RC=0`;
    `steps_avg 1.0 / 4.0`, `wall_sec_avg 0.059 / 0.0004`, `delta steps −3.0`, `checks_passed true`.
15. Полный прогон после слияния (фон, вывод `/tmp/l8ca_merge_full.txt`):
    `env PYTHONPATH=backend:harness/src:. …/python -m pytest backend/tests -q --continue-on-collection-errors`
    → `122 failed, 7813 passed, 34 skipped, 32 warnings, 81 errors, 5 subtests passed in 1068.22s (0:17:48)`.
    RC фонового процесса не перехвачен (nohup); по строке summary это RC=1, точный RC=2 зафиксирован
    только для п. 9. Списки из `/tmp/l8ca_merge_failed.txt` / `_errors.txt`:
    `diff …` → `FAILED_IDENTICAL_TO_BASELINE`, `ERROR_IDENTICAL_TO_BASELINE` (122/81 как в
    сохранённом прогоне чистой HEAD `0e75d9a`). `PASSED_DELTA=7813−7733=80` — ровно 19+26+35
    новых тестов (свои + LIVE), новых падений/ошибок нет. Baseline-файл
    `/tmp/l8ca_pytest_baseline_full.txt` — результат **прошлой** сессии, используется только для
    сравнения списков и не выдаётся за проверку этой сессии.
16. Проверка на заглушки: `grep -rnE '\b(TODO|FIXME|NotImplementedError)\b|except:|return None *# *later' <файлы пакета>`
    → `NO_STUBS`; `grep -rnE '^\s+pass\s*$' …` → `NO_BARE_PASS`.

## Что не вышло и почему

- **[PARTIAL — пункт 5, перезапуск контроллера на `own/gpt-6.1-sol`]:** дефолт сменён в коде
  (`code_action_pilot.py:27`), `generation_two()` и CLI `--generation 2` проверены реальным
  прогоном (п. 14), но сам перезапуск контроллера харнесса после gate — прерогатива контроллера,
  а не агента в worktree. `HARNESS_MODEL` в этой сессии не менялся, живых платных вызовов не было.
  Следующий конкретный шаг контроллера: после gate перезапустить контроллер с дефолтом
  `own/gpt-6.1-sol` и записать фактический model id в новый отчёт.
- **[Не дефект — красный общий прогон]:** `pytest backend/tests -q` останавливается на 19
  исторических collection error (отсутствующие в worktree `deploy/...`/`researchers/...`), список
  равен базовому. Полный прогон с `--continue-on-collection-errors` имеет 122 failed / 81 errors,
  списки также равны базовому; `+80 passed` — новые тесты. Тесты не ослаблялись, чужие падения не
  чинились (вне scope này). Вердикт PASS относится к приёмке пакета, а не к утверждению, что весь
  исторический backend зелёный.
- **[Честный отказ — реальные токены/цена пилота]:** валидного ключа платной модели нет,
  поэтому `tokens_in`/`tokens_out`/`tokens_real_avg` равны `null`, а не нулю. `tokens_est` помечен
  как `chars/4`; `source=local-scripted` означает, что *ответ агента* подан сценарием, но файлы
  меняются и проверяются по-настоящему. Подмены scripted-результата живым вызовом нет.
- **[Ограничение исполнения]:** `unshare --net` требует привилегий; здесь он доступен
  (`namespace=true`). На узле без прав включается запасной рубеж — запрет сокетов в Python, и это
  честно пишется в наблюдении. `RLIMIT_AS` не изолирует от злонамеренного кода вне Python: код-блок
  — доверенный режим для ролей с правом `files.write`, а не замена контейнерной песочницы.
- **[BLOCKED — нет]:** конфликт был разрешён без потери смысла, коммит слияния сделан. SCOPE-CUT нет.
- **Ревизия задания (самопроверка перед финалом):** п. 1 DONE (п. 10 отчёта), п. 2 DONE (п. 10,
  `test_repo_map.py`), п. 3 DONE (`context_chars=3880` при лимите 4000), п. 4 DONE (п. 13),
  п. 5 PARTIAL (код DONE, перезапуск контроллера — вне прав агента), п. 6 DONE (п. 5, 9, 15),
  доп. п. 7 DONE (`f8e6578`). Итог `COMPLETION: PARTIAL 5/6`.
- **Границы:** коммиты и слияние сделаны **только в свою ветку** `autopilot/L8-CODE-ACTION`
  (`0c58100`, `f8e6578`, затем коммит этого отчёта). `main`/LIVE не изменялись, деплой и откат
  сохранённой работы не выполнялись.
