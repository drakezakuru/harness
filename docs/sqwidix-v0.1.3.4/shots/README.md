# shots/ — сравнительные материалы слота 0.1.3.4

Все файлы — из машинных источников: либо capture нашего же CLI, либо точные копии
файлов из shallow-клонов и .md-версий официальной документации. Ничего не нарисовано
и не выдумано; скриншотов UI конкурентов нет (браузер не использовался, только клон/доки).

## Наши экраны (capture рецептом из задания, из корня worktree)

| Файл | Источник |
|---|---|
| `ours-surfaces.txt` | `PYTHONPATH=harness/src python3 -c "…sys.argv=['sqwidix','surfaces']…"` — контракт поверхностей |
| `ours-help.txt` | `sqwidix --help` — полный список 23 подкоманд |
| `ours-run.txt` | `sqwidix run --help` — headless-вход |
| `ours-chat.txt` | `sqwidix chat --help` — TUI-вход |
| `ours-server.txt` | `sqwidix server --help` |
| `ours-sessions.txt` | `sqwidix sessions --help` |

## OpenHands (клон commit `73d5cea9f3712cc011cec6434dbd1833d066425b`, docs.openhands.dev)

| Файл | Источник |
|---|---|
| `openhands-architecture.md` | копия `docs/architecture.md` из клона |
| `openhands-acp-agents.md` | копия `docs/ACP_AGENTS.md` из клона |
| `openhands-agent-state-and-frames.txt` | выжимка из клона: `src/types/agent-state.tsx` (enum AgentState, 13 состояний) + типы `src/types/agent-server/session-frames.ts` |
| `openhands-routes.txt` | `ls src/routes` — список экранов React-приложения |
| `openhands-docker-sandbox.md` | https://docs.openhands.dev/sdk/guides/agent-server/docker-sandbox.md (скачано 11.12.2026) |
| `openhands-task-tool-set.md` | https://docs.openhands.dev/sdk/guides/task-tool-set.md (скачано 11.12.2026) |
| `openhands-skills-arch.md` | https://docs.openhands.dev/sdk/arch/skill.md (скачано 11.12.2026) |
| `openhands-events-arch.md` | https://docs.openhands.dev/sdk/arch/events.md (скачано 11.12.2026) |

## goose (клон commit `69c60d3ab9ee847acb4c61d7dabcff13b1503b4a`, репо редиректится на aaif-goose/goose)

| Файл | Источник |
|---|---|
| `goose-readme.md` | копия `README.md` из клона (заявка «over 85 providers», `goose acp`) |
| `goose-goosehints.md` | копия `documentation/docs/guides/context-engineering/using-goosehints.md` из клона |
| `goose-providers.md` | копия `documentation/docs/getting-started/providers.md` из клона (таблица провайдеров) |
| `goose-cli-commands.md` | копия `documentation/docs/guides/goose-cli-commands.md` из клона (команды, клавиши Ctrl+C/J/R) |
| `goose-recipe-reference.md` | копия `documentation/docs/guides/recipes/recipe-reference.md` из клона |
| `goose-acp-providers.md` | копия `documentation/docs/guides/acp-providers.md` из клона (ACP-агенты как провайдеры) |
| `goose-provider-files.txt` | `ls crates/goose/src/providers` — 62 модуля провайдеров + строка README про 85+ |
| `goose-cli-surface.txt` | выжимка `#[command(…)]` из `crates/goose-cli/src/cli.rs` |
