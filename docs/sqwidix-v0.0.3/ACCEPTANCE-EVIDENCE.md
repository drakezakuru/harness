# Sqwidix v0.0.3 — результаты приёмки Phases 0–3

**Хост:** `amazon-kokoleka`, Ubuntu x86_64. Проверялась отдельная копия рабочего дерева от локального `HEAD` `6cb7182` с незакоммиченными изменениями, не чистый `HEAD`. Для установки использованы Python 3.14.4, pytest 9.2.0, Node 24.22.3, pnpm 10.34.9, Electron 45.0.0, Playwright 1.65.1. Прогоны выполнялись на EC2, не на машине владельца. Phase 4 не входит в задачу.

**Время live-прогонов (UTC), 2026-12-02:** CLI — 12:41 (прежний ключ) и 15:24 (новый ключ), `live_eval` — 12:48 (прежний ключ) и три подряд прогона 15:1x–15:2x (новый ключ), live Electron — 13:03 (прежний ключ) и 15:2x (новый ключ, 2.3 min). Ключ ротирован по решению владельца: старый сохранён локально как `zakapi.key.bak-*` (`0600`), новый лежит в `~/.harness/keys/zakapi.key` (`0600`) на рабочей машине и на EC2; значения не печатались. Маршрут `free/tencent/hy4-flash:free` отдавал HTTP 502; live-конфиг переведён на `mango367/deepseek-v4.1-flash-1017` (стабильный structured report). В live-тесте разрешён один ограниченный повтор на фикстуру при неструктурированном ответе модели; все утверждения применяются к финальной попытке, систематическая ошибка формата по-прежнему валит тест.

**Отпечаток набора исходников/тестов для сверки:** 525 файлов CLI/Desktop; SHA-256 `73ba346a0f57ebf1e4fe0b19b7ca326c349a3a434f821e20b422c39c9875a3fe` (сортированные пути, NUL и двоичный SHA-256 содержимого каждого файла; без документации, зависимостей и результатов сборки).

**Статус:** все гейты Phases 0–3 подтверждены на `amazon-kokoleka`, включая живой провайдер `https://api.zakapi.tech/v1`: CLI smoke, `live_eval` и нативное окно Electron с включённым Chromium sandbox. Loopback mock использовался только для детерминированных автотестов и явно отделён от live.

## Сопоставление плана и подтверждений

| Пункт | Реализация и проверка |
|---|---|
| `V3-P0-01` | `intake.py` возвращает `Question.from_dict` в класс; `test_intake.py` проверяет десериализацию. |
| `V3-P0-02` | `breakage_report.py`: без издателя `delivered=False` без увеличения счётчика ошибок доставки. `test_breakage_*` проверяют watchdog, journal-only и приоритет guard до JEV. |
| `V3-P0-03` | `project_intake.py` нормализует двоеточие в тексте, не ослабляя защиту путей; `test_project_intake.py`, `test_chat_repl_local_regressions.py`, `test_intake_cli.py` и `test_cli_full.py` проверяют CLI/REPL и careful intake. |
| `V3-P0-04` | Старые CLI-вызовы обновлены под `--mode careful\|ultra`; проверка отказа без режима сохранена. Отдельно подтверждены heartbeat, skills, memory, путь документа конфигурации. |
| `V3-P0-05` | `server_deps` отделяет 58 серверных случаев; локальные `ToolPort` тесты не скрыты маркером. Обе установки wheel и проверки Rust-профиля прогнаны, чтобы offline suite не пропускал их. |
| `V3-P1-00` | `bridge-contract.json` и проверки полноты в TS/Python; `test_http_clients.py` проверяет HTTP 200, запрет redirect и отрицательные 401/403/404/429/5xx. Внешний ключ — именованная запись `HARNESS_API_KEY` в файле, не голый ключ. |
| `V3-P1-01` | Python `snapshot.py`, `rollback.py`, `write_journal.py`, `cycle_cli.py` обслуживают snapshot/diff/rollback; Electron вызывает тот же CLI. `test_cycle_artifacts_cli.py` подтверждает stale-CAS, legacy diff, journaled rollback и отказ на повреждённых данных. Откат идёт к снимку до цикла; произвольный исторический `targetWriteSeq` явно отвергается, если версия файла не сохранена. |
| `V3-P1-02` | `sidecar.py` подключает `ResilientModel`, breaker и fallback, отбрасывая дублирующее событие usage. `test_provider_resilience.py` проверяет retry/fallback/breaker; subprocess-тест сверяет usage с реальными mock HTTP-вызовами. |
| `V3-P1-03` | `cycle_protocol.py`, TS `protocol.ts`/`normalizer.ts` и общий JSONL-корпус проверяют plan, question, review/triage и terminal transitions. Subprocess доказывает plan→revise→approve→question→permission→write. `test_cycle_integration.py` проверяет `waiting_review`, команду триажа, выполнение allowlisted проверки и её evidence до terminal; модули review/verification/arbiter также проверены `test_verification_loop`, `test_reviewer_context`, `test_arbiter`. |
| `V3-P1-04` | `subagent_registry.py` загружает `.harness/roles`, изолирует испорченные Markdown и использует встроенный fallback вне checkout; `desktop_workspace.py` применяет тот же валидатор при записи. `test_subagent_registry.py`, `test_desktop_workspace.py` и wheel smoke. |
| `V3-P1-05` | `cycle.py` — единственный писатель `active-cycles.json`, использует атомарную замену и ограниченный flock. Electron хранит только собственную историю закрытых циклов. `cycle ls` и `stop-all` проверены по nonce-привязанному запросу остановки без произвольных сигналов PID в `test_cycle_artifacts_cli.py`. |
| `V3-P1-06` | `workspace_capabilities` подключает сетевой gate, факты, skills и доверенные команды. `--trusted-mcp-file` подключает allowlisted Linux stdio по явному выбору владельца; отделён от HTTPS-проверки в Desktop. `diagnostics` и `cycle export` проверены по JSON и файлам; `test_mcp_stdio.py`, `test_mcp_safety.py`, `test_desktop_workspace.py` покрывают протокол, запреты и очистку. |
| `V3-P2-01` | `bridge.ts`, `store.ts`, `index.ts`, `supervisor.ts`, `sidecar-process.ts`: приватный TOML, нативный picker, типизированный probe, точечный stream stop, сохранение шагов, ожидание child close, приватная диагностика. `supervisor.test.ts` проверяет очередь >64 и другие папки; Electron E2E — реальные окно, IPC и shutdown. |
| `V3-P2-02` | `cycle/reducer.ts`, `cycle/store.tsx`, `CyclePanel`, `PlanCard`, `Composer`: реальные события/status вместо fake transport, план, сеть/лимит, Resume и steer. `phase2-real-cycle.test.tsx` и нативный E2E. |
| `V3-P2-03` | Renderer вызывает diff, rollback preview/apply, export, diagnostics, roles.save, commands list/preview и MCP probe. `phase2-cycle-artifacts.test.tsx`, `phase2-native-settings.test.tsx`, `bridge.test.ts`, нативный E2E и Python CAS-проверка. |
| `V3-P2-04` | Шесть настроек используют данные workspace в Electron; браузерный режим сохраняет fallback. Проверено `phase2-native-settings.test.tsx`, существующими `settings-*` и Chromium E2E. |
| `V3-P2-05` | Настройка URL/модели/файла и переключатель real mode. Settings, Diff и Rewind — отдельные lazy boundaries. `verify-build.mjs` отказывает при JS ≥500 000 байт. Максимум на проверенной сборке — **461 412 байт**. |
| `V3-P2-06` | `pnpm run test:e2e:electron`: реальное `_electron.launch` под Xvfb, реальный sidecar, только mock HTTP и автоматизация системных диалогов. Доказаны правка рабочего файла, diff/rollback/export/diagnostics, clean close и resume того же цикла; не Chromium preview. |
| `V3-P3-01` | Настоящий opt-in `live_eval` и CLI smoke исполнены против `https://api.zakapi.tech/v1` с внешним `0600` key_file на EC2. CLI вернул `SQWIDIX_LIVE_OK`, exit 0 (новый ключ: 15:24 UTC). `pytest -m live_eval` — **1 passed три раза подряд** с таймаутом 90 s и одним ограниченным повтором на фикстуру; token-бюджет 120k, проверки отчёта не ослаблены. |
| `V3-P3-02` | Нативный `@live` E2E прошёл дважды: **1 passed (1.2m)** на прежнем ключе и **1 passed (2.3m)** на новом, с включённым Chromium sandbox: живой провайдер, одна правка синтетического файла, артефакты и отдельный read-only pause/close/resume. Для запуска на EC2 создан постоянный узкий AppArmor-профиль `userns` (`/etc/apparmor.d/sqwidix-electron-userns`) только для бинарника Electron; SUID-хелпер убран из тестовой копии; `--no-sandbox` не использовался. После перезагрузки AppArmor профиль перезагружен и повторно проверен (`v45.0.0`, exit 0). |
| `V3-P3-03` | Этот отчёт фиксирует команды и результаты фаз 0–3. Скан по файлам, учтённым Git и не исключённым из рабочего дерева, не нашёл неклассифицированных токеноподобных совпадений. При буквальном поиске найдено 76 совпадений в 46 файлах: синтетические фикстуры и исторические логи тестов, не действующие ключи; буквальный ноль строк во всём дереве не заявляется. Нативный live E2E проверил отсутствие ключа и заголовков авторизации в export и `diagnostics.bundle`, а также права `0600` этих артефактов. Ключ перенесён на EC2 только в `~/.harness/keys/zakapi.key` (`0600`, вне checkout); его значение не выводилось и в документацию не попало. Дополнительно: сканирование реального session-каталога live CLI (11 файлов, 25 370 байт) и сгенерированного `diagnostics.bundle` (`0600`) на буквальное значение ключа дало **0 совпадений**. |

## Команды и наблюдаемые результаты

| Команда | Результат на EC2 |
|---|---|
| `pytest --collect-only -m server_deps -q` | 58 серверных случаев собраны. |
| `pytest -m 'not server_deps' -q --tb=short -rs` | **2335 passed, 1 skipped (`live_eval`), 58 deselected** после подключения CLI/MCP, проверки единственного usage на обращение к mock и интеграционного review/triage. |
| `pytest tests/test_self_install*.py -q` | **15 passed**. |
| `./scripts/check-docs` | **24** Markdown v0.0.2, **0** ошибок. Проверка не объявляется проверкой всего v0.0.3. |
| `python ./scripts/gen_secret_paths.py --check` | **Поправка 2026-12-02:** флаг `--check` в скрипте отсутствует; команда всегда перегенерировала TS/Rust-файлы и возвращала `0`. Это подтверждает синхронность на момент прогона (файлы записаны из `secret_paths.json`), но **не является независимой проверкой дрейфа**. Реальная проверка вынесена в `v0.0.4` (`V4-P0-04`). |
| `pytest -q tests/test_installed_package.py` | **2 passed**, core-only wheel и same-snapshot backend/dontdo wheels. |
| `pytest -q -rs tests/test_rust_profile_supervisor.py` | **21 passed** с отдельным `rustc` 1.93.1. Это не Tauri Phase 4. |
| `pytest -q tests/test_sidecar_http_subprocess.py ...` | В адресной выборке CLI/sidecar **194 passed, 1 ожидаемый live skip**. |
| `pytest -q tests/test_mcp_stdio.py tests/test_mcp_safety.py tests/test_desktop_workspace.py` | **65 passed**. |
| `pnpm run typecheck` | exit **0**. |
| `./node_modules/.bin/vitest run --no-file-parallelism` | **385 passed / 73 файла**; повторная адресная проверка stream/IPC — **34 passed**. После защиты от гонки закрытия старого sidecar перед resume повторно прошли typecheck, supervisor и нативный E2E. |
| `pnpm run build` | exit **0**, `build-verify: ok`; настройки, Diff и Rewind в отдельных чанках. |
| `pnpm run test:e2e` | **71 passed** на финальном снимке; ранний контрольный прогон выявил один сбой reflow. После исправления четыре сценария прокрутки отдельно дали **24 passed** (`pnpm exec playwright test e2e/chat-scroll.spec.ts --repeat-each=6 --workers=1`). |
| `xvfb-run -a pnpm run test:e2e:electron` | **1 passed**, в том числе после выноса общего helper close/resume. |
| Прямая проверка провайдера | `GET /v1/models` → **HTTP 200**, `POST /v1/chat/completions` → **HTTP 200** (bounded probe; ключ не печатался, тело не сохранялось). |
| `harness run --mode careful …` | Живой CLI: `SQWIDIX_LIVE_OK`, **exit 0**, реальный HTTP 200 от `/chat/completions`; первый ответ модели был не-JSON, сработал штатный retry. |
| `HARNESS_LIVE_CONFIG=… pytest -m live_eval` | **1 passed** (30.4 s) на `known_bug` и `clean_repo` с реальной моделью; прогон выполнен дважды подряд с одинаковым результатом после подъёма бюджета. |
| `HARNESS_E2E_LIVE=1 … pnpm run test:e2e:electron --grep '@live'` | **1 passed** (1.2 min): живой провайдер, sandbox, правка/артефакты, read-only pause и resume. Mock-ветка того же файла после правок прошла **1 passed** (6.3 s). |

### Расхождения с исходными аудитами

- `BUGS.md` и `CLI-READINESS.md` описывают старое состояние. Документ «КОНТРАКТ-ПОВЕДЕНИЯ» перенесён в `docs/harness`, не удалён. B1 guard уже был выше JEV: исправлена фикстура, не переставлены проверки. `test_port_surface.py` остался в offline-наборе.
- `PLAN.md` называет `App.tsx` для splitting. Фактические точки загрузки — `StudioShell`, `RightTabbedPane`, `CyclePanel`. `base_url`/`key_file` принадлежат TOML; IPC передаёт `baseUrl` и одноразовый идентификатор выбора, не содержимое ключа.
- Legacy map-манифест читается для diff, но **не** разрешает восстановить файлы без проверяемого журнала. Статус `connected` у Desktop MCP означает валидный HTTPS `initialize`; неподтверждённый workspace stdio не запускается. App-local persisted state и verified runtime registry — разные файлы.
- `harness/README.md` содержит старые имена wheel и ссылку на отсутствующий в рабочем дереве backend lock. Приёмка использовала фактически собранные `harness 0.1.0`, `swarmdeck 0.0.532`, `swarmdeck-dontdo 0.0.532`, а также `FastAPI 0.165.0`, `Pydantic 2.14.4`, `SQLAlchemy 2.1.9`, `aiosqlite 0.22.1` для backend smoke.
