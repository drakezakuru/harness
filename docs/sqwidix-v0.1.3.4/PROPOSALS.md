# Предложения слота 0.1.3.4 — OpenHands и goose

**База разбора: 2f3ccc2 (v0.1.3-work).** Источники: OpenHands `73d5cea9f3712cc011cec6434dbd1833d066425b`
(MIT), goose `69c60d3ab9ee847acb4c61d7dabcff13b1503b4a` (Apache-2.0). Статусы `take`/`skip`/
`ours-better` — рекомендация слота; `accepted`/`rejected` решает владелец.

Правила серии соблюдены: код не копируется, лицензии только MIT/Apache-2.0, A20 — никаких
лимитов по токенам (только время/шаги), живых прогонов моделей не было.

| id | область | изменение | риск | лицензия | источник | рекомендация |
|---|---|---|---|---|---|---|
| S134-01 | ui/panel | Переключатель бэкендов с per-backend scoping: настройки, LLM, MCP и автоматизации привязаны к активному серверу; ключ вводится на экране, не зашит во фронт | medium | MIT | OpenHands: `docs/architecture.md`, `backends.md`, `src/api/backend-registry/` | **взять** |
| S134-02 | multi-agent | Делегирование child-разговором: `target=local\|cloud`, `isolation=worktree\|shared`, обязательный самодостаточный бриф, явная `isolation_note` при деградации worktree→shared, `parent_conversation_id` | medium | MIT | OpenHands: `src/services/child-conversation-launch.ts`, `src/constants/child-conversation.ts` | **взять** |
| S134-03 | events | Durable/transient кадры + streaming delta (`item_started`/`delta`/`item_aborted`) с `seq` | medium | MIT | OpenHands: `src/types/agent-server/session-frames.ts` | не брать: event-sourced `seq` сознательно отклонён в `docs/harness/ИСТОЧНИКИ-ИДЕЙ.md` («для CLI избыточно») |
| S134-04 | providers | LLM-профили: сохранённые конфигурации, переключение посреди сессии (`/model`, tool `switch_llm`), валидация профиля бэкендом | medium | MIT | OpenHands: `llm-profiles.md`, `settings/llm-settings` | **взять** |
| S134-05 | skills | Path-triggered rules: gitignore-глобы, инжект в `extended_content` результата инструмента, dedupe «once per conversation», не в сообщение пользователя | low | MIT | OpenHands: `sdk/arch/skill.md` | **взять** |
| S134-06 | sandbox | Плагинные sandbox-бэкенды (Docker/Modal/DigitalOcean/K8s) на разговор | high | MIT | OpenHands: `docker-sandbox.md`, `backend-setup/modal.md`, `backends.md` | не брать: не наш продукт; REPO-04 netns + отсутствие shell уже; пересматривать только для серверного режима |
| S134-07 | acp | ACP-сервер на stdio: `initialize`, `session.new/load/cancel`, `session/update` (`agent_message_chunk`, `tool_call`, `tool_call_update`), `session.requestPermission`, переиспользуя наш JSON-цикл | medium | Apache-2.0 | goose: `crates/goose/src/acp/server.rs`, `documentation/docs/oi-kit/acp` | **взять** |
| S134-08 | mcp | Streamable HTTP MCP за `network_gate`: per-server allowlist, redaction, запрет в read_only — сейчас HTTP только probe | medium | Apache-2.0 | goose: `crates/goose/src/agents/extension_config.rs`, `crates/oi-kit-agent/src/extension.rs` | **взять** (с условием B38-гейта) |
| S134-09 | recipes | Recipe YAML: `parameters`, `extensions`, `settings`, `retry` (`max_retries`, shell success checks, `on_failure`, таймауты), deeplink | medium | Apache-2.0 | goose: `crates/goose/src/recipe/mod.rs`, `documentation/docs/guides/recipes/recipe-reference.md` | **взять** |
| S134-10 | scheduler | Cron-планировщик рецептов (`schedule add/list/remove/sessions/run-now`, 6-полевой cron, paused/running) | medium | Apache-2.0 | goose: `crates/goose/src/scheduler/`, `cli.rs` | не брать: наш server-queue с `pending/running/finished/failed` и без replay безопаснее; cron — не продукт харнесса |
| S134-11 | errors | Классификация остановки по лимиту вывода: `Partial`/`Empty`/`Reasoning` — различать факт, не вводить лимит | low | Apache-2.0 | goose: `crates/goose/src/output_token_limit.rs` | **взять** |
| S134-12 | errors | Слив больших ответов инструментов в файл с ссылкой (порог 200k символов) | low | Apache-2.0 | goose: `crates/goose/src/agents/large_response_handler.rs` | у нас лучше: `resultBudget` + артефакты и TTL 7 дней (`КОНТРАКТ §5`, `harness/README.md`) |
| S134-13 | permissions | LLM-судья read-only + `SmartApprove` (спрашивать только чувствительные вызовы) | medium | Apache-2.0 | goose: `crates/goose/src/permission/permission_judge.rs`, `goose_mode.rs` | у нас лучше: JEV с порогами 0.6/0.4, «почти-нет» ×3, fail-closed (`jev.py`) |
| S134-14 | security | Prompt-injection scanner + egress inspector на результаты инструментов | medium | Apache-2.0 | goose: `crates/goose/src/security/` | не брать: B46 — не отправлять данные неизвестным сканерам; наш `untrusted()`-маркер детерминирован |
| S134-15 | ui | Вкладки разговора: files/commits/planner/terminal/browser/usage/project/tasklist + resizable split | medium | MIT | OpenHands: `src/components/features/conversation/conversation-tabs/` | **взять** (для internal fleet view) |
| S134-16 | ui | Расширенная карта состояний: `rate_limited`, `awaiting_user_confirmation`, `user_rejected` отдельными статусами | low | MIT | OpenHands: `src/types/agent-state.tsx` | **взять** |
| S134-17 | resume | Session `--fork`/`--edit`/`--history` | low | Apache-2.0 | goose: `crates/goose-cli/src/cli.rs` | не брать: наш resume — восстановление прерванного запуска (T-34), fork противоречит «памяти между запусками нет» |
| S134-18 | multi-agent | Субагент-сессия с сохранённым recipe и `max_turns`, возобновляемая по task id | medium | Apache-2.0 | goose: `crates/goose/src/agents/subagent_handler.rs`, `platform_extensions/summon.rs` | **взять** |
| S134-19 | cli | Headless `--output-format json\|stream-json` | low | Apache-2.0 | goose: `crates/goose-cli/src/cli.rs` (`OutputOptions`) | у нас лучше: `sqwidix run --json` — JSONL-события, codex-совместимо (`shots/ours-run.txt`) |
| S134-20 | acp | ACP по HTTP/WebSocket (`goose serve`, `X-Secret-Key`, origin-allowlist) | high | Apache-2.0 | goose: `crates/goose-cli/src/cli.rs`, `documentation/docs/oi-kit/acp` | не брать: stdio достаточно; наш server/queue уже закрывает удалённый доступ |
| S134-21 | ui | Connection recovery notice: grace-период, «still reconnecting», кнопка Retry | low | MIT | OpenHands: `src/components/features/chat/connection-recovery-notice.tsx` | **взять** |
| S134-22 | automation | Automations dashboard: расписание/webhook, события, git-sync, шаблоны | medium | MIT | OpenHands: `src/routes/automation-*.tsx` | не брать: внешние триггеры — вне харнесса; серверная очередь уже есть |
| S134-23 | providers | Provider inventory: план обновления, причины пропуска, unknown-доступность | low | Apache-2.0 | goose: `crates/goose/src/providers/inventory/` | у нас лучше: `execution_policy.models()` требует `available=unknown`, не выдумывает доступность |
| S134-24 | context | Авто-компакция по порогу 225 000 токенов «под price tier» (не максимум запроса) | low | Apache-2.0 | goose: `crates/goose/src/context_mgmt/mod.rs` | не брать: A20 запрещает токен-пороги; наша компакция — по переполнению контекста |
| S134-25 | security | Секреты ACP-клиента держать только в памяти (`GOOSE_CLIENT_SECRET_*`), не писать на диск | low | Apache-2.0 | goose: `crates/goose/src/agents/extension_config.rs` | **взять** (вместе с S134-07) |
| S134-26 | errors | `max_turns` default 1000 + `max_tool_repetitions` для остановки петель | low | Apache-2.0 | goose: `crates/goose-cli/src/cli.rs` | у нас лучше: лимиты шагов/времени + финальный ход, автоматическое обнаружение петель в `hooks.py` |
| S134-27 | cli | `gateway` (внешние платформы, pairing) и `roam`/P2P-агенты | high | Apache-2.0 | goose: `crates/goose-cli/src/commands/{gateway,roam}.rs` | не брать: не наш продукт, расширяет сетевую поверхность |
| S134-28 | ui | Context X-Ray: показать состав контекста и использование окна без введения лимитов | low | Apache-2.0 | goose: `ui/desktop/src/components/context_xray/` | **взять** (для internal fleet view) |
| S134-29 | acp | ACP-агенты как провайдеры (Claude Code/Codex/Copilot/Cursor/Gemini/Pi/Amp) | high | Apache-2.0 | goose: `documentation/docs/guides/acp-providers.md`, `crates/goose/src/providers/*_acp.rs` | не брать: обходят наш бюджет/учёт и узкий стек ZakAPI/DotAi/local |

## Итог

- **взять (take):** 14 — S134-01, 02, 04, 05, 07, 08, 09, 11, 15, 16, 18, 21, 25, 28.
- **не брать (skip):** 10 — S134-03, 06, 10, 14, 17, 20, 22, 24, 27, 29.
- **у нас лучше (ours-better):** 5 — S134-12, 13, 19, 23, 26.

## Пять приоритетных для 0.1.4.0

1. **S134-07 + S134-25 (ACP-сервер + секреты в памяти).** Даёт внешним клиентам (Zed и
   др.) управлять нашим харнессом тем же протоколом, которым goose управляет своим
   desktop; наш JSON-цикл уже почти совпадает по форме (одно действие — один разбор).
2. **S134-02 (child-разговор с worktree/shared).** Прямое расширение нашего `spawn`:
   изоляция ребёнка через уже существующий `WorktreeManager`, честная заметка при
   деградации. Не требует distributed/.
3. **S134-11 (Partial/Empty/Reasoning).** Дешёвая и полезная обработка ошибок: отличать
   пустой ответ от частичного и от «reasoning съел бюджет», не вводя лимитов (A20).
4. **S134-04 (LLM-профили).** Нашему узкому стеку не хватает UX переключения
   primary/fallback/mini посреди сессии; профили ложатся на существующие `[model.*]`.
5. **S134-05 (path-triggered rules).** Самый дешёвый способ приблизить наши правила к
   контексту файла, не раздувая системный промпт.

## Атрибуция

Идеи использованы как знание, код не копировался. Формат источников — по образцу
`docs/harness/ИСТОЧНИКИ-ИДЕЙ.md`: «Харнесс: путь (лицензия, commit)». При переносе
любого фрагмента кода в 0.1.4.0 — отметка в заголовке файла и проверка лицензии
(MIT/Apache-2.0/BSD).
