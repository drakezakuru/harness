# Sqwidix v0.1.4.0.6 — матрица приёмки

**Статус:** все 3 зоны слиты в `v0.1.4.0-work`; гейт D1 на финальном SHA `ddbd05f`
(внутренняя версия `0.1.10`). Приёмка v0.1.4.0.5 —
[../sqwidix-v0.1.4.0.5/ACCEPTANCE-EVIDENCE.md](../sqwidix-v0.1.4.0.5/ACCEPTANCE-EVIDENCE.md).

## Зоны и пункты

| Фаза | Зона | Что принято | Доказательство |
|---|---|---|---|
| W1 | `C1-CRON-CORE` (`S138-09`) | Чистая MIT/stdlib-реализация расписаний `harness/src/harness/cron_schedule.py`: `enabled=False` по умолчанию, подмножество RFC 5545 (`FREQ=DAILY`, `FREQ=WEEKLY`, `FREQ=WEEKLY;BYDAY=...`) + `at`, строгая IANA-валидация через `zoneinfo` без системной подстановки, корректная обработка spring-forward/fall-back DST (без дубля на fall-back), политики `catch_up` (`none`/`latest`/`all`), бюджеты строго `seconds`/`steps` (A20) и strict JSON duplicate-key check. | `4d0b6bf` + `ddbd05f`; `test_cron_schedule.py` (13 passed) |
| W1 | `C2-CRON-STORE-DELIVERY` (`S138-09`) | `harness/src/harness/cron_store.py`: хранилище `0700`/`0600` с отказом от симлинков (`O_NOFOLLOW`), глобальный и per-job `enabled=False` по умолчанию, запрет секретов/A20-нарушений в заданиях, атомарный `O_CREAT \| O_EXCL` at-most-once claim на `(job_id, scheduled_at_utc)`, ограниченная история и адаптеры доставки `local` + `telegram` (`TelegramNotifier` с ключами `0600`). | `ca2de9b`; `test_cron_store.py` (21 passed, включая многопоточную гонку 8 потоков → ровно 1 победитель) |
| W2 | `I1-CRON-CLI` (`S138-09`) | `harness/src/harness/cron_runner.py` (`run_cron_tick`), команда `sqwidix cron` (`status`, `enable-scheduler`, `disable-scheduler`, `add`, `list`, `enable`, `disable`, `validate`, `tick`, `history`) в `cli_extras.py` (ядро 9 команд в `cli_parser.py` не изменено) и таблица команд в `docs/harness/РАСШИРЕНИЯ.md`. | `379b30a` + `ddbd05f`; 58 целевых + полный `core-and-wheels` в CI |

## Лицензионная чистота

- Код `cron_schedule.py`, `cron_store.py`, `cron_runner.py` написан независимо на Python stdlib + `harness/notify.py` (`MIT`). Код `backend/swarmdeck/services/schedule.py` (`AGPL`) не использовался и не копировался; `test_license_notice.py` (27/27) и `core-and-wheels` зелёные.

## Гейт на финальном SHA `ddbd05f`

| Проверка | Результат |
|---|---|
| `acceptance.yml` (`49263594912`) — `core-and-wheels` | **success**: `3851 passed, 1 skipped` (`docker daemon not available`), `59 deselected`; `36 passed`; `1 passed` (`browser_artifacts`); `Minimal CLI static surface matched`; `Wheel acceptance: 5 tests executed, no skips` |
| `acceptance.yml` (`49263594912`) — `server-and-pg` | **success**: `58 passed` (`server_deps`) + `745 passed` (`backend` + Alembic PG roundtrip `upgrade` → `downgrade 0103` → `upgrade`) |
| `acceptance.yml` (`49263594912`) — `desktop-renderer` | **success**: `typecheck` + `build` + **84 files / 446 vitest passed** + **71 Playwright E2E passed** |
| `acceptance.yml` (`49263594912`) — `desktop-native` | **success**: Rust tests **27 passed** (`10+5+3+5+2+2`), Electron E2E **3 passed**, Tauri native E2E **passed** |
| `acceptance.yml` (`49263594912`) — `docs-and-guards` + локальные guard | **success**: `check-docs` 0 errors, `gen_secret_paths` 0, `secret_scan` `185/0` (`4889 scanned`), `rename_guard` `480 files` + `4 tests OK` |
| `nightly.yml` (`49263595845`, `scenario=http-502`) | **success** (отдельный live CAN-корпус на `0.1.4.0.6` не перезапускался по явному указанию владельца идти без долгих прогонов) |

## Проверка Draft Release

Workflow `release-desktop.yml` по тегу `v0.1.4.0.6` собирает x64/arm64, подписывает `SHA256SUMS` (14 строк) через `cosign` и создаёт черновик (18 вложений: 16 артефактов сборки + 2 документа). Независимая проверка вложений фиксируется в [WORK.md](./WORK.md).

Публикация — отдельное решение владельца и в DoD сборки не входит.
