# H-BREAKAGE — breakage reporting: надзиратели и ревьюеры говорят

AUTOPILOT_PACKAGE: H-BREAKAGE

AUTOPILOT_VERDICT: PASS

Сессия: attempt `h-breakage-20261128T101808Z-5a2f2587`, worktree `/srv/work/harness-h-breakage`, входной HEAD `31251e3`, ветка `autopilot/H-BREAKAGE`. Все числа ниже — результат команд, запущенных в этой сессии; PASS из старых отчётов не скопирован, `--continue` и другие агенты не использовались.

## Что сделано (по пунктам задания)

1. **DONE — поломка watchdogs/reviewers даёт actionable отчёт, а не тихое молчание.** `BreakageReport` собирает три обязательные части `cause`/`detail`/`action`; пустые части заполняются, секреты вырезаются, длины ограничены, одинаковый сбой дедуплицируется. `BreakageReporter` пишет в журнал сессии и публикует в CLI/observer; отказ получателя фиксируется как `delivered=False` и не ронит запуск. Подключено к четырём путям: отказ JEV (`reviewer` для `jev_ask`, `watchdog` для плановой проверки),failed/partial ребёнок локальный и серверный, фатальный корень, сбой проверки STOP. Штатные finish/stopped/cancelled остаются тихими; опасное действие по-прежнему блокируется без вердикта. Подтверждено 49 точечными тестами и настоящим CLI-прогоном (п. 2).
2. **DONE — тесты зелёные, включая реальный путь.** Полный прогон `1732 passed, 2 skipped`; точная команда гейта контроллера `1588 passed, 2 skipped, 2 deselected`; фокус breakage `49 passed`. Реальный сценарий: отдельный свежий скрипт со штампом `hbreakage-fresh-20261128T1045Z` поднимал настоящий loopback HTTP-сервер, через подпроцесс запускал настоящий `harness.cli.main` с реальными `HttpModel`/`HttpJevBridge` (503 на `/v1/classify`) и проверял запись `breakage_report` в `session.jsonl`, наличие причины/детали/действия в выводе CLI и фактическое выполнение действия ревьюером/надзирателем. Оба прогона `CLI_EXIT: 0`; файл `smoke.txt` записан (7 байт). Дословный вывод — в разделе команд.
3. **DONE — адресный ремонт «report missing / FAIL / unfilled / wrong package / no package diff».** REPORT.md переписан с нуля по итогам этой сессии; отчёт контроллера проверен вызовом его же функции (результат ниже). Дифф пакета против merge-base непустой: ровно 10 файлов H-BREAKAGE, 1005 строк добавлено, 20 удалено. Исход FAIL/старые отчёты не перезаписывал и не выдавал за текущие.
4. **DONE — адресный ремонт «non-complete model outcome; no automatic replay».** Все пункты доведены до конца в этой сессии: код проверен, тесты прогнаны, конфликты сведены, отчёт записан. Ни один инструмент не повторялся как replay прежнего вызова, сессия не продолжалась через `--continue`.
5. **DONE — два сохранённых конфликта слияния и «preserve and HOLD» решены в свою ветку без слепого merge.** Прочитаны оба архива `/srv/harness-autopilot/integration/h-breakage-20261128T074113Z-c77c9295` (LIVE `691a049`) и `/srv/harness-autopilot/integration/h-breakage-20261128T092718Z-040aaf19` (LIVE `a8347b7`): в обоих `MERGE_MSG` — `Merge commit '31251e3…' into HEAD` и одни и те же 5 конфликтных файлов. Прочитаны архивные патчи `H-BREAKAGE-on-0c6e89e.patch` и `H-BREAKAGE-on-691a049.patch` с их разрешёнными хунками. Затем в своём worktree выполнен управляемый merge текущего LIVE (`9048090` на момент merge; позже другие агенты сдвинули LIVE на `c19ce2c`) с `--no-commit`, и все 5 конфликтов разрешены вручную, обе стороны сохранены:
   - `harness-app/src/shared/bridge-contract.json` (add/add): взята более новая сторона LIVE; моя устаревшая 596-строчная копия из более раннего пакета выброшена — файл вне scope H-BREAKAGE, чужую работу затирать нельзя.
   - `harness/README.md`: оставлены оба раздела — описание `harness plan ingest` из стороны LIVE и раздел «Отчёты о поломках» пакета; свежий раздел H-DIST-ORCH от `9048090` также присутствует.
   - `harness/src/harness/loop.py`: сохранены `child_limits`, проверка бюджета до вызова модели, промпт с `approval_mode`, расширенные `FATAL_REASONS`, токены/циклы и SQLite-сессия стороны LIVE; поверх них — `on_failure=self._report_jev_failure`, `breakage` в `Shared` и `ServerChildren`, диагностика фатального корня, отчёт о сбое проверки STOP и `QUIET_REASONS` стороны пакета.
   - `harness/src/harness/server_children.py`: сохранён `budget.add_cycle()` один раз на потреблённый итог ребёнка внутри блокировки; добавлены параметр `breakage`, `QUIET_OUTCOMES` и публикация отчётов вне блокировки.
   - `harness/tests/test_server_worker_lifecycle.py`: взятая форма вызова стороны LIVE (позиционный `False`) не ослабляет сценарии и assertions; гейт эти два теста и так deselects.
   Доказательство чистоты сведения: `git merge-tree --write-tree --merge-base=9048090 master <candidate tree>` → rc=0, без конфликтных сообщений; `git diff --name-only 9048090` содержит только 10 файлов пакета. LIVE не редактировался: `git status` там `## master` без изменений, MERGE_HEAD/commits/deploy не создавались, снимков чужого дерева не делал.

## Полный список созданных и изменённых файлов

В пакетном worktree (дифф против merge-base `9048090`, всего 10 файлов, `1005 insertions(+), 20 deletions(-)`):

- `harness/README.md` — разрешён конфликт двух разделов (оба сохранены).
- `harness/src/harness/breakage_report.py` — убрана неиспользуемая директива `noqa` (остальные строки без изменений).
- `harness/src/harness/jev.py` — `on_failure` и классификация отказа моста.
- `harness/src/harness/loop.py` — разрешён конфликт: обе стороны (бюджет/промпт LIVE + breakage пакета).
- `harness/src/harness/server_children.py` — разрешён конфликт: бюджет LIVE + breakage пакета.
- `harness/src/harness/session.py` — проекция отчёта для observer.
- `harness/tests/test_breakage_report.py` — импорты отсортированы ruff.
- `harness/tests/test_breakage_root_fatal.py` — импорты отсортированы ruff.
- `harness/tests/test_breakage_watchdog.py` — убран useless `return` в fake-мосте; импорты отсортированы.
- `harness/tests/test_server_children_breakage.py` — импорты отсортированы ruff.

`REPORT.md` заменён этим отчётом; предыдущая версия сохранена контроллером в `attempts/h-breakage-20261128T101808Z-5a2f2587/before/REPORT.md`. `__pycache__/` не трогал. Вне worktree создан только fresh-скрипт `/srv/swarm-tmp/harness/opencode/hbreakage_fresh_20261128T1045Z.py` и временные каталоги проверки; прод и LIVE не менялись.

## Точки подключения (файл, функция)

- `harness/src/harness/breakage_report.py:94` — `BreakageReport.build`; `:63` — `action_for`; `:217` — `BreakageReporter._write` (резервный лог при отказе журнала).
- `harness/src/harness/jev.py:193` — `JevGate._classify` (общий путь `evaluate`/`ask`); `:276` — `JevGate.ask`.
- `harness/src/harness/loop.py:144` — `AgentLoop.__init__` (JEV `on_failure`, `breakage`); `:167` — `_make_port` (проброс reporter в `ServerChildren` вместе с бюджетом); `:181` — `_run_child`; `:256` — `_report_breakage`; `:267` — `_report_jev_failure`; `:276` — `_stop_requested`.
- `harness/src/harness/server_children.py:101` — `ServerChildren.__init__` (одновременно `budget` и `breakage`); `:201` — `_project` (публикация отчётов вне блокировки, `add_cycle` внутри).
- `harness/src/harness/session.py:119` — `describe_step` (проекция `breakage_report` для observer).
- `harness/tests/test_breakage_watchdog.py:17,49,61` — регрессии reviewer/watchdog/отказа журнала.

## Команды проверки и их итог (дословно, с числами)

Все Python-команды: `/srv/harness-work/harness-base/.venv/bin/python`, из `/srv/work/harness-h-breakage` (для тестов — из `harness/`), `PYTHONPATH=src`, `PYTHONDONTWRITEBYTECODE=1`.

- До интеграции, `python -m pytest -q -rs tests/`: `1138 passed, 2 skipped in 61.67s (0:01:01)`, rc=0 (baseline пакетной ветки).
- После интеграции, точная команда гейта контроллера (`PYTHONPATH=/srv/work/harness-h-breakage/harness/src`, `-q --timeout=120 harness/tests/ --ignore=… --ignore-glob=… -k 'not cancel_does_not_sync_publish and not cancel_during_heartbeat_finalizer'`): `1588 passed, 2 skipped, 2 deselected in 76.84s (0:01:16)`, rc=0.
- После интеграции, `python -m pytest -q -rs tests/`: `1732 passed, 2 skipped in 80.06s (0:01:20)`, rc=0. Оба skip — `tests/test_installed_package.py:21` (нет wheel-install venv), тесты не отключались.
- Фокус пакета, `python -m pytest -q tests/test_breakage_watchdog.py tests/test_breakage_report.py tests/test_breakage_root_fatal.py tests/test_server_children_breakage.py`: `49 passed in 0.36s`, rc=0. Расширенный фокус с `test_jev.py`, `test_server_children_recovery.py`, `test_loop.py`: `122 passed in 0.86s`, rc=0.
- Реальный сценарий, `python /srv/swarm-tmp/harness/opencode/hbreakage_fresh_20261128T1045Z.py`, rc=0, дословно:

  ```text
  STAMP: hbreakage-fresh-20261128T1045Z; HTTP: [('GET', '/v1/models', 200), ('POST', '/v1/chat/completions', 200), ('POST', '/v1/classify', 503), ('POST', '/v1/chat/completions', 200)]; CLI_EXIT: 0
  {"source": "reviewer", "cause": "jev_unavailable", "detail": "запрос jev_ask: мост JEV не вернул пригодный вердикт", "action": "проверить настройки, доступность и формат ответа JEV; повторить проверку после восстановления"}
  STAMP: hbreakage-fresh-20261128T1045Z; HTTP: [('GET', '/v1/models', 200), ('POST', '/v1/chat/completions', 200), ('POST', '/v1/classify', 503), ('POST', '/v1/chat/completions', 200)]; CLI_EXIT: 0
  {"source": "watchdog", "cause": "jev_unavailable", "detail": "плановая проверка: мост JEV не вернул пригодный вердикт", "action": "проверить настройки, доступность и формат ответа JEV; повторить проверку после восстановления"}
  REAL_ACTION_FILE: /srv/swarm-tmp/harness/opencode/hbreakage-live-phayrjnd/work/smoke.txt bytes=7
  SMOKE_OK hbreakage-fresh-20261128T1045Z 1795862754.170351
  ```

- Сведение конфликтов, `git merge-tree --write-tree --merge-base=9048090dd086704f21277af4dea5b63d42f31641 master $(git write-tree)`: rc=0, без конфликтных строк; `git merge-tree --write-tree --merge-base=8ec593f master 31251e3` до repairs: rc=1, ровно 5 файлов из `MERGE_MSG`. `git diff --check master --` → rc=0, без вывода. `git diff --name-only 9048090 --` → ровно 10 файлов (см. список).
- `ruff check` на 5 файлах пакета (`breakage_report.py` и 4 breakage-теста): `All checks passed!`, rc=0. На четырёх исходных файлах LIVE (`jev.py`, `loop.py`, `server_children.py`, `session.py`) `ruff` показывает 12 ошибок, все присутствуют в чистом `master` и к пакету не относятся; тесты и конфиг ruff не менялись.
- REPORT проверен вызовом функции контроллера: `python3 -c "import sys; sys.path.insert(0,'/opt/harness-autopilot'); import autopilot as a; print(a.pkg_report(__import__('pathlib').Path('/srv/work/harness-h-breakage'),'H-BREAKAGE',True,'31251e3'))"` → `(True, True, …)`; marker=True, verdict=True, diff непустой.

## Что не вышло и почему

- Оригинал `harness-ux-handoff-review.md` в `/srv` не найден; дословные критерии §5 взяты из backlog (`/srv/harness-autopilot/backlog.json`, пакет `H-BREAKAGE`).
- Два штатных skip `test_installed_package.py:21` обусловлены отсутствием подготовленного wheel-install venv (`HARNESS_INSTALLED_PYTHON`, `HARNESS_BACKEND_INSTALLED_PYTHON`); обход не применялся.
- Внешняя модель, Telegram и прод не использовались: настоящий путь проверен через loopback и подпроцесс CLI. Итог контроллера после возврата ответа не заявляется как уже полученный.
- LIVE сдвигался другими агентами (`a8347b7` → `9048090` → `c19ce2c`) во время сессии; в конце проверки `git status` там `## master` без изменений. preserve and HOLD соблюдено: чужая ветка, индекс и журналы не тронуты.
- 12 ошибок ruff в неизменённых файлах LIVE не чинились, чтобы не расширять пакет чужеродными правками; первичные причины FAIL/transport_drop прошлых попыток (`outcome.json`, `retry.json`) относились к обрыву транспорта агента, а не к тестам — гейт у них был зелёным.

COMPLETION: DONE 5/5
