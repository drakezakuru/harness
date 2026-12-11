# shots/ — источники сравнительных материалов

Все файлы сняты/скопированы 11.12.2026 в слоте `0.1.3.6`. Ничего не дорисовывалось и не
перефразировалось задним числом; у каждого файла указан точный источник.

## Наши экраны (машинный capture, без модели)

Рецепт (из корня worktree `0136/work`):

```bash
PYTHONPATH=harness/src python3 -c "import sys; sys.argv=['sqwidix','<команда>']; from sqwidix.cli import main; main()"
```

| Файл | Команда | Что видно |
|---|---|---|
| `ours-surfaces.txt` | `sqwidix surfaces` | контракт поверхностей: cli/tui primary, web optional, panel internal |
| `ours-help.txt` | `sqwidix --help` | список команд верхнего уровня |
| `ours-run-help.txt` | `sqwidix run --help` | флаги headless-прогона |
| `ours-cycle-help.txt` | `sqwidix cycle --help` | подкоманды цикла (snapshot/diff/rollback/rewind-points/ls/stop-all/export) |
| `ours-sessions-help.txt` | `sqwidix sessions --help` | подкоманды сессий (list/show/export/resume/fork/archive/status/events/steer/pause/unpause/cancel) |
| `ours-status-help.txt` | `sqwidix status --help` | статус локальных сессий |

Это текстовые capture, не скриншоты: живой прогон модели в слоте запрещён, а TUI требует терминала.
Ничего не выдумано — файлы получены запуском CLI (код 0 у всех шести).

## SWE-agent (клон `3ea751c087f32b16e039a2233dd6eefecef325d5`, MIT)

| Файл | Источник в клоне |
|---|---|
| `swe-agent-config-default.yaml` | `config/default.yaml` (69 строк, полная копия) |
| `swe-agent-docs-aci.txt` | `docs/background/aci.md`, строки 1–40 (принципы ACI: линтер, viewer, поиск, пустой вывод) |
| `swe-agent-com-latest-fetch.txt` | `https://swe-agent.com/latest/`, WebFetch 11.12.2026: цитаты о «superseded by mini-swe-agent», maintenance-only, SWE-bench-заявлениях, фичах |

## mini-swe-agent (клон `04d809ceab9df28f9adaed044884180159172930`, MIT)

| Файл | Источник в клоне |
|---|---|
| `mini-default-agent.py` | `src/minisweagent/agents/default.py` (190 строк, полная копия ядра) |
| `mini-config-default.yaml` | `src/minisweagent/config/default.yaml` (170 строк, полная копия: промпты, observation-шаблон, format_error_template) |
| `mini-README-excerpt.txt` | `README.md`, строки 19–56 (заявления «100 lines», «>74% SWE-bench verified», «no tools other than bash», линейная история, subprocess) |
| `mini-swe-agent-com-latest-fetch.txt` | `https://mini-swe-agent.com/latest/`, WebFetch 11.12.2026: цитаты о 74%, 100 строках, линейной истории, окружениях |
| `mini-control-flow-fetch.txt` | `https://mini-swe-agent.com/latest/advanced/control_flow/`, WebFetch 11.12.2026: шаг цикла, format errors (порог 3), step/cost/time лимиты, exit statuses |

## Чего здесь нет и почему

- **Скриншотов UI харнессов нет**: их не запускали (правило слота — никаких live-прогонов и установок);
  официальные GIF/PNG не скачивались, чтобы не выдавать чужую анимацию за наш capture.
- **Логов прогонов нет**: ни один харнесс не исполнялся.
- **Наших скриншотов TUI нет**: для TUI нужен интерактивный терминал; текстовые capture CLI — выше.
