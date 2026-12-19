# WORK — Sqwidix v0.1.4.7 (внутр. `0.1.18`)

Ветка: `v0.1.4.0-work`.

## W1 — Ядро, аудит лимитов и `todo.updated`

- **W047-01** (`children.py`, `config.py`, `loop.py`, `cli.py`): добавлен `SubagentsConfig` (`[subagents] max_parallel`, `max_spawns_per_call`, `max_live`) с валидацией диапазонов (`1..32`, `1..64`, `1..100`) и пробросом в `ChildManager`. Константы модуля сохранены как дефолты. Сообщения об отказе явно называют ключ конфигурации.
- **W047-02** (`limits.py`, `config.py`, `loop.py`): добавлены `no_progress_read_only_steps` (`None` → `max(no_progress_steps * 2, 16)` в фазе `plan`/`read_only`) и `repeated_actions_read_only` (`None` → прежнее `repeated_actions`), хелперы `effective_no_progress_steps` и `effective_repeated_actions`, и мягкое предупреждение `SYSTEM-REMINDER` за 2 шага до стопа по стагнации.
- **W047-03** (`children.py`): `max_depth` уже настраивался через `[limits].max_depth`; сообщения об отказе теперь явно подсказывают `[limits].max_depth`.
- **W047-04** (`loop.py`): в `--non-interactive` для отказов пола безопасности отслеживается `self._last_denied_key`; в журнал `floor_denied` добавлено поле `same_action: bool`, а в наблюдение — пояснение «повтор того же заблокированного действия» / «другое заблокированное действие» (с сохранением префикса `denied: `).
- **W047-05** (`subagent_registry.py`, `modes.py`): аудит `BUILTIN_CORE_TOOLS` — `researcher` получает `READ_ONLY_TOOLS | browser_open/screenshot | web_search/fetch | ALWAYS`, `browser` — только браузер и `web_fetch`, `coder` — чтение/поиск/правка и web, `lead` — всё вышеперечисленное плюс `spawn`/`wait_children`. Расширения прав не требуется.
- **W047-11** (`cycle_protocol.py`, `loop.py`, `sidecar.py`, `protocol.ts`, `normalizer.ts`, `reducer.ts`): добавлено событие `todo.updated` (`items`, `counts`), эмит из `todo_write` (с `redact`), учёт в `_idle.record_progress()`, валидация и заполнение `r.tasks` в Desktop reducer для реальной пилюли «Задачи N/M».

### Пойманные баги на W1
1. В `config.py::parse` раздел `"subagents"` не был в списке разрешённых верхнеуровневых разделов (`ConfigError: неизвестные разделы: subagents`).
2. Префикс наблюдения `denied: ` в `loop.py::_approval_block` ожидается контрактом и тестами — суффикс `(повтор ... / другое ...)` перенесён после `{ask}`.

### Точечные проверки W1
- `pytest -q tests/test_v0147_w1_limits.py tests/test_limits.py tests/test_v0145_z2_session_loop.py` → `49 passed in 2.20s`
- `pytest -q tests/test_max_children_per_batch.py tests/test_protocol_contract.py tests/test_v0146_z2_children_events.py tests/test_sidecar_protocol.py` → `40 passed in 1.11s`
- `npm run typecheck` (Desktop) → `exit 0`
