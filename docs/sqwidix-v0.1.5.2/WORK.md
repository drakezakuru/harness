# Sqwidix v0.1.5.2 — журнал работ (`WORK.md`)

**Ветка:** `impl/release-docs-0152-r21e` (свежий изолированный docs-worktree `nextgen-release-docs-r21e`; база `30912e9`, коммит поверх `30912e9`; owned-документы перенесены из docs-коммита `989377f` ветки r21d)
**Фактическая база:** `main` `30912e9e2d208962f308011ba27a7cbdecae4cfb` (tree `fe9cf2afb1a15a396b778158c27ebb51351aefdb`, parent `57711da7e369da1a56368437aa8b1bea6997238f`; PR #83 влит 2026-12-30 12:49:07Z; PR #81 влит 2026-12-30 12:34:16Z). Относительно `v0.1.5.1` — 93 коммита / 248 файлов (102734 вставки, 1769 удалений).
**Версия:** целевая `0.1.52` (тег `v0.1.5.2` ↔ `0.1.52`). В фактическом `main` `30912e9` пять version-литералов ещё `0.1.51` и `scripts/check-release` отсутствует; в текущем составном кандидате (после отдельной commit-зоны Writer A на базе `30912e9`) пять литералов станут `0.1.52` и `scripts/check-release` появится. Исторические docs-коммиты `989377f` (ветка r21d на базе `57711da`, 92 коммита / 246 файлов) и `92cbae9` (ветка r21 на базе `3ced760`) фиксировали литералы `0.1.51` без `scripts/check-release`.
**Статус:** release candidate, `in_progress` (pre-tag; финальный гейт/тег/Draft pending).
**План:** [PLAN.md](./PLAN.md)

## Статус работ

- [x] Сверка фактической базы `30912e9`: `git rev-list --count v0.1.5.1..HEAD` = 93; `git diff --shortstat v0.1.5.1 HEAD` = 248 файлов, 102734 вставки / 1769 удалений; PR #83 (`30912e9`, влит 2026-12-30 12:49:07Z), PR #81 (`57711da`, влит 2026-12-30 12:34:16Z), PR #80 (`3ced760`) и предыдущие merge-коммиты #76–#79 подтверждены в `git log`.
- [x] `CHANGELOG.md`: верхняя секция `## v0.1.5.2` (внутр. `0.1.52`) выше `## v0.1.5.1` с фактическими изменениями, включая PR #81 (Desktop header Share) и PR #83 (timeout off/None), breaking-заметкой A20, ограничениями и upgrade notes; `Draft`/тег/публикация не заявляются.
- [x] Созданы `docs/sqwidix-v0.1.5.2/{PLAN,WORK,ACCEPTANCE-EVIDENCE,USER-GUIDE}.md`.
- [x] `docs/README.md`: строка `0.1.5.2` (`in_progress`, `0.1.52`), добавлены отсутствовавшие строки `0.1.5.0`/`0.1.5.1` (`done`, `0.1.50`/`0.1.51`) и `0.1.4.6`–`0.1.4.9` (`done`), `0.1.4.5` исправлена `waiting` → `done`; отображение тегов и запись о fixture CLI уточнены.
- [x] `docs/PLAN-QUEUE.md`: добавлена строка `0.1.5.2` (`in_progress`, план `docs/sqwidix-v0.1.5.2/PLAN.md`, внутр. `0.1.52`) и запись текущего состояния от 2026-12-30 с честным pending-статусом гейта/тега/Draft; исторические записи не переписывались.
- [x] `docs/harness/РАСШИРЕНИЯ.md`: строка `nextgen` приведена к фактической поверхности `start`/`status`/`stop`/`run-once`/`investigate-once`/`conformance-once` (fixture-only, без провайдеров/сервисов).
- [x] `docs/NEXTGEN-PROVIDER-COMPOSITION.md`: добавлена историческая пометка о начальной offline-фазе и актуальной поверхности/лимитах `sqwidix.nextgen_provider_cli`; существующие факты сохранены.
- [x] Локальные docs-проверки, guards и точечный контрактный тест выполнены в worktree; фактические команды и результаты — в [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md).
- [x] Правка после ревью PR82 (P2-1/P3): разделены историческая docs-база (`3ced760`, `0.1.51`, без `check-release`) и составной кандидат (пять литералов `0.1.52`, `scripts/check-release` присутствует/проходит); исправлены synopsis `nextgen_provider_cli` (подготовительные команды без `--composition`/`--harness-config`), mapping тегов `v0.1.5.N` ↔ `0.1.(50+N)` и абсолютные writer-пути.
- [x] Историческая правка r21d (снимок на базе `main` `57711da`, замещён r21e): owned-документы перенесены из `92cbae9` и исправлены под базу `57711da` (92 коммита / 246 файлов, 102279 вставок / 1763 удаления на момент записи); PR #81 (header Share transcript UI fix) добавлен в CHANGELOG (Desktop), PLAN, PLAN-QUEUE и USER-GUIDE; исторические снимки r21 (`3ced760`, `0.1.51`, счётчики 5266 и др., PR82 `3edf66c` / PR84 `156ee9d`) помечены историческими; статусы оставались `in_progress`.
- [x] Правка r21e на фактическом `main` `30912e9`: owned-документы перенесены из `989377f` и обновлены под базу `30912e9` (tree `fe9cf2af`, parent `57711da`; 93 коммита / 248 файлов, 102734 вставки / 1769 удалений; PR #83 влит 2026-12-30T12:49:07Z, PR #81 влит 12:34:16Z); PR #83 (timeout `off`/null без `TypeError` в `ResilientModel`, sidecar btw timeout `None`/`min(12, timeout)`, регрессии `test_timeout_disabled_and_sidecar.py`) добавлен в CHANGELOG, PLAN, USER-GUIDE, ACCEPTANCE-EVIDENCE и PLAN-QUEUE; PR #81 оставлен; исторические снимки (`57711da` 92/246 в r21d, `3ced760` r21, PR82 `3edf66c` / PR84 `156ee9d` / PR85 `b531619`) явно помечены историческими/замещёнными; статусы остаются `in_progress`.
- [ ] Финальный полный гейт/CI (`acceptance.yml`, `nightly.yml`, сьют, Desktop) на смерженном кандидате — **pending**, не выполнялся этим писателем.
- [ ] Аннотированный тег `v0.1.5.2` и Draft Release с независимой проверкой вложений — **pending**, не выполнялись и не подтверждены.
- [ ] Публикация — **не выполнялась**; отдельное решение владельца, в `done` не входит.

## Изменённые owned-файлы

- `CHANGELOG.md`
- `docs/sqwidix-v0.1.5.2/PLAN.md`
- `docs/sqwidix-v0.1.5.2/WORK.md`
- `docs/sqwidix-v0.1.5.2/ACCEPTANCE-EVIDENCE.md`
- `docs/sqwidix-v0.1.5.2/USER-GUIDE.md`
- `docs/PLAN-QUEUE.md`
- `docs/README.md`
- `docs/harness/РАСШИРЕНИЯ.md`
- `docs/NEXTGEN-PROVIDER-COMPOSITION.md`

Другие файлы этим docs-писателем не изменялись. Version-файлы, `scripts/check-release`, `.github/workflows/*`, тесты, `harness-app/**`, `README.md`, `harness-app/README.md`, `harness-app/packaging/Sqwidix.appdata.xml`, `scripts/unwired-allowlist.json` вне ownership; в составном кандидате version-литералы `0.1.52` и `scripts/check-release` приходят из отдельных зон.

## Известные расхождения документации вне owned-зоны (не исправлялись)

1. **`harness-app/README.md`:** устаревшие утверждения о React-студии «для Tauri v2 и Electron» и о релизной сборке «Tauri DEB, AppImage с системным WebKitGTK и отдельный Electron DEB». Фактически Tauri/Rust Desktop удалён в `0.1.4.0.7`; `.github/workflows/release-desktop.yml` собирает Electron `.deb` (`x64`/`arm64`) и создаёт Draft Release, без AppImage и Tauri DEB. Не редактировалось (вне ownership).
2. **`harness-app/packaging/Sqwidix.appdata.xml`:** последняя запись `<release version="0.1.11" date="2026-12-14"/>`; более поздние внутренние версии (`0.1.12+`, `0.1.5x`) не отражены. Не редактировалось (вне ownership).
3. **`README.md`:** раздел Desktop говорит, что workflow собирает `.deb` для amd64/arm64 и прикладывает их к релизу `v<версия>`, и предлагает `sudo apt install ./Sqwidix-Electron-<версия>-linux-amd64.deb`. Фактический workflow создаёт **Draft** (`gh release create --draft`), использует архитектурные суффиксы матрицы `x64`/`arm64` (`Sqwidix-Electron-$version-linux-$SQWIDIX_ARCH.deb`) и внутреннюю версию пакета (`0.1.52` — целевая), а не тег; упоминания Draft и суффикса `x64` в README отсутствуют. Не редактировалось (вне ownership).
4. **`docs/sqwidix-v0.1.5.1/{PLAN,WORK,ACCEPTANCE-EVIDENCE}.md`:** PLAN/WORK (D1) упоминают аннотированный тег `v0.1.5.1` и проверку Draft Release, но `ACCEPTANCE-EVIDENCE.md` фиксирует только гейт `e6f3361`/run `50647869763` 5/5 и не содержит независимой проверки вложений Draft (`isDraft`, число вложений, `sha256sum --check --strict`, `cosign verify-blob`). Не редактировалось (вне ownership); факт зафиксирован здесь и в ACCEPTANCE-EVIDENCE.

## Зависимости и решения вне зоны

- **Историческая docs-зона (ветка r21):** изолированный docs-worktree на базе `3ced760` (docs-коммиты `53cd9d3` → `2409e82` → `92cbae9`) не содержал bump-литералов (`0.1.51`) и `scripts/check-release`; локальные docs-проверки и guards того снимка (счётчики 5266 и др.) сохранены в [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md) как исторический снимок.
- **Фактический `main` `30912e9`:** пять version-литералов (`harness/pyproject.toml`, `harness/src/harness/__init__.py`, `harness-remote/pyproject.toml`, `harness-remote/src/harness_remote/__init__.py`, `harness-app/package.json`) равны `0.1.51`, `scripts/check-release` отсутствует; эти файлы не редактировались данным docs-писателем, локальные проверки r21e относятся к этому снимку. Исторический docs-снимок r21d (`989377f`, база `57711da`, 92 коммита / 246 файлов) сохранён только как исторический.
- **Текущий составной релиз-кандидат:** собирается на базе `main` `30912e9` с отдельной commit-зоной Writer A, которая выставит пять version-литералов `0.1.52` и добавит `scripts/check-release`; статусы в `docs/README.md` и `docs/PLAN-QUEUE.md` приведены к контракту: `0.1.5.2` — `in_progress`, `0.1.52`; `0.1.5.0`/`0.1.5.1` — `done`, `0.1.50`/`0.1.51`; `0.1.4.5` — `done`. Текущий финальный head и его CI этим писателем не заявляются; PR82 (`3edf66c`) / PR84 (`156ee9d`) на базе `3ced760` и промежуточный PR85 (`b531619`, merge на базе `57711da` с docs-коммитом `989377f`) — исторические снимки ревью, закрытые/замещённые (PR85 замещён r21e).
- **PR #81 (header Share/transcript, `57711da`):** подтверждён влитым в `main` `57711da` 2026-12-30T12:34:16Z (3 файла: `ConversationPane.tsx`, `transcriptExport.tsx`, новый `harness-app/tests/ui/header-share-transcript.test.tsx`). Финальный гейт/CI, аннотированный тег `v0.1.5.2`, Draft Release и публикация остаются pending; run id и числа CI не заявляются.
- **PR #83 (timeout off/None, `30912e9`):** подтверждён влитым в `main` `30912e9` 2026-12-30T12:49:07Z (3 файла: `harness/src/harness/model.py`, `harness-remote/src/harness_remote/sidecar.py`, новый `harness/tests/test_timeout_disabled_and_sidecar.py`). `[model].timeout = "off"`/null (`None`) больше не падает с `TypeError` в `ResilientModel` (`wait_end=None`; повторы ограничены `max_retries`/breaker/конечным remaining/deadline); sidecar btw timeout сохраняет `None`, конечный — `min(12, timeout)`; регрессии на локальных fake-моделях, без вызовов провайдеров/сети; model-quality живых провайдеров не заявляется. Финальный гейт/CI, тег, Draft и публикация остаются pending; run id и числа CI не заявляются.
