# 0.1.4.1 — план версии (ядро: безопасность, права, плагины/хуки, cron и надёжность движка)

Первая собирающая версия после повторного аудита 50 харнессов (`docs/sqwidix-v0.1.4.0.8/`), очищенная от дублей, уже реализованного кода, C-зависимостей и UI-перегрузки по [REVIEW-97.md](./REVIEW-97.md).
Машинный источник: [decisions.json](./decisions.json). Всего пунктов: **50**.

## Слияния внутри версии

- `H08-S02-02 + H08-S10-12 + H08-S10-15` → **plugin-integrity**: единый canonical package-digest, хранение грантов вне хеша, audit argv+sha256 (Origin/Host уже в web_auth.py)
- `H08-S06-12 + H08-S10-08` → **repeat-guard**: единый RepeatGuard в loop.py с периодами 1..10 и сбросом по мутации дерева
- `H08-S03-01 + H08-S03-02 + H08-S06-06` → **prefix-cache-compaction**: ClosedWindow выполняется строго внутри polling-окна компакции при стабильном PromptPrefixPin

## Безопасность, права, JEV и сеть (20)

| id | область | изменение | риск | лицензия | примечание |
|---|---|---|---|---|---|
| `H08-S01-03` | sandbox | Добавить команду самопроверки границ изоляции (`sandbox --verify` / `doctor --verify-sandbox`): реальная проверка записи в workdir, отказа записи вне workdir и статуса PID/network namespace до старта задачи с политикой fail-closed. | medium | Apache-2.0 | — |
| `H08-S01-04` | trust | Добавить фазу discovery перед `sqwidix trust allow`: до подтверждения папки выводить сводку найденных локальных hooks, MCP-серверов, кастомных команд и опасных переопределений настроек. | low | Apache-2.0 | — |
| `H08-S01-06` | approvals | Привязать вердикты JEV к снимку ревизии прав, настроек и окружения (`ScoreAuthorization`) с авто-инвалидацией при их смене, и ввести маркер `prompt-user` правил политики, который не обходится авто-режимами. | medium | Apache-2.0 | — |
| `H08-S01-09` | permissions | Ввести список `explicitActions` в `permissions.py` / `safety.py`: широкие wildcard-разрешения (`allow: *`) никогда не открывают критические действия (публикация, `git push`, удаление вне workdir) без явного правила. | low | MIT | — |
| `H08-S02-01` | security | Добавить композитные детерминированные policy rails (fetch-to-exec, raw-disk-op, catastrophic-delete) и EnsembleSecurityAnalyzer (max-severity с fail-closed HIGH при исключении анализатора и опцией propagate_unknown) перед JEV-проверкой в safety.py/jev.py | medium | MIT | — |
| `H08-S02-03` | subagents | В children.py дополнить пересечение прав строгим наследованием MCP-конфига родителя (inherit_mcp_config: собственные объявления MCP-серверов дочернего агента отбрасываются, а не мержатся) и preflight-проверкой подмножества инструментов до спавна | low | MIT | — |
| `H08-S02-09` | sandbox | Ввести правило локального скоупинга политики сети: проектный конфиг не может ослабить глобальный режим network=deny или расширить allowed_hosts сверх глобально доверенного списка (по аналогии с SandboxConfig.scope) | low | MIT | — |
| `H08-S03-05` | sandbox | Report explicit sandbox enforcement completeness (`full` vs `partial`) in `sqwidix doctor`, `execution-policy`, and session events so callers requiring strict isolation fail closed when running on partial backends. | medium | MIT | — |
| `H08-S03-08` | jev/policy | Harden JEV classifier prompts with XML delimiters and comment/obfuscation normalization before `policy.toml` matching and JEV inspection to prevent prompt-injection or backslash/quote-splitting bypasses. | low | MIT | — |
| `H08-S03-09` | permissions | Enforce a `ProtectedController` floor requiring explicit confirmation (`ask`/`danger`, never bypassed by saved `always`) before writes to `.harness/**`, `policy.toml`, `plugins.toml`, `approvals.json`, and `AGENTS.md`. | low | Apache-2.0 | — |
| `H08-S04-12` | security/network | Harden `network_gate.py` / `web_fetch` against SSRF and exfiltration by unwrapping non-canonical IPv4/IPv6 literals (hex/octal/decimal/`::ffff:`), pinning resolved DNS IPs, enforcing per-origin approvals, and flagging high-entropy or oversized query strings. | low | Apache-2.0 | ::ffff: уже в network_gate.py; добрать hex/octal IPv4, IP pinning и high-entropy query |
| `H08-S04-14` | security/policy | Adopt a closed-world secret-dump hold (`_shell_secret_dumps.py` + `GitHold` pattern) in `policy.toml`/JEV to intercept reads or prints of `.env`, `.netrc`, `.git-credentials`, git configs, and harness logs before execution. | low | Apache-2.0 | — |
| `H08-S05-01` | trust | Добавить в `sqwidix trust` варианты глубины доверия (`Trust` / `Trust parent folder` / `Trust (session only)`) и явные CLI-флаги `--approve`/`--no-approve` для предсказуемых автоматических прогонов. | low | MIT | — |
| `H08-S05-02` | security/ui | Экранировать ANSI-последовательности, управляющие и невидимые bidi-символы (`\x1b`, `\r`, `\u202e`) через санитайзер перед печатью локальных путей и команд MCP/хуков/плагинов в терминальных промптах `sqwidix trust` и `sqwidix plugins`. | low | Apache-2.0 | — |
| `H08-S06-01` | safety | Добавить перед JEV/подтверждением двухступенчатый детерминированный `destructive_command_refusal` для критических действий: безусловный `Deny` для катастрофических целей (`/`, `$HOME`, каталоги ключей, блочные устройства) и режим `Reflect` с обязательным полем `justification`, блокирующий слепой повтор вызова без явного обоснования. | low | MIT | — |
| `H08-S06-08` | sandbox/git-metadata | Закрыть на запись метаданные Git внутри рабочего дерева (`config`, `config.worktree`, `commondir`, `hooks/` с поддержкой `.git`-файла worktree и проверкой на посторонние hardlink) в `safety.py` и песочнице, оставляя `objects/`, `refs/` и `index` доступными для штатной работы с ветками и коммитами. | medium | MIT | — |
| `H08-S08-08` | safety | Уточнить `safety.py` и реестр MCP-инструментов: классифицировать уровень риска MCP-вызовов строго на стороне хоста (не доверять самооценке `readOnlyHint` неизвестных/кастомных серверов), а при проверке путей отличать намеренно выбранную рабочую папку внутри `~/Documents` или `~/Desktop` от безусловных секретов (`.env`, `.ssh`, `id_rsa`, `Keychains`, `.netrc`). | low | MIT | — |
| `H08-S09-08` | security | Ввести настраиваемые лимиты памяти и CPU-времени (`RLIMIT_AS`/`RLIMIT_CPU`) для дочерних локальных MCP-серверов (UX-идея из FuXi) и изолированную сессионную карту подстановки секретов (паттерн `SecretManager`), чтобы модель оперировала плейсхолдерами без доступа к сырым значениям. | medium | Apache-2.0 / Proprietary (UX-only) | — |
| `H08-S10-01` | safety | Привязывать постоянные гранты в `safety.py` строго к точной нормализованной команде с аргументами, ввести `neverBlanket` для необратимых команд (вкл. GNU-флаги `--recursive --force`) и автоматический именованный `git stash` перед опасной операцией. | low | Apache-2.0 | урезать: привязка гранта к команде + neverBlanket, БЕЗ авто-git-stash |
| `H08-S10-05` | safety | Применить единую каноническую проверку путей (`realpath` и ближайшего существующего родителя) к операциям чтения и поиска заметок памяти (защита от symlink-escape) и разделять оболочечный доступ на read-only `inspect` (без редиректов/цепочек) и `mutate`. | low | MIT | — |

## Плагины и хуки (11)

| id | область | изменение | риск | лицензия | примечание |
|---|---|---|---|---|---|
| `H08-S01-01` | hooks | Добавить стабильные content-addressed ключи хуков `v1:<Event>:<matcher>:<hash16>` и подкоманды диагностики/управления `hooks doctor` и `hooks disable --broken` для быстрого отключения битых хуков без правки конфига вручную. | low | Apache-2.0 | — |
| `H08-S01-05` | plugins | Внедрить update-diff consent при обновлении расширений в `sqwidix plugins`: повторно запрашивать согласие пользователя только если между версиями изменились capabilities, hooks, MCP или исполняемые скрипты. | low | Apache-2.0 | — |
| `H08-S02-02` | plugins | Привязать выданные секреты и capability-допуски плагина к точной ревизии/SHA-256 (secret_grant_revision) со сбросом согласия при обновлении и добавить throwaway preflight-проверку источника плагина во временном каталоге с закреплением полного 40-char git SHA до установки | low | MIT | слить с package-digest (H08-S10-12) и внешним стором грантов (H08-S10-15) |
| `H08-S02-06` | hooks | Добавить в hooks.py наблюдатель длительности фоновых хуков (HookRuntimeObserver с цензурированным наблюдением exited=false при превышении окна ожидания в секундах), чтобы sqwidix doctor и журнал показывали зависшие async-хуки до их перевода в blocking | low | Apache-2.0 | — |
| `H08-S03-07` | plugins/security | Add opt-in static AST inspection (`sqwidix plugins inspect --deep`) for Python skill/plugin scripts flagging dynamic imports (`__import__`, `importlib`) and computed attribute access (`getattr`, `__dict__[...]`) as diagnostic hints. | low | MIT | — |
| `H08-S04-03` | hooks | Clean-room UX adoption: extend Sqwidix `VALID_HOOK_EVENTS` with `Interrupt` (on user cancellation) and `PermissionResult` (observing granted/denied/cancelled approval outcomes) for complete audit and notification hooks, without copying any FSL-1.1-MIT code. | low | FSL-1.1-MIT | — |
| `H08-S06-11` | hooks/security | Снимковать пользовательские скрипты хуков/валидаторов при старте сессии в изолированную приватную копию (`<session>/guardrails/`), чтобы агент не мог подменить или отключить скрипт проверки посреди активной сессии. | low | Apache-2.0 | — |
| `H08-S07-04` | plugins | Закрепить argv-only запуск команд плагинов без shell-интерполяции и добавить 5-секундную проверку перехода в активное состояние (аналог `agent_prompt_stalled` и отказа `agent_blocked`) при постановке задачи дочерним процессам/воркерам. | low | Apache-2.0 | — |
| `H08-S10-03` | plugins | Добавить пре-инсталляционный сканер безопасности внешних скиллов/плагинов (prompt injection, hidden unicode, утечка секретов, деструктивный shell) до записи на диск и fail-closed редaкцию env хуков (безопасный placeholder при сбое парсинга). | low | Apache-2.0 | — |
| `H08-S10-12` | plugins | Перевести SHA-256 инвентаризацию `sqwidix plugins` на канонический `package-digest` (`<JSON.stringify(path)>\t<sha256>\n` в UTF-16 порядке), добавить self-check симлинков в worktree `plan_run` и `Origin`/`Host` защиту `sqwidix web`. | low | Apache-2.0 | Origin/Host уже в web_auth.py; взять только package-digest + worktree symlink check (слить с H08-S02-02) |
| `H08-S10-15` | plugins | Хранить гранты доверия плагинам вне хешируемой папки плагина (сброс при смене версии, чтобы доверие не ломало `canonical_tree_hash`) и вести аудит в формате `argv` + `sha256(stdout/stderr)` без сохранения токенов и пользовательских текстов. | medium | MIT | слить с H08-S02-02 + H08-S10-12 |

## Локальный планировщик cron (4)

| id | область | изменение | риск | лицензия | примечание |
|---|---|---|---|---|---|
| `H08-S08-09` | cron | Уточнить политику `catch_up` в `sqwidix cron`: разрешать догон только последнего пропущенного окна в пределах ограниченного временного окна после пробуждения/старта, но явно блокировать догон при импорте, синхронизации или переключении профиля. | low | MIT | — |
| `H08-S09-07` | cron | Уточнить в `sqwidix cron` контракт кодов возврата preflight `check`-скрипта (`0` = запуск, `1` = тихий пропуск тика без пробуждения модели и без расхода шагов/секунд A20, `2+`/таймаут = алерт) и добавить короткий retry при `ETXTBSY` на запуске свежезаписанных скриптов. | low | Apache-2.0 | — |
| `H08-S10-06` | cron | Добавить в `sqwidix cron` lease-fencing с `executionId`-токеном (`claim-lost` при устаревшем токене), явный recovery-проход при старте (задача в `running` переводится в `recovered` без фиктивного успеха) и запрет тихого запуска paused-задач без явного `resume`. | medium | MIT | — |
| `H08-S10-09` | cron | Внедрить жёсткий отказ исходящих операций (`git push`, write-команды `gh` включая `gh api`, `publish` пакетов — вкл. обёртки `env`/`git -C`/`sh -c`) для unattended-запусков `sqwidix cron` с изоляцией результата в локальную ветку и фиксацией `realpath`/`XDG_*`. | medium | MIT | — |

## Ядро цикла, кэш, протокол и crash-recovery (15)

| id | область | изменение | риск | лицензия | примечание |
|---|---|---|---|---|---|
| `H08-S02-04` | reliability | В lock/lease-механизмах handoff.py и cron_store.py сохранять не только PID, но и время старта процесса из /proc/<pid>/stat (owner_started_at) для защиты от гонки повторного использования PID при захвате осиротевшего lock/lease | low | MIT | — |
| `H08-S03-01` | context | Add a configurable `polling` step interval to Sqwidix observation micro-compaction so old tool outputs are elided in batches every N steps instead of mutating history prefix on every turn, preserving provider prompt caching without adding token budgets (A20). | low | MIT | — |
| `H08-S03-02` | context | Add a ClosedWindow history pass before compaction/model calls that collapses earlier `read` observations for the same file path into a compact marker when a newer `read` of that file exists in the active context. | low | MIT | запускать строго внутри polling-окна H08-S03-01 ради сохранности KV-кэша |
| `H08-S05-08` | protocol/session | Добавить защиту `stdout` (`takeOverStdout` → `stderr`) в протокольных режимах `run --json` / `acp` и append-only `context_edit` записи в журнале сессии для коррекции проекции модели без переписывания сырой истории. | low | MIT | — |
| `H08-S05-10` | checkpoints | Усилить квитанции/снимки правок fail-closed проверкой (отказ редактировать симлинки, директории и бинарники сверх лимита, которые нельзя откатить побайтно) с хранением метаданных отката в `0600` вне рабочей копии и принципом `refuse, never downgrade` для OS-песочницы. | low | Apache-2.0 | — |
| `H08-S06-04` | tools/background | Добавить настраиваемый порог автоперевода долгого инструмента в фон (`auto_background_timeout_ms`, напр. 3000–10000 мс, 0 = выкл., единицы времени A20) с возвратом `task_id` и продолжением хода без отмены запущенной операции (кроме самого `wait_children`). | low | MIT | — |
| `H08-S06-05` | summary/receipts | Усилить `summary_cards.py` (`sqwidix sessions card`) строгим разграничением статусов действий (`blocked` до запуска / `denied_by_user` / `ran_failed` / `unknown` без exit-кода) исключительно по метаданным хоста, не доверяя строкам `BLOCKED:` из текста ответа MCP или субагента. | low | MIT | — |
| `H08-S06-06` | cache/prefix | Ввести трекер замороженного префикса промпта (`PromptPrefixPin`): разделять легитимные переходы (`change:model`, `change:mode`, `change:goal`, `reset:compaction`) и незадекларированный `drift:<component>` с сохранением старого пина при дрифте и запретом пересборки системного промпта с диска внутри tool-цикла. | low | MIT | — |
| `H08-S06-10` | goal/circuit-breaker | Добавить в автономный `goal`-режим предохранитель `no_progress_circuit_breaker`: при серии ходов без фактического изменения файлов (`committed_file_change`, игнорируя пустые no-op правки) или при пустых ответах применять нарастающий backoff по секундам/шагам A20 и чисто останавливать цикл вместо холостого сжигания шагов. | low | Apache-2.0 | — |
| `H08-S06-12` | loop/repeat-guard | Усилить защиту от зацикливания в `loop.py` по схеме `RepeatGuard`: учитывать хэши как показанного модели текста, так и сырого ответа инструмента (`shown`/`returned`) по неупорядоченным параллельным раундам, сбрасывать серию только при реальной мутации дерева (`note_tree_moved`) и останавливать ход по порогу `max_identical_rounds` (A20, шаги). | low | Apache-2.0 | слить с периодами 1..10 и churn-окном из H08-S10-08 |
| `H08-S07-03` | checkpoints | Принудительно передавать `-c core.fsmonitor=false -c core.quotePath=false` во все внутренние git-вызовы снятия снапшотов/worktree, чтобы `.git/config` недоверенного репозитория не мог запустить внешние команды. | low | MIT | — |
| `H08-S08-11` | protocol | Внедрить протокольные гарантии против «тихих подмен» в `run`/`acp`/`web`: при любой подмене модели явно возвращать `requested_model` + `model_fallback`, а при прерывании хода возвращать статус рабочей папки (`kept`/`checkpoint`/`lost`) и флаг `effects_may_repeat` для безопасного resume. | low | Apache-2.0 | — |
| `H08-S09-01` | recovery | Внедрить интент-трекинг инструментов (`file_evidence` и статус выполнения в журнале) с детерминированным Crash Recovery: при переоткрытии прерванной сессии запрещать слепой авто-реплей (инжектируя явный маркер `unknown_outcome`), а для прерванного `edit` поддерживать безопасное версионное слияние с проверкой `st_dev`/`st_ino`. | medium | MIT | — |
| `H08-S10-08` | loop | Расширить детектор зацикливания в `loop.py` проверкой циклов периода `1..10` (≥3 повтора) и churn-паттернов (≥4 повтора mutating-тула в окне 16 вызовов) с удалением display-полей вроде `description` до сравнения сигнатур. | low | MIT | слить с H08-S06-12 |
| `H08-S10-11` | subagents | Ввести трёх-осевую таксономию живости воркеров (`session` × `activity` × `resumability` с честным `unknown`/`not_verified`), precondition-проверку перед принудительным stop (`checked-seat-stop`) и прогресс-уведомления в долгих `wait_children`/ACP вызовах. | low | Apache-2.0 | — |

## Отсеяно при ревью из сырого списка (16)

- **Уже есть в коде (`keep` = 2):** `H08-S03-03` (`start_new_session` + `killpg`), `H08-S05-03` (`_no_progress` в `loop.py`).
- **Отклонено (`rejected` = 14):** `H08-S01-02`, `H08-S03-04`, `H08-S04-01`, `H08-S04-02`, `H08-S04-05`, `H08-S04-13`, `H08-S06-03`, `H08-S06-07`, `H08-S06-09`, `H08-S07-01`, `H08-S08-01`, `H08-S08-07`, `H08-S09-04`, `H08-S10-07`. Подробности — в [REVIEW-97.md](./REVIEW-97.md).

## Правила серии

- A20: бюджеты — только время (`seconds`) и шаги (`steps`/`cycles`), токен-лимитов нет.
- Лицензии: код только из MIT/Apache-2.0/BSD; все `UX-only` пункты (AGPL/FSL/BUSL/Proprietary) пишутся чистой комнатой с нуля.
- Ядро `harness/pyproject.toml` сохраняет `dependencies = []`.
- Десктопный стек: Electron-only (`harness-app/`); матрица 8/8 (`scripts/run-bench-matrix.sh --print-plan`); Draft Release Electron-only (8 вложений).
- Перед тегом: `PHASES.md`, волны до 3 параллельных субагентов в `impl/<версия>-<зона>`, последовательный merge, локальный + CI-гейт (`acceptance.yml` 5/5 + `nightly.yml`), `ACCEPTANCE-EVIDENCE.md` + `USER-GUIDE.md` + `WORK.md`, независимая проверка Draft Release; публикация — отдельно.
