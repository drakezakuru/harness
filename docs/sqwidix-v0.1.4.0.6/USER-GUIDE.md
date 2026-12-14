# Руководство пользователя Sqwidix v0.1.4.0.6 (`0.1.10`)

В релизе `v0.1.4.0.6` (внутренняя версия `0.1.10`) добавлен локальный планировщик периодических задач (`sqwidix cron`), **выключенный по умолчанию**.

## 1. Включение и управление заданиями (`S138-09`)

И глобальный планировщик (`scheduler_enabled`), и каждое новое задание создаются в состоянии **off по умолчанию** (`enabled = false`):

```bash
# Проверить статус планировщика (по умолчанию выключен)
sqwidix cron status --json

# Проверить черновик расписания без создания каталога и без активации
sqwidix cron validate --json-input '{"rrule":"FREQ=WEEKLY;BYDAY=MO,FR","tzid":"Europe/Kyiv","budget":{"seconds":120,"steps":8}}'

# Добавить задачу (off по умолчанию; лимиты только seconds и/или steps)
sqwidix cron add nightly-check --rrule "FREQ=DAILY" --at "09:00" --tz "Europe/Kyiv" \
  --seconds 300 --steps 8 --catch-up latest --delivery local --prompt "Проверь статус проекта"

# Явно включить планировщик и задачу
sqwidix cron enable-scheduler
sqwidix cron enable nightly-check

# Выполнить один тик планировщика вручную и посмотреть историю
sqwidix cron tick --json
sqwidix cron history nightly-check --json
```

### Основные правила
- **Расписания и IANA-зоны**: поддерживаются `FREQ=DAILY`, `FREQ=WEEKLY`, `FREQ=WEEKLY;BYDAY=MO..SU` и IANA-зоны через `zoneinfo` (устойчивость к переходам DST без двойных срабатываний).
- **Бюджеты только по A20**: обязателен минимум один лимит `seconds` и/или `steps` (`cycles` принимается как синоним `steps`); лимиты по токенам отклоняются.
- **At-most-once**: каждый слот `(job_id, scheduled_at_utc)` захватывается атомарно через `O_CREAT | O_EXCL` (`0600`), исключая двойной запуск.
- **Доставка**: `local` сохраняет `0600`-квитанцию, `telegram` использует `0600`-файл секретов без утечки токена в логи и историю.

## См. также

- [PLAN.md](./PLAN.md)
- [PHASES.md](./PHASES.md)
- [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md)
- [WORK.md](./WORK.md)
