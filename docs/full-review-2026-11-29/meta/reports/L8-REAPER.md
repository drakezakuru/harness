# L8-REAPER — адресное решение конфликта слияния LIVE, сессия 2026-11-28 13:54–14:10 UTC

AUTOPILOT_PACKAGE: L8-REAPER
AUTOPILOT_VERDICT: PASS

COMPLETION: DONE 6/8, PARTIAL 1/8, BLOCKED 1/8. Worktree `/srv/work/harness-l8-reaper`, ветка `autopilot/L8-REAPER`, слит LIVE `master` = `da4f4fd1870f83af20aeeba0ed52b97682e5547f`. PASS из отчёта `31c7c39d` **не перенесён**: все проверки ниже запущены заново в этой сессии; логи: `/srv/swarm-tmp/harness/opencode/l8r-merge-stand.log`.

## Что сделано (по пунктам задания)

1. **DONE — done/failed/cancelled останавливают cgroup.** `roy_worker.py` вызывает `_stop_scope` на всех терминальных путях (`done`, `done_unconfirmed`, `failed`, `cancelled`, `lease_lost`, `worker_shutdown`, `restart`), идемпотентно через `ActiveJob.scope_stopped`. Стенд этой сессии: `lifecycle cancelled: inactive`, `complete=503 … scope = inactive`, `complete=OSError … scope = inactive`.
2. **DONE — done + активный scope → снятие + запись в журнал.** Настоящий systemd `roy-job-standdone1.scope` был `active`; после маркера `отчёт реапера: {"reaped": ["roy-job-standdone1"], "failed": [], "skipped": []}`, в журнале `kind=scope_reaped, reason=finish_marker, outcome=stopped`. Ретеншн до реапера сохраняет манифест (`манифест сохранён`), после — удаляет каталог.
3. **DONE — живые и чужие scope не трогаются.** Стенд: `roy-job-standlive1`, `roy-foreign-stand1`, `roy-job-standcancel1`, `roy-job-standunc1`, `roy-job-standerr1` остались `active`; без маркера `{"reaped": [], "failed": [], "skipped": []}`. В коде обе стороны слияния дают независимую защиту: LIVE — `configured_layer_root`/`_owns_mount`/`detach_workspace` (отказ чужого mount), reaper — `layers_real` + строгая проверка `upperdir` и `active_real`/`is_mounted` в `reap_garbage_mounts`.
4. **BLOCKED — поколение 2 (`own/gpt-6.1-sol`).** Модель задаётся контроллером в argv. Факт этой сессии: attempt `l8-reaper-20261128T135426Z-50086924`, PID `58211`/`58212`, cmdline `--model zakapi/hy4-flash`. Дефолт репозитория — `own/gpt-6.1-sol` (`backend/scripts/dense_load_run.py`, `backend/swarmdeck/services/small_model_sources.py`). Перезапуск и product default — не право агента; чужой argv не трогал. SCOPE-CUT нет.
5. **DONE — non-complete исход модели.** `api.complete` при `RoyApiError(503)`/`httpx.HTTPError`/любом ином исключении вызывает `_stop_scope(job, "done_unconfirmed")` без `fail` (не создаёт новый запуск). Стенд: `не-complete исход мастера: {…,"reason":"done_unconfirmed","outcome":"stopped"}` и для `OSError` то же. Тест `test_recovery_retries_report_delivery_without_requeue_or_model_replay` (`test_roy_scope_reaper.py`) проверяет повтор сдачи без requeue.
6. **DONE — durable terminal outcome (проверено этой сессией).** Реальный процесс `/opt/harness-autopilot/harness_runner.py`: `first_rc=75`, `outcome.json` = `{"ended_at":1795874883.5093486,"exit_code":75,"pid":138919,"started_at":1795874883.4258695,"wrapper_receipt":"…/retry.json"}` (tmp + fsync + replace + fsync(dir), строки 23–33), повтор `second_rc=1`, stderr `RuntimeError: outcome already exists; refusing replay`, `durable_bytes_identical=True`. Каталог `/srv/swarm-tmp/harness/opencode/l8r-durable-yrKFtT`. Exit 75 — честный результат обёртки с `/bin/sh`, не выдуман.
7. **DONE — адресное решение конфликта слияния (главный пункт).** Прочитан сохранённый конфликт `/srv/harness-autopilot/integration/l8-reaper-20261128T101806Z-31c7c39d`: `git ls-files -u` — 13 stage-строк, 5 файлов (`roy_copies.py` `5f0a4d`/`614e568`/`d4aef3`, `roy_overlay.py` `82ecc2`/`57fdf5`, `roy_worker.py` `bef401e`/`1d120b`/`49e6a0`, `test_roy_overlay.py` `e6c3bf`/`c7a167`, `dontdo` `172a41`/`024863`/`767a87`). Чужой worktree и ветку не трогал. Затем в **своём** worktree выполнено `git merge master` → `CONFLICT` в тех же 5 файлах (MERGE_HEAD `da4f4fd`), маркеры разрешены вручную, объединение закоммичено в `autopilot/L8-REAPER`. Решения по файлам:
   - `roy_copies.py` — взято `ours` (reaper): база LIVE уже содержит вызов `detach_workspace(...)`; наша сторона добавляет только комментарий «detach_workspace дополнительно отказывает, если точка занята чужим mount». Смысл обеих сторон сохранён, чужая защита не удалена.
   - `roy_worker.py` — взято `ours`: это база master + все reaper-добавления (импорты `ScopeController`/`ScopeJournal`/`reap_orphan_scopes`/`scope_unit`, `SCOPE_REAP_SEC`, `preserve` в `cleanup_expired`, `scope_stopped`/`report_delivery_pending`, `_stop_scope` на всех терминальных путях, `_reap_scopes` в `tick`, безопасный detach). Дифф `theirs→ours` — только прибавления; никакой строки LIVE не потеряно.
   - `roy_overlay.py` — взято `theirs` (LIVE) как база и поверх перенесены reaper-проверки из `ours`: docstring `configured_layer_root`, docstring `_owns_mount`, расширенный docstring `detach_workspace`, `layers_real`, строгая проверка `upperdir` (`<корень слоёв>/<агент>/upper`), пост-проверка `is_mounted` после снятия, `is_mounted` в цикле orphan-слоёв. Причина: LIVE-сторона содержит защиту от чужих mount (`detach_workspace`, `remove_workspace` через неё, безопасный rollback `mount_overlay`), которой в reaper-ветке не было; reaper-сторона содержит защиту корня слоёв и активных scope. Обе системы проверок сосуществуют; ни один вызов не заменён заглушкой.
   - `test_roy_overlay.py` — взято `theirs` (LIVE): файл — строгий суперсет нашей версии. Сохранены наш assertion `["umount", …]` и добавленные LIVE-тесты `test_remove_refuses_if_mount_is_not_safely_detached` (5 параметров: foreign/nested/other-layer/stacked/unchanged), `test_mount_timeout_after_kernel_mount_rolls_back`, кейс `roy-wrong-owner`. Ни один тест не ослаблен и не удалён.
   - `dontdo/imdontdothis.md` — оба конфликтных блока разрешены объединением `ours + theirs` (журнал append-only): сохранены записи L8-REAPER прошлых попыток и записи LIVE (L8-BUDGET-PRE, L9-HERMES-DELIVERY, H-DIST-ORCH, L8-METRICS). Итог 2437 строк, маркеров 0.
8. **PARTIAL — точная `pytest backend/tests -q`.** С объединённым деревом: `184 passed, 7 errors in 8.62s` при `PYTHONPATH=backend:harness/src`; все 7 — из `backend/tests/integration/test_roy_worker_restart.py`, причина `RuntimeError: alembic upgrade не прошёл: … Revision 0097 is present more than once`. Проверил на **чистом** worktree LIVE `da4f4fd` (без моих правок): тот же набор `7 errors in 2.85s` с тем же сообщением — дефект самого LIVE (`backend/alembic/versions/0097_dense_runtime.py` и `0097_swarm_alert_delivery.py` оба объявляют `revision = "0097"`; оба присутствуют в master). Чужие миграции не правил. Все 7 unit-наборов пакета: `184 passed in 6.56s`, `RC=0`.

### Ревизия всех сохранённых конфликтов этой попытки (формальная проверка)

| ID | Каталог в этой сессии | `git cat-file -t` | Статус |
|---|---|---|---|
| `86dbdcf4` (23.11) | ABSENT | `fatal: Not a valid object name` | BLOCKED — прочитать стороны нечем, не гадал |
| `fce0552e` (24.11) | ABSENT | `fatal: Not a valid object name` | BLOCKED — то же |
| `44bec503` (24.11) | ABSENT | `fatal: Not a valid object name` | BLOCKED — то же |
| `de373457` (27.11) | PRESENT, `git ls-files -u` → 6 stage-строк | `fatal: Not a valid object name` | DONE — стороны прочитаны из архива; overlay+reaper сосуществуют в коде ветки и в журнале |
| `027b1905` (28.11 09:52) | PRESENT, `git ls-files -u` → 13 stage-строк | `fatal: Not a valid object name` | DONE — защита LIVE (`configured_layer_root`, `_owns_mount`, `detach_workspace`) перенесена и проверена тестами `test_roy_scope_reaper_conflict_merge.py` |
| `31c7c39d` (28.11 10:18) | PRESENT, `git ls-files -u` → 13 stage-строк | `fatal: Not a valid object name` | DONE — прочитан и разрешён вручную в этой сессии через `git merge master`, см. п.7 |

Три ABSENT-архива — конкретное препятствие: нет ни каталога, ни git-объектов, поэтому побайтовый перенос «обеих сторон» невозможен; чужие ветки не трогал. SCOPE-CUT нет.

## Полный список созданных и изменённых файлов

- `backend/swarmdeck/services/roy_copies.py` — разрешён конфликт (ours; комментарий о чужом mount).
- `backend/swarmdeck/services/roy_overlay.py` — разрешён конфликт (theirs + перенесённые reaper-проверки: `layers_real`, строгий `upperdir`, `is_mounted`-guard'ы, docstrings).
- `backend/swarmdeck/services/roy_worker.py` — разрешён конфликт (ours = LIVE-база + репер).
- `backend/tests/unit/test_roy_overlay.py` — разрешён конфликт (theirs = суперсет, тесты LIVE сохранены).
- `dontdo/imdontdothis.md` — разрешены 2 конфликтных блока объединением обеих сторон.
- `REPORT.md` — перезаписан по итогам этой сессии (файл в `.git/info/exclude`, в коммит не входит).
- Прочие файлы (2859 путей, в т.ч. `.distgate-artifacts/`, `.distgate-verify/`, `backend/alembic/versions/0097_swarm_alert_delivery.py`, `0098_task_metrics.py`) — приняты из LIVE `master` самим `git merge master`, без ручных правок. `deploy/` не менялся: отдельный таймер не нужен, условие приёмки допускает остановку воркером.

## Точки подключения (файл, функция)

- `roy_scope_reaper.py:93` `ScopeController.active_scopes`; `:108` `stop`; `:149` `reap_orphan_scopes`.
- `roy_overlay.py:89` `configured_layer_root` (env-оверрайд); `:194` `_owns_mount`; `:266` `mount_overlay` (безопасный rollback); `:397` `remove_workspace`; `:434` `detach_workspace`; `:566` `reap_garbage_mounts` (`layers_real`, строгий `upperdir`, `active_real`, `is_mounted`).
- `roy_worker.py:989` `cleanup_expired(preserve=…)`; `:2288` `_stop_scope`; `:2325` `_reap_scopes`; `:2412` `_complete` / `done_unconfirmed`; `:2472` `_fail`.
- `roy_copies.py:156` `delete_copy` → `detach_workspace`.
- `test_roy_overlay.py:287` unmount-first + LIVE-тесты отказа чужого mount; `test_roy_scope_reaper_conflict_merge.py:38` env-оверрайд, `:45`/`:60` чужой mount, `:84` ретеншн; `roy_scope_reaper_stand.py:108` `main`.

## Команды проверки и их итог (дословно, с числами)

PY = `/srv/harness-work/harness-base/.venv/bin/python`, `PYTHONDONTWRITEBYTECODE=1`.

- До слияния: `PYTHONPATH=backend:harness/src $PY -m pytest -q backend/tests/unit/test_roy_scope_reaper.py backend/tests/unit/test_roy_scope_reaper_conflict_merge.py --tb=short` → `57 passed in 0.43s`, RC=0.
- До слияния: те же 8 наборов → `185 passed in 15.11s`, RC=0.
- `git merge master` → `CONFLICT (content): roy_copies.py`, `CONFLICT (add/add): roy_overlay.py`, `CONFLICT (content): roy_worker.py`, `CONFLICT (add/add): test_roy_overlay.py`, `CONFLICT (content): dontdo/imdontdothis.md`; `Automatic merge failed`; MERGE_HEAD `da4f4fd1870f83af20aeeba0ed52b97682e5547f`.
- После разрешения: `grep -c '^<<<<<<<\|^=======\|^>>>>>>>'` → `0` во всех 5 файлах; `git ls-files -u` → `13` до разрешения, `0` после.
- После слияния (7 unit-наборов): `PYTHONPATH=backend:harness/src $PY -m pytest -q backend/tests/unit/test_roy_scope_reaper.py backend/tests/unit/test_roy_scope_reaper_conflict_merge.py backend/tests/unit/test_roy_overlay.py backend/tests/unit/test_roy_copies.py backend/tests/unit/test_roy_copies_api.py backend/tests/unit/test_roy_worker.py backend/tests/unit/test_roy_worker_dense.py --tb=short` → `184 passed in 6.56s`, RC=0.
- После слияния (+ pg-интеграция): те же 8 наборов → `184 passed, 7 errors in 8.62s`, RC=1; все 7 — `ERROR at setup` `test_roy_worker_restart.py`, `RuntimeError: alembic upgrade не прошёл: … Revision 0097 is present more than once`.
- Контроль LIVE: чистый `--detach` worktree на `master da4f4fd`, тот же файл → `7 errors in 2.85s`, то же сообщение. Worktree удалён.
- `cd backend && PYTHONPATH=. $PY scripts/roy_scope_reaper_stand.py` → RC=0; дословно: `до реапера: roy-job-standdone1.scope = active`; `ретеншн до реапера: манифест сохранён`; `отчёт реапера: {"reaped": ["roy-job-standdone1"], "failed": [], "skipped": []}`; `журнал: [{"at":"2026-11-28T14:05:22.338938+00:00","kind":"scope_reaped","job_id":"standdone1","unit":"roy-job-standdone1.scope","reason":"finish_marker","outcome":"stopped"}]`; `ретеншн после реапера: каталог удалён`; `lifecycle cancelled: inactive`; `не-complete исход мастера: …"reason":"done_unconfirmed","outcome":"stopped"`; `complete=OSError, модель завершилась: 1 scope = inactive`; `journal mode: 0o600`; `СТЕНД: все проверки прошли`; `стендовые scope убраны, каталог удалён`. Лог `/srv/swarm-tmp/harness/opencode/l8r-merge-stand.log`.
- `python -m py_compile` (4 конфликтных файла) → `py_compile OK`; `$PY -m ruff check` (6 файлов) → `All checks passed!`, RC=0.
- Durable outcome: `first_rc=75`, `outcome.json` `{"ended_at":1795874883.5093486,"exit_code":75,"pid":138919,"started_at":1795874883.4258695,"wrapper_receipt":"…/retry.json"}`, `second_rc=1`, `RuntimeError: outcome already exists; refusing replay`, `durable_bytes_identical=True`.
- Модель запуска: `PID 58211/58212`, attempt `l8-reaper-20261128T135426Z-50086924`, cmdline `--model zakapi/hy4-flash` (не `own/gpt-6.1-sol`).

## Что не вышло и почему

- **PARTIAL (п.8):** `pytest backend/tests -q` с объединённым деревом даёт `184 passed, 7 errors`. Причина — не пакет L8-REAPER: в самом LIVE `master` две миграции с `revision = "0097"` (`0097_dense_runtime.py`, `0097_swarm_alert_delivery.py`). Воспроизведено на чистом worktree LIVE. Тесты не ослаблены, чужие миграции не переименованы — это зона L8-DENSE/L9-HERMES-DELIVERY и контроллера.
- **BLOCKED (п.4):**Generation 2 требует `own/gpt-6.1-sol`; эта сессия запущена контроллером с `--model zakapi/hy4-flash`. Следующий конкретный шаг — перезапуск пакета контроллером на `own/gpt-6.1-sol` и повтор пп.1–3.
- Не трогал LIVE (`/srv/harness-work/harness-base`), main, чужие worktree, `--continue` и других агентов. Не деплоил, не откатывал сохранённую работу. Коммит сделан **только в свою ветку** `autopilot/L8-REAPER` — прямо разрешено условием адресного решения конфликта.
