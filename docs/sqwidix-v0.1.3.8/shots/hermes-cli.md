<!-- Источник: hermes-reverse/CLI_CONFIG_PLUGINS_CRON.md (строки 5,60). Локальная reverse-копия NousResearch/hermes-agent; в README копии закреплён commit f301e86, фактический HEAD sparse-checkout repo/ = e385ca1e7f2f013197f23c7e7bae3e724df7e4b6 (2026-11-09). Лицензия MIT, Copyright (c) 2025 Nous Research. -->
<!-- CLI: entrypoints, ~60 subcommands, slash-команды, oneshot/stream-json, exit codes -->

## 1. CLI

### Entrypoints

- `hermes_cli/main.py` — установленный `hermes`.
- `cli.py` — legacy `python cli.py`, `fire.Fire(main)`.
- `ui-tui/src/entry.tsx` — Ink-клиент; запускается через Python launcher.

Перед argparse `main.py`:

1. импортирует `hermes_bootstrap` первым;
2. `_early_recovery.restore_interrupted_pull()` — откат полуприменённого `hermes update`;
3. нормализует literal `~`/`$VAR` в `HERMES_HOME`;
4. arms 300 s startup watchdog для adjacent `gateway run`;
5. pre-parse `-p/--profile`;
6. cheap fast paths (Termux TUI, fast chat) до полного parser.

### Parser/dispatch

`HermesArgumentParser`, `build_top_level_parser()` создаёт root + `chat`; `_build_cli_parser()` добавляет ~60 subcommand-билдеров из `hermes_cli/subcommands/`. Порядок регистрации = порядок `hermes --help`.

Plugin top-level commands добавляются только если invocation не known built-in (`_plugin_cli_discovery_needed`), экономя 500–650 ms.

`_parse_cli_args` — workaround для CPython <3.11 `nargs='?'`: если есть known subcommand token, ставит `subparsers.required=True`, спекулятивно парсит с captured stdout/stderr, fallback на `SystemExit != 0`. Без subcommand → `cmd_chat`. Иначе `args.func(args)`; non-zero int → exit code, `None` → success.

`--yolo` конвертируется в `HERMES_YOLO_MODE=1` **до** plugin discovery, потому что `tools.approval` фиксирует флаг при импорте.

### Slash commands

`CommandDef` (`hermes_cli/commands.py`) — frozen dataclass:

- `name`, `description`, `category`, `aliases`, `args_hint`, `subcommands`;
- `cli_only`, `gateway_only`, `gateway_config_gate`;
- `busy_policy` (`dispatch|reject|interrupt_then_dispatch`);
- `busy_handler`, `execute`, `argument_mode`, `desktop`, `desktop_subcommands`.

`COMMAND_REGISTRY` — единственный источник для CLI help, gateway dispatch, Telegram `BotCommands`, Slack mapping и autocomplete. `_BY_NAME` flatten'ит names+aliases; `COMMANDS`/`COMMANDS_BY_CATEGORY` пересобираются per call через PEP 562 `__getattr__`, чтобы i18n следовал active language.

`HermesCLI.process_command`:

1. resolve alias;
2. metrics;
3. gateway-owned settings/commands;
4. static `_SLASH_DISPATCH` → method;
5. fallback naming convention `_handle_<name>_command`;
6. unregistered precedence: `quick_commands` → plugin command → skill bundle → skill → unique-prefix expansion.

`quick_commands` с `type: exec` запускают sanitized-env shell snippet (30 s timeout) и redact'ят output.

### Output modes / exit codes

- classic REPL;
- `-z/--oneshot` — final text only, approvals bypassed;
- `--format stream-json` — JSONL: `system/init` → `text`/`tool_use`/`tool_result` → `result`; diagnostics на stderr; incompatible with `--tui`.

Oneshot exit codes: 130 interrupted, 2 usage, 1 failure, 0 success. Oneshot обходит Python finalization через `os._exit` после flush и manual cleanup list. Bad profile name → 2. `hermes update` использует 2 для contract refusal и 3 для venv holders.
