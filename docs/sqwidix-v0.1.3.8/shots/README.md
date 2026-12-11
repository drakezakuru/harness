# shots — сравнительные материалы слота 0.1.3.8

Все файлы получены машинно: либо capture нашего CLI (без модели и сети), либо выдержки из
документации харнессов с указанием источника, строк и коммита. Ничего не дорисовано.

## Наши экраны (машинный capture)

Команда (из корня worktree, `PYTHONPATH=harness/src`, без модели):

```
python3 -c "import sys; sys.argv=['sqwidix','<команда>']; from sqwidix.cli import main; main()"
```

| Файл | Команда | Что видно |
|---|---|---|
| `ours-surfaces.txt` | `sqwidix surfaces` | контракт поверхностей: CLI/TUI primary, web optional thin, panel вне OSS |
| `ours-help.txt` | `sqwidix --help` | полный список команд ядра (23 команды) |
| `ours-serverhelp.txt` | `sqwidix server --help` | подкоманды сервера: status/worker/check/clean |
| `ours-sidecarhelp.txt` | `sqwidix sidecar --help` | JSONL-протокол, `--trusted-command`, `--trusted-mcp-file` |
| `ours-skillshelp.txt` | `sqwidix skills --help` | маркетплейс скиллов: search/install/list |
| `ours-handoffhelp.txt` | `sqwidix handoff --help` | терминальная квитанция сессии, `--json`, `--finalize` |

## DeepSeek Harness (`dsh`)

Источник: `https://github.com/deepseek-ai/deepseek-harness`, commit
`741a7ae1a55f760398cf93ae3fd9dbd97cb07e90` (2026-12-11), лицензия MIT. Клон:
`/home/deck/.cache/harness-research-2026-12/deepseek-harness`. Выдержки — `sed -n` по
указанным диапазонам, шапка каждого файла содержит путь и строки.

| Файл | Источник в репозитории | Строки | О чём |
|---|---|---|---|
| `dsh-readme-excerpt.md` | `README.md` | 1–20 | everything-is-a-plugin, Cordis, developer preview, запуск `npx @deepseek-ai/dsh web` |
| `dsh-architecture-cordis-profiles.md` | `docs/architecture.md` | 7–45 | Cordis, профили и бандлы, слои патчей |
| `dsh-architecture-turn-flow.md` | `docs/architecture.md` | 85–128 | turn/step, waterfalls, tool pipeline, durable events |
| `dsh-architecture-seams.md` | `docs/architecture.md` | 142–177 | capability seams и таблица «куда добавлять поведение» |
| `dsh-cordis-primer.md` | `docs/cordis-primer.md` | 7–46 | пять идей Cordis, режимы событий, waterfall-семантика |
| `dsh-cli-modes.md` | `apps/cli/README.md` | 7–35 | профили web/headless/sdk/acp/plugin; TUI только внешним профилем |
| `dsh-plugin-manager-inprocess.md` | `packages/boot/plugin-manager/README.md` | 31 | Host-код плагинов исполняется in-process вне workspace sandbox |
| `dsh-approval.md` | `docs/subsystems/approval.md` | 15–50 | closed outcomes, fail-closed, per-session `ask`/`never` |
| `dsh-errors-retry.md` | `docs/subsystems/llm-streaming.md` | 304–320 | `EMPTY_RESPONSE` как retryable, retry policy, 5 ретраев по умолчанию |
| `dsh-schedule.md` | `docs/user/guide/schedule.md` | 1–20 | cron-аналог: Host Schedule, RFC 5545, `schedule_*`, Automation tasks |
| `dsh-plugin-market.md` | `docs/user/guide/plugin-market.md` | 1–20 | JSON-индекс плагинов, Discover, установка бандлов |
| `dsh-web-ui-screens.md` | `packages/bundle/web-app/README.md` | 22–58 | Web UI: чат, Settings/Models, сессии, токен-URL, headless-профиль |
| `dsh-ui-models-page.png` | `docs/user/guide/providers-models-page.png` | — | скриншот Settings → Models из документации dsh |
| `dsh-ui-chat-mode.png` | `docs/user/guide/deepseek-chat-import-chat-mode.png` | — | скриншот чат-режима Web UI из документации dsh |
| `dsh-ui-settings.png` | `docs/user/guide/deepseek-chat-import-settings.png` | — | скриншот Settings из документации dsh |

Скриншоты — это документация апстрима, не наш прогон. dsh не запускался: в правилах слота
запрещены установки и live-прогоны, а репозиторий требует `pnpm install` + `pnpm run build`.

## Hermes (локальная reverse-копия)

Источник: `/home/deck/Desktop/jubilant-octo-pancake-main/licensed/hermes-reverse` — reverse-разбор
`NousResearch/hermes-agent`, MIT, Copyright (c) 2025 Nous Research. В README копии закреплён
commit `f301e86` (2026-11-02); фактический HEAD sparse-checkout `repo/` —
`e385ca1e7f2f013197f23c7e7bae3e724df7e4b6` (2026-11-09). См. `../REMAINING.md`, блокер B1.
Копия только читалась и не изменялась.

| Файл | Источник в hermes-reverse | Строки | О чём |
|---|---|---|---|
| `hermes-index-topology.md` | `README.md` | 26–53 | топология «один агент — много поверхностей», 10 выводов |
| `hermes-agent-loop.md` | `AGENT_LOOP.md` | 11–42 | условие цикла, `max_iterations`, `iteration_budget`, grace-call |
| `hermes-retry-fallback.md` | `AGENT_LOOP.md` | 109–127 | 3 ретрая, классификатор ошибок, circuit breakers, eager fallback |
| `hermes-compaction.md` | `AGENT_LOOP.md` | 76–107 | триггеры компрессии, пороги, in-place/rotation, anti-thrash |
| `hermes-tools-registry.md` | `TOOLS.md` | 7–47 | self-registration при импорте, AST-discovery, `check_fn`, toolsets |
| `hermes-approvals.md` | `TOOLS.md` | 183–222 | floors до bypass, manual/smart/off, «silence is not consent» |
| `hermes-delegation.md` | `TOOLS.md` | 224–241 | делегирование: наследование toolsets, лимиты, фоновая делегация |
| `hermes-plugins.md` | `CLI_CONFIG_PLUGINS_CRON.md` | 182–226 | discovery/order, `plugin.yaml`, gate, `PluginContext`, capabilities |
| `hermes-cron.md` | `CLI_CONFIG_PLUGINS_CRON.md` | 228–298 | `cron/jobs.json`, `parse_schedule`, tick 60s, at-most-once, catch_up |
| `hermes-cli.md` | `CLI_CONFIG_PLUGINS_CRON.md` | 5–60 | entrypoints, ~60 subcommands, slash-команды, oneshot/stream-json |
| `hermes-memory.md` | `STATE_AND_MEMORY.md` | 136–173 | `MemoryProvider`, MEMORY.md/USER.md, external provider, redaction |
| `hermes-skills.md` | `STATE_AND_MEMORY.md` | 175–216 | SKILL.md, progressive disclosure, `skill_manage`, quarantine |
| `hermes-state-sqlite.md` | `STATE_AND_MEMORY.md` | 5–30 | SQLite как движок состояния, schema 32, таблицы, leases |
| `hermes-http-api.md` | `GATEWAY.md` | 236–286 | OpenAI Chat Completions/Responses, `/v1/runs`, auth ≥16 символов |
| `hermes-gateway-concurrency.md` | `GATEWAY.md` | 164–193 | слои конкурентности, busy policy, crash recovery |
| `hermes-security-model.md` | `SECURITY.md` | 5–23 | «локальный агент с полномочиями пользователя, не sandbox» |
| `hermes-risk-register.md` | `SECURITY.md` | 139–168 | реестр рисков и рекомендации «если строить похожее» |
| `hermes-extension-points.md` | `ARCHITECTURE.md` | 148–177 | точки расширения и принципы, видимые в коде |

## Чего здесь нет

- Живых прогонов dsh/Hermes и их скриншотов с нашей машины: запрещены установки и live-прогоны.
- Скриншотов нашего TUI (`sqwidix chat`): интерактивный REPL требует TTY; снимался только
  неинтерактивный capture команд.
