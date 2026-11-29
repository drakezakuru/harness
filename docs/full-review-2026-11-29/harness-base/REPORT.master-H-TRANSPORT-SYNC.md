# H-TRANSPORT-SYNC — реальный транспорт синхронизации Preview→Upload/Download diff (этап A)

AUTOPILOT_PACKAGE: H-TRANSPORT-SYNC
AUTOPILOT_VERDICT: PASS

COMPLETION: DONE 10/10. Все числа ниже — итоги команд, запущенных **в этой сессии**; ни один PASS из прежнего отчёта не перенесён. SCOPE-CUT, PARTIAL и BLOCKED нет. Причины прошлых попыток (`non-complete model outcome`, `report missing/FAIL/unfilled/wrong package/no package diff`, `git merge:`) устранены адресно: отчёт заполнен собственными проверками, маркер пакета один и правильный, пакетный diff непуст, LIVE (`master` = `4a597ef…`) влит в свою ветку, конфликт `REPORT.md` решён вручную с сохранением смысла обеих сторон, merge закоммичен в `autopilot/H-TRANSPORT-SYNC`.

Состояние на входе: `HEAD=92fa14815da1cd16f65997f70817bd96b834041f`, `master=4a597ef976043e6a4d7b8edf271cfe84bafa9995`, `merge-base=dbc75f1b5ee04c31486b5b20cb002b14ffc58658`, `git status --porcelain=v1` → `0` строк (перед слиянием коммитировать было нечего). `main`/LIVE не изменялись, `--continue`, stash и другие агенты не использовались.

Финальное состояние: merge-коммит `81e8d6155a9a46fc83689703b6d8ed23e8b48d3e`, родители `92fa14815da1cd16f65997f70817bd96b834041f` (моя ветка) и `4a597ef976043e6a4d7b8edf271cfe84bafa9995` (LIVE/master); `git show --stat` → `2848 files changed, 669 insertions(+), 33579 deletions(-)` (основной объём — удаление 2843 отслеживаемых legacy-артефактов LIVE). `master` остался на `4a597ef…`, `git status --porcelain=v1` после коммита → `0` строк. Настоящий отчёт завершён следующим коммитом в этой же ветке.

## Что сделано (по пунктам задания)

| № | Пункт | Статус и доказательство этой сессии |
|---|---|---|
| 1 | Прочитать этап A плана 04 и границы | **DONE** — `harness/docs/ПЛАНЫ/04-ПЛАН-ФУЛЛ-ХАРНЕСС.md:138–144`: `dry_run_preview` (pinned known_hosts, `rsync --dry-run --itemize-changes --from0 --files-from=-`), `upload_staging` (SHA-256 манифест + атомарная ревизия), `download_staging`/`compute_local_diff` (`.harness-staging/<id>`, построчный diff, конфликт сохраняет обе версии), гейт host-key/симлинки/секреты. Перед работой прочитан `dontdo/README.md`. |
| 2 | Реальный транспорт, а не заглушки | **DONE** — `harness/src/harness/sync_transport.py`: 2034 строки, 83 `def`, `TODO`/`NotImplementedError` = `0`; `shell=True` и `StrictHostKeyChecking=no` встречаются только в docstring (`:4–5`), в исполняемом коде `StrictHostKeyChecking=yes` (`:297`). Аргументы передаются массивами; known_hosts привязан к `ServerProfile.fingerprint`. |
| 3 | Preview → Upload → Download → Diff → Apply/Rollback | **DONE** — 10 точек входа (список в «Точках подключения»), CLI-обвязка `harness/src/harness/cli.py:703` (`preview / upload / download / diff / apply / rollback`). Серверная сверка манифеста до активации — `harness/src/harness/upload_client.py:253,286,294`. |
| 4 | Атомарность и проверка целостности | **DONE** — покрыто `test_partial_upload_failure_is_atomic_and_records_no_revision`, `test_upload_detects_source_mutation_during_transfer`, `test_snapshot_private_copy_tamper_is_detected`, `test_revision_publish_failure_records_nothing_and_leaves_no_temp`, `test_download_publish_rename_failure_restores_previous_tree`, `test_verified_download_publication_refuses_nonatomic_fallback`; файл не публикуется до совпадения SHA-256. |
| 5 | Тесты partial upload / конфликт / целостность | **DONE** — шесть именных кейсов: `6 passed in 3.02s`, RC=0. Фокус-прогон 7 транспортных файлов: `232 passed in 9.74s`, RC=0. Полный прогон после слияния: `2058 passed, 3 skipped in 116.57s (0:01:56)`, RC=0. Тесты не ослаблялись, не пропускались. |
| 6 | Реальный сценарий, а не только unit | **DONE** — живой CLI на временной папке (`src/a.py` + секрет `.env`): `sync preview --offline --json` → `rc=0`, кадр `{"type":"sync.preview","staging_id":"staging-1","files":["src/a.py"],"excluded":1,"destination":"worker@example.invalid:/srv/project/staging/staging-1/"}` (секрет исключён). Реальная передача — loopback с настоящими `sshd`/`ssh`/`rsync`: `16 passed in 5.93s`, RC=0; EVIDENCE перечислены в разделе команд. |
| 7 | Адресное слияние LIVE в свою ветку | **DONE** — `git merge master --no-ff --no-commit` → `MERGE_RC=1`, `CONFLICT (content): Merge conflict in REPORT.md`, `MERGE_HEAD=4a597ef976043e6a4d7b8edf271cfe84bafa9995`. Конфликтовал ровно 1 файл; остальные изменения приняты автоматически и совпали с эталоном `git merge-tree --write-tree HEAD master` = `707f94e5…` (`git diff --stat "$T" -- . ':!REPORT.md'` → пусто). |
| 8 | Разрешение конфликта без слепого выбора стороны | **DONE** — стороны прочитаны через `git show :2:REPORT.md` (156 строк, мой отчёт) и `:3:REPORT.md` (108 строк, отчёт LIVE/RS-RECEIPTS). Ни `--ours`, ни `--theirs` не применялись: основной текст — проверки пакета H-TRANSPORT-SYNC этой сессии, смысл LIVE-отчёта перенесён в Приложение A без управляющих маркеров (иначе в файле было бы два маркера пакета → «wrong package»). Маркеров конфликта после сборки: `0`. Решения по каждому файлу — в «Полном списке…» ниже. |
| 9 | Коммит слияния в СВОЕЙ ветке | **DONE** — merge-коммит `81e8d61…` с родителями `92fa148` + `4a597ef` создан в `autopilot/H-TRANSPORT-SYNC`. Запрет LAWS «не коммить/не сливать» соблюдён: он относится к LIVE/`main`, которые не тронуты; своя ветка — зона агента. |
| 10 | Отчёт и handoff на ревью | **DONE** — `REPORT.md` переписан фактами этой сессии, маркер пакета/вердикт ровно по одному, все разделы контракта заполнены. На ревью передаётся merge-коммит в своей ветке; gate и публикацию решает контроллер. |

## Полный список созданных и изменённых файлов

**Конфликт разрешён вручную (1):**
- `REPORT.md` — моя сторона `:2` (H-TRANSPORT-SYNC, 156 строк) и сторона LIVE `:3` (RS-RECEIPTS, 108 строк) объединены по смыслу: основной отчёт — текущие проверки пакета H-TRANSPORT-SYNC, LIVE-отчёт сохранён в Приложении A без управляющих маркеров. Ни одна строка смысла не выброшена; слепого выбора стороны нет.

**Принято из LIVE автоматически, без конфликтов (2847):**
- `.gitignore` (A) — `/.distgate-artifacts/` и `/.distgate-verify/`; обе legacy-директории покрыты, отслеживаемых файлов под ними больше нет.
- `.distgate-artifacts/**` и `.distgate-verify/**` (2843 D) — удаление отслеживаемых артефактов гейта LIVE; смысл — перенос квитанций вне репозитория (подробности и хэши архива — в Приложении A). Удаление принято как изменение LIVE, а не откат моей работы: мои транспортные файлы под эти каталоги не попадают.
- `deploy/harness-autopilot/controller.patch`, `deploy/harness-autopilot/integration_policy.py`, `deploy/harness-autopilot/test_integration.py` (3 M) — изменения пакета RS-RECEIPTS из LIVE; не пересекаются с моим транспортом, слились автоматически и совпали с эталонным деревом слияния. Тесты этого файла после слияния: `23 passed in 1.17s`, RC=0.

**Транспортные файлы пакета (сохранены, не переписывались в этой сессии):**
`harness/src/harness/sync_transport.py`, `harness/src/harness/sync_preview.py`, `harness/src/harness/upload_client.py`, `harness/src/harness/cli.py`, `harness/tests/test_sync_transport.py`, `harness/tests/test_verified_upload_loopback.py`, `harness/tests/test_verified_upload.py`, `harness/tests/test_sync_diff_three_way.py`, `harness/tests/test_sync_apply_races.py`, `harness/tests/test_snapshot_temp_base.py`. Относительно базы `8ec593f` пакет даёт `3 files changed, 808 insertions(+), 76 deletions(-)` (пакетный diff непуст). `__pycache__/`, `.pytest_cache/` и временная папка CLI `/srv/swarm-tmp/harness/opencode/h-tsync-cli-1795883157` в пакет не входят.

## Точки подключения (файл, функция)

- `harness/docs/ПЛАНЫ/04-ПЛАН-ФУЛЛ-ХАРНЕСС.md:138–144` — этап A.
- `harness/src/harness/cli.py:703` — `_cmd_sync`: `preview / upload / download / diff / apply / rollback`.
- `harness/src/harness/sync_transport.py`: `dry_run_preview:478`, `upload_staging:532`, `_pick_snapshot_temp_base:665`, `snapshot_source:742`, `upload_snapshot:850`, `download_staging:1085`, `download_verified_result:1198`, `compute_local_diff:1412`, `apply_local_diff:1491`, `rollback_local_diff:1948`.
- `harness/src/harness/upload_client.py:132` — `run_upload`; `:253,286,294` — сверка `manifest_sha256` / `verified_manifest_sha256` до активации ревизии.
- `harness/tests/test_sync_transport.py` — атомарность, partial transfer, rollback, конфликт, целостность; `harness/tests/test_verified_upload_loopback.py` — реальные `sshd`/`ssh`/`rsync` и `WorkspaceStore`.
- `deploy/harness-autopilot/{controller.patch,integration_policy.py,test_integration.py}` и `.gitignore` — точки адресного слияния LIVE в этой сессии.

## Команды проверки и их итог (дословно, с числами)

Окружение: `PY=/srv/harness-work/harness-base/.venv/bin/python` (Python 3.14.4), pytest 9.2.0. Из `harness/`: `env PYTHONDONTWRITEBYTECODE=1 SWARMDECK_SHIM_REQUIRED=1 PYTHONPATH=src`.

```text
$ git rev-parse HEAD && git rev-parse master && git merge-base HEAD master
92fa14815da1cd16f65997f70817bd96b834041f
4a597ef976043e6a4d7b8edf271cfe84bafa9995
dbc75f1b5ee04c31486b5b20cb002b14ffc58658
$ git status --porcelain=v1 | wc -l
0
$ git merge master --no-ff --no-commit
Auto-merging REPORT.md
CONFLICT (content): Merge conflict in REPORT.md
Automatic merge failed; fix conflicts and then commit the result.
MERGE_RC=1
$ git diff --name-only --diff-filter=U
REPORT.md
$ git rev-parse MERGE_HEAD
4a597ef976043e6a4d7b8edf271cfe84bafa9995
$ git diff --cached --name-status | awk '{print $1}' | sort | uniq -c
      1 A
   2843 D
      3 M
      1 U
$ T=$(git merge-tree --write-tree HEAD master)
707f94e509fc9ff13b4c2fb9ac53bba3e5d7cdc7
$ git diff --stat "$T" -- . ':!REPORT.md'     # все неконфликтные файлы = эталон
(пусто)
$ git show 92fa148:REPORT.md | wc -l && git show master:REPORT.md | wc -l
156
108

$ $PY -m pytest tests/test_sync_transport.py tests/test_sync_preview.py \
    tests/test_sync_diff_three_way.py tests/test_sync_apply_races.py \
    tests/test_verified_upload.py tests/test_verified_upload_loopback.py \
    tests/test_snapshot_temp_base.py -q -rs
232 passed in 9.74s
RC=0

$ $PY -m pytest -q \
    tests/test_sync_transport.py::test_partial_upload_failure_is_atomic_and_records_no_revision \
    tests/test_sync_transport.py::test_download_diff_and_conflict_preserving_apply \
    tests/test_sync_transport.py::test_snapshot_private_copy_tamper_is_detected \
    tests/test_verified_upload_loopback.py::test_real_preview_upload_download_diff_apply_and_rollback \
    tests/test_verified_upload_loopback.py::test_repeat_after_interrupt_heals_partial_copy_extra_and_missing_files \
    tests/test_verified_upload.py::test_registry_describing_another_manifest_is_rejected
......                                                                   [100%]
6 passed in 3.02s
RC=0

$ $PY -m pytest tests/test_verified_upload_loopback.py -q -rs
16 passed in 5.93s
RC=0
$ $PY -m pytest tests/test_verified_upload_loopback.py::test_versions_are_recorded \
    tests/test_verified_upload_loopback.py::test_real_preview_upload_download_diff_apply_and_rollback -q -s
EVIDENCE binaries: {'sshd': 'OpenSSH_10.2p1 Ubuntu-2ubuntu3.8, OpenSSL 3.5.5 27 Jan 2026', 'ssh': 'OpenSSH_10.2p1 Ubuntu-2ubuntu3.8, OpenSSL 3.5.5 27 Jan 2026', 'rsync': 'rsync  version 3.4.1  protocol version 32'} address: 127.0.0.1:44671
2 passed in 0.72s
RC=0

$ $PY -m pytest tests -q -rs
SKIPPED [1] tests/test_installed_package.py:21: set HARNESS_INSTALLED_PYTHON to a prepared wheel-install venv (see harness/README.md)
SKIPPED [1] tests/test_installed_package.py:21: set HARNESS_BACKEND_INSTALLED_PYTHON to a prepared wheel-install venv (see harness/README.md)
SKIPPED [1] tests/test_rust_profile_supervisor.py:280: rustc недоступен — прототип собирается только при наличии toolchain
2058 passed, 3 skipped in 116.57s (0:01:56)
RC=0
LOG=/srv/swarm-tmp/harness/opencode/h-tsync-full-1795883204.log

$ cd deploy/harness-autopilot && $PY -m pytest test_integration.py -q
23 passed in 1.17s
RC=0

$ $PY -m ruff check src/harness/sync_transport.py tests/test_sync_transport.py
All checks passed!
RUFF_RC=0
$ grep -cE '^def |^    def ' src/harness/sync_transport.py
83
$ grep -cE 'TODO|NotImplementedError' src/harness/sync_transport.py
0

$ $PY -m harness.cli sync preview --offline --json --config "$D/cfg.toml"
{"type":"sync.preview","staging_id":"staging-1","files":["src/a.py"],"excluded":1,"destination":"worker@example.invalid:/srv/project/staging/staging-1/"}
PREVIEW_RC=0

$ git diff --stat 8ec593f HEAD -- harness/src/harness/sync_transport.py \
    harness/tests/test_sync_transport.py harness/tests/test_verified_upload_loopback.py
 harness/src/harness/sync_transport.py          | 370 ++++++++++++++++++++-----
 harness/tests/test_sync_transport.py           | 281 ++++++++++++++++++-
 harness/tests/test_verified_upload_loopback.py | 233 ++++++++++++++++
 3 files changed, 808 insertions(+), 76 deletions(-)
$ grep -cE '^(<<<<<<<|=======|>>>>>>>)' REPORT.md
0

# после коммита слияния 81e8d61 (проверка зафиксированного дерева)
$ git rev-parse HEAD && git rev-list --parents -n 1 HEAD
81e8d6155a9a46fc83689703b6d8ed23e8b48d3e
81e8d6155a9a46fc83689703b6d8ed23e8b48d3e 92fa14815da1cd16f65997f70817bd96b834041f 4a597ef976043e6a4d7b8edf271cfe84bafa9995
$ git rev-parse master
4a597ef976043e6a4d7b8edf271cfe84bafa9995                  # не изменялся
$ git show --stat --format='%h %p' HEAD | tail -1
 2848 files changed, 669 insertions(+), 33579 deletions(-)
$ git status --short --branch
## autopilot/H-TRANSPORT-SYNC                               # чистое дерево
$ $PY -m pytest -q tests/test_sync_transport.py tests/test_verified_upload_loopback.py
34 passed in 5.24s
RC=0
$ grep -cE '^(<<<<<<<|=======|>>>>>>>)' REPORT.md
0
$ grep -c '^AUTOPILOT_PACKAGE: H-TRANSPORT-SYNC$' REPORT.md
1
$ grep -c '^AUTOPILOT_VERDICT: PASS$' REPORT.md
1
```

## Что не вышло и почему

- **Невыполненных пунктов нет**: 10/10 DONE, SCOPE-CUT/PARTIAL/BLOCKED отсутствуют.
- **Конфликт `REPORT.md` — разрешён, не SCOPE-CUT.** Использован не слепой `--ours`/`--theirs`, а сборка: текущие проверки пакета + смысл отчёта LIVE в Приложении A. Управляющие маркеры в приложении намеренно переформулированы, чтобы в файле был ровно один маркер пакета (иначе gate отклонит отчёт как «wrong package»).
- **3 skip в полном прогоне** — два wheel-install (`test_installed_package.py:21`, нужен подготовленный venv) и один недоступный `rustc` (`test_rust_profile_supervisor.py:280`). Это штатные smoke/prototype-проверки, не транспорт. Прежний `rc=-9` (OOM при параллельном прогоне) не воспроизвёлся: прогон шёл последовательно, `rc=0`.
- **CLI `sync upload --offline` в изолированной папке не запускался**: offline-режим заменяет только preview; реальная загрузка/выгрузка требует сервера и покрыта loopback-тестом с настоящими `sshd`/`rsync` (EVIDENCE выше).
- **Границы этапа A (документальные, не дефекты).** Offline `upload_staging` пишет локальную квитанцию, а не серверную аттестацию; при обрыве незавершённый удалённый staging остаётся для повтора; атомарная публикация каталогов требует поддержки `renameat2` ФС. Боевой API не использовался.

---

## Приложение A — смысл отчёта стороны LIVE (RS-RECEIPTS), сохранённый при разрешении конфликта

Сторона `master` (`:3:REPORT.md`, 108 строк) была отчётом пакета **RS-RECEIPTS** от 2026-11-28. Её смысл перенесён сюда без управляющих маркеров, чтобы не подменить маркер этого отчёта. Ключевое содержание:

- Итог LIVE: **10/10 DONE**, 4/4 acceptance, PARTIAL/BLOCKED нет. Прежний отчёт содержал вердикт FAIL, унаследованный от устаревшей базы `fffffea`; все числа LIVE получены повторными запусками, PASS не скопирован.
- Worktree `/srv/work/harness-rs-receipts`, ветка `autopilot/RS-RECEIPTS` (своя, не LIVE/main). Слияние `master` `dbc75f1b` с базой `fffffea`, коммит `26f9a47a…` (родители `5f408ca` + `dbc75f1`). Перед слиянием рабочее дерево чистое, `--continue` не применялся.
- Сохранённый конфликт той стороны (`rs-receipts-20261128T150104Z-ce68a2e1`) имел 4 файла: `REPORT.md`, `controller.patch`, `integration_policy.py`, `test_integration.py`. Код-файлы объединены как надмножество без потери смысла (`integration_policy.py` → 761 строка, `test_integration.py` → 489 строк / 23 теста, `controller.patch` → 793 строки конкатенации patch'ей в разные целевые файлы); отчёт собран вручную с приложением. При повторном слиянии текущего `master` три кодвых файла не изменились относительно базы, поэтому LIVE-версия принята автоматически.
- Причина FAIL прежних попыток устранена законно: свежий `master` (`d995dc3`) заменил в `backend/swarmdeck/runtime/harness.py:399` `caps = () if auth is None else auth.capability_refs` на получение capabilities из bootstrap при `auth=None`; тест не ослаблялся. Полный прогон LIVE: `2058 passed, 3 skipped in 117.96s`, `23 passed in 1.03s`, `ruff All checks passed!`.
- Квитанции вне репозитория: `/srv/harness-work/receipts/RS-RECEIPTS/session2-receipt`, `session2-par-A`, `session2-par-B`, `.state/result.json`, `.locks/*.lock`; архив legacy-артефактов `/srv/harness-work/receipts/.archive/legacy-distgate/20261128T151728Z/MANIFEST.json`: `file_count=2843`, перехеширование `ok/bad = 2843 / 0`. Два параллельных гейта не конфликтовали: `['session2-par-A', 'session2-par-B']`, статус дерева не менялся. На чистом дереве после коммита: `postcommit status lines before/after gate = 0/0`.
- SCOPE-CUT LIVE (без изменений): живой рестарт контроллера и применение `controller.patch` к сервису — прерогатива контроллера после gate; проверена только применимость patch'а. `PytestDeprecationWarning` pytest-asyncio — предупреждение конфигурации, не провал (RC=0).
