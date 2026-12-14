# Sqwidix v0.1.4.0.6 (`0.1.10`) — декомпозиция по зонам

Основа: [PLAN.md](./PLAN.md), вершина ветки `v0.1.4.0-work` после закрытия `0.1.4.0.5`.
Заготовка для сверки (не сливать вслепую): `origin/preview/v0.1.4.0.6-s138-09-draft-review`.
Жёсткое лицензионное ограничение: чистая MIT/stdlib-реализация, **запрещено** читать или копировать код из `backend/swarmdeck/services/schedule.py` (AGPL).

## Волны и непересекающиеся зоны

| Волна | Зона | Пункты | Владение файлами | Зависимости |
|---|---|---|---|---|
| W1 (∥) | `C1-CRON-CORE` | `S138-09` | `harness/src/harness/cron_schedule.py`, `harness/tests/test_cron_schedule.py` | — |
| W1 (∥) | `C2-CRON-STORE-DELIVERY` | `S138-09` | `harness/src/harness/cron_store.py`, `harness/tests/test_cron_store.py` | — |
| W2 | `I1-CRON-CLI` | `S138-09` | `harness/src/harness/cron_runner.py`, `harness/src/harness/cli_extras.py`, `docs/harness/РАСШИРЕНИЯ.md`, `harness/tests/test_cron_cli.py` | W1 |
| W3 | `D1` | — | Манифесты `0.1.10`, `CHANGELOG.md`, `scripts/check-docs`, docs `0.1.4.0.6`, тег `v0.1.4.0.6`, Draft Release | W2 |

## Требования к зонам

- **`C1-CRON-CORE` (`S138-09`)**:
  - Подмножество RFC 5545 (`FREQ=DAILY`, `FREQ=WEEKLY`, `FREQ=WEEKLY;BYDAY=...`, опциональное время суток `at="HH:MM"`) + валидация IANA-зон через `zoneinfo` (отказ от `localtime`, `posixrules`, `right/`, `posix/`, обхода путей; корректная обработка переходов DST без дублей на fall-back и с пропуском/переносом несуществующего времени на spring-forward).
  - Политики `catch_up`: `"none"`, `"latest"`, `"all"` (ограниченный max-window).
  - Бюджет по A20: только положительные целые `seconds` и/или `steps` (`cycles` приводится к `steps`, вместе запрещены; любые токен-лимиты отклоняются). По умолчанию `enabled=False`.
- **`C2-CRON-STORE-DELIVERY` (`S138-09`)**:
  - Хранилище расписаний и истории запусков (`0700` каталог, `0600` атомарные JSON-записи, отказ при symlink).
  - At-most-once claim через атомарный `O_CREAT | O_EXCL` receipt-lock на `(job_id, scheduled_at_utc)` так, чтобы гонка параллельных тиков гарантировала ровно 1 победителя.
  - Адаптеры доставки `local` (квитанция + запуск переданного runner callback в пределах A20-бюджета) и `telegram` (`TelegramNotifier` с ключами `0600` и без логирования секретов); глобальный и per-job `enabled=False` по умолчанию.
- **`I1-CRON-CLI` (`S138-09`)**:
  - Раннер `cron_runner.py`, команда `sqwidix cron` (`add`, `list`, `enable`, `disable`, `tick`, `history`, `validate`) в `cli_extras.py`, обновление `docs/harness/РАСШИРЕНИЯ.md` (без изменения 9 core-команд `cli_parser.py` / `minimal_cli_wheel.py`).
