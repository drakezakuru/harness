# Agent Brief 05 — Клиент 1: Desktop UI/UX и Дизайн (Tauri v2 + React 19)

## Роль субагента
`Desktop UI/UX Architect & Visual Designer`

## Что сравниваем (источники)
- **Flecten** (`https://github.com/AnnenkovLabs/flecten` — `docs/assets/desktop.png`, `ui/`, `design.md`):
  - Верхний переключатель режимов `Agent | IDE`.
  - Левая навигация (`New task`, `Search tasks`, `Twin`, `Dictionary`, `Modules`, `Atlas` проекта).
  - Вкладки внутри задачи: `Conversation`, `Changes`, `History`, `Terminal`, `Worker activity`, `Side by side`.
  - Встроенные **интерактивные HTML-карточки** в ответах агента (KPI-плитки, сортируемые таблицы со ссылками `file:line`, кнопки `Next step`, отправляющие действие обратно модели).
  - Тёмная/светлая тема с мягкими контрастами и чёткой иерархией карточек.
- **Antigravity App** (`/home/deck/Desktop/reversea/antigravity-re/UI-SWARM-REPORT.md`):
  - Панель **Swarm Overview** (`view.json` / `view.html`): цель роя, группы воркеров, статусы, лента артефактов.
  - Разделение левого дока, центрального потока и правого инспектора/браузера.
- **Claude Desktop** (`/home/deck/Desktop/reversea/REVERSES-2026-10-19/CLAUDE/`):
  - Чистая типографика, компактные статусы тулов (сворачиваемые группы вызовов), артефакты сбоку.

## Наш текущий код
- `harness-app/src/renderer/App.tsx`
- `harness-app/src/renderer/core/{LeftDock.tsx,Center.tsx,RightInspector.tsx}`
- `harness-app/src/renderer/screens/index.tsx`
- `harness-app/src/renderer/style.css`
- `harness-app/tests/ui/workspace.test.tsx`

## Конкретные задачи
1. **Дизайн-аудит и редизайн-спека (`docs/ports/desktop-design-spec.md`):**
   - Составь полную дизайн-систему (токены CSS-переменных: цвета, радиусы, шрифты, отступы, светлая/тёмная тема) на уровне Flecten/Claude Desktop.
   - Спроектируй переключатель **`Agent | IDE`** в шапке `harness-app`:
     - в режиме `Agent` фокус на чистом чате, карточках прогресса, интерактивных ответах и статусе роя;
     - в режиме `IDE` открываются вкладки `Changes (diff)`, `Terminal`, `Worker activity`, `Atlas` файлов.
2. **Интерактивные HTML-виджеты в ответах (`Generative UI`):**
   - Опиши безопасный компонент `InteractiveReplyCard` (sandboxed iframe / строгий allowlist тегов + `postMessage` обратно в `workspace.tsx` через `flow.start` или `task.run`, без доступа к `window.harnessDesktop` напрямую).
3. **Swarm Overview & Collapsed Tool Calls:**
   - Замени плоские логи в центре на сворачиваемые блоки tool/step вызовов (как в Antigravity/Claude) + живую карточку роя (воркеры, статусы `working/waiting/done`, прогресс).
4. **Правки в `harness-app/src/renderer/`:**
   - Улучши визуальную иерархию `style.css`, `LeftDock.tsx`, `Center.tsx`, `RightInspector.tsx`, не ломая ни одного из 33 существующих `vitest`-тестов (и допиши новые UI-тесты в `tests/ui/`).

## Критерий готовности
- `docs/ports/desktop-design-spec.md` готов.
- `pnpm typecheck`, `pnpm test` (все >= 33 тестов), `pnpm build` (`build-verify: ok`) проходят без ошибок.
