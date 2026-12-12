# Sqwidix v0.1.4.0.1 — матрица приёмки

**Статус:** все зоны фаз A1/B1/C1 слиты в `v0.1.4.0.1-work`; гейт D1 зелёный на финальном SHA
`26e58b6`; тег `v0.1.4.0.1` выставлен на docs-коммит с тем же кодом (разница — только этот
каталог). Внутренняя semver — `0.1.5` (Cargo принимает только три числовых компонента). Приёмка
v0.1.4.0 — [../sqwidix-v0.1.4.0/ACCEPTANCE-EVIDENCE.md](../sqwidix-v0.1.4.0/ACCEPTANCE-EVIDENCE.md).

## Зоны и пункты

| Фаза | Зона | Что принято | Доказательство |
|---|---|---|---|
| A1 | A1-Z1 | Единый движок прав: `[permissions]`, `.harness/policy.toml` (prefix/glob/линейный regex), path-glob, last-match-wins, `deny` до JEV, `advertised_actions()`. | `e6da3f8`; `test_permissions_policy.py` (53), независимо 136 passed |
| A1 | A1-Z2 | `once/always/reject`, project-store `.harness/approvals.json` `0600`, policy epoch, события прав в `session.jsonl`; `[approvals].saved/store`. | `19da14f`; 55 новых, целевой набор 154 passed |
| B1 | B1-P | `zone_plan` (union-find, пересечения до spawn, волны/батчи, брифы с sha256), `zone_merge` (ownership, merge/rollback-план), `AcceptanceBoard` с ревизиями. | `97c8a62`; 43 passed |
| B1 | B1-R | `spawn_zone` (implementer только внутренне), worktree/branch на зону, `ChildReport` с commit/changed_files, волновой runner, изоляция падений, S134-02 в `children.py`. | `7eb28f6`; 24 новых, независимо 84 passed |
| B1 | B1-I | Действия/CLI `plan_split`/`plan_run`, `[plan_split]`, finish-гейт критериев, steer/reviewer-ревизии, spawn-параметры S134-02, унификация path-rules. | `e1133c5`; 15 новых, целевой набор 99 passed |
| C1 | C1-CMP | `sqwidix compare` (Arena-lite): изолированные прогоны, `git diff --numstat`/difflib, метрики, ручной `pick`. | `b21dd04`; 10 тестов, независимо 23 passed |
| C1 | C1-SRC | Несколько источников реестра скиллов (`sqwidix`/`claude`), `skills sources add/list/remove`, store `0600`, HTTPS-only. | `69121c2`; 13 тестов, независимо 81 passed |
| C1 | C1-PR | Path-triggered rules: `.harness/rules/*.md` с `paths:`, инжект в `extended_content` результата, dedupe, fail-closed frontmatter. | `461b06f`; 9 тестов, независимо 111 passed |

## KPI

| KPI | Цель | Факт |
|---|---|---|
| `K1` | 6/6 финишей канонического корпуса | **Достигнут**: 6/6 `finish` (таблица ниже) |
| `K2` | ≤ 2 ошибки протокола | **5/6**: четыре ограниченных прогона — 0–2; CAN-02 mini (безлимитно, решение владельца) — 3 ошибки и 1 пустой ответ; CAN-02 model (безлимитно) — 1 |
| `K3` | ≤ 8 шагов | **Достигнут**: 4/4/6/6/6/6 шагов |
| `K4` | Матрица 10/10 rc=0 | **Достигнут** на `26e58b6`: `MATRIX-FINAL rc=0`, 10/10 сьютов |
| `K5` | Четыре guard'а чисты | Зелёные на `26e58b6` (secret_scan 185 attested / 0 unapproved; rename 495 файлов) |
| `K6` | `acceptance.yml` + `nightly.yml` зелёные | acceptance 48974100641 — 5/5 job; nightly 48974100643 — success |
| `K7` | Draft 18 вложений, 14/14, cosign Verified | Процедура ниже; результат — в журнале версии |

## Корпус

| Сценарий | Профиль | SHA | Финиш | Ошибки протокола | Шаги | Время | Артефакт |
|---|---|---|---|---|---|---|---|
| CAN-01 | model | `26e58b6` | finish | 1 | 4 | 102 с | ok |
| CAN-03 | model | `26e58b6` | finish | 0 | 4 | 153 с | ok |
| CAN-02 | model (безлимитно) | `26e58b6` | finish | 1 | 6 | 337 с | `patrol_static` |
| CAN-01 | model+mini | `26e58b6` | finish | 2 | 6 | 181 с | ok |
| CAN-03 | model+mini | `26e58b6` | finish | 2 | 6 | 187 с | ok |
| CAN-02 | model+mini (безлимитно) | `26e58b6` | finish | 3 | 6 | 998 с | ok |

`model+mini CAN-02` с лимитами трижды не дошёл до первого шага (250 с, в журнале только
`agent_started`; провайдер отдавал `thinking_only`/`invalid_json`). По решению владельца
«убрать лимит таймаута и токенов» кейс запущен безлимитно и завершился за 998 с (6 шагов,
1 пустой ответ). `model CAN-02` безлимитно — 337 с; артефакт `patrol_static` (статичный огр) —
факт качества модели, не ошибка протокола.

## Гейт на финальном SHA `26e58b6`

| Проверка | Результат |
|---|---|
| Полный Python-сьют на `amazon-kokoleka` | **3127 passed, 6 skipped, 59 deselected** (без `server_deps`/`browser_artifacts`) |
| Матрица `scripts/run-bench-matrix.sh` | `MATRIX-FINAL rc=0` на `26e58b6`: 10/10 сьютов rc=0 (core, wheel, server, backend, pg_roundtrip, frontend, desktop_engine, rust, electron, tauri) |
| Четыре guard'а | чисто |
| `acceptance.yml` | run 48974100641 — success, 5/5 job |
| `nightly.yml` | run 48974100643 — success |
| `harness-app` | `vitest`/`typecheck` — в матрице (frontend rc=0) |

## Проверка Draft Release

Workflow собирает x64/arm64, устанавливает пакеты, проверяет `SHA256SUMS` (14 строк), подписывает
манифест cosign и создаёт черновик только после проверки; вложений — 16 файлов сборки + 2 документа.

1. `gh release view`/`gh api` — `isDraft=true`, тег `v0.1.4.0.1`, 18 вложений.
2. Скачать все вложения, сверить имена и размеры с метаданными GitHub.
3. `LC_ALL=C sha256sum --check --strict SHA256SUMS` — `14/14 OK`.
4. `cosign verify-blob --bundle SHA256SUMS.sigstore.json` с identity
   `https://github.com/drakezakuru/harness/.github/workflows/release-desktop.yml@refs/tags/v0.1.4.0.1`
   и issuer `https://token.actions.githubusercontent.com` — `Verified OK`.
5. Версии/архитектуры: DEB `0.1.5` amd64/arm64, AppImage x86-64/AArch64, AppStream `0.1.5`;
   документы вложений побайтово совпадают с тегом.

Публикация — отдельное решение владельца и в DoD сборки не входит.

## Definition of Done

1. 10/10 пунктов и F-01 покрыты зонами A1/B1/C1, каждая зона слита с проверкой.
2. `F-01` демо: план ≥6 зон, `zones.json`/`PLAN-RUN.md`, изоляция и последовательный merge.
3. Корпус ×2 профиля, матрица 10/10, четыре guard'а, полный сьют, `acceptance.yml`/`nightly.yml`.
4. Аннотированный тег `v0.1.4.0.1`, Draft Release, независимая проверка вложений.
5. Публикация — только по слову владельца; до неё релиз остаётся draft.
