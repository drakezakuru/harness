# Sqwidix v0.1.5.1 — Руководство пользователя (`USER-GUIDE.md`)

Внутренняя версия пакета: `0.1.51`.

## Что нового

### Профили работы и шорткат отправки
В `Composer` рядом с кнопкой отправки появился переключатель профиля работы:
- **Flash** — минимум шагов, точечные правки.
- **Cardinal** — сначала поиск корневой причины.
- **Persistent** — долгая работа с фоновым read-only Reviewer'ом.
- **Crash Test** — усиленная проверка граничных сценариев.

Рядом находится переключатель шортката отправки (`↵` = `Enter`, `Mod+↵` = `Ctrl/Cmd+Enter`). Оба выбора сохраняются между перезапусками.

### Единый Model Picker и Код-ревью
- Выбор модели сгруппирован на **Favorites** (★), **Recent** и **Catalog** с индикатором глубины рассуждения (`low`/`medium`/`high`).
- В правой панели цикла добавлена кнопка **Код-ревью** (срез: `Uncommitted` / `Last commit` / `Branch`, линзы: `Correctness` / `Security` / `Tests`, кнопка «Fix selected» в 1 клик).

### Лента цикла и сайдбар
- Завершённые шаги можно откатить кнопкой `Rewind` (с явным подтверждением; история остальных шагов сохраняется).
- В сайдбаре появились группа `Unread` с кнопкой `Mark all read`, сворачиваемые секции `Projects` и `Pinned`, а также кнопка быстрого старта `+` в заголовке `Projects`.
- Настройки и панели полностью переведены на единый `.sx-*` слой (legacy `.ss-*` удалён).

### CLI и роевые возможности
- Новые флаги запуска: `--work-profile {flash,cardinal,persistent,crash_test}` и `--standalone`.
- Добавлены модули `Mission Contract` (`mission.md`/`validation-contract.md` `0600`), DAG wave scheduler с `DagLockRegistry`, изолированные peer mailboxes (`0600`), 2-candidate `Arena` (A20), stacked diffs + inline diff comments, tiered memory, `/handoff`, `Architect/Editor` + read-only `Librarian`, LSP/stdlib repo map, ротация API-ключей без логирования секретов, MCP 2026 Elicitation, metadata-only OTel waterfall (`0600`), UI self-test (`--workers=1`), SSH `Takeover` (`ctrl+t`) + одноразовые `pair`-ссылки, Adversary/Idle queue и строго opt-in Telegram steering.
