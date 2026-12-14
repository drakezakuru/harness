# 0.1.4.3 — план версии (глубокий Linux sandbox, AcceptanceBoard, многовкладочный UI и опциональная память)

Третья собирающая версия после `0.1.4.2`: тяжёлые контуры Linux-изоляции (`bwrap`/`seccomp`/`Landlock`/systemd), эволюция `AcceptanceBoard`, многовкладочный UI, shadow git, MCP Ledger и opt-in память.
Машинный источник: [decisions.json](./decisions.json). Всего пунктов: **19**.

## Тяжёлая Linux-песочница (bwrap/seccomp/Landlock/systemd) (5)

| id | область | изменение | риск | лицензия | примечание |
|---|---|---|---|---|---|
| `H08-S04-06` | sandbox/linux | On Linux hosts with a user systemd manager, optionally launch verification/build child commands inside a transient systemd user scope (`KillMode=control-group`, `CollectMode=inactive-or-failed`) to guarantee full descendant termination on stop or timeout. | low | MIT | — |
| `H08-S08-10` | sandbox | Добавить в `LocalPort` / `tools.py` для Linux-запуска сетево-изолированных подпроцессов опциональный чистый stdlib BPF `seccomp`-фильтр (`no_network`: разрешение только `AF_UNIX`, запрет `AF_INET`/`AF_INET6`/`io_uring`/`ptrace`/`process_vm_readv`/`pidfd_getfd`, самопроверка `--check` и fail-closed код `126`). | medium | Apache-2.0 | — |
| `H08-S09-02` | sandbox | Добавить в Linux `bwrap`-контур опциональный режим `privateLoopback` с `seccomp`-фильтром (только `AF_INET`/`AF_INET6`, блокировка `AF_UNIX` сокетов хоста и `io_uring_setup`), маскирование приватных файлов кредов через `--ro-bind /dev/null` и авто-проброс целевого каталога `/etc/resolv.conf` read-only при приватном `/run` tmpfs. | medium | MIT | — |
| `H08-S09-03` | sandbox | Включить read-only монтирование `git-common-dir` (`.git`, с разрешением worktree и подкаталогов) поверх рабочей папки в `bwrap`-песочнице для задач без прав на Git-запись, а также рассмотреть опциональный CoW-режим `bwrap --overlay` с обязательным показом всех удалений (`D`) и замен каталогов (`R`) до записи на диск. | medium | MIT | — |
| `H08-S10-13` | sandbox | Усилить запуск проверочных команд в копиях/worktree fail-closed раннером по модели `exec_sandbox`: `unshare`+`Landlock` / `sandbox-exec`, проверка `O_NOFOLLOW` + `(st_dev, st_ino)` корней, запрет `st_nlink > 1` (hardlink-побеги) и отказ `SandboxUnavailable` при отсутствии изоляции. | high | MIT | — |

## Эволюция AcceptanceBoard, shadow git и MCP Ledger (6)

| id | область | изменение | риск | лицензия | примечание |
|---|---|---|---|---|---|
| `H08-S03-06` | checkpoints | Consolidate `simple`/`advanced` snapshot storage into a single shared bare-ish shadow git store (`objects/` deduplicated across projects and worktrees via isolated `GIT_DIR`/`GIT_WORK_TREE`/`GIT_INDEX_FILE` with sanitized inherited `GIT_*` env vars) plus automatic orphan ref pruning. | medium | MIT | — |
| `H08-S07-05` | plugins | Внедрить MCP Ledger с маркер-блоками и приоритетом пользовательских записей (установка плагина не перезаписывает настроенный пользователем MCP-сервер с тем же именем, а удаление чистит только свои записи) плюс проверку хешей расширений при старте. | medium | MIT | — |
| `H08-S07-07` | acceptance | Расширить `AcceptanceBoard` опциональными структурированными ссылками `evidenceRefs` (`kind`: `file\|commit\|text\|check`, `ref`, SHA-256/commit `fingerprint`), которые ядро сверяет с реальными артефактами и отклоняет при устаревании или несовпадении. | medium | MIT | — |
| `H08-S07-08` | loop | Добавить в `loop.py`/`plan_run` учёт стагнации по SHA-256 отпечатку открытых дефектов `AcceptanceBoard` (`reviewFingerprint` + `stagnantCycles` в рамках лимита циклов A20), а в `sqwidix plugins` — опциональную Ed25519-подпись пакетов и неизменяемый потолок `capabilities`. | medium | MIT | — |
| `H08-S08-03` | review | Добавить в `AcceptanceBoard` проверку релевантности пост-ревью диффа (`review-impact`): если после одобрения ревьюера в репозитории появились правки, проверять дифф против файлов задачи и тестов и сбрасывать затронутые критерии в повторную проверку (сохраняя одобрение только для явно нерелевантных правок). | medium | Apache-2.0 | — |
| `H08-S10-14` | acceptance | Добавить безмодельную структурную проверку цитат-доказательств (`EvidenceSpan`: `path:start-end` + `quote` в окне ±3 строки), 4-паттерновый детектор стагнации, `watchdog` бюджета времени A20 от исходного `created_at` (без сброса на паузе) и ровно-1 ретрай при `unknown_timeout`/`unknown_no_handle` по `idempotency_key`. | medium | MIT | — |

## Многовкладочный UI, cron extras, память и UX-эксперименты (8)

| id | область | изменение | риск | лицензия | примечание |
|---|---|---|---|---|---|
| `H08-S01-10` | memory | Если когда-либо включать opt-in память между сессиями (off по умолчанию), оформлять кандидатов только через рецензируемый `/memory inbox` (`.patch` и черновики `SKILL.md` с dry-run) без прямой записи агентом. | medium | Apache-2.0 | — |
| `H08-S04-08` | context/ux | Clean-room UX adoption: add a deterministic Zero-Step Preflight (<150ms, 0 LLM steps per A20) to detect project toolchain/check commands before turn 1, plus optional non-mutating broken keyboard-layout recovery (`EN <-> RU`) as a side hint while preserving verbatim user prompts, without copying any AGPL-3.0 code. | low | AGPL-3.0 | — |
| `H08-S04-10` | security/tools | Clean-room UX adoption: add optional destination-bound provider secret masking using ephemeral per-runtime HMAC-SHA256 tags restored locally before tool execution (with mandatory human approval for sensitive actions) and adapt edit tool hints/schemas to the active model family, without copying any AGPL-3.0 code. | medium | AGPL-3.0 | — |
| `H08-S05-07` | hooks/loop | Внедрить облегчённый TTSR (Time-Traveling Stream Rules) на детерминированных regex/AST-условиях: при нарушении правила в потоке ответа прерывать шаг, инжектировать правило-напоминание и повторять генерацию. | medium | MIT | — |
| `H08-S07-09` | cron | Добавить идемпотентный учёт шага по `turn_id` при ретраях, режим `focus_wait` в `sqwidix cron` (пропуск тика без расхода шагов и секунд A20 при отсутствии новых сигналов/изменений), а также безопасные L1-пресеты (`report_only`, `draft_only`, `watch_only`) и `public_safe_text` фильтр чекпоинтов. | medium | Apache-2.0 | — |
| `H08-S08-05` | git | Добавить в многовкладочный UI и воркеры UX-механизм `advisory file claims` (мягкое предупреждение при попытке править файл, занятый активным воркером в другой вкладке, с автоснятием по завершению или таймауту) и жёсткую блокировку мутирующих Git-команд (`commit`, `stash`, `restore`, переключение ветки) в том же каталоге на время чужого активного шага (строго UX-идея без заимствования кода). | low | BUSL-1.1 / Empryo-1.0 (UX-only) | — |
| `H08-S08-06` | ui | Добавить в Electron-интерфейс (`harness-app/`) вертикальную шкалу чекпоинтов (`checkpoint rail`) на краю ленты чата с цветовыми точками статусов (правки/read-only/активный/откачен) и read-only предпросмотром прошлого шага с затемнением последующих сообщений (строго UX-идея без заимствования кода). | low | BUSL-1.1 / Empryo-1.0 (UX-only) | — |
| `H08-S10-04` | memory | Добавить двустороннее Markdown-зеркало памяти (`MEMORY.md` export и аддитивный import без затирания ручных правил) поверх локального хранилища с SQLite FTS5 поиском. | low | Apache-2.0 | — |

## Дополнительно (вне автоприёмки)

- `S136-08` (исследовательский внешний SWE-bench-адаптер из [PLAN.md](../sqwidix-v0.1.4.0.1/PLAN.md#оставлено-в-очереди-1) — только по отдельному запросу владельца).

## Правила серии

- A20: бюджеты — только время (`seconds`) и шаги (`steps`/`cycles`), токен-лимитов нет.
- Лицензии: код только из MIT/Apache-2.0/BSD; все `UX-only` пункты (AGPL/FSL/BUSL/Proprietary) пишутся чистой комнатой с нуля.
- Ядро `harness/pyproject.toml` сохраняет `dependencies = []`.
- Десктопный стек: Electron-only (`harness-app/`); матрица 8/8 (`scripts/run-bench-matrix.sh --print-plan`); Draft Release Electron-only (8 вложений).
- Перед тегом: `PHASES.md`, волны до 3 параллельных субагентов в `impl/<версия>-<зона>`, последовательный merge, локальный + CI-гейт (`acceptance.yml` 5/5 + `nightly.yml`), `ACCEPTANCE-EVIDENCE.md` + `USER-GUIDE.md` + `WORK.md`, независимая проверка Draft Release; публикация — отдельно.
