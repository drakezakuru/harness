# Журнал работ Sqwidix v0.1.4.0.5 (`0.1.9`)

**Дата:** 2026-12-14  
**Ветка:** `v0.1.4.0-work`  
**Финальный гейт-SHA кода:** `3253507` (`cea2284` + `docs/harness/РАСШИРЕНИЯ.md`)

## Хронология

1. **Инициализация (`43a2bc9`)**: закрыта `0.1.4.0.4` в `docs/PLAN-QUEUE.md`, открыта `0.1.4.0.5`, подготовлена декомпозиция в [PHASES.md](./PHASES.md) на зоны `U1-CONVERSATION-TABS`, `W1-WEB-AUTH`, `W2-WEB-STREAM` и `I1-WEB-GATEWAY`.
2. **Параллельная реализация W1 + W2**:
   - `impl/0.1.4.0.5-W2-WEB-STREAM` (`c0e072c`): `harness_remote/web_stream.py`, `test_web_stream.py` (27 passed). Слита в `v0.1.4.0-work`.
   - `impl/0.1.4.0.5-W1-WEB-AUTH` (`647d12a`): `harness_remote/web_auth.py`, `test_web_auth.py` (38 passed). Слита в `v0.1.4.0-work`.
   - `impl/0.1.4.0.5-U1-CONVERSATION-TABS` (`e0cc197`) + `62eba0b` (lazy-load `ConversationTabsPanel`): 8 read-only вкладок + bounded split `30%`–`65%` + 25 Playwright layout/studio и 7 UI-тестов. Слита в `v0.1.4.0-work`.
   - `impl/0.1.4.0.5-I1-WEB-GATEWAY` (`edd2337`): `harness_remote/web_gateway.py`, `sqwidix web` в `cli_plugins.py` + `pyproject.toml`, интеграционные тесты на реальном loopback HTTP/SSE/WS сокете `test_web_gateway.py` (145 целевых тестов passed). Слита в `v0.1.4.0-work`.
3. **Поднятие версии и гейт (`cea2284` → `3253507`)**:
   - Версия поднята с `0.1.8` до `0.1.9`; в первом прогоне CI 4/5 job прошли сразу, `test_documented_commands_match_cli_parser` указал на отсутствие `web` в `docs/harness/РАСШИРЕНИЯ.md`.
   - После добавления `web` в `docs/harness/РАСШИРЕНИЯ.md` (`3253507`) повторный прогон `acceptance.yml` `49254778626` прошёл **5/5 job success**, `nightly.yml` `49254779259` (`scenario=http-502`) — **success**.
4. **Закрытие релиза и тег `v0.1.4.0.5`**:
   - Подготовлены `ACCEPTANCE-EVIDENCE.md`, `USER-GUIDE.md`, `WORK.md`; статус `0.1.4.0.5` переводится в `done` после независимой проверки Draft Release.
