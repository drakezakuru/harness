# Wave 2 — Gap-Scan: OpenCode, Cline / Roo Code, Zed ACP, Goose, MCP Apps

Отчёт подготовлен после завершения Wave 1 и до начала Wave 3 (клиенты).

## 1. Сравнительная матрица паттернов

| Возможность | OpenCode / Cline / Roo Code / Goose / MCP Apps | Что было в `harness` после Wave 1 | Что добрано в Wave 2 |
|---|---|---|---|
| **Diff / Patch применение** | Cline/Roo используют `SEARCH/REPLACE` блоки; OpenCode/Goose поддерживают `unified diff` с проверкой контекста | Только `read` и полная перезапись `write` в `tools.py` | [`patch.py`](../../harness/src/harness/patch.py): `apply_search_replace` и `apply_unified_diff` с защитой от path traversal и секретных файлов |
| **Per-turn Checkpoints / Undo** | Cline/OpenCode делают снимки на каждый ход для мгновенного `/undo` | Чекпоинты только для состояния цикла/стеера (`HandoffStore`) | [`patch.py`](../../harness/src/harness/patch.py): `TurnCheckpointStore` (`save`, `list_checkpoints`, `undo`) |
| **Интерактивные UI-результаты тулов** | MCP Apps / Generative UI отдают структурированные карточки с кнопками действий | Только плоский текст/артефакты | [`ui_cards.py`](../../harness/src/harness/ui_cards.py): `InteractiveCard` + `CardAction` + безопасный HTML-рендер без inline-скриптов |
| **Compaction длинных сессий** | OpenCode/Goose/Hermes сжимают старую историю при достижении порога токенов | Нет автоматического сжатия сообщений | [`compaction.py`](../../harness/src/harness/compaction.py): `compact_messages`, сохраняющий `messages[0]` (stable prefix) и последние `keep_recent` ходов |
| **Bridge Contract (`bridge-contract.json`)** | Типизированные вызовы поиска по коду и маркетплейса | Не было `code.search` и `skills.search` | Добавлены `code.search` (`harness code-search`) и `skills.search` (`harness skills search`) в `bridge-contract.json` и `cli.py` |

## 2. Готовность к Wave 3 (клиенты)
- Все серверные/CLI-примитивы для режима `IDE` (диффы, `code-search`, `TurnCheckpointStore` для `/undo`), режима `Agent` (`InteractiveCard`, `SwarmNarrator` `view.json`), и CLI/TUI (`/skills`, `/undo`, `/branch`, compaction) заморожены и покрыты тестами.
