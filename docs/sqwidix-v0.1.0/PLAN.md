# Sqwidix v0.1.0 — план развития (финальный после 2-го раунда ревью)

База: `v0.0.9` (`7b267d1`). Целевая ветка: `v0.1.0-work`.
План сформирован по итогам `v0.0.9` ([BENCHMARK-RESULTS.md](../sqwidix-v0.0.9/BENCHMARK-RESULTS.md)) и двух раундов ревью субагентов (`Runtime & Orchestrator Auditor`, `Benchmarks & Legacy Auditor`, `Client First-Run & Impatient`, `Client Accessibility & Maintainer`, `Critic General & Adversarial`, `Maintainer & Dead-Code Auditor`, `Adversarial Release & Parity Critic`).

## Убрать или упростить (лишнее, мёртвый код и дубли)

1. **Мёртвые slash-команды (`chat_repl.py`):** удалить `/compact` (в обоих REPL) и `/model` в `ServerChat._command`.
2. **Дубли и шум CLI (`harness/src/harness/cli.py`):** объединить `local init|doctor|run` с `init|doctor|run --offline` (либо оставить deprecated-алиасы с миграцией ~10 тестов), убрать `--task`, объединить `--intake` + `--auto-mode`, скрыть внутренние plumbing-команды (`parity`, `desktop-resources`, `execution-policy`, `plan`, `surfaces`, `sidecar`, `desktop-workspace`, `self-install`) через `argparse.SUPPRESS` (сохранив исполняемость для `test_installed_package.py:107-108`), обновить строки `"harness chat"`/`"harness>"` на `"sqwidix"`.
3. **Неиспользуемый параллельный движок в `model_orchestrator.py`:** вырезать `ModelOrchestrator`, `decompose()`, `HeuristicQualityGate`, `DictResolver`, `model_per_step()`, `suggest_workers()`; сохранить только `Complexity`/`estimate_complexity` (используется в `loop.py:68,300`), а в `test_model_orchestrator.py` оставить тесты на актуальный скоуп.
4. **Перегруз `ModelConnectionForm.tsx`:** сократить дисклеймер до 1 строки и спрятать `Wait window (s)` + 3 поля `Fallback` под спойлер `"Advanced / Reliability"`.
5. **Устаревшие ops-артефакты и мёртвый код:**
   - Архивировать/удалить `checks/real_scenario.py` (`REPO-01`, нет `hermesrooms`).
   - Удалить дубль `controller/autopilot.py` (каноническая копия — `deploy/harness-autopilot/controller.py`), устаревшие `deploy/harness-autopilot/controller.patch` и `deploy/game-autopilot/integration.patch`, а также Kokoleka-специфичные `deploy/crewai/`, `deploy/game-autopilot/`, `deploy/harness-autopilot/quarantine.json`.
   - В `harness/src/harness/mcp.py`: удалить неиспользуемые `network_mode`/`network_gate` (либо реально проверять) и мёртвый `clean_mcp_env` (либо подключить в `mcp_stdio.py`).
   - В `harness/src/harness/hooks.py`: переименовать нецензурный `zaebal_user_prompt_hook` / `[Z.A.E.B.A.L SELF-AUDIT TRIGGERED]` в `loop_guard_user_prompt_hook`, явно документировать статус `.harness/hooks.json` (или подключить в `HookEngine`).

---

## Фазы `v0.1.0`

### `V10-P0` — Инструменты, протокол, ключи и первый запуск
- **Поиск по содержимому и построчный `read` (`tools.py`, `actions.py`):**
  - Добавить явное действие `grep` / `search_text` (отдельно от BM25 `code_search`), с проверкой `self._protected`, `is_secret_read_denied`, `is_vcs_or_config_path`, `redact_text` и обёрткой `untrusted(...)`. Не добавлять `.svg`/`.md` в `_CODE_EXTS` (`code_search.py`), чтобы не вытеснять код при `max_files=250`.
  - В `read` (`tools.py:243-285`) добавить построчный режим (`start_line`/`end_line`) с **отдельным** ключом в `ReadTracker` `(path, "lines")`, чтобы byte/char и line режимы не пересекались и не ставили ложный `full_read=True`.
- **Нормализация плоского `finish` (`loop.py:90-116`):**
  - Разрешать плоские параметры **строго только для `finish`** (когда `"params"` отсутствует или `{}` и лишние поля `<= set(spec.required) | set(spec.optional)`), не ослабляя `write`, `spawn` и `mcp_call`.
- **Единый формат ключей `SQWIDIX_API_KEY=` + первый запуск:**
  - Поддержать `SQWIDIX_API_KEY=` наравне с legacy `HARNESS_*` ключом в `config.py:read_secret_file`, `model.py:81` (`HttpModel.__init__`), `test_roles_eval_benchmark.py:119` и Desktop (`bridge.ts:93`, `model-credentials.ts:75`, `store.rs:117`, `sidecar-process.ts:162`); наличие обоих ключей в одном файле должно давать `ConfigError`.
  - Обновить дефолт `ModelConfig.model` (`config.py:28`), добавить настройку `[model]` в `sqwidix init`, явную диагностику `401`/`404`/`ConnectionRefusedError` в `HttpModel.check()`, дефолт `--mode careful` и `--wait-window 15.0`с в `sqwidix run`, убрать скрытое урезание инструментов `project_only = True` в `cli.py:536,566`.
- **Срочный баг-фикс `skills_progressive.py:63` и `mcp_stdio.py:259`:**
  - Определить `LOGGER = logging.getLogger(__name__)` в `skills_progressive.py` (сейчас `NameError` на дубликатах скиллов).
  - Добавить опциональный `arguments: dict[str, Any]` в `ActionSpec("mcp_call")`, `McpGate.call_tool` и `mcp_stdio.py:259-261` (сейчас зашит `{}`).

### `V10-P1` — Ограниченная конкурентность и стабильность бэкенда
- **Ограничение потоков в `ChildManager._run_batch` (`children.py:253-255`):**
  - Подключить `threading.BoundedSemaphore` (`ConcurrencyLimiter`) для reader/worktree потоков; покрыть тестами (потолок активных потоков, сериализация writer-детей без `worktree`, освобождение слотов при отмене/исключении).
- **Укрепление `backend/swarmdeck/services/`:**
  - `harness_runtime.py:177`: обернуть разбор `prompt_bundle_id` в `try ... except (KeyError, TypeError, ValueError): raise InvalidLaunch(...)`; заменить строковую классификацию `BindingError` (`214-219`) на типизированные коды.
  - `harness_control.py:65,82,146-154,171-179,203-204`: добавить проверку `if run is None`, перехват `(TimeoutError, CancelledError, RuntimeError)` в `_Bridge._call`, early-return при пустых `override_ids` в `SteerBridge.applied` и `LOGGER.debug` в `EventBridge.emit`.
  - `harness_autopilot_status.py:4,35-41`: убрать устаревшую ссылку на `deploy/harness-autopilot-status`, различать missing/corrupt JSON и клампить `age >= 0`.

### `V10-P2` — Сценарии `REPO-04` / `REPO-06` и live-eval
- **`REPO-04` (`backend/swarmdeck/runtime/code_action.py:136-139`):**
  - Выполнять **pre-probe `unshare --net -- true`** до запуска недоверенного кода (не по `exit_code`/`stderr` ребёнка, чтобы исключить спуфинг и двойной запуск); честно выставлять `network_disabled=False` при отсутствии `network_namespace`.
- **`REPO-06` (`harness/src/harness/live_provider.py:10-11`, `test_roles_eval_benchmark.py:101-133`):**
  - Обновить `LIVE_MODEL` на актуальную бесплатную модель с сохранением строгого `https://` allowlist; унифицировать `SQWIDIX_LIVE_CONFIG` в сообщениях об ошибках (`110,124`).

### `V10-P3` — Desktop UX/A11y, E2E-паритет и рефакторинг
- **Desktop UX & A11y (`harness-app/`):**
  - `ModelConnectionForm.tsx`: пресеты провайдеров (Ollama, LM Studio, OpenAI, OpenRouter), спойлер `"Advanced / Reliability"`, `fallbackModelKeyId` (без утечки сырого пути `fallbackKeyFile` в `modelSummary`), проверка `Model ID` в теле `/models` в `model.test` (`bridge.ts` + `bridge.rs`).
  - `StatusCard.tsx`: добавить `.cy-*` CSS-классы с `min-height: 44px` и `:focus-visible`, локализовать `"passed"`, `activeCycle.state`, `"$... (estimated)"`, `"Not tracked"`, `"cache hit: n/a"`, добавить `aria-controls` и `role="list"`.
  - `src-tauri/src/lib.rs:307-310`: реализовать `native_unlock` вне Linux (или выровнять контракт с Electron).
- **E2E-паритет:**
  - `e2e-tauri/cycle-real-sidecar.mjs`: добавить `401/503` и `429` (`provider.retry`, `model-wait-banner`, отмена).
  - Оба E2E (`e2e-tauri/` и `e2e-electron/`): добавить тесты `provider.fallback` и `child.started`/`child.finished` в UI.
- **Поддерживаемость и брендинг:**
  - Разбить `cli.py` (2393 строки) и `chat_repl.py` (1184 строки) на подмодули с реэкспортом публичных символов и относительными импортами (`from .`); убрать дубль `ALLOWED_PRESETS` в `tui/__init__.py:27,32`; обновить `surfaces.py` и `skills_marketplace.py` (`DEFAULT_REGISTRY_URL`, `~/.cache/sqwidix/skills`, `User-Agent`).
  - Массовый перевод 111 файлов `harness/src/harness/` отложен на после `v0.1.0`.

### `V10-P4` — Приёмка и релиз `v0.1.0`
- Повторный полный прогон `CAN-01..03`, `REPO-02..06`, `[model]+[model.mini]`, `Hermes CLI`, `Gemini CLI` → `BENCHMARK-RESULTS.md`.
- Bump `0.1.0` в 6 файлах, полная матрица на `amazon-kokoleka`, 4 guards, зелёные `acceptance.yml`, `nightly.yml` и `release-desktop.yml`.
