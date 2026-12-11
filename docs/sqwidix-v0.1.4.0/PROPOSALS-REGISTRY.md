# Реестр предложений серии 0.1.3.2–0.1.3.9 (сборка 0.1.4.0)

- База серии: `2f3ccc2`; слоты зафиксированы в ветках `harness-study/*`.
- Сгенерировано машинно `merge_registry.py` 2026-12-11T16:38:29Z; ручная правка реестра запрещена.
- Всего предложений: 201. Решения владельца проставляются только через `--decisions decisions.json` (id → accepted/rejected/deferred).

## Сводка

| Слот | Харнессы | Предложений | take | skip | ours-better | коммит слота |
|---|---|---|---|---|---|---|
| 0.1.3.2 | OpenAI Codex CLI, Google Gemini CLI | 26 | 14 | 5 | 7 | `05ec5292b838` |
| 0.1.3.3 | opencode, flecten (AGPL: UX only) | 22 | 15 | 4 | 3 | `1163b1671f93` |
| 0.1.3.4 | OpenHands, goose | 29 | 14 | 10 | 5 | `721e5489cb85` |
| 0.1.3.5 | Aider, Cline | 27 | 14 | 7 | 6 | `2e58f2c4f120` |
| 0.1.3.6 | SWE-agent, mini-swe-agent | 22 | 10 | 5 | 7 | `c8bf9d51e6be` |
| 0.1.3.7 | Qwen Code, Kilo Code | 32 | 14 | 14 | 4 | `e0e1ebb4c72a` |
| 0.1.3.8 | DeepSeek Harness, Hermes | 25 | 11 | 6 | 8 | `59c4fa7eb7b4` |
| 0.1.3.9 | ZCode self-audit, Codebuff | 18 | 12 | 3 | 3 | `e242755c95e6` |
| **итого** | — | **201** | **104** | **54** | **43** | — |

Риски по всему реестру: high=24, low=102, medium=75.
Решения владельца: 75 accepted, 55 rejected, 28 deferred, 43 keep (у нас лучше — без изменений), 0 без решения.

## Слот 0.1.3.2 — OpenAI Codex CLI, Google Gemini CLI

| id | область | изменение | риск | лицензия | источник | рекомендация | решение |
|---|---|---|---|---|---|---|---|
| `S132-01` | error-handling | Перед решением «пустой финальный текст» нормализовать невидимый контент: убрать zero-width (U+200B–U+200D, U+FEFF, U+200E, U+200F) и HTML-комментарии, затем trim; пусто после нормализации — empty_final, иначе обычный разбор JSON | low | Apache-2.0 | gemini-cli packages/core/src/core/geminiChat.ts:1799-1814 | take | accepted |
| `S132-02` | error-handling | Разделить коды протокола: thinking_only (в ответе только <think>/reasoning) и blocked_by_finish_reason (safety/recitation/content_filter/other) вместо общего empty_final/invalid_json; code и finish_reason — в session.jsonl | low | Apache-2.0 | gemini-cli geminiChat.ts:385-407, utils/constants.ts:20-40 | take | accepted |
| `S132-03` | error-handling | В событие protocol_error писать provider response_id (если провайдер его отдаёт) рядом с finish_reason и кодом — чтобы K2 разбирался по журналу | low | Apache-2.0 | codex protocol/src/error.rs:127-137 (ResponseIncompleteError) | take | accepted |
| `S132-04` | error-handling | Опциональный повтор на empty_final: один повтор того же запроса с nudge-строкой в конце messages (не в system), счётчик ошибок протокола не сбрасывается; по умолчанию off, K2 считается по строгому счётчику | medium | Apache-2.0 | gemini-cli geminiChat.ts:316-380,1170-1190 (applyRetryNudge) | take | accepted |
| `S132-05` | approvals | «Второе мнение»: при JEV p_no 0.4–0.6 и разрушительном действии — read-only ревьюер с жёстким лимитом времени 30 с, вердикт в jev.log; пороги 0.6/0.4 не меняются | medium | Apache-2.0 | codex core/src/guardian/*, ext/guardian-reviewer/src/lib.rs:95 (REVIEW_TIMEOUT 90s) | take | rejected |
| `S132-06` | approvals | Декларативные правила .harness/policy.toml: prefix/regex → allow\|deny\|ask, deny убирает действие из списка, предложенного модели; линейные шаблоны с ограничением длины и числа правил | medium | Apache-2.0 | gemini-cli docs/reference/policy-engine.md | take | deferred |
| `S132-07` | approvals | Класс «только человек» (human): правило, которое не может удовлетворить ни JEV, ни авто-ревьюер — только явное подтверждение владельца; в non-interactive — permission_required и остановка | low | Apache-2.0 | codex execpolicy-rules/src/decision.rs:9-19 (PromptUser) | take | accepted |
| `S132-08` | sandbox | Защита метаданных внутри workspace (.git, .harness, harness.toml и др.) как read-only подпутей | low | — | codex protocol/src/protocol.rs WritableRoot; gemini-cli services/sandboxManager.ts:198-211 | ours-better | keep |
| `S132-09` | headless | run --output-format json — один финальный объект {session_id, response, stats, error, warnings} для простых скриптов; JSONL остаётся при --json | low | Apache-2.0 | gemini-cli packages/core/src/output/json-formatter.ts:14-46 | take | accepted |
| `S132-10` | headless | run --ephemeral — не писать сессию/чекпоинт на диск (CI/корпус); handoff для эфемерной сессии отвечает кодом 2 | low | Apache-2.0 | codex exec/src/cli.rs:72-73 | take | accepted |
| `S132-11` | headless | run --output-schema FILE — JSON Schema для finish-пейлоада, fail-closed при несоответствии | medium | Apache-2.0 | codex exec/src/cli.rs:85-86 | skip | rejected |
| `S132-12` | sessions | /rewind — выбор «разговор+файлы / только разговор / только файлы» поверх checkpoint.json и write-journal receipts | medium | Apache-2.0 | gemini-cli docs/cli/rewind.md | take | accepted |
| `S132-13` | sessions | Явный маркер усечения при сохранении усечённого наблюдения в session.jsonl/transcript | low | Apache-2.0 | codex rollout/src/policy.rs:14-30 (PERSISTED_*_TRUNCATION_MARKER) | take | accepted |
| `S132-14` | sessions | Сжатие старых транскриптов (gzip) по TTL с читаемым хвостом | low | Apache-2.0 | codex rollout/src/compression.rs:26 (.zst) | skip | rejected |
| `S132-15` | protocol | JSON-RPC 2.0 фасад поверх sidecar для внешних клиентов | high | Apache-2.0 | codex app-server-protocol/src/rpc.rs:1-2 | skip | rejected |
| `S132-16` | memory | Иерархия AGENTS.md: корень проекта (маркер .git) → cwd, AGENTS.override.md, fallback-имена, с пометкой untrusted в промпте | medium | Apache-2.0 | codex core/src/agents_md.rs:1-26 | take | accepted |
| `S132-17` | memory | Бюджет байт на проектные инструкции (project_doc_max_bytes = 32 KiB) | low | — | codex config/src/config_toml.rs:76 | skip | rejected |
| `S132-18` | interface | /status показывает токены (in/out) рядом с USD и шагами | low | Apache-2.0 | codex /status + exec/src/exec_events.rs:62-78 | take | accepted |
| `S132-19` | error-handling | Отдельный класс «обрыв стрима» с отбрасыванием частичного текста (уже реализовано в _read_sse) | low | Apache-2.0 | codex core/src/session/turn.rs:3551-3556 | ours-better | keep |
| `S132-20` | error-handling | Сообщение с временем повтора (UTC) при 429/Retry-After — в консоль и handoff | low | Apache-2.0 | codex core/src/responses_retry.rs:44-68 | take | accepted |
| `S132-21` | approvals | Сессионный кэш «не спрашивать для команд, начинающихся с X» | low | Apache-2.0 | codex tui snapshot approval_modal_exec (option 2), with_cached_approval | ours-better | keep |
| `S132-22` | sandbox | Маскирование .env/.env.* и .git в песочнице | low | Apache-2.0 | gemini-cli packages/core/src/services/sandboxManager.ts:198-211 | ours-better | keep |
| `S132-23` | sandbox | bwrap --unshare-all/--share-net для изоляции инструментов | medium | Apache-2.0 | gemini-cli packages/core/src/sandbox/linux/bwrapArgsBuilder.ts:38-46 | skip | rejected |
| `S132-24` | protocol | Явный предохранитель витков агентного цикла (MAX_TURNS=100) | low | Apache-2.0 | gemini-cli packages/core/src/core/client.ts:86 | ours-better | keep |
| `S132-25` | error-handling | Не ретраить семантические ошибки, только транспортные | low | Apache-2.0 | codex core/src/responses_retry.rs:71-86 | ours-better | keep |
| `S132-26` | sessions | /restore через теневой git-репозиторий | medium | Apache-2.0 | gemini-cli docs/cli/checkpointing.md | ours-better | keep |

## Слот 0.1.3.3 — opencode, flecten (AGPL: UX only)

| id | область | изменение | риск | лицензия | источник | рекомендация | решение |
|---|---|---|---|---|---|---|---|
| `S133-01` | Режимы | Добавить plan-режим в sqwidix chat: --mode plan и /plan /build. В plan разрешены чтение, поиск, web, ask_user, finish; write запрещён везде, кроме одного каталога планов (например <session>/plan/); spawn — только read-only роли. В системный промпт — инструкция не реализовывать, а попросить переключиться. Режим — свойство сессии, не глобальный конфиг. | low | MIT | opencode v2.5.1: packages/core/src/plugin/plan.ts, agents.mdx | take | accepted |
| `S133-02` | Права | Ввести [permissions]: упорядоченные правила {action, resource, effect}, effect allow\|deny\|ask, последнее совпавшее побеждает, по умолчанию ask. Проверять до JEV: deny и жёсткий пол безопасности сильнее JEV; allow не отменяет JEV для опасных. Действия — имена из actions.py. | medium | MIT | opencode v2.5.1: permissions.mdx, packages/core/src/permission.ts | take | deferred |
| `S133-03` | Права | Сохранённые разрешения once / always / reject с project-scope и policy epoch. always сохраняет предложенный паттерн (путь, сайт, ID скилла/роли), не перекрывает deny и жёсткий пол; reject отклоняет все ожидающие запросы сессии; allow_session — только текущая сессия/чат и текущая эпоха политики. | medium | MIT + AGPL-3.0 (UX-only) | opencode v2.5.1: permissions.mdx; flecten v0.2.6 (UX): docs/SECURITY.md | take | deferred |
| `S133-04` | Субагенты | Фоновый spawn: вызов возвращает child_id сразу, родитель получает событие завершения (в консоль/сессию — background-result), может продолжать работу; wait_children остаётся блокирующим для сценария дождаться всех. Продолжение ребёнка — по child_id. | medium | MIT | opencode v2.5.1: tool/plugin/subagent.ts, agents.mdx | take | accepted |
| `S133-05` | Ошибки | На последнем шаге мягкого лимита — явный текст: инструменты больше не исполняются, ответь текстом, что сделано, что осталось, что дальше. При обрыве по length — отдельная инструкция не извиняться, не повторяться, разбить остаток на меньшие куски. Оба текста — часть протокола, не промпт-совет. | low | MIT | opencode v2.5.1: session/runner/llm.ts (MAX_STEPS_PROMPT, CONTINUE_AFTER_OUTPUT_LIMIT) | take | accepted |
| `S133-06` | Плагины | Формализовать плагины: манифест с ID, включение/отключение по ID и wildcard, минус для отключения, встроенные плагины с запретом отключения (политика/redaction). Точки расширения — hooks вокруг вызова инструмента, трансформация агента/промпта, регистрация действий. Локальные каталоги и пакеты — позже. | medium | MIT | opencode v2.5.1: plugins.mdx, packages/core/src/plugin/ | take | deferred |
| `S133-07` | Контекст | Иерархия AGENTS.md: глобальный, проект, вложенные; подгрузка вложенных по мере чтения/листинга, дедупликация, порядок ближайший первым, fallback CLAUDE.md. Это новый загрузчик инструкций; project_memory.py (quote-verified facts.json) не трогать — это другой слой. | low | MIT | opencode v2.5.1: instructions.mdx | take | accepted |
| `S133-08` | Вопросы | Расширить ask_user: до 6 структурированных вопросов с header, options, multiple, custom (свой ответ), background: true (агент продолжает, ответ приходит асинхронно как steer). Ответы — недоверенные данные; молчание не согласие. | low | MIT + AGPL-3.0 (UX-only) | opencode v2.5.1: tool/plugin/question.ts, packages/schema/src/form.ts; flecten v0.2.6 (UX): docs/TOOLS.md | take | accepted |
| `S133-09` | Интерфейс | Разделить разговор и исполнение в локальном chat: ход задачи идёт в фоновом потоке/задаче, промпт остаётся доступен; /steer, /status, /stop-worker, /queue; ответы разговорной полосы не блокируются инструментами. Первый шаг — неблокирующий local turn на существующем run_task, без второй модели. | high | AGPL-3.0 (UX-only) | flecten v0.2.6 (UX): docs/TALKER-WORKER.md | take | deferred |
| `S133-10` | Приёмка | Критерии приёмки с ревизиями: tool_result-критерий закрывается только успешным вызовом инструмента в текущей ревизии; steer или замечание ревьюера повышает revision и переоткрывает критерии; finish блокируется, пока есть open/blocked критерии. Без токен-бюджетов (A20). | medium | AGPL-3.0 (UX-only) | flecten v0.2.6 (UX): docs/TALKER-WORKER.md | take | deferred |
| `S133-11` | Интерфейс | Для опционального web-просмотра — структурированные карточки итога из finish (секции изменения/доказательства/ограничения, таблица, KPI-плитки), без произвольного HTML и без скриптов на первом этапе. Терминал остаётся текстовым. | medium | AGPL-3.0 (UX-only) | flecten v0.2.6 (UX): prompts/response-summary.md, docs/SECURITY.md | take | deferred |
| `S133-12` | Twin | Не тащить Twin: персона, импорт 10 харнессов, 200 правил, вклинивание в первом лице. Тяжело, субъективно, дублирует reviewer/arbiter, AGPL-UX. | high | AGPL-3.0 (UX-only) | flecten v0.2.6 (UX): docs/TWIN.md | skip | rejected |
| `S133-13` | Артефакты | Упростить cycle по умолчанию: снапшот на шаг (best effort) плюс /undo и /redo; реестр циклов, ledger, rollback/rewind/export оставить опцией для не-Git и аудита. Не удалять, а сделать advanced-профилем. | high | MIT | opencode v2.5.1: snapshots.mdx; Sqwidix 2f3ccc2: cycle.py, rollback.py, rewind.py | take | deferred |
| `S133-14` | CLI | Сократить OSS-ядро CLI до run/chat/sessions/surfaces/doctor/init/status/cancel/plan: remote/desktop-плоскость (sync, server, self-install, parity, desktop-*, execution-policy, sidecar, handoff) вынести в отдельный extra/плагин. Ядро не должно требовать SSH/rsync/owner-профиля. | high | MIT | opencode v2.5.1: cli/commands.mdx; flecten v0.2.6 (UX): desktop-only | take | deferred |
| `S133-15` | Безопасность | JEV оставить, но в local-first профиле разрешить явное [jev] mode = off с предупреждением в doctor и отчёте: у конкурентов безопасность детерминирована (правила плюс человек), JEV — наш дополнительный слой. В server/careful — по-прежнему обязателен. | medium | n/a (наш код) | Sqwidix 2f3ccc2: jev.py, контракт §4; сравнение с opencode/flecten | take | accepted |
| `S133-16` | LSP | Не добавлять LSP-действие в ядро: в opencode 2.5.1 LSP — заготовка (TODO в edit/write/file-mutation), у flecten это тяжёлый слой с постоянными серверами и tsserver. Наш code-search (AST+BM25) покрывает базовый сценарий без внешних процессов. | high | MIT + AGPL-3.0 (UX-only) | opencode v2.5.1: packages/schema/src/config/lsp.ts и TODO в коде; flecten v0.2.6 (UX): docs/TOOLS.md | skip | rejected |
| `S133-17` | Сессии | Не возвращать публичные share-ссылки: в opencode 2.5.1 backend и /share удалены, остались ключ share и колонка share_url. Наш экспорт Markdown (sessions export, review session) достаточно. | medium | MIT | opencode v2.5.1: CHANGELOG.md (#55716) | skip | rejected |
| `S133-18` | Безопасность | Оставить запрет shell (T-32) и строгий счётчик ошибок протокола (5 — стоп): у конкурентов shell-сканер и PTY — большой и неполный слой, а пустой/неразобранный ответ у нас всегда ошибка протокола. | low | n/a (наш код) | Sqwidix 2f3ccc2: actions.py, loop.py; opencode permissions.mdx (scanner); flecten docs/TOOLS.md (bash/terminal) | ours-better | keep |
| `S133-19` | Субагенты | Оставить пересечение прав ребёнка с родителем и запрет порождения детей: opencode явно разрешает субагенту собственную политику, не подмножество родителя; наша модель безопаснее. | low | n/a (наш код) | Sqwidix 2f3ccc2: children.py; opencode agents.mdx | ours-better | keep |
| `S133-20` | Сессии | Оставить файловую сессию (session.jsonl, checkpoint.json, jev.log, artifacts/) вместо SQLite: opencode несёт SQLite+drizzle+миграции+blob-store, flecten — events.jsonl+fsync+индексы. Наш формат проще читать и переносить. | low | n/a (наш код) | Sqwidix 2f3ccc2: контракт §12; opencode session/sql.ts; flecten docs/ARCHITECTURE.md | ours-better | keep |
| `S133-21` | Субагенты | Структурированный результат роли: JSON-схема на роль (summary, files, findings, openQuestions; filesChanged, testsRun, blockers; verdict, findings, evidence) с валидацией на завершении. Лимиты — только шаги/время, без токенов (A20). | low | AGPL-3.0 (UX-only) | flecten v0.2.6 (UX): docs/PROMPTS.md (роли Explore/Implement/Review) | take | accepted |
| `S133-22` | Провайдеры | Не встраивать каталог models.dev в ядро: у opencode это сетевой каталог с вариантами и caps, у нас execution_policy намеренно минимален. Достаточно статического списка моделей в конфиге и doctor. | medium | MIT | opencode v2.5.1: providers.mdx, models.mdx | skip | rejected |

## Слот 0.1.3.4 — OpenHands, goose

| id | область | изменение | риск | лицензия | источник | рекомендация | решение |
|---|---|---|---|---|---|---|---|
| `S134-01` | ui/panel | Переключатель бэкендов с per-backend scoping: настройки, LLM, MCP и автоматизации привязаны к активному серверу; ключ вводится на экране, не зашит во фронт | medium | MIT | OpenHands: docs/architecture.md, backends.md, src/api/backend-registry/ (73d5cea) | take | deferred |
| `S134-02` | multi-agent | Делегирование child-разговором: target=local\|cloud, isolation=worktree\|shared, обязательный самодостаточный бриф, явная isolation_note при деградации worktree→shared, parent_conversation_id | medium | MIT | OpenHands: src/services/child-conversation-launch.ts, src/constants/child-conversation.ts (73d5cea) | take | deferred |
| `S134-03` | events | Durable/transient кадры + streaming delta (item_started/delta/item_aborted) с seq | medium | MIT | OpenHands: src/types/agent-server/session-frames.ts (73d5cea) | skip | rejected |
| `S134-04` | providers | LLM-профили: сохранённые конфигурации, переключение посреди сессии (/model, tool switch_llm), валидация профиля бэкендом | medium | MIT | OpenHands: docs.openhands.dev llm-profiles.md, settings/llm-settings (73d5cea) | take | accepted |
| `S134-05` | skills | Path-triggered rules: gitignore-глобы, инжект в extended_content результата инструмента, dedupe once per conversation, не в сообщение пользователя | low | MIT | OpenHands: docs.openhands.dev sdk/arch/skill.md (73d5cea) | take | deferred |
| `S134-06` | sandbox | Плагинные sandbox-бэкенды (Docker/Modal/DigitalOcean/K8s) на разговор | high | MIT | OpenHands: docker-sandbox.md, backend-setup/modal.md, backends.md (73d5cea) | skip | rejected |
| `S134-07` | acp | ACP-сервер на stdio: initialize, session.new/load/cancel, session/update (agent_message_chunk, tool_call, tool_call_update), session.requestPermission, переиспользуя наш JSON-цикл | medium | Apache-2.0 | goose: crates/goose/src/acp/server.rs, documentation/docs/oi-kit/acp (69c60d3) | take | accepted |
| `S134-08` | mcp | Streamable HTTP MCP за network_gate: per-server allowlist, redaction, запрет в read_only — сейчас HTTP только probe | medium | Apache-2.0 | goose: crates/goose/src/agents/extension_config.rs, crates/oi-kit-agent/src/extension.rs (69c60d3) | take | accepted |
| `S134-09` | recipes | Recipe YAML: parameters, extensions, settings, retry (max_retries, shell success checks, on_failure, таймауты), deeplink | medium | Apache-2.0 | goose: crates/goose/src/recipe/mod.rs, documentation/docs/guides/recipes/recipe-reference.md (69c60d3) | take | deferred |
| `S134-10` | scheduler | Cron-планировщик рецептов (schedule add/list/remove/sessions/run-now, 6-полевой cron, paused/running) | medium | Apache-2.0 | goose: crates/goose/src/scheduler/, crates/goose-cli/src/cli.rs (69c60d3) | skip | rejected |
| `S134-11` | errors | Классификация остановки по лимиту вывода: Partial/Empty/Reasoning — различать факт, не вводить лимит | low | Apache-2.0 | goose: crates/goose/src/output_token_limit.rs (69c60d3) | take | accepted |
| `S134-12` | errors | Слив больших ответов инструментов в файл с ссылкой (порог 200k символов) | low | Apache-2.0 | goose: crates/goose/src/agents/large_response_handler.rs (69c60d3) | ours-better | keep |
| `S134-13` | permissions | LLM-судья read-only + SmartApprove (спрашивать только чувствительные вызовы) | medium | Apache-2.0 | goose: crates/goose/src/permission/permission_judge.rs, goose_mode.rs (69c60d3) | ours-better | keep |
| `S134-14` | security | Prompt-injection scanner + egress inspector на результаты инструментов | medium | Apache-2.0 | goose: crates/goose/src/security/ (69c60d3) | skip | rejected |
| `S134-15` | ui | Вкладки разговора: files/commits/planner/terminal/browser/usage/project/tasklist + resizable split | medium | MIT | OpenHands: src/components/features/conversation/conversation-tabs/ (73d5cea) | take | deferred |
| `S134-16` | ui | Расширенная карта состояний: rate_limited, awaiting_user_confirmation, user_rejected отдельными статусами | low | MIT | OpenHands: src/types/agent-state.tsx (73d5cea) | take | accepted |
| `S134-17` | resume | Session --fork/--edit/--history | low | Apache-2.0 | goose: crates/goose-cli/src/cli.rs (69c60d3) | skip | rejected |
| `S134-18` | multi-agent | Субагент-сессия с сохранённым recipe и max_turns, возобновляемая по task id | medium | Apache-2.0 | goose: crates/goose/src/agents/subagent_handler.rs, platform_extensions/summon.rs (69c60d3) | take | accepted |
| `S134-19` | cli | Headless --output-format json\|stream-json | low | Apache-2.0 | goose: crates/goose-cli/src/cli.rs (OutputOptions) (69c60d3) | ours-better | keep |
| `S134-20` | acp | ACP по HTTP/WebSocket (goose serve, X-Secret-Key, origin-allowlist) | high | Apache-2.0 | goose: crates/goose-cli/src/cli.rs, documentation/docs/oi-kit/acp (69c60d3) | skip | rejected |
| `S134-21` | ui | Connection recovery notice: grace-период, still reconnecting, кнопка Retry | low | MIT | OpenHands: src/components/features/chat/connection-recovery-notice.tsx (73d5cea) | take | accepted |
| `S134-22` | automation | Automations dashboard: расписание/webhook, события, git-sync, шаблоны | medium | MIT | OpenHands: src/routes/automation-*.tsx (73d5cea) | skip | rejected |
| `S134-23` | providers | Provider inventory: план обновления, причины пропуска, unknown-доступность | low | Apache-2.0 | goose: crates/goose/src/providers/inventory/ (69c60d3) | ours-better | keep |
| `S134-24` | context | Авто-компакция по порогу 225 000 токенов под price tier (не максимум запроса) | low | Apache-2.0 | goose: crates/goose/src/context_mgmt/mod.rs (69c60d3) | skip | rejected |
| `S134-25` | security | Секреты ACP-клиента держать только в памяти (GOOSE_CLIENT_SECRET_*), не писать на диск | low | Apache-2.0 | goose: crates/goose/src/agents/extension_config.rs (69c60d3) | take | accepted |
| `S134-26` | errors | max_turns default 1000 + max_tool_repetitions для остановки петель | low | Apache-2.0 | goose: crates/goose-cli/src/cli.rs (69c60d3) | ours-better | keep |
| `S134-27` | cli | gateway (внешние платформы, pairing) и roam/P2P-агенты | high | Apache-2.0 | goose: crates/goose-cli/src/commands/gateway.rs, roam.rs (69c60d3) | skip | rejected |
| `S134-28` | ui | Context X-Ray: показать состав контекста и использование окна без введения лимитов | low | Apache-2.0 | goose: ui/desktop/src/components/context_xray/ (69c60d3) | take | accepted |
| `S134-29` | acp | ACP-агенты как провайдеры (Claude Code/Codex/Copilot/Cursor/Gemini/Pi/Amp) | high | Apache-2.0 | goose: documentation/docs/guides/acp-providers.md, crates/goose/src/providers/*_acp.rs (69c60d3) | skip | rejected |

## Слот 0.1.3.5 — Aider, Cline

| id | область | изменение | риск | лицензия | источник | рекомендация | решение |
|---|---|---|---|---|---|---|---|
| `S135-01` | repo-map | Добавить read-only инструмент code-map: символы файлов, граф ссылок, PageRank-ранжирование, сигнатуры топ-N; без token-budget, размер через artifact offload | medium | Apache-2.0 | aider@5dc9490: aider/repomap.py; aider/website/docs/repomap.md | take | accepted |
| `S135-02` | edit-protocol | Добавить действие edit с SEARCH/REPLACE-блоками: точное совпадение, допуск ведущих пробелов, Did-you-mean, счётчик неудач, fallback на write после 3 | medium | Apache-2.0 | aider@5dc9490: aider/coders/editblock_coder.py; aider/coders/search_replace.py; aider/coders/editblock_prompts.py | take | accepted |
| `S135-03` | edit-protocol | Добавить unified-diff формат (udiff) с частичным применением хунков | high | Apache-2.0 | aider@5dc9490: aider/coders/udiff_coder.py; aider/website/docs/unified-diffs.md | skip | rejected |
| `S135-04` | git | Опциональный auto-commit после успешного батча правок: детерминированное сообщение, trailer Co-authored-by, по умолчанию off, без push | low | Apache-2.0 | aider@5dc9490: aider/repo.py; aider/website/docs/git.md | take | accepted |
| `S135-05` | git | Dirty-commit пользовательских изменений перед правкой агента | low | Apache-2.0 | aider@5dc9490: aider/repo.py; aider/website/docs/git.md | ours-better | keep |
| `S135-06` | modes | Жёсткая read-only Plan-фаза: --mode plan, только read/grep/search/web/ask/finish, plan-артефакт, явный переход в act | medium | Apache-2.0 | cline@271201e: docs/core-workflows/plan-and-act.mdx; sdk/packages/shared/src/prompt/cline.ts; sdk/packages/core/src/extensions/tools/command-guard.ts | take | accepted |
| `S135-07` | modes | Раздельные маршруты [model.architect] и [model.editor]: план — архитектор, применение — редактор, fallback на основную модель | low | Apache-2.0 | aider@5dc9490: aider/coders/architect_coder.py; aider/args.py | take | accepted |
| `S135-08` | checkpoints | Чекпоинт на каждую мутирующую запись и CLI sessions rewind --list/--to <seq> поверх существующего rewind.py | medium | Apache-2.0 | cline@271201e: sdk/packages/core/src/hooks/checkpoint-hooks.ts; docs/core-workflows/checkpoints.mdx | take | accepted |
| `S135-09` | checkpoints | Три режима восстановления: files / task-only / both, с append-only restore-событием и fork вместо удаления истории | medium | Apache-2.0 | cline@271201e: docs/core-workflows/checkpoints.mdx; sdk/packages/core/src/session/checkpoint-restore.ts | take | accepted |
| `S135-10` | rules | Условные правила по glob-путям (paths frontmatter) для AGENTS.md и skills; невалидный frontmatter — fail-closed | low | Apache-2.0 | cline@271201e: docs/customization/cline-rules.mdx | take | accepted |
| `S135-11` | rules | Тумблеры включения/выключения каждого правила | low | Apache-2.0 | cline@271201e: docs/customization/cline-rules.mdx | skip | rejected |
| `S135-12` | approvals | Политика auto-approve по классам действий (read project/all, write project/all, browser, MCP) при сохранении JEV для опасного | medium | Apache-2.0 | cline@271201e: docs/features/auto-approve.mdx; apps/vscode/src/shared/AutoApprovalSettings.ts | take | accepted |
| `S135-13` | approvals | Модель сама помечает команду requires_approval | low | Apache-2.0 | cline@271201e: docs/features/auto-approve.mdx | ours-better | keep |
| `S135-14` | context | @path и @dir/ в задаче и чате: файл как untrusted_content, папка — список и содержимое через artifact offload | low | Apache-2.0 | cline@271201e: docs/core-workflows/working-with-files.mdx | take | accepted |
| `S135-15` | context | Модельная компакция с цепочкой предыдущих summary, извлечением file-ops и сохранением стабильного префикса; механическая — fallback | medium | Apache-2.0 | cline@271201e: sdk/packages/core/src/extensions/context/agentic-compaction.ts; docs/features/auto-compact.mdx | take | accepted |
| `S135-16` | errors | Один retry на пустой ответ до первого контента, с агрегацией usage и запретом retry после первого part | low | Apache-2.0 | cline@271201e: sdk/packages/llms/src/providers/middleware/retry-empty-response.ts | take | accepted |
| `S135-17` | errors | Детект одинаковых действий подряд: после N идентичных action.key() — наблюдение и счётчик ошибок протокола | low | Apache-2.0 | cline@271201e: apps/vscode/src/core/prompts/responses.ts (repeatedToolCall) | take | accepted |
| `S135-18` | benchmark | Сценарий правки существующего кода: стаб, тесты, второй шанс по выводу тестов, Docker/netns, свой фикстурный набор | medium | Apache-2.0 | aider@5dc9490: benchmark/README.md; aider/website/docs/benchmarks.md | take | deferred |
| `S135-19` | checkpoints | Shadow-git со stash-коммитами и git clean -fd при restore | medium | Apache-2.0 | cline@271201e: sdk/packages/core/src/hooks/checkpoint-hooks.ts; sdk/packages/core/src/session/checkpoint-restore.ts | ours-better | keep |
| `S135-20` | rules | .clinerules, .cursorrules, .windsurfrules и AGENTS.md как единая иерархия правил | low | Apache-2.0 | cline@271201e: docs/customization/cline-rules.mdx | ours-better | keep |
| `S135-21` | mcp | Per-tool autoApprove для MCP-инструментов | low | Apache-2.0 | cline@271201e: docs/mcp/mcp-overview.mdx; docs/features/auto-approve.mdx | ours-better | keep |
| `S135-22` | telemetry | Opt-out телеметрии через DO_NOT_TRACK и файл настроек | low | Apache-2.0 | aider@5dc9490: aider/analytics.py; cline@271201e: docs/enterprise-solutions/monitoring/telemetry.mdx | ours-better | keep |
| `S135-23` | watch | --watch-files с AI-комментариями AI! и AI? | low | Apache-2.0 | aider@5dc9490: aider/watch.py; aider/watch_prompts.py | skip | rejected |
| `S135-24` | voice | Запись и транскрипция голосового ввода | low | Apache-2.0 | aider@5dc9490: aider/voice.py | skip | rejected |
| `S135-25` | rules | .aiderignore и .clineignore как фильтр доступа к файлам | low | Apache-2.0 | aider@5dc9490: aider/repo.py; cline@271201e: docs/resources/deprecations.mdx | skip | rejected |
| `S135-26` | history | Полнотекстовый поиск по истории задач с сортировкой по цене и токенам | medium | Apache-2.0 | cline@271201e: docs/core-workflows/task-management.mdx | skip | rejected |
| `S135-27` | context | Focus Chain / todo-лист как отдельный слой | low | Apache-2.0 | cline@271201e: docs/resources/deprecations.mdx; docs/harness/ПЛАНЫ/H-SCAN-HARNESSES-ВНЕДРЕНИЕ.md #9 | skip | rejected |

## Слот 0.1.3.6 — SWE-agent, mini-swe-agent

| id | область | изменение | риск | лицензия | источник | рекомендация | решение |
|---|---|---|---|---|---|---|---|
| `S136-01` | архитектура | Выделить минимальный исполнимый профиль: одно JSON-действие за ход, линейная история, лимиты только шаги/секунды, без sidecar/distributed/desktop/TUI; держать его зелёным отдельным тестом как эталон достаточности | medium | MIT | M: mini-swe-agent agents/default.py 190 строк, линейная история, no tools other than bash | take | accepted |
| `S136-02` | архитектура | Развязать ядро и продуктовые плоскости: loop.py импортирует server_children (loop.py:60); вынести ChildTransport/ServerChildren в инъекцию и закрепить тест-инвариант «ядро не импортирует server_*, sidecar, distributed, tui, desktop, skills» | medium | MIT | M: ядро без продуктовых импортов; S: наш слой | take | accepted |
| `S136-03` | наблюдаемость | Писать в журнал шага точный вход модели (query), как .traj SWE-agent: сейчас session.jsonl хранит действие и наблюдение, но не полный запрос | low | MIT | W: agent/agents.py:1220-1233, поле query в шаге траектории | take | accepted |
| `S136-04` | конвейер | При фатальной остановке (5 ошибок протокола, жёсткий лимит, падение) собирать git diff рабочей папки в артефакт сессии и прикладывать к отчёту | low | MIT | W: attempt_autosubmission_after_error, agents.py:823-868 | take | accepted |
| `S136-05` | исполнение | Явный таймаут на инструмент (по умолчанию 30 с) и остановка после 3 последовательных таймаутов; сейчас таймауты точечные (web/browser/git), общего счётчика нет | low | MIT | W: execution_timeout=30, max_consecutive_execution_timeouts=3, total_execution_timeout=1800 (tools/tools.py:139-151); M: timeout=30 | take | accepted |
| `S136-06` | исполнение | При таймауте инструмента убивать группу процессов (start_new_session=True + killpg), а не только лидера; сейчас subprocess.run(timeout=...) в execution_base.py убивает только процесс | low | MIT | M: environments/local.py:72-92, _run с killpg(SIGKILL) | take | accepted |
| `S136-07` | протокол | Сделать порог ошибок протокола настраиваемым (limits.protocol_errors, дефолт 5, диапазон 3-10), чтобы сравнивать 3 (как у них) и 5 без правки кода | low | MIT | M: max_consecutive_format_errors=3; W: max_requeries=3 | take | accepted |
| `S136-08` | конвейер/оценка | Добавить внешний SWE-bench-адаптер (issue -> патч -> sb-cli/harness) как отдельный исследовательский прогон, не в продукт | medium | MIT | W: run_batch.py + run/hooks/swe_bench_evaluate.py; M: run/benchmarks/swebench.py | take | deferred |
| `S136-09` | качество кода | После write/patch файла .py возвращать в наблюдение результат ast.parse (точная ошибка синтаксиса), не блокируя запись | low | MIT | W: ACI-линтер, docs/background/aci.md | take | accepted |
| `S136-10` | архитектура | Не наращивать distributed/ (3402 строки): пометить как optional-плоскость, исключить из минимального профиля, развивать только при реальном втором узле | low | MIT | W: batch на ThreadPoolExecutor (442 строки); M: batch 275 строк | take | accepted |
| `S136-11` | безопасность | Blocklist команд (vim, nano, python -m venv, make и т.п.) как замена политики | low | MIT | W: ToolFilterConfig, tools/tools.py:29-72 | ours-better | keep |
| `S136-12` | оценка | Retry loop с LLM-ревьюером: N попыток на инстанс, оценка каждого сабмишена (n_sample=5, среднее, штраф), выбор лучшей | medium | MIT | W: agent/reviewer.py 664 строки, ScoreRetryLoop/ChooserRetryLoop | skip | rejected |
| `S136-13` | контекст | 7 конфигурируемых history processors (LastNObservations, ClosedWindow, CacheControl, RemoveRegex и др.) | low | MIT | W: agent/history_processors.py 399 строк | ours-better | keep |
| `S136-14` | бюджет | Денежный лимит как основной (per_instance_cost_limit=3.0 USD, cost_limit=3.0) | medium | MIT | W: GenericAPIModelConfig; M: AgentConfig.cost_limit | ours-better | keep |
| `S136-15` | бюджет | max_input_tokens/max_output_tokens и остановка по ContextWindowExceededError | high | MIT | W: models.py:125-139; M: abort_exceptions | ours-better | keep |
| `S136-16` | протокол | Разрешать несколько действий в одном ответе (как swebench.yaml: one or more bash tool calls) | medium | MIT | M: execute_actions исполняет список действий | skip | rejected |
| `S136-17` | интерфейс | Интерактивные approvals confirm/yolo/human с whitelist-regex и поднятием лимитов вводом | low | MIT | M: agents/interactive.py 209 строк | ours-better | keep |
| `S136-18` | интерфейс | Отдельный просмотрщик траекторий (textual-пейджер + web на stdlib http.server) | low | MIT | W: inspector_cli.py 493 + inspector/server.py 354; M: run/utilities/inspector.py 316 | ours-better | keep |
| `S136-19` | промпт | Демонстрации/few-shot траектории в промпте (templates.demonstrations) | low | MIT | W: config/demonstrations.md, add_demonstrations_to_history | skip | rejected |
| `S136-20` | публикация | Хук open_pr: ветка, коммит, PR из issue | high | MIT | W: run/hooks/open_pr.py 244 строки | skip | rejected |
| `S136-21` | протокол | Один общий format_error_template на все ошибки | low | MIT | W: FunctionCallingParser.error_message; M: format_error_template | ours-better | keep |
| `S136-22` | вход | Источник задачи GithubIssue (URL -> текст issue через API) | low | MIT | W: GithubIssue, problem_statement.py:128-154 | skip | rejected |

## Слот 0.1.3.7 — Qwen Code, Kilo Code

| id | область | изменение | риск | лицензия | источник | рекомендация | решение |
|---|---|---|---|---|---|---|---|
| `S137-01` | цель | Goal-режим: /goal с objective, независимый verifier по транскрипту, no-progress 3, остановка только по времени/шагам (без токенов) | medium | Apache-2.0 | qwen-code packages/core/src/goals/goal-runtime.ts; docs/users/features/goals.md | take | accepted |
| `S137-02` | цель | Verifier требует свежее tool-доказательство (цитата вывода/exit code); нет доказательства — «not yet», цикл продолжается | medium | Apache-2.0 | qwen-code packages/core/src/goals/goal-verifier.ts | take | accepted |
| `S137-03` | цель | Пауза всегда с причиной: interrupted / verifier_failed / no_progress / limit — в отчёте, stop_reason и TUI | low | Apache-2.0 | qwen-code packages/core/src/goals/goal-protocol.ts (pause reasons) | take | accepted |
| `S137-04` | идеи | Подключить ideas.py как read-only goal-draft: карточки цели с checks, owner-gate перед запуском (сейчас модуль мёртвый) | low | Apache-2.0 | qwen-code /goal-draft + наш harness/src/harness/ideas.py | take | accepted |
| `S137-05` | сравнение моделей | sqwidix compare (Arena-lite): N прогонов одной задачи разными моделями в изолированных workdir, сводка, ручной выбор победителя; без нового TUI | medium | Apache-2.0 | qwen-code packages/core/src/agents/arena/ArenaManager.ts; docs/users/features/arena.md | take | deferred |
| `S137-06` | сравнение моделей | Сводка diff по файлам (additions/deletions) и метрики на прогон (шаги, время, tool calls) в отчёте compare | low | Apache-2.0 | qwen-code packages/core/src/agents/arena/diff-summary.ts | take | deferred |
| `S137-07` | субагенты | Общая доска board_post/board_read для детей без wake/назначения | low | MIT | kilocode docs/automate/agent-manager.md (Kilo Swarm) | skip | rejected |
| `S137-08` | субагенты | task_id-возобновление упавшего/прерванного ребёнка | medium | MIT | kilocode docs/customize/custom-subagents.md | skip | rejected |
| `S137-09` | субагенты | Plan-before-act: ребёнок сдаёт план, лидер одобряет (team_plan_approval) | medium | Apache-2.0 | qwen-code packages/core/src/tools/team-plan-approval.ts | skip | rejected |
| `S137-10` | субагенты | Файловая почта между детьми (mutex + proper-lockfile + atomic write) | medium | Apache-2.0 | qwen-code packages/core/src/agents/team/mailbox.ts | skip | rejected |
| `S137-11` | маркетплейс | Несколько источников реестра: skills sources add/list/remove (совместимо с Claude-форматом) | low | Apache-2.0 | qwen-code packages/cli/src/commands/extensions/sources.ts | take | deferred |
| `S137-12` | маркетплейс | Строгая проверка tar-архива скилла для мультифайловых скиллов: один корень, без symlink/hardlink/traversal, name = id, YAML без eval | low | MIT | kilocode packages/opencode/src/kilocode/marketplace/skill-archive.ts | take | accepted |
| `S137-13` | маркетплейс | Флаг --scope project\|global и печать назначения до записи | low | MIT | kilocode packages/kilo-docs/pages/customize/marketplace.md | take | accepted |
| `S137-14` | маркетплейс | Companion skills у MCP-сервера с receipts владения и удалением вместе с MCP | medium | MIT | kilocode packages/opencode/src/kilocode/marketplace/companions.ts | skip | rejected |
| `S137-15` | маркетплейс | Обязательный sha256 + https-only + pin IP + запрет cross-origin — сохранить как преимущество | low | — | наш harness/src/harness/skills_marketplace.py | ours-better | keep |
| `S137-16` | права | Path-glob правила allow/ask/deny с last-match-wins для read/write внутри workspace | medium | MIT | kilocode docs/customize/agent-permissions.md | take | deferred |
| `S137-17` | права | .env и *.env.* спрашивать всегда, .env.example разрешать | low | MIT | kilocode docs/getting-started/settings/auto-approving-actions.md | ours-better | keep |
| `S137-18` | права | doom_loop: при повторяющемся падении спрашивать владельца, а не останавливаться | low | MIT | kilocode packages/opencode/src/session/processor.ts:528 | skip | rejected |
| `S137-19` | режимы | Plan-файл как единственная разрешённая запись в plan/read-only режиме | low | MIT | kilocode packages/opencode/src/kilocode/plan-file.ts | take | accepted |
| `S137-20` | контекст | Загрузка проектных инструкций (AGENTS.md, .harness/rules/*.md) с приоритетом project > user и redaction | low | MIT | kilocode docs/customize/custom-rules.md; packages/opencode/src/kilocode/rules-migrator.ts | take | accepted |
| `S137-21` | промпт | Модель-специфичные примеры вызова инструмента + фильтр по объявленным действиям | low | Apache-2.0 | qwen-code packages/core/src/core/prompts.ts:1337-1400 | skip | rejected |
| `S137-22` | промпт | Per-turn cap на число tool calls (model.maxToolCallsPerTurn) | low | Apache-2.0 | qwen-code packages/core/src/services/turn-tool-call-cap.ts | skip | rejected |
| `S137-23` | лимиты | Token-budget 30M по умолчанию у автономной цели | high | Apache-2.0 | qwen-code packages/core/src/goals/goal-protocol.ts:44 | skip | rejected |
| `S137-24` | лимиты | Verifier-окно 256000 байт / 8000 на запись | medium | Apache-2.0 | qwen-code docs/users/features/goals.md | skip | rejected |
| `S137-25` | сессии/файлы | Checkpoints-снапшоты с revert по сообщению | medium | MIT | kilocode packages/kilo-docs/pages/code-with-ai/features/checkpoints.md | ours-better | keep |
| `S137-26` | сессии | Agent Manager: панель параллельных worktree-сессий | high | MIT | kilocode docs/automate/agent-manager.md | skip | rejected |
| `S137-27` | CLI | Скрыть/сгруппировать внутренние команды в --help (cycle, sidecar, parity, desktop-*, execution-policy, diagnostics) | low | — | наш docs/sqwidix-v0.1.3.7/shots/ours-help.txt | take | accepted |
| `S137-28` | CLI | /loop как cron-планировщик промптов в живой сессии | medium | Apache-2.0 | qwen-code docs/users/features/scheduled-tasks.md | skip | rejected |
| `S137-29` | интеграции | Chat-каналы (Telegram/Feishu/DingTalk/WeChat и др.) как поверхности | high | Apache-2.0 | qwen-code packages/channels/ | skip | rejected |
| `S137-30` | телеметрия | Opt-out телеметрии с приоритетами по клиентам | low | MIT | kilocode docs/getting-started/settings/product-telemetry.md | ours-better | keep |
| `S137-31` | безопасность | Workspace trust gate для автономных режимов (goal/spawn/auto) | low | Apache-2.0 | qwen-code docs/users/features/approval-mode.md:127; packages/cli/src/ui/commands/goalCommand.ts | take | accepted |
| `S137-32` | расширяемость | Каталог плагинов (hooks/tools/providers) как в extension-системе | high | Apache-2.0 | qwen-code packages/core/src/extension/ | skip | rejected |

## Слот 0.1.3.8 — DeepSeek Harness, Hermes

| id | область | изменение | риск | лицензия | источник | рекомендация | решение |
|---|---|---|---|---|---|---|---|
| `S138-01` | plugins/versions | Объявлять engines (совместимость с версией Sqwidix) в манифесте любого внешнего набора расширений (MCP-набор, hooks-пакет, commands-пакет, skills-pack); несовместимый — отказ с явным exact-version исключением. | low | MIT | DSH (plugin-manager: engines.dsh, version-exemptions) | take | deferred |
| `S138-02` | plugins/view | Единый `sqwidix plugins` (list/enable/disable/inspect) поверх MCP-серверов, hooks, команд и скиллов: имя, тип, enabled, sha256, путь; без установки кода и без сети. | medium | MIT | DSH (plugin-manager: список/тумблеры/inspect) + HE (plugin gate) | take | deferred |
| `S138-03` | plugins/capabilities | Capability-манифест внешнего пакета: tools.override, network.egress, fs.write, hooks.install; consent-гейт при установке, неизвестные capability отбрасываются fail-closed. | medium | MIT | HE (исторический референс v0.1.1; PluginContext + capability ids) | take | deferred |
| `S138-04` | plugins/index | Расширить индекс маркетплейса скиллов до общего индекса расширений: kind = skill / mcp / hook / command, версия, совместимость, иконка; сохранить HTTPS-only, обязательный sha256 и запрет cross-origin. | medium | MIT | DSH (plugin index / Discover) + наш skills_marketplace.py | take | deferred |
| `S138-05` | web/stream | Тонкая web-поверхность: SSE/WebSocket поток status/review/steer с seq+epoch, replay-окном и truncation watermark; без чата, без записи действий. | medium | MIT | DSH (session-follow / agent/assistant-stream) + HE (TUI gateway replay ring) | take | deferred |
| `S138-06` | web/auth | Токен в стартовом URL -> подписанная cookie; pairing-код для второго браузера; Secure при HTTPS; Host/Origin fence; отказ от wildcard-bind. | medium | MIT | DSH (web-app token/pairing) + HE (pairing store) | take | deferred |
| `S138-07` | errors/retry | Политика ретраев на маршрут: exponential backoff + jitter, maxRetries, retryableCodes, Retry-After; сейчас в model.py фиксированный retry_delay_s=1.0. | low | MIT | DSH (dsh-llm-retry, ResolvedRetryPolicy) | take | accepted |
| `S138-08` | errors/empty | Пустой ответ (finish=stop, нет контента) — отдельный retryable-класс EMPTY_RESPONSE, не ошибка протокола и не штраф K2 (уточняет V131-P1). | low | MIT | DSH (llm-streaming.md: EMPTY_RESPONSE) | take | accepted |
| `S138-09` | cron | Локальный планировщик задач (off по умолчанию): подмножество RFC 5545 + IANA-зоны, at-most-once claim, catch_up, доставка local/telegram; лимиты только время/шаги (A20); реализация независимая, не копировать AGPL-код backend/swarmdeck/services/schedule.py. | high | MIT (DSH/HE), AGPL-код не переносить | DSH (Host Schedule) + HE (cron scheduler) | take | deferred |
| `S138-10` | docs/extensions | Таблица «куда добавлять поведение» (goal -> mechanism) для наших точек расширения: docs/harness/РАСШИРЕНИЯ.md, сверяемая тестом с ACTIONS, хуками и командами. | low | MIT | DSH (architecture.md: Where new behavior goes) | take | accepted |
| `S138-11` | config/dump | `sqwidix config dump` (и --dump-default-config) с редакцией секретов и без сети; правило «неизвестный ключ — ошибка запуска» сохраняется. | low | MIT | DSH (--dump-config / --dump-default-config) | take | accepted |
| `S138-12` | memory/persistent | Файловая память между запусками MEMORY.md/USER.md с бюджетами, threat scan и frozen prompt snapshot. | medium | MIT | HE (исторический референс v0.1.1; STATE_AND_MEMORY.md) | skip | rejected |
| `S138-13` | gateway/http-api | OpenAI-совместимый HTTP API (/v1/chat/completions, /v1/responses, /v1/runs SSE) поверх харнесса. | high | MIT | HE (исторический референс v0.1.1; api_server.py) | skip | rejected |
| `S138-14` | security/in-process | Плагины исполняются in-process вне workspace sandbox, установка через pnpm, build-скрипты с approval. | high | MIT | DSH (plugin-manager: Host code in-process) | ours-better | keep |
| `S138-15` | tools/parallel | Режим parallel / exclusive на инструмент и барьеры порядка. | medium | MIT | DSH (ToolExecutionMode) | ours-better | keep |
| `S138-16` | session/log | Append-only журнал как единственный источник контекста + миграции поколений vN->vN+1. | medium | MIT | DSH (session log, model-visible means logged) | ours-better | keep |
| `S138-17` | compaction | Компакция как capability seam с lease, shadowedSeqs и image-offload. | medium | MIT | DSH (compaction/start -> summary -> compaction/end) | ours-better | keep |
| `S138-18` | approvals/floors | Hardline floors (catastrophic commands) до любых bypass-режимов. | low | MIT | HE (исторический референс v0.1.1; approval_floors.py) | skip | rejected |
| `S138-19` | skills/quarantine | Quarantine -> scan -> provenance lock при установке скиллов. | medium | MIT | HE (исторический референс v0.1.1; skills hub) | ours-better | keep |
| `S138-20` | memory-engines/precedence | Правило bundled > user > project для движков памяти/контекста, чтобы рабочий каталог не подменял встроенный провайдер. | low | MIT | HE (исторический референс v0.1.1; reversed discovery) | skip | rejected |
| `S138-21` | cli/headless | --profile headless "job" — одна сессия, финальный ответ, выход. | low | MIT | DSH (headless profile) | ours-better | keep |
| `S138-22` | ui/hmr | Hot module reload конфигурации плагинов. | high | MIT | DSH (dsh-hmr) | skip | rejected |
| `S138-23` | plugins/profiles | Профили = упорядоченные bundle-слои + patch по id строки + home/--patch оверлеи. | high | MIT | DSH (profiles/bundles/patch layers) | skip | rejected |
| `S138-24` | tools/spill | Порог результата -> артефакт с превью и путём, чтобы большой вывод не съедал контекст. | low | MIT | HE (spillover) + DSH (resultBudget) | ours-better | keep |
| `S138-25` | session/handoff | Терминальная квитанция и resume после SIGKILL, died/unknown вместо выдуманного статуса. | medium | MIT | HE (gateway crash recovery / delivery ledger) | ours-better | keep |

## Слот 0.1.3.9 — ZCode self-audit, Codebuff

| id | область | изменение | риск | лицензия | источник | рекомендация | решение |
|---|---|---|---|---|---|---|---|
| `S139-01` | interface/checkpoints | ask_user options gain a preview (markdown snippet/mockup) and owner notes; TUI shows them side by side | low | closed (UX-only) | ZCode AskUserQuestion | take | accepted |
| `S139-02` | subagents | role markdown gains disallowed_tools (deny-list narrowing the allow-list) and inject_agents_md (bounded, redacted workspace AGENTS.md in the child prompt) | low | closed (UX-only) | ZCode ~/.zcode/agents/*.md frontmatter | take | accepted |
| `S139-03` | tools | background tool run (run_in_background) with a completion event in journal/chat and a stop command (TaskStop analogue) | medium | closed (UX-only) | ZCode Bash run_in_background, TaskStop | take | accepted |
| `S139-04` | multimodal | optional read of an image artifact into the model context (PNG/JPG) when the provider supports vision; screenshots still land in artifacts | medium | closed (UX-only) | ZCode Read images/video | take | accepted |
| `S139-05` | network | web_fetch via a cheap mini model with summarization and cache | medium | closed (UX-only) | ZCode WebFetch (15-min cache, small fast model) | ours-better | keep |
| `S139-06` | planning | todo with priorities plus system reminders about a stale list (soft turn correction) | low | closed (UX-only) | ZCode TodoWrite/TodoRead + reminders | take | accepted |
| `S139-07` | plugins | plugin package format over skills_marketplace: manifest (name, version, skills, commands, mcp, hooks) with several components per package, SHA-256 verified install | medium | closed (UX-only) | ZCode .zcode-plugin/plugin.json and marketplaces (289+67) | take | deferred |
| `S139-08` | interface | Word/PDF/PPTX/XLSX viewer panels with show_in_viewer and quote highlighting | high | closed (UX-only) | ZCode plugin ui.surfaces + documents/pdf/presentations/spreadsheets | skip | rejected |
| `S139-09` | mcp | auto-connect MCP servers from the workspace scope | high | closed (UX-only) | ZCode zcode-guide (workspace MCP trusted by default) | ours-better | keep |
| `S139-10` | protocol | system-reminder channel in cycle observations: todo, remaining time/steps, response style, as a separate observation type that does not spend a step | low | closed (UX-only) | ZCode system reminders | take | accepted |
| `S139-11` | protocol | no-progress stop: N consecutive steps without file changes and without a new tool result end in an honest finish partial (root only) | medium | Apache-2.0 | Codebuff turn-progress (40 steps) | take | accepted |
| `S139-12` | tools | truncated-write guard: refuse a write/str_replace whose arguments were cut off (unclosed JSON, finish_reason=length); never repair JSON for mutating tools | low | Apache-2.0 | Codebuff truncated-write-guard | take | accepted |
| `S139-13` | subagents | explicit spawn guards: per-call spawn limit (6) and a live tree limit (20) on top of max_children/max_depth | low | Apache-2.0 | Codebuff MAX_SPAWN_AGENTS_PER_CALL / MAX_LIVE_SUBAGENTS_PER_ROOT | take | accepted |
| `S139-14` | trust | y/N trust gate for repository .agents/mcp.json with control-character escaping and a 0600 store | low | Apache-2.0 | Codebuff agent-dir-trust | ours-better | keep |
| `S139-15` | protocol | auto-repair of malformed tool-call JSON and aliases for invented tool names before the protocol error counter | medium | Apache-2.0 | Codebuff repair-tool-json, TOOL_NAME_ALIASES | skip | rejected |
| `S139-16` | tools | terminal command broker (process-group root, self-reap) and shell-mismatch hints | medium | Apache-2.0 | Codebuff run-terminal-command | skip | rejected |
| `S139-17` | skills | skill_view returns the skill base directory so scripts/, references/, assets/ resolve against the skill directory, not the workspace | low | Apache-2.0 | Codebuff formatSkillContent (skill resource paths) | take | accepted |
| `S139-18` | planning | action that writes a plan file and hands it to the owner for review (waiting_plan pause, continue on plan.approve) | low | Apache-2.0 | Codebuff create_plan + end_turn | take | accepted |

## Как обновить

```bash
python3 docs/sqwidix-v0.1.4.0/merge_registry.py --decisions docs/sqwidix-v0.1.4.0/decisions.json
```
