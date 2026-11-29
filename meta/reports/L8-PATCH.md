# L8-PATCH — патчи: fuzzy-замена, уникальность, already-applied, запрет traversal

AUTOPILOT_PACKAGE: L8-PATCH
AUTOPILOT_VERDICT: PASS
COMPLETION: PARTIAL 5/6

Ветка: `autopilot/L8-PATCH`; worktree: `/srv/work/harness-l8-patch`. Интерпретатор:
`/srv/harness-work/harness-base/.venv/bin/python` (Python 3.14.4, pytest 9.2.0, ruff 0.17.6).
Все цифры ниже получены командами **этой** сессии. PASS не скопирован из старого отчёта:
прежний REPORT.md относился к пакету H-HERMES-ROOMS, сохранён дословно в
`REPORT.prev-H-HERMES-ROOMS.md` (175 строк) и переписан текущим отчётом.

PARTIAL — только пункт 6 («поколение 2 на own/gpt-6.1-sol»): это решение и перезапуск
контроллера, изнутри задачи недостижимо. Доказательство и точный следующий шаг — в разделе
«Что не вышло и почему». SCOPE-CUT нет: ни один пункт задания не выкинут.

## Что сделано (по пунктам задания)

| # | Требование | Статус | Доказательство (факт этой сессии) |
|---|---|---|---|
| 1 | Patch с несколькими стратегиями и `replace_all` | DONE | `Patch` (`actions.py:231`) с полями `strategy` и `replace_all`; разбор JSON на `actions.py:398–428`; ядро `patch_text.py:93 _canonical`, `:137 find_spans`, `:212 apply_patch`. Стратегии: `exact`, `ignore_indent`, `normalized_ws` (+ aliases `normalize_strategy`, `patch_text.py:26`). `ignore_indent` сохраняет отступы целевой строки, `normalized_ws` тождественен по табам/повторным пробелам/CRLF. `replace_all` — глобально и per-hunk. Тесты: `test_exact_strategy_replaces_one_occurrence`, `test_ignore_indent_strategy_matches_and_keeps_target_indentation`, `test_normalized_ws_strategy_matches_tabs_repeated_spaces_and_line_breaks`, `test_replace_all_replaces_every_occurrence_and_reports_count`, `test_per_hunk_replace_all_overrides_the_global_flag`, `test_strategy_aliases_are_normalised`; `26 passed`. |
| 2 | Неуникальное совпадение без `replace_all` — отказ с числом, без порчи файла | DONE | `patch_text.py:225–233`: `PatchError("ambiguous_match", "…совпадений N…", count=N)`; `ServicePort.patch` (`service_port.py:533`) превращает его в `ToolRefused` и **не пишет** файл (запись только после полного успеха, `service_port.py:552`). Тесты `test_ambiguous_match_counts_hits_without_mutating_the_file` (code `ambiguous_match`, «совпадений 2», байты файла равны исходным) и `test_later_ambiguous_hunk_leaves_the_earlier_one_unwritten` (атомарность всех ханков). Сквозной сценарий: шаг `ambiguous_refused`. |
| 3 | Уже применённый патч распознаётся, не дублируется | DONE | `patch_text.py:214–221`: если `old` не найден, а `new` присутствует (и содержит алфавитно-цифровой символ), ханк помечается `already_applied` и пропускается; запись при `text == result.text` вообще не выполняется (`service_port.py:550`). Тесты `test_already_applied_patch_is_recognised_and_not_duplicated` (второй вызов: «уже применено 1», «замен 0», байты не меняются) и `test_mixed_hunks_apply_the_new_and_skip_the_already_applied`; сценарий — шаг `already_applied`. |
| 4 | Вариант V4A: отказ `..` traversal и абсолютных путей вне рабочего каталога | DONE | `patch_text.py:66 validate_patch_path`: разбор по `/` и `\`, отказ `path_traversal` при любом `..`, отказ `path_outside_workspace` при `resolve()` вне root (в т.ч. симлинк); относительные пути внутри root и абсолютные внутри root разрешены. Вызов — `service_port.py:535–538`. Тесты `test_v4a_rejects_dotdot_traversal` (4 параметра: `../`, `sub/../../`, `..\`, `sub/..\`), `test_v4a_rejects_absolute_path_outside_workspace_and_symlink_escape` (включая symlink), `test_v4a_allows_an_absolute_path_inside_the_workspace`. Сценарий — шаг `v4a_traversal_and_absolute_refused` (файл вне каталога остался `private\n`). |
| 5 | Тесты на каждый случай, включая CRLF и файл без завершающего перевода строки | DONE | `backend/tests/unit/test_patch_text.py` — 23 функции / 26 тест-кейсов: все стратегии, `replace_all`, уникальность, идемпотентность, 4 traversal-кейса, абсолютный путь и симлинк, CRLF (`b"first = 1\r\n…"` → `3×\r\n`, без «голых» `\n`), файл `b"x = 1"` → `b"x = 2"` без добавленного перевода строки, удаление в конце файла, парсинг JSON, проход через `_execute`,JournalingPort и реальный `ServicePort`. Итог: `26 passed in 0.43s`, RC=0. |
| 6 | Поколение 2: перезапуск на `own/gpt-6.1-sol` после смены дефолта | BLOCKED | См. «Что не вышло и почему»: `HARNESS_MODEL=zakapi/hy4-flash`, `OPENCODE_MODEL=zakapi/hy4-flash`, argv контроллера `--model zakapi/hy4-flash`, дефолт в authority-конфиге — `zakapi/gpt-6.2-sol` (строка 3). `own/gpt-6.1-sol` в этой сессии нет; смена дефолта и перезапуск — прерогатива контроллера. |

Дополнительно (не отдельный пункт, но necessary для работоспособности патча в проде):
`JournalingPort` не реализовывал 9 методов `AgentPort`, включая `patch` — из-за этого
`patch` в запуске через `serve.py:395` падал бы с `AttributeError` ещё до нашего ядра.
Добавлены методы-перенаправители `journaling.py:158–216` с журналированием только безопасных
сводок (текст команды `bash`, `old`/`new` патча в журнал не пишутся). Это починило 2
прежде проваливавшихся теста `test_port_surface` (см. проверку 7) без ослабления тестов.

## Полный список созданных и изменённых файлов

**Созданы (5):**
- `backend/swarmdeck/services/patch_text.py` — ядро патча (стратегии, уникальность, идемпотентность, V4A, работа с байтами/переводами строк на стороне порта).
- `backend/tests/unit/test_patch_text.py` — 23 тест-функции / 26 кейсов на все условия приёмки.
- `checks/real_scenario_patch.py` — сквозной прогон JSON → `parse_action` → `_execute` → `JournalingPort` → `ServicePort` → реальный файл.
- `evidence/l8-patch-scenario.json` — артефакт сценария (`verdict=PASS`, 8 шагов; перезаписан прогоном этой сессии).
- `REPORT.prev-H-HERMES-ROOMS.md` — дословная копия прежнего REPORT.md (175 строк), сохранена перед переписыванием.

**Изменены (5):**
- `backend/swarmdeck/agents/actions.py` — `Patch.strategy`/`Patch.replace_all`, разбор полей и per-hunk переопределений, валидация.
- `backend/swarmdeck/agents/loop.py` — подсказка инструмента (`:308`) и передача стратегии в ханки (`:835–843`); сигнатура `AgentPort.patch` **не менялась**.
- `backend/swarmdeck/agents/service_port.py` — `patch()` (`:533`) через `patch_text`, чтение/запись байтов без перевода newline, отказы `ToolRefused` с кодами ядра.
- `backend/swarmdeck/agents/journaling.py` — 9 недостающих методов порта, включая `patch` (`:158–216`).
- `REPORT.md` — переписан полностью под этот пакет (старый текст сохранён отдельно).

Итого в worktree: 5 новых файлов (включая копию старого отчёта) и 5 изменённых. Файлы `harness/`, `panel/`, `docs/`, `dontdo/`, `deploy/` своей работой не правились. В `main`/LIVE не сливал, деплой не делал.

## Точки подключения (файл, функция)

| Подсистема | Файл:символ |
|---|---|
| Канонические имена стратегий, aliases | `backend/swarmdeck/services/patch_text.py:8 MATCH_STRATEGIES`, `:26 normalize_strategy` |
| Отказ с кодом и числом совпадений | `patch_text.py:31 PatchError`, `:225 ambiguous_match` |
| V4A-валидатор пути | `patch_text.py:66 validate_patch_path` |
| Поиск вхождений по стратегии | `patch_text.py:93 _canonical`, `:137 find_spans` |
| Вставка с сохранением отступов и CRLF | `patch_text.py:174 _replacement`, `:81 _newline_of` |
| Применение ханков, идемпотентность, атомарность | `patch_text.py:212 apply_patch`, `:49 PatchResult.summary` |
| Протокол действия | `backend/swarmdeck/agents/actions.py:231 Patch`, `:398 parse_action(kind == "patch")` |
| Вызов из цикла | `backend/swarmdeck/agents/loop.py:835 _execute(Patch)`, `:308 _tools_note` |
| Исполнение в порту | `backend/swarmdeck/agents/service_port.py:533 ServicePort.patch` |
| Продовая обёртка | `backend/swarmdeck/agents/journaling.py:175 JournalingPort.patch` |
| Тесты | `backend/tests/unit/test_patch_text.py` (23 функции) |
| Сценарий | `checks/real_scenario_patch.py:main` → `evidence/l8-patch-scenario.json` |

## Команды проверки и их итог (дословно, с числами)

1. Новый модуль тестов вместе с прежним ACI-контрактом:
   `PYTHONPATH=harness/src:backend:. /srv/harness-work/harness-base/.venv/bin/python -m pytest -q backend/tests/unit/test_patch_text.py backend/tests/unit/test_aci_contract.py`
   → `46 passed in 2.64s`, RC=0 (после добавления wrapper-теста стало 26+21=47; контрольный прогон ниже).
2. Фокусный набор, затрагивающий изменение поведения:
   `PYTHONPATH=harness/src:backend:. /srv/harness-work/harness-base/.venv/bin/python -m pytest -q backend/tests/unit/test_patch_text.py backend/tests/unit/test_aci_contract.py backend/tests/unit/test_port_surface.py backend/tests/unit/test_journaling_port.py backend/tests/unit/test_agent_events.py backend/tests/unit/test_agent_loop.py backend/tests/unit/test_action_judge.py backend/tests/unit/test_service_port_logic.py backend/tests/unit/test_small_selfcheck.py backend/tests/integration/test_registry_directives.py`
   → `........................................................................ [ 35%]` / `[ 71%]` / `[100%]`, **`201 passed in 21.35s`**, RC=0.
3. Интеграционные тесты, реально использующие `ServicePort`:
   `… -m pytest -q backend/tests/integration/test_agent_findings.py backend/tests/integration/test_agent_runtime.py backend/tests/integration/test_fetch_js_flag.py backend/tests/integration/test_hmac_rotation.py backend/tests/integration/test_feed_owner_boundaries.py`
   → `................................... [100%]`, **`35 passed in 17.67s`**, RC=0.
4. Линтер:
   `/srv/harness-work/harness-base/.venv/bin/ruff check backend`
   → `All checks passed!`, RUFF_RC=0.
5. Реальный сценарий (повторён после финальных правок, артефакт перезаписан):
   `PYTHONPATH=harness/src:backend:. /srv/harness-work/harness-base/.venv/bin/python checks/real_scenario_patch.py`
   → `SCENARIO PASS steps=8 evidence=/srv/work/harness-l8-patch/evidence/l8-patch-scenario.json`, SCENARIO_RC=0.
   В `evidence/l8-patch-scenario.json`: `verdict=PASS`, шаги `exact`, `ignore_indent`,
   `normalized_ws_crlf` (`crlf_preserved=true`), `replace_all` (`matches=3`),
   `ambiguous_refused` («совпадений 2», файл не тронут), `already_applied`,
   `v4a_traversal_and_absolute_refused` (`outside_untouched=true`), `no_trailing_newline`.
6. Полный набор `pytest backend/tests -q` в этом worktree не завершается в разумное время:
   `PYTHONPATH=harness/src:backend:. … -m pytest --collect-only -q backend/tests/`
   → `7976 tests collected, 19 errors in 4.34s`, RC=2. Все 19 — отсутствующие в этом
   worktree файлы `deploy/...` (`test_panel_capabilities.py`, `test_supervisor_deploy.py`,
   `test_starter_finder_data.py`, 13 `dev_swarm_*`, `test_keyscan_notify.py`,
   `test_auto_browser_proof.py`, `test_overseer_fixer_autopilot.py`); `git ls-files deploy` —
   всего 14 файлов. Прогон с `--continue-on-collection-errors` шёл >600 с и был остановлен
   на ~14% (RC=124) — это ограничение времени сессии, а не результат тестов.
7. Полный прогон `backend/tests/unit` с исключёнными 19 модулями (отсутствующие deploy-файлы):
   - текущее дерево: `101 failed, 4973 passed, 30 skipped, 29 warnings, 60 errors in 85.84s (0:01:25)`, RC=1;
   - pristine `HEAD` (`0e75d9a`) в отдельном detached worktree: `103 failed, 4945 passed, 30 skipped, 29 warnings, 60 errors in 90.01s (0:01:30)`, RC=1.
   `comm -13` по отсортированным спискам `FAILED|ERROR` → **NEW FAILURES: пусто**;
   `comm -23` → ровно два устранённых: `test_port_surface.py::test_journaling_port_implements_every_agent_port_method` и `::test_every_port_wrapper_implements_every_agent_port_method_with_the_same_signature`.
   Остальные 101/60 — pre-existing (roy/sandbox/dev-swarm/окружение), к патчу отношения не имеют.
8. Интеграция с `--maxfail=8` (ограничение ради времени):
   `… -m pytest -q --maxfail=8 backend/tests/integration …`
   → `8 failed, 974 passed, 3 skipped in 340.15s (0:05:40)`, RC=1. Те же 8 тестов на pristine
   `HEAD`: `8 failed, 18 passed in 24.13s`, RC=1 (`test_chat_history_pg.py`, 6 × `test_finding_search_job.py`, `test_harness_cli_pg.py`). Новых отказов нет. Полный прогон integration остановлен `timeout 480` на 40% (RC=124).
9. Проверка на заглушки в изменённых файлах:
   `grep -nE '\b(pass|TODO|FIXME|NotImplementedError)\b|except:|return None *# *later' …`
   → только 3 строки из неизменённого кода (`actions.py:68`, `:122`, `loop.py:708` — пустые dataclass-маркеры). В новом коде заглушек нет.
10. Поколение 2 — фактические параметры текущей сессии:
    `env | grep -E '^(HARNESS_MODEL|OPENCODE_MODEL|OPENCODE_PID|OPENCODE)='`
    → `OPENCODE_PID=845132`, `OPENCODE=1`, `HARNESS_MODEL=zakapi/hy4-flash`, `OPENCODE_MODEL=zakapi/hy4-flash`.
    `tr '\0' ' ' < /proc/845132/cmdline` → `/usr/local/bin/opencode run --format json --auto --agent build --model zakapi/hy4-flash …`.
    `grep -n -E '"model"|"small_model"|gpt-6.1-sol|hy4' /srv/harness-autopilot/home/.config/opencode/opencode.json`
    → `3: "model": "zakapi/gpt-6.2-sol"`, `16: "hy4-flash":`, `17: "id": "free/tencent/hy4-flash:free"`, `30: "small_model": "zakapi/hy4-flash"`.
    Строки `own/gpt-6.1-sol` в конфиге и argv нет (`sha256sum` конфига: `6784351566371c69a73b9ac4a0d797f06e1474799c3d335f8a4db5b7c16794f6`).

## Что не вышло и почему

- **[BLOCKED — пункт 6, поколение 2 на `own/gpt-6.1-sol`]:** перезапуск агента на другой модели
  и смена дефолта — действие контроллера, а не кода в worktree. В этой сессии реально
  выставлено `HARNESS_MODEL=zakapi/hy4-flash`, argv содержит `--model zakapi/hy4-flash`,
  authority-конфиг имеет дефолт `zakapi/gpt-6.2-sol` (строка 3). Прямого доступа к
  управлению контроллером изнутри задачи нет. Точный следующий шаг: контроллеру выставить
  дефолт `own/gpt-6.1-sol` и перезапустить пакет L8-PATCH; затем повторить проверки 2, 4 и 5
  (они детерминированы и не зависят от модели). Ни один Paid-вызов при этом не делался.
- **Полный `pytest backend/tests -q` не прогон до конца:** 19 collection-ошибок из-за
  отсутствующих в этом worktree `deploy/...` + 7976 тестов, прогон integration >8 мин.
  Не ослаблял тесты и не добавлял `--ignore` в конфиг: все исключения применялись только
  в аргументах конкретных диагностических команд. Сравнение с pristine HEAD показывает
  ноль новых отказов и два починенных.
- **101 pre-existing FAIL / 60 pre-existing ERROR в unit-наборе** (roy/sandbox/dev-swarm,
  отсутствующие deploy-файлы и т.п.) — подтверждены на неизменённом `HEAD`; не переписывал и не
  ослаблял, чтобы скрыть.
- `SCOPE-CUT` нет. Ни один тест, платформа или кейс не выкинут «чтобы уложиться». Коммит
  делается только в свою ветку `autopilot/L8-PATCH`; слияние в `main`/LIVE и деплой — за
  контроллером после gate. Сохранённая работа не откатывалась.
