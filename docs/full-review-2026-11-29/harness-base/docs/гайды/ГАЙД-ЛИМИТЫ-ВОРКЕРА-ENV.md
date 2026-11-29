# ГАЙД — лимиты воркера роя из окружения и плотный режим узла

**Дата:** 2026-11-21. **Пакет:** L8-ROY-ENV. **Код:** `backend/swarmdeck/services/roy_worker.py`
(`WorkerLimits.from_env`, `WorkerConfig.from_env`, `auto_max_agents`, `resource_gate`, `dry_run`).
**Тесты:** `backend/tests/unit/test_roy_worker_limits_env.py`.

Лимиты ресурсов на агента, резервы узла и жёсткий потолок числа агентов задаются
окружением службы `swarmdeck-roy-worker`. Без переменных действуют прежние дефолты
(профиль «стандарт»: 3072 МБ / резерв 1024 МБ / потолок 6). Невалидное значение —
ошибка `WorkerError` при старте (`roy-worker: …`, код выхода 2),
а не молчаливый дефолт.

## Переменные

Канонический префикс — `SWARMDECK_ROY_`; короткий алиас `ROY_` тоже принимается
(канон имеет приоритет). Пустое значение = дефолт.

| Переменная | Тип | Дефолт | Валидация |
|---|---|---|---|
| `SWARMDECK_ROY_RAM_PER_AGENT_MB` | целое | 3072 | >= 256 |
| `SWARMDECK_ROY_RAM_RESERVE_MB` | целое | 1024 | >= 0 |
| `SWARMDECK_ROY_CPU_PER_AGENT` | дробное | 1.0 | > 0, конечное |
| `SWARMDECK_ROY_CPU_RESERVE` | дробное | 1.0 | >= 0, конечное |
| `SWARMDECK_ROY_DISK_PER_AGENT_GB` | дробное | 5.0 | > 0, конечное |
| `SWARMDECK_ROY_DISK_RESERVE_GB` | дробное | 20.0 | >= 0, конечное |
| `SWARMDECK_ROY_LOAD_HEADROOM` | дробное | 1.0 | > 0, конечное |
| `SWARMDECK_ROY_HARD_CAP` | целое | 6 | 1..64 |
| `SWARMDECK_ROY_MIN_AGENTS` | целое | 1 | 1..hard_cap |

Связанные переменные (существовали раньше):

- `SWARMDECK_ROY_MAX_AGENTS` — фиксированный `max_agents` (0 — авто по ресурсам).
  В режиме обязательных cgroups значение только снижает авто-оценку, не увеличивает её.
- `SWARMDECK_ROY_MEMORY_MAX` / `SWARMDECK_ROY_CPU_QUOTA` — потолок cgroup на агента.
  **Если не заданы явно, выводятся из лимитов:** `MemoryMax={ram_per_agent_mb}M`,
   `CPUQuota={cpu_per_agent*100}%`. Стандарт: 3072M / 100%. Явное значение перекрывает вывод.
- `SWARMDECK_ROY_REQUIRE_CGROUPS=1` — обязательная cgroup для процесса. Требует
  `SWARMDECK_ROY_CGROUPS=1`, положительного `MemoryMax` в целых MiB (`704M`) и
  положительной целой `CPUQuota` (`25%`). При
  ошибке `systemd-run` воркер не повторяет запуск без ограничений. По умолчанию выключено.
  Для флагов `REQUIRE_CGROUPS`, `CGROUPS` и `CGROUP_USER` допустимы только
  `1/0`, `true/false` и `yes/no` без учёта регистра. Опечатка останавливает запуск.

## Как гейт считает слоты

`auto_max_agents = max(min_agents, min(hard_cap, by_ram, by_cpu, by_disk))`, где
`by_ram = (ram_total − ram_reserve) // ram_per_agent`, `by_cpu = (cpu_count −
cpu_reserve) // cpu_per_agent`, `by_disk = (disk_free − disk_reserve) // disk_per_agent`.
`resource_gate` берёт `configured_max` (`SWARMDECK_ROY_MAX_AGENTS`), если он > 0,
иначе авто-оценку, и режет по `hard_cap`. Каждый запуск дополнительно проверяется:
`ram_free >= ram_per_agent + ram_reserve` (`low_ram`), `disk_free >= disk_per_agent +
disk_reserve` (`low_disk`), `load1 <= cpu_count * load_headroom` (`high_load`),
плюс требования конкретной задачи (`requires_ram/cpu/disk`).

С обязательными cgroups `by_ram` использует `MemoryMax` вместо порога admission;
`min_agents` не повышает расчётную ёмкость. Проверка свободной RAM берёт максимум
из `MemoryMax` и `RAM_PER_AGENT_MB`, плюс резерв. Задача с `requires.ram_mb > MemoryMax`
отклоняется. Для CPU берётся максимум из `CPU_PER_AGENT` и фактической `CPU_QUOTA`,
а `requires.cpu_millicores` не может превышать квоту. `DISK_PER_AGENT_GB` — порог
допуска, не файловая квота.

## Профили

### Стандарт (дефолт, ничего задавать не нужно)

3072 МБ на агента, резерв 1024 МБ, 1 ядро на агента, резерв 1 ядро, 5 ГБ диска,
резерв 20 ГБ, hard_cap 6. На 8 ГБ / 4 vCPU авто-оценка даёт 2 агента.

### Плотный (10 агентов на 8 ГБ)

```ini
# /etc/systemd/system/swarmdeck-roy-worker.service.d/98-dense.conf
[Service]
Environment=SWARMDECK_ROY_RAM_PER_AGENT_MB=1024
Environment=SWARMDECK_ROY_RAM_RESERVE_MB=512
Environment=SWARMDECK_ROY_HARD_CAP=10
Environment=SWARMDECK_ROY_MAX_AGENTS=0
Environment=SWARMDECK_ROY_CGROUPS=1
Environment=SWARMDECK_ROY_REQUIRE_CGROUPS=1
Environment=SWARMDECK_ROY_MEMORY_MAX=704M
Environment=SWARMDECK_ROY_CPU_PER_AGENT=0.25
Environment=SWARMDECK_ROY_CPU_QUOTA=25%%
Environment=SWARMDECK_ROY_CPU_RESERVE=0.5
Environment=SWARMDECK_ROY_DISK_PER_AGENT_GB=2
Environment=SWARMDECK_ROY_DISK_RESERVE_GB=5
```

На снапшоте 8192 MiB / 4 vCPU / 25 GiB свободного диска или больше авто-оценка
даёт 10 слотов: `10 × 704 + 512 = 7552 MiB`, а CPU и диск также вмещают десять.
1024 MiB — порог допуска на агента, не его фактический `MemoryMax`. Перед каждым
запуском нужны минимум 1536 MiB доступной RAM и допустимый LoadAvg. Если девять
агентов уже потребляют по 704 MiB, останется только 320 MiB на другие процессы,
чтобы впустить десятого: при большем давлении гейт его отложит. На узле с
меньшими фактическими ресурсами воркер выдаст меньше слотов или приостановит запуск.
В `Environment=` литеральный `%` экранируется как `%%`; в shell используйте `25%`.
Это профиль процессных агентов, не пул `SWARMDECK_ROY_LIGHT_SLOTS` из L8-DENSE.

### Переключение профиля

1. Положить/убрать drop-in с `Environment=` (или править существующий).
2. `systemctl daemon-reload && systemctl restart swarmdeck-roy-worker`.
3. Проверить: `python -m swarmdeck.services.roy_worker --print-config` (блок
   `limits`, `memory_max`, `cpu_quota`) и `--dry-run` (живой снапшот + гейт).
   Оба не требуют токена и сети.
4. Откат: удалить drop-in, `daemon-reload`, `restart` — вернутся дефолты 3072/1024/6.

Для проверки дефолта поколения 2 без запуска:
`SWARMDECK_ROY_MODEL=own/gpt-6.1-sol python -m swarmdeck.services.roy_worker --print-config`.
Поле `model_default` показывает выбор при отсутствии явно назначенной модели задачи.
Порядок выбора: `SWARMDECK_ROY_MODEL`, дефолт реестра, затем встроенный `own/gpt-6.1-sol`.
Этот override не меняет реестр и не перезапускает контроллер; модель нового запуска
harness и его терминальный receipt проверяются отдельно.

Если процесс завершился с `REPORT.md`, но API не подтвердил получение после рестарта
воркера, отчёт остаётся на диске рядом с манифестом. Воркер повторяет только доставку
отчёта с прежним lease, а не запуск процесса; ожидание доставки не занимает слот.

Переключайте профиль только между волнами: `recover` может подобрать живой процесс
со старым потолком памяти, а новые настройки к нему задним числом не применяются.
Проверьте на первых запусках `MemoryMax` и `CPUQuotaPerSecUSec` у созданных `.scope`
через `systemctl show` (при пользовательских scope — `systemctl --user show`).

## Чем рискует плотный режим

- **OOM внутри scope.** Задача, которой нужно больше 704 MiB, может быть убита
  ядром внутри своей cgroup. Сумма потолков помещается в RAM узла, но это не
  гарантия от OOM хоста: другие службы, старые scope и параллельные воркеры не
  входят в этот расчёт. Используйте один воркер на узел и контролируйте запас.
- **Своп и деградация.** При нехватке RAM узел уйдёт в своп (если он есть) —
  watchdog по прогрессу начнёт считать живых агентов зависшими. Без свопа — OOM.
- **CPU-голодание.** 0.25 ядра на агента — это потолок, а не гарантия; задачи идут медленнее.
- **Диск.** 2 ГБ на агента против 5: копии кода и `.home` заполняют диск быстрее;
  резерв 5 ГБ вместо 20 оставляет меньше места мастеру и логам.
- **Тяжёлые задачи.** Браузерные и сборочные задачи могут не поместиться в 704 MiB —
  плотный профиль только для лёгких текстовых/поисковых пакетов; тяжёлые
  переводите на стандартный профиль или отдельный узел.

Рекомендации: держать резерв >= 512 МБ, не отключать cgroups
(`SWARMDECK_ROY_CGROUPS=1`), следить за `ram_free_mb` в heartbeat узла, при
первых `low_ram`/OOM — откатить профиль на стандартный.

## Проверка

- `pytest backend/tests/unit/test_roy_worker_limits_env.py -q` — env-разбор,
  валидация, плотный профиль (1024/512/10) на снапшоте 8 ГБ, вывод MemoryMax.
- `pytest backend/tests -q` — весь набор; `ruff check backend` — линт.
