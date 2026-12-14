# 0.1.4.1 — план версии (сборка принятых предложений повторного аудита 50 харнессов)

Источник — решения владельца 2026-12-14 (опрос всех 109 `take`-предложений реестра [PROPOSALS-REGISTRY.md](../sqwidix-v0.1.4.0.8/PROPOSALS-REGISTRY.md) через виджет, 28 раундов × 4). Машинный источник: [decisions.json](./decisions.json). Ручная правка списка пунктов запрещена.

## Итог опроса

- Всего опрошено `take`-предложений: **109**.
- `take` в 0.1.4.1: **97**.
- `deferred` в 0.1.4.2 (следующий патч серии): **12**.
- `rejected`: **0**.
- Объединение: `H08-S01-11` + `H08-S04-16` — одна реализация ephemeral `/btw` в `sqwidix chat` и Electron UI.

## Взято в 0.1.4.1 (97)

### Слот S01 (11)

| id | область | изменение | риск | лицензия |
|---|---|---|---|---|
| `H08-S01-01` | hooks | Добавить стабильные content-addressed ключи хуков `v1:<Event>:<matcher>:<hash16>` и подкоманды диагностики/управления `hooks doctor` и `hooks disable --broken` для быстрого отключения битых хуков без правки конфига вручную. | low | Apache-2.0 |
| `H08-S01-02` | cron | Добавить опциональный детерминированный `gate`-скрипт к задачам `sqwidix cron`: перед запуском агента запускается команда проверки; при exit 0 и пустом stdout тик пропускается без вызова модели и без траты шагов/секунд A20, а непустой stdout передаётся задаче. | low | Apache-2.0 |
| `H08-S01-03` | sandbox | Добавить команду самопроверки границ изоляции (`sandbox --verify` / `doctor --verify-sandbox`): реальная проверка записи в workdir, отказа записи вне workdir и статуса PID/network namespace до старта задачи с политикой fail-closed. | medium | Apache-2.0 |
| `H08-S01-04` | trust | Добавить фазу discovery перед `sqwidix trust allow`: до подтверждения папки выводить сводку найденных локальных hooks, MCP-серверов, кастомных команд и опасных переопределений настроек. | low | Apache-2.0 |
| `H08-S01-05` | plugins | Внедрить update-diff consent при обновлении расширений в `sqwidix plugins`: повторно запрашивать согласие пользователя только если между версиями изменились capabilities, hooks, MCP или исполняемые скрипты. | low | Apache-2.0 |
| `H08-S01-06` | approvals | Привязать вердикты JEV к снимку ревизии прав, настроек и окружения (`ScoreAuthorization`) с авто-инвалидацией при их смене, и ввести маркер `prompt-user` правил политики, который не обходится авто-режимами. | medium | Apache-2.0 |
| `H08-S01-07` | checkpoints | Расширить `/rewind` (`Esc Esc`) выбором одного из трёх режимов (откат диалога + файлов, только диалога или только файлов) и добавить именованные закладки состояния `/resume save <tag>`. | low | Apache-2.0 |
| `H08-S01-08` | worktrees | Добавить автоматическую уборку немодифицированных worktree (`maybeCleanup`: если нет отличий от `base_sha`, удалять worktree при завершении, иначе сохранять). | low | Apache-2.0 |
| `H08-S01-09` | permissions | Ввести список `explicitActions` в `permissions.py` / `safety.py`: широкие wildcard-разрешения (`allow: *`) никогда не открывают критические действия (публикация, `git push`, удаление вне workdir) без явного правила. | low | MIT |
| `H08-S01-10` | memory | Если когда-либо включать opt-in память между сессиями (off по умолчанию), оформлять кандидатов только через рецензируемый `/memory inbox` (`.patch` и черновики `SKILL.md` с dry-run) без прямой записи агентом. | medium | Apache-2.0 |
| `H08-S01-11` | ui | Добавить в `sqwidix chat` UX-команду `/btw` для короткого бокового вопроса по текущему контексту без засорения основной истории воркера (строго UX-идея без заимствования кода). | low | Proprietary (UX-only) |

### Слот S02 (9)

| id | область | изменение | риск | лицензия |
|---|---|---|---|---|
| `H08-S02-01` | security | Добавить композитные детерминированные policy rails (fetch-to-exec, raw-disk-op, catastrophic-delete) и EnsembleSecurityAnalyzer (max-severity с fail-closed HIGH при исключении анализатора и опцией propagate_unknown) перед JEV-проверкой в safety.py/jev.py | medium | MIT |
| `H08-S02-02` | plugins | Привязать выданные секреты и capability-допуски плагина к точной ревизии/SHA-256 (secret_grant_revision) со сбросом согласия при обновлении и добавить throwaway preflight-проверку источника плагина во временном каталоге с закреплением полного 40-char git SHA до установки | low | MIT |
| `H08-S02-03` | subagents | В children.py дополнить пересечение прав строгим наследованием MCP-конфига родителя (inherit_mcp_config: собственные объявления MCP-серверов дочернего агента отбрасываются, а не мержатся) и preflight-проверкой подмножества инструментов до спавна | low | MIT |
| `H08-S02-04` | reliability | В lock/lease-механизмах handoff.py и cron_store.py сохранять не только PID, но и время старта процесса из /proc/<pid>/stat (owner_started_at) для защиты от гонки повторного использования PID при захвате осиротевшего lock/lease | low | MIT |
| `H08-S02-05` | ui/keyboard | В Electron-оболочке harness-app ввести стек Escape-слоёв (openLayers), чтобы нажатие Escape закрывало ровно верхний открытый popover/menu/drawer, не сбрасывая нижние панели и не перехватывая диалоги с собственным обработчиком | low | MIT |
| `H08-S02-06` | hooks | Добавить в hooks.py наблюдатель длительности фоновых хуков (HookRuntimeObserver с цензурированным наблюдением exited=false при превышении окна ожидания в секундах), чтобы sqwidix doctor и журнал показывали зависшие async-хуки до их перевода в blocking | low | Apache-2.0 |
| `H08-S02-07` | modes | При переходе из plan-фазы в build генерировать структурированный handover-блок (Discoveries / Relevant Files / Implementation Notes) с находками исследования, не дублирующий сам текст plan-N.md | low | MIT |
| `H08-S02-08` | ui/chat | Добавить неблокирующие suggestion-чипсы (blocking=false, 1–2 кнопки следующего действия с label/description/prompt) для вывода в Electron и текстовых подсказок в sqwidix chat после finish без блокировки основного ввода | low | MIT |
| `H08-S02-09` | sandbox | Ввести правило локального скоупинга политики сети: проектный конфиг не может ослабить глобальный режим network=deny или расширить allowed_hosts сверх глобально доверенного списка (по аналогии с SandboxConfig.scope) | low | MIT |

### Слот S03 (9)

| id | область | изменение | риск | лицензия |
|---|---|---|---|---|
| `H08-S03-01` | context | Add a configurable `polling` step interval to Sqwidix observation micro-compaction so old tool outputs are elided in batches every N steps instead of mutating history prefix on every turn, preserving provider prompt caching without adding token budgets (A20). | low | MIT |
| `H08-S03-02` | context | Add a ClosedWindow history pass before compaction/model calls that collapses earlier `read` observations for the same file path into a compact marker when a newer `read` of that file exists in the active context. | low | MIT |
| `H08-S03-03` | tools/sandbox | Ensure LocalPort / verification command timeouts spawn subprocesses in a new session (`start_new_session=True`) and terminate the entire process group (`os.killpg(..., SIGKILL)`) on timeout so child processes are never orphaned. | low | MIT |
| `H08-S03-04` | loop/guards | Add an advisory exact-repeat tool-call reminder (`repeat-tool-reminder`) that injects a non-blocking observation nudge at [3, 5, 8] identical action+argument calls (key-order normalized) and resets on steer or action change. | low | MIT |
| `H08-S03-05` | sandbox | Report explicit sandbox enforcement completeness (`full` vs `partial`) in `sqwidix doctor`, `execution-policy`, and session events so callers requiring strict isolation fail closed when running on partial backends. | medium | MIT |
| `H08-S03-07` | plugins/security | Add opt-in static AST inspection (`sqwidix plugins inspect --deep`) for Python skill/plugin scripts flagging dynamic imports (`__import__`, `importlib`) and computed attribute access (`getattr`, `__dict__[...]`) as diagnostic hints. | low | MIT |
| `H08-S03-08` | jev/policy | Harden JEV classifier prompts with XML delimiters and comment/obfuscation normalization before `policy.toml` matching and JEV inspection to prevent prompt-injection or backslash/quote-splitting bypasses. | low | MIT |
| `H08-S03-09` | permissions | Enforce a `ProtectedController` floor requiring explicit confirmation (`ask`/`danger`, never bypassed by saved `always`) before writes to `.harness/**`, `policy.toml`, `plugins.toml`, `approvals.json`, and `AGENTS.md`. | low | Apache-2.0 |
| `H08-S03-10` | ui/chat | Add Codex/Hermes-style backtrack navigation (`Esc Esc` / `/rewind`) in `sqwidix chat` to browse prior user turns, edit-and-resend with atomic session/snapshot rewind on submit, or fork a child session. | low | MIT |

### Слот S04 (10)

| id | область | изменение | риск | лицензия |
|---|---|---|---|---|
| `H08-S04-01` | jev/ui | Clean-room UX adoption: intercept GPG pinentry and SSH passphrase prompts raised by git/verification subprocesses and render them in native Electron/chat modal dialogs with an optional memory-only cache timeout in seconds (A20), without copying any FSL-1.1-MIT code. | low | FSL-1.1-MIT |
| `H08-S04-02` | context/cache | Clean-room UX adoption: add an optional seconds-based prompt-cache keep-warm interval (`cache_warming_interval_s`, A20) during long verification or subagent runs so provider prefix caches do not expire mid-task, without copying any FSL-1.1-MIT code. | low | FSL-1.1-MIT |
| `H08-S04-03` | hooks | Clean-room UX adoption: extend Sqwidix `VALID_HOOK_EVENTS` with `Interrupt` (on user cancellation) and `PermissionResult` (observing granted/denied/cancelled approval outcomes) for complete audit and notification hooks, without copying any FSL-1.1-MIT code. | low | FSL-1.1-MIT |
| `H08-S04-05` | tools/edit | Run an optional fast tree-sitter syntax validation pass (500ms timeout) after `write` and `edit` actions and attach line-numbered syntax error hints to the tool result so syntax mistakes are caught before verification runs. | medium | MIT |
| `H08-S04-06` | sandbox/linux | On Linux hosts with a user systemd manager, optionally launch verification/build child commands inside a transient systemd user scope (`KillMode=control-group`, `CollectMode=inactive-or-failed`) to guarantee full descendant termination on stop or timeout. | low | MIT |
| `H08-S04-12` | security/network | Harden `network_gate.py` / `web_fetch` against SSRF and exfiltration by unwrapping non-canonical IPv4/IPv6 literals (hex/octal/decimal/`::ffff:`), pinning resolved DNS IPs, enforcing per-origin approvals, and flagging high-entropy or oversized query strings. | low | Apache-2.0 |
| `H08-S04-13` | checkpoints | Add dependency-closed per-hunk revert with automatic between-turn manual-edit reconciliation (`reconcile`) and offer a 'Summarize side-quest' option during `sqwidix sessions rewind` instead of dropping pruned turns completely. | low | Apache-2.0 |
| `H08-S04-14` | security/policy | Adopt a closed-world secret-dump hold (`_shell_secret_dumps.py` + `GitHold` pattern) in `policy.toml`/JEV to intercept reads or prints of `.env`, `.netrc`, `.git-credentials`, git configs, and harness logs before execution. | low | Apache-2.0 |
| `H08-S04-16` | chat/cache | Add an ephemeral `/btw` side-question command in `sqwidix chat` (and Electron UI) reusing the exact system prompt, normalized history, and tool schemas (`_DenyAllToolset`, max 2 steps per A20) so prompt cache stays warm without polluting session history. | low | Apache-2.0 |
| `H08-S04-17` | ui/chat | Collapse large clipboard pastes (>1000 chars or >15 lines) into `[Pasted text #n]` chips in `sqwidix chat` (expanded on submit/`$EDITOR`) and separate `Ctrl-S` immediate steer from `Enter` queue. | low | Apache-2.0 |

### Слот S05 (8)

| id | область | изменение | риск | лицензия |
|---|---|---|---|---|
| `H08-S05-01` | trust | Добавить в `sqwidix trust` варианты глубины доверия (`Trust` / `Trust parent folder` / `Trust (session only)`) и явные CLI-флаги `--approve`/`--no-approve` для предсказуемых автоматических прогонов. | low | MIT |
| `H08-S05-02` | security/ui | Экранировать ANSI-последовательности, управляющие и невидимые bidi-символы (`\x1b`, `\r`, `\u202e`) через санитайзер перед печатью локальных путей и команд MCP/хуков/плагинов в терминальных промптах `sqwidix trust` и `sqwidix plugins`. | low | Apache-2.0 |
| `H08-S05-03` | loop/a20 | Добавить в `loop.py` детектор отсутствия прогресса по шагам (A20): после N последовательных шагов (напр., 40) без принятых правок файлов и без новых результатов инструментов завершать ход со статусом `partial` и честным сообщением без упоминания стоимости/бюджета. | low | Apache-2.0 |
| `H08-S05-04` | providers | Поддержать ссылки `env:VAR_NAME` в конфиге провайдеров (хранить имя переменной, а не сам ключ) и `!command` резолвер секретов с кэшем только в памяти процесса (в дополнение к `S134-01`). | low | MIT / Apache-2.0 |
| `H08-S05-06` | tools/hints | Добавить компактный 1-строчный `shell-mismatch-hint` при ошибках диалекта внешних проверок и опциональный перехват антипаттернов (`cat`/`grep`/`find`) с подсказкой нативных действий Sqwidix (`read`/`grep`/`search_files`/`code_map`). | low | MIT / Apache-2.0 |
| `H08-S05-08` | protocol/session | Добавить защиту `stdout` (`takeOverStdout` → `stderr`) в протокольных режимах `run --json` / `acp` и append-only `context_edit` записи в журнале сессии для коррекции проекции модели без переписывания сырой истории. | low | MIT |
| `H08-S05-09` | ui/sessions | Взять UX-паттерны Copilot CLI: скрывать пустые сессии без пользовательских сообщений из списка `sessions` (даже если менялись режим/права), уточнить подсказку прерывания при ожидании фона и изолировать сохранённые MCP-секреты пользователя от repo-плагинов. | low | Proprietary (UX-only) |
| `H08-S05-10` | checkpoints | Усилить квитанции/снимки правок fail-closed проверкой (отказ редактировать симлинки, директории и бинарники сверх лимита, которые нельзя откатить побайтно) с хранением метаданных отката в `0600` вне рабочей копии и принципом `refuse, never downgrade` для OS-песочницы. | low | Apache-2.0 |

### Слот S06 (11)

| id | область | изменение | риск | лицензия |
|---|---|---|---|---|
| `H08-S06-01` | safety | Добавить перед JEV/подтверждением двухступенчатый детерминированный `destructive_command_refusal` для критических действий: безусловный `Deny` для катастрофических целей (`/`, `$HOME`, каталоги ключей, блочные устройства) и режим `Reflect` с обязательным полем `justification`, блокирующий слепой повтор вызова без явного обоснования. | low | MIT |
| `H08-S06-03` | performance/hibernation | Добавить настраиваемую гибернацию длительно простаивающих сессий (`hibernation_idle_secs`, только по физическому таймеру простоя A20, 0 = выкл.): при простое сбрасывать производные кэши рендера и индексов, сохраняя последний кадр, черновик ввода и авторитетное состояние сессии на диске. | medium | MIT |
| `H08-S06-04` | tools/background | Добавить настраиваемый порог автоперевода долгого инструмента в фон (`auto_background_timeout_ms`, напр. 3000–10000 мс, 0 = выкл., единицы времени A20) с возвратом `task_id` и продолжением хода без отмены запущенной операции (кроме самого `wait_children`). | low | MIT |
| `H08-S06-05` | summary/receipts | Усилить `summary_cards.py` (`sqwidix sessions card`) строгим разграничением статусов действий (`blocked` до запуска / `denied_by_user` / `ran_failed` / `unknown` без exit-кода) исключительно по метаданным хоста, не доверяя строкам `BLOCKED:` из текста ответа MCP или субагента. | low | MIT |
| `H08-S06-06` | cache/prefix | Ввести трекер замороженного префикса промпта (`PromptPrefixPin`): разделять легитимные переходы (`change:model`, `change:mode`, `change:goal`, `reset:compaction`) и незадекларированный `drift:<component>` с сохранением старого пина при дрифте и запретом пересборки системного промпта с диска внутри tool-цикла. | low | MIT |
| `H08-S06-07` | remote/ssh-broker | В `sqwidix-remote` добавить опциональный режим локального провайдер-брокера через reverse SSH tunnel (`-R`) с эфемерным `0600`-токеном, чтобы удалённый воркер не хранил API-ключей на диске и не требовал прямого сетевого egress к LLM-провайдерам. | medium | MIT |
| `H08-S06-08` | sandbox/git-metadata | Закрыть на запись метаданные Git внутри рабочего дерева (`config`, `config.worktree`, `commondir`, `hooks/` с поддержкой `.git`-файла worktree и проверкой на посторонние hardlink) в `safety.py` и песочнице, оставляя `objects/`, `refs/` и `index` доступными для штатной работы с ветками и коммитами. | medium | MIT |
| `H08-S06-09` | approvals/exfiltration | Добавить опциональный анти-эксфильтрационный барьер `ask_on_external_origin` (off по умолчанию): если мутирующий или внешний вызов дословно повторяет фрагмент (>=12 байт), полученный из `web_fetch` или внешнего MCP в текущей сессии, требовать свежее подтверждение человека (и падать fail-closed в headless). | medium | MIT |
| `H08-S06-10` | goal/circuit-breaker | Добавить в автономный `goal`-режим предохранитель `no_progress_circuit_breaker`: при серии ходов без фактического изменения файлов (`committed_file_change`, игнорируя пустые no-op правки) или при пустых ответах применять нарастающий backoff по секундам/шагам A20 и чисто останавливать цикл вместо холостого сжигания шагов. | low | Apache-2.0 |
| `H08-S06-11` | hooks/security | Снимковать пользовательские скрипты хуков/валидаторов при старте сессии в изолированную приватную копию (`<session>/guardrails/`), чтобы агент не мог подменить или отключить скрипт проверки посреди активной сессии. | low | Apache-2.0 |
| `H08-S06-12` | loop/repeat-guard | Усилить защиту от зацикливания в `loop.py` по схеме `RepeatGuard`: учитывать хэши как показанного модели текста, так и сырого ответа инструмента (`shown`/`returned`) по неупорядоченным параллельным раундам, сбрасывать серию только при реальной мутации дерева (`note_tree_moved`) и останавливать ход по порогу `max_identical_rounds` (A20, шаги). | low | Apache-2.0 |

### Слот S07 (7)

| id | область | изменение | риск | лицензия |
|---|---|---|---|---|
| `H08-S07-01` | web | Убрать токен доступа из cookie в `sqwidix web` (т. к. cookie на 127.0.0.1 шарятся между всеми портами localhost): хранить токен на клиенте и передавать в заголовке `Authorization`, а для `SSE`/`<img>`/скачиваний выдавать короткоживущие path-scoped тикеты. | low | MIT |
| `H08-S07-02` | ui | Добавить санитизацию управляющих терминальных последовательностей (ANSI/OSC) для вывода команд, ответов модели и reasoning перед отрисовкой в `sqwidix chat`, предотвращая перерисовку TUI или подмену буфера обмена через OSC 52. | low | MIT |
| `H08-S07-03` | checkpoints | Принудительно передавать `-c core.fsmonitor=false -c core.quotePath=false` во все внутренние git-вызовы снятия снапшотов/worktree, чтобы `.git/config` недоверенного репозитория не мог запустить внешние команды. | low | MIT |
| `H08-S07-04` | plugins | Закрепить argv-only запуск команд плагинов без shell-интерполяции и добавить 5-секундную проверку перехода в активное состояние (аналог `agent_prompt_stalled` и отказа `agent_blocked`) при постановке задачи дочерним процессам/воркерам. | low | Apache-2.0 |
| `H08-S07-05` | plugins | Внедрить MCP Ledger с маркер-блоками и приоритетом пользовательских записей (установка плагина не перезаписывает настроенный пользователем MCP-сервер с тем же именем, а удаление чистит только свои записи) плюс проверку хешей расширений при старте. | medium | MIT |
| `H08-S07-06` | desktop | Добавить в Electron UI действие «Цитировать в ввод» для выделенного фрагмента ответа и Design Mode во встроенном окне предпросмотра (клик по DOM-элементу с передачей селектора, стилей и кроп-скриншота в чат). | low | MIT |
| `H08-S07-07` | acceptance | Расширить `AcceptanceBoard` опциональными структурированными ссылками `evidenceRefs` (`kind`: `file\|commit\|text\|check`, `ref`, SHA-256/commit `fingerprint`), которые ядро сверяет с реальными артефактами и отклоняет при устаревании или несовпадении. | medium | MIT |

### Слот S08 (11)

| id | область | изменение | риск | лицензия |
|---|---|---|---|---|
| `H08-S08-01` | review | Добавить в `AcceptanceBoard` / `quality_gate` для субагента `reviewer` обязательную проверку строковых маркеров доказательств (`FILES_REVIEWED:`, `CHECKS:`, `CODE:`) и сверку того, что `FILES_REVIEWED` покрывает каждый изменённый файл из `git diff` (или содержит явный маркер `no-changes` при пустом диффе). | low | Apache-2.0 |
| `H08-S08-02` | diagnostics | Добавить детерминированный двухуровневый классификатор простоя воркера в `sqwidix chat` и `sqwidix web`: `120` секунд без событий — предупреждение, `600` секунд — липкий статус `stalled`, сбрасываемый только при поступлении нового события прогресса. | low | Apache-2.0 |
| `H08-S08-03` | review | Добавить в `AcceptanceBoard` проверку релевантности пост-ревью диффа (`review-impact`): если после одобрения ревьюера в репозитории появились правки, проверять дифф против файлов задачи и тестов и сбрасывать затронутые критерии в повторную проверку (сохраняя одобрение только для явно нерелевантных правок). | medium | Apache-2.0 |
| `H08-S08-04` | context | Стандартизировать ленивую загрузку документации проекта (`docs/harness/index.md`) через 3-колоночную таблицу (`файл`, `назначение`, `триггер загрузки`) и внутрисессионный кэш по `mtime`/`stat`, чтобы воркер загружал профильные правила только при попадании триггера и не перечитывал неизменившиеся файлы. | low | Apache-2.0 |
| `H08-S08-05` | git | Добавить в многовкладочный UI и воркеры UX-механизм `advisory file claims` (мягкое предупреждение при попытке править файл, занятый активным воркером в другой вкладке, с автоснятием по завершению или таймауту) и жёсткую блокировку мутирующих Git-команд (`commit`, `stash`, `restore`, переключение ветки) в том же каталоге на время чужого активного шага (строго UX-идея без заимствования кода). | low | BUSL-1.1 / Empryo-1.0 (UX-only) |
| `H08-S08-06` | ui | Добавить в Electron-интерфейс (`harness-app/`) вертикальную шкалу чекпоинтов (`checkpoint rail`) на краю ленты чата с цветовыми точками статусов (правки/read-only/активный/откачен) и read-only предпросмотром прошлого шага с затемнением последующих сообщений (строго UX-идея без заимствования кода). | low | BUSL-1.1 / Empryo-1.0 (UX-only) |
| `H08-S08-07` | loop | Усилить защиту от зацикливания в `loop.py`: рядом с точным совпадением вызовов добавить `near-duplicate` детектор со снятием только волатильных ключей трассировки (`request_id`, `trace_id`, `nonce`, `timestamp`), работающий строго в режиме `WARN-only` без принудительной остановки, плюс счётчик шагов без `productive`-прогресса. | low | MIT |
| `H08-S08-08` | safety | Уточнить `safety.py` и реестр MCP-инструментов: классифицировать уровень риска MCP-вызовов строго на стороне хоста (не доверять самооценке `readOnlyHint` неизвестных/кастомных серверов), а при проверке путей отличать намеренно выбранную рабочую папку внутри `~/Documents` или `~/Desktop` от безусловных секретов (`.env`, `.ssh`, `id_rsa`, `Keychains`, `.netrc`). | low | MIT |
| `H08-S08-09` | cron | Уточнить политику `catch_up` в `sqwidix cron`: разрешать догон только последнего пропущенного окна в пределах ограниченного временного окна после пробуждения/старта, но явно блокировать догон при импорте, синхронизации или переключении профиля. | low | MIT |
| `H08-S08-11` | protocol | Внедрить протокольные гарантии против «тихих подмен» в `run`/`acp`/`web`: при любой подмене модели явно возвращать `requested_model` + `model_fallback`, а при прерывании хода возвращать статус рабочей папки (`kept`/`checkpoint`/`lost`) и флаг `effects_may_repeat` для безопасного resume. | low | Apache-2.0 |
| `H08-S08-12` | providers | Добавить при сохранении нового API-ключа или маршрута опциональную минимальную 1-шаговую проверку валидности с rate-limit (и отключением для офлайн-конфигов), а кастомные заголовки шлюзов (`headers`) удерживать в прокси-слое хоста, не передавая их в среду подпроцесса агента. | low | Apache-2.0 |

### Слот S09 (8)

| id | область | изменение | риск | лицензия |
|---|---|---|---|---|
| `H08-S09-01` | recovery | Внедрить интент-трекинг инструментов (`file_evidence` и статус выполнения в журнале) с детерминированным Crash Recovery: при переоткрытии прерванной сессии запрещать слепой авто-реплей (инжектируя явный маркер `unknown_outcome`), а для прерванного `edit` поддерживать безопасное версионное слияние с проверкой `st_dev`/`st_ino`. | medium | MIT |
| `H08-S09-02` | sandbox | Добавить в Linux `bwrap`-контур опциональный режим `privateLoopback` с `seccomp`-фильтром (только `AF_INET`/`AF_INET6`, блокировка `AF_UNIX` сокетов хоста и `io_uring_setup`), маскирование приватных файлов кредов через `--ro-bind /dev/null` и авто-проброс целевого каталога `/etc/resolv.conf` read-only при приватном `/run` tmpfs. | medium | MIT |
| `H08-S09-03` | sandbox | Включить read-only монтирование `git-common-dir` (`.git`, с разрешением worktree и подкаталогов) поверх рабочей папки в `bwrap`-песочнице для задач без прав на Git-запись, а также рассмотреть опциональный CoW-режим `bwrap --overlay` с обязательным показом всех удалений (`D`) и замен каталогов (`R`) до записи на диск. | medium | MIT |
| `H08-S09-04` | approvals | Усилить разбор shell-команд в `safety.py`/политиках на базе `tree-sitter-bash`: рекурсивно извлекать команды из `pipeline`, `$(...)` и вложенных `sh -c`/`bash -c`/`env`/`xargs`, проверять иерархические ключи `run::<cmd>::<arg>` (Exact/Glob/`re:`) → `run::<cmd>` → `run`, агрегировать составные цепочки по `.max()` (`allow < ask < deny`) и падать fail-closed при ошибке парсинга. | medium | Apache-2.0 |
| `H08-S09-05` | providers | Добавить буферизацию события `start` до получения первого реального фрагмента ответа для бесшовного failover между провайдерами/ключами, типизированные кулдауны (`auth` на провайдер 6 ч, `daily_cap` до `00:00 UTC`, `rate_limit` 60 с) и zero-cost проверки доступности эндпоинтов в `sqwidix doctor`. | low | MIT |
| `H08-S09-06` | tools | Добавить диагностику оборванного JSON аргументов инструмента (ремонт незакрытых скобок/кавычек в копии для точного хинта модели), чтение сырых выводов из архива после компакции (`archive_read`) и автоматический non-streaming retry при пустом оборванном SSE-ответе. | low | MIT / Proprietary (UX-only) |
| `H08-S09-07` | cron | Уточнить в `sqwidix cron` контракт кодов возврата preflight `check`-скрипта (`0` = запуск, `1` = тихий пропуск тика без пробуждения модели и без расхода шагов/секунд A20, `2+`/таймаут = алерт) и добавить короткий retry при `ETXTBSY` на запуске свежезаписанных скриптов. | low | Apache-2.0 |
| `H08-S09-08` | security | Ввести настраиваемые лимиты памяти и CPU-времени (`RLIMIT_AS`/`RLIMIT_CPU`) для дочерних локальных MCP-серверов (UX-идея из FuXi) и изолированную сессионную карту подстановки секретов (паттерн `SecretManager`), чтобы модель оперировала плейсхолдерами без доступа к сырым значениям. | medium | Apache-2.0 / Proprietary (UX-only) |

### Слот S10 (13)

| id | область | изменение | риск | лицензия |
|---|---|---|---|---|
| `H08-S10-01` | safety | Привязывать постоянные гранты в `safety.py` строго к точной нормализованной команде с аргументами, ввести `neverBlanket` для необратимых команд (вкл. GNU-флаги `--recursive --force`) и автоматический именованный `git stash` перед опасной операцией. | low | Apache-2.0 |
| `H08-S10-02` | acceptance | Добавить одноразовый `completion-gate` перед `finish` для задач без формального WORK-чеклиста: сверять утверждения модели («исправил», «тесты прошли») с реальными успешными edit/test вызовами в сессии и при отсутствии доказательств возвращать шаг. | low | Apache-2.0 |
| `H08-S10-03` | plugins | Добавить пре-инсталляционный сканер безопасности внешних скиллов/плагинов (prompt injection, hidden unicode, утечка секретов, деструктивный shell) до записи на диск и fail-closed редaкцию env хуков (безопасный placeholder при сбое парсинга). | low | Apache-2.0 |
| `H08-S10-04` | memory | Добавить двустороннее Markdown-зеркало памяти (`MEMORY.md` export и аддитивный import без затирания ручных правил) поверх локального хранилища с SQLite FTS5 поиском. | low | Apache-2.0 |
| `H08-S10-05` | safety | Применить единую каноническую проверку путей (`realpath` и ближайшего существующего родителя) к операциям чтения и поиска заметок памяти (защита от symlink-escape) и разделять оболочечный доступ на read-only `inspect` (без редиректов/цепочек) и `mutate`. | low | MIT |
| `H08-S10-06` | cron | Добавить в `sqwidix cron` lease-fencing с `executionId`-токеном (`claim-lost` при устаревшем токене), явный recovery-проход при старте (задача в `running` переводится в `recovered` без фиктивного успеха) и запрет тихого запуска paused-задач без явного `resume`. | medium | MIT |
| `H08-S10-07` | memory | Разделить запись памяти на фиксацию кандидата во время хода и ограниченный фоновый maintainer-проход по каталогу + команду валидации (`memory validate` на сиротские заметки и целостность), а из проектных файлов инструкций по умолчанию загружать первый найденный. | medium | MIT |
| `H08-S10-08` | loop | Расширить детектор зацикливания в `loop.py` проверкой циклов периода `1..10` (≥3 повтора) и churn-паттернов (≥4 повтора mutating-тула в окне 16 вызовов) с удалением display-полей вроде `description` до сравнения сигнатур. | low | MIT |
| `H08-S10-09` | cron | Внедрить жёсткий отказ исходящих операций (`git push`, write-команды `gh` включая `gh api`, `publish` пакетов — вкл. обёртки `env`/`git -C`/`sh -c`) для unattended-запусков `sqwidix cron` с изоляцией результата в локальную ветку и фиксацией `realpath`/`XDG_*`. | medium | MIT |
| `H08-S10-10` | checkpoints | Снимать CoW-снапшоты рабочего дерева через временный приватный `GIT_INDEX_FILE` (не затрагивая `.git/index` и staged-правки пользователя) с сохранением краткого `<dead-end-note>` при откате тупиковой гипотезы. | medium | MIT |
| `H08-S10-11` | subagents | Ввести трёх-осевую таксономию живости воркеров (`session` × `activity` × `resumability` с честным `unknown`/`not_verified`), precondition-проверку перед принудительным stop (`checked-seat-stop`) и прогресс-уведомления в долгих `wait_children`/ACP вызовах. | low | Apache-2.0 |
| `H08-S10-12` | plugins | Перевести SHA-256 инвентаризацию `sqwidix plugins` на канонический `package-digest` (`<JSON.stringify(path)>\t<sha256>\n` в UTF-16 порядке), добавить self-check симлинков в worktree `plan_run` и `Origin`/`Host` защиту `sqwidix web`. | low | Apache-2.0 |
| `H08-S10-15` | plugins | Хранить гранты доверия плагинам вне хешируемой папки плагина (сброс при смене версии, чтобы доверие не ломало `canonical_tree_hash`) и вести аудит в формате `argv` + `sha256(stdout/stderr)` без сохранения токенов и пользовательских текстов. | medium | MIT |

## Отложено в 0.1.4.2 (12)

| id | область | изменение | риск | лицензия | заметка |
|---|---|---|---|---|---|
| `H08-S03-06` | checkpoints | Consolidate `simple`/`advanced` snapshot storage into a single shared bare-ish shadow git store (`objects/` deduplicated across projects and worktrees via isolated `GIT_DIR`/`GIT_WORK_TREE`/`GIT_INDEX_FILE` with sanitized inherited `GIT_*` env vars) plus automatic orphan ref pruning. | medium | MIT | виджет: отложить |
| `H08-S04-08` | context/ux | Clean-room UX adoption: add a deterministic Zero-Step Preflight (<150ms, 0 LLM steps per A20) to detect project toolchain/check commands before turn 1, plus optional non-mutating broken keyboard-layout recovery (`EN <-> RU`) as a side hint while preserving verbatim user prompts, without copying any AGPL-3.0 code. | low | AGPL-3.0 | виджет: отложить |
| `H08-S04-09` | ui/worker | Clean-room UX adoption: extend Sqwidix summary cards with `sandbox='allow-scripts'` (no `allow-same-origin`) human-gesture-verified action buttons and add an optional `Sprint` Worker pacing mode (`seconds` countdown with `[time: elapsed, left]` step annotation per A20), without copying any AGPL-3.0 code. | medium | AGPL-3.0 | виджет: «в версию 0141.1» (единый deferred-бакет 0.1.4.2) |
| `H08-S04-10` | security/tools | Clean-room UX adoption: add optional destination-bound provider secret masking using ephemeral per-runtime HMAC-SHA256 tags restored locally before tool execution (with mandatory human approval for sensitive actions) and adapt edit tool hints/schemas to the active model family, without copying any AGPL-3.0 code. | medium | AGPL-3.0 | виджет: отложить |
| `H08-S05-05` | tools/edit | Добавить опциональный hashline-режим в `edit` (якоря по короткому хэшу содержимого строк с отказом при несовпадении хэша) для снижения промахов `search/replace` и лишних повторов. | medium | MIT | виджет: отложить |
| `H08-S05-07` | hooks/loop | Внедрить облегчённый TTSR (Time-Traveling Stream Rules) на детерминированных regex/AST-условиях: при нарушении правила в потоке ответа прерывать шаг, инжектировать правило-напоминание и повторять генерацию. | medium | MIT | виджет: отложить |
| `H08-S06-02` | ui/keymap | Добавить в `sqwidix chat` и `sqwidix doctor` детектор конфликтов горячих клавиш `/keys` (сверка биндингов с системными хоткеями ОС и настройками терминала, кэшированный снимок и однократное уведомление с дебаунсом по сигнатуре набора конфликтов). | low | MIT | виджет: «в 1402» (deferred-бакет 0.1.4.2) |
| `H08-S07-08` | loop | Добавить в `loop.py`/`plan_run` учёт стагнации по SHA-256 отпечатку открытых дефектов `AcceptanceBoard` (`reviewFingerprint` + `stagnantCycles` в рамках лимита циклов A20), а в `sqwidix plugins` — опциональную Ed25519-подпись пакетов и неизменяемый потолок `capabilities`. | medium | MIT | виджет: отложить |
| `H08-S07-09` | cron | Добавить идемпотентный учёт шага по `turn_id` при ретраях, режим `focus_wait` в `sqwidix cron` (пропуск тика без расхода шагов и секунд A20 при отсутствии новых сигналов/изменений), а также безопасные L1-пресеты (`report_only`, `draft_only`, `watch_only`) и `public_safe_text` фильтр чекпоинтов. | medium | Apache-2.0 | виджет: отложить |
| `H08-S08-10` | sandbox | Добавить в `LocalPort` / `tools.py` для Linux-запуска сетево-изолированных подпроцессов опциональный чистый stdlib BPF `seccomp`-фильтр (`no_network`: разрешение только `AF_UNIX`, запрет `AF_INET`/`AF_INET6`/`io_uring`/`ptrace`/`process_vm_readv`/`pidfd_getfd`, самопроверка `--check` и fail-closed код `126`). | medium | Apache-2.0 | виджет: владелец уточнял версию deferred; единый deferred-бакет 0.1.4.2 |
| `H08-S10-13` | sandbox | Усилить запуск проверочных команд в копиях/worktree fail-closed раннером по модели `exec_sandbox`: `unshare`+`Landlock` / `sandbox-exec`, проверка `O_NOFOLLOW` + `(st_dev, st_ino)` корней, запрет `st_nlink > 1` (hardlink-побеги) и отказ `SandboxUnavailable` при отсутствии изоляции. | high | MIT | виджет: отложить |
| `H08-S10-14` | acceptance | Добавить безмодельную структурную проверку цитат-доказательств (`EvidenceSpan`: `path:start-end` + `quote` в окне ±3 строки), 4-паттерновый детектор стагнации, `watchdog` бюджета времени A20 от исходного `created_at` (без сброса на паузе) и ровно-1 ретрай при `unknown_timeout`/`unknown_no_handle` по `idempotency_key`. | medium | MIT | виджет: отложить |

## Правила серии

- A20: бюджет — только время (`seconds`) и шаги (`steps`/`cycles`); токены не лимит.
- Код — только MIT/Apache-2.0/BSD; AGPL/FSL/GPL и Proprietary — только UX-идеи, без копирования кода.
- Ключи — в файлах 0600 вне git; секреты не логировать.
- Полные сьюты — только на `amazon-kokoleka`/GitHub Actions; числа — из машинных источников.
- Реализация — фазами/зонами в отдельных worktree/branch от вершины `v0.1.4.0-work`; merge последовательно; гейт версии — как у предыдущих версий серии; публикация — отдельное решение владельца.
