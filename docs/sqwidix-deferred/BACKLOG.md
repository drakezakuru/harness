# Отложенные предложения серии 0.1.3.2–0.1.3.9

Сгенерировано машинно `docs/sqwidix-v0.1.4.0/merge_registry.py` 2026-12-11T16:38:29Z. Ручная правка запрещена: источник — решения владельца в `docs/sqwidix-v0.1.4.0/decisions.json`.

Сюда попадает всё, что владелец решил **не применять в 0.1.4.0**, но и не отклонять. Каждое предложение остаётся в реестре (`PROPOSALS-REGISTRY.md`) со статусом `deferred`; здесь — рабочая очередь для следующих версий серии (0.1.4.1+).

Всего отложено: **28**.

## Слот 0.1.3.2 — OpenAI Codex CLI, Google Gemini CLI

| id | область | изменение | риск | лицензия | источник |
|---|---|---|---|---|---|
| `S132-06` | approvals | Декларативные правила .harness/policy.toml: prefix/regex → allow\|deny\|ask, deny убирает действие из списка, предложенного модели; линейные шаблоны с ограничением длины и числа правил | medium | Apache-2.0 | gemini-cli docs/reference/policy-engine.md |

## Слот 0.1.3.3 — opencode, flecten (AGPL: UX only)

| id | область | изменение | риск | лицензия | источник |
|---|---|---|---|---|---|
| `S133-02` | Права | Ввести [permissions]: упорядоченные правила {action, resource, effect}, effect allow\|deny\|ask, последнее совпавшее побеждает, по умолчанию ask. Проверять до JEV: deny и жёсткий пол безопасности сильнее JEV; allow не отменяет JEV для опасных. Действия — имена из actions.py. | medium | MIT | opencode v2.5.1: permissions.mdx, packages/core/src/permission.ts |
| `S133-03` | Права | Сохранённые разрешения once / always / reject с project-scope и policy epoch. always сохраняет предложенный паттерн (путь, сайт, ID скилла/роли), не перекрывает deny и жёсткий пол; reject отклоняет все ожидающие запросы сессии; allow_session — только текущая сессия/чат и текущая эпоха политики. | medium | MIT + AGPL-3.0 (UX-only) | opencode v2.5.1: permissions.mdx; flecten v0.2.6 (UX): docs/SECURITY.md |
| `S133-06` | Плагины | Формализовать плагины: манифест с ID, включение/отключение по ID и wildcard, минус для отключения, встроенные плагины с запретом отключения (политика/redaction). Точки расширения — hooks вокруг вызова инструмента, трансформация агента/промпта, регистрация действий. Локальные каталоги и пакеты — позже. | medium | MIT | opencode v2.5.1: plugins.mdx, packages/core/src/plugin/ |
| `S133-09` | Интерфейс | Разделить разговор и исполнение в локальном chat: ход задачи идёт в фоновом потоке/задаче, промпт остаётся доступен; /steer, /status, /stop-worker, /queue; ответы разговорной полосы не блокируются инструментами. Первый шаг — неблокирующий local turn на существующем run_task, без второй модели. | high | AGPL-3.0 (UX-only) | flecten v0.2.6 (UX): docs/TALKER-WORKER.md |
| `S133-10` | Приёмка | Критерии приёмки с ревизиями: tool_result-критерий закрывается только успешным вызовом инструмента в текущей ревизии; steer или замечание ревьюера повышает revision и переоткрывает критерии; finish блокируется, пока есть open/blocked критерии. Без токен-бюджетов (A20). | medium | AGPL-3.0 (UX-only) | flecten v0.2.6 (UX): docs/TALKER-WORKER.md |
| `S133-11` | Интерфейс | Для опционального web-просмотра — структурированные карточки итога из finish (секции изменения/доказательства/ограничения, таблица, KPI-плитки), без произвольного HTML и без скриптов на первом этапе. Терминал остаётся текстовым. | medium | AGPL-3.0 (UX-only) | flecten v0.2.6 (UX): prompts/response-summary.md, docs/SECURITY.md |
| `S133-13` | Артефакты | Упростить cycle по умолчанию: снапшот на шаг (best effort) плюс /undo и /redo; реестр циклов, ledger, rollback/rewind/export оставить опцией для не-Git и аудита. Не удалять, а сделать advanced-профилем. | high | MIT | opencode v2.5.1: snapshots.mdx; Sqwidix 2f3ccc2: cycle.py, rollback.py, rewind.py |
| `S133-14` | CLI | Сократить OSS-ядро CLI до run/chat/sessions/surfaces/doctor/init/status/cancel/plan: remote/desktop-плоскость (sync, server, self-install, parity, desktop-*, execution-policy, sidecar, handoff) вынести в отдельный extra/плагин. Ядро не должно требовать SSH/rsync/owner-профиля. | high | MIT | opencode v2.5.1: cli/commands.mdx; flecten v0.2.6 (UX): desktop-only |

## Слот 0.1.3.4 — OpenHands, goose

| id | область | изменение | риск | лицензия | источник |
|---|---|---|---|---|---|
| `S134-01` | ui/panel | Переключатель бэкендов с per-backend scoping: настройки, LLM, MCP и автоматизации привязаны к активному серверу; ключ вводится на экране, не зашит во фронт | medium | MIT | OpenHands: docs/architecture.md, backends.md, src/api/backend-registry/ (73d5cea) |
| `S134-02` | multi-agent | Делегирование child-разговором: target=local\|cloud, isolation=worktree\|shared, обязательный самодостаточный бриф, явная isolation_note при деградации worktree→shared, parent_conversation_id | medium | MIT | OpenHands: src/services/child-conversation-launch.ts, src/constants/child-conversation.ts (73d5cea) |
| `S134-05` | skills | Path-triggered rules: gitignore-глобы, инжект в extended_content результата инструмента, dedupe once per conversation, не в сообщение пользователя | low | MIT | OpenHands: docs.openhands.dev sdk/arch/skill.md (73d5cea) |
| `S134-09` | recipes | Recipe YAML: parameters, extensions, settings, retry (max_retries, shell success checks, on_failure, таймауты), deeplink | medium | Apache-2.0 | goose: crates/goose/src/recipe/mod.rs, documentation/docs/guides/recipes/recipe-reference.md (69c60d3) |
| `S134-15` | ui | Вкладки разговора: files/commits/planner/terminal/browser/usage/project/tasklist + resizable split | medium | MIT | OpenHands: src/components/features/conversation/conversation-tabs/ (73d5cea) |

## Слот 0.1.3.5 — Aider, Cline

| id | область | изменение | риск | лицензия | источник |
|---|---|---|---|---|---|
| `S135-18` | benchmark | Сценарий правки существующего кода: стаб, тесты, второй шанс по выводу тестов, Docker/netns, свой фикстурный набор | medium | Apache-2.0 | aider@5dc9490: benchmark/README.md; aider/website/docs/benchmarks.md |

## Слот 0.1.3.6 — SWE-agent, mini-swe-agent

| id | область | изменение | риск | лицензия | источник |
|---|---|---|---|---|---|
| `S136-08` | конвейер/оценка | Добавить внешний SWE-bench-адаптер (issue -> патч -> sb-cli/harness) как отдельный исследовательский прогон, не в продукт | medium | MIT | W: run_batch.py + run/hooks/swe_bench_evaluate.py; M: run/benchmarks/swebench.py |

## Слот 0.1.3.7 — Qwen Code, Kilo Code

| id | область | изменение | риск | лицензия | источник |
|---|---|---|---|---|---|
| `S137-05` | сравнение моделей | sqwidix compare (Arena-lite): N прогонов одной задачи разными моделями в изолированных workdir, сводка, ручной выбор победителя; без нового TUI | medium | Apache-2.0 | qwen-code packages/core/src/agents/arena/ArenaManager.ts; docs/users/features/arena.md |
| `S137-06` | сравнение моделей | Сводка diff по файлам (additions/deletions) и метрики на прогон (шаги, время, tool calls) в отчёте compare | low | Apache-2.0 | qwen-code packages/core/src/agents/arena/diff-summary.ts |
| `S137-11` | маркетплейс | Несколько источников реестра: skills sources add/list/remove (совместимо с Claude-форматом) | low | Apache-2.0 | qwen-code packages/cli/src/commands/extensions/sources.ts |
| `S137-16` | права | Path-glob правила allow/ask/deny с last-match-wins для read/write внутри workspace | medium | MIT | kilocode docs/customize/agent-permissions.md |

## Слот 0.1.3.8 — DeepSeek Harness, Hermes

| id | область | изменение | риск | лицензия | источник |
|---|---|---|---|---|---|
| `S138-01` | plugins/versions | Объявлять engines (совместимость с версией Sqwidix) в манифесте любого внешнего набора расширений (MCP-набор, hooks-пакет, commands-пакет, skills-pack); несовместимый — отказ с явным exact-version исключением. | low | MIT | DSH (plugin-manager: engines.dsh, version-exemptions) |
| `S138-02` | plugins/view | Единый `sqwidix plugins` (list/enable/disable/inspect) поверх MCP-серверов, hooks, команд и скиллов: имя, тип, enabled, sha256, путь; без установки кода и без сети. | medium | MIT | DSH (plugin-manager: список/тумблеры/inspect) + HE (plugin gate) |
| `S138-03` | plugins/capabilities | Capability-манифест внешнего пакета: tools.override, network.egress, fs.write, hooks.install; consent-гейт при установке, неизвестные capability отбрасываются fail-closed. | medium | MIT | HE (исторический референс v0.1.1; PluginContext + capability ids) |
| `S138-04` | plugins/index | Расширить индекс маркетплейса скиллов до общего индекса расширений: kind = skill / mcp / hook / command, версия, совместимость, иконка; сохранить HTTPS-only, обязательный sha256 и запрет cross-origin. | medium | MIT | DSH (plugin index / Discover) + наш skills_marketplace.py |
| `S138-05` | web/stream | Тонкая web-поверхность: SSE/WebSocket поток status/review/steer с seq+epoch, replay-окном и truncation watermark; без чата, без записи действий. | medium | MIT | DSH (session-follow / agent/assistant-stream) + HE (TUI gateway replay ring) |
| `S138-06` | web/auth | Токен в стартовом URL -> подписанная cookie; pairing-код для второго браузера; Secure при HTTPS; Host/Origin fence; отказ от wildcard-bind. | medium | MIT | DSH (web-app token/pairing) + HE (pairing store) |
| `S138-09` | cron | Локальный планировщик задач (off по умолчанию): подмножество RFC 5545 + IANA-зоны, at-most-once claim, catch_up, доставка local/telegram; лимиты только время/шаги (A20); реализация независимая, не копировать AGPL-код backend/swarmdeck/services/schedule.py. | high | MIT (DSH/HE), AGPL-код не переносить | DSH (Host Schedule) + HE (cron scheduler) |

## Слот 0.1.3.9 — ZCode self-audit, Codebuff

| id | область | изменение | риск | лицензия | источник |
|---|---|---|---|---|---|
| `S139-07` | plugins | plugin package format over skills_marketplace: manifest (name, version, skills, commands, mcp, hooks) with several components per package, SHA-256 verified install | medium | closed (UX-only) | ZCode .zcode-plugin/plugin.json and marketplaces (289+67) |
