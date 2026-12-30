# Sqwidix v0.1.5.2 — доказательства приёмки (`ACCEPTANCE-EVIDENCE.md`)

**Статус:** release candidate, `in_progress` (pre-tag).
**Целевая внутренняя версия:** `0.1.52` (тег `v0.1.5.2` ↔ `0.1.52`). В составном релиз-кандидате PR82 (проверенный head `3edf66c` до этой docs-правки) пять version-литералов уже `0.1.52` и `scripts/check-release` присутствует/проходит; в исторической docs-базе `3ced760` (docs-коммит `53cd9d3`) литералы были `0.1.51`, а guard отсутствовал.
**Фактическая база:** `main` `3ced760266c303d13b6b1a01fd475c02ead1d984` (tree `d0895eb8a363a8c46fc4013cc282d9c9c74c8331`, parent `a060533b5816f71b34b505f79454aa3b1733dc77`; PR #80 влит 2026-12-30 11:42:19Z). Относительно `v0.1.5.1` — 91 коммит / 244 файла.
**Ветка/workspace:** `impl/release-docs-0152-r21` в изолированном docs-worktree `nextgen-release-docs-r21` (база `3ced760`, чистый старт).

## Что проверяется в этом контуре

- Документы и индексы (`CHANGELOG.md`, `docs/sqwidix-v0.1.5.2/*`, `docs/README.md`, `docs/PLAN-QUEUE.md`, `docs/harness/РАСШИРЕНИЯ.md`, `docs/NEXTGEN-PROVIDER-COMPOSITION.md`) соответствуют фактическому `main` `3ced760` и требованиям `./scripts/check-docs` / `./scripts/check-docs --release-docs v0.1.5.2` (проверка использует имя каталога тега `sqwidix-v0.1.5.2`, а не внутреннюю версию `0.1.52`).
- Строка `nextgen` в `docs/harness/РАСШИРЕНИЯ.md` соответствует фактическим командам CLI и не ломает контрактный тест `harness/tests/test_phase_m_extensions.py`.
- Нет выдуманных чисел, run id, тегов или Draft-проверок: всё, что не выполнялось, помечено как pending.

## Локальные проверки в изолированной docs-зоне (исторический снимок `3ced760`: `0.1.51`, без `scripts/check-release`)

Все команды ниже запускались из корня изолированного docs-worktree `nextgen-release-docs-r21` (ветка `impl/release-docs-0152-r21`, база `3ced760`; version-литералы `0.1.51`; `scripts/check-release` в этом снимке отсутствует) после внесения правок в owned-документы. Числа и выводы не заимствованы из других прогонов и относятся к этому снимку: в составном кандидате добавлены `scripts/check-release` и release-тесты, поэтому счётчики `secret_scan`/`rename_guard`/`unwired_guard` там будут отличаться от приведённых ниже.

| Проверка | Команда | Фактический результат |
|---|---|---|
| Базовая проверка документов до правок | `./scripts/check-docs` | `rc=0`; entry markdown 4/4 без ошибок и все существующие версии без ошибок |
| Базовая release-docs до создания каталога | `./scripts/check-docs --release-docs v0.1.5.2` | `rc=1`; ожидаемо: `FAIL: docs/sqwidix-v0.1.5.2: release documentation directory missing` |
| Документы после правок | `./scripts/check-docs` | `rc=0`; 34 строки `OK` (entry docs + все версии), включая `docs/sqwidix-v0.1.5.2`: 4 markdown-файла, `0 errors` |
| Release-docs после создания каталога | `./scripts/check-docs --release-docs v0.1.5.2` | `rc=0`; `OK: checked 4 markdown files ... docs/sqwidix-v0.1.5.2; 0 errors.` и `OK: release docs present for v0.1.5.2 (ACCEPTANCE-EVIDENCE.md, USER-GUIDE.md).` |
| Точечный контракт `РАСШИРЕНИЯ.md` | `PYTHONPATH=harness/src <venv>/bin/python -m pytest -q harness/tests/test_phase_m_extensions.py` (venv Python 3.12.3, pytest 9.2.0) | `4 passed in 2.09s`, `rc=0` (повторный прогон после поправки по ревью) |
| Whitespace новой/изменённой разницы | `git diff --check` | `rc=0`, вывод пуст (проверено также с `git add -N` для четырёх новых markdown-файлов) |
| Guard: секреты | `python3 scripts/secret_scan.py` | `rc=0`; `{"attested_findings": 179, "scanned_files": 5266, "status": "passed", "unapproved_findings": 0}` |
| Guard: legacy-идентификаторы | `python3 scripts/rename_guard.py` | `rc=0`; `Legacy identity inventory: 445 files, no unreviewed identifiers.` |
| Guard: secret paths | `python3 scripts/gen_secret_paths.py --check` | `rc=0`; вывод пуст |
| Guard: неподключённые модули | `python3 scripts/unwired_guard.py` | `rc=0`; `unwired-guard: OK: 274 modules, 249 reachable from 16 entry points, 25 allowlisted, 0 errors.` |

## Составной кандидат (PR82, проверенный head `3edf66c` до этой docs-правки)

- Пять version-литералов в `3edf66c` (read-only `git show`): `harness/pyproject.toml` — `version = "0.1.52"`; `harness/src/harness/__init__.py` — `__version__ = "0.1.52"`; `harness-remote/pyproject.toml` — `version = "0.1.52"`; `harness-remote/src/harness_remote/__init__.py` — `__version__ = "0.1.52"`; `harness-app/package.json` — `"version": "0.1.52"`.
- `scripts/check-release` присутствует в составном кандидате (в базе `3ced760` отсутствует) и проверен локально на временном fixture: `git archive 3edf66c` в `mktemp -d` + подстановка исправленных owned-документов (репозиторий не изменялся, временный каталог удалён). Default и `--tag v0.1.5.2` вернули `rc=0` с выводом: `OK: version manifests agree: 0.1.52 (target tag v0.1.5.2)`, `OK: CHANGELOG top heading v0.1.5.2 matches internal version 0.1.52`, `OK: release docs complete for v0.1.5.2: PLAN.md, WORK.md, ACCEPTANCE-EVIDENCE.md, USER-GUIDE.md`, `OK: PLAN-QUEUE row 0.1.5.2 status in_progress (prepared release)`, `OK: docs/README row 0.1.5.2 status in_progress, internal 0.1.52`, `OK: release contract verified for v0.1.5.2 (internal 0.1.52); local metadata only, no publication claim.` В том же временном fixture `./scripts/check-docs` вернул `rc=0`.
- Guard проверяет только локальные метаданные; тег `v0.1.5.2`, Draft Release, вложения, CI и публикация не проверялись и не выполнялись. После push этой docs-правки составной кандидат пересобирается и должен пройти guard/gate заново.

## Что остаётся pending (не заявляется как выполненное)

- Финальный полный гейт на смерженном кандидате (сьют, `scripts/check-release`, пять guards, `acceptance.yml` 5/5, `nightly.yml`, Desktop-проверки) — **не выполнялся** этим писателем и не подтверждён; run id и числа появятся только из машинных источников после фактического прогона.
- `scripts/check-release`: в исторической базе `3ced760` отсутствует; в составном кандидате PR82 (проверенный head `3edf66c` до этой docs-правки) присутствует и проходит локальную проверку контракта релиза; `docs/README.md`/`docs/PLAN-QUEUE.md` соответствуют контракту (`0.1.5.2` `in_progress`/`0.1.52`, `0.1.5.0`/`0.1.5.1` `done`/`0.1.50`/`0.1.51`, `0.1.4.5` `done`).
- Аннотированный тег `v0.1.5.2`, Draft Release (workflow `release-desktop.yml`), независимая проверка вложений (`isDraft`, число вложений, `sha256sum --check --strict`, `cosign verify-blob`, совпадение документов с тегом) — **не выполнялись и не подтверждены**.
- Публикация — **не выполнялась**; отдельное решение владельца и в `done` не входит.
- Пять version-литералов в составном кандидате уже `0.1.52` (bump выполнен отдельной зоной; этим docs-писателем version-файлы не редактировались); историческая docs-база `3ced760` фиксировала `0.1.51`.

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
