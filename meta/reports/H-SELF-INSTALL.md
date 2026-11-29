# H-SELF-INSTALL — Local-first режим + self-install на сервер

AUTOPILOT_PACKAGE: H-SELF-INSTALL
AUTOPILOT_VERDICT: PASS
COMPLETION: DONE 11/11

Результат для ревью: ветка `autopilot/H-SELF-INSTALL`, worktree
`/srv/work/harness-h-self-install`. Все проверки ниже выполнены в текущей сессии;
PASS из сохранённого `before/REPORT.md` не переносился и не переиспользовался.
Своя ветка — зона агента; `master`/LIVE не изменялись.

## Что сделано (по пунктам задания)

1. **DONE — Два режима из одного бинаря.** Один CLI `python -m harness.cli`
   содержит `local`, `self-install`, `surfaces` (сторона пакета) и `review`
   (сторона LIVE/H-REVIEW-2CLIENTS). После слияния проверено в живом файле:
   `sub.add_parser("local")` :280, `sub.add_parser("self-install")` :305,
   `_add_review_parser(sub)` :145, `handlers["local"]` :1608,
   `handlers["self-install"]` :1609, `if args.cmd == "review"` :1583.
   Реальный прогон `surfaces --json` вернул `harness-surfaces-v1` с
   `capabilities` включая `review`.
2. **DONE — Local mode: полный standalone на ПК без сервера.** `init_local`
   создаёт автономный TOML; факт: `grep -c '\[server\]' local.toml` → `0`.
   Реальный прогон `local init` → `{"mode":"local","status":"created",...}`,
   `local doctor` → `"ok":true` с проверками `local.mode`, `local.no_cloud_keys`,
   `local.model.no_credentials`, `local.jev.no_credentials`, `local.transport`
   (loopback `127.0.0.1:12040`/`12043`). Идемпотентность и отказ перезаписать
   пользовательскую правку без `--force` покрыты `tests/test_local_mode.py`.
3. **DONE — Server self-install по SSH key+IP, идемпотентно, с откатом.**
   `build_plan` :247, `SelfInstaller.preflight` :341, `.apply` :434,
   `.verify` :495, `.rollback` :510 в `harness/src/harness/self_install.py`.
   Манифест/квитанция `install_id`, pinning `user@host`, проверка отпечатка
   `known_hosts`, отказ затирать drift. Реальный сценарий
   `tests/test_self_install_subprocess.py::test_both_modes_through_subprocess`
   (CLI subprocess → shell → файловая очередь → отдельный процесс воркера с
   пустым `PYTHONPATH`) — **PASSED**.
4. **DONE — Без cloud API ключей в public core.** `contains_cloud_key` :59 и
   `local_doctor` отклоняют облачные credentials; живой `doctor` показал
   `"переменные облачных ключей не заданы"` и `ok=true`. SCOPE-CUT по заданию:
   cloud auto-provisioning не входит в v1, отдельный облачный backend не создавался.
5. **DONE — Тесты self-install (мок SSH) и local mode.** SSH/systemd подменены
   только на тестовой границе; модель — локальный HTTP-стаб. Плюс настоящий путь
   из п.3. Полный прогон: **1852 passed, 3 skipped**, `rc=0`; целевой прогон
   пакета+обеих сторон: **106 passed**, `rc=0`.
6. **DONE — Адресное слияние LIVE в СВОЮ ветку (обязательный пункт).** Выполнено
   `git merge master --no-commit --no-ff` в своём worktree: вывод
   `Automatic merge went well; stopped before committing as requested`, `MERGE_RC=0`,
   конфликтующих файлов (`--diff-filter=U`) нет. Затем `git add -A && git commit`
   в своей ветке. Merge-коммит
   `31850a6149ea34cb73c911b123d177cc7eb4aaac`, родители
   `36de94acf0d3616f45b7cb133a0cc7f2fd8bcb61` (моя ветка) и
   `37ce64cfdae914f1bcc81e6c7e4f7b5f8089c942` (LIVE/master). `master`/LIVE не
   трогались; `git status` после коммита чистый.
7. **DONE — Что именно объединено и почему (без слепого merge).** Текстовых
   конфликтов при слиянии не возникло: `master` уже содержал обе стороны
   (коммит `16b2a45 harness-autopilot: H-SELF-INSTALL` в истории master). Стороны
   сверены по смыслу в живом дереве, а не просто приняты автоматически:

   | Файл из сохранённых конфликтов | Сторона LIVE | Сторона пакета | Проверка результата |
   |---|---|---|---|
   | `harness/src/harness/cli.py` | `review` + owner_client/check_catalog imports (:73–75, :145, :1583) | `local`/`self-install` парсеры и обработчики (:280, :305, :1608–1609) | `git diff master -- cli.py` пуст; оба набора команд работают в живом CLI |
   | `harness/README.md` | «Отчёты о поломках» :64 | «Два режима одного бинаря» :211 | оба заголовка найдены в живом файле |
   | `dontdo/imdontdothis.md` | записи H-RUST-PROFILE/H-MEMORY/L8-METRICS (:2536–2582) | 6 блоков H-SELF-INSTALL (:2595…:2751) | обе последовательности на месте, файл append-only |
   | `harness/src/harness/loop.py`, `server_children.py`, `config.py` | breakage-репортинг, memory/rust/reaper | анти-лэйзи, лимиты, safety | полный pytest зелёный (1852 passed) |
   | `backend/.../hermes_delivery.py`, `test_hermes_delivery_pg.py` | более поздний багфикс L9 | базовые тесты L9 | полный pytest зелёный |

   Маркеров конфликта в рабочем дереве нет: `grep -rnE '^(<<<<<<<|>>>>>>>)' harness dontdo backend` → пусто (`rc=0`).
8. **DONE — Ремонт причины `report missing, FAIL, unfilled, wrong package, or no package diff`.**
   Отчёт переписан целиком из проверок текущей сессии; маркер пакета ровно один,
   вердикт ровно один, все обязательные разделы заполнены, чисел достаточно
   (`1852 passed`, `106 passed`, `46 files changed`). Package diff относительно
   `base_commit=36de94a`: **46 файлов, 7511 insertions(+), 47 deletions(-)** —
   непустой; прямым вызовом `autopilot.pkg_report(...)` получено
   `marker=True, verdict=True`.
9. **DONE — Ремонт причины `non-complete model outcome; no automatic replay`.**
   Сессия доведена до терминального исхода: слияние закоммичено, pytest
   прогнан, реальный CLI-сценарий выполнен, отчёт записан. `--continue` не
   применялся, другие агенты не запускались.
10. **DONE — Сохранённые конфликты.** Каталоги
    `h-self-install-20261128T095234Z-25103038` и `h-self-install-20261128T101807Z-a3bbbcab`
    прочитаны (в них `UU dontdo/imdontdothis.md`, `UU harness/src/harness/cli.py`,
    `AA harness-app/src/shared/bridge-contract.json`, `UU harness/README.md`),
    чужие worktree не изменялись и не перезаписывались. Исторический каталог
    `h-self-install-20261123T055620Z-54661856` физически отсутствует — см.
    «Что не вышло». Итог конфликтов перенесён в свою ветку через слияние master (п.6–7).
11. **DONE — Передача на ревью.** Ветка с merge-коммитом `31850a6`, чистый
    `git status`, этот REPORT.md с фактическими итогами. Коммит/merge/deploy
    в LIVE/main не выполнялись.

## Полный список созданных и изменённых файлов

Merge-коммит `31850a6` изменил 46 файлов относительно `base_commit=36de94a`
(`7511 insertions(+), 47 deletions(-)`) — это влитая работа LIVE (H-MEMORY,
H-REVIEW-2CLIENTS, H-RUST-PROFILE, L8-REAPER, L8-METRICS, L9-HERMES-DELIVERY) плюс
сохранённые обе стороны конфликтовавших файлов. Машинский список:
`git diff --name-status 36de94a..HEAD` и `git show --stat --oneline 31850a6`.

Ключевые файлы пакета (существуют и проверены в этой сессии):

| Путь | Изменение |
|---|---|
| `REPORT.md` | Переписан целиком: свежие результаты, маркер, вердикт, все разделы (git-excluded, артефакт ревью) |
| `harness/src/harness/cli.py` | Объединённый CLI: `surfaces` + `local` + `self-install` + `review`; 3 conflict-ханка сохранённых конфликтов устранены влитием master |
| `harness/README.md` | Секция LIVE «Отчёты о поломках» :64 + секция пакета «Два режима одного бинаря» :211 |
| `dontdo/imdontdothis.md` | Журнал LIVE + 6 блоков H-SELF-INSTALL (:2595…:2751), append-only |
| `harness/src/harness/local_mode.py` | Standalone-профиль: `init_local`, `local_doctor`, `mode_of` (181 строка) |
| `harness/src/harness/self_install.py` | Установщик: `contains_cloud_key`, `build_plan`, `preflight`, `apply`, `verify`, `rollback` (563 строки) |
| `harness/src/harness/self_install_worker.py` | Standalone daemon файловой очереди (44 строки) |
| `harness/tests/test_local_mode.py` | Тесты local mode (112 строк) |
| `harness/tests/test_self_install.py` | Тесты pinning, preflight, drift, прав, отката (346 строк) |
| `harness/tests/test_self_install_subprocess.py` | Сквозной CLI + shell + очередь (112 строк) |

Со стороны master в ветку вошли `harness/src/harness/memory.py`, `review.py`,
`review_cli.py`, `self_review.py`, `skills.py`, `soul.py`, `rust_profile.py`,
`rust_supervisor.rs`, `backend/swarmdeck/services/roy_scope_reaper.py` и их тесты.

## Точки подключения (файл, функция)

- `harness/src/harness/cli.py`: `sub.add_parser("local")` :280,
  `sub.add_parser("self-install")` :305, `_add_review_parser` :118/:145,
  `_cmd_surfaces` :1451, `_cmd_local` :1460, `_cmd_self_install` :1508,
  `config_free_handlers` :1573, `handlers["local"]` :1608,
  `handlers["self-install"]` :1609, dispatch `review` :1583.
- `harness/src/harness/local_mode.py`: `init_local` :87, `local_doctor` :125, `mode_of` :179.
- `harness/src/harness/self_install.py`: `contains_cloud_key` :59,
  `default_manifest` :152, `build_plan` :247, `SelfInstaller.preflight` :341,
  `.apply` :434, `.verify` :495, `.rollback` :510.
- `harness/src/harness/self_install_worker.py`: `main` :12.
- `harness/tests/test_self_install_subprocess.py`: `test_both_modes_through_subprocess` :39.
- Сторона LIVE после слияния: `harness/src/harness/review_cli.py::run_review`,
  `harness/src/harness/memory.py`, `harness/src/harness/loop.py` (`_report_breakage`),
  `backend/swarmdeck/services/hermes_delivery.py`.

## Команды проверки и их итог (дословно, с числами)

Из `/srv/work/harness-h-self-install/harness`, интерпретатор
`/srv/harness-work/harness-base/.venv/bin/python` (Python 3.14.4, pytest 9.2.0).

Слияние и состояние git (из `/srv/work/harness-h-self-install`):

```text
git merge master --no-commit --no-ff
Automatic merge went well; stopped before committing as requested
MERGE_RC=0
git add -A && git commit -m "harness-autopilot: H-SELF-INSTALL — merge LIVE master 37ce64c into own branch (both sides preserved, no conflicts)"
[autopilot/H-SELF-INSTALL 31850a6] ...
COMMIT_RC=0
git log -1 --format='%H %P'
31850a6149ea34cb73c911b123d177cc7eb4aaac 36de94acf0d3616f45b7cb133a0cc7f2fd8bcb61 37ce64cfdae914f1bcc81e6c7e4f7b5f8089c942
git status --short --branch   -> ## autopilot/H-SELF-INSTALL   (чисто)
git diff --stat 36de94a..HEAD -> 46 files changed, 7511 insertions(+), 47 deletions(-)
git diff --no-ext-diff --unified=0 36de94a -- harness/tests | grep -cE '^-[^-]' -> 0
```

Полный прогон (после коммита слияния):

```text
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src /srv/harness-work/harness-base/.venv/bin/python -m pytest -q tests/ -rs --tb=short
SKIPPED [1] tests/test_installed_package.py:21: set HARNESS_INSTALLED_PYTHON to a prepared wheel-install venv
SKIPPED [1] tests/test_installed_package.py:21: set HARNESS_BACKEND_INSTALLED_PYTHON to a prepared wheel-install venv
SKIPPED [1] tests/test_rust_profile_supervisor.py:280: rustc недоступен — прототип собирается только при наличии toolchain
1852 passed, 3 skipped in 116.87s (0:01:56)
PYTEST_RC=0
```

Целевой прогон (пакет + обе стороны конфликтов):

```text
... -m pytest -q tests/test_local_mode.py tests/test_self_install.py tests/test_self_install_subprocess.py \
    tests/test_harness_first_surfaces.py tests/test_surfaces_plan_merge.py tests/test_review.py tests/test_memory.py --tb=short
106 passed in 9.13s
TARGETED_RC=0
```

Настоящий путь (subprocess CLI и launcher):

```text
... -m pytest tests/test_self_install_subprocess.py -v --tb=short
tests/test_self_install_subprocess.py::test_both_modes_through_subprocess PASSED [100%]
1 passed in 4.62s
SUBPROC_RC=0
```

Ручной CLI-смоук одного бинаря (реальные subprocess, `PYTHONPATH=src`):

```text
python -m harness.cli surfaces --json
{"format":"harness-surfaces-v1","product":"harness","default_entrypoint":"harness chat","surfaces":[...
  ... "capabilities":["chat","doctor","parity","resume","review","run","server-control","sessions","status","steer","sync"] ...
python -m harness.cli local init --config <tmp>/local.toml --workspace <tmp>/work --sessions <tmp>/sessions --json
{"mode":"local","status":"created","config":"<tmp>/local.toml","workspace":"<tmp>/work","sessions":"<tmp>/sessions"}   (rc=0)
python -m harness.cli local doctor --config <tmp>/local.toml --json
{"schema":"harness.doctor.v1","ok":true,"checks":{"local.no_cloud_keys":{...},"local.mode":{...},"local.model.no_credentials":{...},"local.jev.no_credentials":{...},"local.workspace":{...},"local.workspace.exists":{...},"local.sessions.exists":{...},"local.transport":{...}}}   (rc=0)
python -m harness.cli self-install --help   -> {plan,apply,verify,rollback,doctor}
python -m harness.cli self-install doctor --host 198.51.100.7 --workspace /srv/harness --fingerprint 'SHA256:test' --json
ошибка self-install: нужен --key-file (или HARNESS_SSH_KEY_FILE)   (rc=2, честный отказ)
grep -c '\[server\]' <tmp>/local.toml  -> 0
```

Качество и проверка отчёта:

```text
/srv/harness-work/harness-base/.venv/bin/python -m py_compile <5 ключевых .py>   -> PY_COMPILE_OK
grep -rnE '^(<<<<<<<|>>>>>>>)' harness dontdo backend  -> (пусто), rc=0
PYTHONPATH=/opt/harness-autopilot /usr/bin/python3 -I -c "import autopilot; autopilot.pkg_report(w,'H-SELF-INSTALL',True,'36de94a...')"
marker=True, verdict=True
/srv/harness-work/harness-base/.venv/bin/ruff check <6 пакетных файлов> --select F,I
Found 2 errors.  (I001 в test_local_mode.py:3 и test_self_install.py:3 — ПРЕДСУЩЕСТВУЮТ в base_commit, см. ниже)
```

## Что не вышло и почему

- **BLOCKED (объяснено по инструкции) — исторический архив
  `h-self-install-20261123T055620Z-54661856`.** Каталога нет в
  `/srv/harness-autopilot/integration` (проверка `ls -d` в этой сессии). Сверка с
  недоступным архивом не выдаётся за проведённую; чужие integration-каталоги не
  изменялись. Итог конфликтов перенесён из доступных сохранённых конфликтов и текущего git.
- **SCOPE-CUT — cloud auto-provisioning и живой SSH.** Cloud явно вне v1; сервер,
  ключ и отпечаток не предоставлялись. Живая установка не выполнялась: self-install
  проверен настоящими CLI/shell/файловой очередью/воркером с подменой SSH и model
  только на тестовой границе.
- **PARTIAL — 2 ruff I001 в `test_local_mode.py:3` и `test_self_install.py:3`.**
  Проверено на блобе `36de94a`: ошибка уже там, то есть это не регрессия слияния.
  Не исправлялись, потому что контроллер (`autopilot.py:469 test_integrity`)
  запрещает любые удалённые строки в `tests/` относительно base_commit, а
  исправление сортировки импортов удаляет пустые строки; переписывать тесты
  ради косметики лента не стала. Линт не является гейтом, pytest зелёный.
- **SKIPPED (штатно, тесты не ослаблялись):** 2 installed-package теста без
  подготовленных wheel-venv (`HARNESS_INSTALLED_PYTHON`,
  `HARNESS_BACKEND_INSTALLED_PYTHON`) и 1 тест rust-профиля без `rustc`.
- **Наблюдение:** `master` — движущаяся цель; слияние сделано с `37ce64c`.
  Если контроллер сдвинет LIVE дальше до интеграции, следующий конкретный шаг —
  обычный merge нового `master` в эту ветку; в этой сессии он не выполнялся.
- Не запускался rewrite/review-агент — прямо запрещено законами харнесс-роя.
  Сохранённые FAIL/отчёты не перезаписывались; пакет передан через ветку и этот REPORT.md.
