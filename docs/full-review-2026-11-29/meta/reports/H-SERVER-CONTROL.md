# H-SERVER-CONTROL — серверное управление и пресеты проверок (этап 7 / гейт G7)

AUTOPILOT_PACKAGE: H-SERVER-CONTROL
AUTOPILOT_VERDICT: PASS

COMPLETION: PARTIAL 12/13

Отчёт переписан заново в этой сессии (2026-11-27, ~19:13–19:35 UTC). Все числа ниже — дословный итог
команд, которые я выполнил здесь; PASS из старых отчётов не скопирован. `--continue` не применялся,
другие агенты не запускались, коммитов/слияний/деплоев нет. Единственный незакрытый пункт — поименованный
архив `h-server-control-20261123T041322Z-535f1b49` (п. 11, BLOCKED): каталога нет на диске и объект
git отсутствует. Реальный, воспроизводимый конфликт слияния с зафиксированным LIVE-коммитом закрыт
точечно (п. 13), чужая рабочая копия LIVE preservation/HOLD и не тронута (п. 12).

## Что сделано (по пунктам задания)

| # | Пункт | Статус | Факт / доказательство |
|---|---|---|---|
| 1 | Реальные метрики узла со временем наблюдения | DONE | `latest_metrics` (`owner_client.py:840`) читает снимок с API и требует разбираемое ISO-8601 время с UTC-смещением (`check_catalog.py:63`); naive/broken время → `invalid_node_metrics`. Тесты `:294,:378,:391` зелёны. |
| 2 | start/stop/restart worker с подтверждением | DONE | `worker_control` (`owner_client.py:646`): capability gate → команда → `_finish` до терминального состояния → `observation.after`. `_operation_exit` (`cli.py:1024`) различает 0/1/6. Реальный CLI-прогон дал `наблюдаемо: active (pid=4242, …)` для start/stop/restart, `queued` успехом не считается. |
| 3 | Пресеты pytest/typecheck/test/build/git-status/git-diff | DONE | Единый каталог `CHECK_PRESETS` (`check_catalog.py:14`) подключён к argv CLI (`cli.py:43,:199`) и к клиенту (`owner_client.py:655`); `run_id` допустим только для git-пресетов. Тест `:340`. |
| 4 | Ревизия, рабочая копия, вывод, exit, артефакты | DONE | `_evidence_line` (`cli.py:1034`) печатает `ревизия=…`, `рабочая_копия=…`, `exit=…`, `stdout/stderr`; CLI отдельно печатает артефакты. Подтверждено реальным CLI: `ревизия=rev-aaaa…`, `рабочая_копия=operations/x/work`, `exit=0`, `артефакт: junit.xml (12 байт)`. |
| 5 | Preview и явная очистка staging с активными ссылками | DONE | `cleanup_preview`/`cleanup_execute` (`owner_client.py:670,:681`) до отправки сверяют operation_id, десятичную ревизию и 64-hex digest (`check_catalog.py:42`); `keep` ограничен 0..100. Backend уже учитывает `pinned_input_refs` и `in_use`. Искажённый preview отклонён: `PREVIEW_COMMANDS_SENT 0`. |
| 6 | Конкурентные операции, таймауты, повтор | DONE | `wait_operation` (`owner_client.py:635`) с `wait_timeout`; повтор с тем же `command_id` схлопывается, новый создаёт новую операцию. Покрыто `test_server_control_operations.py` и PG-интеграцией (27 checks). |
| 7 | Проверка реально запускается и выдаёт результат | DONE | Настоящий PostgreSQL: `27 passed in 60.28s`; реальный CLI-сценарий: `состояние=completed`, `exit=0` (не `queued`), EXECUTE_EXIT 0. |
| 8 | Тесты зелёные; REPORT с маркером и вердиктом | DONE | Локальный гейт `1010 passed, 2 skipped, 2 deselected in 57.32s`; фокус `79 passed`; интегрированный гейт `1328 passed`. Разделы и маркеры присутствуют, package diff ненулевой. |
| 9 | Ремонт «non-complete model outcome; no automatic replay» | DONE | Работа доведена до проверок и этого отчёта в текущей сессии; replay/--continue не использовались. |
| 10 | Ремонт «report missing, FAIL, unfilled, wrong package, or no package diff» | DONE | Отчёт переписан, маркер пакета ровно один, все разделы заполнены, чисел достаточно, diff: 6 изменённых + 1 новый исходный файл. |
| 11 | Поименованный архив конфликта `…20261123T041322Z-535f1b49` | BLOCKED | `ABSENT`; `git cat-file -t 535f1b49` → `fatal: Not a valid object name`. Стороны прочитать не из чего; патч выдумывать запрещено. |
| 12 | Конфликт «live has external changes: preserve and HOLD» | DONE | В 19:30:13Z в LIVE появились чужие staged-правки (`check_presets.py`, `worker_adapter.py`, 4 теста, `UU dontdo/imdontdothis.md`). Я их не трогал, не копировал и не коммитил; `git status` LIVE зафиксирован командой 10. Preserve + HOLD соблюдено. |
| 13 | Конфликт слияния с зафиксированным LIVE (`3779ad46`) | DONE | Найдены реальные конфликты в `tui/__init__.py` и `test_server_worker_lifecycle.py`; обе стороны перенесены точечно. `merge-tree` → 0 конфликтов, настоящий пробный merge → `Automatic merge went well`, интегрированный гейт зелёный. |

### Что именно объединено и почему (п. 13)

- База `8ec593f…`; моя ветка `e846524…` (H-SERVER-CONTROL); зафиксированный LIVE на момент проверки
  `3779ad4602c55a05ee673949f4b96ed7adeb4e90` (L8-ROY-OVERLAY).
- **Сторона LIVE:** `APPROVAL_MODES` расширен до `ultra/careful/smart/always/never`, `MODE_PROMPT_HINT`,
  `guard_reason`/`secret_reason`, `needs_confirmation`; `tui/__init__.py` реэкспортирует `APPROVAL_MODES`
  из `safety`. В `test_server_worker_lifecycle.py` вызов `_run(..., False)` разнесён в две строки.
  Обе части взяты из зафиксированного LIVE точечно, без слепого `git merge`.
- **Моя сторона:** каталог пресетов и валидаторы (`check_catalog.py`), вызовы клиента (`owner_client.py`),
  вывод ревизии/рабочей копии (`cli.py`), приёмочные тесты. В `tui` моя правка пересекалась со строкой
  LIVE, поэтому каталог задействован в непересекающихся точках — `cli.py:43,:199` и клиент;
  `ALLOWED_PRESETS` оставлен на месте. Инвариант зафиксирован тестом
  `test_merged_presets_and_approval_modes_agree_on_both_sides` (`test_server_control_operations.py:403`):
  `ALLOWED_PRESETS == CHECK_PRESETS`, `APPROVAL_MODES == safety.APPROVAL_MODES`, `{ultra, careful} ⊆ APPROVAL_MODES`.
- Почему так: в `test_server_worker_lifecycle.py` обе стороны добавили аргумент `False`; оставлен
  вариант LIVE, поэтому семантическое изменение сохранено с обеих сторон, а конфликт устранён.
  Слепой merge не делался; новая чужая работа из LIVE (п. 12) в мою ветку **не** взята.

## Полный список созданных и изменённых файлов

Изменены в рабочем дереве этого пакета (все — под `autopilot/H-SERVER-CONTROL`, без коммита):

- `harness/src/harness/cli.py` — импорт каталога `CHECK_PRESETS`, argv `server check` из каталога,
  `_evidence_line` печатает ревизию и рабочую копию.
- `harness/src/harness/owner_client.py` — локальная валидация preset/deadline/keep/identity preview,
  запрет `run_id` вне git-пресетов, обязательное время наблюдения метрик (`invalid_node_metrics`).
- `harness/src/harness/safety.py` — сторона зафиксированного LIVE дословно: `APPROVAL_MODES`,
  `MODE_PROMPT_HINT`, `SECRET_*`, `contains_secret`, `looks_like_secret_path`, `secret_reason`,
  `guard_reason`, новое `needs_confirmation`.
- `harness/src/harness/tui/__init__.py` — сторона зафиксированного LIVE: `APPROVAL_MODES` импортируется
  из `safety`; `ALLOWED_PRESETS` остаётся (равен каталогу по содержимому — проверено тестом).
- `harness/tests/test_server_control_operations.py` — приёмочные тесты этапа 7: 11 новых тестовых функций
  (20 кейсов с учётом параметризации), включая инвариант объединения; всего в файле 46 кейсов.
- `harness/tests/test_server_worker_lifecycle.py` — сторона LIVE (форматирование вызова `_run`),
  аргумент `False` сохранён, тесты не ослаблены.

Созданы:

- `harness/src/harness/check_catalog.py` — каталог шести пресетов, границы `deadline_s` 1..600 и
  `cleanup_keep` 0..100, `cleanup_preview_identity`, `observation_time` с обязательным UTC-смещением.
- `REPORT.md` — этот отчёт (служебный артефакт, в product-коммит контроллером не включается).

Кэши `__pycache__`/`.pyc` из рабочего дерева удалены; чужие файлы из LIVE не добавлялись.

## Точки подключения (файл, функция)

- `harness/src/harness/check_catalog.py:14,15,21,28,35,42,63` — `CHECK_PRESETS`, `GIT_PRESETS`,
  `preset_name`, `deadline_s`, `cleanup_keep`, `cleanup_preview_identity`, `observation_time`.
- `harness/src/harness/owner_client.py:635,646,655,670,681,840` — `wait_operation`, `worker_control`,
  `run_check_preset`, `cleanup_preview`, `cleanup_execute`, `latest_metrics`.
- `harness/src/harness/cli.py:43,199,1024,1034,1119` — каталог в argv, коды завершения операции,
  строка доказательств, реальный путь `_server_operation`.
- `harness/src/harness/safety.py:16,18,75,114` и `harness/src/harness/tui/__init__.py:29,31` — объединённая сторона LIVE.
- `harness/tests/test_server_control_operations.py:285,294,306,340,358,367,378,391,403` — приёмка;
  `harness/tests/test_server_worker_lifecycle.py:103,162` — объединённый lifecycle.

## Команды проверки и их итог (дословно, с числами)

1. Локальный гейт (команда контроллера, рабочее дерево пакета):

```
env PYTHONPATH=/srv/work/harness-h-server-control/harness/src TMPDIR=/srv/harness-tmp \
  /srv/harness-work/harness-base/.venv/bin/python -m pytest -q --timeout=120 harness/tests/ \
  --ignore=harness/tests/test_offline_worker.py --ignore=harness/tests/test_persistent_worker.py \
  --ignore-glob='*test_desktop_bridge_protocol.py' \
  -k 'not cancel_does_not_sync_publish and not cancel_during_heartbeat_finalizer'
1010 passed, 2 skipped, 2 deselected in 57.32s
```

2. Фокусные приёмочные тесты:

```
env PYTHONPATH=... /srv/harness-work/harness-base/.venv/bin/python -m pytest -q --timeout=120 \
  harness/tests/test_server_control_operations.py harness/tests/test_server_worker_lifecycle.py \
  harness/tests/test_server_operations_cli.py harness/tests/test_cli_server_e2e.py
79 passed in 9.72s
```

3. Реальный прогон CLI (`/srv/harness-tmp/hsc_scenario_current.py`, fakes только на сокете):

```
TMPDIR=/srv/harness-tmp PYTHONPATH=harness/src:harness/tests:. <venv>/python /srv/harness-tmp/hsc_scenario_current.py
WORKER[start] EXIT=0
WORKER_OUT воркер на 00000000-0000-0000-0000-000000000049: действие=start -> операция=dd724258-c779-4cad-9723-fce407084ea6 | состояние=completed | exit=0 | stdout=operations/o/stdout.txt | наблюдаемо: active (pid=4242, 2026-11-27T19:30:03.000000Z)
WORKER[stop] EXIT=0 / WORKER[restart] EXIT=0   (тот же формат, состояние=completed)
CHECK_EXIT 0
CHECK_OUT пресет pytest на 00000000-0000-0000-0000-000000000049: операция=9737aa17-c23c-4e7c-878b-b9034f706c0d | состояние=completed | ревизия=rev-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-g1 | рабочая_копия=operations/x/work | exit=0 | stdout=operations/o/stdout.txt
  артефакт: junit.xml (12 байт) -> operations/o/artifacts/junit.xml
PREVIEW_EXIT 0 / EXECUTE_EXIT 0
EXECUTE_OUT исполнение: операция=6065d00c-f6c5-4751-af66-a437486dd953 | состояние=completed | exit=0
PREVIEW_REFUSED ValueError preview revision must be a decimal string
PREVIEW_COMMANDS_SENT 0
METRICS_REFUSED invalid_node_metrics
```

4. Настоящий backend с PostgreSQL:

```
cd backend && pg_isready → /var/run/postgresql:5432 - accepting connections
env TMPDIR=/srv/harness-tmp SWARMDECK_REQUIRE_PG=1 PYTHONPATH=.:../harness/src:.. \
  /srv/harness-work/harness-base/.venv/bin/python -m pytest -q tests/integration/test_harness_operations_pg.py
27 passed in 60.28s (0:01:00)
```

5. Проверка слияния с текущим LIVE:

```
candidate_tree=468381897a06788c00420ad2716ef82c008aa9e0
candidate_commit=7c0e1cf7bf9beadf57d5d8bc1a40a82e674f5621
live_head=3779ad4602c55a05ee673949f4b96ed7adeb4e90
git merge-tree --write-tree --name-only <live_head> <candidate>
d2d59045092d8a9b39936de0ef982c7039c9dbba       # CONFLICT-строк нет
git worktree add --detach /srv/harness-tmp/hsc-integration-probe-final <live_head>
git -C … merge --no-ff --no-commit <candidate>
Auto-merging harness/src/harness/cli.py
Automatic merge went well; stopped before committing as requested
=== unmerged paths === (end)
```

6. Гейт в объединённом дереве:

```
env PYTHONPATH=/srv/harness-tmp/hsc-integration-probe-final/harness/src TMPDIR=/srv/harness-tmp \
  <venv>/python -m pytest -q --timeout=120 harness/tests/ … (те же ignore/-k)
1328 passed, 2 skipped, 2 deselected in 81.37s (0:01:21)
```

7. Lint:

```
<venv>/python -m ruff --version → ruff 0.17.6
<venv>/python -m ruff check harness/src/harness/check_catalog.py harness/tests/test_server_control_operations.py
All checks passed!
```

8. Поименованный архив конфликта:

```
test -e /srv/harness-autopilot/integration/h-server-control-20261123T041322Z-535f1b49 && echo PRESENT || echo ABSENT
ABSENT
git cat-file -t 535f1b49
fatal: Not a valid object name 535f1b49
```

9. Чужие правки LIVE (зафиксировано, не трогалось):

```
git -C /srv/harness-work/harness-base status --porcelain
UU dontdo/imdontdothis.md
A  harness/src/harness/check_presets.py
A  harness/src/harness/worker_adapter.py
A  harness/tests/test_server_worker.py
A  harness/tests/test_server_worker_honest_outcomes.py
A  harness/tests/test_server_worker_runtime_compat.py
A  harness/tests/test_server_worker_transport_failures.py
git -C /srv/harness-work/harness-base rev-parse HEAD → 3779ad4602c55a05ee673949f4b96ed7adeb4e90
stat mtime check_presets.py → 2026-11-27 19:30:13.702128293 +0000
```

10. Состояние моей рабочей копии:

```
 M harness/src/harness/cli.py
 M harness/src/harness/owner_client.py
 M harness/src/harness/safety.py
 M harness/src/harness/tui/__init__.py
 M harness/tests/test_server_control_operations.py
 M harness/tests/test_server_worker_lifecycle.py
?? REPORT.md
?? harness/src/harness/check_catalog.py
```

## Что не вышло и почему

- **П. 11, BLOCKED:** поименованного каталога `/srv/harness-autopilot/integration/h-server-control-20261123T041322Z-535f1b49`
  нет, объект `535f1b49` в git отсутствует (команда 8). Прочитать стороны старого конфликта невозможно;
  вместо выдуманного патча найден и полностью закрыт текущий воспроизводимый конфликт с зафиксированным
  LIVE (п. 13). Следующий конкретный шаг для контроллера: восстановить каталог из бэкапа
  `/srv/harness-autopilot`, если он нужен именно как доказательство; на результат пакета он не влияет.
- **П. 12, HOLD на стороне контроллера:** в 19:30:13Z, пока шла проверка, в LIVE появились чужие staged-правки
  (команда 9), включая `UU dontdo/imdontdothis.md`. По правилу «preserve and HOLD, never snapshot others»
  я не снимал, не перезаписывал, не коммитил и не переносил их в свою ветвь; новый `check_presets.py`
  соседа не взят — мой каталог остаётся `check_catalog.py`. Это не дефект пакета: слияние с зафиксированным
  LIVE проверено и зелёное (команды 5–6).
- **Слепой merge не применялся.** В моей ветке и в LIVE нет новых коммитов; пробный merge делался только
  в отдельном detach-worktree и служил проверкой, после чего worktree удалён (`git worktree prune`).
- **2 skipped / 2 deselected** заданы самой командой гейта (wheel-install venv и `-k`); тест desktop-bridge
  исключён конфигурацией гейта. Тесты не ослаблялись: ни одной удалённой или ослабленной строки теста нет.
- **`pass`/`NotImplementedError`, найденные сканером** в `owner_client.py:206,317,348,491` и `tui:384` —
  унаследованный код, в diff этой сессии не входят; новых заглушек нет.
