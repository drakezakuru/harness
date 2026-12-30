# Sqwidix v0.1.5.2 — доказательства приёмки (`ACCEPTANCE-EVIDENCE.md`)

**Статус:** release candidate, `in_progress` (pre-tag).
**Целевая внутренняя версия:** `0.1.52` (тег `v0.1.5.2` ↔ `0.1.52`); version-литералы в этой ветке ещё `0.1.51` — бамп выполняет отдельная зона Writer A.
**Фактическая база:** `main` `3ced760266c303d13b6b1a01fd475c02ead1d984` (tree `d0895eb8a363a8c46fc4013cc282d9c9c74c8331`, parent `a060533b5816f71b34b505f79454aa3b1733dc77`; PR #80 влит 2026-12-30 11:42:19Z). Относительно `v0.1.5.1` — 91 коммит / 244 файла.
**Ветка/workspace:** `impl/release-docs-0152-r21` / `/home/ubuntu/worktrees/nextgen-release-docs-r21` (база `3ced760`, чистый старт).

## Что проверяется в этом контуре

- Документы и индексы (`CHANGELOG.md`, `docs/sqwidix-v0.1.5.2/*`, `docs/README.md`, `docs/PLAN-QUEUE.md`, `docs/harness/РАСШИРЕНИЯ.md`, `docs/NEXTGEN-PROVIDER-COMPOSITION.md`) соответствуют фактическому `main` `3ced760` и требованиям `./scripts/check-docs` / `./scripts/check-docs --release-docs v0.1.5.2` (проверка использует имя каталога тега `sqwidix-v0.1.5.2`, а не внутреннюю версию `0.1.52`).
- Строка `nextgen` в `docs/harness/РАСШИРЕНИЯ.md` соответствует фактическим командам CLI и не ломает контрактный тест `harness/tests/test_phase_m_extensions.py`.
- Нет выдуманных чисел, run id, тегов или Draft-проверок: всё, что не выполнялось, помечено как pending.

## Локальные проверки в этом worktree

Все команды ниже запускались из корня `/home/ubuntu/worktrees/nextgen-release-docs-r21` (ветка `impl/release-docs-0152-r21`, база `3ced760`) после внесения правок в owned-документы; числа и выводы не заимствованы из других прогонов.

| Проверка | Команда | Фактический результат |
|---|---|---|
| Базовая проверка документов до правок | `./scripts/check-docs` | `rc=0`; entry markdown 4/4 без ошибок и все существующие версии без ошибок |
| Базовая release-docs до создания каталога | `./scripts/check-docs --release-docs v0.1.5.2` | `rc=1`; ожидаемо: `FAIL: docs/sqwidix-v0.1.5.2: release documentation directory missing` |
| Документы после правок | `./scripts/check-docs` | `rc=0`; 34 строки `OK` (entry docs + все версии), включая `docs/sqwidix-v0.1.5.2`: 4 markdown-файла, `0 errors` |
| Release-docs после создания каталога | `./scripts/check-docs --release-docs v0.1.5.2` | `rc=0`; `OK: checked 4 markdown files ... docs/sqwidix-v0.1.5.2; 0 errors.` и `OK: release docs present for v0.1.5.2 (ACCEPTANCE-EVIDENCE.md, USER-GUIDE.md).` |
| Точечный контракт `РАСШИРЕНИЯ.md` | `PYTHONPATH=harness/src /home/ubuntu/sqwidix/.venv/bin/python -m pytest -q harness/tests/test_phase_m_extensions.py` | `4 passed in 0.43s`, `rc=0` (финальный прогон после всех правок) |
| Whitespace новой/изменённой разницы | `git diff --check` | `rc=0`, вывод пуст (проверено также с `git add -N` для четырёх новых markdown-файлов) |
| Guard: секреты | `python3 scripts/secret_scan.py` | `rc=0`; `{"attested_findings": 179, "scanned_files": 5266, "status": "passed", "unapproved_findings": 0}` |
| Guard: legacy-идентификаторы | `python3 scripts/rename_guard.py` | `rc=0`; `Legacy identity inventory: 445 files, no unreviewed identifiers.` |
| Guard: secret paths | `python3 scripts/gen_secret_paths.py --check` | `rc=0`; вывод пуст |
| Guard: неподключённые модули | `python3 scripts/unwired_guard.py` | `rc=0`; `unwired-guard: OK: 274 modules, 249 reachable from 16 entry points, 25 allowlisted, 0 errors.` |

## Что остаётся pending (не заявляется как выполненное)

- Финальный полный гейт на смерженном кандидате (`acceptance.yml` 5/5, `nightly.yml`, полный сьют, Desktop-проверки) — **не выполнялся** этим писателем и не подтверждён; run id и числа появятся только из машинных источников после фактического прогона.
- `scripts/check-release` в базе `3ced760` отсутствует; проверка консистентности статусов Guard Writer B — вне этого worktree; `docs/README.md`/`docs/PLAN-QUEUE.md` приведены к контракту (`0.1.5.2` `in_progress`/`0.1.52`, `0.1.5.0`/`0.1.5.1` `done`/`0.1.50`/`0.1.51`, `0.1.4.5` `done`).
- Аннотированный тег `v0.1.5.2`, Draft Release (workflow `release-desktop.yml`), независимая проверка вложений (`isDraft`, число вложений, `sha256sum --check --strict`, `cosign verify-blob`, совпадение документов с тегом) — **не выполнялись и не подтверждены**.
- Публикация — **не выполнялась**; отдельное решение владельца и в `done` не входит.
- Бамп version-литералов `0.1.51` → `0.1.52` — отдельная зона Writer A (в этой ветке version-файлы не редактировались).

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
