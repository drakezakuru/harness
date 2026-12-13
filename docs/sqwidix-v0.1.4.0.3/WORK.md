# WORK — исполнение 0.1.4.0.3

Источник: [PLAN.md](PLAN.md) + [PHASES.md](PHASES.md). База — вершина `0.1.4.0.2`
(`da94b87`). Внутренняя semver — `0.1.7`, тег — `v0.1.4.0.3` (Cargo принимает только три
числовых компонента). Публикация — отдельное решение владельца.

## Волны и зоны

| Волна | Зона | Ветка | Коммиты | Статус |
|---|---|---|---|---|
| W1 | T1-TALKER (S133-09) | `impl/0.1.4.0.3-T1-TALKER` | `6ce6b5a` | слита (`983bf4a`) |
| W1 | C1-CARDS (S133-11) | `impl/0.1.4.0.3-C1-CARDS` | `8797c0b` | слита (`1393f97`) |
| W2 | I1-CARD-CLI (S133-11 CLI) | `impl/0.1.4.0.3-I1-CARD-CLI` | `03427ec` | слита (`f33a653`) |

Интеграция D1: `0c4c53f` (версия `0.1.7`, `CHANGELOG.md`, `check-docs`, attestation, относительные
импорты для `rename_guard`), `d3de504` (фикс `test_progress_heartbeat.py` под `summary_card`),
`139492e` (переключение `live_provider.py` на `https://api.subq.ai/v1` / `subq-savant-latest` по
решению владельца после `HTTP 404` на `api.zakapi.tech`). Финальный SHA гейта — `139492e`.

## Журнал

- 2026-12-13: W1 — `T1-TALKER`: `harness/src/harness/tui/worker.py` (`WorkerController`,
  `WorkerTask`, состояния `idle`→`running`→`stopping`→`idle`, FIFO-очередь до `8` задач,
  лимит 32 КиБ, lock на вывод с префиксом `[worker]`, `SteerStore` + `LocalSteerTransport`,
  `CancelToken`/`should_stop`), неблокирующий цикл в `chat_repl.py`, команды `/queue`,
  `/status`, `/steer`, `/stop-worker [--clear]`, Ctrl-C семантика, `--blocking-turn` и
  `--queue-limit` в CLI/парсере; синхронные регрессионные тесты переведены на
  `blocking_turn=True`; новые тесты `test_chat_talker.py`, `test_chat_worker_queue.py`.
- 2026-12-13: W1 — `C1-CARDS`: `harness/src/harness/summary_cards.py` (`card_from_finish`,
  `card_to_json`, `render_html`, схема v1, доверенные метрики из `Report`, redaction,
  усечение секций/таблицы/KPI и 64 КиБ с `truncated: true`, статический HTML с CSP
  `default-src 'none'` без скриптов и активных тегов); best-effort атомарная запись
  `<session>/summary-card.json` (`0600`) и событие `summary_card` / `summary_card_failed` в
  `loop.py` на `finish`; `test_summary_cards.py`.
- 2026-12-13: W2 — `I1-CARD-CLI`: `sqwidix sessions card <session_id> [--json|--html]` в
  `cli_parser.py` и `cli.py` (чтение только внутри `[session].dir`, отказ на symlink/path
  traversal/секретных путях/`--json --html`, `summary_card_missing`, отказ в серверном режиме);
  `test_summary_card_cli.py`.
- 2026-12-13: D1 — версия `0.1.7` (`pyproject.toml`, `__init__.py`, `package.json`, `Cargo.toml`/
  `Cargo.lock`, `tauri.conf.json`, `Sqwidix.appdata.xml`, `CHANGELOG.md`), `check-docs`,
  attestation `test_cli_full.py` и относительные импорты в `summary_cards.py`/`loop.py` (`0c4c53f`).
  Исправлен `test_progress_heartbeat.py` под событие `summary_card` (`d3de504`).
- 2026-12-13: D1 маршрут и корпус — `api.zakapi.tech` (`opencode/deepseek-v4.1-flash-1017`)
  возвращал пустой `/v1/models` и `HTTP 404`, fallback `api.samp.team` — `HTTP 403`. Владелец
  утвердил переключение на `~/.harness/subq-savant.toml` (`https://api.subq.ai/v1`,
  `subq-savant-latest`, `live_provider.py` `139492e`), лимит `SQWIDIX_CAN_SECONDS=900` (`steps=8`)
  для `CAN-01`/`CAN-03`, `empty_retries=2` + `empty_nudge=true` для `CAN-01 model` и запуск
  `nightly.yml` со `scenario=http-502` (при локальном подтверждении `run-live-acceptance.sh` на VPS).
  Все 6/6 кейсов корпуса завершены `finish` с `artifact=ok`, `K2=6/6`, `K3=6/6`.

## Гейт D1

| Проверка | Результат |
|---|---|
| Полный Python-сьют на стенде (`core`) | **3731 passed, 2 skipped, 59 deselected** + **36 passed** (`scope.xml`) на `139492e` |
| `harness-app` (`frontend`) | **82 test files / 433 vitest tests passed**, `typecheck` + `build` + **71 Playwright E2E passed** |
| Матрица 10/10 | **`MATRIX-FINAL rc=0` на `139492e`** (`core`, `wheel`, `server` 58, `backend` 745, `pg_roundtrip`, `frontend`, `desktop_engine`, `rust` 2, `electron` 3, `tauri` — все rc=0) |
| Корпус CAN-01..03 × model/model+mini | **6/6 finish + artifact=ok**: `CAN-01` model pe0/2 шага (333 с, `empty_retries=2, empty_nudge=true`), `CAN-01` mini pe0/2 (225 с), `CAN-02` model pe1/4 (776 с, безлимитно), `CAN-02` mini pe1/4 (1397 с, безлимитно), `CAN-03` model pe0/5 (104 с), `CAN-03` mini pe2/5 (208 с) |
| Guard'ы | чисто: `secret_scan` 185/0, `rename_guard` 495, `check-docs` 0, `gen_secret_paths` 0 |
| `acceptance.yml` | 49113090890 — **success, 5/5 job** на `139492e` |
| `nightly.yml` + live | 49119628236 (`scenario=http-502`) — **success**; `run-live-acceptance.sh` на VPS (`subq-savant.toml`) — **1 passed (29.40s, status=0)** |
