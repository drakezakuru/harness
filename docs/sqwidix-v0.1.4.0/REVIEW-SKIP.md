# REVIEW-SKIP — список «не брать» и «у нас лучше» (0.1.4.0)

Сгенерировано машиной из `proposals-registry.json` + `decisions.json` (merge_registry.py); руками не редактировать.
Это все 98 пунктов, не вошедших в работу: 55 «не брать» + 43 «у нас лучше». Отложенные 28 — отдельно в `docs/sqwidix-deferred/BACKLOG.md`.

**Как вернуть пункт в работу:** отметь `[x]` у нужных строк (или просто напиши их id в чате) — я переключу их в `decisions.json` на `accepted`, перегенерирую реестр, и пункт попадёт в план работ. Ничего вручную не правится.

---

## 1. «Не брать» — отклонено (55)

*причина отказа — по смыслу описания (дубль, лишнее, риск)*

### слот 0.1.3.2 — OpenAI Codex CLI, Google Gemini CLI

- [ ] **S132-05** · approvals · риск medium · Apache-2.0 · из `codex core/src/guardian/*, ext/guardian-reviewer/src/lib.rs:95 (REVIEW_TIMEOUT 90s)`
      «Второе мнение»: при JEV p_no 0.4–0.6 и разрушительном действии — read-only ревьюер с жёстким лимитом времени 30 с, вердикт в jev.log; пороги 0.6/0.4 не меняются
- [ ] **S132-11** · headless · риск medium · Apache-2.0 · из `codex exec/src/cli.rs:85-86`
      run --output-schema FILE — JSON Schema для finish-пейлоада, fail-closed при несоответствии
- [ ] **S132-14** · sessions · риск low · Apache-2.0 · из `codex rollout/src/compression.rs:26 (.zst)`
      Сжатие старых транскриптов (gzip) по TTL с читаемым хвостом
- [ ] **S132-15** · protocol · риск high · Apache-2.0 · из `codex app-server-protocol/src/rpc.rs:1-2`
      JSON-RPC 2.0 фасад поверх sidecar для внешних клиентов
- [ ] **S132-17** · memory · риск low · — · из `codex config/src/config_toml.rs:76`
      Бюджет байт на проектные инструкции (project_doc_max_bytes = 32 KiB)
- [ ] **S132-23** · sandbox · риск medium · Apache-2.0 · из `gemini-cli packages/core/src/sandbox/linux/bwrapArgsBuilder.ts:38-46`
      bwrap --unshare-all/--share-net для изоляции инструментов

### слот 0.1.3.3 — opencode, flecten (AGPL: UX only)

- [ ] **S133-12** · Twin · риск high · AGPL-3.0 (UX-only) · из `flecten v0.2.6 (UX): docs/TWIN.md`
      Не тащить Twin: персона, импорт 10 харнессов, 200 правил, вклинивание в первом лице. Тяжело, субъективно, дублирует reviewer/arbiter, AGPL-UX.
- [ ] **S133-16** · LSP · риск high · MIT + AGPL-3.0 (UX-only) · из `opencode v2.5.1: packages/schema/src/config/lsp.ts и TODO в коде; flecten v0.2.6 (UX): docs/TOOLS.md`
      Не добавлять LSP-действие в ядро: в opencode 2.5.1 LSP — заготовка (TODO в edit/write/file-mutation), у flecten это тяжёлый слой с постоянными серверами и tsserver. Наш code-search (AST+BM25) покрывает базовый сценарий без внешних процессов.
- [ ] **S133-17** · Сессии · риск medium · MIT · из `opencode v2.5.1: CHANGELOG.md (#55716)`
      Не возвращать публичные share-ссылки: в opencode 2.5.1 backend и /share удалены, остались ключ share и колонка share_url. Наш экспорт Markdown (sessions export, review session) достаточно.
- [ ] **S133-22** · Провайдеры · риск medium · MIT · из `opencode v2.5.1: providers.mdx, models.mdx`
      Не встраивать каталог models.dev в ядро: у opencode это сетевой каталог с вариантами и caps, у нас execution_policy намеренно минимален. Достаточно статического списка моделей в конфиге и doctor.

### слот 0.1.3.4 — OpenHands, goose

- [ ] **S134-03** · events · риск medium · MIT · из `OpenHands: src/types/agent-server/session-frames.ts (73d5cea)`
      Durable/transient кадры + streaming delta (item_started/delta/item_aborted) с seq
- [ ] **S134-06** · sandbox · риск high · MIT · из `OpenHands: docker-sandbox.md, backend-setup/modal.md, backends.md (73d5cea)`
      Плагинные sandbox-бэкенды (Docker/Modal/DigitalOcean/K8s) на разговор
- [ ] **S134-10** · scheduler · риск medium · Apache-2.0 · из `goose: crates/goose/src/scheduler/, crates/goose-cli/src/cli.rs (69c60d3)`
      Cron-планировщик рецептов (schedule add/list/remove/sessions/run-now, 6-полевой cron, paused/running)
- [ ] **S134-14** · security · риск medium · Apache-2.0 · из `goose: crates/goose/src/security/ (69c60d3)`
      Prompt-injection scanner + egress inspector на результаты инструментов
- [ ] **S134-17** · resume · риск low · Apache-2.0 · из `goose: crates/goose-cli/src/cli.rs (69c60d3)`
      Session --fork/--edit/--history
- [ ] **S134-20** · acp · риск high · Apache-2.0 · из `goose: crates/goose-cli/src/cli.rs, documentation/docs/oi-kit/acp (69c60d3)`
      ACP по HTTP/WebSocket (goose serve, X-Secret-Key, origin-allowlist)
- [ ] **S134-22** · automation · риск medium · MIT · из `OpenHands: src/routes/automation-*.tsx (73d5cea)`
      Automations dashboard: расписание/webhook, события, git-sync, шаблоны
- [ ] **S134-24** · context · риск low · Apache-2.0 · из `goose: crates/goose/src/context_mgmt/mod.rs (69c60d3)`
      Авто-компакция по порогу 225 000 токенов под price tier (не максимум запроса)
- [ ] **S134-27** · cli · риск high · Apache-2.0 · из `goose: crates/goose-cli/src/commands/gateway.rs, roam.rs (69c60d3)`
      gateway (внешние платформы, pairing) и roam/P2P-агенты
- [ ] **S134-29** · acp · риск high · Apache-2.0 · из `goose: documentation/docs/guides/acp-providers.md, crates/goose/src/providers/*_acp.rs (69c60d3)`
      ACP-агенты как провайдеры (Claude Code/Codex/Copilot/Cursor/Gemini/Pi/Amp)

### слот 0.1.3.5 — Aider, Cline

- [ ] **S135-03** · edit-protocol · риск high · Apache-2.0 · из `aider@5dc9490: aider/coders/udiff_coder.py; aider/website/docs/unified-diffs.md`
      Добавить unified-diff формат (udiff) с частичным применением хунков
- [ ] **S135-11** · rules · риск low · Apache-2.0 · из `cline@271201e: docs/customization/cline-rules.mdx`
      Тумблеры включения/выключения каждого правила
- [ ] **S135-23** · watch · риск low · Apache-2.0 · из `aider@5dc9490: aider/watch.py; aider/watch_prompts.py`
      --watch-files с AI-комментариями AI! и AI?
- [ ] **S135-24** · voice · риск low · Apache-2.0 · из `aider@5dc9490: aider/voice.py`
      Запись и транскрипция голосового ввода
- [ ] **S135-25** · rules · риск low · Apache-2.0 · из `aider@5dc9490: aider/repo.py; cline@271201e: docs/resources/deprecations.mdx`
      .aiderignore и .clineignore как фильтр доступа к файлам
- [ ] **S135-26** · history · риск medium · Apache-2.0 · из `cline@271201e: docs/core-workflows/task-management.mdx`
      Полнотекстовый поиск по истории задач с сортировкой по цене и токенам
- [ ] **S135-27** · context · риск low · Apache-2.0 · из `cline@271201e: docs/resources/deprecations.mdx; docs/harness/ПЛАНЫ/H-SCAN-HARNESSES-ВНЕДРЕНИЕ.md #9`
      Focus Chain / todo-лист как отдельный слой

### слот 0.1.3.6 — SWE-agent, mini-swe-agent

- [ ] **S136-12** · оценка · риск medium · MIT · из `W: agent/reviewer.py 664 строки, ScoreRetryLoop/ChooserRetryLoop`
      Retry loop с LLM-ревьюером: N попыток на инстанс, оценка каждого сабмишена (n_sample=5, среднее, штраф), выбор лучшей
- [ ] **S136-16** · протокол · риск medium · MIT · из `M: execute_actions исполняет список действий`
      Разрешать несколько действий в одном ответе (как swebench.yaml: one or more bash tool calls)
- [ ] **S136-19** · промпт · риск low · MIT · из `W: config/demonstrations.md, add_demonstrations_to_history`
      Демонстрации/few-shot траектории в промпте (templates.demonstrations)
- [ ] **S136-20** · публикация · риск high · MIT · из `W: run/hooks/open_pr.py 244 строки`
      Хук open_pr: ветка, коммит, PR из issue
- [ ] **S136-22** · вход · риск low · MIT · из `W: GithubIssue, problem_statement.py:128-154`
      Источник задачи GithubIssue (URL -> текст issue через API)

### слот 0.1.3.7 — Qwen Code, Kilo Code

- [ ] **S137-07** · субагенты · риск low · MIT · из `kilocode docs/automate/agent-manager.md (Kilo Swarm)`
      Общая доска board_post/board_read для детей без wake/назначения
- [ ] **S137-08** · субагенты · риск medium · MIT · из `kilocode docs/customize/custom-subagents.md`
      task_id-возобновление упавшего/прерванного ребёнка
- [ ] **S137-09** · субагенты · риск medium · Apache-2.0 · из `qwen-code packages/core/src/tools/team-plan-approval.ts`
      Plan-before-act: ребёнок сдаёт план, лидер одобряет (team_plan_approval)
- [ ] **S137-10** · субагенты · риск medium · Apache-2.0 · из `qwen-code packages/core/src/agents/team/mailbox.ts`
      Файловая почта между детьми (mutex + proper-lockfile + atomic write)
- [ ] **S137-14** · маркетплейс · риск medium · MIT · из `kilocode packages/opencode/src/kilocode/marketplace/companions.ts`
      Companion skills у MCP-сервера с receipts владения и удалением вместе с MCP
- [ ] **S137-18** · права · риск low · MIT · из `kilocode packages/opencode/src/session/processor.ts:528`
      doom_loop: при повторяющемся падении спрашивать владельца, а не останавливаться
- [ ] **S137-21** · промпт · риск low · Apache-2.0 · из `qwen-code packages/core/src/core/prompts.ts:1337-1400`
      Модель-специфичные примеры вызова инструмента + фильтр по объявленным действиям
- [ ] **S137-22** · промпт · риск low · Apache-2.0 · из `qwen-code packages/core/src/services/turn-tool-call-cap.ts`
      Per-turn cap на число tool calls (model.maxToolCallsPerTurn)
- [ ] **S137-23** · лимиты · риск high · Apache-2.0 · из `qwen-code packages/core/src/goals/goal-protocol.ts:44`
      Token-budget 30M по умолчанию у автономной цели
- [ ] **S137-24** · лимиты · риск medium · Apache-2.0 · из `qwen-code docs/users/features/goals.md`
      Verifier-окно 256000 байт / 8000 на запись
- [ ] **S137-26** · сессии · риск high · MIT · из `kilocode docs/automate/agent-manager.md`
      Agent Manager: панель параллельных worktree-сессий
- [ ] **S137-28** · CLI · риск medium · Apache-2.0 · из `qwen-code docs/users/features/scheduled-tasks.md`
      /loop как cron-планировщик промптов в живой сессии
- [ ] **S137-29** · интеграции · риск high · Apache-2.0 · из `qwen-code packages/channels/`
      Chat-каналы (Telegram/Feishu/DingTalk/WeChat и др.) как поверхности
- [ ] **S137-32** · расширяемость · риск high · Apache-2.0 · из `qwen-code packages/core/src/extension/`
      Каталог плагинов (hooks/tools/providers) как в extension-системе

### слот 0.1.3.8 — DeepSeek Harness, Hermes

- [ ] **S138-12** · memory/persistent · риск medium · MIT · из `HE (исторический референс v0.1.1; STATE_AND_MEMORY.md)`
      Файловая память между запусками MEMORY.md/USER.md с бюджетами, threat scan и frozen prompt snapshot.
- [ ] **S138-13** · gateway/http-api · риск high · MIT · из `HE (исторический референс v0.1.1; api_server.py)`
      OpenAI-совместимый HTTP API (/v1/chat/completions, /v1/responses, /v1/runs SSE) поверх харнесса.
- [ ] **S138-18** · approvals/floors · риск low · MIT · из `HE (исторический референс v0.1.1; approval_floors.py)`
      Hardline floors (catastrophic commands) до любых bypass-режимов.
- [ ] **S138-20** · memory-engines/precedence · риск low · MIT · из `HE (исторический референс v0.1.1; reversed discovery)`
      Правило bundled > user > project для движков памяти/контекста, чтобы рабочий каталог не подменял встроенный провайдер.
- [ ] **S138-22** · ui/hmr · риск high · MIT · из `DSH (dsh-hmr)`
      Hot module reload конфигурации плагинов.
- [ ] **S138-23** · plugins/profiles · риск high · MIT · из `DSH (profiles/bundles/patch layers)`
      Профили = упорядоченные bundle-слои + patch по id строки + home/--patch оверлеи.

### слот 0.1.3.9 — ZCode self-audit, Codebuff

- [ ] **S139-08** · interface · риск high · closed (UX-only) · из `ZCode plugin ui.surfaces + documents/pdf/presentations/spreadsheets`
      Word/PDF/PPTX/XLSX viewer panels with show_in_viewer and quote highlighting
- [ ] **S139-15** · protocol · риск medium · Apache-2.0 · из `Codebuff repair-tool-json, TOOL_NAME_ALIASES`
      auto-repair of malformed tool-call JSON and aliases for invented tool names before the protocol error counter
- [ ] **S139-16** · tools · риск medium · Apache-2.0 · из `Codebuff run-terminal-command`
      terminal command broker (process-group root, self-reap) and shell-mismatch hints

## 2. «У нас лучше» — оставляем своё (43)

*в Sqwidix уже есть эквивалент или своя механика лучше*

### слот 0.1.3.2 — OpenAI Codex CLI, Google Gemini CLI

- [ ] **S132-08** · sandbox · риск low · — · из `codex protocol/src/protocol.rs WritableRoot; gemini-cli services/sandboxManager.ts:198-211`
      Защита метаданных внутри workspace (.git, .harness, harness.toml и др.) как read-only подпутей
- [ ] **S132-19** · error-handling · риск low · Apache-2.0 · из `codex core/src/session/turn.rs:3551-3556`
      Отдельный класс «обрыв стрима» с отбрасыванием частичного текста (уже реализовано в _read_sse)
- [ ] **S132-21** · approvals · риск low · Apache-2.0 · из `codex tui snapshot approval_modal_exec (option 2), with_cached_approval`
      Сессионный кэш «не спрашивать для команд, начинающихся с X»
- [ ] **S132-22** · sandbox · риск low · Apache-2.0 · из `gemini-cli packages/core/src/services/sandboxManager.ts:198-211`
      Маскирование .env/.env.* и .git в песочнице
- [ ] **S132-24** · protocol · риск low · Apache-2.0 · из `gemini-cli packages/core/src/core/client.ts:86`
      Явный предохранитель витков агентного цикла (MAX_TURNS=100)
- [ ] **S132-25** · error-handling · риск low · Apache-2.0 · из `codex core/src/responses_retry.rs:71-86`
      Не ретраить семантические ошибки, только транспортные
- [ ] **S132-26** · sessions · риск medium · Apache-2.0 · из `gemini-cli docs/cli/checkpointing.md`
      /restore через теневой git-репозиторий

### слот 0.1.3.3 — opencode, flecten (AGPL: UX only)

- [ ] **S133-18** · Безопасность · риск low · n/a (наш код) · из `Sqwidix 2f3ccc2: actions.py, loop.py; opencode permissions.mdx (scanner); flecten docs/TOOLS.md (bash/terminal)`
      Оставить запрет shell (T-32) и строгий счётчик ошибок протокола (5 — стоп): у конкурентов shell-сканер и PTY — большой и неполный слой, а пустой/неразобранный ответ у нас всегда ошибка протокола.
- [ ] **S133-19** · Субагенты · риск low · n/a (наш код) · из `Sqwidix 2f3ccc2: children.py; opencode agents.mdx`
      Оставить пересечение прав ребёнка с родителем и запрет порождения детей: opencode явно разрешает субагенту собственную политику, не подмножество родителя; наша модель безопаснее.
- [ ] **S133-20** · Сессии · риск low · n/a (наш код) · из `Sqwidix 2f3ccc2: контракт §12; opencode session/sql.ts; flecten docs/ARCHITECTURE.md`
      Оставить файловую сессию (session.jsonl, checkpoint.json, jev.log, artifacts/) вместо SQLite: opencode несёт SQLite+drizzle+миграции+blob-store, flecten — events.jsonl+fsync+индексы. Наш формат проще читать и переносить.

### слот 0.1.3.4 — OpenHands, goose

- [ ] **S134-12** · errors · риск low · Apache-2.0 · из `goose: crates/goose/src/agents/large_response_handler.rs (69c60d3)`
      Слив больших ответов инструментов в файл с ссылкой (порог 200k символов)
- [ ] **S134-13** · permissions · риск medium · Apache-2.0 · из `goose: crates/goose/src/permission/permission_judge.rs, goose_mode.rs (69c60d3)`
      LLM-судья read-only + SmartApprove (спрашивать только чувствительные вызовы)
- [ ] **S134-19** · cli · риск low · Apache-2.0 · из `goose: crates/goose-cli/src/cli.rs (OutputOptions) (69c60d3)`
      Headless --output-format json|stream-json
- [ ] **S134-23** · providers · риск low · Apache-2.0 · из `goose: crates/goose/src/providers/inventory/ (69c60d3)`
      Provider inventory: план обновления, причины пропуска, unknown-доступность
- [ ] **S134-26** · errors · риск low · Apache-2.0 · из `goose: crates/goose-cli/src/cli.rs (69c60d3)`
      max_turns default 1000 + max_tool_repetitions для остановки петель

### слот 0.1.3.5 — Aider, Cline

- [ ] **S135-05** · git · риск low · Apache-2.0 · из `aider@5dc9490: aider/repo.py; aider/website/docs/git.md`
      Dirty-commit пользовательских изменений перед правкой агента
- [ ] **S135-13** · approvals · риск low · Apache-2.0 · из `cline@271201e: docs/features/auto-approve.mdx`
      Модель сама помечает команду requires_approval
- [ ] **S135-19** · checkpoints · риск medium · Apache-2.0 · из `cline@271201e: sdk/packages/core/src/hooks/checkpoint-hooks.ts; sdk/packages/core/src/session/checkpoint-restore.ts`
      Shadow-git со stash-коммитами и git clean -fd при restore
- [ ] **S135-20** · rules · риск low · Apache-2.0 · из `cline@271201e: docs/customization/cline-rules.mdx`
      .clinerules, .cursorrules, .windsurfrules и AGENTS.md как единая иерархия правил
- [ ] **S135-21** · mcp · риск low · Apache-2.0 · из `cline@271201e: docs/mcp/mcp-overview.mdx; docs/features/auto-approve.mdx`
      Per-tool autoApprove для MCP-инструментов
- [ ] **S135-22** · telemetry · риск low · Apache-2.0 · из `aider@5dc9490: aider/analytics.py; cline@271201e: docs/enterprise-solutions/monitoring/telemetry.mdx`
      Opt-out телеметрии через DO_NOT_TRACK и файл настроек

### слот 0.1.3.6 — SWE-agent, mini-swe-agent

- [ ] **S136-11** · безопасность · риск low · MIT · из `W: ToolFilterConfig, tools/tools.py:29-72`
      Blocklist команд (vim, nano, python -m venv, make и т.п.) как замена политики
- [ ] **S136-13** · контекст · риск low · MIT · из `W: agent/history_processors.py 399 строк`
      7 конфигурируемых history processors (LastNObservations, ClosedWindow, CacheControl, RemoveRegex и др.)
- [ ] **S136-14** · бюджет · риск medium · MIT · из `W: GenericAPIModelConfig; M: AgentConfig.cost_limit`
      Денежный лимит как основной (per_instance_cost_limit=3.0 USD, cost_limit=3.0)
- [ ] **S136-15** · бюджет · риск high · MIT · из `W: models.py:125-139; M: abort_exceptions`
      max_input_tokens/max_output_tokens и остановка по ContextWindowExceededError
- [ ] **S136-17** · интерфейс · риск low · MIT · из `M: agents/interactive.py 209 строк`
      Интерактивные approvals confirm/yolo/human с whitelist-regex и поднятием лимитов вводом
- [ ] **S136-18** · интерфейс · риск low · MIT · из `W: inspector_cli.py 493 + inspector/server.py 354; M: run/utilities/inspector.py 316`
      Отдельный просмотрщик траекторий (textual-пейджер + web на stdlib http.server)
- [ ] **S136-21** · протокол · риск low · MIT · из `W: FunctionCallingParser.error_message; M: format_error_template`
      Один общий format_error_template на все ошибки

### слот 0.1.3.7 — Qwen Code, Kilo Code

- [ ] **S137-15** · маркетплейс · риск low · — · из `наш harness/src/harness/skills_marketplace.py`
      Обязательный sha256 + https-only + pin IP + запрет cross-origin — сохранить как преимущество
- [ ] **S137-17** · права · риск low · MIT · из `kilocode docs/getting-started/settings/auto-approving-actions.md`
      .env и *.env.* спрашивать всегда, .env.example разрешать
- [ ] **S137-25** · сессии/файлы · риск medium · MIT · из `kilocode packages/kilo-docs/pages/code-with-ai/features/checkpoints.md`
      Checkpoints-снапшоты с revert по сообщению
- [ ] **S137-30** · телеметрия · риск low · MIT · из `kilocode docs/getting-started/settings/product-telemetry.md`
      Opt-out телеметрии с приоритетами по клиентам

### слот 0.1.3.8 — DeepSeek Harness, Hermes

- [ ] **S138-14** · security/in-process · риск high · MIT · из `DSH (plugin-manager: Host code in-process)`
      Плагины исполняются in-process вне workspace sandbox, установка через pnpm, build-скрипты с approval.
- [ ] **S138-15** · tools/parallel · риск medium · MIT · из `DSH (ToolExecutionMode)`
      Режим parallel / exclusive на инструмент и барьеры порядка.
- [ ] **S138-16** · session/log · риск medium · MIT · из `DSH (session log, model-visible means logged)`
      Append-only журнал как единственный источник контекста + миграции поколений vN->vN+1.
- [ ] **S138-17** · compaction · риск medium · MIT · из `DSH (compaction/start -> summary -> compaction/end)`
      Компакция как capability seam с lease, shadowedSeqs и image-offload.
- [ ] **S138-19** · skills/quarantine · риск medium · MIT · из `HE (исторический референс v0.1.1; skills hub)`
      Quarantine -> scan -> provenance lock при установке скиллов.
- [ ] **S138-21** · cli/headless · риск low · MIT · из `DSH (headless profile)`
      --profile headless "job" — одна сессия, финальный ответ, выход.
- [ ] **S138-24** · tools/spill · риск low · MIT · из `HE (spillover) + DSH (resultBudget)`
      Порог результата -> артефакт с превью и путём, чтобы большой вывод не съедал контекст.
- [ ] **S138-25** · session/handoff · риск medium · MIT · из `HE (gateway crash recovery / delivery ledger)`
      Терминальная квитанция и resume после SIGKILL, died/unknown вместо выдуманного статуса.

### слот 0.1.3.9 — ZCode self-audit, Codebuff

- [ ] **S139-05** · network · риск medium · closed (UX-only) · из `ZCode WebFetch (15-min cache, small fast model)`
      web_fetch via a cheap mini model with summarization and cache
- [ ] **S139-09** · mcp · риск high · closed (UX-only) · из `ZCode zcode-guide (workspace MCP trusted by default)`
      auto-connect MCP servers from the workspace scope
- [ ] **S139-14** · trust · риск low · Apache-2.0 · из `Codebuff agent-dir-trust`
      y/N trust gate for repository .agents/mcp.json with control-character escaping and a 0600 store

---

_Сгенерировано: 2026-12-11T16:38:29Z; всего пунктов: 201 (75 accepted / 55 rejected / 28 deferred / 43 keep)._
