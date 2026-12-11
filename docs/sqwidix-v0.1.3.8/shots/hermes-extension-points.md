<!-- Источник: hermes-reverse/ARCHITECTURE.md (строки 148,177). Локальная reverse-копия NousResearch/hermes-agent; в README копии закреплён commit f301e86, фактический HEAD sparse-checkout repo/ = e385ca1e7f2f013197f23c7e7bae3e724df7e4b6 (2026-11-09). Лицензия MIT, Copyright (c) 2025 Nous Research. -->
<!-- Точки расширения и принципы, видимые в коде -->

## 6. Точки расширения

| Точка | Контракт | Где |
| --- | --- | --- |
| Tool | `registry.register(name, toolset, schema, handler, check_fn)` | `tools/registry.py` |
| Toolset | `TOOLSETS` + `includes` | `toolsets.py` |
| Platform | `BasePlatformAdapter` + `PlatformEntry` | `gateway/platforms/base.py`, `gateway/platform_registry.py` |
| Provider | `ProviderDef` + runtime ladder | `hermes_cli/providers.py`, `runtime_provider.py` |
| Memory | `MemoryProvider` ABC | `agent/memory_provider.py` |
| Context engine | `ContextEngine` ABC | `agent/context_engine.py` |
| Plugin | `plugin.yaml`/`plugin.json` + `register(ctx)` | `hermes_cli/plugins.py` |
| Skill | `SKILL.md` + frontmatter | `agent/skill_utils.py` |
| Cron | job JSON + scheduler | `cron/jobs.py` |
| Hook | `VALID_HOOKS` + `register_hook` | `hermes_cli/plugins.py` |

## 7. Принципы, которые видны в коде

1. **Prompt stability.** Системный промпт не мутирует в середине разговора; изменения — только через явный `/model` или новый turn.
2. **Observable execution.** Callbacks на каждом этапе: deltas, tool start/finish, status, approvals.
3. **Interruptible by default.** API-call, tool execution и compression проверяют interrupt; partial output сохраняется.
4. **Platform-agnostic core.** Один `AIAgent`; адаптеры отвечают за presentation, не за политику.
5. **Fail closed on authority.** Неизвестный пользователь/плагин/approval по умолчанию не получает доступ.
6. **Per-profile isolation.** `hermes -p <name>` меняет `HERMES_HOME`, конфиг, память, сессии и gateway PID.
7. **Exact-pinned dependencies.** В `pyproject.toml` прямые зависимости зафиксированы `==`; это осознанная supply-chain политика.

## 8. Масштаб и цена

- Sparse-снимок: 94 MB, 2 595 Python-файлов; полный репозиторий ~1.39 GB.
- Множество модулей — следствие антицикла: каждый phase/edge-case вынесен в отдельный файл с тестами.
- Основная сложность не в «агентном цикле», а в состоянии: leases, watermark-компакция, FTS rebuild, gateway recovery и delivery ledger.
