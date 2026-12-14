# Sqwidix v0.1.4.1 — руководство пользователя

Версия `0.1.4.1` (внутренняя `0.1.12`) усиливает ядро Sqwidix по 50 пунктам безопасности, прав, плагинов/хуков, локального `cron`, кэша промптов, протокола и аварийного восстановления — полностью на чистом Python stdlib (`dependencies = []`) и с соблюдением A20 (бюджеты только в шагах и секундах).

## 1. Безопасность, права, JEV и сеть

- **Привязка решений JEV к ревизии (`ScoreAuthorization`) и `prompt-user`:** вердикты JEV автоматически инвалидируются при изменении прав, настроек или окружения; правила политики с эффектом `prompt-user` и защищённый периметр `ProtectedController` (`.harness/**`, `policy.toml`, `plugins.toml`, `approvals.json`, `AGENTS.md`) не обходятся авто-режимами и сохранёнными `always`.
- **`explicitActions` и `neverBlanket`:** широкие wildcard-правила (`allow: *`) больше не открывают критические действия (`publish`, `git push`, удаление вне workdir); постоянные гранты привязаны к точной нормализованной команде, а необратимые команды (`rm -rf`, `--recursive --force`) не сохраняются как blanket-гранты.
- **Policy rails и нормализация обфускации:** детерминированные правила (`fetch-to-exec`, `raw-disk-op`, `catastrophic-delete`) и `EnsembleSecurityAnalyzer` (fail-closed HIGH) работают до JEV; перед проверкой снимаются комментарии, переносы строк и quote/backslash-обфускация; JEV-промпт изолирует недоверенные данные XML-разделителями.
- **Секреты, деструктивные команды и Git-метаданные:** `_shell_secret_dumps` блокирует чтение/вывод `.env`, `.netrc`, `.git-credentials`, git-конфигов и журналов; `destructive_command_refusal` даёт жёсткий `Deny` на катастрофические цели и `Reflect` с обязательным `justification` на опасные операции; запись в Git-метаданные (`config`, `hooks/`, worktree `gitdir`, чужие hardlink) закрыта при сохранении работы с `objects/`/`refs/`/`index`.
- **Песочница и сеть:** самопроверка границ записи и namespace (`verify_sandbox_boundaries`), явный статус полноты изоляции (`full`/`partial`/`none`), локальный скоупинг `network=deny` и `allowed_hosts`, SSRF-защита от hex/octal/decimal IPv4, DNS IP-pinning, per-origin approvals и детекция high-entropy/oversized query.
- **Доверие, санитизация и MCP:** `sqwidix trust` показывает сводку рисков (хуки, MCP, опасные настройки) до подтверждения, поддерживает области `folder`/`parent`/`session` и флаги `--approve`/`--no-approve`, очищает ANSI/control/bidi-символы. Дочерние агенты строго наследуют MCP-конфиг родителя (`inherit_mcp_config`); локальные MCP-серверы ограничены по `RLIMIT_AS`/`RLIMIT_CPU`; `SecretManager` подменяет секреты плейсхолдерами в контексте модели.

## 2. Плагины и хуки

- **Целостность плагинов (`plugin-integrity`):** канонический `package-digest` (UTF-16 сортировка), хранение грантов вне хешируемой папки (`.harness/plugin-grants.json`, `0600`) со сбросом при смене версии/дайджеста, throwaway git preflight с пином 40-символьного SHA, аудит `argv + sha256(stdout/stderr)`, проверка симлинков worktree.
- **Проверка и запуск плагинов:** update-diff consent (повторное согласие только при изменении capabilities/hooks/MCP/скриптов), `sqwidix plugins inspect --deep` (AST-подсказки динамических импортов), пре-инсталляционный сканер безопасности (prompt injection, hidden unicode, секреты, деструктивный shell), строго argv-only запуск и 5-секундный контроль перехода воркера в активное состояние.
- **Хуки:** стабильные ключи `v1:<Event>:<matcher>:<hash16>`, команды `sqwidix hooks doctor` и `sqwidix hooks disable --broken`, наблюдатель зависших фоновых хуков `HookRuntimeObserver`, новые события `Interrupt` и `PermissionResult`, а также приватный снимок скриптов хуков `<session>/guardrails/` на старте сессии.

## 3. Локальный `cron` и блокировки

- **Защита от PID-reuse:** `handoff.py` и `cron_store.py` сохраняют `owner_started_at` из `/proc/<pid>/stat`.
- **Надёжность `sqwidix cron`:** `catch_up` догоняет только последнее пропущенное окно в пределах лимита и блокируется при импорте/синхронизации/смене профиля; preflight `check` (`0` = запуск, `1` = тихий пропуск без расхода шагов/секунд A20, `2+`/таймаут = алерт + retry `ETXTBSY`); lease-fencing по `executionId` + startup recovery (`recovered`) + запрет тихого запуска `paused`; жёсткий отказ исходящих мутаций (`git push`, write `gh`, `publish`) с изоляцией в локальную ветку.

## 4. Цикл, кэш, протокол и восстановление

- **Кэш префикса и `RepeatGuard`:** `polling`-интервал микро-компакции, `ClosedWindow` строго внутри `polling`-окна, `PromptPrefixPin` (различает легитимные переходы и дрифт), единый `RepeatGuard` (хэши `shown`/`returned`, периоды `1..10`, churn-окно, сброс только по `note_tree_moved`), `no_progress_circuit_breaker` для автономного `goal`.
- **Протокол и Crash Recovery:** `takeOverStdout` в `run --json`/`acp`, append-only `context_edit`, fail-closed квитанции правок (`0600`, отказ на симлинках/директориях/крупных бинарниках), `-c core.fsmonitor=false -c core.quotePath=false`, хостовые статусы карточек `summary_cards.py`, явные `requested_model`/`model_fallback`/`workspace_status`/`effects_may_repeat`, Crash Recovery с `file_evidence` (`st_dev`/`st_ino`) и запретом слепого авто-реплея (`unknown_outcome`).
- **Инструменты и воркеры:** `auto_background_timeout_ms` для долгих вызовов (кроме `wait_children`), трёх-осевая таксономия живости воркеров (`session` × `activity` × `resumability`), `checked-seat-stop` и периодические прогресс-уведомления в `wait_children`/ACP.
