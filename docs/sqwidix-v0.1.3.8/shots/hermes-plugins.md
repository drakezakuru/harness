<!-- Источник: hermes-reverse/CLI_CONFIG_PLUGINS_CRON.md (строки 182,226). Локальная reverse-копия NousResearch/hermes-agent; в README копии закреплён commit f301e86, фактический HEAD sparse-checkout repo/ = e385ca1e7f2f013197f23c7e7bae3e724df7e4b6 (2026-11-09). Лицензия MIT, Copyright (c) 2025 Nous Research. -->
<!-- Плагины: discovery/order, plugin.yaml, gate, PluginContext API, capabilities -->

## 5. Plugins

### Discovery/order

`hermes_cli/plugins.py`:

1. bundled `<repo>/plugins/<name>/`;
2. user `$HERMES_HOME/plugins/<name>/`;
3. project `./.hermes/plugins/<name>/` only with `HERMES_ENABLE_PROJECT_PLUGINS=1`;
4. pip entry points `hermes_agent.plugins`.

Directory layout — flat или one category level. Later sources win on key collision, кроме impostor user/project dir, claiming bundled key under different dir name. Order: bundled top-level, bundled platforms, user, opt-in project, entry points.

### Manifest

`plugin.yaml`/`plugin.yml` или `plugin.json`; v1/v2, supported v2. Kinds: `standalone, backend, exclusive, platform, model-provider`. Fields: name/version/requires_env/config_schema/capabilities/emits/listens/depends/requires_plugins/oauth/config_keys. Unknown fields — forward-compatible warnings, not load failure. Directory plugin needs `__init__.py` exposing `register(ctx)`.

### Gate/lifecycle

`gate_manifest`:

1. relay-lifecycle refusal;
2. `plugins.disabled` (deny-list wins; both lists = loud);
3. `exclusive`/`model-provider` skipped (handled by category/provider discovery);
4. bundled `backend` loads now; bundled `platform` deferred;
5. `plugins.enabled` opt-in allow-list (path-derived key or legacy bare name);
6. catalog-removal kill list.

`plugins.enabled` missing/malformed = "nothing enabled yet" (older installed user plugins grandfathered by migration); explicit `[]` = empty.

Loading imports module and calls `register(ctx)`; bundled platforms register deferred loader until first use; every registration leased in ownership ledger so unload/reload restores displaced slots. Load exceeding `plugins.load_timeout_seconds` abandoned; later `register_*` from that context ignored.

### API/hooks

`PluginContext` exposes `register_tool`, `register_cli_command`, `register_command`, `register_context_engine`, `register_context_reference`, `register_memory_provider`, `register_platform`, `register_hook`, config/settings/state/platform actions.

`VALID_HOOKS` includes tool, LLM, API, auxiliary, streaming, session, gateway admission, compaction, approval observers, skill lifecycle. `pre_tool_call` — единственный fail-closed timeout hook; hooks bounded/unbounded by fixed set. `transform_llm_output` may set `hold_stream` to rewrite reply before streaming.

### Security/trust

Capabilities — explicit consent-gated ids, 1:1 with enforcing gate: `tools.override`, `llm.provider_override/model_override/agent_id_override/profile_override/task_override/side_question`, `gateway.platform_actions`. Unknown ids dropped fail-closed.

Tool override additionally requires `plugins.entries.<id>.allow_tool_override`, иначе `PluginToolOverrideError`. Install/enable goes through independent PM resolver; refused dependency sets never touch config/env. Provenance classes track self-cloned/git/catalog origins; catalog removals re-checked at load. Tool/plugin env deps require explicit consent at install.

Memory/context engines — separate discovery with **reverse** precedence (bundled wins, then user, then project, then entry points), so working-tree cannot shadow shipped provider. `memory.provider` selects one; empty = built-in. `context.engine` default `compressor`; only one active; second `register_context_engine` refused.
