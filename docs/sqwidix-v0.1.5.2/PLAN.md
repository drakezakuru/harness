# Sqwidix v0.1.5.2 — план релиза-кандидата (`PLAN.md`)

**Статус:** release candidate, `in_progress` (pre-tag).
**Внутренняя версия (целевая):** `0.1.52`; отображение тега: `v0.1.5.2` ↔ `0.1.52`.
**Фактическая база:** публичный `main` `3ced760266c303d13b6b1a01fd475c02ead1d984` (tree `d0895eb8a363a8c46fc4013cc282d9c9c74c8331`, parent `a060533b5816f71b34b505f79454aa3b1733dc77`); PR #80 влит 2026-12-30 11:42:19Z. Относительно тега `v0.1.5.1` (`75db3fa`) — 91 коммит и 244 изменённых файла.
**Ветка документации:** `impl/release-docs-0152-r21` в изолированном docs-worktree `nextgen-release-docs-r21` (база `3ced760`; базовый docs-коммит `53cd9d3`, эта правка — поверх него).

> [!IMPORTANT]
> Это документы и данные **release candidate** для последующего гейта. Финальный полный гейт, CI `Sqwidix Acceptance Gate`/nightly, аннотированный тег `v0.1.5.2`, Draft Release и независимая проверка вложений ещё **не выполнены и не подтверждены**. Публикация не выполнялась.
>
> **Составной кандидат vs историческая docs-база:** в составном релиз-кандидате PR82 (проверенный head `3edf66c` до этой docs-правки) пять version-литералов (`harness/pyproject.toml`, `harness/src/harness/__init__.py`, `harness-remote/pyproject.toml`, `harness-remote/src/harness_remote/__init__.py`, `harness-app/package.json`) уже равны `0.1.52`, `scripts/check-release` присутствует и проходит локальную проверку контракта релиза, статусы — `in_progress`. Историческая запись изолированной docs-зоны на базе `3ced760` (docs-коммит `53cd9d3`) фиксировала `0.1.51` в version-файлах и отсутствие `scripts/check-release`; эта правка меняет только owned-документы.

## 1. Главный фокус

1. Зафиксировать фактически влитые в `main` изменения после `v0.1.5.1` без выдуманных чисел, run id, тегов и обещаний будущего гейта.
2. Дать честные release-candidate документы для `0.1.5.2`: `CHANGELOG.md`, `PLAN.md`, `WORK.md`, `ACCEPTANCE-EVIDENCE.md`, `USER-GUIDE.md`.
3. Синхронизировать индексы и NextGen-документацию в пределах owned-путей: `docs/README.md`, `docs/PLAN-QUEUE.md`, `docs/harness/РАСШИРЕНИЯ.md`, `docs/NEXTGEN-PROVIDER-COMPOSITION.md`.

## 2. Фактическая область изменений 0.1.5.2 (влито в `3ced760`)

- **NextGen experimental offline/fixture CLIs (только CLI/API):** `sqwidix nextgen` ([nextgen_supervisor.py](../../harness/src/harness/nextgen_supervisor.py)) с командами `start`/`status`/`stop`/`run-once`/`investigate-once`/`conformance-once`; модульные CLI [nextgen_provider_cli.py](../../harness/src/harness/nextgen_provider_cli.py) (`prepare-once`, `validate`, `run-offline`, `inspect-once`, `stop`, `status`, `prepare-live-once`, `integrate-once`) и [nextgen_curated_memory_cli.py](../../harness/src/harness/nextgen_curated_memory_cli.py) (`status`, `put`, `forget`, `recall`). Подробности и границы — в [NEXTGEN-PROVIDER-COMPOSITION.md](../NEXTGEN-PROVIDER-COMPOSITION.md) и [NEXTGEN-OPERATOR-MEMORY.md](../NEXTGEN-OPERATOR-MEMORY.md).
- **Offline-валидаторы `nextgensqx/`:** [nextgensqx/tools/check_intake.py](../../nextgensqx/tools/check_intake.py) (декларации требуют четырёх trusted source-аргументов либо `--self-test`), bounded observation-модуль [nextgensqx/tools/verification_port.py](../../nextgensqx/tools/verification_port.py), [nextgensqx/post_phase4/check_intent.py](../../nextgensqx/post_phase4/check_intent.py) (`--self-test`), JSON-схемы и примеры. Registry/claims остаются provisional (Phase 0); принятый supervisor, production deployment или прохождение fixtures не заявляются.
- **Сессии, экспорт и приватность:** новый `sessions export --summary` ([session_summary.py](../../harness/src/harness/session_summary.py)), общий [session_export_guard.py](../../harness/src/harness/session_export_guard.py), безопасные чтения журналов/checkpoint/rewind-history, containment путей сессий, отказ file-rollback без `write_seq`-мэппинга, hardlink skip и глубина hardening 5; PR #80 (`3ced760`) и ранее влитые #76–#79.
- **A20 — breaking-ужесточение конфигурации:** [config.py](../../harness/src/harness/config.py) отклоняет `max_output_tokens` и `provider_max_output_tokens` в `[model]`, вложенных маршрутах и `[profiles.<name>]` с `ConfigError` и указанием A20.
- **Устойчивость и исправления:** дети (owner-bound schema-2 рецепты/pending bindings, strict worktree isolation, spawn rollback), approvals (schema 2, policy lineage/generation, legacy schema 1 только аудит), delivery ledger fail-closed ACK, CLI/TUI/web/server/MCP/ACP/skills/SSE/PostgreSQL lock ordering, Desktop Electron-only исправления (FullAccessModal keyboard modal, focus ring, pending plans, drafts, preset import trust/focus, composer receipts, outcome notice, truthful permission attribution).

## 3. Обязательные инварианты и границы

- **A20:** бюджеты — только `seconds` и `steps`/`cycles`; токены не являются лимитом; `max_tokens` провайдеру не отправляется.
- **Лицензии:** `harness/` и `harness-remote/` — MIT; `harness-app/` — AGPL-3.0-or-later (без изменений); новый код и заимствования — только MIT/Apache-2.0/BSD.
- **Ядро на stdlib:** `harness/pyproject.toml` остаётся с `dependencies = []`; новых зависимостей нет.
- **Безопасность:** секреты не попадают в git, логи, промпты, JSONL или renderer; тесты и проверки — без реальных провайдеров, ключей и реального `~`.
- **Опасные действия запрещены:** этот контур не создаёт тег, Draft, публикацию, деплой, PR/merge в `main`, force-push, не вызывает провайдеров и не устанавливает пакеты.
- **Границы файлов:** изменяются только owned-пути: `CHANGELOG.md`, `docs/sqwidix-v0.1.5.2/{PLAN,WORK,ACCEPTANCE-EVIDENCE,USER-GUIDE}.md`, `docs/PLAN-QUEUE.md`, `docs/README.md`, `docs/harness/РАСШИРЕНИЯ.md`, `docs/NEXTGEN-PROVIDER-COMPOSITION.md`. Version-файлы, `scripts/check-release`, workflows, тесты, `harness-app` docs/source и прочие файлы этим docs-писателем не редактируются; в составном кандидате version-литералы `0.1.52` и `scripts/check-release` приходят из отдельных зон.
- **Новые skill-файлы/AGENTS.md** не добавляются и не меняются.

## 4. Проверочный чек-лист

Локальные проверки в этом worktree (фактические команды и результаты — в [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md)):

- [x] `./scripts/check-docs` — ожидается 0 ошибок, включая авто-обнаруженный `docs/sqwidix-v0.1.5.2` (4 markdown-файла).
- [x] `./scripts/check-docs --release-docs v0.1.5.2` — ожидается OK для `ACCEPTANCE-EVIDENCE.md` и `USER-GUIDE.md`; проверка использует имя каталога `sqwidix-v0.1.5.2`, а не внутреннюю версию.
- [x] `git diff --check` — без whitespace-ошибок.
- [x] Пять guards из корня worktree: `./scripts/check-docs`, `python3 scripts/secret_scan.py`, `python3 scripts/rename_guard.py`, `python3 scripts/gen_secret_paths.py --check`, `python3 scripts/unwired_guard.py`.
- [x] Точечный контрактный тест `harness/tests/test_phase_m_extensions.py` после правки строки `nextgen` в `РАСШИРЕНИЯ.md` (через venv Python).

Составной кандидат (вне изолированного docs-worktree; этим docs-писателем не редактировалось):

- [x] Пять version-литералов в составном кандидате уже `0.1.52` (в исторической docs-базе `3ced760` было `0.1.51`).
- [x] `scripts/check-release` присутствует в составном кандидате и проходит локальную проверку контракта релиза (`v0.1.5.2` ↔ `0.1.52`, статусы `in_progress`); в базе `3ced760` скрипта не было.

Ожидает выполнения вне этой ветки/писателя (не заявляется как выполненное):

- [ ] Финальный полный гейт на смерженном кандидате: сьют, `acceptance.yml` 5/5, `nightly.yml`, guards, Desktop-проверки (числа и run id — только из машинных источников после фактического прогона).
- [ ] Аннотированный тег `v0.1.5.2`, сборка Draft Release workflow `release-desktop.yml`, независимая проверка вложений (`isDraft`, число вложений, `sha256sum --check --strict`, `cosign verify-blob`, совпадение вложенных документов с тегом).
- [ ] Решение владельца о публикации (в `done` не входит; не запрашивается этим документом).

## 5. Честные ограничения

- `sqwidix nextgen` — детерминированный fixture-only CLI; не модель, не unattended production supervisor, не постоянный сервис; `--root` в CLI отклоняется (нужен prebound adapter).
- `nextgen_provider_cli` — CLI/API-only; offline-режим — literal loopback fixtures; `run-once` требует явный одноразовый owner ACK (`--live-ack`), проверяемый до разрешения секретов; `run-once --pair-reviews` отклоняется; offline-композиция на `run-once` отклоняется; живые провайдеры, model-quality и production activation не заявляются.
- `nextgen_curated_memory_cli` — offline operator CLI на явно заданных trusted roots/scope; не автоматическая память проекта, не provider/model tool и не новая core-команда.
- `nextgensqx/` — Phase 0 intake/registry с provisional claims; self-test/валидатор не означает прохождения supervisor fixtures или принятия фаз.
- Старые child/approval stores (schema 1) fail-closed: unowned legacy child recipes и непустые legacy pending queues отклоняются; legacy saved approvals не дают разрешений и требуют нового явного жеста.
- `sessions export --summary` — только локальные сессии (в профиле `[server]` нужен `--offline`); сводка не является контекстом модели, разрешением или доказательством приёмки.
- Draft Release не опубликован; финальный гейт/тег/Draft pending.
- Известные расхождения документации вне owned-зоны перечислены в [WORK.md](./WORK.md) и [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md) и не исправлялись.
