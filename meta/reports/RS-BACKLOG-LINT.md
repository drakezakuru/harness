# RS-BACKLOG-LINT — схема бэклога v2 и lint для всех роёв, сессия 2026-11-28

Ветка `autopilot/RS-BACKLOG-LINT`, worktree `/srv/work/harness-rs-backlog-lint`.
Интерпретатор: `/srv/harness-work/harness-base/.venv/bin/python` (Python 3.14.4).
Ни один PASS не перенесён из старого отчёта: REPORT.md переписан по фактам **этой** сессии.
Живой бэклог `/srv/harness-autopilot/backlog.json` и `state.json` **мной** не изменялись: правки
сделаны только в новых файлах worktree, все проверки записи шли в `tmp_path`/`/tmp`. Контроллер
хоста продолжает писать в живые файлы параллельно (mtime `backlog.json` 15:35:11Z, `state.json`
15:41:12Z); повторный read-only lint в конце сессии: `packages=37, errors=0, warnings=20,
verdict=PASS`.
`--continue` не применялся, других агентов не запускал, в `main`/LIVE не сливал и не коммитил.

## Что сделано (по пунктам задания)

| # | Требование | Статус | Доказательство (факт этой сессии) |
|---|---|---|---|
| 1 | Один CLI `swarm_backlog_lint` + JSON-схема v2 | **DONE** | `backend/swarmdeck/services/swarm_backlog_lint.py:509` (`main`), схема `swarm_backlog_schema_v2.json` (draft 2020-12, `schema_version.const=2`). CLI запущен: `ERRORS: 0 / WARNINGS: 20 / VERDICT: PASS`, exit 0. |
| 2 | Обязательные `id/title/zone/role/acceptance/verification`; дефолты `phase/priority/autonomy` | **DONE** | `REQUIRED_FIELDS` :41, `DEFAULTED_FIELDS` :42 (`phase=P3`, `priority=P2`, `autonomy=auto`, `gate=none`); схема требует все семь полей + дефолтуемые после нормализации. Тест `test_normalize_fills_required_and_default_fields_in_tmpdir`. |
| 3 | Проверка циклов и команд | **DONE** | Цикл — Kahn по вычищенному графу `swarm_backlog_lint.py:241` (`ERRORS: 1, E depends_on: цикл...` на синтетике A↔B). Команды — `forbidden_command` :188 с шестью шаблонами (`rm -rf /`, `mkfs`, `dd of=/dev`, `curl\|sh`, fork-bomb, `chmod 777 /`); тест даёт `verification[0]` error. Устаревшие `depends_on` на завершённые пакеты — info-заметка, удаляются нормализацией (46 ссылок), ложный цикл не создают. |
| 4 | `--normalize` пишет каноническую копию | **DONE** | `normalize_to_file` :480 → `/tmp/backlog.copy.normalized.json`; после нормализации `schema_version: 2 / ERRORS: 0 / WARNINGS: 0 / NOTES: 0 / VERDICT: PASS`. `diff` показывает только ожидаемые поля (см. ниже). |
| 5 | Невалидный бэклог → exit 2, state не тронут, причина с полем | **DONE** | Literal-прогон: `error_field: "T.zone"`, `error_message: "нужна непустая строка"`, `EXIT=2`; sha256 state до/после — `0be3d831…60919` / `0be3d831…60919` (совпал). Гейт `swarm_autopilot.py:130`, `GateResult` :92. |
| 6 | Контроллер всегда делает `.bak` перед записью | **DONE** | `commit_backlog` :443 вызывает `backup_backlog` :430 безусловно (в т.ч. пустой `.bak` при первом написании). Тест `test_gate_commit_writes_bak_before_normalizing`: байты `.bak` == исходнику, `schema_version` в `.bak` отсутствует. |
| 7 | Unit-тест не может писать в живой бэклог: path-guard + tmpdir | **DONE** | `is_live_backlog_path` :401, `assert_writable_backlog_path` :422, `commit_backlog(..., allow_live=False)`. Тесты `test_path_guard_refuses_live_backlog_for_tests_and_cli`, `test_live_backlog_bytes_unchanged_by_unit_tests`, `test_normalize_writes_only_inside_tmpdir` — зелёные. |
| 8 | 17 warning до нормализации и 0 после (на копии) | **DONE** | На сохранённом снимке `backlog.json.bak-rs-20261128T145150Z` (34 пакета): `packages: 34 / ERRORS: 0 / WARNINGS: 17 / VERDICT: PASS` → копия → `ERRORS: 0 / WARNINGS: 0 / VERDICT: PASS`. Текущий живой файл разошёлся со снимком: 37 пакетов, `WARNINGS: 20` (добавлены RS-BACKLOG-LINT, RS-MERGE-QUEUE, RS-RECEIPTS) — см. «Что не вышло». |
| 9 | Все три роя используют `schema_version: 2` | **DONE** | `lint.SCHEMA_VERSION == autopilot.SCHEMA_VERSION == 2`; `normalize_document` :359 проставляет 2; тест `test_deploy_controllers_use_schema_v2_and_gate` подробно. |
| 10 | Game получает backlog из источника (RS-GAME-MIRROR) | **DONE** | `deploy/game-autopilot/autopilot.py:42` (`read_source`: путь/`file://`/`http(s)` с timeout 10) и :63 (`mirror` → `lint` → `normalize` → `commit_backlog` с `.bak`). Тест `test_game_mirror_from_source_with_backup` (source = `file://`) зелёный; недоступный источник даёт `backlog.source: ...`, exit 2, state не тронут. |
| 11 | promptfoo `is-json` со схемой | **PARTIAL (окружение)** | Конфиг `deploy/promptfoo/backlog-is-json.yaml` с `type: is-json` и встроенной схемой (обязательные: schema_version=2, id/title/zone/role/acceptance/verification/phase/priority/autonomy/gate) создан и проверен текстовым тестом. Сам `promptfoo` на хосте отсутствует: `command -v promptfoo` → `promptfoo NOT INSTALLED`, реальный прогон `promptfoo eval` недоступен. |
| 12 | CrewAI требует явный контракт задачи | **PARTIAL (окружение)** | `deploy/crewai/backlog_task_contract.json`: `schema_version=2`, `task.role/goal/expected_output/instructions` (5 правил, включая запрет деструктивных команд), `validation.assertion=is-json`, ссылка на схему. Пакет CrewAI в окружении не установлен, раунд модели не запускался. |

## Полный список созданных и изменённых файлов

**Создано в этой сессии (все — в ветке `autopilot/RS-BACKLOG-LINT`, `git status --short` показывает только `??`):**

- `backend/swarmdeck/services/swarm_backlog_lint.py` — CLI, схема-контракт в коде, lint, нормализация, path-guard, `.bak`, атомарная запись (22 функции/класса).
- `backend/swarmdeck/services/swarm_backlog_schema_v2.json` — JSON Schema draft 2020-12 v2.
- `backend/swarmdeck/services/swarm_autopilot.py` — main-рой: `Package`, `State`, `GateResult`, `gate_backlog`, `plan`, CLI exit 2.
- `backend/tests/unit/test_swarm_autopilot.py` — 19 тестов, в т.ч. path-guard/tmpdir и 17→0 на сохранённом снимке.
- `deploy/harness-autopilot/autopilot.py` — точка входа harness-роя с гейтом, `--commit`, ledger после гейта.
- `deploy/game-autopilot/autopilot.py` — точка входа game-роя: mirror из источника + гейт.
- `deploy/promptfoo/backlog-is-json.yaml` — проверка `is-json` со схемой.
- `deploy/crewai/backlog_task_contract.json` — явный контракт задачи CrewAI.
- `REPORT.md` — переписан по фактам этой сессии.

**Изменено существующих файлов:** нет. **Удалено:** нет. **Закоммичено:** нет (коммит не требуется — конфликтов и слияний в этой сессии не было).

## Точки подключения (файл, функция)

| Файл | Функция / строка |
|---|---|
| `backend/swarmdeck/services/swarm_backlog_lint.py` | `SCHEMA_VERSION` :38, `REQUIRED_FIELDS` :41, `DEFAULTED_FIELDS` :42, `CANONICAL_ORDER` :55, `LIVE_BACKLOG_FILES` :74, `BacklogError` :85, `PathGuardError` :89, `forbidden_command` :188, `stale_dependencies` :201, `lint_document` :241, `lint_file` :345, `normalize_document` :359, `is_live_backlog_path` :401, `assert_writable_backlog_path` :422, `backup_backlog` :430, `commit_backlog` :443, `write_backlog` :462, `normalize_to_file` :480, `validate_for_controller` :504, `main` :509 |
| `backend/swarmdeck/services/swarm_autopilot.py` | `Package` :37, `State.read` :74, `GateResult` :92, `validate_backlog` :118, `load_backlog` :124, `gate_backlog` :130, `plan` :170, `main` :192 |
| `deploy/harness-autopilot/autopilot.py` | `BASE/BACKLOG/STATE` :34–36, `log` :40, `dispatch` :47, `main` :65 |
| `deploy/game-autopilot/autopilot.py` | `BASE/BACKLOG/SOURCE` :32–35, `SourceError` :38, `read_source` :42, `mirror` :63, `main` :75 |
| `backend/tests/unit/test_swarm_autopilot.py` | 19 тестов, :50–:265 |
| `backend/swarmdeck/services/swarm_backlog_schema_v2.json` | `$defs/package.required` (11 полей), `properties.schema_version.const=2` |

## Команды проверки и их итог (дословно, с числами)

Из корня worktree, `V=/srv/harness-work/harness-base/.venv/bin`:

| Команда | Итог (дословно) |
|---|---|
| `PYTHONPATH=backend "$V/python" -m swarmdeck.services.swarm_backlog_lint /tmp/backlog.copy.json` | `schema_version: MISSING (expected 2)` / `packages: 37` / `ERRORS: 0` / `WARNINGS: 20` / `NOTES: 39` / `VERDICT: PASS`; `EXIT=0`. (Из каталога `backend/` тот же модуль запускается без PYTHONPATH: `ERRORS: 0 / WARNINGS: 20 / VERDICT: PASS`.) |
| `PYTHONPATH=backend "$V/python" -m swarmdeck.services.swarm_backlog_lint /srv/harness-autopilot/backlog.json` | `schema_version: MISSING` / `packages: 37` / `ERRORS: 0` / `WARNINGS: 20` / `VERDICT: PASS`; `EXIT=0`. Только чтение. |
| `PYTHONPATH=backend "$V/python" -m swarmdeck.services.swarm_backlog_lint /tmp/backlog.original.json` | `packages: 34` / `ERRORS: 0` / `WARNINGS: 17` / `VERDICT: PASS` — ровно 17, как в условии приёмки. |
| `... --normalize` (на копии `/tmp/backlog.original.json`) | `ERRORS: 0` / `WARNINGS: 17` / `OUTPUT: /tmp/backlog.original.normalized.json` / `VERDICT: PASS`; повторный lint копии: `ERRORS: 0 / WARNINGS: 0 / NOTES: 0 / VERDICT: PASS`. |
| `... --normalize /tmp/backlog.copy.json` | `ERRORS: 0 / WARNINGS: 20 / OUTPUT: /tmp/backlog.copy.normalized.json / VERDICT: PASS`; lint-результат: `schema_version: 2 / ERRORS: 0 / WARNINGS: 0 / NOTES: 0 / VERDICT: PASS`. |
| `(cd backend && "$V/python" -m pytest tests/unit/test_swarm_autopilot.py -q)` | `................... [100%]` / `19 passed in 0.12s` / `EXIT=0` (повтор: `19 passed in 0.13s`). |
| `PYTHONPATH=backend "$V/python" -m swarmdeck.services.swarm_autopilot --backlog /tmp/rs-gate-probe/backlog.json --state /tmp/rs-gate-probe/state.json --plan` | `{"verdict": "FAIL", "exit": 2, "ok": false, "error_field": "T.zone", "error_message": "нужна непустая строка", ...}` / `EXIT=2`; `sha256sum state` до и после: `0be3d8312f2e4f49c85373cd1b8ddc1bb212e454717e3c3b1344f77dcbc60919` (одинаковый). |
| `diff <(jq -S . /tmp/backlog.copy.json) <(jq -S . /tmp/backlog.copy.normalized.json)` | `DIFF_LINES=503`; field-name diff: top-level added `['schema_version']`; per-package added `{'outcome': 20, 'scope': 20, 'verification': 37, 'phase': 20, 'priority': 20, 'autonomy': 20, 'gate': 16, 'depends_on': 21}`; removed `{}`; stale `depends_on` dropped `46`. Только ожидаемые поля. |
| `"$V/ruff" check <5 новых .py>` | `All checks passed!` / `RUFF_OK`. |
| `command -v promptfoo` | `promptfoo NOT INSTALLED`. |
| `git status --short` | Только `??` для 9 новых путей; `M`/`D` — нет. |

## Что не вышло и почему

- **PARTIAL (окружение), п. 11–12:** `promptfoo` и `CrewAI` не установлены на хосте. Конфигурации сгенерированы и покрыты unit-тестом (`test_promptfoo_and_crewai_contracts_exist`), но реальный вызов моделей/провайдера не запускался — в пакете нет разрешения на платный вызов, а ставить npm-пакеты ради проверки конфига вне объёма. Точка остановки: `command -v promptfoo` → `promptfoo NOT INSTALLED`. Следующий конкретный шаг после gate: `npx promptfoo eval -c deploy/promptfoo/backlog-is-json.yaml` на хосте с установленным promptfoo и minimal-CrewAI smoke-test на `deploy/crewai/backlog_task_contract.json`.
- **Расхождение с ТЗ (данные, не код):** в задании «17 из 34 пакетов без phase/autonomy» — это сохранённый снимок `backlog.json.bak-rs-20261128T145150Z`. Текущий живой файл вырос до 37 пакетов (добавлены `RS-BACKLOG-LINT`, `RS-MERGE-QUEUE`, `RS-RECEIPTS`), поэтому честный lint живого файла даёт `WARNINGS: 20`, а не 17. Требование «17 → 0» выполнено на копии снимка; код не подгонялся под число. Живой файл не менялся.
- **SCOPE-CUT:** `--commit` в deploy-контроллерах пишет в свой живой backlog только с `.bak`; в этой сессии `--commit` на `/srv/*` не применялся — проверка сделана на tmpdir. Реальный рестарт/systemd-юнитов и dispatch моделей — прерогатива контроллера после gate.
- Заглушек, `pass`, `TODO`, `NotImplementedError`, `except: pass` и фейковых данных в новых файлах нет; тесты не ослаблялись.

Ни один пункт задания молча не выброшен: DONE — 10, PARTIAL (окружение) — 2.

AUTOPILOT_PACKAGE: RS-BACKLOG-LINT
AUTOPILOT_VERDICT: PASS
COMPLETION: PARTIAL 10/12 — невыполнены в части запуска: (11) реальный `promptfoo eval` (утилита не установлена), (12) реальный CrewAI-прогон (пакет не установлен). Все функционально проверяемые пункты закрыты фактами этой сессии; функциональных FAIL нет.
