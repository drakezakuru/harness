# backend — как работать

Python 3.12, PostgreSQL (в песочнице 16), контракты — `../docs/ПЛАНЫ-ЧАСТЕЙ.md §00 (WIRE-v0.2)`.
Правила проекта — `../AGENTS.md`; границы и их код — `../dontdo/`.

## Быстрый старт

```bash
cd backend
uv sync --extra dev                      # venv в backend/.venv; dontdo подключается как editable-зависимость
scripts/pg_test_cluster.sh               # поднимает локальный PostgreSQL для тестов (идемпотентно)
SWARMDECK_REQUIRE_PG=1 .venv/bin/python -m pytest -q    # без REQUIRE_PG тесты БД молча пропускаются
.venv/bin/ruff check swarmdeck tests ../dontdo alembic
```

Два теста изоляции (`test_roy_chat_wave4::test_policy_file_roundtrip` и
`test_dev_swarm_desktop_profile::test_real_store_update_and_missing_corrupt_fail_closed`) требуют
приватного временного каталога: guard отвергает world-writable предка (`/tmp` — `1777`), а guard
B44 запрещает монтировать домашние пути. Оба условия выполняет `TMPDIR` внутри приватного
runtime-каталога пользователя:

```
install -d -m 700 "/run/user/$(id -u)/swd-tests"
TMPDIR="/run/user/$(id -u)/swd-tests" .venv/bin/python -m pytest -q
```

В CI это делает шаг «Доверенный временный каталог тестов» (`PYTEST_DEBUG_TEMPROOT=/srv/swarmdeck-pytest`,
`0700` вне `/tmp` и вне домашнего каталога).

Тесты на PostgreSQL: шаблонная БД с миграциями (от роли `swarmdeck_migrator`) и копия на каждый тест;
тело теста работает под ролью `swarmdeck_runtime` (минимальные права, как в проде). Параллельные
сессии не пересекаются. Свой сервер: `SWARMDECK_TEST_PG_ADMIN_DSN=postgresql://user@host/postgres`.

## Устройство

| Путь | Что |
|---|---|
| `swarmdeck/wire/` | Wire v0.2: типы, enum, ошибки, envelope, hash команды, DTO контрактов |
| `swarmdeck/core/` | engine/сессии, SQLAlchemy-модели (`core/models/`) |
| `swarmdeck/services/` | бизнес-логика без commit (транзакцией владеет вызывающий) |
| `swarmdeck/api/` | HTTP-слой (FastAPI): конверт ошибок C0, correlation id, маршруты |
| `swarmdeck/gateway/` | шлюз: безопасный fetch и др. |
| `swarmdeck/ops/` | бэкап и восстановление |
| `swarmdeck/testing/` | плагины pytest: PostgreSQL, события, фабрики строк |
| `alembic/versions/` | миграции (явный SQL); до первого релиза правятся на месте |
| `../dontdo/guards`, `../dontdo/tests` | код границ и тесты «так нельзя» |
| `_draft/` | старый черновик, не эталон |

## Правила кода

- Один набор типов и enum — в `swarmdeck/wire/`; БД строит CHECK буквальными списками, тест сверяет с enum.
- Сервисы не делают commit/rollback и не ходят в сеть под блокировкой БД; порядок блокировок — Wire C0.
- Проверки границ — через guards из `dontdo/` (`→ п. N`), а не копиями правила в сервисах.
- Идентификаторы в тестах — `uuid.uuid4()`/`new_id()`; секреты только синтетические и собранные на лету.
- События — через модуль `swarmdeck.services.events` (в тестах подменяется фикстурой `recorded_events`).

## Запуск процесса: `python -m swarmdeck.serve`

Настройки — переменные окружения (`swarmdeck/config.py`); секреты — только **файлами с правами 600**, значения в логи не попадают.
По умолчанию слушает `127.0.0.1:8000`. Без VPS и разрешения владельца это запускается только локально, на синтетических данных.

| Переменная | Что |
|---|---|
| `SWARMDECK_DATABASE_URL`, `SWARMDECK_OWNER_ID` | БД (asyncpg) и UUID владельца — обязательны |
| `SWARMDECK_CSRF_KEY_FILE`, `SWARMDECK_FEED_KEY_FILE` | ключи подписи CSRF и курсоров ленты (разные, ≥ 32 байт) — обязательны |
| `SWARMDECK_MASTER_KEY_FILE`, `SWARMDECK_HMAC_KEY_FILE` | ключи шифрования и дедупа секретов (вместе; включают шлюз и приём ключей) |
| `SWARMDECK_HMAC_KEY_VERSION` | номер версии HMAC-ключа отпечатков (по умолчанию 1). Смена ключа: остановить службу, `SWARMDECK_NEW_HMAC_KEY_FILE=… SWARMDECK_NEW_HMAC_KEY_VERSION=N python -m swarmdeck.rotate_hmac`, затем указать новый файл и версию; при несовпадении версии служба не стартует |
| `SWARMDECK_LOG_LEVEL` | уровень журнала процесса (`DEBUG`/`INFO`/`WARNING`…, по умолчанию `INFO`); в вывод секреты не попадают — они вырезаются |
| `SWARMDECK_AGENT_MAX_STEPS` | страховочный предел шагов агента (10–5000, по умолчанию 400): защита от зацикливания, не рабочее ограничение |
| `SWARMDECK_AGENT_MAX_TOKENS` | предел ответа модели агента (256–32768, по умолчанию 8192); «думающим» моделям рассуждения тоже входят в предел, поэтому при пустых ответах его поднимают |
| `SWARMDECK_WORKER=1`, `SWARMDECK_AGENT_MODEL` | рабочий цикл (очередь, агенты, планировщик jobs); требует ключи и `SWARMDECK_ARTIFACT_DIR` + `SWARMDECK_TOOLS_PRODUCER_ID` |
| `SWARMDECK_LOCAL_HOST=1` | режим «без hostctl» (только вместе с `SWARMDECK_WORKER=1`): рабочий процесс сам объявляет хост, ведёт метрики пула и готовность сети для ролей без песочницы (`researcher`, `finder`) и подтверждает СТОП за `sandbox_actuator`; сеть хостом не проверяется, это записано в `limitations` готовности (`runtime/local_host.py`, `РЕШЕНИЯ-СОНЕТА` №165) |
| `SWARMDECK_GATEWAY_URL`, `SWARMDECK_RUN_TOKEN` | **внутри контейнера песочницы** (задаёт actuator, не владелец): адрес шлюза и ограниченный токен запуска для CLI-кодера (`sandbox/entry.py`); на сервере не настраиваются |
| `SWARMDECK_BOT=1`, `SWARMDECK_TELEGRAM_BOT_TOKEN_FILE`, `SWARMDECK_OWNER_TG_ID` | Telegram-бот: опрос, ответы, уведомления (исходящая сеть к `api.telegram.org`) |
| `SWARMDECK_TELEGRAM_POLLING=1`, `SWARMDECK_TELEGRAM_WATCH=1`, `SWARMDECK_TELEGRAM_DRAFTS=1` | Telegram-интеграция (только вместе с `SWARMDECK_WORKER=1`): приём обновлений ботов, суточный обход источников и подготовка черновиков. Выключены по умолчанию; включение — отдельное решение владельца |
| `SWARMDECK_TELEGRAM_READER_DIR` | Каталог с `reader.session` и `api.env` отдельного аккаунта-читателя; работает вместе с `SWARMDECK_TELEGRAM_WATCH=1`, только чтение (→ п. A13, B46) |
| `SWARMDECK_POSTS_PUBLISH=1` + `SWARMDECK_POSTS_CHAT_ID=<id канала>` | отправка **одобренных** постов («Посты канала») в канал через бота; по умолчанию выключена; бот должен быть админом канала с правом публикации. Один пост — одна отправка |
| `SWARMDECK_TELEGRAM_SENDING=1` | внешняя отправка в Telegram (публикация, чат, медиа). По умолчанию **выключена**; даже включённая отправка требует действующего согласия владельца на конкретный материал |
| `SWARMDECK_LOLZ_READER_DIR` | Каталог с `lolz_api.token` (токен форума lolz, права 600) для сбора разделов халявы; читаются только согласованные разделы (→ п. C16), запуск — `python -m swarmdeck.ops.lolz_collect [--apply]` |
| `SWARMDECK_AGENT_MODEL_STRONG` | алиас модели для задач с пометкой «важная» (обычные идут на `SWARMDECK_AGENT_MODEL`); без него все на одной модели |
| `SWARMDECK_BRIDGE_URLS` | адреса мостов через запятую, например `http://127.0.0.1:12037/v1`; источник `kind=bridge` принимается только при точном совпадении, и только loopback `127.0.0.1:12001–12099` по http (B44 для остальных адресов не меняется) |
| `SWARMDECK_BROWSER_PORTS` | разрешённые порты браузера через запятую (по умолчанию `80,443`); один список для брокера и раннера |
| `SWARMDECK_BROWSER_RUNNER_SOCKET` | unix-сокет раннера браузера (`python -m swarmdeck.browser.runner`) |
| `SWARMDECK_CHROME_BIN` | путь к Chrome/Chromium; без него ищется в стандартных местах |
| `SWARMDECK_SEARCH_URL` | свой SearXNG (JSON API) для `/tools/search`; без него поиск отвечает `dependency_unavailable` (провайдер поиска — выбор владельца) |
| `SWARMDECK_FS_ROOTS` | корни просмотра папок VPS в панели (JSON `[{"id","label","path"}]`); по умолчанию `app`, `data`, `work`, `logs` (недоступные скрыты); секреты не показываются (`dontdo/guards/fsview.py`) |
| `SWARMDECK_LOOP_ADVISOR_URL` | мост JEV (`http://127.0.0.1:12000–12099`) для совета «продолжать ли» в цикле агента: после 4 одинаковых действий подряд модель получает подсказку («проверь иначе» / «заверши»); цикл сам ничего не останавливает, сбой моста — совета нет. Пусто — выключено |
| `SWARMDECK_ROY_AGENTS_ROOT` | корень каталогов агентов роя для экрана «Волна» (по умолчанию `/srv/work`); читается только на чтение |
| `SWARMDECK_ROY_CHAIN_DIR` | каталог цепочки волн роя (`roy-master`) для экрана «Волна», откатов и CLI; по умолчанию `/srv/swarmdeck/data/roy-master` |
| `SWARMDECK_ROY_REPO` | репозиторий, в котором волна мержится и откатывается; по умолчанию `/srv/swarmdeck/app`. Откат локальный, push не делается |
| `SWARMDECK_ROY_BRANCH_PREFIX` | префикс ветки задачи при git-копии (по умолчанию `roy`) |
| `SWARMDECK_ROY_CAPABILITIES` | возможности узла через запятую (`gpu`, `net`…): claim отдаёт задачу только узлу, у которого есть все требуемые возможности. Пусто — требований нет |
| `SWARMDECK_ROY_BUDGET_USD` | потолок бюджета роя в долларах для клиента бюджета; пусто — без потолка (лимит шага задаётся планом) |
| `SWARMDECK_ROY_PRICES_FILE` | JSON-файл цен моделей владельца; перекрывает базовую таблицу OpenRouter (таблица `roy_model_prices`) |
| `SWARMDECK_ROY_REASONING` | режим мышления агента роя по умолчанию (`minimal`/`medium`/`high`/`max`, по умолчанию `high`); явный `--variant` задачи главнее |
| `SWARMDECK_ROY_WORKER_UNIT` | имя systemd-unit для кнопки «Перезапустить worker» в панели (`POST /api/roy/worker/restart`); по умолчанию `swarmdeck-roy-worker`. Нужен на узле, где служба называется иначе |
| `SWARMDECK_CACHE_READ_FACTOR` | доля цены input за токены из кеша промпта (по умолчанию `0.1`). На прогоне a14 кеш дал 265 млн токенов против 6 млн свежего input — без учёта расхода занижается в разы |
| `SWARMDECK_SELFREVIEW_DIR` | каталог отчётов недельного self-review (альтернатива `--out-dir`); без него отчёт только артефактом |
| `SWARMDECK_METRICS_TOKEN` | токен scrape для `/metrics` (`api/routes/kpi.py`); обязателен всегда: без токена в конфиге и без `SWARMDECK_METRICS_DISABLED` scrape получает 403 |
| `SWARMDECK_METRICS_DISABLED` | `true` — `/metrics` выключен явно (404); единственный способ отключить метрики без токена |
| `SWARMDECK_WORK_ROOT` | каталог рабочих копий роя для экрана «Копии роя» (`services/roy_copies.py`); по умолчанию `/srv/work`. Сама система его не чистит — только владелец из панели |
| `SWARMDECK_TEST_PYTHON` | интерпретатор для тестового гейта волны (`roy_test_gate`); по умолчанию `/opt/testvenv/bin/python` |
| `SWARMDECK_LOOP_ADVISOR_PROTOCOL` | контракт моста JEV: `classify` (classifier.dev: inputs/labels) или `systemone` (jev-ai.pro: state/questions); пусто — по порту: 12043 → `classify`, иначе `systemone` |
| `SWARMDECK_ROY_CHAT_CONFIRM` | режим подтверждения плана чата Волны 4: `always` (по умолчанию), `never`, `smart`. Явное значение главнее файла настроек |
| `SWARMDECK_ROY_CHAT_POLICY_FILE` | файл policy authority (`0600`, владелец — effective UID backend); по умолчанию `/srv/swarmdeck/state/roy_chat_policy.json`. Каталог файла заранее provisioned: владелец effective UID, ровно `0700`; предки принадлежат root/effective UID, без group/other write и symlinks. Отсутствие самого файла при подготовленном каталоге даёт default `always` без env override; подробности ниже |
| `SWARMDECK_CONDUCTOR_URL` | OpenAI-совместимый мост (loopback, напр. `http://127.0.0.1:12007/v1`) для чата с Главным агентом (`/api/v1/royal/*`). Пусто — чат отвечает «недоступно» |
| `SWARMDECK_CONDUCTOR_MODEL` | Имя модели Главного на этом мосту (нужно вместе с `SWARMDECK_CONDUCTOR_URL`) |
| `SWARMDECK_KEYSCAN_FINDINGS` | путь к журналу находок keyscan (`findings.jsonl`), который читает `GET /api/keyscan/findings` (бот → «🗝 Сканер», `/keys`); по умолчанию `/opt/keyscan/findings.jsonl`. Только чтение, наружу идут лишь masked-поля (без sha256) |
| `SWARMDECK_PARSERS_FINDS` | путь к своду находок парсеров `all-finds.jsonl` для `GET /api/researchers/finds` (бот → «🎁 Находки парсеров», панель → Деньги → «Находки парсеров»); по умолчанию ищется в `researchers/sources/parsers/out/`, затем в старом `researchers/parsers/out/`. Только чтение, `excerpt` дополнительно чистится редактором секретов |
| `SWARMDECK_PARSERS_ROOTS`, `SWARMDECK_ALL_FINDS`, `SWARMDECK_PARSERS_HEALTH`, `SWARMDECK_PARSERS_STALE_SECONDS`, `SWARMDECK_SERVICE_ALERTS` | мониторинг парсеров (`services/swarm_ops.py`, `services/service_check.py`): корни merge через запятую и свод `all-finds.jsonl` (по умолчанию `/var/lib/swarmdeck/parsers/...`), журнал merge `health.jsonl` (`{ts, rows, files, skipped_bad}`), порог тишины в секундах (по умолчанию 14400) и файл стабильных сбоев service_check (по умолчанию `/srv/work/overseer/service-alerts.jsonl`); ошибки чтения не роняют сбор тревог, а без раскладки парсеров на хосте проверка молчит |
| `SWARMDECK_CONDUCTOR_FALLBACKS` | Запасные мосты Главного через запятую: `http://127.0.0.1:12040/v1\|модель,...`; пробуются по порядку, если основной недоступен |
| `SWARMDECK_CONDUCTOR_KEY_FILE` | Файл с ключом моста Главного (права 600). Без него отправляется заглушка — подходит только мостам без проверки ключа |
| `SWARMDECK_SERVICES_FILE` | JSON-реестр служб и мостов для экрана «Службы и мосты» (`GET /api/services`): список `{name, title, health_url}`, только `http` и loopback; образец — `deploy/services.example.json`; без него экран пуст |
| `SWARMDECK_BACKUP_DIR`, `SWARMDECK_BACKUP_DSN_FILE` | суточный локальный бэкап (7 копий): каталог и файл с libpq-строкой роли backup (вместе) |
| `python -m swarmdeck.db.bootstrap --out КАТАЛОГ` | первичная настройка сервера БД и секретов от администратора БД: база, роли, пять отдельных логинов со случайными паролями, ключи и `swarmdeck.env`; каталог 700, файлы 600; существующее не перезаписывается; логин без файла пароля (прерванный запуск) только сообщается, а с `--rotate-missing` получает новый пароль и файл |
| `python -m swarmdeck.doctor` | проверка готовности установки (только чтение, без сети, без секретов в выводе): база и права ролей, версия схемы, пароль владельца, ключи, каталоги, бэкап, очистка, проверка восстановления; код выхода 1 при ошибках |
| `python -m swarmdeck.set_password` | первый пароль владельца и смена (смена гасит сессии); пароль — скрытым вводом или `SWARMDECK_NEW_PASSWORD_FILE` (600, ≥ 10 символов) |
| `SWARMDECK_RETENTION_DSN_FILE` | файл (600) с URL `postgresql+asyncpg://…` логина, входящего в роль `swarmdeck_retention`; включает суточную очистку (`15 5 * * *` UTC): доставленные лента и исходящие старше 30 дней, обычные карточки старше 30 дней (избранное, решения, доказательства избранного остаются). Без файла очистки нет |
| `SWARMDECK_RESTORE_TEST_DSN_FILE` | файл (600) с libpq-строкой роли с правом `CREATEDB` (требует `SWARMDECK_BACKUP_DIR`); включает еженедельную проверку восстановления (`45 4 * * 0` UTC): новейший архив разворачивается во временную БД, числа строк сверяются с записанными в архиве, БД удаляется. Расхождение — сбой job'а |
| `SWARMDECK_MIGRATION_DSN`, `SWARMDECK_MIGRATOR_ROLE` | только для `alembic upgrade head` (и `doctor`): строка подключения логина мигратора и роль, от имени которой создаются объекты (`swarmdeck_migrator`); рабочему процессу не нужны и ему не даются |
| `SWARMDECK_TRUSTED_PROXIES` | адреса обратных прокси через запятую (например `127.0.0.1` для Caddy на том же сервере): только от них принимается `X-Forwarded-For` для определения клиента при блокировке перебора пароля. Пусто — заголовку не верят; **за обратным прокси без этого все клиенты выглядят как один адрес, и любой сканер сети блокирует вход владельца** |
| `SWARMDECK_SERVICE_SOCKET_DIR` | каталог Unix-сокетов канала служб (`hostctl.sock`, права 0600): личность службы задаёт сокет, путей вне `/internal/` на нём нет. Без переменной служебная поверхность закрыта. Для службы `systemd` — `RuntimeDirectory=swarmdeck` (`/run/swarmdeck`) |
| `SWARMDECK_OVERSEER_STATUS_MD` | путь к status.md надзирателя, который читает Главный при планировании (по умолчанию `<ARTIFACT_DIR>/overseer/status.md`) |
| `SWARMDECK_HEARTBEAT_DIR` | каталог пульсов агентов/сторожей/сервисов (единый пульс, читает roy-watch и супервизор); по умолчанию `<SWARMDECK_ARTIFACT_DIR>/heartbeat` |
| `SWARMDECK_ROY_API_BASE`, `SWARMDECK_ROY_NODE_NAME`, `SWARMDECK_ROY_NODE_ID`, `SWARMDECK_ROY_NODE_TOKEN_FILE` | воркер мастер-роя (`services/roy_worker.py`): адрес мастера (loopback/туннель), имя узла, его id и файл токена узла (600). Токен читается только из файла, не из окружения |
| `SWARMDECK_ROY_ZONES`, `SWARMDECK_ROY_WORK_ROOT`, `SWARMDECK_ROY_BASE`, `SWARMDECK_ROY_DIRPREFIX`, `SWARMDECK_ROY_BIN`, `SWARMDECK_ROY_MODEL`, `SWARMDECK_ROY_MAX_AGENTS`, `SWARMDECK_ROY_TIMEOUT` | воркер: зоны через запятую, корень рабочих копий, база для `roy launch`, префикс каталогов агентов, путь к лаунчеру `roy`, модель по умолчанию, жёсткий потолок агентов (0 — авто по RAM/CPU/диску), таймаут `timeout` вокруг агента (`0` — без жёсткого таймаута, watchdog по прогрессу) |
| `SWARMDECK_ROY_POLL_SEC`, `SWARMDECK_ROY_HEARTBEAT_SEC`, `SWARMDECK_ROY_STALE_SEC`, `SWARMDECK_ROY_RETENTION_DAYS`, `SWARMDECK_ROY_API_TIMEOUT_SEC` | воркер: интервал claim, интервал heartbeat, порог watchdog по отсутствию прогресса (по умолчанию 1800 с), срок хранения `.home`/копии (7 дней), таймаут HTTP к мастеру |
| `SWARMDECK_ROY_CGROUPS`, `SWARMDECK_ROY_CGROUP_USER`, `SWARMDECK_ROY_MEMORY_MAX`, `SWARMDECK_ROY_CPU_QUOTA` | воркер: включать transient scope systemd, использовать пользовательский scope (`systemd-run --user`, нужен linger), MemoryMax агента (по умолчанию `3072M`), CPUQuota (по умолчанию `100%`) |
| `SWARMDECK_ROY_FS_ROOT`, `SWARMDECK_ROY_COPY_ROOT` | чтение хоста и копии задач (волна 5): корень просмотра по умолчанию `/`, каталог git-worktree копий по умолчанию `/srv/work/roy-copies` |
| `SWARMDECK_READ_ONLY`, `SWARMDECK_READ_ONLY_REASON` | панель роя (волна 3) только для чтения на время миграций: `1`/`true` включает режим, причина показывается владельцу; при ошибке БД режим включается автоматически (fail-closed) |
| `SWARMDECK_ROY_SCREENS` | список включённых экранов роя через запятую (`monitor,queue,settings,audit`); пусто — все включены, пока БД не скажет обратное |
| `SWARMDECK_NODE_NAME`, `SWARMDECK_NODE_HOST`, `SWARMDECK_NODE_RAM_MB`, `SWARMDECK_NODE_MAX_AGENTS` | локальный узел CHI1 для экрана монитора до появления `roy_nodes`: имя, хост, RAM в МБ, максимум агентов |
| `SWARMDECK_ROY_ARCHIVE_DIR` | каталог месячных архивов `roy-events-YYYY-MM.tar.gz` (волна 6), по умолчанию `<ARTIFACT_DIR>/roy-events-archive` |
| `SWARMDECK_TELEMETRY_ENDPOINT`, `SWARMDECK_TELEMETRY_TOKEN_FILE`, `SWARMDECK_TELEMETRY_TOKEN`, `SWARMDECK_TELEMETRY_INBOX` | телеметрия (волна 6, opt-in): адрес приёмника, файл токена 600, прямой токен только для тестов, каталог JSONL-приёмника; токен не печатается |
| `SWARMDECK_SANDBOX_SOCKET`, `SWARMDECK_SANDBOX_IMAGE`, `SWARMDECK_SANDBOX_WORKROOT`, `SWARMDECK_SANDBOX_CHAIN_FILE`, `SWARMDECK_SANDBOX_NETWORK`, `SWARMDECK_SANDBOX_GATEWAY_URL`, `SWARMDECK_SANDBOX_USER` | роль `coder` в песочнице через службу хоста (hostctl): сокет службы (`/run/swarmdeck/sandbox.sock`), образ с дайджестом, корень рабочих каталогов (абсолютный), JSON с командами CLI-цепочки владельца (`opencode`/`omp`/`zcode`, без секретов), сеть агентов (по умолчанию `swarmdeck-agents`), адрес relay (по умолчанию `http://172.30.0.1:8100`), числовой uid[:gid] владельца каталогов (по умолчанию — пользователь службы). Требует `SWARMDECK_WORKER=1` и работает только без `SWARMDECK_LOCAL_HOST`. Процесс swarmdeck доступа к Docker не имеет: запуск идёт через сокет, а hostctl сверяет образ, сеть и корень каталогов с политикой хоста (`SWARMDECK_HOSTCTL_SANDBOX_SOCKET`, `SWARMDECK_HOSTCTL_SANDBOX_IMAGES`, `SWARMDECK_HOSTCTL_SANDBOX_WORKROOT`, `SWARMDECK_HOSTCTL_SANDBOX_GROUP`) |
| `SWARMDECK_HOSTCTL_SANDBOX_RUNTIME` | runtime Docker для контейнеров coder-песочницы; пусто (по умолчанию) сохраняет `runc`, `runsc` включает gVisor. Hostctl принимает только `""` и `"runsc"`; значение по умолчанию Docker не меняется |
| `python -m swarmdeck.hostctl run\|once\|network\|verify` | проверяющий хоста (от root): сеть агентов Docker `swarmdeck-agents` (internal, `swarmdeck0`, 172.30.0.0/24), правила INPUT (из сети агентов открыт только порт relay 8100), пробы потоков из настоящего контейнера, метрики, профиль пула, открытие `dispatch_ready`. Переменные: `SWARMDECK_HOSTCTL_SOCKET` (путь к `hostctl.sock`), `SWARMDECK_HOSTCTL_STATE_DIR` (поколение сети), `SWARMDECK_HOSTCTL_DATA_DIR` (где мерится диск), `SWARMDECK_HOSTCTL_PROBE_IMAGE` (образ пробы с дайджестом); пример — `deploy/hostctl.env` |
| `python -m swarmdeck.ops backup\|verify\|check-restore` | ручная копия, проверка архива без восстановления, пробное восстановление во временную БД (строки подключения — из тех же переменных, что у службы) |
| `SWARMDECK_HOST`, `SWARMDECK_PORT` | адрес и порт (по умолчанию `127.0.0.1:8000`) |
| `SWARMDECK_APIMAIL_KEY_FILE`, `SWARMDECK_APIMAIL_AUTH_HEADER`, `SWARMDECK_APIMAIL_BASE`, `SWARMDECK_APIMAIL_TIMEOUT_S`, `SWARMDECK_APIMAIL_POLL_S` | читатель apimail для авто-claim (`services/claim_mail.py`): файл ключа admin API (600, по умолчанию `/etc/swarmdeck/secrets/apimail.key`), имя заголовка (по умолчанию `X-Admin-Key`), база API (по умолчанию `https://apimail.drakezakuru.com`), общий таймаут ожидания письма и интервал опроса (180 и 5 с). Без файла ключа — честная `dependency_unavailable` («почта не настроена») |
| `SWARMDECK_CAPTCHA_KEY_FILE`, `SWARMDECK_CAPTCHA_BASE`, `SWARMDECK_CAPTCHA_TIMEOUT_S`, `SWARMDECK_CAPTCHA_POLL_S` | внешний капча-сервис для авто-claim (`services/claim_captcha.py`, capsolver-совместимый API): файл ключа (600, по умолчанию `/etc/swarmdeck/secrets/captcha.key`), база API (по умолчанию `https://api.capsolver.com`), таймаут решения и интервал опроса (120 и 3 с). Каждое решение — через резерв бюджета расходников (scope `consumables`); без файла ключа — `dependency_unavailable` («солвер не настроен») |
| `python -m swarmdeck.ops.claim_load_proxies ФАЙЛ [--apply]` | загрузка пула прокси из JSON `[{host, port, kind, country?, secret_ref?, label?}]`; пароль в адрес не вшивается (как и в API — отказ), авторизация — только через `secret_ref` (имя файла в `/etc/swarmdeck/secrets/proxies/`, 600); без `--apply` — предпросмотр, повторная подача идемпотентна |
| `SWARMDECK_AUTOPILOT_SETTINGS`, `SWARMDECK_SITE_STATUS_FILE` | экран автопилота (`/autopilot`): JSON-файл настроек автопилотов (нет файла — встроенные значения) и снимок статуса сайтового роя с LON1 (по умолчанию `/srv/swarmdeck/data/site-status.json`) |
| `SWARMDECK_HARNESS_AUTOPILOT_FILE` | необязательный путь к JSON-снимку для `GET /api/autopilot/harness`; по умолчанию `/srv/swarmdeck/data/harness-autopilot.json`. Читается при импорте сервиса: изменение пути требует нового процесса backend. Отсутствующий, нечитаемый, повреждённый или превышающий 2 МиБ снимок даёт `available=false`; возраст более 300 с или неизвестное время — `stale=true`. Только чтение статуса: настройка не запускает автопилот или harness-runtime |
| `SWARMDECK_BROWSER_MAX_CONTEXTS` | потолок одновременных контекстов браузера (1–16; иначе из настроек автопилота): защита пула от «десяти задач разом» |
| `SWARMDECK_FINDINGS_DIR` | корень папок находок; иначе `<SWARMDECK_ARTIFACT_DIR>/findings`; оба пусты — папки не ведутся |
| `SWARMDECK_FS_BACKUP_DIR` | каталог резервных копий правок файлов из панели (по умолчанию `/srv/swarmdeck/data/fs-backups`, права 700): копия пишется до замены и адресуется sha256 |
| `SWARMDECK_AGENTS_ROLES_V1` | `0` выключает роли агентов (`services/roles.py`); по умолчанию включены |
| `SWARMDECK_AGENT_INTENT` | `0`/`false`/`off` выключает intent-before-execute в цикле агента (`agents/loop.py`); по умолчанию включено |
| `SWARMDECK_CHAT_COMPACTION` | `0` отключает сжатие истории чата (`services/chat_compaction.py`) — откат без миграции |
| `SWARMDECK_CHAT_CONTEXT_TOKENS` | целевой размер контекста чата в токенах для сжатия; пусто — значение по умолчанию |
| `SWARMDECK_DECISION_HISTORY` | `0` выключает журнал решений (`services/decision_history.py`); по умолчанию включён |
| `SWARMDECK_AGENT_EVENTS`, `SWARMDECK_AGENT_EVENTS_ARCHIVE_DIR` | флаг журнала событий агентов и каталог месячных архивов для `python -m swarmdeck.services.agent_events_archive_cli` |
| `SWARMDECK_KEYSCAN_FULL_DIRS` | каталоги `*.md` с полными значениями ключей для `/api/keyscan/full` (по умолчанию `/opt/keyscan/found:/etc/swarmdeck/secrets/keyscan/found`); права этих каталогов — 600/700, наружу отдаётся только по аутентификации и без кэша |
| `SWARMDECK_KEYSCAN_SCAN3` | путь к валидатору сканера для `/api/keyscan/probe` (по умолчанию `/opt/keyscan/scan3.py`); нет файла — роут отвечает `503 scanner_unavailable` |

### Provisioning policy чата

Контракт `services/roy_chat.py::_policy_directory/_policy_document/read_policy`: установщик заранее создаёт и обеспечивает durability всех родительских каталогов абсолютного пути (без `..`). Непосредственный каталог файла принадлежит effective UID процесса backend и имеет ровно `0700`; каждый проверяемый предок принадлежит root или этому UID и не имеет group/other write. Компоненты пути открываются без следования symlinks. Сам authority-файл и соседний `.lock` — обычные файлы effective UID, ровно `0600`, с одним hard link. GET/PUT не создают недостающие каталоги; GET может создать `.lock` и синхронизирует каталог.

Если отсутствует **только authority-файл**, а каталог подготовлен, `read_policy` возвращает `configured_mode=null`, `revision="1"`, `source="default"`, effective `always` и `editable=true` при отсутствии непустого `SWARMDECK_ROY_CHAT_CONFIRM`. Непустой env override даёт `source="env"`, `editable=false` и определяет effective mode (некорректное значение нормализуется в `always`). Отсутствующий/неподходящий каталог не выдаётся за default snapshot: policy API возвращает `dependency_unavailable`. Legacy `read_mode` отдельно сохраняет fallback `always` при `SwarmError`; это не подтверждение доступности или редактируемости policy API. Receipt подтверждает сохранение file configuration, не её текущую effective-активность при env override. Описание отражает локальный контракт; серверное provisioning и deploy проверяются отдельно.

Согласованные jobs планировщика (`dontdo/guards/scheduler.py`) создаются при старте рабочего цикла для тех, у кого есть обработчик:
напоминание о сроке ключей (`0 9 * * *` UTC), бэкап (`30 4 * * *` UTC, только если заданы переменные бэкапа); обход по профилю
создаётся вместе с профилем (`/api/profiles`).

## BrowserSession C13

`swarmdeck/browser/` задаёт Protocol renderer, `swarmdeck/services/browser.py` — broker для lease-сессий, страниц, операций,
handoff и STOP; тесты используют только синтетический `FakeRenderer`. Реального браузера, renderer, VNC или потокового handoff здесь нет.

## Песочница `coder`

`runtime/containers.py` содержит guard-проверяемую сборку `docker run`, CLI runtime и протокол; тесты используют только `FakeContainerRuntime`. Добавлены sandbox entry point и actuator для C12 lease, результатов и STOP. Настоящий Docker не запускался, образы и внутренняя сеть не подготовлены. `serve.py` не подключает `SandboxActuator`, поэтому роль `coder` в штатном запуске остаётся выключенной.

### Реальный браузер (Э4)

По умолчанию браузерный renderer не подключён. Для явного включения рабочего цикла нужны `SWARMDECK_BROWSER=1` и абсолютный путь `SWARMDECK_BROWSER_SOCKET` к Unix-сокету службы, например `/run/swarmdeck-browser/renderer.sock`; также требуются обычные параметры worker и хранилища артефактов. Без `SWARMDECK_BROWSER=1` роль `browser` не предлагается.

Отдельная служба `swarmdeck-browser` запускает Chrome и ограничивает сетевой egress; API и агент подключаются к ней по Unix-сокету. Правила блокировки внутренних адресов в раннере и systemd-службе обязательны (dontdo B44).
