# Sqwidix v0.1.5.2 — журнал работ (`WORK.md`)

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
> **Post-verification receipt (`2026-12-30`):** PR #92 (`6c63e0c5`) и PR #93 (`1559f3cd`) слиты в `main`; `Sqwidix Acceptance Gate` run `52803218813` **5/5 success**; тег `v0.1.5.2` пересоздан (`6527047345e7e1805165d8871a37a92b2b767709` → `1559f3cd19383664be5c77a75b87b775ba67e730`), сборка `release-desktop.yml` run `52809274621` **4/4 success**, Draft `504335047` независимо проверен (8/8 ассетов, `sha256sum --strict` 4/4 OK, `cosign` v2.6.1 `Verified OK`, `v0.1.5.1` rejected, `cmp` docs OK, 0 битых `/tmp/sqwidix-engine` shebang'ов, нативные `arm64` `sqwidix`/`harness` `0.1.52` OK) и опубликован (`2026-12-30T18:22:20Z`). Текст ниже сохраняется как датированный pre-tag snapshot.

**Статус документа:** датированный неизменяемый **pre-tag snapshot** (`as of 2026-12-30`, коммит `5d31c67d1f299c1684bb2cdc231a5b1197ee6cdd` до создания тега/Draft); не текущий статус тега, Draft, вложений или приёмки. Старый тег `v0.1.5.2` (объект `9cc2936563418e0e6355d4010519aee7fc5ea731` на `main` `5d31c67`) и старый Draft `504125623` — историческая запись, не verified/accepted и не удаляются. Замена тега/Draft — **planned/conditional** после исправленного `main` (включая отдельный не влитый wrapper fix PR #92), нового полного гейта и действия владельца; на момент записи новая замена не создана и не проверена, `post_verification_receipt.state = not-yet-recorded`, публикация не выполнялась.
**Ветка/workspace:** `impl/d1-refinement-0152-r31` в изолированном worktree `nextgen-d1-refinement-writer` (база `5d31c67`; owned-документы + узкое расширение `scripts/check-release`; без изменений кода продукта).
**Фактическая база:** `main` `5d31c67d1f299c1684bb2cdc231a5b1197ee6cdd` (tree `63fa4ac363ba02f6a1951ec347122b52c046f299`, parent `de467186cfc2e2a330db970cdff3a04d756d656b`, commit date `2026-12-30T15:50:40+01:00`; PR #89 — r28 docs truth update; фактически изменено 6 файлов, `docs/README.md` не менялся с PR #87). Относительно `v0.1.5.1` — 95 коммитов / 262 файла (105042 вставки, 1779 удалений). В `5d31c67` все пять version-манифестов = `0.1.52`, `scripts/check-release` присутствует (dir-fd/O_NOFOLLOW, лимит 1 MiB, `re.MULTILINE`). Исторические снимки: `de467186` (PR #87, 94 коммита / 262 файла, 104967+/1776−), `30912e9` (93/248, литералы `0.1.51`, без `scripts/check-release`) — сохранены только как исторические. **В actual `main` `5d31c67` отсутствует wrapper fix (отдельный PR #92, не влит); замену тега/Draft нельзя выполнять из одного `5d31c67`.**
**Версия:** целевая `0.1.52` (тег `v0.1.5.2` ↔ `0.1.52`); исторические docs-коммиты `989377f` (ветка r21d на базе `57711da`, 92 коммита / 246 файлов) и `92cbae9` (ветка r21 на базе `3ced760`) фиксировали литералы `0.1.51` без `scripts/check-release`.
**Решение владельца:** ответ `97b87135-17f4-4d00-8193-1f04588ceca0` (2026-12-30) выбрал вариант A — пересоздать тег и Draft `v0.1.5.2` после исправлений и нового полного гейта; `main` не переписывать; публикация не разрешена ([decisions.json](./decisions.json)).
**План:** [PLAN.md](./PLAN.md)
## Статус работ

- [x] Сверка фактической базы `de467186` (pre-tag r25): `git rev-list --count v0.1.5.1..HEAD` = 94; `git diff --shortstat v0.1.5.1 HEAD` = 262 файла, 104967 вставок / 1776 удалений; PR #87 (`de467186`, влит 2026-12-30 13:31:22Z), PR #83 (`30912e9`, влит 12:49:07Z), PR #81 (`57711da`, влит 12:34:16Z), PR #80 (`3ced760`) и предыдущие merge-коммиты #76–#79 подтверждены в `git log`; все пять version-манифестов = `0.1.52`, `scripts/check-release` присутствует (964 строки; dir-fd/O_NOFOLLOW, лимит 1 MiB, `re.MULTILINE`).
- [x] Исторический снимок r21e (база `30912e9`, замещён `de467186`): `git rev-list --count v0.1.5.1..HEAD` = 93; `git diff --shortstat v0.1.5.1 HEAD` = 248 файлов, 102734 вставки / 1769 удалений; литералы `0.1.51`, без `scripts/check-release` — только исторический.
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
- [x] Pre-tag D1 правка r25 на фактическом `main` `de467186`: фактически изменено 6 файлов (`CHANGELOG.md`, `docs/PLAN-QUEUE.md`, `docs/sqwidix-v0.1.5.2/{PLAN,WORK,ACCEPTANCE-EVIDENCE,USER-GUIDE}.md`); заявленная граница «7 owned-путей включая `docs/README.md`» была неточным счётчиком — `docs/README.md` не менялся с PR #87 `de467186` (исправлено в r31). Актуализированы данные под `de467186` (PR #87, 94/262, литералы `0.1.52`, `scripts/check-release` 964 строки); устаревшие утверждения о `30912e9`/`0.1.51`/отсутствии guard помечены историческими/замещёнными; статусы `0.1.5.2` — `in_progress` (в `docs/PLAN-QUEUE.md` и `docs/README.md`); записаны только наблюдаемые на момент r25 CI-факты (`Sqwidix Acceptance Gate` run `52760368189`: тогда status `in_progress`, 4/5 jobs success, `core-and-wheels` в работе — позже, r28: completed success, 5/5 jobs success; `Sqwidix opt-in live acceptance` run `52760368081`: completed success только потому, что `live` skipped); r24 read-only аудит — audit context (ожидаемые 8 Draft-вложений, контракт проверки), без заявления артефактов; guard проверяет только локальные метаданные; push только собственной non-default ветки `impl/d1-docs-0152-r25`; тег/Draft/публикация/merge/main push не выполнялись.
- [x] Уточнение r25 (отдельный follow-up docs-коммит поверх `893da42`, без amend): `nightly.yml` — это `Sqwidix opt-in live acceptance` (push `main`/`v*-work`/schedule/workflow_dispatch; job `live` skipped на push (условие `live`: non-push && `SQWIDIX_ENABLE_LIVE=1` && `scenario != 'http-502'`; repo variable `SQWIDIX_ENABLE_LIVE=1`, то есть skip именно из-за push-события); job `http-502` — один offline HTTP 502 тест); run `52760368081` на `de467186` — `http-502` success, `live` skipped; это НЕ полный nightly full-suite, отдельного broad nightly full-test-suite workflow нет (только `acceptance.yml`, `nightly.yml`, `release-desktop.yml`), полный nightly full-suite не реализован/отсутствует; формулировки в owned-путях исправлены; статусы `in_progress`/`0.1.52` сохранены.
- [x] r28 (docs-only follow-up поверх `2549f0fb`, без amend): наблюдаемый `Sqwidix Acceptance Gate` run `52760368189` на `main` `de467186` (push, head `de467186`, event push) — **completed success, 5/5 jobs success** (`docs-and-guards` 13:32:19Z, `desktop-native` 13:33:37Z, `server-and-pg` 13:36:36Z, `desktop-renderer` 13:37:06Z, `core-and-wheels` 14:00:49Z); это гейт на `main` `de467186`, не на смерженном D1-head этой docs-ветки (гейт D1-head остаётся pending/не заявляется); `Sqwidix opt-in live acceptance` (`nightly.yml`) run `52760368081` на `de467186` (push): `http-502` success, `live` skipped (push event; `live` запускается только на non-push при `SQWIDIX_ENABLE_LIVE=1` и `scenario != 'http-502'`), не полный nightly full-suite; статусы `0.1.5.2` — `in_progress`/`0.1.52`; тег `v0.1.5.2`, Draft Release, вложения и публикация не заявляются.
- [x] Правка r31 (2026-12-30, pre-tag snapshot на базе фактического `main` `5d31c67d1f299c1684bb2cdc231a5b1197ee6cdd`): owned-документы переведены на датированную неизменяемую pre-tag snapshot семантику; владельческое решение A (`97b87135-17f4-4d00-8193-1f04588ceca0`) записано в [decisions.json](./decisions.json) и PLAN; `USER-GUIDE.md` сделан evergreen (установка Linux x64/arm64 `.deb`, проверка `sha256sum`/`cosign`, provenance/release discovery) без волатильной фазы/run id/OID тега; PLAN/WORK/ACCEPTANCE разделяют исторические доказательства (`de467186`/`5d31c67`, run `52760368189`, run `52760368081`, старые тег `9cc29365...`/Draft `504125623`) и будущие planned/conditional действия; исправлен исторический счётчик r25/r28 (6 фактически изменённых файлов, `docs/README.md` не менялся с #87); `scripts/check-release` узко расширен проверкой stale-фраз current USER-GUIDE и структурированного snapshot-vs-receipt маркера при его наличии; guard проверяет только локальные метаданные; тег/Draft/публикация/merge/main push не выполнялись. Фактические локальные прогоны r31 — в [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md).
- [ ] **Будущие действия (planned/conditional, не выполнены и не заявляются):** включить исправленный код (включая отдельный wrapper fix PR #92) в `main` без переписывания истории и получить новый полный гейт (`acceptance.yml` 5/5, сьют, Desktop, guards; run id/числа — только из машинных источников после фактического прогона). Наблюдаемый `Sqwidix Acceptance Gate` run `52760368189` на историческом `main` `de467186` — completed success, 5/5 jobs success; это не новый гейт. В actual `main` `5d31c67` wrapper fix отсутствует.
- [ ] **Будущая замена (planned/conditional, не создана и не подтверждена):** по явному действию владельца пересоздать аннотированный тег `v0.1.5.2` на исправленном `main` (старый объект `9cc2936563418e0e6355d4010519aee7fc5ea731` — историческая запись), собрать Draft Release workflow `release-desktop.yml` и независимо проверить вложения (`isDraft`, 8 Draft-вложений: 6 файлов `dist-release` — 2 `.deb`, 2 `.spdx.json`, `SHA256SUMS` 4 строки, `SHA256SUMS.sigstore.json`; плюс `ACCEPTANCE-EVIDENCE.md` и `USER-GUIDE.md`; `sha256sum --check --strict` 4/4, `cosign verify-blob`, docs побайтово с тегом). До этого `post_verification_receipt.state = not-yet-recorded`; старый Draft `504125623` — историческая запись, не verified/accepted.
- [ ] **Post-verification receipt (not-yet-recorded):** после фактической замены записать отдельным явно помеченным обновлением в `main` точные tag OID, target commit, workflow run id, `isDraft`, число вложений, `sha256sum`, `cosign`, `cmp` документов. Сейчас не записан и не заявляется.
- [ ] Публикация — **не выполнялась**; отдельное решение владельца, в `done` не входит.

## Изменённые owned-файлы (r31)

- `CHANGELOG.md`
- `docs/sqwidix-v0.1.5.2/PLAN.md`
- `docs/sqwidix-v0.1.5.2/WORK.md`
- `docs/sqwidix-v0.1.5.2/ACCEPTANCE-EVIDENCE.md`
- `docs/sqwidix-v0.1.5.2/USER-GUIDE.md`
- `docs/sqwidix-v0.1.5.2/decisions.json` (новый)
- `docs/PLAN-QUEUE.md`
- `docs/README.md` (статус строки `0.1.5.2` синхронизирован с `PLAN-QUEUE`, `0.1.52`; это отдельный r31-файл, а не изменение r25/r28)
- `scripts/check-release` (узкое расширение: current USER-GUIDE stale claims + opt-in structured release-doc state marker; существующие hardened dir-fd/O_NOFOLLOW/лимит/re.MULTILINE/поведение сохранены)

Другие файлы этим docs-писателем не изменялись. Version-файлы, `scripts/freeze-engine.py`, `.github/workflows/*`, `tests/test_check_release.py`, `harness-app/**`, `README.md`, `harness-app/README.md`, `harness-app/packaging/Sqwidix.appdata.xml`, `scripts/unwired-allowlist.json` и файлы посторонних зон вне ownership. Исторический счётчик: r25/r28 фактически меняли 6 файлов (`docs/README.md` не менялся с #87).

## Известные расхождения документации вне owned-зоны (не исправлялись)

1. **`harness-app/README.md`:** устаревшие утверждения о React-студии «для Tauri v2 и Electron» и о релизной сборке «Tauri DEB, AppImage с системным WebKitGTK и отдельный Electron DEB». Фактически Tauri/Rust Desktop удалён в `0.1.4.0.7`; `.github/workflows/release-desktop.yml` собирает Electron `.deb` (`x64`/`arm64`) и создаёт Draft Release, без AppImage и Tauri DEB. Не редактировалось (вне ownership).
2. **`harness-app/packaging/Sqwidix.appdata.xml`:** последняя запись `<release version="0.1.11" date="2026-12-14"/>`; более поздние внутренние версии (`0.1.12+`, `0.1.5x`) не отражены. Не редактировалось (вне ownership).
3. **`README.md`:** раздел Desktop говорит, что workflow собирает `.deb` для amd64/arm64 и прикладывает их к релизу `v<версия>`, и предлагает `sudo apt install ./Sqwidix-Electron-<версия>-linux-amd64.deb`. Фактический workflow создаёт **Draft** (`gh release create --draft`), использует архитектурные суффиксы матрицы `x64`/`arm64` (`Sqwidix-Electron-$version-linux-$SQWIDIX_ARCH.deb`) и внутреннюю версию пакета (`0.1.52` — целевая), а не тег; упоминания Draft и суффикса `x64` в README отсутствуют. Не редактировалось (вне ownership).
4. **`docs/sqwidix-v0.1.5.1/{PLAN,WORK,ACCEPTANCE-EVIDENCE}.md`:** PLAN/WORK (D1) упоминают аннотированный тег `v0.1.5.1` и проверку Draft Release, но `ACCEPTANCE-EVIDENCE.md` фиксирует только гейт `e6f3361`/run `50647869763` 5/5 и не содержит независимой проверки вложений Draft (`isDraft`, число вложений, `sha256sum --check --strict`, `cosign verify-blob`). Не редактировалось (вне ownership); факт зафиксирован здесь и в ACCEPTANCE-EVIDENCE.

## Зависимости и решения вне зоны

- **Историческая docs-зона (ветка r21):** изолированный docs-worktree на базе `3ced760` (docs-коммиты `53cd9d3` → `2409e82` → `92cbae9`) не содержал bump-литералов (`0.1.51`) и `scripts/check-release`; локальные docs-проверки и guards того снимка (счётчики 5266 и др.) сохранены в [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md) как исторический снимок.
- **Исторический `main` `de467186` (PR #87):** пять version-литералов (`harness/pyproject.toml`, `harness/src/harness/__init__.py`, `harness-remote/pyproject.toml`, `harness-remote/src/harness_remote/__init__.py`, `harness-app/package.json`) равны `0.1.52`, `scripts/check-release` присутствует (964 строки; dir-fd/O_NOFOLLOW, лимит 1 MiB, `re.MULTILINE`); эти файлы не редактировались данным docs-писателем (они из PR #87). Исторический `main` `30912e9` (0.1.51, без guard) и docs-снимок r21d (`989377f`, база `57711da`, 92 коммита / 246 файлов) сохранены только как исторические.
- **Фактическая база snapshot r31 — `main` `5d31c67` (PR #89 поверх `de467186`):** пять version-литералов равны `0.1.52`, `scripts/check-release` присутствует и узко расширен в r31 (dir-fd/O_NOFOLLOW, лимит 1 MiB, `re.MULTILINE`); статусы `docs/README.md`/`docs/PLAN-QUEUE.md` — `0.1.5.2` `in_progress`/`0.1.52` (не `done`; `0.1.5.0`/`0.1.5.1` `done`, `0.1.4.5` `done`). PR #89 фактически изменил 6 файлов; `docs/README.md` не менялся с PR #87. **В actual `main` `5d31c67` нет wrapper fix (PR #92 не влит).** Исторические CI-факты на `de467186`: `Sqwidix Acceptance Gate` run `52760368189` — **completed success, 5/5 jobs success** (`docs-and-guards` 13:32:19Z, `desktop-native` 13:33:37Z, `server-and-pg` 13:36:36Z, `desktop-renderer` 13:37:06Z, `core-and-wheels` 14:00:49Z; head `de467186`, event push), гейт на `main` `de467186`, не на исправленном main и не на D1-head; `nightly.yml` run `52760368081` — `http-502` success, `live` skipped (push event), не полный nightly full-suite. Старый тег `9cc29365...` на `5d31c67` и Draft `504125623` — историческая запись, не verified/accepted; новая замена тега/Draft — planned/conditional, не создана и не проверена. PR82 (`3edf66c`) / PR84 (`156ee9d`) и PR85 (`b531619`) — исторические снимки ревью, закрытые/замещённые.
- **PR #81 (header Share/transcript, `57711da`):** подтверждён влитым в `main` `57711da` 2026-12-30T12:34:16Z (3 файла: `ConversationPane.tsx`, `transcriptExport.tsx`, новый `harness-app/tests/ui/header-share-transcript.test.tsx`). Отдельные acceptance-числа PR #81 не заявляются; исторические run id main `de467186` — в [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md); новая замена тега/Draft и публикация не заявляются.
- **PR #83 (timeout off/None, `30912e9`):** подтверждён влитым в `main` `30912e9` 2026-12-30T12:49:07Z (3 файла: `harness/src/harness/model.py`, `harness-remote/src/harness_remote/sidecar.py`, новый `harness/tests/test_timeout_disabled_and_sidecar.py`). `[model].timeout = "off"`/null (`None`) больше не падает с `TypeError` в `ResilientModel` (`wait_end=None`; повторы ограничены `max_retries`/breaker/конечным remaining/deadline); sidecar btw timeout сохраняет `None`, конечный — `min(12, timeout)`; регрессии на локальных fake-моделях, без вызовов провайдеров/сети; model-quality живых провайдеров не заявляется. Новая замена тега/Draft и публикация не заявляются; исторические run id main `de467186` — в [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md).
