# shots/ — материалы сравнения 0.1.3.3

Все файлы — машинные снимки или выдержки из официальных источников. Ничего не дорисовано.
Дата снимков: 2026-12-11.

## Наши экраны (машинный capture)

Снято из корня worktree командой вида
`PYTHONPATH=harness/src python3 -c "import sys; sys.argv=['sqwidix','<args>']; from sqwidix.cli import main; main()"`.
Модель не вызывалась, сеть не использовалась.

| Файл | Команда | Что показывает |
|---|---|---|
| `ours-help.txt` | `sqwidix --help` | 23 команды верхнего уровня, включая review/cycle/sync/server/parity/desktop-* |
| `ours-run-help.txt` | `sqwidix run --help` | headless-запуск: `--resume`, `--json`, `--mode`, `--offline`, `--intake`, SSH-флаги |
| `ours-chat-help.txt` | `sqwidix chat --help` | интерактивный REPL: режимы `always/careful/smart/ultra`, `--session`, `--network` |
| `ours-plan-help.txt` | `sqwidix plan --help` | `plan` — это только `ingest` план-доков в backlog, не режим планирования |
| `ours-skills-help.txt` | `sqwidix skills --help` | маркетплейс скиллов: search/install/list |
| `ours-sessions-help.txt` | `sqwidix sessions --help` | управление сессиями: list/show/export/resume/fork/steer/pause/cancel |
| `ours-cycle-help.txt` | `sqwidix cycle --help` | snapshot/diff/rollback/rewind-points/ls/stop-all/export |
| `ours-surfaces.txt` | `sqwidix surfaces` | контракт поверхностей: CLI/TUI primary, web optional, panel internal/вне OSS |

## opencode (MIT)

Клон: `https://github.com/sst/opencode`, commit
`dc5307426a86a0949beb8d55f6e8d5a5b9ebf59e` (2026-12-11), версия `2.5.1`.
Выдержки взяты из `services/site/src/docs/content/` этого коммита; в шапке каждого файла —
точный путь и лицензия.

| Файл | Источник в клоне | Зачем |
|---|---|---|
| `opencode-agents.md` | `agents.mdx` | build/plan/general/explore, режимы агентов, права, steps |
| `opencode-permissions.md` | `permissions.mdx` | ordered rules, allow/deny/ask, once/always/reject, scanner |
| `opencode-tui.md` | `cli/tui.mdx` | экраны, клавиши, сессии, агенты, undo/redo |
| `opencode-compaction.md` | `compaction.mdx` | авто-компакция, keep/buffer, восстановление после «too long» |
| `opencode-providers.md` | `providers.mdx` (первые 160 строк) | models.dev, /connect, кастомные провайдеры |
| `opencode-error-handling.md` | конспект по `packages/core/src/model-retry.ts`, `session/runner/llm.ts`, `tool/plugin/session-interrupt.ts` | ретраи, лимит шагов, обрыв по length, interrupt |

Картинок из документации opencode не копировал: в клоне есть
`services/site/public/docs/assets/cli/settings.png`, но для сравнения достаточно текста.

## flecten (AGPL-3.0, только UX)

Клон: `https://github.com/AnnenkovLabs/flecten`, тег `v0.2.6`, commit
`735383702ad31e84dbb03e00e7b2e236fa0b03cb` (2026-12-11).

| Файл | Источник | Зачем |
|---|---|---|
| `flecten-ux-notes.md` | собственный конспект по `README.md`, `docs/TALKER-WORKER.md`, `docs/TWIN.md`, `docs/PROMPTS.md`, `docs/TOOLS.md`, `docs/SECURITY.md`, `prompts/response-summary.md`, `src/app/summary-interactions.ts` | talker/worker, HTML-ответы, субагенты, Twin |

Код flecten не копировался и фрагменты не переносились. В конспекте — только поведение,
названия операций и ссылки на файлы; изображения (`docs/assets/desktop.png`,
`docs/assets/twin-bargein.png` и др.) не копировались, чтобы не тащить AGPL-ассеты в наш
репозиторий.
