<!-- Источник: hermes-reverse/TOOLS.md (строки 7,47). Локальная reverse-копия NousResearch/hermes-agent; в README копии закреплён commit f301e86, фактический HEAD sparse-checkout repo/ = e385ca1e7f2f013197f23c7e7bae3e724df7e4b6 (2026-11-09). Лицензия MIT, Copyright (c) 2025 Nous Research. -->
<!-- Registry: self-registration при импорте, AST-discovery, check_fn, toolsets -->

`tools/registry.py` — центральный реестр без внешних зависимостей. Каждый `tools/*.py` вызывает `registry.register(...)` на module level. `ToolEntry` хранит:

- `name`, `toolset`, `schema`, `handler`;
- `check_fn`, `requires_env`;
- `is_async`, `description`, `emoji`;
- `max_result_size_chars`, `dynamic_schema_overrides`, `execution_timeout`.

Схема — OpenAI-style `{name, description, parameters}`; `get_definitions()` отдаёт `{"type":"function","function":{...}}`.

### Discovery

`discover_builtin_tools()` импортирует плоские `tools/*.py` и пакеты `tools/<pkg>/tool.py`, пропускает `__init__.py`, `registry.py`, `mcp_tool.py` и тесты. Каждый кандидат проверяется AST-сканом на module-level `registry.register(...)` (включая module-level `for` loop с register). Результат кэшируется в `$HERMES_HOME/cache/tool_discovery_cache.json` по `(mtime_ns, size)`.

Кандидаты сортируются перед импортом, чтобы одинаковые имена/toolsets перезаписывались детерминированно. Safe-worker режим импортирует только `file_tools`, `terminal_tool`, `process_registry`.

`model_tools` запускает discovery при импорте, затем plugin discovery. MCP discovery намеренно не запускается там: оно может блокировать до 120 секунд.

### Gating

`get_definitions()` выбрасывает entry, если `check_fn` вернул false. Check-функции TTL-кэшируются на 30 секунд с 60-секундным «last good» grace window, чтобы флапающий Docker/Modal/playwright probe не убирал toolset. `no_cache_check_fn` отключает кэш для локальных/конфиговых проверок.

Доступность — per-tool, не per-toolset: смешанный toolset показывается, если проходит хотя бы один член. `requires_env` — метаданные для UI/doctor, не runtime-гейт.

### Shadowing и plugins

Кросс-toolset shadowing запрещён, если не передан `override=True`. Плагинам дополнительно нужен operator opt-in `plugins.entries.<id>.allow_tool_override: true`, иначе `PermissionError`. Ownership выводится из `handler.__globals__["__name__"]`, а не из call site, поэтому lambda не может «отмыть» override.

## 2. Toolsets

`toolsets.py` содержит статический `TOOLSETS` с `includes`-рекурсией. `model_tools.resolve_toolsets`:

- `enabled_toolsets=None` → все toolsets, кроме platform-gated;
- composites разворачиваются;
- `disabled_toolsets` вычитаются **последними**, поэтому disable всегда выигрывает;
- отключение `hermes-*` bundle удаляет только его non-core delta;
- legacy-имена маппятся через `_LEGACY_TOOLSET_MAP`;
- platform gating применяется через `session_disabled_toolsets`.

Динамические schema rewriters могут добавить hints или убрать инструмент. Например, `browser_exec` удаляется, если в сессии нет `terminal`.

`toolset_distributions.py` — независимые вероятностные роллы с `+`-группами и highest-probability fallback.
