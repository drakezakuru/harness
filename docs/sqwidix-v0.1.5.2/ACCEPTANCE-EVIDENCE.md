# Sqwidix v0.1.5.2 — доказательства приёмки (`ACCEPTANCE-EVIDENCE.md`)

**Статус:** release candidate, `in_progress` (pre-tag).
**Целевая внутренняя версия:** `0.1.52` (тег `v0.1.5.2` ↔ `0.1.52`). В фактическом `main` `de467186` все пять version-литералов равны `0.1.52`, `scripts/check-release` присутствует (964 строки; dir-fd/O_NOFOLLOW, лимит 1 MiB, `re.MULTILINE`). Исторический снимок `main` `30912e9` (93 коммита / 248 файлов, литералы `0.1.51`, без `scripts/check-release`) замещён PR #87 и сохранён только как исторический. Исторические снимки составного кандидата PR82 (`3edf66c`) / PR84 (`156ee9d`) на базе `3ced760` и промежуточный PR85 (`b531619`, merge на базе `57711da` с docs-коммитом `989377f`) закрыты/замещены и сохранены ниже только как исторические снимки ревью.
**Фактическая база:** `main` `de467186cfc2e2a330db970cdff3a04d756d656b` (tree `aa4ac00351038cc04aefaf797666de4c8360fe26`, parent `30912e9e2d208962f308011ba27a7cbdecae4cfb`; PR #87 влит 2026-12-30T13:31:22Z; PR #83 `30912e9` влит 2026-12-30T12:49:07Z; PR #81 `57711da` влит 2026-12-30T12:34:16Z). Относительно `v0.1.5.1` — 94 коммита / 262 файла (104967 вставок, 1776 удалений).
**Ветка/workspace:** `impl/d1-docs-0152-r25` в изолированном docs-worktree `nextgen-d1-docs-0152-r25` (база `de467186`, новый коммит поверх `de467186`; owned-документы перенесены в `de467186` PR #87 и обновлены под фактический `main` `de467186`).

## Что проверяется в этом контуре

- Документы и индексы (`CHANGELOG.md`, `docs/sqwidix-v0.1.5.2/*`, `docs/README.md`, `docs/PLAN-QUEUE.md`; `docs/harness/РАСШИРЕНИЯ.md` и `docs/NEXTGEN-PROVIDER-COMPOSITION.md` уже в `de467186` из PR #87 и в этом проходе не редактировались) соответствуют фактическому `main` `de467186` и требованиям `./scripts/check-docs`, `./scripts/check-docs --release-docs v0.1.5.2` (проверка использует имя каталога тега `sqwidix-v0.1.5.2`, а не внутреннюю версию `0.1.52`) и `./scripts/check-release` / `./scripts/check-release --tag v0.1.5.2` (964 строки; dir-fd/O_NOFOLLOW, лимит 1 MiB, `re.MULTILINE`; только локальные метаданные, без проверки тега/Draft/CI).
- Строка `nextgen` в `docs/harness/РАСШИРЕНИЯ.md` соответствует фактическим командам CLI и не ломает контрактный тест `harness/tests/test_phase_m_extensions.py`.
- PR #81 (`57711da`, влит 2026-12-30T12:34:16Z) включён в документы как фактическая user-visible правка Desktop header Share (`ConversationPane.tsx`, `transcriptExport.tsx`, новый `harness-app/tests/ui/header-share-transcript.test.tsx`); отдельные acceptance-числа PR #81 не заявляются; тег, Draft и публикация не заявляются.
- PR #83 (`30912e9`, влит 2026-12-30T12:49:07Z) включён в документы как фактическая user-visible правка отключённого таймаута модели: `[model].timeout = "off"`/null (`None`) больше не падает с `TypeError` в `ResilientModel` (`wait_end=None`, повторы ограничены `max_retries`/breaker/конечным remaining/deadline), sidecar btw timeout сохраняет `None` при отключённом таймауте и ограничивает конечные значения как `min(12, timeout)`; добавлены регрессии `harness/tests/test_timeout_disabled_and_sidecar.py` на локальных fake-моделях; вызовы провайдеров и model-quality не заявляются; тег, Draft и публикация не заявляются.
- PR #87 (`de467186`, влит 2026-12-30T13:31:22Z) — release freeze на фактическом `main`: пять version-манифестов (`harness/pyproject.toml`, `harness/src/harness/__init__.py`, `harness-remote/pyproject.toml`, `harness-remote/src/harness_remote/__init__.py`, `harness-app/package.json`) равны `0.1.52`; добавлены `scripts/check-release` (964 строки; dir-fd/O_NOFOLLOW, лимит 1 MiB, `re.MULTILINE`), `tests/test_check_release.py` (819 строк) и `harness/tests/test_release_version_sync.py` (60 строк); `acceptance.yml` вызывает `./scripts/check-release` в `docs-and-guards`. Guard проверяет только локальные метаданные и не доказывает тег, Draft, вложения или CI.
- Наблюдаемые CI-прогоны на `main` `de467186` (push): `Sqwidix Acceptance Gate` run `52760368189` — status `in_progress`, 4/5 jobs success (`docs-and-guards`, `desktop-native`, `server-and-pg`, `desktop-renderer`), `core-and-wheels` в работе; итог 5/5 не заявляется. `Sqwidix opt-in live acceptance` run `52760368081` — completed success только потому, что job `live` — skipped (owner opt-in disabled); `http-502` success; живые провайдеры и model-quality не заявляются.
- Read-only аудит r24 (audit context, не артефакты): ожидаемые 8 Draft-вложений — 6 файлов `dist-release` (2 `.deb`, 2 `.spdx.json`, `SHA256SUMS` 4 строки, `SHA256SUMS.sigstore.json`) + `ACCEPTANCE-EVIDENCE.md` + `USER-GUIDE.md`; контракт независимой проверки — `isDraft`, 8 вложений, `sha256sum --check --strict` 4/4, `cosign verify-blob`, docs побайтово с тегом. Артефакты не существуют и не заявляются.
- PR #88 (r23b, открыт) не входит в frozen 0.1.5.2 (`de467186`) и не заявляется.
- Нет выдуманных чисел, run id, тегов или Draft-проверок: всё, что не выполнялось, помечено как pending.

## Локальные проверки pre-tag прохода r25 (база `de467186`, пять литералов `0.1.52`, `scripts/check-release` 964 строки)

Все команды ниже запускались из корня изолированного docs-worktree `nextgen-d1-docs-0152-r25` (ветка `impl/d1-docs-0152-r25`, база `de467186`) после внесения правок в owned-документы; guards запускались с приватными временными `HOME`/`TMPDIR` и `PYTHONDONTWRITEBYTECODE=1`. Числа и выводы не заимствованы из других прогонов.

| Проверка | Команда | Фактический результат |
|---|---|---|
| Документы после правок | `./scripts/check-docs` | `rc=0`; 34 строки `OK` (entry docs + все версии), включая `docs/sqwidix-v0.1.5.2`: 4 markdown-файла, `0 errors` |
| Release-docs | `./scripts/check-docs --release-docs v0.1.5.2` | `rc=0`; 35 строк `OK`; `OK: checked 4 markdown files in .../docs/sqwidix-v0.1.5.2; 0 errors.` и `OK: release docs present for v0.1.5.2 (ACCEPTANCE-EVIDENCE.md, USER-GUIDE.md).` |
| Контракт релиза (default) | `python3 scripts/check-release` | `rc=0`; `OK: version manifests agree: 0.1.52 (target tag v0.1.5.2)`, `OK: CHANGELOG top heading v0.1.5.2 matches internal version 0.1.52`, `OK: release docs complete for v0.1.5.2: PLAN.md, WORK.md, ACCEPTANCE-EVIDENCE.md, USER-GUIDE.md`, `OK: PLAN-QUEUE row 0.1.5.2 status in_progress (prepared release)`, `OK: docs/README row 0.1.5.2 status in_progress, internal 0.1.52`, `OK: release contract verified for v0.1.5.2 (internal 0.1.52); local metadata only, no publication claim.` |
| Контракт релиза (`--tag`) | `python3 scripts/check-release --tag v0.1.5.2` | `rc=0`; те же 6 строк `OK`, что и для default |
| Whitespace | `git diff --check` | `rc=0`, вывод пуст |
| Guard: секреты | `python3 scripts/secret_scan.py` | `rc=0`; `{"attested_findings": 179, "scanned_files": 5271, "status": "passed", "unapproved_findings": 0}` |
| Guard: legacy-идентификаторы | `python3 scripts/rename_guard.py` | `rc=0`; `Legacy identity inventory: 445 files, no unreviewed identifiers.` |
| Guard: secret paths | `python3 scripts/gen_secret_paths.py --check` | `rc=0`; вывод пуст |
| Guard: неподключённые модули | `python3 scripts/unwired_guard.py` | `rc=0`; `unwired-guard: OK: 274 modules, 249 reachable from 16 entry points, 25 allowlisted, 0 errors.` |

Ограничение: `scripts/check-release` проверяет только локальные метаданные (`done`-rule локальный) и не доказывает тег, Draft, вложения или CI; в проходе r25 точечные pytest-тесты не перезапускались (см. исторический снимок r21e ниже). Аннотированный тег `v0.1.5.2`, Draft Release и проверка вложений не выполнялись; публикация не выполнялась.

## Исторический снимок локальных проверок docs-зоны r21e (база `30912e9`, `0.1.51`, без `scripts/check-release`; замещён `de467186`)

Все команды ниже запускались из корня изолированного docs-worktree `nextgen-release-docs-r21e` (ветка `impl/release-docs-0152-r21e`, база `30912e9`; version-литералы `0.1.51`; `scripts/check-release` в фактическом `main` `30912e9` отсутствует) после внесения правок в owned-документы. Числа и выводы не заимствованы из других прогонов; guards и pytest запускались через venv Python 3.12.3 (`<venv>/bin/python`), с приватными временными `HOME`/`TMPDIR` и `PYTHONDONTWRITEBYTECODE=1`.

| Проверка | Команда | Фактический результат |
|---|---|---|
| Документы после правок | `./scripts/check-docs` | `rc=0`; 34 строки `OK` (entry docs + все версии), включая `docs/sqwidix-v0.1.5.2`: 4 markdown-файла, `0 errors` |
| Release-docs | `./scripts/check-docs --release-docs v0.1.5.2` | `rc=0`; 35 строк `OK`; `OK: checked 4 markdown files in .../docs/sqwidix-v0.1.5.2; 0 errors.` и `OK: release docs present for v0.1.5.2 (ACCEPTANCE-EVIDENCE.md, USER-GUIDE.md).` |
| Точечный контракт `РАСШИРЕНИЯ.md` | `PYTHONPATH=harness/src PYTHONDONTWRITEBYTECODE=1 <venv>/bin/python -m pytest -q -p no:cacheprovider harness/tests/test_phase_m_extensions.py` (venv Python 3.12.3, pytest 9.2.0) | `4 passed in 1.89s`, `rc=0` |
| Точечные регрессии timeout off/None | `PYTHONPATH=harness/src PYTHONDONTWRITEBYTECODE=1 <venv>/bin/python -m pytest -q -p no:cacheprovider harness/tests/test_timeout_disabled_and_sidecar.py` (venv Python 3.12.3, pytest 9.2.0) | `10 passed in 2.15s`, `rc=0` |
| Whitespace новой/изменённой разницы | `git diff --check` | `rc=0`, вывод пуст (проверено с `git add -N` для четырёх новых markdown-файлов) |
| Guard: секреты | `<venv>/bin/python scripts/secret_scan.py` | `rc=0`; `{"attested_findings": 179, "scanned_files": 5268, "status": "passed", "unapproved_findings": 0}` |
| Guard: legacy-идентификаторы | `<venv>/bin/python scripts/rename_guard.py` | `rc=0`; `Legacy identity inventory: 445 files, no unreviewed identifiers.` |
| Guard: secret paths | `<venv>/bin/python scripts/gen_secret_paths.py --check` | `rc=0`; вывод пуст |
| Guard: неподключённые модули | `<venv>/bin/python scripts/unwired_guard.py` | `rc=0`; `unwired-guard: OK: 274 modules, 249 reachable from 16 entry points, 25 allowlisted, 0 errors.` |

В историческом снимке r21e `scripts/check-release` отсутствовал (исторический `main` `30912e9` имел литералы `0.1.51`, guard отсутствовал), поэтому контракт релиза там не запускался. В фактическом `main` `de467186` (PR #87) guard и литералы `0.1.52` присутствуют — текущие локальные прогоны зафиксированы в разделе r25 ниже; тег, Draft, вложения и CI guard не доказывает.

## Исторический снимок изолированной docs-зоны r21d (база `57711da`: 92 коммита / 246 файлов, `0.1.51`, без `scripts/check-release`)

Ниже сохранена историческая запись предыдущей ветки `impl/release-docs-0152-r21d` (docs-коммит `989377f`; база `57711da`, 92 коммита / 246 файлов, 102279 вставок / 1763 удаления; `0.1.51`, без `scripts/check-release`) — только как исторический снимок, не текущее состояние; в текущем составном кандидате счётчики `secret_scan`/`rename_guard`/`unwired_guard` и версии будут отличаться.

| Проверка | Команда | Фактический результат исторического снимка |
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

## Составной кандидат: исторические снимки ревью (PR82 `3edf66c`, PR84 `156ee9d`, PR85 `b531619`; закрыты/замещены)

- Пять version-литералов в `3edf66c` (read-only `git show`): `harness/pyproject.toml` — `version = "0.1.52"`; `harness/src/harness/__init__.py` — `__version__ = "0.1.52"`; `harness-remote/pyproject.toml` — `version = "0.1.52"`; `harness-remote/src/harness_remote/__init__.py` — `__version__ = "0.1.52"`; `harness-app/package.json` — `"version": "0.1.52"`. В `156ee9d` (PR84, закрыт/замещён) и в промежуточном `b531619` (PR85, merge на базе `57711da` с docs-коммитом `989377f`, замещён r21e) те же пять литералов — `0.1.52` (read-only `git show`).
- `scripts/check-release` присутствует в этих исторических снимках (в базе `3ced760` и фактическом `main` `30912e9` отсутствует) и проверялся локально на временном fixture для `3edf66c` (историческая запись r21d): `git archive 3edf66c` в `mktemp -d` + подстановка исправленных owned-документов (репозиторий не изменялся, временный каталог удалён). Default и `--tag v0.1.5.2` вернули `rc=0` с выводом: `OK: version manifests agree: 0.1.52 (target tag v0.1.5.2)`, `OK: CHANGELOG top heading v0.1.5.2 matches internal version 0.1.52`, `OK: release docs complete for v0.1.5.2: PLAN.md, WORK.md, ACCEPTANCE-EVIDENCE.md, USER-GUIDE.md`, `OK: PLAN-QUEUE row 0.1.5.2 status in_progress (prepared release)`, `OK: docs/README row 0.1.5.2 status in_progress, internal 0.1.52`, `OK: release contract verified for v0.1.5.2 (internal 0.1.52); local metadata only, no publication claim.` В том же временном fixture `./scripts/check-docs` вернул `rc=0`. Для `156ee9d` и `b531619` этим писателем контракт релиза локально не запускался.
- Guard проверяет только локальные метаданные (done-rule `scripts/check-release` локальный: он не доказывает тег, Draft, вложения или CI); тег `v0.1.5.2`, Draft Release, вложения и публикация не проверялись и не выполнялись. В фактическом `main` `de467186` (PR #87) guard и пять литералов `0.1.52` присутствуют; локальные прогоны guard зафиксированы в разделе r25 выше, тег/Draft/вложения и nightly не заявляются.

## Что остаётся pending (не заявляется как выполненное)

- Финальный полный гейт на смерженном кандидате (сьют, `scripts/check-release`, пять guards, `acceptance.yml` 5/5, `nightly.yml`, Desktop-проверки) — **не выполнялся** этим писателем и не подтверждён; на момент записи `Sqwidix Acceptance Gate` run `52760368189` на `main` `de467186` (push): status `in_progress`, 4/5 jobs success (`docs-and-guards`, `desktop-native`, `server-and-pg`, `desktop-renderer`), `core-and-wheels` в работе — 5/5 не заявляется; `nightly.yml` не наблюдался.
- PR #81 влит в `main` `57711da` 2026-12-30T12:34:16Z, PR #83 влит в `main` `30912e9` 2026-12-30T12:49:07Z, PR #87 влит в `main` `de467186` 2026-12-30T13:31:22Z; отдельные acceptance-числа PR #81/PR #83 не заявляются; наблюдаемые run id `main` `de467186` — в разделе выше. `Sqwidix opt-in live acceptance` run `52760368081` на `de467186` completed success только потому, что job `live` — skipped (owner opt-in disabled); `http-502` success; живые провайдеры/model-quality не заявляются.
- `scripts/check-release`: в фактическом `main` `de467186` присутствует (964 строки; dir-fd/O_NOFOLLOW, лимит 1 MiB, `re.MULTILINE`); локальные прогоны `./scripts/check-release` и `./scripts/check-release --tag v0.1.5.2` — `rc=0` (таблица r25 ниже). Guard проверяет только локальные метаданные и не доказывает тег, Draft, вложения или CI. Исторические снимки PR82 `3edf66c`/PR84 `156ee9d`/PR85 `b531619` содержали guard (локальная проверка зафиксирована только для исторического `3edf66c`); исторический `main` `30912e9` guard не имел. `docs/README.md`/`docs/PLAN-QUEUE.md` соответствуют контракту (`0.1.5.2` `in_progress`/`0.1.52`, `0.1.5.0`/`0.1.5.1` `done`/`0.1.50`/`0.1.51`, `0.1.4.5` `done`).
- Аннотированный тег `v0.1.5.2`, Draft Release (workflow `release-desktop.yml`), независимая проверка вложений (`isDraft`, число вложений, `sha256sum --check --strict`, `cosign verify-blob`, совпадение документов с тегом) — **не выполнялись и не подтверждены**. Read-only аудит r24 — audit context (не артефакты): ожидаемые 8 Draft-вложений (6 файлов `dist-release`: 2 `.deb`, 2 `.spdx.json`, `SHA256SUMS` 4 строки, `SHA256SUMS.sigstore.json`; плюс `ACCEPTANCE-EVIDENCE.md` и `USER-GUIDE.md`); контракт проверки — `isDraft`, 8 вложений, `sha256sum --check --strict` 4/4, `cosign verify-blob`, docs побайтово с тегом. Артефакты не существуют и не заявляются.
- Публикация — **не выполнялась**; отдельное решение владельца и в `done` не входит.
- В фактическом `main` `de467186` (PR #87) все пять version-литералов равны `0.1.52`, `scripts/check-release` присутствует; исторические `main` `30912e9` (0.1.51, без guard) и docs-базы `3ced760`/`57711da` фиксировали `0.1.51` и сохранены только как исторические.
- PR #88 (r23b, открыт) не входит в frozen 0.1.5.2 (`de467186`) и не заявляется.
- Утверждения о вызовах живых провайдеров и model-quality PR #83 не делаются: регрессии используют локальные fake-модели; реальная сеть/провайдеры/ключи не задействовались.

## Известные расхождения документации вне owned-зоны (не исправлялись)

1. **`harness-app/README.md`:** устаревшие утверждения о React-студии «для Tauri v2 и Electron» и о релизной сборке «Tauri DEB, AppImage с системным WebKitGTK и отдельный Electron DEB». Фактически Tauri/Rust Desktop удалён в `0.1.4.0.7`; `.github/workflows/release-desktop.yml` собирает Electron `.deb` (`x64`/`arm64`) и создаёт Draft Release, без AppImage и Tauri DEB. Не редактировалось (вне ownership).
2. **`harness-app/packaging/Sqwidix.appdata.xml`:** последняя запись `<release version="0.1.11" date="2026-12-14"/>`; более поздние внутренние версии (`0.1.12+`, `0.1.5x`) не отражены. Не редактировалось (вне ownership).
3. **`README.md`:** раздел Desktop говорит, что workflow собирает `.deb` для amd64/arm64 и прикладывает их к релизу `v<версия>`, и предлагает `sudo apt install ./Sqwidix-Electron-<версия>-linux-amd64.deb`. Фактический workflow создаёт **Draft** (`gh release create --draft`), использует архитектурные суффиксы матрицы `x64`/`arm64` (`Sqwidix-Electron-$version-linux-$SQWIDIX_ARCH.deb`) и внутреннюю версию пакета (`0.1.52` — целевая), а не тег; упоминания Draft и суффикса `x64` в README отсутствуют. Не редактировалось (вне ownership).
4. **`docs/sqwidix-v0.1.5.1/{PLAN,WORK,ACCEPTANCE-EVIDENCE}.md`:** PLAN/WORK (D1) упоминают аннотированный тег `v0.1.5.1` и проверку Draft Release, но `ACCEPTANCE-EVIDENCE.md` фиксирует только гейт `e6f3361`/run `50647869763` 5/5 и не содержит независимой проверки вложений Draft (`isDraft`, число вложений, `sha256sum --check --strict`, `cosign verify-blob`). Не редактировалось (вне ownership).

## Границы и инварианты

- A20: бюджеты — только время и шаги; токены/USD не являются жёстким лимитом; `max_tokens` к провайдеру не отправляется; конфиг с `max_output_tokens`/`provider_max_output_tokens` теперь отклоняется.
- Лицензии: `harness/` и `harness-remote/` — MIT, `harness-app/` — AGPL-3.0-or-later (без изменений); новых зависимостей нет.
- Секреты не логируются, не печатаются и не попадают в git/документы; реальные провайдеры/ключи/`~` в проверках не использовались.
- Изменены только owned-файлы (в проходе r25 — только owned-пути из 7 разрешённых); `git stash` не использовался; ветка не переключалась; тег/Draft/публикация/merge/push в `main` не выполнялись (push только собственной non-default ветки `impl/d1-docs-0152-r25` по указанию координатора).
