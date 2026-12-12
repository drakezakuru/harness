# WORK — единый план работ 0.1.4.0 (собирающая версия)

Сгенерировано из `proposals-registry.json` (решения владельца: 75 accepted / 55 rejected / 28 deferred / 43 keep).
Пункты «не брать» и «у нас лучше» — отдельно в `REVIEW-SKIP.md`; отложенные — в `docs/sqwidix-deferred/BACKLOG.md`.

## Правила (не нарушать)

- **A20**: бюджет — только время (`seconds`) и шаги (`steps`/`cycles`); `tokens` не лимит ни на одном входе (конфиг, cycle-команды, spawn). Никаких «уложись в N КБ» в промптах и проверках.
- Код — только MIT/Apache-2.0/BSD. AGPL/FSL/GPL — чтение UX, без копирования кода и фрагментов.
- Ключи — только в файлах 0600 вне git; секреты не логировать. Дополнительная платная квота и новый маршрут — отдельное решение владельца.
- Прогоны и полные сьюты — только на `amazon-kokoleka` и GitHub Actions. Числа — только из машинных источников (`result.json`, отчёты).
- Каждая фаза — свой worktree/branch от вершины `v0.1.4.0-work`; merge последовательно; перед merge — зелёные затронутые тесты + четыре guard.

## Фаза A — движок 0.1.3.1 (P0/P1/P2) + A20-зачистка

*сделано: a11408f*

- [x] **S132-01** · error-handling · риск low · Apache-2.0 · `gemini-cli packages/core/src/core/geminiChat.ts:1799-1814`
      Перед решением «пустой финальный текст» нормализовать невидимый контент: убрать zero-width (U+200B–U+200D, U+FEFF, U+200E, U+200F) и HTML-комментарии, затем trim; пусто после нормализации — empty_final, иначе обычный разбор JSON
- [x] **S132-02** · error-handling · риск low · Apache-2.0 · `gemini-cli geminiChat.ts:385-407, utils/constants.ts:20-40`
      Разделить коды протокола: thinking_only (в ответе только <think>/reasoning) и blocked_by_finish_reason (safety/recitation/content_filter/other) вместо общего empty_final/invalid_json; code и finish_reason — в session.jsonl
- [x] **S132-03** · error-handling · риск low · Apache-2.0 · `codex protocol/src/error.rs:127-137 (ResponseIncompleteError)`
      В событие protocol_error писать provider response_id (если провайдер его отдаёт) рядом с finish_reason и кодом — чтобы K2 разбирался по журналу
- [x] **S132-04** · error-handling · риск medium · Apache-2.0 · `gemini-cli geminiChat.ts:316-380,1170-1190 (applyRetryNudge)`
      Опциональный повтор на empty_final: один повтор того же запроса с nudge-строкой в конце messages (не в system), счётчик ошибок протокола не сбрасывается; по умолчанию off, K2 считается по строгому счётчику
- [x] **S132-20** · error-handling · риск low · Apache-2.0 · `codex core/src/responses_retry.rs:44-68`
      Сообщение с временем повтора (UTC) при 429/Retry-After — в консоль и handoff
- [x] **S138-07** · errors/retry · риск low · MIT · `DSH (dsh-llm-retry, ResolvedRetryPolicy)`
      Политика ретраев на маршрут: exponential backoff + jitter, maxRetries, retryableCodes, Retry-After; сейчас в model.py фиксированный retry_delay_s=1.0.
- [x] **S138-08** · errors/empty · риск low · MIT · `DSH (llm-streaming.md: EMPTY_RESPONSE)`
      Пустой ответ (finish=stop, нет контента) — отдельный retryable-класс EMPTY_RESPONSE, не ошибка протокола и не штраф K2 (уточняет V131-P1).
- [x] **S136-07** · протокол · риск low · MIT · `M: max_consecutive_format_errors=3; W: max_requeries=3`
      Сделать порог ошибок протокола настраиваемым (limits.protocol_errors, дефолт 5, диапазон 3-10), чтобы сравнивать 3 (как у них) и 5 без правки кода
- [x] **S133-15** · Безопасность · риск medium · n/a (наш код) · `Sqwidix 2f3ccc2: jev.py, контракт §4; сравнение с opencode/flecten`
      JEV оставить, но в local-first профиле разрешить явное [jev] mode = off с предупреждением в doctor и отчёте: у конкурентов безопасность детерминирована (правила плюс человек), JEV — наш дополнительный слой. В server/careful — по-прежнему обязателен.
- [x] остаток S133-15: строка-warning «JEV выключен (решение владельца)» в отчёте/final item, не только в doctor

## Фаза B — K2/errors в цикле: повтор, повторы действий, обрывы, no-progress, reminder

*сделано: e20b066 (merge 1b0398b), полный сьют ветки 2569 passed + 11 новых тестов*

- [x] **S135-16** · errors · риск low · Apache-2.0 · `cline@271201e: sdk/packages/llms/src/providers/middleware/retry-empty-response.ts`
      Один retry на пустой ответ до первого контента, с агрегацией usage и запретом retry после первого part
- [x] **S135-17** · errors · риск low · Apache-2.0 · `cline@271201e: apps/vscode/src/core/prompts/responses.ts (repeatedToolCall)`
      Детект одинаковых действий подряд: после N идентичных action.key() — наблюдение и счётчик ошибок протокола
- [x] **S139-12** · tools · риск low · Apache-2.0 · `Codebuff truncated-write-guard`
      truncated-write guard: refuse a write/str_replace whose arguments were cut off (unclosed JSON, finish_reason=length); never repair JSON for mutating tools
- [x] **S139-11** · protocol · риск medium · `Codebuff turn-progress (40 steps)`
      no-progress stop: N consecutive steps without file changes and without a new tool result end in an honest finish partial (root only)
- [x] **S133-05** · Ошибки · риск low · MIT · `opencode v2.5.1: session/runner/llm.ts (MAX_STEPS_PROMPT, CONTINUE_AFTER_OUTPUT_LIMIT)`
      На последнем шаге мягкого лимита — явный текст: инструменты больше не исполняются, ответь текстом, что сделано, что осталось, что дальше. При обрыве по length — отдельная инструкция не извиняться, не повторяться, разбить остаток на меньшие куски. Оба текста — часть протокола, не промпт-совет.
- [x] **S139-10** · protocol · риск low · closed (UX-only) · `ZCode system reminders`
      system-reminder channel in cycle observations: todo, remaining time/steps, response style, as a separate observation type that does not spend a step
- [x] **S134-11** · errors · риск low · Apache-2.0 · `goose: crates/goose/src/output_token_limit.rs (69c60d3)`
      Классификация остановки по лимиту вывода: Partial/Empty/Reasoning — различать факт, не вводить лимит
- [x] **S139-06** · planning · риск low · closed (UX-only) · `ZCode TodoWrite/TodoRead + reminders`
      todo with priorities plus system reminders about a stale list (soft turn correction)
- [x] находка при тестировании: `todo_write`/`todo_read` не входили ни в одну роль (манифест заморожен) — plan-state инструменты выдаются корню в loop.py (`PLAN_STATE_TOOLS`), манифест не тронут

## Фаза C — наблюдаемость, журнал, таймауты инструментов

*сделано: 9fe675f (merge 0505d30), 27 тестов, полный сьют 2634 passed; попутно найдены pre-existing дефекты: дамп config от E и TypeError в _run_child (последний — в Фазе I)*

- [x] **S136-03** · наблюдаемость · риск low · MIT · `W: agent/agents.py:1220-1233, поле query в шаге траектории`
      Писать в журнал шага точный вход модели (query), как .traj SWE-agent: сейчас session.jsonl хранит действие и наблюдение, но не полный запрос
- [x] **S136-04** · конвейер · риск low · MIT · `W: attempt_autosubmission_after_error, agents.py:823-868`
      При фатальной остановке (5 ошибок протокола, жёсткий лимит, падение) собирать git diff рабочей папки в артефакт сессии и прикладывать к отчёту
- [x] **S136-05** · исполнение · риск low · MIT · `W: execution_timeout=30, max_consecutive_execution_timeouts=3, total_execution_timeout=1800 (tools/tools.py:139-151); M: timeout=30`
      Явный таймаут на инструмент (по умолчанию 30 с) и остановка после 3 последовательных таймаутов; сейчас таймауты точечные (web/browser/git), общего счётчика нет
- [x] **S136-06** · исполнение · риск low · MIT · `M: environments/local.py:72-92, _run с killpg(SIGKILL)`
      При таймауте инструмента убивать группу процессов (start_new_session=True + killpg), а не только лидера; сейчас subprocess.run(timeout=...) в execution_base.py убивает только процесс
- [x] **S136-09** · качество кода · риск low · MIT · `W: ACI-линтер, docs/background/aci.md`
      После write/patch файла .py возвращать в наблюдение результат ast.parse (точная ошибка синтаксиса), не блокируя запись
- [x] **S132-13** · sessions · риск low · Apache-2.0 · `codex rollout/src/policy.rs:14-30 (PERSISTED_*_TRUNCATION_MARKER)`
      Явный маркер усечения при сохранении усечённого наблюдения в session.jsonl/transcript
- [x] **S132-18** · interface · риск low · Apache-2.0 · `codex /status + exec/src/exec_events.rs:62-78`
      /status показывает токены (in/out) рядом с USD и шагами

## Фаза D — UI-статусы и восстановление связи

*сделано: c99c0a0 (merge 07ca70b), vitest 433/433 + typecheck чисто*

- [x] **S134-16** · ui · риск low · MIT · `OpenHands: src/types/agent-state.tsx (73d5cea)`
      Расширенная карта состояний: rate_limited, awaiting_user_confirmation, user_rejected отдельными статусами
- [x] **S134-21** · ui · риск low · MIT · `OpenHands: src/components/features/chat/connection-recovery-notice.tsx (73d5cea)`
      Connection recovery notice: grace-период, still reconnecting, кнопка Retry
- [x] **S134-28** · ui · риск low · Apache-2.0 · `goose: ui/desktop/src/components/context_xray/ (69c60d3)`
      Context X-Ray: показать состав контекста и использование окна без введения лимитов

## Фаза E — headless/CLI и вопросы владельцу

*сделано: 441a708 (merge 4f00fcd), 28 тестов, полный сьют 2607 passed*

- [x] **S132-09** · headless · риск low · Apache-2.0 · `gemini-cli packages/core/src/output/json-formatter.ts:14-46`
      run --output-format json — один финальный объект {session_id, response, stats, error, warnings} для простых скриптов; JSONL остаётся при --json
- [x] **S132-10** · headless · риск low · Apache-2.0 · `codex exec/src/cli.rs:72-73`
      run --ephemeral — не писать сессию/чекпоинт на диск (CI/корпус); handoff для эфемерной сессии отвечает кодом 2
- [x] **S138-11** · config/dump · риск low · MIT · `DSH (--dump-config / --dump-default-config)`
      `sqwidix config dump` (и --dump-default-config) с редакцией секретов и без сети; правило «неизвестный ключ — ошибка запуска» сохраняется.
- [x] **S137-27** · CLI · риск low · — · `наш docs/sqwidix-v0.1.3.7/shots/ours-help.txt`
      Скрыть/сгруппировать внутренние команды в --help (cycle, sidecar, parity, desktop-*, execution-policy, diagnostics)
- [x] **S139-01** · interface/checkpoints · риск low · closed (UX-only) · `ZCode AskUserQuestion`
      ask_user options gain a preview (markdown snippet/mockup) and owner notes; TUI shows them side by side
- [x] **S133-08** · Вопросы · риск low · MIT + AGPL-3.0 (UX-only) · `opencode v2.5.1: tool/plugin/question.ts, packages/schema/src/form.ts; flecten v0.2.6 (UX): docs/TOOLS.md`
      Расширить ask_user: до 6 структурированных вопросов с header, options, multiple, custom (свой ответ), background: true (агент продолжает, ответ приходит асинхронно как steer). Ответы — недоверенные данные; молчание не согласие.
- ограничения E: background-вопрос виден через `status.pending_questions` (отдельного push-события нет); смешанный батч считается блокирующим, если не все вопросы background

## Фаза F — сессии, чекпоинты, rewind

*сделано: 2c1e0eb (merge 9d17621), полный сьют 2567 passed + 10 новых тестов*

- [x] **S132-12** · sessions · риск medium · Apache-2.0 · `gemini-cli docs/cli/rewind.md`
      /rewind — выбор «разговор+файлы / только разговор / только файлы» поверх checkpoint.json и write-journal receipts
- [x] **S135-08** · checkpoints · риск medium · Apache-2.0 · `cline@271201e: sdk/packages/core/src/hooks/checkpoint-hooks.ts; docs/core-workflows/checkpoints.mdx`
      Чекпоинт на каждую мутирующую запись и CLI sessions rewind --list/--to <seq> поверх существующего rewind.py
- [x] **S135-09** · checkpoints · риск medium · Apache-2.0 · `cline@271201e: docs/core-workflows/checkpoints.mdx; sdk/packages/core/src/session/checkpoint-restore.ts`
      Три режима восстановления: files / task-only / both, с append-only restore-событием и fork вместо удаления истории

## Фаза G — инструкции, правила, контекст

*сделано: c4310fe (merge 2883570), 66 тестов, полный сьют 2673 passed (два прогона); внутри — фикс порядка компакции (механический путь срабатывал раньше модельного и стирал историю до сводки)*

- [x] **S132-16** · memory · риск medium · Apache-2.0 · `codex core/src/agents_md.rs:1-26`
      Иерархия AGENTS.md: корень проекта (маркер .git) → cwd, AGENTS.override.md, fallback-имена, с пометкой untrusted в промпте
- [x] **S133-07** · Контекст · риск low · MIT · `opencode v2.5.1: instructions.mdx`
      Иерархия AGENTS.md: глобальный, проект, вложенные; подгрузка вложенных по мере чтения/листинга, дедупликация, порядок ближайший первым, fallback CLAUDE.md. Это новый загрузчик инструкций; project_memory.py (quote-verified facts.json) не трогать — это другой слой.
- [x] **S135-10** · rules · риск low · Apache-2.0 · `cline@271201e: docs/customization/cline-rules.mdx`
      Условные правила по glob-путям (paths frontmatter) для AGENTS.md и skills; невалидный frontmatter — fail-closed
- [x] **S137-20** · контекст · риск low · MIT · `kilocode docs/customize/custom-rules.md; packages/opencode/src/kilocode/rules-migrator.ts`
      Загрузка проектных инструкций (AGENTS.md, .harness/rules/*.md) с приоритетом project > user и redaction
- [x] **S135-14** · context · риск low · Apache-2.0 · `cline@271201e: docs/core-workflows/working-with-files.mdx`
      @path и @dir/ в задаче и чате: файл как untrusted_content, папка — список и содержимое через artifact offload
- [x] **S135-15** · context · риск medium · Apache-2.0 · `cline@271201e: sdk/packages/core/src/extensions/context/agentic-compaction.ts; docs/features/auto-compact.mdx`
      Модельная компакция с цепочкой предыдущих summary, извлечением file-ops и сохранением стабильного префикса; механическая — fallback

## Фаза H — plan/goal режимы и маршруты моделей

*сделано: cbde58f (merge e3bb17d), 27 тестов, полный сьют 2808 passed; конфликты H×I в loop.py разрешены аддитивно (оба набора хуков сохранены), guards зелёные*

- [x] **S133-01** · Режимы · риск low · MIT · `opencode v2.5.1: packages/core/src/plugin/plan.ts, agents.mdx`
      Добавить plan-режим в sqwidix chat: --mode plan и /plan /build. В plan разрешены чтение, поиск, web, ask_user, finish; write запрещён везде, кроме одного каталога планов (например <session>/plan/); spawn — только read-only роли. В системный промпт — инструкция не реализовывать, а попросить переключиться. Режим — свойство сессии, не глобальный конфиг.
- [x] **S135-06** · modes · риск medium · Apache-2.0 · `cline@271201e: docs/core-workflows/plan-and-act.mdx; sdk/packages/shared/src/prompt/cline.ts; sdk/packages/core/src/extensions/tools/command-guard.ts`
      Жёсткая read-only Plan-фаза: --mode plan, только read/grep/search/web/ask/finish, plan-артефакт, явный переход в act
- [x] **S137-19** · режимы · риск low · MIT · `kilocode packages/opencode/src/kilocode/plan-file.ts`
      Plan-файл как единственная разрешённая запись в plan/read-only режиме
- [x] **S139-18** · planning · риск low · Apache-2.0 · `Codebuff create_plan + end_turn`
      action that writes a plan file and hands it to the owner for review (waiting_plan pause, continue on plan.approve)
- [x] **S137-01** · цель · риск medium · Apache-2.0 · `qwen-code packages/core/src/goals/goal-runtime.ts; docs/users/features/goals.md`
      Goal-режим: /goal с objective, независимый verifier по транскрипту, no-progress 3, остановка только по времени/шагам (без токенов)
- [x] **S137-02** · цель · риск medium · Apache-2.0 · `qwen-code packages/core/src/goals/goal-verifier.ts`
      Verifier требует свежее tool-доказательство (цитата вывода/exit code); нет доказательства — «not yet», цикл продолжается
- [x] **S137-03** · цель · риск low · Apache-2.0 · `qwen-code packages/core/src/goals/goal-protocol.ts (pause reasons)`
      Пауза всегда с причиной: interrupted / verifier_failed / no_progress / limit — в отчёте, stop_reason и TUI
- [x] **S137-04** · идеи · риск low · Apache-2.0 · `qwen-code /goal-draft + наш harness/src/harness/ideas.py`
      Подключить ideas.py как read-only goal-draft: карточки цели с checks, owner-gate перед запуском (сейчас модуль мёртвый)
- [x] **S135-07** · modes · риск low · Apache-2.0 · `aider@5dc9490: aider/coders/architect_coder.py; aider/args.py`
      Раздельные маршруты [model.architect] и [model.editor]: план — архитектор, применение — редактор, fallback на основную модель

## Фаза I — субагенты

*сделано: 0ab3f86 (merge 9451e03), 15 тестов, полный сьют 2781 passed; включая фикс _run_child (BaseDescriptor API, worktree <session>/../worktrees)*

- [x] **S133-04** · Субагенты · риск medium · MIT · `opencode v2.5.1: tool/plugin/subagent.ts, agents.mdx`
      Фоновый spawn: вызов возвращает child_id сразу, родитель получает событие завершения (в консоль/сессию — background-result), может продолжать работу; wait_children остаётся блокирующим для сценария дождаться всех. Продолжение ребёнка — по child_id.
- [x] **S133-21** · Субагенты · риск low · AGPL-3.0 (UX-only) · `flecten v0.2.6 (UX): docs/PROMPTS.md (роли Explore/Implement/Review)`
      Структурированный результат роли: JSON-схема на роль (summary, files, findings, openQuestions; filesChanged, testsRun, blockers; verdict, findings, evidence) с валидацией на завершении. Лимиты — только шаги/время, без токенов (A20).
- [x] **S134-18** · multi-agent · риск medium · Apache-2.0 · `goose: crates/goose/src/agents/subagent_handler.rs, platform_extensions/summon.rs (69c60d3)`
      Субагент-сессия с сохранённым recipe и max_turns, возобновляемая по task id
- [x] **S139-02** · subagents · риск low · closed (UX-only) · `ZCode ~/.zcode/agents/*.md frontmatter`
      role markdown gains disallowed_tools (deny-list narrowing the allow-list) and inject_agents_md (bounded, redacted workspace AGENTS.md in the child prompt)
- [x] **S139-13** · subagents · риск low · Apache-2.0 · `Codebuff MAX_SPAWN_AGENTS_PER_CALL / MAX_LIVE_SUBAGENTS_PER_ROOT`
      explicit spawn guards: per-call spawn limit (6) and a live tree limit (20) on top of max_children/max_depth

## Фаза J — инструменты

*сделано: 5420081 (merge b42b6d0), 26 тестов, полный сьют 2839 passed; guard'ы зелёные (манифест фикстур пересчитан машинно, 181 attested/0 unapproved)*

- [x] **S135-01** · repo-map · риск medium · Apache-2.0 · `aider@5dc9490: aider/repomap.py; aider/website/docs/repomap.md`
      Добавить read-only инструмент code-map: символы файлов, граф ссылок, PageRank-ранжирование, сигнатуры топ-N; без token-budget, размер через artifact offload
- [x] **S135-02** · edit-protocol · риск medium · Apache-2.0 · `aider@5dc9490: aider/coders/editblock_coder.py; aider/coders/search_replace.py; aider/coders/editblock_prompts.py`
      Добавить действие edit с SEARCH/REPLACE-блоками: точное совпадение, допуск ведущих пробелов, Did-you-mean, счётчик неудач, fallback на write после 3
- [x] **S139-03** · tools · риск medium · closed (UX-only) · `ZCode Bash run_in_background, TaskStop`
      background tool run (run_in_background) with a completion event in journal/chat and a stop command (TaskStop analogue)
- [x] **S139-17** · skills · риск low · Apache-2.0 · `Codebuff formatSkillContent (skill resource paths)`
      skill_view returns the skill base directory so scripts/, references/, assets/ resolve against the skill directory, not the workspace
- [x] **S135-04** · git · риск low · Apache-2.0 · `aider@5dc9490: aider/repo.py; aider/website/docs/git.md`
      Опциональный auto-commit после успешного батча правок: детерминированное сообщение, trailer Co-authored-by, по умолчанию off, без push

## Фаза K — провайдеры, approvals, ACP, MCP

*сделано: 2a9fe23 (merge 71bdf93), 34 теста, полный сьют 2873 passed; guard'ы зелёные (манифест фикстур и rename-baseline пересчитаны машинно)*

- [x] **S134-04** · providers · риск medium · MIT · `OpenHands: docs.openhands.dev llm-profiles.md, settings/llm-settings (73d5cea)`
      LLM-профили: сохранённые конфигурации, переключение посреди сессии (/model, tool switch_llm), валидация профиля бэкендом
- [x] **S132-07** · approvals · риск low · Apache-2.0 · `codex execpolicy-rules/src/decision.rs:9-19 (PromptUser)`
      Класс «только человек» (human): правило, которое не может удовлетворить ни JEV, ни авто-ревьюер — только явное подтверждение владельца; в non-interactive — permission_required и остановка
- [x] **S135-12** · approvals · риск medium · Apache-2.0 · `cline@271201e: docs/features/auto-approve.mdx; apps/vscode/src/shared/AutoApprovalSettings.ts`
      Политика auto-approve по классам действий (read project/all, write project/all, browser, MCP) при сохранении JEV для опасного
- [x] **S134-25** · security · риск low · Apache-2.0 · `goose: crates/goose/src/agents/extension_config.rs (69c60d3)`
      Секреты ACP-клиента держать только в памяти (GOOSE_CLIENT_SECRET_*), не писать на диск
- [x] **S134-07** · acp · риск medium · Apache-2.0 · `goose: crates/goose/src/acp/server.rs, documentation/docs/oi-kit/acp (69c60d3)`
      ACP-сервер на stdio: initialize, session.new/load/cancel, session/update (agent_message_chunk, tool_call, tool_call_update), session.requestPermission, переиспользуя наш JSON-цикл
- [x] **S134-08** · mcp · риск medium · Apache-2.0 · `goose: crates/goose/src/agents/extension_config.rs, crates/oi-kit-agent/src/extension.rs (69c60d3)`
      Streamable HTTP MCP за network_gate: per-server allowlist, redaction, запрет в read_only — сейчас HTTP только probe

## Фаза L — скиллы и мультимодальность

*сделано: 61b3fec (merge fd33659), 65 тестов, полный сьют 2766 passed; два rebase'а на уходящую вершину с повторными прогонами и guard'ами* 

- [x] **S137-12** · маркетплейс · риск low · MIT · `kilocode packages/opencode/src/kilocode/marketplace/skill-archive.ts`
      Строгая проверка tar-архива скилла для мультифайловых скиллов: один корень, без symlink/hardlink/traversal, name = id, YAML без eval
- [x] **S137-13** · маркетплейс · риск low · MIT · `kilocode packages/kilo-docs/pages/customize/marketplace.md`
      Флаг --scope project|global и печать назначения до записи
- [x] **S139-04** · multimodal · риск medium · closed (UX-only) · `ZCode Read images/video`
      optional read of an image artifact into the model context (PNG/JPG) when the provider supports vision; screenshots still land in artifacts

## Фаза M — архитектура, docs, workspace trust

*сделано: a4ae903, слито 53bc030 — эталон минимального профиля, граница ядро/продукт, optional distributed, карта расширений, trust gate; после merge карта расширений дополнена действиями J/K и командой acp (df5e7ed)*

- [x] **S136-01** · архитектура · риск medium · MIT · `M: mini-swe-agent agents/default.py 190 строк, линейная история, no tools other than bash`
      Выделить минимальный исполнимый профиль: одно JSON-действие за ход, линейная история, лимиты только шаги/секунды, без sidecar/distributed/desktop/TUI; держать его зелёным отдельным тестом как эталон достаточности
- [x] **S136-02** · архитектура · риск medium · MIT · `M: ядро без продуктовых импортов; S: наш слой`
      Развязать ядро и продуктовые плоскости: loop.py импортирует server_children (loop.py:60); вынести ChildTransport/ServerChildren в инъекцию и закрепить тест-инвариант «ядро не импортирует server_*, sidecar, distributed, tui, desktop, skills»
- [x] **S136-10** · архитектура · риск low · MIT · `W: batch на ThreadPoolExecutor (442 строки); M: batch 275 строк`
      Не наращивать distributed/ (3402 строки): пометить как optional-плоскость, исключить из минимального профиля, развивать только при реальном втором узле
- [x] **S138-10** · docs/extensions · риск low · MIT · `DSH (architecture.md: Where new behavior goes)`
      Таблица «куда добавлять поведение» (goal -> mechanism) для наших точек расширения: docs/harness/РАСШИРЕНИЯ.md, сверяемая тестом с ACTIONS, хуками и командами.
- [x] **S137-31** · безопасность · риск low · Apache-2.0 · `qwen-code docs/users/features/approval-mode.md:127; packages/cli/src/ui/commands/goalCommand.ts`
      Workspace trust gate для автономных режимов (goal/spawn/auto)

## Гейт 0.1.4.0 (DoD)

- [x] Корпус CAN-01..03 × профили model и model+mini на `amazon-kokoleka`: K1 6/6 finish; K2/K3 — 5/6 (CAN-02 model — безлимитный прогон по решению владельца: 4 ошибки протокола, 15 шагов, 345 с; пороги K2/K3 к нему не применялись); `empty_replies` видим в summary.
- [x] Матрица `scripts/run-bench-matrix.sh` — 10/10 (`831765f`, rc=0 все 10 сьютов; финальный перепрогон на `a8e4465` — `MATRIX-FINAL rc=0`, все 10).
- [x] Четыре guard: `scripts/check-docs` + `gen_secret_paths.py --check`; `scripts/secret_scan.py`; `scripts/rename_guard.py`.
- [x] Полный Python-сьют на стенде (без `server_deps`/`browser_artifacts`) + `server_deps` в CI; harness-app `vitest` и `pnpm typecheck`.
- [x] Зелёные `acceptance.yml` и `nightly.yml` на релизном SHA `a8e4465` (run 48907890976 — 5/5 job; 48907891044 — success).
- [x] Аннотированный тег `v0.1.4.0` (объект `7b561dd` → `8f523e8`; diff с `a8e4465` — только docs) → Draft Release (run 48910739990): 18 вложений, имена/размеры совпали; `sha256sum --check --strict` 14/14 OK; `cosign verify-blob` — Verified OK (identity `.../release-desktop.yml@refs/tags/v0.1.4.0`); DEB `0.1.4` amd64/arm64, AppImage x86-64/AArch64, AppStream `0.1.4`; docs вложений побайтово совпали с тегом (`8528bafe…`, `f86ddc93…`).
- [ ] Публикация релиза — отдельное решение владельца (не входит в DoD сборки).

## Карта делегирования

| Волна | Параллельно | Условия |
|---|---|---|
| Волна 1 — сделана | A (движок) | a11408f (эта ветка) |
| Волна 2 | B (loop/model) ∥ D (harness-app UI) ∥ F (sessions/rewind/cli) | 3 агента; файлы не пересекаются: B — loop.py/model.py, D — harness-app/src, F — sessions/rewind/cli |
| Волна 3 | C (execution/session/cli-status) ∥ E (cli headless/ask_user) ∥ G (instructions/context) | C и E делят cli.py — E берёт только новые подкоманды, C — вывод статуса; merge C→E последовательно при конфликте |
| Волна 4 | H (моды/plan/goal) ∥ I (children/roles) ∥ L (skills/multimodal) | H после B и G (loop-хуки), I — children.py/roles, L — skills |
| Волна 5 | J (actions/tools) ∥ K (providers/acp/mcp) ∥ M (архитектура/docs) | J после I (spawn guards), K — новые модули, M — docs/структура |

Правило merge: каждая ветка мержится в `v0.1.4.0-work` по очереди после зелёных затронутых тестов и guard; полный гейт — один раз на финальном SHA.

## Журнал

- 2026-12-11: Фаза A закоммичена — `a11408f` (движок 0.1.3.1 P0/P1/P2 + A20; Python 2557 passed, vitest 422 passed, 4 guard зелёные).
- 2026-12-11: Фаза D сдана агентом и слита — `c99c0a0` (merge `07ca70b`): UI-статусы, connection recovery, Context X-Ray; vitest 433/433, typecheck чисто.
- 2026-12-11: B и F пережили рестарт рантайма (правки в worktree целы), возобновлены; merge — после их отчётов.
- 2026-12-11: опрос 28 отложенных завершён (7 раундов по 4): 27 взято в 0.1.4.0.1–0.1.4.0.6, S136-08 оставлен; план — `docs/sqwidix-v0.1.4.0.1/PLAN.md` + `decisions.json` (`c421e88`), там же фича автодробления планов и волна перепоиска ~50 харнессов после .1.
- 2026-12-11: Фаза F сдана и слита — `2c1e0eb` (merge `9d17621`): per-write checkpoints, `sessions rewind/restore --list/--to`, `--files/--task/--both`, `/rewind` в чате; полный сьют 2567 passed + 10 новых тестов.
- 2026-12-11: запущен агент Фазы E (headless/CLI: S132-09/10, S138-11, S137-27, S139-01, S133-08) параллельно с доработкой Фазы B.
- 2026-12-11: Фаза B сдана и слита — `e20b066` (merge `1b0398b`): цикловые guard'ы и протокольные тексты; реализация — агентская, тесты (11) и интеграция — после трёх пустых отчётов агентов. Полный сьют ветки 2569 passed. Находка: `todo_write`/`todo_read` не были разрешены ни одной ролью — выданы корню как plan-state инструменты, манифест ролей не тронут.
- 2026-12-11: Фаза E сдана и слита — `441a708` (merge `4f00fcd`; ветка перебазирована поверх B): `--output-format text|json|jsonl`, `--ephemeral`, `config dump` с редакцией, сгруппированный `--help`, preview/notes в ask_user, до 6 структурированных вопросов с background. 28 тестов, полный сьют 2607 passed; четыре guard зелёные на слитом дереве (объединённая проверка A+B+D+F: Python 2579 passed, vitest 433, tsc чисто).
- 2026-12-11: запущена Волна 3 от `2f2fc1a`
- 2026-12-11: Фаза G сдана и слита — `c4310fe` (merge `2883570`): иерархия AGENTS.md (глобальный/проект/вложенные, override, fallback-имена, untrusted), glob-правила fail-closed, @path/@dir через artifact offload, модельная компакция с цепочкой summary и стабильным префиксом. 66 тестов, полный сьют 2673 passed; внутри — фикс порядка компакции (механический путь стирал историю раньше модельного).
- 2026-12-11: Фаза C сдана и слита — `9fe675f` (merge `0505d30`, конфликт config.py разрешён union'ом обеих секций): queries.jsonl точного входа модели, git-diff артефакт при фатальной остановке, [tools] таймауты 30с/3 подряд, killpg всей группы процессов (закрыт баг осиротевших внуков), ast-подсказка после записи .py, маркер усечения в журнале, токены в /status. 27 тестов, сьют 2634 passed.
- 2026-12-11: слитое дерево с C проверено (2700 passed, 0 failed); исправлен найденный C дефект E в `config dump` — числовые `*_tokens` больше не редактируются как секреты, дамп приведён к входной схеме и проходит обратный `config.parse` (1bc62c5, регрессионный тест).
- 2026-12-11: Фаза L сдана и слита — `61b3fec` (merge `fd33659`): строгая проверка tar-архива скилла в памяти до распаковки (один корень=id, без symlink/traversal/hidden/secret, YAML-подмножество без eval; лимиты — механика, A20), `--scope project|global` с печатью назначения до записи (+ фикс latent-бага res.target), opt-in `[model] vision=true` (изображение только в копии запроса; журнал/чекпоинт — текстовая метка, fallback-маршрут получает текст). 65 тестов, сьют 2766 passed, guard'ы зелёные.
- 2026-12-11: запущен агент I (субагенты: S133-04, S133-21, S134-18, S139-02, S139-13 + фикс _run_child).
- 2026-12-11: запущен агент H (plan/goal: S133-01, S135-06/07, S137-01..04, S137-19, S139-18) от `2883570`. — агенты C (наблюдаемость/таймауты) и G (инструкции/контекст).
- 2026-12-11: закрыт V131-P2 (CAN-02) — `72aefde`: оба реальных «патрол-статик» артефакта из прогона 32k доказуемо корректны (проба на стенде: тумблер работает, огр движется), чекер был слеп — (1) читал позицию с linearGradient «ogre-*» в defs вместо настоящего огра, (2) не нормализовал начальное состояние тумблера (сцены, стартующие с patrol ON, читались задом наперёд), (3) не давал времени на «возврат на пост» перед вердиктом о покое. Самопроверка 14/14 (негативы падают по прежним причинам — ослабления нет), оба реальных артефакта теперь проходят; три регрессионных фикстура запирают поведение.

- 2026-12-11: Фаза I сдана и слита — `0ab3f86` (merge `9451e03`, ветка перебазирована на `bd9965a`): фоновый spawn с событием `background-result` и продолжением по child_id, JSON-схемы результата роли с fail-closed валидацией (`invalid_role_result`), возобновляемые рецепты субагентов по task_id, `disallowed_tools`/`inject_agents_md` в ролях, спавн-гарды 6/20. Внутри — реальный фикс `_run_child`: прежние поля `BaseDescriptor` не существуют, TypeError глотался и изоляция worktree всегда падала молча; теперь `BaseDescriptor(base_sha=head_sha, files=())`, корень `<session>/../worktrees/<session_id>`, сбой виден шагом `child_worktree_failed`. 15 тестов, сьют ветки 2781 passed, guards зелёные.
- 2026-12-11: Фаза M закоммичена — `a4ae903`: `harness.minimal` (один JSON-действие за ход, линейная история, только steps/seconds; фейковая модель завершает задачу), `ChildTransport`/`WaitSuspended` в ядре и `Deps.children_factory` (loop больше не импортирует server_*; AST-инвариант «ядро × продукт» fail-closed), distributed помечен optional (docstring/README/дока, минимальный профиль его не импортирует), `docs/harness/РАСШИРЕНИЯ.md` со сверкой ACTIONS/хуков/команд/статусов тестом, workspace trust gate (`~/.sqwidix/trusted.toml` 0600, `sqwidix trust allow|deny|list`, goal/auto → `permission_required` в non-interactive). 29 новых тестов, полный сьют 2837 passed/7 skipped, четыре guard зелёные.
- 2026-12-11: Фаза H сдана и слита — `cbde58f` (merge `e3bb17d`, ветка дважды перебазирована поверх слитых C и L): plan/build как свойство сессии (`--mode`, `/plan` `/build`, hard action gate: в plan запрещены write/edit/browser/mcp, разрешена только запись `<session>/plan/plan-N.md`), `plan_write` → `waiting_plan` с переиспользованием cycle-протокола `plan.ready/approve`, goal-режим с независимым verifier'ом по свежим tool-цитатам (contains/regex/absent/exit), паузы с причиной interrupted/verifier_failed/no_progress/limit, `/goal-draft` поверх ideas.py, маршруты `[model.architect]`/`[model.editor]`. Конфликты H×I в loop.py разрешены аддитивно: сохранены и `_instruction_prefix` (I), и phase-хуки (H); дубль `rich_rep` убран. 27 тестов, сьют слитого дерева 2808 passed, четыре guard'а зелёные.
- 2026-12-11: остаток S133-15 закрыт — `553e9d1`/`4476589`: `Report.jev_off` (факт в журнале сессии), строка-warning «JEV выключен (решение владельца)» в текстовом отчёте запуска и в `warnings` финального item JSON/TUI; тесты: loop-половина (off/on) + CLI-половина (json item + текст). Фокус 22 passed.
- 2026-12-11: Фаза J сдана и слита — `5420081` (merge `b42b6d0`, ветка дважды перебазирована): code-map (символы/граф/PageRank, размер через artifact offload), действие edit с SEARCH/REPLACE (отступ/CRLF/Did-you-mean, после 3 неудач — fallback на write), фоновые инструменты (read-only, событие background_complete, stop с отбрасыванием позднего результата), skill_view с каталогом навыка и чтением scripts/references/assets, opt-in auto-commit `[git]` (только пути агента, без push). 26 тестов, сьют слитого дерева 2839 passed; secret_scan после merge потребовал машинного пересчёта аттестаций (12e351c).
- 2026-12-11: Фаза K сдана и слита — `2a9fe23` (merge `71bdf93`, конфликты config.py/loop.py разрешены union'ом; у `ApprovalConfig` восстановлен декоратор `@dataclass(frozen=True), потерянный при слиянии — первый прогон дал каскад TypeError »takes no arguments«, поймано полным сьютом). LLM-профили `[profiles.<name>]` с probe `/models` и `/model`, human-only approvals (неподавляемы JEV/auto/never), auto-approve по классам с жёстким полом SAFETY, ACP stdio-сервер (initialize/session.*/requestPermission), секреты ACP только в памяти, Streamable HTTP MCP за network_gate с allowlist. 34 теста, сьют слитого дерева 2873 passed, guard'ы зелёные.
- 2026-12-11: Фаза M сдана и слита — `53bc030` (merge `a4ae903`+`5950f0b`; конфликты loop.py — оба набора параметров сохранены — и rename-baseline — пересчитан машинным инвентарём, `f73e732`). Минимальный профиль `harness.minimal` (одно JSON-действие за ход, линейная история, only steps/seconds), `ChildTransport` в ядре и `Deps.children_factory` (loop больше не импортирует server_*; AST-инвариант ядро×продукт), distributed помечен optional, `docs/harness/РАСШИРЕНИЯ.md` со сверкой ACTIONS/хуков/команд/статусов, workspace trust gate (`~/.sqwidix/trusted.toml` 0600, `sqwidix trust`, goal/auto → permission_required). 29 тестов; после merge карта расширений дополнена (`df5e7ed`), полный сьют слитого дерева 2902 passed, guard'ы зелёные.
- 2026-12-12: решение владельца по K1 — лимиты времени/токенов для проблемного кейса не применять («пусть тратит час»): в `checks/run_can.sh`/`run_corpus.sh` добавлено значение `off` (без `[limits]`, без внешнего `timeout`, без `max_output_tokens`), профиль `~/.harness/zakapi-nolimit.toml` (timeout 3600, без потолка вывода); CAN-02 model перезапущен без лимитов (`corpus-out-can02d`).
- 2026-12-12: hotfix по CI (acceptance e7bca6b, job server-and-pg): серверный запуск больше не передаёт `tokens` в physical limits (A20), `max_steps` берётся из prepared-лимитов с фолбэком на дефолт actuator'а; обновлены `harness/tests/test_server_worker_lifecycle.py` и `backend/tests/unit/test_harness_physical_budget.py` (steps вместо tokens). Ветка `fix/0.1.4.0-ci` (`f9fcf7f`, `a6f4d6d`), merge `9ba038d`; полный сьют 2902 passed, four guards зелёные.
- 2026-12-12: CI e7bca6b: nightly (live + http-502) success; acceptance — server-and-pg failure (исправлено выше), desktop-native — Rust `cycle_runtime::rust_duplex_runs_the_production_engine_with_an_offline_model` таймаут ожидания question (открыто, воспроизводится независимо от A20-правки).
- 2026-12-12: матрица на стенде дважды не стартовала по инфраструктуре: сначала root-овые файлы в `matrix-work/tmp`, затем диск 100% (1.2G) — удалены 88G старых сборочных артефактов `sqwidix-v004.K8CshT` (3 декабря, mktemp-стиль), теперь 91G свободно; перезапуск на `9ba038d`.
- 2026-12-12: корень падений desktop-native (Rust `rust_duplex`) и Electron e2e найден: Rust-нормализатор событий cycle разрешал у `question` только старые поля, а фаза E добавила `header/multiple/custom/background/notes/questions` — событие отбрасывалось как unknown field, sidecar висел в `_question_handler`, ожидая ответ. Фикс — расширен allowlist `question` в `harness-app/src-tauri/src/cycle/normalizer.rs`; проверено точечным Rust-тестом (0.33s, ok) и тестами серверных лимитов (8+34 passed). Дополнительно: backend wiring больше не падает на `SimpleNamespace` без `steps` (getattr), тест обновлён.
- 2026-12-12: корень падений Electron e2e — UI всё ещё предлагал «Token limit» и слал `limitsJson {tokens}` в `cycle.start`/`limits.update`; A20 отвергает токены, sidecar убивался хостом. Убраны поле и отправка токенов из StartCard/store/types/presets/fake-core, «Raise limit» теперь добавляет 5 минут; e2e-спеки Electron/Tauri обновлены (5xx ретраи по S138-07 — ожидание >1 вызова). Проверено: Electron spec 2/2 passed (22.5с), typecheck чистый.
- 2026-12-12: версии подняты до внутренней semver `0.1.4` (тег по решению владельца — `v0.1.4.0`): `harness.__version__`, `harness/pyproject.toml`, `harness-app/package.json`, `tauri.conf.json`, `Cargo.toml`+`Cargo.lock`, appstream release 0.1.4; CHANGELOG v0.1.4.0; `release-desktop.yml` принимает тег `vX.Y.Z.0` при version `X.Y.Z`. Полный сьют после бампа 2902 passed, four guards зелёные. Коммит `a8e4465`, аннотированный тег создан локально, push тега — после зелёного перепрогона матрицы/CI на этом SHA.
- 2026-12-12: релиз 0.1.4.0 закрыт. Run 48908810820 (первый Draft) упал только на publish: в теге не было `docs/sqwidix-v0.1.4.0/ACCEPTANCE-EVIDENCE.md` и `USER-GUIDE.md` (`test -r`); сборки x64/arm64 и cosign были зелёными. Документы написаны по машинным `summary.json`/отчётам (фазы A–M, KPI, корпус, матрица, CI), чекбокс корпуса приведён к фактам, `limits.tokens` в контракте помечен недоступным, baseline rename-guard дополнен; четыре guard'а зелёные, коммит `8f523e8`. Тег `v0.1.4.0` переставлен на docs-коммит (объект `7f90837` → `7b561dd`; diff с `a8e4465` — только документация), force-push; run 48910739990 success. Draft независимо проверен: `isDraft=true`, 18 вложений (имена/размеры совпали с метаданными), `sha256sum --check --strict` 14/14 OK, `cosign verify-blob` Verified OK (identity `release-desktop.yml@refs/tags/v0.1.4.0`), DEB `0.1.4` amd64/arm64, AppImage x86-64/AArch64, AppStream `0.1.4`, вложенные документы побайтово совпали с тегом. Публикация не выполнялась — отдельное решение владельца.
