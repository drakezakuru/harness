# Sqwidix v0.1.5.2 — план релиза-кандидата (`PLAN.md`)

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
> **Post-verification receipt (`2026-12-30`, записано в `main` отдельным закрывающим коммитом поверх тега `v0.1.5.2`):** после слияния PR #92 (`6c63e0c5`) и PR #93 (`1559f3cd19383664be5c77a75b87b775ba67e730`) и прохождения полного `Sqwidix Acceptance Gate` run `52803218813` (**5/5 success**) выполнена замена по варианту A: аннотированный тег `v0.1.5.2` (OID `6527047345e7e1805165d8871a37a92b2b767709` → `1559f3cd19383664be5c77a75b87b775ba67e730`), сборка `release-desktop.yml` run `52809274621` (**4/4 success**), Draft Release `504335047` (`isDraft=true` на момент проверки) независимо проверен: 8/8 ассетов и дайджестов, `sha256sum -c --strict` 4/4 OK, `cosign verify-blob` (v2.6.1) `Verified OK` (негативный тест `v0.1.5.1` отклонён), `cmp` `ACCEPTANCE-EVIDENCE.md` и `USER-GUIDE.md` с `1559f3cd` OK, 0 битых `/tmp/sqwidix-engine` shebang'ов в обоих `.deb` (`arm64` / `x64`), нативный запуск `arm64` `sqwidix`/`harness` из пути с пробелом (`Sqwidix Electron`) вернул `sqwidix 0.1.52` (`rc=0`). После проверки релиз опубликован (`draft=false`, `published_at=2026-12-30T18:22:20Z`). Текст ниже сохраняется как датированный pre-tag snapshot.

**Статус документа:** датированный неизменяемый **pre-tag snapshot** (`as of 2026-12-30`, коммит `5d31c67d1f299c1684bb2cdc231a5b1197ee6cdd` до создания тега/Draft). Это не текущий статус тега, Draft, вложений или приёмки. Историческая запись: старый тег `v0.1.5.2` (объект `9cc2936563418e0e6355d4010519aee7fc5ea731` на `main` `5d31c67d1f299c1684bb2cdc231a5b1197ee6cdd`) и старый Draft `504125623` существуют как исторические артефакты; они не заявляются как verified/accepted и не удаляются. Замена тега и Draft — **planned/conditional**: только после исправленного `main` (включая отдельный wrapper fix (PR #92), которого ещё нет в actual `main` `5d31c67`), нового полного гейта и действия владельца; на момент записи новая замена не создана и не проверена. `post_verification_receipt.state = not-yet-recorded`; публикация не выполнялась.
**Внутренняя версия (целевая):** `0.1.52`; отображение тега: `v0.1.5.2` ↔ `0.1.52`.
**Фактическая база:** публичный `main` `5d31c67d1f299c1684bb2cdc231a5b1197ee6cdd` (tree `63fa4ac363ba02f6a1951ec347122b52c046f299`, parent `de467186cfc2e2a330db970cdff3a04d756d656b`, commit date `2026-12-30T15:50:40+01:00`; PR #89 — r28 docs truth update, фактически изменено 6 файлов, `docs/README.md` не менялся с PR #87). Относительно тега `v0.1.5.1` (`75db3fa`) — 95 коммитов и 262 изменённых файла (105042 вставки, 1779 удалений). В `5d31c67` все пять version-манифестов = `0.1.52`; `scripts/check-release` присутствует (dir-fd/O_NOFOLLOW, лимит 1 MiB, `re.MULTILINE`). Исторический снимок `main` `de467186` (PR #87; 94 коммита / 262 файла, 104967 вставок / 1776 удалений) и `30912e9` (93 коммита / 248 файлов, литералы `0.1.51`, без `scripts/check-release`) сохранены только как исторические. **В actual `main` `5d31c67` нет wrapper fix (отдельный PR #92, не влит): замену тега/Draft нельзя выполнять из одного `5d31c67`.**
**Ветка документации:** `impl/d1-refinement-0152-r31` в изолированном worktree `nextgen-d1-refinement-writer` (база `5d31c67`; правка owned-документов и узкого guard-контракта, без изменения кода продукта).

> [!IMPORTANT]
> **Решение владельца (ответ `97b87135-17f4-4d00-8193-1f04588ceca0`, 2026-12-30):** явно выбран **вариант A** — пересоздать тег `v0.1.5.2` и Draft `v0.1.5.2` после исправлений и нового полного гейта; `main` не переписывать. Текст и границы решения — в [decisions.json](./decisions.json). Публикация этим решением не разрешена и требует отдельного решения владельца.
>
> **Датированный pre-tag snapshot / исторические доказательства (как записано на момент снимка):** наблюдаемый `Sqwidix Acceptance Gate` run `52760368189` на `main` `de467186` (push, head `de467186`) — **completed success, 5/5 jobs success** (`docs-and-guards` 13:32:19Z, `desktop-native` 13:33:37Z, `server-and-pg` 13:36:36Z, `desktop-renderer` 13:37:06Z, `core-and-wheels` 14:00:49Z); это гейт на `main` `de467186`, а не на смерженном D1-head этой docs-ветки. `Sqwidix opt-in live acceptance` (`nightly.yml`) run `52760368081` на `de467186` completed success только потому, что job `live` — skipped (push event; `live` запускается только на non-push при `SQWIDIX_ENABLE_LIVE=1` и `scenario != 'http-502'`), `http-502` success; это не полный nightly full-suite (отдельного широкого nightly full-test-suite workflow нет). Read-only аудит r24 — audit context (ожидаемые 8 Draft-вложений: 6 файлов `dist-release` + `ACCEPTANCE-EVIDENCE.md` + `USER-GUIDE.md`; контракт проверки — `isDraft`, 8 вложений, `sha256sum --check --strict` 4/4, `cosign verify-blob`), артефакты не заявляются; старый тег и Draft — только историческая запись, не verified/accepted.
>
> **Будущие действия (не выполнены и не заявляются как выполненные):** новый тег `v0.1.5.2`, новый Draft Release, независимая проверка вложений и `post_verification_receipt` остаются planned/conditional до исправленного `main` (включая PR #92), нового полного гейта и действия владельца. На момент записи `post_verification_receipt.state = not-yet-recorded`; публикация не выполнялась. Точный post-verification receipt позже записывается только в `main` отдельным явно помеченным обновлением.

## 1. Главный фокус

1. Зафиксировать фактически влитые в `main` изменения после `v0.1.5.1` без выдуманных чисел, run id, тегов и обещаний будущего гейта.
2. Дать честные release-candidate документы для `0.1.5.2`: `CHANGELOG.md`, `PLAN.md`, `WORK.md`, `ACCEPTANCE-EVIDENCE.md`, `USER-GUIDE.md`.
3. Синхронизировать индексы и NextGen-документацию в пределах owned-путей: `docs/README.md`, `docs/PLAN-QUEUE.md`, `docs/harness/РАСШИРЕНИЯ.md`, `docs/NEXTGEN-PROVIDER-COMPOSITION.md`.

## 2. Фактическая область изменений 0.1.5.2 (влито в `main` `de467186`)

- **NextGen experimental offline/fixture CLIs (только CLI/API):** `sqwidix nextgen` ([nextgen_supervisor.py](../../harness/src/harness/nextgen_supervisor.py)) с командами `start`/`status`/`stop`/`run-once`/`investigate-once`/`conformance-once`; модульные CLI [nextgen_provider_cli.py](../../harness/src/harness/nextgen_provider_cli.py) (`prepare-once`, `validate`, `run-offline`, `inspect-once`, `stop`, `status`, `prepare-live-once`, `integrate-once`) и [nextgen_curated_memory_cli.py](../../harness/src/harness/nextgen_curated_memory_cli.py) (`status`, `put`, `forget`, `recall`). Подробности и границы — в [NEXTGEN-PROVIDER-COMPOSITION.md](../NEXTGEN-PROVIDER-COMPOSITION.md) и [NEXTGEN-OPERATOR-MEMORY.md](../NEXTGEN-OPERATOR-MEMORY.md).
- **Offline-валидаторы `nextgensqx/`:** [nextgensqx/tools/check_intake.py](../../nextgensqx/tools/check_intake.py) (декларации требуют четырёх trusted source-аргументов либо `--self-test`), bounded observation-модуль [nextgensqx/tools/verification_port.py](../../nextgensqx/tools/verification_port.py), [nextgensqx/post_phase4/check_intent.py](../../nextgensqx/post_phase4/check_intent.py) (`--self-test`), JSON-схемы и примеры. Registry/claims остаются provisional (Phase 0); принятый supervisor, production deployment или прохождение fixtures не заявляются.
- **Сессии, экспорт и приватность:** новый `sessions export --summary` ([session_summary.py](../../harness/src/harness/session_summary.py)), общий [session_export_guard.py](../../harness/src/harness/session_export_guard.py), безопасные чтения журналов/checkpoint/rewind-history, containment путей сессий, отказ file-rollback без `write_seq`-мэппинга, hardlink skip и глубина hardening 5; PR #80 (`3ced760`), PR #81 (`57711da`, 2026-12-30 12:34:16Z) и ранее влитые #76–#79.
- **A20 — breaking-ужесточение конфигурации:** [config.py](../../harness/src/harness/config.py) отклоняет `max_output_tokens` и `provider_max_output_tokens` в `[model]`, вложенных маршрутах и `[profiles.<name>]` с `ConfigError` и указанием A20.
- **Устойчивость и исправления:** дети (owner-bound schema-2 рецепты/pending bindings, strict worktree isolation, spawn rollback), approvals (schema 2, policy lineage/generation, legacy schema 1 только аудит), delivery ledger fail-closed ACK, CLI/TUI/web/server/MCP/ACP/skills/SSE/PostgreSQL lock ordering, Desktop Electron-only исправления (FullAccessModal keyboard modal, focus ring, pending plans, drafts, preset import trust/focus, composer receipts, outcome notice, truthful permission attribution).
- **Desktop header Share (PR #81, `57711da`):** меню Share в шапке чата сохраняет открытый диалог копирования переписки при выборе «Сохранить переписку (.txt)» (`TranscriptExport` остаётся смонтированным, пока открыт Share), закрывается по Escape или клику вне меню с возвратом фокуса на кнопку Share, а при переключении треда состояние Share и снимок переписки сбрасываются. Изменены 3 файла: `ConversationPane.tsx`, `transcriptExport.tsx`, новый `harness-app/tests/ui/header-share-transcript.test.tsx`; код и тесты PR #81 приняты, проверены ревью и влиты в `main`.

- **Модель/таймауты (PR #83, `30912e9`, влит 2026-12-30 12:49:07Z):** `[model].timeout = "off"`/null (`None`) больше не падает с `TypeError` в `ResilientModel` ([model.py](../../harness/src/harness/model.py)): отключённое окно ретраев обрабатывается как `wait_end=None` при сохранении границ `max_retries`, circuit breaker, конечного remaining и deadline; sidecar ([sidecar.py](../../harness-remote/src/harness_remote/sidecar.py)) сохраняет `None` для btw-таймаута при отключённом таймауте и по-прежнему ограничивает конечные значения как `min(12, timeout)`. Изменены 3 файла; регрессии — [test_timeout_disabled_and_sidecar.py](../../harness/tests/test_timeout_disabled_and_sidecar.py) на локальных fake-моделях, без вызовов провайдеров/сети; качество живых провайдеров не заявляется.

- **Релизный freeze (PR #87, `de467186`, влит 2026-12-30 13:31:22Z):** пять version-манифестов подняты до `0.1.52`; добавлены `scripts/check-release` (964 строки; dir-fd/O_NOFOLLOW, лимит 1 MiB, `re.MULTILINE`; локальная проверка контракта релиза без сети и без проверки тега/Draft/CI), тесты `tests/test_check_release.py` (819 строк) и `harness/tests/test_release_version_sync.py` (60 строк), вызов `./scripts/check-release` в `docs-and-guards` workflow `acceptance.yml`. Guard проверяет только локальные метаданные; тег, Draft, вложения и CI он не доказывает.

## 3. Обязательные инварианты и границы

- **A20:** бюджеты — только `seconds` и `steps`/`cycles`; токены не являются лимитом; `max_tokens` провайдеру не отправляется.
- **Лицензии:** `harness/` и `harness-remote/` — MIT; `harness-app/` — AGPL-3.0-or-later (без изменений); новый код и заимствования — только MIT/Apache-2.0/BSD.
- **Ядро на stdlib:** `harness/pyproject.toml` остаётся с `dependencies = []`; новых зависимостей нет.
- **Безопасность:** секреты не попадают в git, логи, промпты, JSONL или renderer; проверки — без реальных провайдеров, ключей и реального `~`.
- **Опасные действия запрещены:** этот контур не создаёт/не пересоздаёт тег, Draft, публикацию, деплой, PR/merge в `main`, force-push, не вызывает провайдеров и не устанавливает пакеты.
- **Границы файлов (r31):** изменяются только owned-документы (`CHANGELOG.md`, `docs/sqwidix-v0.1.5.2/{PLAN,WORK,ACCEPTANCE-EVIDENCE,USER-GUIDE}.md`, `docs/PLAN-QUEUE.md`, `docs/README.md`), новый `docs/sqwidix-v0.1.5.2/decisions.json` и узкое расширение `scripts/check-release`. Version-файлы, `scripts/freeze-engine.py`, workflows, тесты, `harness-app/**`, файлы других зон и release/tag/Draft не редактируются. `docs/harness/РАСШИРЕНИЯ.md` и `docs/NEXTGEN-PROVIDER-COMPOSITION.md` в этом проходе не редактируются.
- **Исторический счётчик r25/r28:** в r25 было заявлено «7 owned-путей включая `docs/README.md`», но фактические коммиты `893da42`, `2549f0f`, `f350794`, `494be52`, `5d31c67` меняли 6 файлов каждый; `docs/README.md` не менялся с PR #87 (`de467186`). Семь путей — заявленная граница владения, а не число изменённых файлов; исправлено здесь и в `WORK.md`/`ACCEPTANCE-EVIDENCE.md`.

## 4. Проверочный чек-лист

Датированный pre-tag snapshot (исторический контекст, не текущая проверка нового тега/Draft; фактические локальные прогоны r31 — в [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md)):

- [x] `./scripts/check-docs` — 0 ошибок, включая `docs/sqwidix-v0.1.5.2`.
- [x] `./scripts/check-docs --release-docs v0.1.5.2` — наличие `ACCEPTANCE-EVIDENCE.md` и `USER-GUIDE.md`.
- [x] `git diff --check` — без whitespace-ошибок.
- [x] Пять guards из корня worktree: `./scripts/check-docs`, `python3 scripts/secret_scan.py`, `python3 scripts/rename_guard.py`, `python3 scripts/gen_secret_paths.py --check`, `python3 scripts/unwired_guard.py`.

Будущие действия (planned/conditional; не заявляются выполненными):

- [ ] Включить исправленный код (включая отдельный wrapper fix PR #92) в `main` без переписывания истории; затем новый полный гейт на исправленном `main` (сьют, guards, `acceptance.yml` 5/5, Desktop-проверки; числа и run id — только из машинных источников после фактического прогона). Наблюдаемый гейт run `52760368189` относится к историческому `main` `de467186` и не является новым гейтом.
- [ ] По явному действию владельца пересоздать тег `v0.1.5.2` на исправленном `main` (старый объект `9cc2936563418e0e6355d4010519aee7fc5ea731` остаётся исторической записью), собрать Draft Release workflow `release-desktop.yml` и независимо проверить вложения (`isDraft`, число вложений, `sha256sum --check --strict`, `cosign verify-blob`, совпадение вложенных документов с тегом). Ожидаемые 8 Draft-вложений по историческому r24-контракту: 6 файлов `dist-release` (2 `.deb`, 2 `.spdx.json`, `SHA256SUMS` 4 строки, `SHA256SUMS.sigstore.json`) + `ACCEPTANCE-EVIDENCE.md` + `USER-GUIDE.md`.
- [ ] Записать post-verification receipt в `main` отдельным явно помеченным обновлением; до этого `post_verification_receipt.state = not-yet-recorded`, а новые тег/Draft не заявляются созданными или проверенными.
- [ ] Решение владельца о публикации (в `done` не входит; не запрашивается этим документом).

## 5. Честные ограничения

- `sqwidix nextgen` — детерминированный fixture-only CLI; не модель, не unattended production supervisor, не постоянный сервис; `--root` в CLI отклоняется (нужен prebound adapter).
- `nextgen_provider_cli` — CLI/API-only; offline-режим — literal loopback fixtures; `run-once` требует явный одноразовый owner ACK (`--live-ack`), проверяемый до разрешения секретов; `run-once --pair-reviews` отклоняется; offline-композиция на `run-once` отклоняется; живые провайдеры, model-quality и production activation не заявляются.
- `nextgen_curated_memory_cli` — offline operator CLI на явно заданных trusted roots/scope; не автоматическая память проекта, не provider/model tool и не новая core-команда.
- `nextgensqx/` — Phase 0 intake/registry с provisional claims; self-test/валидатор не означает прохождения supervisor fixtures или принятия фаз.
- Старые child/approval stores (schema 1) fail-closed: unowned legacy child recipes и непустые legacy pending queues отклоняются; legacy saved approvals не дают разрешений и требуют нового явного жеста.
- `sessions export --summary` — только локальные сессии (в профиле `[server]` нужен `--offline`); сводка не является контекстом модели, разрешением или доказательством приёмки.
- PR #83 устраняет падение `TypeError` при отключённом таймауте модели и сохраняет off-режим btw-таймаута sidecar; проверка — только локальные fake-модели/регрессии, живые провайдеры, model-quality и production-активация не заявляются.
- `scripts/check-release` проверяет только локальные метаданные и не доказывает удалённый тег, Draft, вложения, подписи или CI. Старые тег `9cc29365...` и Draft `504125623` — историческая запись (не verified/accepted); новый тег/Draft и post-verification receipt не созданы и не подтверждены на момент этого снимка. Публикация не выполнялась. В actual `main` `5d31c67` отсутствует wrapper fix (PR #92); новый тег нельзя резать только из `5d31c67`.
- Известные расхождения документации вне owned-зоны перечислены в [WORK.md](./WORK.md) и [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md) и не исправлялись.
