# shots/ — наблюдаемые артефакты слота 0.1.3.9

Все файлы получены 2026-12-11 машинно (команды/копирование) либо взяты из системного
контекста сессии. Секретов нет: файлы с возможными учётными данными (`config.json`,
`credentials.json`, `provider_config.json`, `secrets/`) не открывались — только их имена
в `ls`-выводах.

## Наши экраны (Sqwidix, локально, без модели)

| Файл | Источник / команда |
|---|---|
| `ours-surfaces.txt` | `PYTHONPATH=harness/src python3 -c "import sys; sys.argv=['sqwidix','surfaces']; from sqwidix.cli import main; main()"` |
| `ours-help.txt` | то же, `sys.argv=['sqwidix','--help']` |
| `ours-chat-help.txt` | то же, `sys.argv=['sqwidix','chat','--help']` |
| `ours-run-help.txt` | то же, `sys.argv=['sqwidix','run','--help']` |
| `ours-sessions-help.txt` | то же, `sys.argv=['sqwidix','sessions','--help']` |

## ZCode: структура файловой системы (только имена, без содержимого секретов)

| Файл | Источник / команда |
|---|---|
| `zcode-ls-home.txt` | `ls -la /home/deck/.zcode`, `ls` подкаталогов `cli`, `agents`, `skills` |
| `zcode-ls-plugins.txt` | `ls /home/deck/.zcode/cli/plugins/cache/zcode-plugins-official` + версии по каждому плагину |
| `zcode-ls-agents.txt` | `ls -la /home/deck/.agents`, `ls ~/.agents/skills`, `find ~/.agents/commands -type f` |
| `zcode-ls-v2-runtime.txt` | имена в `~/.zcode/v2`, `~/.zcode/cli` (сессии, rollout, memories) без чтения содержимого |
| `zcode-plugin-manifests.txt` | сводка публичных `.zcode-plugin/plugin.json` (name/version/license/skills/mcp/ui.surfaces/description) |

## ZCode: контекст сессии

| Файл | Источник |
|---|---|
| `zcode-tools-context.txt` | перечень инструментов и их описаний из системного контекста этой сессии; отдельно — чего в наборе нет |
| `zcode-skills-context.txt` | список скиллов из системного напоминания (имя → путь/плагин), включая скиллы плагинов и роли субагентов |
| `zcode-app-log-observed.txt` | фрагмент startup-лога, который вывел бинарь AppImage при попытке `--help` (без секретов) |

## Публичные SKILL.md (копии)

| Файл | Источник |
|---|---|
| `public-agent-worklog-SKILL.md` | `/home/deck/.zcode/skills/agent-worklog/SKILL.md` (пользовательский скилл, MIT-совместимый контент проекта) |
| `public-zcode-configuration-guide-SKILL.md` | `/home/deck/.zcode/cli/plugins/cache/zcode-plugins-official/zcode-guide/0.3.0/skills/zcode-configuration-guide/SKILL.md` (официальный плагин zcode-guide, MIT) |
| `public-control-browser-SKILL.md` | `/home/deck/.zcode/cli/plugins/cache/zcode-plugins-official/browser-use/0.5.3/skills/control-browser/SKILL.md` (официальный плагин browser-use, MIT) |

## Чего здесь нет и почему

- Скриншотов десктоп-UI ZCode нет: изнутри сессии снять окно приложения нельзя, а
  запускать второй экземпляр ради скриншота — вне задачи и рискованно.
- Содержимого сессий/логов ZCode нет: это пользовательские данные.
- Скриншотов Sqwidix TUI нет: слот — read-only документы, TUI требует интерактивного
  терминала; вместо этого сняты машинные `--help`/`surfaces`.
