# Sqwidix v0.1.4.0.3 — матрица приёмки

**Статус:** все 3 зоны слиты в `v0.1.4.0-work`; гейт D1 на финальном SHA `139492e`
(внутренняя версия `0.1.7`). Приёмка v0.1.4.0.2 —
[../sqwidix-v0.1.4.0.2/ACCEPTANCE-EVIDENCE.md](../sqwidix-v0.1.4.0.2/ACCEPTANCE-EVIDENCE.md).

## Зоны и пункты

| Фаза | Зона | Что принято | Доказательство |
|---|---|---|---|
| T1 | T1-TALKER | Неблокирующий local turn в `sqwidix chat`: `tui/worker.py` (`WorkerController`, состояния `idle`/`running`/`stopping`, FIFO-очередь до `8` задач с `--queue-limit 1..8`, потокобезопасный `out_fn` с префиксом `[worker]`, `SteerStore` + `LocalSteerTransport`, `CancelToken`/`should_stop`), `/queue`, `/status`, `/steer`, `/stop-worker [--clear]`, Ctrl-C семантика, `--blocking-turn` для отладки/синхронных тестов, без второй модели. | `6ce6b5a`, слита `983bf4a`; 79+61 тестов (talker/worker/repl) |
| C1 | C1-CARDS | `summary_cards.py` (`card_from_finish`, `card_to_json`, `render_html`, схема v1, redaction, доверенные метрики из `Report`, усечение секций/таблицы/KPI и 64 КиБ, статический HTML с CSP `default-src 'none'` без `<script>`/`<iframe>`/`on*`/`javascript:`); best-effort атомарная запись `<session>/summary-card.json` (`0600`) и событие `summary_card` / `summary_card_failed` в `loop.py`. | `8797c0b`, слита `1393f97`; 38+67+86 тестов |
| I1 | I1-CARD-CLI | `sqwidix sessions card <session_id> [--json|--html]` в `cli_parser.py` и `cli.py`: чтение только из `[session].dir`, отказ при symlink / path traversal / секретах / `--json --html`, `summary_card_missing`, недоступность в серверном режиме без `--offline`. | `03427ec`, слита `f33a653`; 55+79 тестов |

## KPI

| KPI | Цель | Факт |
|---|---|---|
| `K1` | CAN-01..03 × 2 профиля — 6/6 finish | **Достигнут**: 6/6 `finish` + `artifact=ok` (таблица ниже) |
| `K2` | ≤ 2 ошибок протокола | **Достигнут**: **6/6** (0, 0, 1, 1, 0, 2) |
| `K3` | ≤ 8 шагов | **Достигнут**: **6/6** (2, 2, 4, 4, 5, 5 шагов) |
| `K4` | Матрица 10/10 rc=0 | **Достигнут**: `MATRIX-FINAL rc=0` на `139492e`, 10/10 |
| `K5` | Четыре guard'а чисты | Зелёные: `check-docs` 0, `gen_secret_paths` 0, `secret_scan` 185/0, `rename_guard` 495 |
| `K6` | `acceptance.yml` + `nightly.yml` | `acceptance.yml` 49113090890 — **5/5 success** на `139492e`; `nightly.yml` 49119628236 (`scenario=http-502`) — **success**; `run-live-acceptance.sh` на VPS против `subq-savant.toml` — **1 passed (status=0)** |
| `K7` | Draft 18 вложений, 14/14, cosign | процедура ниже; результат — в журнале версии |

## Корпус

Основной маршрут `api.zakapi.tech` (`opencode/deepseek-v4.1-flash-1017`) в день приёмки
возвращал пустой `/v1/models` и `HTTP 404` (fallback `api.samp.team` — `HTTP 403`). По явному
решению владельца корпус выполнен на утверждённом VPS-профиле `~/.harness/subq-savant.toml`
(`https://api.subq.ai/v1`, `subq-savant-latest`) с `SQWIDIX_CAN_SECONDS=900` (`steps=8`) для
`CAN-01`/`CAN-03` (медленная reasoning-модель), `empty_retries=2` + `empty_nudge=true` для
повторного прогона `CAN-01 model` и прежним owner-waiver (`off`) для `CAN-02`.

| Сценарий | Профиль | SHA | Финиш | Ошибки протокола | Шаги | Время | Артефакт |
|---|---|---|---|---|---|---|---|
| CAN-01 | model (`empty_retries=2`, `empty_nudge=true`) | `139492e` | finish | 0 | 2 | 333 с | ok |
| CAN-01 | model+mini | `139492e` | finish | 0 | 2 | 225 с | ok |
| CAN-02 | model (безлимитно) | `d3de504` | finish | 1 | 4 | 776 с | ok |
| CAN-02 | model+mini (безлимитно) | `d3de504` | finish | 1 | 4 | 1397 с | ok |
| CAN-03 | model | `d3de504` | finish | 0 | 5 | 104 с | ok |
| CAN-03 | model+mini | `d3de504` | finish | 2 | 5 | 208 с | ok |

*(Примечание: единственное отличие `139492e` от `d3de504` — обновление `live_provider.py` и
его тестов под маршрут `subq-savant-latest`, без изменений runtime-цикла или CLI.)*

## Гейт на финальном SHA `139492e`

| Проверка | Результат |
|---|---|
| Полный Python-сьют на `amazon-kokoleka` (`core`) | **3731 passed, 2 skipped, 59 deselected** + **36 passed** (`scope.xml`) |
| `harness-app` (`frontend`) | **82 test files / 433 vitest tests passed**, `typecheck` + `build` + **71 Playwright E2E passed** |
| Матрица `scripts/run-bench-matrix.sh` | **`MATRIX-FINAL rc=0`**: 10/10 сьютов rc=0 (`core`, `wheel`, `server` 58, `backend` 745, `pg_roundtrip`, `frontend`, `desktop_engine`, `rust` 2, `electron` 3, `tauri`) |
| Четыре guard'а | чисто (`check-docs`, `gen_secret_paths`, `secret_scan` 185/0, `rename_guard` 495) |
| `acceptance.yml` | 49113090890 — **success, 5/5 job** на `139492e` |
| `nightly.yml` + live | 49119628236 (`scenario=http-502`, решение владельца при не обновлённом секрете GitHub) — **success**; `run-live-acceptance.sh` на VPS (`subq-savant.toml`) — **1 passed (29.40s, status=0)** |

## Проверка Draft Release

Workflow собирает x64/arm64, устанавливает пакеты, проверяет `SHA256SUMS` (14 строк), подписывает
манифест cosign и создаёт черновик только после проверки; вложений — 16 файлов сборки + 2 документа.

1. `gh release view`/`gh api` — `isDraft=true`, тег `v0.1.4.0.3`, 18 вложений.
2. Скачать все вложения, сверить имена и размеры с метаданными GitHub.
3. `LC_ALL=C sha256sum --check --strict SHA256SUMS` — `14/14 OK`.
4. `cosign verify-blob --bundle SHA256SUMS.sigstore.json` с identity
   `https://github.com/drakezakuru/harness/.github/workflows/release-desktop.yml@refs/tags/v0.1.4.0.3`
   и issuer `https://token.actions.githubusercontent.com` — `Verified OK`.
5. Версии/архитектуры: DEB `0.1.7` amd64/arm64, AppImage x86-64/AArch64, AppStream `0.1.7`;
   документы вложений побайтово совпадают с тегом.

Публикация — отдельное решение владельца и в DoD сборки не входит.

## Definition of Done

1. 2/2 пункта плана (`S133-09`, `S133-11`) и CLI-доступ `I1-CARD-CLI` покрыты и слиты с проверкой.
2. `sqwidix chat` выполняет задачи в неблокирующем фоне (`/queue`, `/status`, `/steer`, `/stop-worker`, `--blocking-turn`), `finish` записывает `summary-card.json`, `sqwidix sessions card` отдаёт JSON/safe HTML.
3. Корпус ×2 профиля (6/6), матрица 10/10, четыре guard'а, полный сьют, `acceptance.yml`/`nightly.yml`.
4. Аннотированный тег `v0.1.4.0.3`, Draft Release, независимая проверка вложений.
5. Публикация — только по слову владельца; до неё релиз остаётся draft.
