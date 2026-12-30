# Sqwidix v0.1.5.2 — доказательства приёмки (`ACCEPTANCE-EVIDENCE.md`)

**Статус:** release candidate, `in_progress` (pre-tag).
**Целевая внутренняя версия:** `0.1.52` (тег `v0.1.5.2` ↔ `0.1.52`). В фактическом `main` `57711da` пять version-литералов ещё `0.1.51`, `scripts/check-release` отсутствует; в текущем составном релиз-кандидате (после отдельной commit-зоны Writer A на базе `57711da`) литералы станут `0.1.52` и появится `scripts/check-release`. Исторические снимки составного кандидата PR82 (`3edf66c`) / PR84 (`156ee9d`) закрыты/замещены и сохранены ниже как снимки ревью.
**Фактическая база:** `main` `57711da7e369da1a56368437aa8b1bea6997238f` (tree `2677c7923b430e7853ca4e0d80a603dd0d274f7a`, parent `3ced760266c303d13b6b1a01fd475c02ead1d984`; PR #81 влит 2026-12-30T12:34:16Z). Относительно `v0.1.5.1` — 92 коммита / 246 файлов (102279 вставок, 1763 удаления).
**Ветка/workspace:** `impl/release-docs-0152-r21d` в свежем изолированном docs-worktree `nextgen-release-docs-r21d` (база `57711da`, чистый старт; owned-документы перенесены из docs-коммита `92cbae9` ветки r21).

## Что проверяется в этом контуре

- Документы и индексы (`CHANGELOG.md`, `docs/sqwidix-v0.1.5.2/*`, `docs/README.md`, `docs/PLAN-QUEUE.md`, `docs/harness/РАСШИРЕНИЯ.md`, `docs/NEXTGEN-PROVIDER-COMPOSITION.md`) соответствуют фактическому `main` `57711da` и требованиям `./scripts/check-docs` / `./scripts/check-docs --release-docs v0.1.5.2` (проверка использует имя каталога тега `sqwidix-v0.1.5.2`, а не внутреннюю версию `0.1.52`).
- Строка `nextgen` в `docs/harness/РАСШИРЕНИЯ.md` соответствует фактическим командам CLI и не ломает контрактный тест `harness/tests/test_phase_m_extensions.py`.
- PR #81 (`57711da`, влит 2026-12-30T12:34:16Z) включён в документы как фактическая user-visible правка Desktop header Share (`ConversationPane.tsx`, `transcriptExport.tsx`, новый `harness-app/tests/ui/header-share-transcript.test.tsx`); run id/числа CI, тег, Draft и публикация не заявляются.
- Нет выдуманных чисел, run id, тегов или Draft-проверок: всё, что не выполнялось, помечено как pending.

## Локальные проверки в изолированной docs-зоне r21d (база `57711da`, `0.1.51`, без `scripts/check-release`)

Все команды ниже запускались из корня изолированного docs-worktree `nextgen-release-docs-r21d` (ветка `impl/release-docs-0152-r21d`, база `57711da`; version-литералы `0.1.51`; `scripts/check-release` в фактическом `main` `57711da` отсутствует) после внесения правок в owned-документы. Числа и выводы не заимствованы из других прогонов; guards и pytest запускались через venv Python 3.12.3 (`/home/ubuntu/sqwidix/.venv/bin/python` → в таблице `<venv>/bin/python`), с приватными временными `HOME`/`TMPDIR` и `PYTHONDONTWRITEBYTECODE=1`.

| Проверка | Команда | Фактический результат |
|---|---|---|
| Документы после правок | `./scripts/check-docs` | `rc=0`; 34 строки `OK` (entry docs + все версии), включая `docs/sqwidix-v0.1.5.2`: 4 markdown-файла, `0 errors` |
| Release-docs | `./scripts/check-docs --release-docs v0.1.5.2` | `rc=0`; 35 строк `OK`; `OK: checked 4 markdown files in .../docs/sqwidix-v0.1.5.2; 0 errors.` и `OK: release docs present for v0.1.5.2 (ACCEPTANCE-EVIDENCE.md, USER-GUIDE.md).` |
| Точечный контракт `РАСШИРЕНИЯ.md` | `PYTHONPATH=harness/src PYTHONDONTWRITEBYTECODE=1 <venv>/bin/python -m pytest -q -p no:cacheprovider harness/tests/test_phase_m_extensions.py` (venv Python 3.12.3, pytest 9.2.0) | `4 passed in 4.12s`, `rc=0` |
| Whitespace новой/изменённой разницы | `git diff --check` | `rc=0`, вывод пуст (проверено с `git add -N` для четырёх новых markdown-файлов) |
| Guard: секреты | `<venv>/bin/python scripts/secret_scan.py` | `rc=0`; `{"attested_findings": 179, "scanned_files": 5267, "status": "passed", "unapproved_findings": 0}` |
| Guard: legacy-идентификаторы | `<venv>/bin/python scripts/rename_guard.py` | `rc=0`; `Legacy identity inventory: 445 files, no unreviewed identifiers.` |
| Guard: secret paths | `<venv>/bin/python scripts/gen_secret_paths.py --check` | `rc=0`; вывод пуст |
| Guard: неподключённые модули | `<venv>/bin/python scripts/unwired_guard.py` | `rc=0`; `unwired-guard: OK: 274 modules, 249 reachable from 16 entry points, 25 allowlisted, 0 errors.` |
| Проверка контракта релиза на временном fixture | `<venv>/bin/python scripts/check-release --tag v0.1.5.2` (и default) в `mktemp -d` из `git archive impl/nextgen-candidate-r21b` + `scripts/check-release` из `impl/release-guard-r21` + подстановка обновлённых owned-документов (репозиторий не изменялся; временный каталог вне worktree) | `rc=0` (default и `--tag v0.1.5.2`): `OK: version manifests agree: 0.1.52 (target tag v0.1.5.2)`, `OK: CHANGELOG top heading v0.1.5.2 matches internal version 0.1.52`, `OK: release docs complete for v0.1.5.2: PLAN.md, WORK.md, ACCEPTANCE-EVIDENCE.md, USER-GUIDE.md`, `OK: PLAN-QUEUE row 0.1.5.2 status in_progress (prepared release)`, `OK: docs/README row 0.1.5.2 status in_progress, internal 0.1.52`, `OK: release contract verified for v0.1.5.2 (internal 0.1.52); local metadata only, no publication claim.` В том же временном fixture `./scripts/check-docs` вернул `rc=0` |

## Исторический снимок изолированной docs-зоны r21 (база `3ced760`: `0.1.51`, без `scripts/check-release`)

Ниже сохранена историческая запись предыдущей ветки `impl/release-docs-0152-r21` (docs-коммиты `53cd9d3` → `2409e82` → `92cbae9`; база `3ced760`, 91 коммит / 244 файла) — только как исторический снимок, не текущее состояние; в составном кандидате счётчики `secret_scan`/`rename_guard`/`unwired_guard` будут отличаться.

| Проверка | Команда | Фактический результат исторического снимка |
|---|---|---|
| Базовая проверка документов до правок | `./scripts/check-docs` | `rc=0`; entry markdown 4/4 без ошибок и все существующие версии без ошибок |
| Базовая release-docs до создания каталога | `./scripts/check-docs --release-docs v0.1.5.2` | `rc=1`; ожидаемо: `FAIL: docs/sqwidix-v0.1.5.2: release documentation directory missing` |
| Документы после правок | `./scripts/check-docs` | `rc=0`; 34 строки `OK` (entry docs + все версии), включая `docs/sqwidix-v0.1.5.2`: 4 markdown-файла, `0 errors` |
| Release-docs после создания каталога | `./scripts/check-docs --release-docs v0.1.5.2` | `rc=0`; `OK: checked 4 markdown files ... docs/sqwidix-v0.1.5.2; 0 errors.` и `OK: release docs present for v0.1.5.2 (ACCEPTANCE-EVIDENCE.md, USER-GUIDE.md).` |
| Точечный контракт `РАСШИРЕНИЯ.md` | `PYTHONPATH=harness/src <venv>/bin/python -m pytest -q harness/tests/test_phase_m_extensions.py` (venv Python 3.12.3, pytest 9.2.0) | `4 passed in 2.09s`, `rc=0` |
| Whitespace новой/изменённой разницы | `git diff --check` | `rc=0`, вывод пуст (проверено также с `git add -N` для четырёх новых markdown-файлов) |
| Guard: секреты | `python3 scripts/secret_scan.py` | `rc=0`; `{"attested_findings": 179, "scanned_files": 5266, "status": "passed", "unapproved_findings": 0}` |
| Guard: legacy-идентификаторы | `python3 scripts/rename_guard.py` | `rc=0`; `Legacy identity inventory: 445 files, no unreviewed identifiers.` |
| Guard: secret paths | `python3 scripts/gen_secret_paths.py --check` | `rc=0`; вывод пуст |
| Guard: неподключённые модули | `python3 scripts/unwired_guard.py` | `rc=0`; `unwired-guard: OK: 274 modules, 249 reachable from 16 entry points, 25 allowlisted, 0 errors.` |

## Составной кандидат: исторические снимки ревью (PR82 `3edf66c`, PR84 `156ee9d`; закрыты/замещены)

- Пять version-литералов в `3edf66c` (read-only `git show`): `harness/pyproject.toml` — `version = "0.1.52"`; `harness/src/harness/__init__.py` — `__version__ = "0.1.52"`; `harness-remote/pyproject.toml` — `version = "0.1.52"`; `harness-remote/src/harness_remote/__init__.py` — `__version__ = "0.1.52"`; `harness-app/package.json` — `"version": "0.1.52"`. В `156ee9d` (PR84, закрыт/замещён) те же пять литералов — `0.1.52` (read-only `git show`).
- `scripts/check-release` присутствует в этих исторических снимках (в базе `3ced760` и фактическом `main` `57711da` отсутствует) и проверялся локально на временном fixture: `git archive 3edf66c` в `mktemp -d` + подстановка исправленных owned-документов (репозиторий не изменялся, временный каталог удалён). Default и `--tag v0.1.5.2` вернули `rc=0` с выводом: `OK: version manifests agree: 0.1.52 (target tag v0.1.5.2)`, `OK: CHANGELOG top heading v0.1.5.2 matches internal version 0.1.52`, `OK: release docs complete for v0.1.5.2: PLAN.md, WORK.md, ACCEPTANCE-EVIDENCE.md, USER-GUIDE.md`, `OK: PLAN-QUEUE row 0.1.5.2 status in_progress (prepared release)`, `OK: docs/README row 0.1.5.2 status in_progress, internal 0.1.52`, `OK: release contract verified for v0.1.5.2 (internal 0.1.52); local metadata only, no publication claim.` В том же временном fixture `./scripts/check-docs` вернул `rc=0`.
- Guard проверяет только локальные метаданные; тег `v0.1.5.2`, Draft Release, вложения, CI и публикация не проверялись и не выполнялись. Текущий финальный составной кандидат на базе `main` `57711da` будет гейтироваться и ревьюиться отдельно; его head hash, guard-результат и CI этим писателем не заявляются.

## Что остаётся pending (не заявляется как выполненное)

- Финальный полный гейт на смерженном кандидате (сьют, `scripts/check-release`, пять guards, `acceptance.yml` 5/5, `nightly.yml`, Desktop-проверки) — **не выполнялся** этим писателем и не подтверждён; run id и числа появятся только из машинных источников после фактического прогона.
- PR #81 влит в `main` `57711da` 2026-12-30T12:34:16Z; отдельный post-merge прогон `main` CI и acceptance-числа PR #81 этим писателем не перепроверялись и не заявляются (run id не приводится).
- `scripts/check-release`: в фактическом `main` `57711da` отсутствует; в текущем составном кандидате (после отдельной commit-зоны Writer A на базе `57711da`) появится; исторические снимки PR82 `3edf66c`/PR84 `156ee9d` содержали guard и проходили локальную проверку; `docs/README.md`/`docs/PLAN-QUEUE.md` соответствуют контракту (`0.1.5.2` `in_progress`/`0.1.52`, `0.1.5.0`/`0.1.5.1` `done`/`0.1.50`/`0.1.51`, `0.1.4.5` `done`).
- Аннотированный тег `v0.1.5.2`, Draft Release (workflow `release-desktop.yml`), независимая проверка вложений (`isDraft`, число вложений, `sha256sum --check --strict`, `cosign verify-blob`, совпадение документов с тегом) — **не выполнялись и не подтверждены**.
- Публикация — **не выполнялась**; отдельное решение владельца и в `done` не входит.
- Пять version-литералов в фактическом `main` `57711da` равны `0.1.51` (bump выполнит отдельная зона Writer A в составном кандидате; этим docs-писателем version-файлы не редактировались); историческая docs-база `3ced760` фиксировала `0.1.51`.

## Известные расхождения документации вне owned-зоны (не исправлялись)

1. **`harness-app/README.md`:** устаревшие утверждения о React-студии «для Tauri v2 и Electron» и о релизной сборке «Tauri DEB, AppImage с системным WebKitGTK и отдельный Electron DEB». Фактически Tauri/Rust Desktop удалён в `0.1.4.0.7`; `.github/workflows/release-desktop.yml` собирает Electron `.deb` (`x64`/`arm64`) и создаёт Draft Release, без AppImage и Tauri DEB. Не редактировалось (вне ownership).
2. **`harness-app/packaging/Sqwidix.appdata.xml`:** последняя запись `<release version="0.1.11" date="2026-12-14"/>`; более поздние внутренние версии (`0.1.12+`, `0.1.5x`) не отражены. Не редактировалось (вне ownership).
3. **`README.md`:** раздел Desktop говорит, что workflow собирает `.deb` для amd64/arm64 и прикладывает их к релизу `v<версия>`, и предлагает `sudo apt install ./Sqwidix-Electron-<версия>-linux-amd64.deb`. Фактический workflow создаёт **Draft** (`gh release create --draft`), использует архитектурные суффиксы матрицы `x64`/`arm64` (`Sqwidix-Electron-$version-linux-$SQWIDIX_ARCH.deb`) и внутреннюю версию пакета (`0.1.52` — целевая), а не тег; упоминания Draft и суффикса `x64` в README отсутствуют. Не редактировалось (вне ownership).
4. **`docs/sqwidix-v0.1.5.1/{PLAN,WORK,ACCEPTANCE-EVIDENCE}.md`:** PLAN/WORK (D1) упоминают аннотированный тег `v0.1.5.1` и проверку Draft Release, но `ACCEPTANCE-EVIDENCE.md` фиксирует только гейт `e6f3361`/run `50647869763` 5/5 и не содержит независимой проверки вложений Draft (`isDraft`, число вложений, `sha256sum --check --strict`, `cosign verify-blob`). Не редактировалось (вне ownership).

## Границы и инварианты

- A20: бюджеты — только время и шаги; токены/USD не являются жёстким лимитом; `max_tokens` к провайдеру не отправляется; конфиг с `max_output_tokens`/`provider_max_output_tokens` теперь отклоняется.
- Лицензии: `harness/` и `harness-remote/` — MIT, `harness-app/` — AGPL-3.0-or-later (без изменений); новых зависимостей нет.
- Секреты не логируются, не печатаются и не попадают в git/документы; реальные провайдеры/ключи/`~` в проверках не использовались.
- Изменены только owned-файлы; `git stash` не использовался; ветка не переключалась; тег/Draft/публикация/merge/push в `main` не выполнялись (push только собственной non-default ветки по указанию координатора).
