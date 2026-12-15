# Sqwidix

Sqwidix — локальный агент для работы с кодом. Он состоит из трёх частей:

| Часть | Каталог | Что это | Лицензия |
|---|---|---|---|
| Агентское ядро и CLI | [`harness/`](harness/) | пакет `sqwidix`: цикл агента, инструменты, сессии, JEV, команды `sqwidix` и `harness`; только stdlib | MIT |
| Удалённый слой | [`harness-remote/`](harness-remote/) | пакет `sqwidix-remote`: плагины CLI `sidecar` (для Desktop), `web`, `server`, `sync`, `handoff`, `parity` | MIT |
| Desktop | [`harness-app/`](harness-app/) | Sqwidix Electron: разговор, панель цикла и рабочая папка поверх того же движка `sqwidix` | AGPL-3.0-or-later |

Desktop работает только на Electron (Tauri удалён в `0.1.4.0.7`). В этом же репозитории живёт сервер swarmdeck (`backend/`, `panel/`, `deploy/`). Его правила — в [`backend/AGENTS.md`](backend/AGENTS.md).

## Установка

### Ядро и CLI

Нужен Python ≥ 3.11. Внешних зависимостей у ядра нет: в `harness/pyproject.toml` стоит `dependencies = []`.

```bash
python3 -m venv .venv
.venv/bin/pip install ./harness                    # команды sqwidix и harness
.venv/bin/pip install ./harness ./harness-remote   # плюс sidecar, web, server, sync
```

Для разработки: `pip install -e './harness[dev]' -e ./harness-remote`.

### Desktop

Workflow [`release-desktop.yml`](.github/workflows/release-desktop.yml) собирает Linux `.deb` для amd64 и arm64 и прикладывает их к релизу `v<версия>` на странице Releases репозитория. Движок `sqwidix` уже лежит внутри пакета.

```bash
sudo apt install ./Sqwidix-Electron-<версия>-linux-amd64.deb
```

## Быстрый старт

```bash
cd my-project && git init     # проект — корень git (или любая папка)
sqwidix init                  # harness.toml, .harness/project.json, .harness/sessions (0700)
$EDITOR harness.toml          # [model] base_url и model OpenAI-совместимого провайдера
sqwidix doctor                # какой конфиг выбран и почему, модель, ключи 0600; итог — последней строкой
sqwidix run "Исправь функцию add в hello.py"
sqwidix run --non-interactive --approval ultra "Добавь тест для add"
sqwidix chat                  # интерактивный терминал: /help, /btw, /status, /undo, /queue
```

Все команды, кроме `init`, ищут конфиг одинаково. Сначала `--config`, затем `--workdir`, затем `harness.toml` или `.harness/config.toml` от текущей папки вверх до корня git, затем глобальный конфиг.

## 9 core-команд

| Команда | Назначение |
|---|---|
| `sqwidix run` | Запустить или возобновить задачу headless (`-` или пусто — промпт из stdin) |
| `sqwidix chat` | Интерактивный терминальный режим (REPL) |
| `sqwidix sessions` | Список, просмотр, карточка итога (`card`), resume, fork и rewind сессий |
| `sqwidix status` | Сессии проекта: активные или все |
| `sqwidix cancel` | Отметить локальную сессию отменённой |
| `sqwidix plan` | Планы: backlog (`ingest`) и зоны (`split`/`run`) |
| `sqwidix doctor` | Диагностика конфига, ключей 0600, модели, JEV и SSH |
| `sqwidix init` | Инициализировать проект в рабочей папке |
| `sqwidix surfaces` | Манифест поверхностей: CLI/TUI, web, панель |

Остальные команды (`review`, `compare`, `plugins`, `recipe`, `skills`, `config`, `code-search`, `cron`, `acp`, `cycle` и другие) — расширения ядра. `sidecar`, `web`, `server`, `sync` приходят из `sqwidix-remote`. Полный список выводит `sqwidix --help`.

## Режимы: `--approval` и `--phase`

У `run` и `chat` одинаковые флаги:

- `--approval {careful,smart,ultra,always,never}` — когда спрашивать подтверждение. По умолчанию `careful`: агент спрашивает перед изменениями. `smart` и `ultra` разрешают рутину внутри рабочей папки без вопросов. `never` допускается только вместе с `run --unsafe-auto`.
- Пол безопасности (запись вне рабочей папки, секреты) не снимает ни один режим. В `--non-interactive` отказ пола возвращается модели наблюдением `denied: …`. После `limits.denied_in_row` отказов подряд (по умолчанию 2) сессия останавливается с `permission_required`.
- `--phase {plan,build,architect,act}` — фаза сессии. `plan` и `architect` только читают и пишут plan-файл, `build` и `act` исполняют (по умолчанию).
- `--mode` — устаревший алиас. Он раскладывается на оба флага и один раз печатает предупреждение `deprecated`.
- `chat --intake {off,careful,ultra}` — интервью перед задачей. По умолчанию выключено и не зависит от `--approval`.

## Правило A20

Бюджеты задаются только временем (`seconds`) и шагами (`steps`/`cycles`): лимитов на токены нет, `max_tokens` провайдеру не отправляется.

## Документация

- [`docs/README.md`](docs/README.md) — индекс: таблица версий и остальные каталоги docs.
- [`docs/PLAN-QUEUE.md`](docs/PLAN-QUEUE.md) — очередь версий, статусы и протокол продвижения.
- [`CHANGELOG.md`](CHANGELOG.md) — изменения по версиям.
- [`AGENTS.md`](AGENTS.md) — правила для агентов и участников, которые меняют Sqwidix.
- [`dontdo/`](dontdo/) — границы и журнал отказов.

## Проверки

Полные сьюты идут в CI ([`acceptance.yml`](.github/workflows/acceptance.yml), [`nightly.yml`](.github/workflows/nightly.yml)) или на VPS. Локально тесты запускают точечно:

```bash
cd harness && python -m pytest -q tests/test_v0145_cli_smoke.py   # CLI-smoke на mock-провайдере, без сети
./checks/run_cli_smoke.sh                                         # то же с бюджетом 60 с
./scripts/check-docs && python3 scripts/secret_scan.py && python3 scripts/rename_guard.py \
  && python3 scripts/gen_secret_paths.py --check && python3 scripts/unwired_guard.py
```

## Лицензии

- `harness/` (ядро, пакет `sqwidix`) — **MIT** ([`harness/LICENSE`](harness/LICENSE)).
- `harness-remote/` (пакет `sqwidix-remote`) — **MIT** ([`harness-remote/LICENSE`](harness-remote/LICENSE)).
- `harness-app/` (Desktop) — **AGPL-3.0-or-later** ([`harness-app/LICENSE`](harness-app/LICENSE)). Так решил владелец (Q2, 2026-12-15, [PLAN 0.1.4.5](docs/sqwidix-v0.1.4.5/PLAN.md#решения-владельца-2026-12-15-по-рекомендациям)). Перевести Desktop на MIT можно только отдельным решением.
- `backend/` — **AGPL-3.0-or-later** ([`backend/LICENSE`](backend/LICENSE)).

Подробности и происхождение ролей — в [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
