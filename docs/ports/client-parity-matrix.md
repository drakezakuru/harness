# Client Parity Matrix: Desktop (Tauri v2 + React 19) ↔ CLI / TUI (`harness chat`)

| Возможность | Desktop (`harness-app/`) | CLI / TUI (`harness/src/harness/tui/chat_repl.py`) | Статус |
|---|---|---|---|
| **Режимы работы** | Переключатель `Agent \| IDE` в шапке (`Center.tsx`) | Интерактивный чат + slash-команды (`/diff`, `/sync`, `/preset`) | Parity |
| **Темы и дизайн-система** | Светлая/тёмная тема (CSS-токены `--bg`, `--surface`, `--accent` в `style.css`), сворачиваемые `<details class="step-card">` | Компактный ANSI/plain вывод + `WorkerProgressIndicator` | Parity |
| **Интерактивные ответы (MCP Apps / Generative UI)** | `InteractiveReplyCard` (sandboxed `iframe` + sanitizer + `postMessage` обратно в `workspace.tsx`) | Текстовый summary + действия | Parity |
| **Статус роя и разрешений** | Бейджи `режим: {permissionMode}` и `рой: {swarmStatus}` (`swarm_narrator`) | `/status` (сессия, модель, режим, ветка, воркер, USD) + `/mode` | Parity |
| **Модель и скиллы** | `execution.models.get` + `skills.search` в `bridge-contract.json` | `/model [имя]` и `/skills [поиск\|list]` | Parity |
| **Ветвление чата** | Инспектор задач и веток (`RightInspector.tsx`) | `/branch [имя\|switch <имя>\|list]` | Parity |
| **Откат изменений (Undo)** | `sync.rollback` + `DiffViewer` | `/undo [checkpoint_id]` через `TurnCheckpointStore` | Parity |
| **Словарь терминов проекта** | Контекст рабочей области | `/dict [термин=определение]` | Parity |
