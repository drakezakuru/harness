# 0.1.4.0.4 — план версии

**Разделение OSS-ядра CLI и remote/desktop-плоскости**.

Источник — решения владельца 2026-12-11 (опрос 28 отложенных, каждый пункт через виджет): `docs/sqwidix-v0.1.4.0.1/decisions.json`. Ручная правка списка пунктов запрещена.

Тема: вынос remote/desktop/sidecar/handoff из ядра CLI в extra (S133-14, риск high) и переключатель бэкендов с per-backend scoping (S134-01).

## Пункты

- [ ] **S133-14** · CLI · риск high · MIT · `opencode v2.5.1: cli/commands.mdx; flecten v0.2.6 (UX): desktop-only`
      Сократить OSS-ядро CLI до run/chat/sessions/surfaces/doctor/init/status/cancel/plan: remote/desktop-плоскость (sync, server, self-install, parity, desktop-*, execution-policy, sidecar, handoff) вынести в отдельный extra/плагин. Ядро не должно требовать SSH/rsync/owner-профиля.
      *решение: владелец: «в 0.1404»*
- [ ] **S134-01** · ui/panel · риск medium · MIT · `OpenHands: docs/architecture.md, backends.md, src/api/backend-registry/ (73d5cea)`
      Переключатель бэкендов с per-backend scoping: настройки, LLM, MCP и автоматизации привязаны к активному серверу; ключ вводится на экране, не зашит во фронт
      *решение: владелец: «тоже» (к 0.1404)*

## Правила (те же, что в серии)

- A20: бюджет — только время (`seconds`) и шаги (`steps`/`cycles`); токены не лимит; никаких «уложись в N КБ».
- Код — только MIT/Apache-2.0/BSD; AGPL/FSL/GPL — чтение UX, без копирования кода и фрагментов.
- Ключи только в 0600 вне git; секреты не логировать. Новая платная квота/маршрут — отдельное решение владельца.
- Прогоны и полные сьюты — только на `amazon-kokoleka` и GitHub Actions; числа — машинные (`result.json`, отчёты).
- Реализация — субагентами в отдельных worktree/ветках от вершины предыдущей версии; merge последовательно.

## Гейт и DoD

- Корпус CAN-01..03 × 2 профиля (K1 финиша, K2 ≤ 2 ошибок протокола, K3 ≤ 8 шагов) на согласованном маршруте.
- Четыре guard зелёные; полный сьют (Python + harness-app vitest/typecheck) зелёной.
- Зелёные acceptance.yml/nightly.yml на финальном SHA; тег → Draft Release → независимая проверка вложений.
- Публикация — отдельное решение владельца.

_Сгенерировано 2026-12-11 из реестра и решений; обновляется регенерацией, не вручную._
