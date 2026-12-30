# Sqwidix v0.1.5.2 — журнал работ (`WORK.md`)

**Ветка:** `impl/release-docs-0152-r21` (worktree `/home/ubuntu/worktrees/nextgen-release-docs-r21`)
**Фактическая база:** `main` `3ced760266c303d13b6b1a01fd475c02ead1d984` (tree `d0895eb8a363a8c46fc4013cc282d9c9c74c8331`, parent `a060533b5816f71b34b505f79454aa3b1733dc77`; PR #80 влит 2026-12-30 11:42:19Z)
**Целевая внутренняя версия:** `0.1.52` (тег `v0.1.5.2` ↔ `0.1.52`); в этой ветке version-литералы ещё `0.1.51` — бамп делает отдельная зона Writer A.
**Статус:** release candidate, `in_progress` (pre-tag).
**План:** [PLAN.md](./PLAN.md)

## Статус работ

- [x] Сверка фактической базы `3ced760`: `git rev-list --count v0.1.5.1..HEAD` = 91; `git diff --stat v0.1.5.1..HEAD` = 244 файла; PR #80 (`3ced760`) и предыдущие merge-коммиты #76–#79 подтверждены в `git log`.
- [x] `CHANGELOG.md`: добавлена верхняя секция `## v0.1.5.2` (внутр. `0.1.52`) выше `## v0.1.5.1` с фактическими изменениями, breaking-заметкой A20, ограничениями и upgrade notes; `Draft`/тег/публикация не заявляются.
- [x] Созданы `docs/sqwidix-v0.1.5.2/{PLAN,WORK,ACCEPTANCE-EVIDENCE,USER-GUIDE}.md`.
- [x] `docs/README.md`: строка `0.1.5.2` (`in_progress`, `0.1.52`), добавлены отсутствовавшие строки `0.1.5.0`/`0.1.5.1` (`done`, `0.1.50`/`0.1.51`) и `0.1.4.6`–`0.1.4.9` (`done`), `0.1.4.5` исправлена `waiting` → `done`; отображение тегов и запись о fixture CLI уточнены.
- [x] `docs/PLAN-QUEUE.md`: добавлена строка `0.1.5.2` (`in_progress`, план `docs/sqwidix-v0.1.5.2/PLAN.md`, внутр. `0.1.52`) и запись текущего состояния от 2026-12-30 с честным pending-статусом гейта/тега/Draft; исторические записи не переписывались.
- [x] `docs/harness/РАСШИРЕНИЯ.md`: строка `nextgen` приведена к фактической поверхности `start`/`status`/`stop`/`run-once`/`investigate-once`/`conformance-once` (fixture-only, без провайдеров/сервисов).
- [x] `docs/NEXTGEN-PROVIDER-COMPOSITION.md`: добавлена историческая пометка о начальной offline-фазе и актуальной поверхности/лимитах `sqwidix.nextgen_provider_cli`; существующие факты сохранены.
- [x] Локальные docs-проверки, guards и точечный контрактный тест выполнены в worktree; фактические команды и результаты — в [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md).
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

Другие файлы не изменялись. Version-файлы, `scripts/check-release`, `.github/workflows/*`, тесты, `harness-app/**`, `README.md`, `harness-app/README.md`, `harness-app/packaging/Sqwidix.appdata.xml`, `scripts/unwired-allowlist.json` вне ownership.

## Известные расхождения документации вне owned-зоны (не исправлялись)

1. **`harness-app/README.md`:** устаревшие утверждения о React-студии «для Tauri v2 и Electron» и о релизной сборке «Tauri DEB, AppImage с системным WebKitGTK и отдельный Electron DEB». Фактически Tauri/Rust Desktop удалён в `0.1.4.0.7`; `.github/workflows/release-desktop.yml` собирает Electron `.deb` (`x64`/`arm64`) и создаёт Draft Release, без AppImage и Tauri DEB. Не редактировалось (вне ownership).
2. **`harness-app/packaging/Sqwidix.appdata.xml`:** последняя запись `<release version="0.1.11" date="2026-12-14"/>`; более поздние внутренние версии (`0.1.12+`, `0.1.5x`) не отражены. Не редактировалось (вне ownership).
3. **`README.md`:** раздел Desktop говорит, что workflow собирает `.deb` для amd64/arm64 и прикладывает их к релизу `v<версия>`, и предлагает `sudo apt install ./Sqwidix-Electron-<версия>-linux-amd64.deb`. Фактический workflow создаёт **Draft** (`gh release create --draft`), использует архитектурные суффиксы матрицы `x64`/`arm64` (`Sqwidix-Electron-$version-linux-$SQWIDIX_ARCH.deb`) и внутреннюю версию пакета (`0.1.52` — целевая), а не тег; упоминания Draft и суффикса `x64` в README отсутствуют. Не редактировалось (вне ownership).
4. **`docs/sqwidix-v0.1.5.1/{PLAN,WORK,ACCEPTANCE-EVIDENCE}.md`:** PLAN/WORK (D1) упоминают аннотированный тег `v0.1.5.1` и проверку Draft Release, но `ACCEPTANCE-EVIDENCE.md` фиксирует только гейт `e6f3361`/run `50647869763` 5/5 и не содержит независимой проверки вложений Draft (`isDraft`, число вложений, `sha256sum --check --strict`, `cosign verify-blob`). Не редактировалось (вне ownership); факт зафиксирован здесь и в ACCEPTANCE-EVIDENCE.

## Зависимости и решения вне зоны

- Бамп версии `0.1.51` → `0.1.52` в `harness/pyproject.toml`, `harness/src/harness/__init__.py`, `harness-remote/pyproject.toml`, `harness-remote/src/harness_remote/__init__.py`, `harness-app/package.json` и связанные version-файлы выполняет отдельная зона Writer A; в этой ветке они не редактировались.
- `scripts/check-release` в базе `3ced760` отсутствует; контракт статусов Guard Writer B проверяется вне этого worktree. Строки `docs/README.md` и `docs/PLAN-QUEUE.md` приведены к требуемому контракту: `0.1.5.2` — `in_progress`, `0.1.52`; `0.1.5.0`/`0.1.5.1` — `done`, `0.1.50`/`0.1.51`; `0.1.4.5` — `done`.
- `r20` (header Share/transcript) не заявляется как влитый в `main`/включённый в эти документы; упоминание отсутствует до подтверждённого merge координатором/Root.
