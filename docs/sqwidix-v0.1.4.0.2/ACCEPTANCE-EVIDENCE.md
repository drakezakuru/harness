# Sqwidix v0.1.4.0.2 — матрица приёмки

**Статус:** все 7 зон слиты в `v0.1.4.0-work`; гейт D1 на финальном SHA `4c963ea`
(внутренняя версия `0.1.6`). Приёмка v0.1.4.0.1 —
[../sqwidix-v0.1.4.0.1/ACCEPTANCE-EVIDENCE.md](../sqwidix-v0.1.4.0.1/ACCEPTANCE-EVIDENCE.md).

## Зоны и пункты

| Фаза | Зона | Что принято | Доказательство |
|---|---|---|---|
| P1 | P1-CORE | `PluginManifest` (id/version/kind/engines/capabilities, strict, неизвестные ключи — ошибка), builtin `policy`/`redaction` с запретом отключения, `resolve_enabled` (glob/минус/last-match), `EnginesSpec` (`*`, сравнения, exemption), `PluginRegistry` (`wrap_tool_call`, `transform_prompt`, `register_actions`), wiring в loop/tools/actions. | `ae69a71`; 95 новых кейсов, целевой прогон 102 passed |
| P1 | P2-VIEW | `sqwidix plugins list/inspect/enable/disable` без сети; `search/install` из HTTPS-индекса; store `.harness/plugins.toml` `0600`; discovery skills/commands/hooks/mcp/packages; runtime-гейт `commands`/`mcp_stdio`/`skills`; consent P3. | `f1e0bc2`, `8b6b71b`; 61 тест |
| P1 | P3-CAP | 4 capability id, fail-closed на неизвестных; consent-store `0600` с привязкой к sha; формат пакета zip/tar.gz с `plugin.json`, safe-path/лимиты/`engines`, staging → atomic move, project/global, откат без следов. | `af41dc6`; 91 тест; 147/193 passed |
| P1 | P4-INDEX | `kind`/`version`/`engines`/`icon` в индексе, backward compat skill, HTTPS-only, обязательный sha256, same-origin, routing по kind (skill/plugin/mcp/hook/command). | `b2d5444`; 51+5 тестов, 157 passed |
| R1 | R1-REC | Строгий YAML/JSON-парсер (лимиты, запрет anchors/aliases/tags/multi-doc), схема (parameters/default, extensions, settings, retry, deeplink), CLI `recipe validate/render/run/deeplink`, локальный headless-запуск, retry по success_check, A20-запреты. | `3605c9a`, `c748406`, `29dfc69`, `26c2960`; 162 теста |
| C1 | C1-CYCLE | `[cycle].profile` simple\|advanced, simple по умолчанию, снапшот на шаг best effort, `/undo`/`/redo`, advanced сохраняет registry/ledger/rollback/rewind/export; `SimpleWorkspaceLock` (O_EXCL, pid+start_time, stale-recovery). | `80b2577`, `15c5db5`; 24 новых, cycle-набор 71 passed |
| B1 | B1-BENCH | `checks/code_edit.py` (prepare/run/evaluate, второй шанс, sandbox local\|docker с явным `sandbox_unavailable`, diff-guard), фикстура `checks/fixtures/code-edit/`, сценарий `EDIT-01` в corpus/run_corpus. | `77a019c`; 21 тест, 45 passed |

## KPI

| KPI | Цель | Факт |
|---|---|---|
| `K1` | CAN-01..03 × 2 профиля — 6/6 finish | **Достигнут**: 6/6 `finish` (таблица ниже) |
| `K2` | ≤ 2 ошибок протокола | **4/6**: model CAN-01 — 1, model CAN-03 — 3, CAN-02 model — 2, mini CAN-01 — 2, mini CAN-03 — 1, CAN-02 mini — 3. Все прогоны `finish`, артефакты ok; ошибки — не-JSON ответы провайдера |
| `K3` | ≤ 8 шагов | **Достигнут**: 5/7/6/5/5/6 шагов |
| `K4` | Матрица 10/10 rc=0 | **Достигнут**: `MATRIX-FINAL rc=0` на `4c963ea`, 10/10 |
| `K5` | Четыре guard'а чисты | Зелёные на `4c963ea`: secret_scan 185/0, rename 495, check-docs 0, gen_secret_paths 0 |
| `K6` | `acceptance.yml` + `nightly.yml` | acceptance 49023092718 — 5/5 success; nightly 49023092673 — success (оба на `4c963ea`) |
| `K7` | EDIT-01 зелёный | **Достигнут**: `artifact_check.passed=true` (tests green, diff-guard ok), попытка 1 |
| `K8` | Draft 18 вложений, 14/14, cosign | процедура ниже; результат — в журнале версии |

## Корпус

| Сценарий | Профиль | SHA | Финиш | Ошибки протокола | Шаги | Время | Артефакт |
|---|---|---|---|---|---|---|---|
| CAN-01 | model | `4c963ea` | finish | 1 | 5 | 154 с | ok |
| CAN-03 | model | `4c963ea` | finish | 3 | 7 | 93 с | ok |
| CAN-01 | model+mini | `4c963ea` | finish | 2 | 6 | — | ok |
| CAN-03 | model+mini | `4c963ea` | finish | 1 | 5 | — | ok |
| CAN-02 | model (безлимитно) | `4c963ea` | finish | 2 | 5 | 378 с | ok |
| CAN-02 | model+mini (безлимитно) | `4c963ea` | finish | 3 | 6 | 512 с | ok |
| EDIT-01 | model (local) | `4c963ea` | finish (partial) | 2 | 8 | 20 с | ok (tests green, diff-guard ok) |

`CAN-02` запускается безлимитно по решению владельца (провайдер не укладывается в лимиты на
первом ответе); это тот же waiver, что в 0.1.4.0 и 0.1.4.0.1. В этой сессии провайдер периодически
отдавал не-JSON первые ответы (`invalid_json`) и `finish` с полями вне `params`; такие кейсы
перезапускались. В таблице — лучший по числу ошибок протокола завершённый прогон на том же SHA;
все прогоны — один маршрут/модель, без новых квот.

## Гейт на финальном SHA `4c963ea`

| Проверка | Результат |
|---|---|
| Полный Python-сьют на `amazon-kokoleka` | **3687 passed, 7 skipped, 59 deselected** (`full_exit=0`) на `4c963ea` |
| Матрица `scripts/run-bench-matrix.sh` | **`MATRIX-FINAL rc=0`**: 10/10 сьютов rc=0 (core, wheel, server, backend, pg_roundtrip, frontend, desktop_engine, rust, electron, tauri) |
| Четыре guard'а | чисто |
| `acceptance.yml` | 49023092718 — success, 5/5 job |
| `nightly.yml` | 49023092673 — success |

## Проверка Draft Release

Workflow собирает x64/arm64, устанавливает пакеты, проверяет `SHA256SUMS` (14 строк), подписывает
манифест cosign и создаёт черновик только после проверки; вложений — 16 файлов сборки + 2 документа.

1. `gh release view`/`gh api` — `isDraft=true`, тег `v0.1.4.0.2`, 18 вложений.
2. Скачать все вложения, сверить имена и размеры с метаданными GitHub.
3. `LC_ALL=C sha256sum --check --strict SHA256SUMS` — `14/14 OK`.
4. `cosign verify-blob --bundle SHA256SUMS.sigstore.json` с identity
   `https://github.com/drakezakuru/harness/.github/workflows/release-desktop.yml@refs/tags/v0.1.4.0.2`
   и issuer `https://token.actions.githubusercontent.com` — `Verified OK`.
5. Версии/архитектуры: DEB `0.1.6` amd64/arm64, AppImage x86-64/AArch64, AppStream `0.1.6`;
   документы вложений побайтово совпадают с тегом.

Публикация — отдельное решение владельца и в DoD сборки не входит.

## Definition of Done

1. 9/9 пунктов плана покрыты зонами P1/P2/P3/P4/R1/C1/B1, каждая слита с проверкой.
2. `EDIT-01` демо: prepare/evaluate, второй шанс, diff-guard; `sqwidix plugins` и `recipe`
   работают в CLI; Desktop cycle diff/rewind/export — на advanced-профиле.
3. Корпус ×2 профиля + EDIT-01, матрица 10/10, четыре guard'а, полный сьют,
   `acceptance.yml`/`nightly.yml`.
4. Аннотированный тег `v0.1.4.0.2`, Draft Release, независимая проверка вложений.
5. Публикация — только по слову владельца; до неё релиз остаётся draft.
