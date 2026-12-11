# shots — сравнительные материалы слота 0.1.3.7

Все файлы — машинные копии или машинные capture. Ничего не рисовалось руками.

## Наши экраны (локальный capture, без модели и сети)

Снято из корня worktree на базе `2f3ccc2` командой вида
`PYTHONPATH=harness/src python3 -c "import sys; sys.argv=['sqwidix', ...]; from sqwidix.cli import main; main()"`.

| Файл | Команда | Что показывает |
|---|---|---|
| `ours-surfaces.txt` | `sqwidix surfaces` | контракт поверхностей: cli/tui primary, web optional, panel вне OSS |
| `ours-help.txt` | `sqwidix --help` | полный список команд CLI |
| `ours-skills_help.txt` | `sqwidix skills --help` | подкоманды маркетплейса: search/install/list |
| `ours-chat_help.txt` | `sqwidix chat --help` | режимы TUI-чата (`--mode`) |
| `ours-sessions_help.txt` | `sqwidix sessions --help` | управление сессиями |
| `ours-status_help.txt` | `sqwidix status --help` | статус сессий проекта |

## Qwen Code (копии официальных docs из клона)

Источник: `https://github.com/QwenLM/qwen-code`, commit `38e7794b1fae0f269b9c1fb377ad2c6d170215ac` (2026-12-11).

| Файл | Путь в репо | Тема |
|---|---|---|
| `qwen-arena.md` | `docs/users/features/arena.md` | Agent Arena: `/arena`, worktrees, вкладки, выбор победителя |
| `qwen-goals.md` | `docs/users/features/goals.md` | Goals: `/goal`, verifier, паузы, бюджеты |
| `qwen-scheduled-tasks-loop.md` | `docs/users/features/scheduled-tasks.md` | `/loop` как cron-планировщик, автономный режим |
| `qwen-multi-agent-coordination.md` | `docs/users/features/multi-agent-coordination.md` | Agent Team: `/coordinate`, team tools, read-only workers |
| `qwen-approval-mode.md` | `docs/users/features/approval-mode.md` | 5 режимов: plan / default / auto-edit / auto / yolo |
| `qwen-feature-index.txt` | grep по коду и docs | машинные указатели: TeamManager, ArenaManager, GoalRuntime, `/loop`, marketplace extensions, fork origin |

## Kilo Code (копии официальных docs из клона)

Источник: `https://github.com/Kilo-Org/kilocode`, commit `648e1936d3066ad8b165177cd296280d4a0551de` (2026-12-11).

| Файл | Путь в репо | Тема |
|---|---|---|
| `kilo-marketplace.md` | `packages/kilo-docs/pages/customize/marketplace.md` | Kilo Marketplace: agent/skill/MCP/plugin, project/global, companion skills |
| `kilo-custom-modes.md` | `packages/kilo-docs/pages/customize/custom-modes.md` | кастомные агенты (бывшие modes), `.kilo/agents/*.md`, org-managed |
| `kilo-orchestrator-mode.md` | `packages/kilo-docs/pages/code-with-ai/agents/orchestrator-mode.md` | orchestrator deprecated, `task`-субагенты, Kilo Swarm |
| `kilo-custom-subagents.md` | `packages/kilo-docs/pages/customize/custom-subagents.md` | субагенты general/explore, mode primary/subagent/all |
| `kilo-agent-manager.md` | `packages/kilo-docs/pages/automate/agent-manager.md` | Agent Manager: параллельные worktree-сессии, `agent_manager` tool |
| `kilo-checkpoints.md` | `packages/kilo-docs/pages/code-with-ai/features/checkpoints.md` | snapshots/checkpoints: отдельный git-репозиторий, revert по сообщению |
| `kilo-feature-index.txt` | grep по коду и docs | машинные указатели: marketplace API, tar-валидация, агенты, rules, permissions, 500+ моделей |

## Чего здесь нет

- Живых прогонов моделей и скриншотов интерактивных TUI: по правилам слота live-прогоны запрещены.
- Скриншотов VS Code: расширение не запускалось (код и docs — источник фактов).
