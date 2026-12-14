# Sqwidix v0.1.4.3 — руководство пользователя

Версия `0.1.4.3` (внутренняя `0.1.14`) завершает серию `0.1.4.1`–`0.1.4.3` добавлением 19 продвинутых контуров: глубокой Linux-изоляции, усиленной `AcceptanceBoard`, общего shadow git, MCP Ledger, многовкладочных защит и opt-in памяти (`S136-08` не включён). Ядро сохраняет `dependencies = []` и правило A20 (только время и шаги).

## 1. Глубокая Linux-песочница

- **Systemd user scope:** проверочные и сборочные команды на Linux могут запускаться в transient user scope (`KillMode=control-group`, `CollectMode=inactive-or-failed`) для гарантированной остановки всех потомков.
- **BPF `seccomp` (`seccomp_bpf.py`):** чистый stdlib-фильтр `no_network` (разрешает `AF_UNIX`, блокирует `AF_INET`/`AF_INET6`/`io_uring`/`ptrace`/`process_vm_readv`/`pidfd_getfd`), самопроверка `--check` и fail-closed код выхода `126`.
- **`bwrap` `privateLoopback` и CoW overlay:** изоляция сокетов хоста, маскирование файлов кредов через `--ro-bind /dev/null`, проброс цели `/etc/resolv.conf` при приватном `/run` tmpfs, read-only `git-common-dir` и CoW `--overlay` с обязательным предпросмотром удалений (`D`) и замен (`R`).
- **Fail-closed `exec_sandbox`:** `unshare` + Landlock / `sandbox-exec`, проверка корня через `O_NOFOLLOW` и `(st_dev, st_ino)`, отказ на hardlink-побегах (`st_nlink > 1`) и строгий `SandboxUnavailable` без молчаливого даунгрейда.

## 2. `AcceptanceBoard`, Shadow Git и MCP Ledger

- **`AcceptanceBoard`:** структурированные `evidenceRefs` (проверка SHA-256/коммитов/квитанций), цитаты `EvidenceSpan` (±3 строки), пост-ревью `review-impact`, 4-паттерновый детектор стагнации, `Watchdog` бюджета времени A20 от исходного `created_at` (без сброса на паузе) и ровно-1 ретрай по `idempotency_key`.
- **Плагины и MCP Ledger:** опциональная Ed25519-подпись пакетов и неизменяемый потолок `CapabilityCeiling`; `McpLedger` с маркер-блоками защищает пользовательские MCP-серверы от перезаписи плагинами, аккуратно чистит только свои записи при удалении и сверяет хеши на старте.
- **Shared Shadow Git:** `ShadowGitStore` объединяет `simple`/`advanced` снимки в общее хранилище с дедупликацией `objects/`, зачисткой `GIT_*` из окружения и автоматическим pruning осиротевших refs.

## 3. Многовкладочный UI, cron extras, память и UX

- **Многовкладочные защиты и `CheckpointRail`:** `advisory file claims` предупреждает о правке файла, занятого активным воркером в другой вкладке (`FileClaimBadge`), и жёстко блокирует мутирующие Git-команды в том же каталоге на время чужого шага; вертикальный `CheckpointRail` в Electron UI показывает статусы шагов и даёт read-only предпросмотр прошлого шага с затемнением последующих сообщений.
- **Opt-in память (выключена по умолчанию):** `/memory inbox` принимает от агента только черновики `.patch` и `SKILL.md` (`propose`) для ручного `dry_run`/`approve`/`reject` человеком; `MemoryMirror` поддерживает двустороннее зеркало `MEMORY.md` с сохранением ручных блоков и SQLite FTS5 поиск.
- **Preflight, маскирование секретов, TTSR и `cron`:** Zero-Step Preflight (<150мс, 0 шагов LLM) и не-мутирующая подсказка раскладки `EN <-> RU`; эфемерные destination-bound HMAC-SHA256 теги секретов и адаптация edit-подсказок под семейство моделей; облегчённый TTSR (`ttsr.py`) на regex/AST; в `sqwidix cron` — идемпотентный `turn_id`, `focus_wait`, L1-пресеты (`report_only`/`draft_only`/`watch_only`) и фильтр `public_safe_text`.
