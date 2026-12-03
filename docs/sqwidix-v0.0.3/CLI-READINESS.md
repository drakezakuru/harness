# CLI & Python Core Readiness Audit (v0.0.2 -> v0.0.3)

> **Исторический снимок v0.0.2 → v0.0.3.** Это входной аудит до исправлений, не текущий список CLI-блокеров и не подтверждение работы гейтов. Итоги и поправка про `--check` — в [приёмке v0.0.3](ACCEPTANCE-EVIDENCE.md).

## 1. Что уже реально работает в CLI сегодня

- **Fail-closed старт и режимы (`V3-D2`):** `harness run --mode careful|ultra`, проверка рабочего каталога, запрет секретных путей (`secret_paths.py` в синхроне с TS и Rust через `scripts/gen_secret_paths.py --check`).
- **Дуплексный JSONL sidecar (`harness/src/harness/sidecar.py`):** базовые команды `start`, `steer`, `stop`, `permission`, `answer`, `plan.approve`, `limits.update`, `status`, `shutdown`, `seconds_exhausted` drain, `roles/local/`.
- **Канонический v0.0.2 срез (`61` файл):** `434 passed, 1 skipped` (`live_eval`).

---

## 2. Неподключённые модули и runtime-баги CLI / Sidecar

| Модуль / место | Статус сейчас | Баг / задача |
|---|---|---|
| `model.py`: `ResilientModel`, `CircuitBreaker`, `HttpModel.check()` | `sidecar.py:394` создаёт голый `HttpModel`; `ResilientModel.complete` + `_after_model_call` дадут двойной `usage`; `HttpModel.check()` возвращает `True` на HTTP 401/403/404; `read_secret_file()` игнорирует строки без `=` | `BUG-08`, `BUG-27` / `V3-P1-00`, `V3-P1-02` |
| `cycle_protocol.py` + `findings.py` + `sidecar.py` | Нет ветки `findings.triage` (`unsupported`); `_handle_answer` не эмитит `question.answered`; `_handle_plan_approve` не выводит из `waiting_plan`; нет события `findings` и легального перехода под review → triage | `BUG-04`, `BUG-24` / `V3-P1-03` |
| `sidecar.py` + `loop.py` (`plan_before_edit`, `ask_user`, `confirm`) | `-plan2` коллизия; `-exec` не обновляет `self.session_id`/`self.session_dir` (ломая `_record_clean_close()` и `QuestionStore`); дублирующий `question_store.ask(...)`; `permission.request.expires_at` уже истёк (`:322`); нет `confirm` в `full` режиме (`:418`) | `BUG-25`, `BUG-30` / `V3-P1-03` |
| `snapshot.py`, `rollback.py`, `write_journal.py` | Схема `manifest.files` (list vs dict), `"restore"` vs `"revert_agent"`, `WriteJournal` не в папке цикла, нет автоснимка и CLI `harness cycle snapshot\|diff\|rollback` | `BUG-01`, `BUG-10` / `V3-P1-01` |
| `subagent_registry.py` (`roles/local/` vs `.harness/roles/`) | 3 точки `default_registry()` (`sidecar.py:653,405`, `loop.py:1086,1131`); один битый `.md` валит весь воркспейс; `parents[3]` хрупкий для wheel | `BUG-05` / `V3-P1-04` |
| `cycle.py`: `GlobalCycleRegistry` vs `registry.ts` | Разные форматы `active-cycles.json` (dict vs array) + `flock` vs `2000ms` spin lock + `unlinkSync`; нет `harness cycle ls\|stop-all` | `BUG-22` / `V3-P1-05` |
| `network_gate.py`, `verification.py`, `reviewer.py`, `arbiter.py`, `project_memory.py`, `skills_progressive.py`, `commands.py`, `mcp.py`, `diagnostics.py`, `cycle_export.py` | `NetworkGate` не подключён в `sidecar.py` (`web=None`) и `cli.py:500-501` (`gate=None`); остальные модули также ждут встройки в runtime/CLI (`ideas`/`remote_mode` отложены по `V3-D3`) | `BUG-26` / `V3-P1-03`, `V3-P1-06` |
| `tests/test_roles_eval_benchmark.py:66-69` | Безусловный `@pytest.mark.skip` с пустым телом `pass` | `BUG-31` / `V3-P3-01` |

---

## 3. Точный разбор полного `pytest`: `2186 passed, 34 failed, 5 skipped` (+ 4 ignored)

1. **Группа A — Реальные баги Python-кода (17 падений):**
   - `BUG-06` (**6 тестов `test_intake.py`):** `Question.from_dict` оказался с неправильным отступом внутри `assess_prompt_completeness()` (`intake.py:68-101`).
   - `BUG-07` (**6 тестов `test_breakage_*.py`):** (а) `B1` `guard_reason` в `loop.py:951` режет `../outside.txt` раньше JEV (`test_breakage_watchdog.py:35`); (б) `_deliver()` при `self._publish is None` (не меняя `notify_delivery()`, т.к. `test_cli_diagnostics_p1_5.py:64-66` проверяет `delivered is False`).
   - `BUG-09` (**5 тестов):** `project_intake.py:65` не стрипает `:` (триггерит NTFS ADS в `secret_paths.py:75`); `chat_repl.py:239` по умолчанию `careful` → `intake_turn` (важно не сломать `test_intake_cli.py:102-148`); `conftest.py:133` поменял дефолт на `"ultra"` (`test_chat_repl_local_regressions.py:261`).
2. **Группа B — Старые CLI-тесты без `--mode careful|ultra` (`11` падений, `V3-D2`):** `test_cli_project.py` (7), `test_budget_pre_http.py` (2), `test_cli_diagnostics_p1_5.py` (1), `test_cli_full.py:85` (1).
3. **Группа C — Устаревшие контракты (`4` падения):** `test_progress_heartbeat.py:66`, `test_skills.py:105` (`skill_view`), `test_memory_integration.py:65` (`<hidden_prompt>`), `test_config_cli.py:59` (`КОНТРАКТ-ПОВЕДЕНИЯ.md`).
4. **Группа D — Серверные зависимости (`2` + `4` файла):** `test_hparity_e2e_acceptance.py` (`fastapi`) + 4 файла под `pydantic`/`sqlalchemy` (`server_deps`).

---

## 4. Критерии «CLI Ready» для v0.0.3

1. `pytest -m "not server_deps"` в `harness/` → `0 failed`, `test_self_install*.py` → PASS.
2. Закрыты `BUG-01`, `04`–`10`, `20`, `22`, `24`–`27`, `30`; все модули раздела 2 работают в реальном `cli.py` / `sidecar.py` / `loop.py`.
3. Подтверждён живой smoke на `https://api.zakapi.tech/v1` (через `[model].key_file` и `HARNESS_API_KEY=...`) и реализован настоящий `live_eval` (`test_roles_eval_benchmark.py`).
