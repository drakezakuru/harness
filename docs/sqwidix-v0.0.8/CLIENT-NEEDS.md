# Sqwidix v0.0.8 — требования владельца и зафиксированные решения

Источники: [PLAN.md](./PLAN.md), [BUGS.md](./BUGS.md), [ACCEPTANCE-EVIDENCE v0.0.7](../sqwidix-v0.0.7/ACCEPTANCE-EVIDENCE.md), [ОСТАТОК-HARNESS.md](../ОСТАТОК-HARNESS.md).

## Зафиксированные решения владельца (`A1`–`A5`)

1. **`A1` — Публикация релиза в CI (`V8-P0-03`):** по тегу `v*` workflow `release-desktop.yml` автоматически создаёт **Draft** GitHub Release со всеми 18 ассетами в изолированной job `publish-release` (`contents: write`, после `sign` + `cosign verify-blob`); финальная публикация — по решению владельца.
2. **`A2` — Серверный раннер и crash-recovery (`V8-P1`):** исправить P0-регрессию `HarnessActuator` через `approval_mode="ultra"` + fail-closed `confirm` (отклоняющий `guard_reason`), добавить целевую CI-джобу `server-and-pg` (`35` harness-файлов в `backend/tests/` + `server_deps` + Alembic roundtrip) и закрепить PG-тестом текущую семантику (`waiting_children` resume без дублей vs чистый `attempt-2` после крэша).
3. **`A3` — Полный `V8-P3` (наблюдаемость + Desktop UX):** синхронизировать `"waiting_children"`, пробросить `wait_window_s` и `child.started`/`child.finished` в `sidecar.py`, добавить баннер `waiting_model`, вывод `summary`/`limitations` и честные сообщения `401`/`403`/`503` в `StatusCard.tsx`, настройки `[model.fallback]`/`wait_window_s` в Desktop Settings, сохранение статуса `FirstRunChecklist`, убрать заглушку планировщика в `ModelsPolicySection.tsx`, доработать `ServerChat` и покрыть E2E (не затрагивая замороженный IPC).
4. **`A4` — Контракт HTTP `503` при строгом бюджете (`V8-P2-01`):** сохранять fail-closed поведение без retry при `usage_uncertain=True` и строгих лимитах, делая причину отказа явной в CLI и Desktop UI.
5. **`A5` — Полный скоуп `V8-P2` и `V8-P4`:** выполнить и сравнительный бенчмарк `[model.mini]` против Hermes и Gemini CLI (`MINI-BENCHMARK.md`), и полный перевод `161` тестового файла `harness/tests/` (кроме `test_legacy_compat.py`) на `sqwidix.*` с обновлением `repository-secret-fixtures.json` и `rename-baseline.json`.

## Зафиксированные параметры `[model.mini]` (проверено probe `2026-12-06T22:31Z`)

- **Провайдер:** `https://api.zakapi.tech/v1` (ключ `0600` на стенде: `~/.harness/keys/zakapi.key`).
- **Выбранная free-модель:** `free/deepseek/deepseek-v4.1-flash-1017:free` (`HTTP 200`, latency `3.27s`, `cost_usd=0.0`, возвращает `usage` с `reasoning_tokens`). Остальные 3 free-маршрута на момент проверки возвращали `429` (`free/tencent/hy4-flash:free`, `opencode/hy4-flash-free`) или `404` (`tokenrouter/deepseek-v4.1-flash-1017:free`).
