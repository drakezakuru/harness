# Критический аудит кодовой базы `0.1.4.1`–`0.1.4.3` (база для `0.1.4.4`)

**Дата:** 2026-12-14  
**Срез:** `v0.1.4.0-work` (`f701019`)  
**Метод:** два независимых read-only ревьюера (Core & Security Critic + Electron UI & UX Critic), все находки подтверждены по исходному коду и графу вызовов.

---

## P0 — Критические дефекты безопасности и изоляции (7)

| # | Подсистема | Файл и строки | Суть проблемы | Исправление в `0.1.4.4` |
|---|---|---|---|---|
| P0-1 | Linux sandbox | `harness/src/harness/linux_sandbox.py:707-731, 788-795` | `ExecSandboxRunner` проверяет `is_landlock_available()`, но `build_linux_unshare_landlock_argv()` запускает только `unshare --user --map-root-user --mount --pid --fork --wd <root>` — без Landlock-сисколлов и без `pivot_root`/`bwrap`, оставляя доступ ко всей ФС хоста (нарушение B10/B14). | Реальный Landlock pre-exec трамплин или маршрутизация через `build_bwrap_argv()` + `seccomp_bpf` (`W044-15`). |
| P0-2 | CoW overlay | `harness/src/harness/linux_sandbox.py:521-582` | `commit_overlay_changes` копирует симлинки через `os.symlink` без проверки выхода за `lower_dir`, а `shutil.copy2(src, dst)` следует по симлинкам в `dst`, позволяя перезаписать файлы вне workspace. | Запрет escaping-симлинков в `inspect_overlay_changes`/`commit_overlay_changes`, запись через `O_NOFOLLOW` (`W044-15`). |
| P0-3 | Git preflight | `harness/src/harness/plugin_package.py:1340-1345` | `preflight_git_plugin_source` вызывает `git clone`/`checkout` без `-c core.hooksPath=/dev/null -c protocol.ext.allow=never -c core.symlinks=false -c submodule.recurse=false` и без зачистки `GIT_*` env. | Ограничить схемы (`https://`/локальный путь), добавить жёсткие `-c` флаги и `sanitize_git_env` (`W044-16`). |
| P0-4 | SSRF / Redirects | `harness/src/harness/network_gate.py:854-869` | `fetch_pinned_public_bytes` передаёт `Authorization`/`Cookie` при cross-origin редиректах (B2/A16), вызывает `gate.authorize()` ДО проверки `allow_cross_origin_redirect` и сравнивает сырой `(scheme, netloc)` вместо `parse_origin()`. | Сравнивать канонический `parse_origin()` до `gate.authorize()`, срезать `Authorization`/`Proxy-Authorization`/`Cookie` при смене origin (`W044-16`). |
| P0-5 | Safety | `harness/src/harness/safety.py:1115-1116` | `danger_reason()` проверяет `outside_workspace` только для `t == "write"`, пропуская `edit` и `delete`. | Расширить на `t in {"write", "edit", "delete"}` (`W044-17`). |
| P0-6 | Electron XSS | `harness-app/src/renderer/components/InteractiveReplyCard.tsx:25-31,49,73-75`, `LocalReplyCard.tsx:9,32-36,52-54` | Regex-санитайзер `sanitizeCardHtml` обходится (`<img/onerror=...>`, `<sc<script>ript>`) при `script-src 'unsafe-inline'`; `isTrusted`/`userGesture` доверяются из JSON `ev.data`; проверка `ev.source` пропускается при пустом `frameWin`/`ev.source`. | Заменить regex на DOM `<template>` allowlist, убрать `unsafe-inline`, строгий `if (!frameWin \|\| ev.source !== frameWin) return;`, `LocalReplyCard` iframe строго `sandbox=""` (`W044-20`). |
| P0-7 | Electron `/btw` | `harness-app/src/renderer/shell/Composer.tsx:47-58`, `StudioShell.tsx:180`, `sidecar.py:1228-1247` | Во время активного реального цикла ветка `if (realTarget)` перехватывает `/btw ...` раньше `parseBtwCommand()` и отправляет строку в `steerCycle`; `StudioShell` монтирует `<BtwProvider>` без `resolveAnswer` (заглушка). | Парсить `/btw` до `if (realTarget)`, добавить `btw` RPC в `sidecar.py` + `bridge-contract.json` + `StudioShell.tsx` (`W044-11`). |

---

## P1 — Высокие дефекты, дыры интеграции и нарушения контрактов (8)

| # | Подсистема | Файл и строки | Суть проблемы | Исправление в `0.1.4.4` |
|---|---|---|---|---|
| P1-1 | Loop / RepeatGuard | `harness/src/harness/loop.py:3734-3753` | `RepeatGuard` при срабатывании только пишет телеметрию в журнал, но не предупреждает модель и не останавливает цикл. | Инжекция предупреждения на 1-м срабатывании и остановка/эскалация при повторе (`W044-17`). |
| P1-2 | Safety / Refusal | `harness/src/harness/safety.py:429-520, 1121-1124` | `REFUSAL_DENY` сводится к подтверждаемому `danger_reason`, а stateful `DestructiveRefusalGuard` не подключён в `AgentLoop`. | Жёсткий non-bypassable блок для `REFUSAL_DENY` + per-session `DestructiveRefusalGuard` (`W044-17`). |
| P1-3 | Cron L1 | `harness/src/harness/cron_runner.py:52-57, 735-788` | L1 read-only пресет опирается на чёрный список из 14 бинарей (пропускает `python3 -c`, `sed -i`, `curl -X POST`), хотя в `safety.py:1033` уже есть fail-closed `classify_shell_access`. | Делегировать L1 read-only проверку в `safety.classify_shell_access()` (`W044-17`). |
| P1-4 | Sandbox TOCTOU | `harness/src/harness/linux_sandbox.py:254-261, 641-670` | `verify_sandbox_root` использует path-based `os.lstat` (TOCTOU) и пропускает симлинки; `collect_credential_mask_args` падает на symlink-каталогах (`~/.ssh`). | Обход строго через `dir_fd`, проверка escaping-симлинков, `path.is_dir()` для маскирования (`W044-15`). |
| P1-5 | A20 leak | `harness-remote/src/harness_remote/parity_client.py:226`, `server_runtime.py:334,358,375` | `parity_client.py` ограничивает `max_tokens` (`256..32768`), а `server_runtime.py` передаёт `tokens=max_tokens` в `Limits` (нарушение A20). | Убрать ограничение `max_tokens` из `parity_client.py` и `server_runtime.py` (`W044-18`). |
| P1-6 | Memory symlink | `harness/src/harness/memory_mirror.py:39-62` | Своя реализация `_atomic_write` вместо `atomic_write_text`; `export()`/`import_additive()` не отклоняют symlink `MEMORY.md`. | Отклонять `is_symlink()` fail-closed и использовать `atomic_write.atomic_write_text` (`W044-18`). |
| P1-7 | Sidecar / UI wiring | `sidecar.py`, `ConversationPane.tsx:135,214,233,255`, `fileClaims.ts:9-10`, `checkpoints.ts:15` | `FileClaimBadge` не получает `claims` и не фильтрует просроченные (`expiresAt`); `SuggestionChips` и `format_suggestion_hints` не заполняются; `WorkerIdleClassifier` (`stalled`) отсутствует в `sidecar.py`/Electron; `CheckpointRail` не получает `rolledBackAfterId` и вызывает `buildCheckpoints()` дважды. | Подключить реальные события `sidecar.py`, фильтрацию `expiresAt`, `stalled` и `rolledBackAfterId` (`W044-11`, `W044-21`). |
| P1-8 | TUI / Chat wiring | `tui/chat_repl.py:32,257-258`, `btw.py:317`, `layout_recovery.py:48` | `maybe_notify_keymap_conflicts` импортирован, но не вызывается; `layout_recovery.suggest()` имеет 0 вызовов; `btw.py:317` всегда возвращает `cache_prefix_preserved=True` даже при пустых `system_prompt`/`tool_schemas`. | Вызвать при старте REPL, подключить `layout_recovery`, честно вычислять `cache_prefix_preserved` (`W044-04`). |

---

## P2 — Дедупликация, производительность и гигиена (5)

| # | Подсистема | Файл и строки | Суть проблемы | Исправление в `0.1.4.4` |
|---|---|---|---|---|
| P2-1 | Secret masking | `secret_manager.py` vs `secret_tags.py` | Два несвязанных несовместимых движка маскирования секретов. | Единый подключённый движок (destination-bound + approval + `scrub_text`/`wipe`) (`W044-07`, `W044-19`). |
| P2-2 | Terminal BiDi | `terminal_sanitize.py:42` vs `tui/ansi_sanitize.py:39-106` | `tui/ansi_sanitize.py` не вырезает Unicode BiDi overrides (`U+202A..U+202E`, `U+2066..U+2069`). | Добавить BiDi-фильтрацию / единое ядро санитизации (`W044-19`). |
| P2-3 | Stagnation | `acceptance.py:475-520` vs `1557-1680` | Два параллельных детектора стагнации (`AcceptanceBoard` и `StagnationDetector4`). | Объединить в единый детектор в `AcceptanceBoard` и подключить в цикл (`W044-19`). |
| P2-4 | Electron perf | `StudioShell.tsx:123-148`, `ConversationPane.tsx:48-58` | `useEffect` без массива зависимостей перевешивает `keydown` на каждый рендер; `AssistantMessageRow` вешает N глобальных слушателей `selectionchange`. | Исправить deps `keydown`, вынести один слушатель `selectionchange` в `ThreadLog` (`W044-21`). |
| P2-5 | Electron bundle | `harness-app/vite.config.ts:21-27`, `StudioShell.tsx`, `ConversationPane.tsx`, `cycle/store.tsx:17` | `index-*.js` = `498.58 kB` (запас `1.42 kB` до лимита `500 kB`). | `manualChunks` (`vendor-react`, `vendor-icons`) + `React.lazy` (`RightTabbedPane`, `ShiftPanel`, `CommandPalette`, `FakeCycleTransport`) → `~250 kB` (`W044-10`). |
