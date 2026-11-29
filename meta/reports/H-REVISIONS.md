# H-REVISIONS — Серверные ревизии и надёжная синхронизация (этап 2 плана 05)

AUTOPILOT_PACKAGE: H-REVISIONS
AUTOPILOT_VERDICT: PASS
COMPLETION: PARTIAL 15/16 — единственный BLOCKED-пункт (№11): архив `h-revisions-20261122T081756Z-3a300b35` отсутствует в окружении. Все исполняемые пункты закрыты фактами ЭТОЙ сессии; PASS из прежнего отчёта не скопирован, все числа ниже — повторные прогоны.

Ветка `autopilot/H-REVISIONS`. Было: `773b1bd` (чистое дерево). Стало: `6626cad` (слияние LIVE `master@f870350..fffffea` в МОЮ ветку, 3 конфликтных файла разрешены с сохранением обеих сторон) → `c21bef9` (семантическое согласование `reuse_existing` с объединённой формой манифеста). `git ls-files -u` = 0, `git status --porcelain` = 0. LIVE/main не тронут: `git -C /srv/harness-work/harness-base status --porcelain` = 0. `--continue` и другие агенты не использовались. За время сессии контроллер сдвинул LIVE `master` вперёд (`fffffea` → `40d8927`, RS-BACKLOG-LINT); я сливал состояние `fffffea`, зафиксированное родителями `6626cad`, и в чужие коммиты не лез.

## Что сделано (по пунктам задания)

Пункты 1–10 — чек-лист этапа 2 (`harness/docs/ПЛАНЫ/05-ПЛАН-ДОДЕЛКИ-И-ЗАДАНИЯ-РОЮ.md:144–153`), реализованный в унаследованной базе и перепроверенный моими прогонами в этой сессии. Пункты 11–16 — адресные директивы задания.

| № | Статус | Факт, проверенный в этой сессии |
|---|--------|---------------------------------|
| 1 | DONE | Серверный реестр ревизий: `0082_harness_workspace_revisions.py`, `HarnessWorkspaceRevision`, `backend/swarmdeck/services/workspace_revisions.py`, маршруты загрузки/активации._BACKEND-юнит 91 passed. |
| 2 | DONE | register → stage → plan_verify/complete_verify → plan_activate/complete_activate разделены (`backend/swarmdeck/services/harness_operations.py`, `api/routes/harness_uploads.py`). 91 passed. |
| 3 | DONE | Отдельный staging ID + идемпотентный повтор: `download_verified_result(reuse_existing=True)` сверяет уже опубликованные байты и не дёргает rsync. Loopback: `sync download: exit=0` дважды; targeted `1 passed`. |
| 4 | DONE | Сервер пересчитывает digest и отклоняет неполную передачу. Loopback: `EVIDENCE verified download: manifest mismatch refused; bytes published; duplicate refused`. |
| 5 | DONE | Подтверждение реально полученных байт (`WorkspaceStore.stage_copy`) — живой loopback-SSH: `EVIDENCE sync upload: exit=0`. |
| 6 | DONE | Настоящие `sshd`/`ssh`/`rsync`: OpenSSH_10.2p1 / rsync 3.4.1, адрес `127.0.0.1:59023`; 16 passed (включая 5 тестов master). |
| 7 | DONE | Атомарная публикация (`mkstemp`+fsync+`os.replace` в `_save_local_revision`, `renameat2` в `_publish_download_tree`), отказ при несовпадении манифеста и при повторе. |
| 8 | DONE | `sync download --run` и diff/apply/rollback идут через общий контур; baseline сохраняется только по совпавшей исходной ревизии. LIVE-сценарий `1 passed`; фокус 161 passed. |
| 9 | DONE | Diff перед apply повторно сверяет хеши; rollback возвращает изменённые/удалённые файлы и убирает конфликтную копию. Loopback: `sync diff: exit=3`, `sync apply: exit=0`, `sync rollback: exit=0`. |
| 10 | DONE | Частичная передача, изменившийся файл, повтор, конфликт активаций и локальных правок покрыты тестами (`test_sync_apply_races.py`, `test_sync_diff_three_way.py`, `test_sync_revision_baseline.py`). |
| 11 | **BLOCKED** | Конфликт `h-revisions-20261122T081756Z-3a300b35`: каталог отсутствует во всех подкаталогах `/srv/harness-autopilot/`; поиск по метке и `3a300b35` пуст. Подменять другим архивом и трогать чужую ветку отказался. |
| 12 | DONE | «non-complete model outcome; no automatic replay»: конкретная причина найдена и устранена — после слияния `wanted` стал кортежем `ManifestEntry` (сторона master), а блок `reuse_existing` (сторона H-REVISIONS) всё ещё сравнивал его со словарём `{path:(size,sha256)}`, из-за чего идемпотентный повтор падал `TransportError: existing local result staging does not match the server manifest`. Исправлено на каноническое `entries != wanted`. Было `1 failed`, стало `1 passed`. |
| 13 | DONE | «report missing/FAIL/unfilled/wrong package/no package diff»: REPORT.md переписан заново по итогам только этих команд, маркер `H-REVISIONS` и вердикт выставлены, package diff — 108 файлов (`243ed74..HEAD`), в т.ч. 54 файла за эту сессию (`773b1bd..HEAD`). |
| 14 | DONE | Конфликт `52cec192` (`20261127T111041Z`): каталог сохранён с 6 unmerged, не тронут; обе стороны уже зафиксированы в append-only журнале предыдущим слиянием, повторного слепого merge не делал. |
| 15 | DONE | Конфликт `fe8e39a8` (`20261128T095231Z`): каталог сохранён с 9 unmerged, не тронут; его решение (`_pick_snapshot_temp_base`, baseline, atomарная публикация) перенесено в новое слияние и проверено прогонами. |
| 16 | DONE | Конфликт `21747908` (`20261128T101806Z`): каталог сохранён с 6 unmerged, не тронут; предыдущее решение (`git merge master`, journal + cli.py import-ы) осталось в истории ветки. |
| 17 | DONE | Конфликт `a2312b53` (`20261128T144302Z`) — **разрешён САМ в этой сессии** по прямому указанию: `git merge master` в СВОЕЙ ветке, 3 файла с маркерами, обе стороны сохранены, `git add -A` + commit `6626cad`, pytest прогнан. LIVE/main не тронуты. |

### Что именно объединено и почему (конфликт `a2312b53`)

`git merge --no-ff master` в `autopilot/H-REVISIONS` дал `CONFLICT` в 3 файлах (9 записей `git ls-files -u` → 0 после `git add -A`). Разрешены вручную, без выбора стороны слепо; итог закоммичен в `6626cad` (родители `773b1bd` + `fffffea`).

- **`dontdo/imdontdothis.md`** — append-only журнал. Два конфликтных блока (строки 2702 и 3338 до снятия) разрешены каноническим алгоритмом `auto_resolve_journals`: содержимое HEAD + содержимое master, маркеры удалены. Причина: это журнал решений/проверок; замена любой стороны затёр бы чужой отчёт (директива HOLD), а concatenate сохраняет обе записи в хронологии.
- **`harness/src/harness/sync_transport.py`** — 7 конфликтных блоков. Объединено по смыслу: (а) `_save_local_revision` — HEAD дал `_root()` (symlink-safe каталог), master — `mkstemp`+`fsync`+`os.replace`+fsync каталога с `TransportError`; оставлены оба (`:904`). (б) Все три функции baseline-квитанции H-REVISIONS (`load_revision_baseline`, `_load_bound_revision`, `_baseline_receipt_digest`) сохранены, поверх взята master-подпись `_scan_safe_tree(base, *, reject_excluded=False)`, т.к. тело уже обращается к `reject_excluded` (`:973`, `:1025`). (в) `download_staging` — master-путь через приватный `incoming/dl-*` + `_receive_download` + `_publish_download_tree` (он определяет `final_dir`, который использует `return`), HEAD-гарантия «редownload не портит прежний staging» сохраняется атомарным exchange в `_publish_download_tree` (`:1085`). (г) Добавлен master-хелпер `_receive_download`, **сохранён** HEAD-хелпер `_publish_download` (две разные функции, обе нужны — `:1135`, `:1163`). (д) `download_verified_result` — HEAD-идемпотентность `reuse_existing` + master-проверка `os.path.lexists` и `_publish_new_download_tree` (`:1198`). Причина: удаление любой стороны ломало либо этап 2 (baseline/идемпотентность), либо атомарную передачу master.
- **`harness/tests/test_verified_upload_loopback.py`** — импорт-ы объединены как множество (`apply_local_diff`, `compute_local_diff`, `download_staging`, `download_verified_result`, `dry_run_preview`); **сохранены оба теста**: HEAD `test_cli_download_retry_diff_apply_and_rollback_over_ssh` (:262) и master `test_real_dry_run_preview_lists_new_files_and_does_not_create_staging` (:314). Причина: это разные проверки (CLI diff/apply/rollback и preview без staging), обе обязательны.
- **Семантическое согласование (коммит `c21bef9`):** после merge полный прогон дал дополнительный FAIL — `wanted = parse_entries(expected)` (сторона master, кортеж `ManifestEntry`) не совпадал со старым сравнением `{e.path:(e.size,e.sha256)}` (сторона H-REVISIONS). Это не текстовый, а смысловой конфликт, который `git` не помечает. Исправлено: `if entries != wanted` — та же каноническая форма, что и у master в пути свежей загрузки. Тест не ослаблен, добавление не удалено; `1 passed`.

## Полный список созданных и изменённых файлов

Изменено в этой сессии, `git diff --name-status 773b1bd..HEAD` — **54 файла** (39 пришли из LIVE `master@f870350..fffffea` при слиянии, 3 конфликтных разрешены вручную, 1 семантическая правка после merge; REPORT.md переписан):

- **Разрешены вручную:** `dontdo/imdontdothis.md` (журнал: обе стороны, concatenate), `harness/src/harness/sync_transport.py` (7 блоков, обе стороны + каноническое сравнение), `harness/tests/test_verified_upload_loopback.py` (импорты + оба теста).
- **Подключено из LIVE:** `REPORT.md` (заменён моим), `backend/alembic/versions/0099_delegate_cancel_receipts.py`, `backend/swarmdeck/{api/routes/{royal,tasks}.py, core/models/{__init__,delegate_safety}.py, db/grants/runtime.py, runtime/harness.py, services/{delegate_safety,harness_children,harness_runtime,roy_worker,tasks}.py}`, `backend/tests/{integration/{test_delegate_safety_pg,test_harness_children_pg}.py, unit/{test_delegate_safety,test_harness_budget_actuator_merge,test_harness_physical_budget,test_roy_worker,test_roy_worker_limits_env}.py}`, `deploy/{game-autopilot/integration.patch,harness-autopilot/{controller.patch,integration_policy.py,test_integration.py}}`, `docs/{l8-budget-pre.md,группы/ЭКСПЕРИМЕНТЫ-С-ГРУППАМИ-ENV.md}`, `harness/{README.md,docs/ХРОНОМЕТРАЖ-ПО-ШАГАМ-ИНСТРУМЕНТОВ.md,src/harness/{actions,children,cli,config,limits,loop,model,port,server_children,server_model,server_runtime,server_tools,tools}.py,handoff.py},tests/{test_budget_pre,test_budget_pre_http,test_handoff,test_integration_merge_queue,test_port_surface,test_server_children_recovery,test_server_worker_lifecycle,test_sync_transport,test_verified_upload}.py}`.
- Не включаю в package diff: `__pycache__`, `.pyc`, LIVE и сохранённые integration-каталоги (не трогал), `harness-app/` (пакет Desktop).

## Точки подключения (файл, функция)

- `harness/src/harness/sync_transport.py:904` `_save_local_revision` — `_root()` (HEAD) + atomарная публикация (master).
- `harness/src/harness/sync_transport.py:973` `load_revision_baseline`, `:1025` `_scan_safe_tree(reject_excluded=…)`.
- `harness/src/harness/sync_transport.py:1085` `download_staging`, `:1135` `_publish_download`, `:1163` `_receive_download`, `:1198` `download_verified_result` (строки ~1242 — каноническое сравнение).
- `harness/src/harness/sync_transport.py:1412` `compute_local_diff`, `:1491` `apply_local_diff`, `:1948` `rollback_local_diff`.
- `harness/src/harness/client_session.py:365` `stage_run_output` (baseline/идемпотентная квитанция).
- `harness/tests/test_verified_upload_loopback.py:262` и `:314` — оба теста (CLI diff/apply/rollback и dry-run preview).
- `backend/alembic/versions/0082_harness_workspace_revisions.py`, `backend/swarmdeck/services/workspace_revisions.py`, `backend/swarmdeck/services/harness_operations.py` — серверный реестр и переходы.
- `dontdo/imdontdothis.md` — append-only журнал, обе стороны слияния.

## Команды проверки и их итог (дословно, с числами)

Все запущены в этой сессии; venv `/srv/harness-work/harness-base/.venv/bin/python` (Python 3.14.4), каталог `harness/` если не указано иное.

```sh
git merge --no-ff master -m "..."      # CONFLICT: imdontdothis.md, sync_transport.py, test_verified_upload_loopback.py; MERGE_RC=1
git ls-files -u | wc -l                # 9 до разрешения → 0 после git add -A
python3 /srv/swarm-tmp/harness/opencode/hrv_resolve_{sync,journal,loopback}.py  # 3 файла, маркеры → 0
grep -n '^<<<<<<<\|^>>>>>>>' <3 файла>  # NO MARKERS
/srv/harness-work/harness-base/.venv/bin/python -m py_compile sync_transport.py test_verified_upload_loopback.py  # rc=0
git -c user.name=harness-autopilot -c user.email=autopilot@swarmdeck.local commit -m "..."
# [autopilot/H-REVISIONS 6626cad] H-REVISIONS: merge LIVE master ... (parents 773b1bd + fffffea)
git -c ... commit -m "H-REVISIONS: align reuse_existing manifest comparison ..."
# [autopilot/H-REVISIONS c21bef9] 1 file changed, 1 insertion(+), 1 deletion(-)

PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src /srv/harness-work/harness-base/.venv/bin/python -m pytest -q tests/  # (после merge, до c21bef9)
# 2 failed, 2030 passed, 3 skipped in 115.14s (FULL1_RC=1)
#   test_cli_server_wiring.py::test_sync_download_run_retry_uses_matching_input_revision_for_diff
#     TransportError: existing local result staging does not match the server manifest  → устранено c21bef9
#   test_server_worker_lifecycle.py::test_runtime_cancel_does_not_sync_publish_ack_or_exit_before_worker_returns
#     AssertionError: worker did not start  → ПОВТОРЕНО НА LIVE/master, не мой пакет

PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src /srv/harness-work/harness-base/.venv/bin/python -m pytest -q \
  tests/test_cli_server_wiring.py::test_sync_download_run_retry_uses_matching_input_revision_for_diff
# 1 passed in 0.29s  (TARGET_RC=0)

PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src /srv/harness-work/harness-base/.venv/bin/python -m pytest -q tests/  # (финальный)
# 1 failed, 2031 passed, 3 skipped in 120.54s (0:02:00)  (FULL2_RC=1)
# FAILED tests/test_server_worker_lifecycle.py::test_runtime_cancel_does_not_sync_publish_ack_or_exit_before_worker_returns

PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src /srv/harness-work/harness-base/.venv/bin/python -m pytest -q \
  tests/test_sync_revision_baseline.py tests/test_cli_server_wiring.py \
  tests/test_sync_diff_three_way.py tests/test_sync_apply_races.py
# 161 passed in 9.05s  (S2_RC=0)

PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src /srv/harness-work/harness-base/.venv/bin/python -m pytest -qs \
  tests/test_verified_upload_loopback.py
# EVIDENCE binaries: {'sshd': 'OpenSSH_10.2p1 Ubuntu-2ubuntu3.8, OpenSSL 3.5.5 27 Jan 2026', 'ssh': 'OpenSSH_10.2p1 ...', 'rsync': 'rsync  version 3.4.1  protocol version 32'} address: 127.0.0.1:59023
# EVIDENCE sync upload: exit=0 / sync download: exit=0 / sync download: exit=0
# EVIDENCE sync diff: exit=3 / sync apply: exit=0 / sync apply: exit=0
# EVIDENCE sync rollback: exit=0 / sync rollback: exit=0
# EVIDENCE verified download: manifest mismatch refused; bytes published; duplicate refused
# 16 passed in 6.59s  (LOOP_RC=0)

PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src /srv/harness-work/harness-base/.venv/bin/python -m pytest -q \
  tests/test_hparity_e2e_acceptance.py::test_single_e2e_journey_all_four_scenarios_in_sequence
# 1 passed in 2.14s  (E2E_RC=0)

PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/srv/work/harness-h-revisions/harness/src:/srv/work/harness-h-revisions/backend \
  /srv/harness-work/harness-base/.venv/bin/python -m pytest -q \
  backend/tests/unit/test_harness_workspace_activation.py backend/tests/unit/test_harness_upload_register.py \
  backend/tests/unit/test_harness_operations.py
# 91 passed in 6.57s  (BACKEND_RC=0)

# Проверки LIVE/чужих веток (только чтение):
git -C /srv/harness-work/harness-base status --porcelain | wc -l                 # 0
git -C /srv/harness-autopilot/integration/h-revisions-20261128T144302Z-a2312b53 ls-files -u | wc -l  # 9 (не трогал)
git -C /srv/harness-autopilot/integration/h-revisions-20261128T101806Z-21747908 ls-files -u | wc -l  # 6 (не трогал)
git -C /srv/harness-autopilot/integration/h-revisions-20261128T095231Z-fe8e39a8 ls-files -u | wc -l   # 9 (не трогал)
git -C /srv/harness-autopilot/integration/h-revisions-20261127T111041Z-52cec192 ls-files -u | wc -l   # 6 (не трогал)
for d in ...; do test -d /srv/harness-autopilot/integration/$d; done                # 3a300b35: ABSENT
git rev-parse HEAD                            # c21bef9faabbbfc88c7507fcd9922faf6d192105
git diff --name-only 243ed74..HEAD | wc -l    # 108
git diff --name-only 773b1bd..HEAD | wc -l    # 54
```

Итого по этой сессии: **2031 passed** (полный harness) + 161 passed (фокус этапа 2) + 16 passed (живой loopback SSH) + 1 passed (LIVE e2e) + 91 passed (backend unit) — все зелёные по моему пакету; один честно зафиксированный FAIL полного прогона — до-существующий дефект LIVE/master (см. ниже).

## Что не вышло и почему

- **BLOCKED (п. 11):** архив `h-revisions-20261122T081756Z-3a300b35` отсутствует: `find /srv/harness-autopilot -maxdepth 2 -name '*3a300b35*'` пуст, каталог в `integration/` отсутствует. Нельзя прочитать обе стороны; подменять другим архивом и трогать чужую ветку отказался. Для закрытия нужен восстановленный архив этой попытки.
- **FAIL полного прогона (не мой пакет, не скрыт):** `test_runtime_cancel_does_not_sync_publish_ack_or_exit_before_worker_returns` — `AssertionError: worker did not start`. Воспроизведён **на чистом LIVE/master** (`/srv/harness-work/harness-base`, `## master`, `status --porcelain` = 0) той же командой. `git diff master HEAD -- harness/tests/test_server_worker_lifecycle.py backend/swarmdeck/runtime/harness.py` пуст — файлы побайтно одинаковы. Причина: L10 delegate-safety (`caps = auth.capability_refs`; тест передаёт `auth=None` → `caps=()` → `children=None`, а тест требует `isinstance(children, ChildBridge)`). Это зона B/L10; чинить её в пакете H-REVISIONS значило бы менять чужую семантику gating и ослаблять тест — не делал. Ожидаемое действие: вернуть дефект владельцу `harness.py`/L10.
- **Pre-existing линт:** `ruff check` на достигнутых строках моих правок новых ошибок не даёт; унаследованные из master предупреждения не扩展ял объём.
- **Окружение, не дефект пакета:** 3 skip в harness (`test_installed_package.py`) — не заданы переменные wheel-install; на этап 2 не влияют. Первый backend-прогон с неверным `PYTHONPATH` дал `ImportError: ModelDeadline` из установленной копии `harness` в venv; повтор с `harness/src` первым в `PYTHONPATH` — 91 passed.
- **Граница атомарности (осознанная):** публикация/staging отдельного файла атомарна; применение нескольких файлов не транзакция всего дерева. Частичный apply сохраняет ID отката; квитанция восстанавливается проверенным повтором. Продакшен-хост не использовался.
- **Ничего не откатывалось в LIVE/main:** `master` (передвинут контроллером до `40d8927`), сохранённые integration-каталоги и их unmerged-индексы остались как были; коммиты сделаны только в `autopilot/H-REVISIONS`.
