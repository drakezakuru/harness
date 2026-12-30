# Sqwidix v0.1.5.2 — доказательства приёмки (`ACCEPTANCE-EVIDENCE.md`)

<!-- sqwidix-release-doc-state:v1
{
  "schema": "sqwidix-release-doc-state.v1",
  "kind": "pre-tag-snapshot",
  "version": "0.1.5.2",
  "snapshot": {
    "as_of_commit": "5d31c67d1f299c1684bb2cdc231a5b1197ee6cdd",
    "recorded_at": "2026-12-30",
    "tag_at_snapshot": "not-created",
    "draft_at_snapshot": "not-created"
  },
  "historical_record": {
    "tag_oid": "9cc2936563418e0e6355d4010519aee7fc5ea731",
    "main_commit": "5d31c67d1f299c1684bb2cdc231a5b1197ee6cdd",
    "draft_id": "504125623",
    "status": "historical-record-only-not-verified"
  },
  "replacement": {
    "status": "completed",
    "condition": "repaired main + new full gate + owner action"
  },
  "post_verification_receipt": {
    "state": "recorded",
    "verified_at": "2026-12-30",
    "tag_oid": "6527047345e7e1805165d8871a37a92b2b767709",
    "target_commit": "1559f3cd19383664be5c77a75b87b775ba67e730",
    "draft_id": "504335047",
    "workflow_run_id": "52809274621",
    "is_draft": true,
    "asset_count": 8,
    "sha256sum": "4/4 OK (--strict); all 8 asset digests matched GitHub",
    "cosign_verify_blob": "Verified OK (cosign v2.6.1, release-desktop.yml@refs/tags/v0.1.5.2; negative v0.1.5.1 rejected)",
    "docs_cmp_tag": true,
    "published_at": "2026-12-30T18:22:20Z"
  }
}
-->

> [!NOTE]
> **Post-verification receipt (`2026-12-30`, закрывающая запись на `main` поверх тега `v0.1.5.2`):**
> - Финальный `main` тега: `1559f3cd19383664be5c77a75b87b775ba67e730` (parent `6c63e0c5c332e126ac57d2ef13ad343ff950ebb0`, PR #92 wrapper fix + PR #93 D1 docs).
> - `Sqwidix Acceptance Gate` run `52803218813`: **5/5 success** (`docs-and-guards`, `desktop-native`, `server-and-pg`, `desktop-renderer`, `core-and-wheels`).
> - Аннотированный тег `v0.1.5.2`: OID `6527047345e7e1805165d8871a37a92b2b767709` (`type=tag` → `1559f3cd19383664be5c77a75b87b775ba67e730`).
> - `Build signed Sqwidix Linux installers` (`release-desktop.yml`) run `52809274621`: **4/4 success** (`arm64`, `x64`, `sign`, `publish-release`).
> - Независимая проверка Draft `504335047` (`isDraft=true` на момент проверки): 8 регулярных файлов, все 8 SHA-256 совпали с GitHub (`Sqwidix-Electron-0.1.52-linux-arm64.deb` 146 943 888 B `881a34e0...`, `Sqwidix-Electron-0.1.52-linux-x64.deb` 164 418 712 B `587091fc...`); `sha256sum -c --strict SHA256SUMS` 4/4 OK; `cosign verify-blob` (v2.6.1) `Verified OK` для `release-desktop.yml@refs/tags/v0.1.5.2` (негативная проверка `v0.1.5.1` отклонена); `cmp` `ACCEPTANCE-EVIDENCE.md` и `USER-GUIDE.md` с `1559f3cd` OK; 0 битых `/tmp/sqwidix-engine` shebang'ов в обоих `.deb`; нативные `arm64` обёртки `sqwidix` и `harness` из распакованного `/opt/Sqwidix Electron/resources/sqwidix-engine/python/bin` выполнились с `rc=0` и вывели `sqwidix 0.1.52`.
> - Публикация выполнена после полной проверки: `draft=false`, `published_at=2026-12-30T18:22:20Z`. Текст ниже сохраняется как датированный pre-tag snapshot.

**Статус документа:** датированный неизменяемый **pre-tag snapshot** (`as of 2026-12-30`, коммит `5d31c67d1f299c1684bb2cdc231a5b1197ee6cdd` до создания тега/Draft); не текущий статус тега, Draft, вложений или приёмки. Историческая запись: старый тег `v0.1.5.2` (объект `9cc2936563418e0e6355d4010519aee7fc5ea731` на `main` `5d31c67d1f299c1684bb2cdc231a5b1197ee6cdd`) и старый Draft `504125623` — исторические артефакты; они не заявляются как verified/accepted и не удаляются. Замена тега/Draft — **planned/conditional** после исправленного `main` (включая отдельный wrapper fix PR #92, которого ещё нет в actual `main` `5d31c67`), нового полного гейта и действия владельца; на момент записи новая замена не создана и не проверена, `post_verification_receipt.state = not-yet-recorded`, публикация не выполнялась.
**Целевая внутренняя версия:** `0.1.52` (тег `v0.1.5.2` ↔ `0.1.52`). В фактическом `main` `5d31c67d1f299c1684bb2cdc231a5b1197ee6cdd` все пять version-литералов равны `0.1.52`, `scripts/check-release` присутствует (узко расширен в r31; dir-fd/O_NOFOLLOW, лимит 1 MiB, `re.MULTILINE`).
**Фактическая база:** `main` `5d31c67d1f299c1684bb2cdc231a5b1197ee6cdd` (tree `63fa4ac363ba02f6a1951ec347122b52c046f299`, parent `de467186cfc2e2a330db970cdff3a04d756d656b`, commit date `2026-12-30T15:50:40+01:00`; PR #89 — r28 docs truth update; фактически изменено 6 файлов, `docs/README.md` не менялся с PR #87). Относительно `v0.1.5.1` — 95 коммитов / 262 файла (105042 вставки, 1779 удалений). Исторический `main` `de467186` (PR #87; 94 коммита / 262 файла, 104967 вставок / 1776 удалений), `30912e9` (93/248, `0.1.51`, без guard), docs-снимки r21/r21d и закрытые PR82/84/85 сохранены только как исторические. **В actual `main` `5d31c67` нет wrapper fix (отдельный PR #92, не влит): новый тег/Draft нельзя выполнять из одного `5d31c67`.**
**Ветка/workspace:** `impl/d1-refinement-0152-r31` в изолированном worktree `nextgen-d1-refinement-writer` (база `5d31c67`; без изменений кода продукта).
**Решение владельца:** ответ `97b87135-17f4-4d00-8193-1f04588ceca0` (2026-12-30) выбрал вариант A — пересоздать тег и Draft `v0.1.5.2` после исправлений и нового полного гейта; `main` не переписывать; публикация не разрешена ([decisions.json](./decisions.json)).

## Что проверяется в этом контуре (r31)

- Owned-документы и индексы (`CHANGELOG.md`, `docs/sqwidix-v0.1.5.2/*`, `docs/README.md`, `docs/PLAN-QUEUE.md`), новый `docs/sqwidix-v0.1.5.2/decisions.json` и узкое расширение `scripts/check-release` соответствуют фактическому `main` `5d31c67`, требованиям `./scripts/check-docs`, `./scripts/check-docs --release-docs v0.1.5.2` и локальному контракту `./scripts/check-release` / `./scripts/check-release --tag v0.1.5.2` (только локальные метаданные; не доказывает удалённый тег, Draft, вложения, подписи или CI).
- PLAN/WORK/ACCEPTANCE разделяют датированный historic pre-tag snapshot и будущие planned/conditional действия; `USER-GUIDE.md` — evergreen (Linux x64/arm64 `.deb`, проверка `sha256sum`/`cosign`, provenance/release discovery) без волатильных lifecycle-фраз.
- Guard `scripts/check-release` в target release mode проверяет: (a) current target `USER-GUIDE.md` не содержит stale lifecycle claims (`in_progress`, tag/Draft not-created/not-verified); (b) при наличии структурированного маркера `sqwidix-release-doc-state:v1` в PLAN/WORK/ACCEPTANCE все три содержат идентичный валидный JSON с `kind=pre-tag-snapshot`, `tag_at_snapshot`/`draft_at_snapshot=not-created` и разделением `post_verification_receipt` (`not-yet-recorded` без evidence keys или `recorded` с обязательными локальными полями). Guard не проверяет удалённое состояние и не сканирует исторические docs вне target release.
- Строка `nextgen` в `docs/harness/РАСШИРЕНИЯ.md` и `docs/NEXTGEN-PROVIDER-COMPOSITION.md` уже в `de467186` (PR #87); в r31 не редактировались.
- PR #81 (`57711da`), PR #83 (`30912e9`), PR #87 (`de467186`) — исторические влитые факты; отдельные acceptance-числа PR #81/PR #83 не заявляются; новые тег/Draft/публикация не заявляются.
- Read-only аудит r24 — audit context (не артефакты): ожидаемые 8 Draft-вложений (6 файлов `dist-release`: 2 `.deb`, 2 `.spdx.json`, `SHA256SUMS` 4 строки, `SHA256SUMS.sigstore.json`; плюс `ACCEPTANCE-EVIDENCE.md` и `USER-GUIDE.md`); контракт проверки — `isDraft`, 8 вложений, `sha256sum --check --strict` 4/4, `cosign verify-blob`, docs побайтово с тегом. Старые тег/Draft — только историческая запись, не verified/accepted; конкретные приватные временные пути старых локальных ассетов в документах не сохраняются.

## Локальные проверки r31 (датированный pre-tag snapshot, база `5d31c67`; без сети/провайдеров/реального HOME)

Все команды ниже запускались из корня изолированного worktree `nextgen-d1-refinement-writer` (ветка `impl/d1-refinement-0152-r31`, база `5d31c67`) после внесения правок в owned-документы и узкого расширения guard; guards и unittest запускались с приватными временными `HOME`/`TMPDIR` и `PYTHONDONTWRITEBYTECODE=1`. Числа и выводы не заимствованы из других прогонов. Это локальные проверки метаданных/guard, а не проверка удалённого тега, Draft, вложений или CI.

| Проверка | Команда | Фактический результат |
|---|---|---|
| Документы после правок | `./scripts/check-docs` | `rc=0`; 34 строки `OK` (entry docs + все версии), включая `docs/sqwidix-v0.1.5.2`: 4 markdown-файла, `0 errors` |
| Release-docs | `./scripts/check-docs --release-docs v0.1.5.2` | `rc=0`; 35 строк `OK`; `OK: checked 4 markdown files in .../docs/sqwidix-v0.1.5.2; 0 errors.` и `OK: release docs present for v0.1.5.2 (ACCEPTANCE-EVIDENCE.md, USER-GUIDE.md).` |
| Контракт релиза (default) | `python3 scripts/check-release` | `rc=0`; 8 строк `OK`, включая `OK: USER-GUIDE has no stale lifecycle claims for v0.1.5.2`, `OK: release-doc state verified for v0.1.5.2: pre-tag-snapshot as of 5d31c67d1f29, post_verification_receipt not-yet-recorded`, `OK: release contract verified for v0.1.5.2 (internal 0.1.52); local metadata only, no publication claim.` |
| Контракт релиза (`--tag`) | `python3 scripts/check-release --tag v0.1.5.2` | `rc=0`; те же 8 строк `OK`, что и для default |
| Существующие тесты guard | `python3 -m unittest -q tests/test_check_release.py` (stdlib unittest, `-I -B` subprocess fixtures) | `rc=0`; `Ran 52 tests in 8.954s`, `OK` (fixture-тесты test owner не изменялись) |
| Whitespace | `git diff --check` | `rc=0`, вывод пуст |
| Guard: секреты | `python3 scripts/secret_scan.py` | `rc=0`; `{"attested_findings": 179, "scanned_files": 5272, "status": "passed", "unapproved_findings": 0}` |
| Guard: legacy-идентификаторы | `python3 scripts/rename_guard.py` | `rc=0`; `Legacy identity inventory: 445 files, no unreviewed identifiers.` |
| Guard: secret paths | `python3 scripts/gen_secret_paths.py --check` | `rc=0`; вывод пуст |
| Guard: неподключённые модули | `python3 scripts/unwired_guard.py` | `rc=0`; `unwired-guard: OK: 274 modules, 249 reachable from 16 entry points, 25 allowlisted, 0 errors.` |
| JSON решения владельца | `python3 -m json.tool docs/sqwidix-v0.1.5.2/decisions.json` | `rc=0` |

Ограничение: `scripts/check-release` проверяет только локальные метаданные (и не доказывает удалённый тег, Draft, вложения, подписи или CI); новые тег/Draft и `post_verification_receipt` остаются `not-yet-recorded`, planned/conditional; старые тег `9cc29365...` и Draft `504125623` — историческая запись без verified/accepted; в actual `main` `5d31c67` отсутствует wrapper fix PR #92.

## Исторический снимок локальных проверок pre-tag прохода r25 (база `de467186`, пять литералов `0.1.52`, `scripts/check-release` 964 строки; сохранён как исторический)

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

Ограничение (на момент исторического r25): `scripts/check-release` проверяет только локальные метаданные (`done`-rule локальный) и не доказывает тег, Draft, вложения или CI; в проходе r25 точечные pytest-тесты не перезапускались (см. исторический снимок r21e ниже). На момент r25 старый тег/Draft ещё не были созданы; позже старый тег `9cc29365...` на `main` `5d31c67` и Draft `504125623` появились как историческая запись (не verified/accepted); новая замена не создана и не проверена; публикация не выполнялась.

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
- Guard проверяет только локальные метаданные (done-rule `scripts/check-release` локальный: он не доказывает тег, Draft, вложения или CI); тег `v0.1.5.2`, Draft Release, вложения и публикация не проверялись и не выполнялись. В фактическом `main` `de467186` (PR #87) guard и пять литералов `0.1.52` присутствуют; локальные прогоны guard зафиксированы в разделе r25 выше, тег/Draft/вложения и полный nightly full-suite не заявляются.

## Будущий post-verification receipt (not-yet-recorded; не заявляется как выполненное)

- `post_verification_receipt.state = not-yet-recorded`. Новый тег `v0.1.5.2`, новый Draft Release (`release-desktop.yml`), независимая проверка вложений (`isDraft`, число вложений, `sha256sum --check --strict`, `cosign verify-blob`, совпадение документов с тегом) и полный новый гейт на исправленном `main` — **planned/conditional**, не созданы и не подтверждены на момент этого снимка.
- Зависимость: в actual `main` `5d31c67` отсутствует отдельный wrapper fix PR #92 (не влит). Новый тег/Draft нельзя выпускать из одного `5d31c67`; сначала исправленный `main` без переписывания истории, затем новый полный гейт на нём, затем явное действие владельца по пересозданию тега/Draft. Старый объект тега `9cc2936563418e0e6355d4010519aee7fc5ea731` (на `main` `5d31c67`) и старый Draft `504125623` остаются исторической записью, не удаляются и не заявляются verified/accepted.
- После фактической замены отдельным явно помеченным обновлением в `main` фиксируется post-verification receipt: tag OID, target commit, workflow run id, `isDraft`, число вложений, `sha256sum`, `cosign`, `cmp` документов. До этого момента любые заявления о новом теге/Draft/проверке запрещены.
- Наблюдаемый `Sqwidix Acceptance Gate` run `52760368189` на историческом `main` `de467186` (push, head `de467186`) — **completed success, 5/5 jobs success** (`docs-and-guards` 13:32:19Z, `desktop-native` 13:33:37Z, `server-and-pg` 13:36:36Z, `desktop-renderer` 13:37:06Z, `core-and-wheels` 14:00:49Z); это гейт на `main` `de467186`, не на новом исправленном main и не на смерженном D1-head docs-ветки. `nightly.yml` (`Sqwidix opt-in live acceptance`) run `52760368081` на `de467186` (push): `http-502` success, `live` skipped (push event; `live` запускается только на non-push при `SQWIDIX_ENABLE_LIVE=1` и `scenario != 'http-502'`; repo variable `SQWIDIX_ENABLE_LIVE=1`); это opt-in live workflow (один offline HTTP 502 тест), не полный nightly full-suite; отдельного широкого nightly full-test-suite workflow нет.
- PR #81 влит в `main` `57711da` 2026-12-30T12:34:16Z, PR #83 влит в `main` `30912e9` 2026-12-30T12:49:07Z, PR #87 влит в `main` `de467186` 2026-12-30T13:31:22Z; отдельные acceptance-числа PR #81/PR #83 не заявляются. Утверждения о вызовах живых провайдеров и model-quality PR #83 не делаются: регрессии используют локальные fake-модели; реальная сеть/провайдеры/ключи не задействовались.
- Публикация — **не выполнялась**; отдельное решение владельца и в `done` не входит.
- Исторический счётчик r25/r28: каждый из коммитов `893da42`, `2549f0f`, `f350794`, `494be52`, `5d31c67` фактически менял 6 файлов; `docs/README.md` не менялся с PR #87 (`de467186`). Заявленные «7 owned-путей включая `docs/README.md`» — граница владения, а не фактический diff; исправлено в r31.

## Известные расхождения документации вне owned-зоны (не исправлялись)

1. **`harness-app/README.md`:** устаревшие утверждения о React-студии «для Tauri v2 и Electron» и о релизной сборке «Tauri DEB, AppImage с системным WebKitGTK и отдельный Electron DEB». Фактически Tauri/Rust Desktop удалён в `0.1.4.0.7`; `.github/workflows/release-desktop.yml` собирает Electron `.deb` (`x64`/`arm64`) и создаёт Draft Release, без AppImage и Tauri DEB. Не редактировалось (вне ownership).
2. **`harness-app/packaging/Sqwidix.appdata.xml`:** последняя запись `<release version="0.1.11" date="2026-12-14"/>`; более поздние внутренние версии (`0.1.12+`, `0.1.5x`) не отражены. Не редактировалось (вне ownership).
3. **`README.md`:** раздел Desktop говорит, что workflow собирает `.deb` для amd64/arm64 и прикладывает их к релизу `v<версия>`, и предлагает `sudo apt install ./Sqwidix-Electron-<версия>-linux-amd64.deb`. Фактический workflow создаёт **Draft** (`gh release create --draft`), использует архитектурные суффиксы матрицы `x64`/`arm64` (`Sqwidix-Electron-$version-linux-$SQWIDIX_ARCH.deb`) и внутреннюю версию пакета (`0.1.52` — целевая), а не тег; упоминания Draft и суффикса `x64` в README отсутствуют. Не редактировалось (вне ownership).
4. **`docs/sqwidix-v0.1.5.1/{PLAN,WORK,ACCEPTANCE-EVIDENCE}.md`:** PLAN/WORK (D1) упоминают аннотированный тег `v0.1.5.1` и проверку Draft Release, но `ACCEPTANCE-EVIDENCE.md` фиксирует только гейт `e6f3361`/run `50647869763` 5/5 и не содержит независимой проверки вложений Draft (`isDraft`, число вложений, `sha256sum --check --strict`, `cosign verify-blob`). Не редактировалось (вне ownership).

## Границы и инварианты

- A20: бюджеты — только время и шаги; токены/USD не являются жёстким лимитом; `max_tokens` к провайдеру не отправляется; конфиг с `max_output_tokens`/`provider_max_output_tokens` теперь отклоняется.
- Лицензии: `harness/` и `harness-remote/` — MIT, `harness-app/` — AGPL-3.0-or-later (без изменений); новых зависимостей нет.
- Секреты не логируются, не печатаются и не попадают в git/документы; реальные провайдеры/ключи/`~` в проверках не использовались.
- Изменены только owned-файлы r31 (`CHANGELOG.md`, `docs/sqwidix-v0.1.5.2/{PLAN,WORK,ACCEPTANCE-EVIDENCE,USER-GUIDE}.md`, новый `docs/sqwidix-v0.1.5.2/decisions.json`, `docs/PLAN-QUEUE.md`, `docs/README.md`, узкое расширение `scripts/check-release`); исторические счётчики r25/r28 исправлены отдельной строкой выше; `git stash` не использовался; ветка не переключалась; тег/Draft/публикация/merge/push в `main`/force-push не выполнялись (push только собственной non-default ветки `impl/d1-refinement-0152-r31` по указанию координатора).
