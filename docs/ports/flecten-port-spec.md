# Flecten Port Specification (`docs/ports/flecten-port-spec.md`)

Источник: `https://github.com/AnnenkovLabs/flecten` (shallow-clone в `/tmp/flecten-ref`).

## 1. Изученные механизмы Flecten
1. **Talker + Worker (`src/app/conversation.ts`, `src/app/worker-tool.ts`):**
   - Два независимых `SessionHandle` (`talker` с ` INSIGHT/INSPECTION_TOOLS` + `workerTool`, и `worker` с полным набором инструментов).
   - Неблокирующий запуск `executeTask(...)` и возврат `{ workerId, state: "running" }` за <1 с; уведомления и `ask_talker` через steering/internal runs.
2. **Sniper Search (AST + BM25) и Shared Read Cache (`src/tools/util/code-symbols.ts`, `src/tools/grep/bm25.ts`, `src/tools/util/read-tracker.ts`):**
   - Извлечение символов (`CodeSymbol`) + разбиение `camelCase`/`snake_case` + Okapi BM25 (`k1=1.5, b=0.5`) по 3-строчным окнам.
   - `ReadTracker` хранит SHA-256 хэши файлов и показанных фрагментов, разделяется между `talker`, `worker` и субагентами.
3. **Command Undo & Quote-Verified Memory (`src/store/checkpoints/shadow-git.ts`, `src/core/memory/sources.ts`):**
   - Теневой Git (`.flecten/shadow`) для снимков до/после shell-команд.
   - Запрет сохранения фактов в память без непустой цитаты (`>= 8` символов) из реального источника (`user` или `tool`), без секретов.

## 2. Реализовано в ядре (`harness/src/harness/`)
- [`code_search.py`](../../harness/src/harness/code_search.py):
  - `extract_code_symbols`, `enclosing_symbol_for_line`, `split_identifier`, `sniper_search` (Python `ast` + brace/regex сканер для TS/JS/Rust/Go + Okapi BM25 без внешних зависимостей).
  - `ReadTracker` (`record`, `check_or_record_slice`, `invalidate`, `clear`).
- [`tools.py`](../../harness/src/harness/tools.py) & [`loop.py`](../../harness/src/harness/loop.py):
  - `Shared.read_tracker` разделяется между корневым агентом и всеми дочерними `AgentLoop`.
  - `LocalPort.read` возвращает компактный `[read cache hit: ...]` при повторном чтении неизменённого среза; `LocalPort.write` инвалидирует кэш.
- [`memory_runtime.py`](../../harness/src/harness/memory_runtime.py):
  - `MemoryRuntime.save_verified_fact(..., quote=..., source_ref=..., sources=...)` — quote-verified memory.

## 3. Тесты
- `harness/tests/test_code_search.py`: AST+BM25 поиск, `ReadTracker` дедупликация и инвалидация при изменении файла, `LocalPort.read` cache hit.
