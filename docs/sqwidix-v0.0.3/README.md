# Sqwidix v0.0.3 — Честный аудит готовности, баги и план доведения

> **Короткий ответ:** **Нет, в v0.0.2 готово не всё.** Версия `v0.0.2` дала проверенные строительные блоки, контракты безопасности, протокол sidecar, `434` зелёных канонических Python-теста и полный Desktop UI на `FakeCycleTransport` (`375` Vitest + `71` Playwright E2E). Но **боевая сквозная связка (CLI + Electron UI ↔ реальный `sidecar` ↔ живая LLM)** сейчас разорвана рядом конкретных багов (включая кросс-граничные дефекты `BUG-01`..`BUG-31`).

## Навигация по документам `v0.0.3`

- [BUGS.md](./BUGS.md) — **каталог `31` подтверждённого бага и рассинхрона (`BUG-01`..`BUG-31`)** с точными `file:line`, первопричинами и регрессионными тестами.
- [PLAN.md](./PLAN.md) — **пошаговый план Phases 0–4 (`V3-P0-01`..`V3-P4-03`)** с жёсткими гейтами и правилами паритета.
- [SESSION-HANDOFF.md](./SESSION-HANDOFF.md) — **памятка для следующей сессии**: запуск `/goal`, правильный формат `key_file` (`HARNESS_API_KEY=...`) и `[model]` для `https://api.zakapi.tech/v1`, **8 нерушимых тест/паритет-ограничений** и команды проверки.
- [CLI-READINESS.md](./CLI-READINESS.md) — аудит CLI, 13+ неподключённых модулей, багов runtime и раскладка **34** падений `pytest`.
- [UI-READINESS.md](./UI-READINESS.md) — исходный аудит Electron/Tauri UI, `configFor`, `bridge-contract.json`, `PlanCard`, 9 невызываемых host RPC и 6 вкладок Settings.
- [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md) — проверенные результаты Phases 0–3, покрытие каждого пункта и открытые live-гейты.

---

## Зафиксированные решения (`V3-D1` .. `V3-D4`)

| ID | Решение | Значение для `v0.0.3` |
|---|---|---|
| **`V3-D1`** | **Приоритет Desktop-хостов** | Сначала доводим **CLI + Electron** до 100% real-sidecar готовности (Phases 0–3). Tauri Rust sidecar supervisor и WebKitGTK smoke вынесены в **Phase 4**. |
| **`V3-D2`** | **Политика `--mode` в CLI** | Оставляем строгий fail-closed `--mode careful\|ultra` для локального запуска. **11** старых CLI-тестов в `harness/tests/` обновляются под новый контракт. |
| **`V3-D3`** | **`D10` и `D23`** | Переименование `harness` → `sqwidix` (`D10`) отложено на `v0.0.4`. `board-narrator` (`D23`) в `v0.0.3` не делается. Новые CLI для `ideas`/`remote_mode` не тормозят Phase 1. |
| **`V3-D4`** | **Целевая модель / Live LLM** | Автотесты/CI — на детерминированном **mock HTTP LLM**. Живой smoke и настоящий `live_eval` (взамен `pass`-заглушки) — против `https://api.zakapi.tech/v1` с внешним `0600` `key_file` (`HARNESS_API_KEY=...`). |

**Хост приёмки Phases 0–3:** по решению владельца от 2026-12-02 все прогоны этого релизного плана выполняются по SSH на `amazon-kokoleka`, не на машине владельца и не на `upcloud-3`. Различие между mock и live из `V3-D4` сохраняется. См. [подготовку хоста и команды](./SESSION-HANDOFF.md#4-карта-окружения-и-команды-проверки).

---

## Топ P0-блокеров сквозного запуска (см. [BUGS.md](./BUGS.md))

1. **`BUG-20` (IPC-краш на старте):** `bridge-contract.json` не содержит правил для `planBeforeEdit`, `resume`, `reason` → `contract.ts` & `contract.rs` роняют `cycle.grant`/`cycle.start`/`cycle.stop`/`cycle.stopAll` с `invalid_contract`.
2. **`BUG-21` (модель не передаётся в sidecar):** `bridge.ts:configFor()` не пишет секцию `[model]` (sidecar всегда стучится на `127.0.0.1:12040` без ключа), а `desktop.toml` не создаётся.
3. **`BUG-02` + `BUG-03` + `BUG-23` + `BUG-24` (UI & stream):** `CycleProvider` не слушает `client.onEvent` и крутит `fakeTransport`; `cycle.start` закрывает stream сразу после handshake, а `stream.stop` зовёт `stopAll`; `PlanCard` «Steer plan» зовёт `steer` вместо `plan.approve(revise)`; `sidecar.py` не эмитит `question.answered`, выход из `waiting_plan` и не знает события `findings`.
4. **`BUG-01` + `BUG-04` + `BUG-05` + `BUG-22` + `BUG-25` + `BUG-26` + `BUG-27`:** несовместимость `manifest.json` и `rollback.py` (`"restore"` vs `"revert_agent"`), `findings.triage` → `"unsupported"`, `roles.save` вне `roles/local/` + 3 точки вызова `default_registry()`, конфликт `active-cycles.json` / `2000ms` busy-wait lock, сломанный `plan_before_edit` (`-exec` / `-plan2`), неподключённый `NetworkGate`, и ложное `True` в `HttpModel.check()` на HTTP 401.
5. **`BUG-06` (6 тестов `test_intake.py`):** `Question.from_dict` оказался мёртвым кодом с неверным отступом внутри `assess_prompt_completeness()` (`intake.py:68-101`).
