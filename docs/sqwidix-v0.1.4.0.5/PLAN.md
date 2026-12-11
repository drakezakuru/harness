# 0.1.4.0.5 — план версии

**Web-поверхность (stream/auth) и вкладки разговора**.

Источник — решения владельца 2026-12-11 (опрос 28 отложенных, каждый пункт через виджет): `docs/sqwidix-v0.1.4.0.1/decisions.json`. Ручная правка списка пунктов запрещена.

Тема: тонкая web-поверхность SSE/WS (S138-05) с аутентификацией (S138-06) и вкладки разговора в UI (S134-15).

## Пункты

- [ ] **S134-15** · ui · риск medium · MIT · `OpenHands: src/components/features/conversation/conversation-tabs/ (73d5cea)`
      Вкладки разговора: files/commits/planner/terminal/browser/usage/project/tasklist + resizable split
      *решение: владелец: «01405»*
- [ ] **S138-05** · web/stream · риск medium · MIT · `DSH (session-follow / agent/assistant-stream) + HE (TUI gateway replay ring)`
      Тонкая web-поверхность: SSE/WebSocket поток status/review/steer с seq+epoch, replay-окном и truncation watermark; без чата, без записи действий.
      *решение: виджет*
- [ ] **S138-06** · web/auth · риск medium · MIT · `DSH (web-app token/pairing) + HE (pairing store)`
      Токен в стартовом URL -> подписанная cookie; pairing-код для второго браузера; Secure при HTTPS; Host/Origin fence; отказ от wildcard-bind.
      *решение: виджет*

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
