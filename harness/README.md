# harness

Агентское ядро, CLI и клиенты swarmdeck. Контракт — [КОНТРАКТ-ПОВЕДЕНИЯ.md](../docs/harness/КОНТРАКТ-ПОВЕДЕНИЯ.md).

## Harness-first: поверхности продукта

Продукт — харнесс, не дашборд. [`src/harness/surfaces.py`](src/harness/surfaces.py) фиксирует контракт
поверхностей (`harness surfaces [--json]` — его CLI-представление):

| Поверхность | Уровень | Вход | В OSS |
|---|---|---|---|
| `cli` | primary | `harness run` | да |
| `tui` | primary | `harness chat` | да |
| `web` | optional (тонкий: status/review/steer) | идентификатор `optional://harness/web` | опционально |
| `panel` | internal (fleet view) | `internal://swarmdeck/panel` | нет, external |

Основной интерактивный вход — `harness chat`; headless — `harness run`.
`harness surfaces [--json]` работает без конфига и сервера. Запись web в манифесте
описывает границу опционального клиента, а не запущенный сервер или URL для браузера.
Большая SwarmDeck-панель — приватный internal fleet view и в OSS-дерево не входит. Контракт проверяют
`tests/test_harness_first_surfaces.py` (чистые инварианты + настоящие CLI/TUI-входы).

## Установка ядра и CLI (Python 3.11+)

Команды ниже выполняются **из корня snapshot swarmdeck**, где рядом лежат
`harness/`, `backend/` и `dontdo/`. Ядро/CLI используют стандартную библиотеку;
backend для их установки и справки не нужен. Указывайте локальный путь или wheel,
чтобы устанавливать именно этот проект.

```bash
python3.11 -m venv .venv/harness-core
.venv/harness-core/bin/python -m pip install ./harness
.venv/harness-core/bin/harness --help
.venv/harness-core/bin/harness surfaces
.venv/harness-core/bin/harness chat --help
```

`pip install ./harness` — обычная non-editable установка. Для разработки ядра:

```bash
.venv/harness-core/bin/python -m pip install -e './harness[dev]'
.venv/harness-core/bin/python -m pytest -c harness/pyproject.toml harness/tests \
  -m 'not server_deps and not live_eval' -q
```

`dev` содержит pytest. `browser` отдельно добавляет Playwright; для живого браузера
нужны также его browser binaries. Для живого SSH/rsync transport нужны системные
`ssh` и `rsync`; справка и mock-тесты их не запускают.

```text
harness run --mode careful --task "..." [--config config.toml]
harness run --mode careful --resume <session> [--config config.toml]
harness handoff <session> [--config config.toml] [--json]
harness plan ingest --root DIR [--root DIR]... [--out FILE] [--json] [--gate-all|--gate-none]
```

`harness plan ingest` — детерминированное разложение план-доков в backlog-задачи.
В этом checkout нет каталога `harness/docs/ПЛАНЫ`, который CLI ищет по умолчанию:
укажите существующий каталог через `--root` (можно несколько раз).
Извлекает этапы, нумерованные пункты и чекбоксы, дедуплицирует по нормализованному
заголовку, крупные и явно помеченные (`owner-gate`) задачи направляет владельцу.
Пакет имеет строгую схему и digest; повторная запись в `--out` при неизменных
исходниках не меняет файл. Сеть и модель не используются.

## NextGen: подготовка одной offline provider-задачи

`python3 -B -m sqwidix.nextgen_provider_cli prepare-once` собирает **действующие
входы** для одного уже известного литерального содержимого файла, а не шаблон
чек-листа и не интерпретатор произвольной цели. Пример:

```bash
python3 -B -m sqwidix.nextgen_provider_cli prepare-once \
  --fixture-root /private/offline/source \
  --branch impl/nextgen-provider-loopback \
  --program-id provider-loopback-test --task-id provider-task \
  --target harness/tests/nextgen_provider_live_example.txt \
  --content $'точное содержимое файла\n' \
  --base-url http://127.0.0.1:18080/v1 --model mock-primary \
  --key-file /private/offline/primary.key \
  --seconds 30 --output-dir /private/offline/input --state-dir /private/offline/state
```

Вместо `--fixture-root` можно явно выбрать `--source-repository`: существующий
канонический private prebound Git root с нужной non-default веткой и чистым,
включая ignored, состоянием. `--fixture-root` должен быть новым каталогом; команда
создаёт в нём ровно один реальный commit с benign seed и committed
`.nextgen-prebound-root.json`, затем получает HEAD/tree из Git. Маркер содержит
`fixture=false`, потому что далее используется обычный **non-fixture provider
intent**. Это не `load_fixture_config`: отдельная deterministic-fixture authority
не выдаётся, и `model_verified` остаётся `false`.

URL обязан быть literal loopback HTTP, model задаётся явно и не выводится из River
profile. Для `key_file` проверяются только canonical path/UID/type/link/mode/size;
содержимое ключа и live ACK preparation не читает. Единственный prepared
`decision_ref` — `offline:loopback-mock:pass`, без fallback/retry/resume и без
`max_tokens`. Бюджет остаётся существующим: заданные seconds (по умолчанию 30),
4 steps, 1 cycle.

В dedicated `--output-dir` атомарно/эксклюзивно создаются `composition.json`,
`harness.toml` и canonical `prepare-report.json` (`0600`, каталог `0700`). Пути
source/output/state должны быть абсолютными, каноническими и непересекающимися.
State на этом этапе не создаётся. Report содержит source HEAD/tree, config/route
и target hashes и modes, но не task body и не секреты. `provider_calls=0`,
`credentials_read=false`, live admission не выдан и provider/model readiness не
заявляется. Точный replay сравнивает все bytes и не делает новый commit; частичные,
изменённые или конфликтующие outputs не перезаписываются и не чинятся молча.

Далее используются обычные публичные команды с этими файлами: `validate` (ноль
provider calls), `run-offline` (только объявленный loopback mock),
`inspect-once`, затем `integrate-once` без `--apply` для чтения. Применение reviewed
candidate требует нижеописанного отдельного `--apply`. Для live/provider сценария
нужен отдельный существующий owner-ACK flow; preparation его не создаёт и не
подтверждает живую модель.

### NextGen: proposal для будущего live owner ACK

`prepare-live-once` использует тот же bounded compositor, но не offline fixture и не
live admission. Все маршрутные значения выбирает владелец: model/base URL/key file не
наследуются из River identity или ambient profile. Секунды ограничены `0.001..30`;
steps/cycles и существующие call entitlements не меняются.

```bash
python3 -B -m sqwidix.nextgen_provider_cli prepare-live-once \
  --source-repository /private/live/source \
  --branch impl/nextgen-owner-choice \
  --program-id owner-program --task-id owner-task \
  --target artifacts/exact.txt --content $'точное содержимое\n' \
  --base-url "$OWNER_BASE_URL" --model "$OWNER_MODEL" \
  --key-file "$OWNER_KEY_FILE" --seconds 30 \
  --output-dir /private/live/proposal --state-dir /private/live/state \
  --upstream-base-sha "$OWNER_UPSTREAM_SHA" \
  --upstream-base-tree "$OWNER_UPSTREAM_TREE" \
  --proposal-ack-id owner-proposal-001 \
  --proposal-ack-path /private/live/future-ack/owner.json
```

Source должен уже существовать как canonical private `0700` non-fixture prebound root.
Его настоящий HEAD обязан иметь указанный upstream SHA единственным родителем, его
tree должен совпадать с указанным upstream tree, а единственной Git-дельтой между
родителем и HEAD — обычный canonical `.nextgen-prebound-root.json` с точными
root/program id и `fixture=false`. Проверяется только эта реальная Git-lineage, а не
публичная upstream-аутентичность имени. Marker не создаётся и не становится ACK.

Команда пишет `composition.json`, `harness.toml` и отдельный формат report
`nextgen.provider-live-proposal.v1` в dedicated private output по тем же правилам
`0600`/`0700` и exact replay. `offline=false`, `ready_for_owner_ack=true` появляется
только после проверок, при этом `live_admission_granted=false`, provider/model
readiness не проверены, calls/state/candidate/ACK не создаются. Key file проверяется
только по metadata; его bytes и future ACK не читаются. Существующий ACK path,
пересечения с source/output/state, resume/fallback/pair/token/profile/config aliases
отклоняются.

Report содержит настоящий `_ack_command`: `run-once --composition … --harness-config …
--state-dir … --live-ack …`, digest и ограничения всех полей будущего ACK, но nested
contract сам не является ACK. Обычный `validate` возвращает `live-ack-required` без
provider calls или secret resolution. Spending run возможен только после отдельного
решения и настоящего ACK владельца; proposal/ack id/path сами разрешения не дают.

Литеральная задача остаётся write→finish: две JSON-реплики/действия помещаются в
существующие два builder calls. Обычная последовательность read→targeted write→finish
требует три builder replies и в этот allowance не помещается; наличие read в списке
разрешённых инструментов не является доказательством read/write выполнения.

Ниже `integrate-once --apply` применяет reviewed candidate только при соблюдении
его существующего инварианта non-group/other-writable target; для checkout в shell
с более широким umask используйте обычный `umask 022` до run/apply, как и в
существующих owner-integration fixtures.

## NextGen: owner integration reviewed candidate

`python3 -B -m sqwidix.nextgen_provider_cli integrate-once` сначала только читает
уже принятый detached candidate. Нужно явно указать `--composition`, `--state-dir`,
`--destination` (канонический исходный prebound repository) и `--branch`
(не `main`/`master`). Без `--apply` Git, SQL, outbox и owner receipt не меняются.

Только явный вызов доверенным локальным оператором с `--apply` выполняет один
`git merge --ff-only` точного reviewed candidate. Этот CLI-жест владельца не
является криптографической аутентификацией и не возникает из вывода модели или
child/provider. Маршрут не принимает `--live-ack`/`--resume`, не читает live ACK,
не разрешает credentials и не вызывает provider/model/catalog.

Исторические review/outbox records остаются неизменными. Отдельный canonical
owner-integration outcome в private state (`0700`/`0600`) фиксирует candidate,
review, до/после HEAD/tree и target hash; `model_verified` всегда `false`.
Повтор безопасен только при полном совпадении Git и успешного receipt. После
мутации при ошибке проверки/receipt результат — `applied_receipt_unconfirmed`,
без автоматического rollback или повторного Git mutation.

## Проектные команды CLI

```bash
harness init --workdir ./project
# Настройте [model] в ./project/harness.toml для локального запуска.
harness run "Проверить проект" --workdir ./project --offline --mode careful --json
harness status --workdir ./project --json
harness status --workdir ./project --all
harness review --workdir ./project -o report.md
harness cancel --workdir ./project --last --reason "остановка владельцем"
```

`init` сохраняет существующий `harness.toml`, если не указать `--force`. В
инициализированной папке `--workdir` можно опустить. `--config` имеет приоритет;
при указанном `--workdir` относительные `workspace.root` и `session.dir`
разрешаются от рабочей папки, а не от пути к конфигу.

`run` принимает позиционную задачу, `--task`, stdin (в том числе через `-`) или
`--resume SESSION`. Для обычного локального запуска и возобновления задайте
`--mode careful` или `--mode ultra`. `run --json` пишет события JSONL, а `init/status/review/cancel
--json` — по одному объекту. Диагностика идёт в stderr; ошибки синтаксиса выводит
`argparse`. После разбора аргументов ошибки запуска (например, пустая задача
или отсутствующая конфигурация) в JSON-режиме дают событие `error`. Коды ядра:
`0` — успех, `1` — неполный/остановленный запуск, `2` —
ошибка аргументов, конфигурации или неизвестная сессия, `4` — ошибка доступа к
файлу отчёта, `130` — прерывание. Серверный `run` сохраняет существующие коды API.

Для локальной работы с файлами проекта можно явно настроить резервную модель.
Режим доступен в локальных `run` и `chat`. Агенты в этом режиме используют
инструменты проекта, а веб-поиск и браузер отключены.

```toml
[model.fallback]
base_url = "http://127.0.0.1:12041/v1"
model = "local-backup"
timeout = 20
# key_file = "/path/to/backup-provider.env"
# input_usd_per_mtok = 0.0
# output_usd_per_mtok = 0.0
```

После временного сбоя Harness пробует второй маршрут один раз с текущим
контекстом. Следующий ход начинает с маршрута, который ответил. При ошибке доступа
или истёкшем дедлайне переключения нет. Если первый провайдер мог учесть расход без
возврата статистики, лимит токенов или денег останавливает переключение.

Отдельную модель для коротких поручений на чтение можно включить независимо
от резервной. Дочерние агенты `researcher` получают эту модель, а корень и
исполнители `coder` сохраняют свои маршруты. Расход учитывается по тарифу
каждой модели в общем бюджете сессии. Этот параметр тоже включает режим работы
с файлами проекта.

```toml
[model.mini]
base_url = "http://127.0.0.1:12042/v1"
model = "local-mini"
timeout = 15
```

`status` показывает незавершённые локальные сессии по журналу, а не по списку PID;
`review [SESSION]` читает отчёт выбранной или последней сессии. `cancel SESSION`
или `cancel --last` запрашивает кооперативную остановку локального `run`: начатый
вызов может завершиться, но ответ модели не исполняется после обнаружения отмены.
Журнал сохраняется; отменённую сессию нельзя возобновить через `run --resume`.
Для серверных задач используйте `harness sessions status|show|cancel TASK_UUID`.
## Прогресс-отчёт во время долгой задачи

Корневой агент раз в ~10 минут шлёт короткое сообщение «что делаю / зачем»:
в чат — через `[notify]`, в панель — записью `progress_heartbeat` в журнал сессии
(observer доставляет событие наружу). Интервал меняется `[heartbeat] interval_s = 600`
(`"off"` выключает). Пока модель или инструмент занят, отчёт подтверждает текущее
действие не чаще одного раза за интервал; пропущенные отчёты не догоняются пачкой.

`harness handoff <session> --json` читает терминальную квитанцию без вызова модели.
Если процесс прерван (в том числе `SIGKILL`), первое чтение или новый запуск той же
сессии проверяет блокировку и сохраняет `died/unknown`, если для попытки нет квитанции.
Живая попытка возвращает «сессия занята», а не предыдущий статус. `handoff.jsonl` —
история квитанций, `handoff.json` — статус корня. Перед `harness run --resume <session>`
используйте тот же конфиг и сверяйте файлы и журнал: действия после чекпоинта могли
уже выполниться. ACK относится к записи квитанции, а не к сверке действий или расходов.

## Отчёты о поломках (breakage reporting)

Надзиратели и ревьюеры не молчат: поломка ребёнка/ревьюера превращается в
actionable запись `breakage_report` в журнал сессии (причину/деталь/действие
видит observer панели); уведомление владельцу в чат остаётся за фатальными
ошибками корня — упавший ребёнок владельца не спамит.

`harness.breakage_report.BreakageReport` строит отчёт из трёх обязательных
частей (`cause`, `detail`, `action`); пустые части заполняются явными
заглушками, секреты вырезаются, поля ограничены по длине.
`BreakageReporter(publish, journal)` публикует отчёт с идемпотентностью по ключу
(повтор того же сбоя не дублируется), ограниченным retry и таймаутом внутри
`Notifier.send`. Сбой получателя не роняет запуск и фиксируется в journal
`delivered=False` и счётчике `delivery_failures`. Методы `report(...)`,
`require(...)` и контекст `guard(...)` — точки входа для надзирателей/ревьюеров;
исключение из `guard` не глотается.

## Полный offline/persistence test env (Python 3.12+)

`test_offline_worker.py` использует существующие WIRE DTO backend,
`test_persistent_worker.py` — его ORM/services и SQLite. Для полного набора нужны:

- `harness[dev,backend-test]`: pytest и **aiosqlite** (async SQLite driver);
- `backend[dev]` **из того же snapshot**: все runtime dependencies из
  `backend/pyproject.toml` (включая pydantic, SQLAlchemy asyncio, asyncpg/psycopg,
  alembic, FastAPI/httpx) и dev plugins pytest-asyncio, pytest-timeout, ruff;
- локальный `dontdo/` (`swarmdeck-dontdo`) **из того же snapshot**.

Python minimum ядра остаётся 3.11; backend и dontdo требуют 3.12+. Extra
`backend-test` добавляет тестовые инструменты, но намеренно не скачивает пакет
`swarmdeck` по имени с публичного индекса. pip не применяет `[tool.uv.sources]`
из backend автоматически: передавайте оба локальных проекта явно в одной установке.

```bash
python3.12 -m venv .venv/harness-full
.venv/harness-full/bin/python -m pip install \
  './harness[dev,backend-test]' './backend[dev]' ./dontdo
.venv/harness-full/bin/python -m pytest -c harness/pyproject.toml harness/tests \
  -m 'not live_eval' -q
```

Offline-тесты используют fake-модель и SQLite, без ключей и PostgreSQL. Живые
проверки требуют отдельного opt-in и не входят в offline-приёмку. Результат
снимка `HARNESS-20261022-EXTRA` (**213 passed / 22 failed** на Python 3.13.16 /
SQLAlchemy 2.1.4; ошибки `KeyError: <class 'object'>` в fixture
`test_persistent_worker.py`) исторический и не является текущим статусом fixture.

В этом checkout нет `backend/uv.lock`. `backend/pyproject.toml` и
`harness/pyproject.toml` задают диапазоны, а не точный набор версий. Для
воспроизведения своего прогона сохраните фактически установленные версии
(например, вывод `python -m pip list --format=freeze` из подготовленного venv)
вместе с идентификатором снимка. Версии прошлой приёмки с wheel приведены в
[приёмке v0.0.3](../docs/sqwidix-v0.0.3/ACCEPTANCE-EVIDENCE.md).

## Проверка установленного wheel вне checkout

Дистрибутив теперь называется `sqwidix`; после установки доступны команды
`sqwidix` и `harness`. Для обновления venv со старым дистрибутивом `harness`
предпочтительно создать новый venv и установить wheel `sqwidix`: pip считает
дистрибутивы разными проектами, хотя их файлы и entry points пересекаются.
Папки проектов и проектные файлы конфигурации при этом не перемещаются.

Один раз подготовьте собственные venv и wheel. Во время обычного pytest новый
`test_installed_package.py` ничего не скачивает/не устанавливает и не меняет venv.
Без переменных ниже он пропускает только две установочные smoke-проверки.
Примеры ниже не требуют `flock`; для общего сервера см. отдельный раздел ниже.

```bash
ROOT="$PWD"
PY=python3.13
mkdir -p .venv/package-check/wheels
"$PY" -m venv .venv/package-check/build
.venv/package-check/build/bin/python -m pip install \
  build 'setuptools>=69' wheel
for project in harness dontdo backend; do
  .venv/package-check/build/bin/python -m build \
    --wheel --no-isolation --outdir "$ROOT/.venv/package-check/wheels" "$project"
done
"$PY" -m venv .venv/package-check/core
.venv/package-check/core/bin/python -m pip install --no-index \
  .venv/package-check/wheels/sqwidix-0.0.4-py3-none-any.whl
"$PY" -m venv .venv/package-check/full
.venv/package-check/full/bin/python -m pip install \
  '.venv/package-check/wheels/sqwidix-0.0.4-py3-none-any.whl[dev,backend-test]' \
  '.venv/package-check/wheels/swarmdeck-0.0.532-py3-none-any.whl[dev]' \
  .venv/package-check/wheels/swarmdeck_dontdo-0.0.532-py3-none-any.whl
HARNESS_INSTALLED_PYTHON="$ROOT/.venv/package-check/core/bin/python" \
HARNESS_BACKEND_INSTALLED_PYTHON="$ROOT/.venv/package-check/full/bin/python" \
  .venv/package-check/full/bin/python -m pytest -c harness/pyproject.toml \
  harness/tests/test_installed_package.py harness/tests/test_config_cli.py -q
```

Smoke subprocesses удаляют `PYTHONPATH`/`PYTHONHOME`, отключают user site и
создают cwd во внешнем временном каталоге. Проверяются console entry point,
`--help` всех существующих команд/подкоманд, импорты CLI/TUI/sync, отсутствие
backend в core venv и отдельно импорты offline/persistent workers с backend.
Provenance-проверка требует non-editable wheel-install и расположение импортов
внутри соответствующего venv. Перед новой проверкой пересоберите wheel после правок.

## Опционально: общий сервер и `flock`

На общем стенде build/install и полный harness можно сериализовать через `flock`
(если он установлен); лёгкий целевой pytest можно запускать отдельно. На обычной
машине используйте команды выше без блокировки.

Родительский каталог lock-файла создаётся явно. По умолчанию это пользовательский
state-каталог; для нескольких пользователей/checkout задайте `HARNESS_LOCK_DIR`
одним и тем же абсолютным путём, доступным всем участникам для записи, включая
сам lock-файл. Разные lock-файлы не обеспечивают общую очередь.

```bash
(
  LOCK_DIR="${HARNESS_LOCK_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/swarmdeck/test-gate}"
  mkdir -p "$LOCK_DIR" || exit 1
  LOCK="$LOCK_DIR/heavy.lock"
  flock -x "$LOCK" .venv/harness-full/bin/python -m pytest \
    -c harness/pyproject.toml harness/tests -m 'not live_eval' -q
)
```

Для build/install используйте ту же настройку каталога и префикс `flock -x "$LOCK"`
перед соответствующей командой выше вместо pytest. `flock` создаёт lock-файл,
но не его родительский каталог; ошибка `mkdir` останавливает этот пример.

Не проверено вживую: реальная модель, мост JEV, Telegram, Playwright-браузер, поиск (нужны ключ/сеть/решение владельца).

## Gate распределённого планировщика

Из `harness/`: `PYTHONPATH=src python -m harness.distributed gate --keep`.
Команда печатает результаты и путь к изолированным SQLite/Git worktree.
Gate требует Linux и Git, но не требует ключей, сети или запущенного SwarmDeck.

Точки подключения: `DistributedOrchestrator.submit/heartbeat/tick/cancel`,
`measure_linux_node` для метрик Linux-хоста, `node_executors` для диспетчеризации
по узлам. Heartbeat должен обновляться чаще TTL реестра, tick — чаще TTL lease.
Узел без зарегистрированного executor не получает работу. Штатные
`ManualExecutor` и `ThreadedExecutor` выполняют доверенный runner локально;
отмена потоков кооперативная, через `TaskContext.cancelled()` и fencing записей.
`ProcessExecutor` запускает настроенную оператором команду (абсолютный argv,
без shell и без наследования секретов) только после выделения слота. При отмене
убивает и дожидается лидера своей группы процессов; это не sandbox и не
контроль демонов после аварии координатора. `metrics()` считает процессы, а
`ScalingReport` — слоты.

SQLite WAL должен оставаться локальным для координатора. Gate проверяет
перенос checkpoint и файлов, записанных через `TaskContext.write_file`, между
двумя Git worktree и процессами одного хоста. `TaskSpec.git_commit` закрепляет
полный Git object ID; управляющая сторона задаёт доверенный `git_repository`.
Переносятся только явно сохранённые файлы, не произвольный dirty tree.
`PullExecutor` — порт координатора для аутентифицированного транспорта:
`observe/claim/heartbeat/checkpoint/complete`. `Assignment.materialize` строит
worktree на стороне worker без SQLite. Сетевой транспорт и wiring штатного
backend-воркера этим портом не предоставляются.
`claim_effect` дедуплицирует запись в SQLite, но не атомарен с внешним API:
внешней операции нужен собственный idempotency key или сверка результата.

## Два режима одного бинаря

**Local-first (`harness local`)** — полный standalone-рантайм на ПК без сервера.
Профиль создаётся локально и не содержит `[server]`, `[owner]` и облачных ключей:

```bash
harness local init --config ./harness-local.toml --workspace ./work --sessions ./sessions
harness local doctor --config ./harness-local.toml
harness local run --mode careful --task "..." --config ./harness-local.toml
```

Команда `init` идемпотентна: повтор не меняет файлы, а при расхождении сохраняет
пользовательскую правку (перезапись — только с `--force`). `doctor` отдельно
проверяет отсутствие сервера/владельца и облачных ключей, границы каталогов и
loopback-адреса модели/JEV.

**Server self-install (`harness self-install`)** — установка воркера, рантайма и
skills на уже существующий сервер по локальному SSH-ключу (0600) и IP с закреплённым
отпечатком host-ключа. Cloud auto-provisioning в v1 не реализован.

```bash
harness self-install plan   --host <IP> --user <USER> --workspace /srv/harness \
  --fingerprint 'SHA256:...' --key-file ~/.ssh/id_ed25519 --known-hosts ~/.ssh/known_hosts
harness self-install apply  --host <IP> ...       # квитанция содержит install_id
harness self-install verify --host <IP> ... --install-id <ID>
harness self-install rollback --host <IP> ... --install-id <ID>
```

На сервере нужны Linux, Python 3.11+, доступный `systemd --user` и выделенный
каталог, доступный SSH-пользователю на запись. Используйте отдельного непривилегированного
пользователя. Для работы после выхода из SSH его user manager должен оставаться
активным. Python-модули runtime, конфиг, unit, стартовый скрипт и skills доставляются
по SSH; `pip`, предустановленный `harness` и облачные ключи не нужны. Модель и
JEV предоставляются локально, адреса задаются при `plan`/`apply` как в `local init`.

Чтобы отправить задачу, атомарно переименуйте подготовленный UTF-8 файл в
`queue/pending/<уникальный-id>.txt` на сервере. Один воркер забирает его в `running/`
и переносит задачу и `.log` в `finished/` или `failed/`. После аварийного завершения
файлы в `running/` остаются для ручной сверки и не проигрываются повторно.

Повторный `apply` проверяет sha256 и активность службы без записи. Установка
пишет квитанцию до загрузки; по её ID можно откатить и прерванное обновление.
Откат восстанавливает содержимое и права изменённых файлов, удаляет добавленные,
не трогает очередь и отказывается затирать обнаруженные правки пользователя.
Для перехода на другой манифест сначала откатите текущий; не запускайте несколько
установщиков одновременно на один каталог. Все SSH-вызовы ограничены таймаутом.
