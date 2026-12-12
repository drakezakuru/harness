# 0.1.4.0.2 — декомпозиция фаз, волны и брифы субагентов

Источник: `PLAN.md` (9 пунктов, решения владельца — «take»). База — вершина `v0.1.4.0-work`
(`007fbe5`, код 0.1.4.0.1). Внутренняя semver — `0.1.6`, тег — `v0.1.4.0.2`
(release-workflow: `v0.1.4.0.N` ↔ `0.1.(4+N)`). Публикация — отдельное решение владельца.

## 0.1. Обозначения

- **Зона** — один субагент, одна ветка `impl/0.1.4.0.2-<зона>`, один worktree, один набор файлов.
- **Волна** — 1–3 зоны параллельно; merge последовательный, после каждого — целевые тесты.
- **Фаза** — группа зон по теме: P1 (плагины), R1 (recipes), C1 (cycle), B1 (benchmark), D1 (гейт).
- **A20** — бюджет только `seconds`/`steps`/`cycles`; `tokens`/`max_kb`/`context_kb` запрещены
  в конфиге, CLI и промптах. Числа в отчётах — только машинные.

## 0.2. Правила версии

1. Код — MIT/Apache-2.0/BSD; AGPL/FSL/GPL — только UX-чтение, без копирования кода/фрагментов.
2. Секреты не логировать; ключи только в файлах `0600` вне git; значения MCP-заголовков не
   попадают в `plugins list/inspect`, журнал и ошибки.
3. Полные сьюты — только `amazon-kokoleka`/GitHub Actions; локально — целевые тесты.
4. Публикация релиза, новые платные квоты/маршруты — стоп-точки владельца.
5. Тег и Draft Release — часть DoD; вложение проверяется независимо (sha256/cosign/версии/docs).
6. Никаких новых автоматизаций; артефакты зон — только в своих worktree.

## 1. Покрытие пунктов плана (9/9)

| Пункт | Что делаем | Зона |
|---|---|---|
| S133-06 | Манифест плагина, ID/wildcard/минус, встроенные защищённые, точки расширения (tool-call, prompt, actions) | P1-CORE |
| S138-01 | `engines` в манифесте внешнего набора, проверка совместимости, exact-version exemption | P1-CORE (механизм), P2-VIEW (показ), P3-CAP (пакеты) |
| S138-02 | `sqwidix plugins list/enable/disable/inspect` поверх MCP/hooks/commands/skills, без сети и установки кода | P2-VIEW |
| S138-03 | Capability-манифест (`tools.override`, `network.egress`, `fs.write`, `hooks.install`), consent-гейт, fail-closed | P3-CAP |
| S138-04 | Общий индекс расширений: kind/version/engines/icon, HTTPS-only, sha256, без cross-origin | P4-INDEX (+ CLI в P2-VIEW) |
| S139-07 | Формат плагин-пакета: манифест + несколько компонентов, установка с SHA-256 | P3-CAP |
| S133-13 | Cycle simple по умолчанию: снапшот на шаг + `/undo`/`/redo`; advanced-профиль сохраняет registry/ledger/rollback/rewind/export | C1-CYCLE |
| S134-09 | Recipe YAML: parameters, extensions, settings, retry, deeplink | R1-REC |
| S135-18 | Benchmark правки кода: стаб, тесты, второй шанс, Docker/netns (явный отказ), свой фикстурный набор | B1-BENCH |

## 2. Фазы, зоны и волны

### 2.1. Сводка фаз

| Фаза | Зоны | Зависимости | Риск |
|---|---|---|---|
| P1 | P1-CORE, P2-VIEW, P3-CAP, P4-INDEX | P1-CORE → P2/P3; P3 → P4 | medium |
| R1 | R1-REC | P1-CORE (проверка extensions) | medium |
| C1 | C1-CYCLE | — | high |
| B1 | B1-BENCH | — | medium |
| D1 | оператор гейта | все зоны слиты | — |

### 2.2. План волн

| Волна | Зоны | Почему вместе |
|---|---|---|
| W1 | P1-CORE ∥ B1-BENCH | P1 — фундамент плагинов; B1 не трогает `harness/src`, полностью в `checks/` |
| W2 | R1-REC ∥ C1-CYCLE ∥ P3-CAP | R1 и C1 трогают `cli.py`/`config.py`, но в разных зонах волны **не пересекаются файлами** (см. 3.2); P3 — только новые модули + `skills_archive.py` |
| W3 | P2-VIEW ∥ P4-INDEX | P2 — CLI/store/discovery; P4 — библиотека индекса (`skills_marketplace.py`), без CLI |
| W4 | P2-VIEW (финал) + P4-CLI | если P4 не успела добавить `plugins search/install` — отдельный малый коммит в той же ветке после merge P2; допускается W4 как одна зона |
| W5 | D1 | полный гейт, тег, Draft, проверка |

Правило merge: после каждой зоны — её целевые тесты + `test_phase_m_architecture` + guard'ы;
конфликт `cli.py`/`config.py` разрешает интегратор (не субагент), с повторным прогоном затронутых
наборов. Если зона падает — зависимые зоны ждут; версия не начинается заново.

## 3. Фаза P1 — плагины

### 3.1. Цель и пункты

Единая модель расширений: манифест, включение/отключение, совместимость, точки расширения,
просмотр, capabilities и установка пакетов. Внешний код не загружается — только данные/манифесты;
это сознательное ограничение версии (локальные каталоги и код-плагины — позже).

### 3.2. Зоны файлов P1

| Зона | Владеет файлами | Не трогает |
|---|---|---|
| P1-CORE | `harness/src/harness/plugins.py` (новый), `loop.py`, `tools.py`, `actions.py`, `harness/tests/test_plugins_core.py`, `test_plugins_engines.py` | `cli.py`, `config.py`, `skills_marketplace.py`, `checks/` |
| P2-VIEW | `cli.py`, `cli_parser.py`, `plugins_store.py` (новый), `plugin_discovery.py` (новый), `config.py`, `commands.py`, `mcp_stdio.py`, `skills.py`, `harness/tests/test_plugins_cli.py`, `test_plugins_discovery.py` | `loop.py`, `plugins.py`, `skills_marketplace.py` |
| P3-CAP | `plugin_capabilities.py` (новый), `plugin_package.py` (новый), `skills_archive.py`, `harness/tests/test_plugin_capabilities.py`, `test_plugin_package.py` | `cli.py`, `config.py`, `skills_marketplace.py` |
| P4-INDEX | `skills_marketplace.py`, `extension_index.py` (новый), `harness/tests/test_extension_index.py` | `cli.py` (CLI-часть — P2-VIEW после merge) |

### 3.3. S133-06: манифест, реестр, включение

**Модель** (`plugins.py`):

```python
@dataclass(frozen=True)
class PluginManifest:
    id: str                 # ^[a-z0-9][a-z0-9._-]{0,63}$
    name: str
    version: str            # X.Y.Z (три числовых компонента)
    kind: str = "plugin"    # plugin|skills|commands|hooks|mcp|package
    engines: str = ""       # спецификатор, см. 3.4
    capabilities: tuple[str, ...] = ()
    builtin: bool = False
    disable_allowed: bool = True
```

- Неизвестные ключи манифеста — ошибка (`plugin_manifest_invalid`), не игнорировать.
- Встроенные: `builtin.policy`, `builtin.redaction` (`builtin=True`, `disable_allowed=False`).
  Они всегда включены; `disable` возвращает `plugin_protected` и не пишет store.
- Дубликат `id` в реестре — ошибка загрузки (fail-closed).

**Включение/отключение** — список паттернов (`id` или glob `*`/`?`), последний совпавший
побеждает; `-` перед паттерном выключает. По умолчанию всё включено (обратная совместимость
существующих MCP/commands/skills); встроенные игнорируют паттерны.

```toml
# .harness/plugins.toml (store; пишет P2-VIEW)
enabled = ["*", "-experimental.*"]
```

`resolve_enabled(manifests, patterns) -> dict[id, bool]` — чистая функция, тестируется без FS.

**Точки расширения** (`PluginRegistry`):

1. `wrap_tool_call(name, args, call_next)` — цепочка middleware в порядке `id`; плагин может
   изменить args, вернуть `ToolResult` (deny) или вызвать `call_next`. Исключение плагина —
   fail-closed: инструмент не выполняется, событие `plugin_error` (имя плагина, тип ошибки,
   без секретов). Встроенные политика/redaction стоят первыми и не могут быть обойдены.
2. `transform_prompt(prompt, context)` — цепочка трансформаций системного промпта перед вызовом
   модели; результат ограничен по длине (не «КБ-лимит» пользователя, а защита от роста), порядок
   стабилен.
3. `register_actions(catalog)` — добавление action-спек в каталог действий; конфликт имени —
   ошибка, встроенные действия не перекрываются.

Wiring: `Deps`/`loop` получают `registry: PluginRegistry | None`; по умолчанию
`PluginRegistry.builtin()` (пустые хуки). Внешние манифесты пока не исполняют код — реестр
расширяется программно; это фиксируется в docs.

**Проверки P1-CORE**

- манифест: slug/version/kind/capabilities, неизвестный ключ, дубликат id;
- `resolve_enabled`: wildcard, минус, порядок, builtins, пустой список;
- `wrap_tool_call`: порядок, изменение args, deny, исключение → fail-closed, builtin first;
- `transform_prompt`: порядок, детерминизм, пустой результат;
- `register_actions`: добавление, конфликт, builtin protection;
- `test_phase_m_architecture` не ломается (новый модуль — ядро, без продуктовых импортов).

### 3.4. S138-01: engines

`EnginesSpec.parse(text)` поддерживает: `*`, `>=X.Y.Z`, `>`, `<=`, `<`, `=`, `==`, `!=`,
через запятую/пробел (AND). Неизвестный синтаксис — `plugin_engines_invalid`.
`check(manifest, current=harness.__version__)`:

- пустой `engines` у **пакета** — ошибка (для внешних пакетов обязательно); у legacy-набора
  (standalone sidecar) допустим, трактуется как `*`;
- несовпадение — `plugin_engines_incompatible` с текущей/требуемой версией;
- `exempt = ["0.1.6"]` в манифесте — точное исключение: версия разрешена, событие
  `plugin_engines_exempt` (без молчаливого обхода).

Тесты: все операторы, границы, мусор, exemption, пустой engines, реальная `__version__`.

### 3.5. P2-VIEW: `sqwidix plugins`

Команды (без сети, без установки кода):

```bash
sqwidix plugins list [--json]
sqwidix plugins enable <id|glob>
sqwidix plugins disable <id|glob>
sqwidix plugins inspect <id> [--json]
```

`list`: `id`, `type` (skill/command/hook/mcp/plugin), `enabled`, `version`, `engines`, `sha256`,
`path`, `source`; сортировка по id; `--json` — стабильная схема. Секреты (env/headers) не
печатаются — только имена.

`inspect`: манифест, capabilities, engines-статус, компоненты, sha256, путь, причина
включённости (`default`/`pattern`/`builtin`), для MCP — только `header_names`.

Store: `.harness/plugins.toml` (atomic write, project-scope). Права: файл не секретный, но не
следует за symlink; при ошибке — не менять. `enable/disable` builtin → exit 2 `plugin_protected`.

Discovery (`plugin_discovery.py`) — только чтение:

- skills: `skills-index.json` + каталоги скиллов (глобальный/проектный), id = имя скилла;
- commands: `.harness/commands/*.md`, id = stem, sha256 файла;
- hooks: `.harness/hooks.json`, id = имя хука, sha256 файла;
- mcp: `.harness/mcp.json` (или `--trusted-mcp-file`), id = имя сервера, sha256 файла;
- sidecar-манифест набора: `<dir>/plugin.json` (опционально) — id/version/engines/capabilities.

Фильтрация путей: symlink и секретные пути (`secret_paths.py`) не индексируются; ошибки чтения —
`plugin_discovery_error`, не падение CLI.

Runtime-гейт: `commands.load_project_commands`, `mcp_stdio.load_trusted_mcp_file`, `skills`
пропускают отключённые id; hooks показываются в списке, runtime-хуки регистрируются кодом, поэтому
для них гейт — только store/статус (честно в docs).

Тесты: парсинг store, wildcard/минус, builtin protection, list/inspect JSON, отсутствие секретов,
discovery каждого типа, symlink/secret skip, гейт загрузчиков.

### 3.6. P3-CAP: capabilities и пакеты

**Capabilities** (`plugin_capabilities.py`): допустимые ids — ровно
`tools.override`, `network.egress`, `fs.write`, `hooks.install`. Неизвестная capability —
`capability_unknown`, установка отклоняется (fail-closed). Consent-гейт:

```bash
sqwidix plugins install <index-entry|file> --consent "tools.override,fs.write"
```

CLI-часть добавит P2-VIEW (после merge P3); библиотека принимает `consent: tuple[str,...]`.
Consent обязан покрывать все capabilities пакета; иначе `capability_consent_required` с точным
списком. Согласие привязано к `sha256` пакета и пишется в `.harness/plugin-consents.json` (`0600`,
atomic): `{id, sha256, capabilities, granted_at}`. Повторная установка с другим sha — новое
согласие.

**Формат пакета** (`plugin_package.py`, S139-07): zip/tar.gz, в корне `plugin.json`:

```json
{
  "name": "example-pack",
  "version": "1.0.0",
  "description": "…",
  "engines": {"sqwidix": ">=0.1.6 <0.2.0"},
  "capabilities": ["fs.write"],
  "components": {
    "skills": ["skills/a/SKILL.md"],
    "commands": ["commands/build.md"],
    "mcp": "mcp.json",
    "hooks": "hooks.json"
  }
}
```

Проверки: safe-path (без `..`, абсолютных, symlink), лимиты размера/числа файлов, `sha256`
архива обязателен и сверяется, компоненты существуют и внутри архива, дубликат id — отказ,
`engines` обязателен и проверяется, capabilities/consent — до записи. Установка: staging →
atomic move в `project` (`<workspace>/.harness/plugins/<id>/`) или `global`
(`~/.config/sqwidix/plugins/<id>/`); в `skills-index.json`/`plugins-index.json` пишется запись
с sha256. Отключение пакета — через store (P2), файлы не удаляются автоматически.

Тесты: валидный пакет (оба scope), неверный sha, traversal/absolute/symlink, лимиты, дубликат,
неизвестная capability, отсутствующий engines, consent missing/partial, повтор с новым sha,
атомарность при ошибке (следов нет), секреты в env/headers не попадают в отчёт.

### 3.7. P4-INDEX: общий индекс расширений

Расширить модель индекса (обратная совместимость: отсутствие `kind` → `skill`):

```json
{"name":"...","kind":"skill|mcp|hook|command|plugin","version":"1.2.3",
 "engines":">=0.1.6 <0.2.0","sha256":"...","archive":"...","url":"...","icon":"icon.svg", "...": "..."}
```

Правила: HTTPS-only (localhost — тесты), sha256 обязателен для установки любого kind, URL
компонентов — относительные от реестра или тот же origin; cross-origin и `http` — отказ;
`icon` — только относительный безопасный путь, не загружается автоматически. Установка
маршрутизируется: `skill` → существующий путь; `plugin` → `plugin_package`; `mcp`/`hook`/`command`
→ одиночный файл с consent. `fetch_marketplace_index` принимает смешанный индекс, старые поля
сохраняются.

CLI `sqwidix plugins search <query>` и `sqwidix plugins install <name>` добавляет P2-VIEW после
merge P4 (W4): поиск по name/description/tags, установка по kind, `--scope project|global`,
`--consent`, `--json`; без сети при `list/enable/disable/inspect`.

Тесты: смешанный индекс, backward compat, kind routing, относительный/чужой origin, http,
отсутствие sha256, icon traversal, установка skill/package, ошибки без частичных файлов.

## 4. Фаза R1 — recipes (S134-09)

### 4.1. Формат

```yaml
version: 1
title: "Починить тесты"
description: "Короткое описание"
parameters:
  - name: module
    required: true
    description: "имя модуля"
extensions: ["skill:python-tests", "mcp:pytest"]
settings:
  model: "fast"          # имя профиля, не секрет
  permission_mode: "careful"
  max_steps: 20          # 1..500
  max_seconds: 900       # 60..86400
retry:
  max_retries: 1         # 0..5
  timeout_s: 300         # 1..3600
  success_check: "shell:pytest -q"
  on_failure: "stop"     # stop|continue|retry
prompt: |
  Исправь модуль {{ module }} и покажи diff.
deeplink: true
```

`settings.tokens`, `max_kb`, `context_kb` и любые неизвестные ключи — ошибка (A20).
`success_check` — только `shell:<команда>` из allowlist (`pytest`, `python -m pytest`,
`ruff`, `mypy`; без `;`, `|`, `&&`, подстановок); ошибка — `recipe_check_rejected`.

### 4.2. Парсер YAML

Строгий подмножество-парсер (`recipe_yaml.py`), без зависимостей: отступы, mapping, list,
скаляры, quoted strings, block `|`/`>`, комментарии; лимиты файла 256 КиБ, глубина 16, ключ
≤128; запрещены anchors/aliases/tags/multi-doc/flow-map/бинарные значения/дубликаты ключей —
`recipe_yaml_unsupported` с номером строки. YAML 1.2 — надмножество JSON: JSON-файл тоже валиден.

### 4.3. CLI и запуск

```bash
sqwidix recipe validate FILE [--json]
sqwidix recipe render FILE --param module=core
sqwidix recipe run FILE --param module=core [--max-steps N] [--max-seconds N]
sqwidix recipe deeplink FILE --param module=core
```

- `render` — однократная подстановка `{{ name }}`; неизвестный параметр/пропущенный required —
  ошибка; никакой shell-интерполяции.
- `run` — переиспользует существующий headless-путь запуска (тот же провайдер/маршрут, без новых
  квот); `settings` → limits (`seconds`/`steps`), `permission_mode` — если поддерживается;
  `extensions` проверяются через P1-реестр (`disabled`/неизвестный id → ошибка до запуска).
- retry: до `max_retries+1` попыток; `success_check` выполняется `run_bounded` с `timeout_s`;
  `on_failure=retry` — повтор, `continue` — успех с пометкой, `stop` — остановка; события
  `recipe_started`, `recipe_retry`, `recipe_finished` (без промпта/секретов).
- deeplink: `sqwidix://recipe/run?file=<relative>&param.module=core`; `file` — только внутри
  workspace (иначе `recipe_path_rejected`); round-trip emit/parse.

### 4.4. Проверки R1

Парсер (все конструкции/лимиты/ошибки), схема (каждый ключ, A20-запреты), подстановка,
deeplink round-trip и path rejection, retry с фейковым раннером (0/1/2 попытки, каждый
`on_failure`), extensions missing/disabled, `validate --json` стабилен, запуск не создаёт новых
маршрутов/квот.

## 5. Фаза C1 — упрощение cycle (S133-13)

### 5.1. Профили

`[cycle] profile = "simple" | "advanced"` (strict; default `simple`). CLI-флаг
`--cycle-profile` перекрывает конфиг на один запуск.

- **simple**: снапшот рабочей папки на шаг (best effort, ошибка снапшота не роняет шаг, событие
  `snapshot_failed`), `/undo` — откат к предыдущему шагу, `/redo` — вперёд; реестр циклов,
  ledger, rollback/rewind/export не используются; состояние сессии пишется атомарно.
- **advanced**: текущее поведение без изменений — CycleStore, ledger, rollback, rewind, export.

`/undo`/`/redo`: только в интерактивном CLI/TUI; на границе сессии — отказ
`undo_unavailable`; конфликт/грязное дерево — явная ошибка без тихой перезаписи; после undo
redo-стек ограничен (память/время, не токены).

### 5.2. Файлы и тесты

`cycle.py`, `cycle_cli.py`, `snapshot.py`, `rewind.py`, `rollback.py`, `cli.py`,
`cli_parser.py`, `tui/chat_repl.py`, `config.py`, `sidecar.py`; тесты
`test_cycle_profiles.py`, `test_undo_redo.py`, правки существующих cycle-тестов.

Проверки: simple не создаёт cycle-запись/ledger; снапшот на каждый шаг; undo/redo (1/2/0 шагов,
граница, ошибка снапшота); advanced-регрессия (registry/ledger/rollback/rewind/export);
конфиг strict; `--cycle-profile`; отсутствие удаления данных и модулей.

Риск high: сначала тесты профилей, затем минимальные изменения; при конфликте с существующими
тестами — не ослаблять проверки, а адаптировать поведение.

## 6. Фаза B1 — benchmark правки кода (S135-18)

### 6.1. Фикстура

`checks/fixtures/code-edit/` — маленький Python-проект (без внешних зависимостей): `calc.py`
со стабами (`add`, `mul`, `parse_int`), `test_calc.py` с падающими тестами, `README`. Свой набор,
не копия aider. Ожидаемое исправление — только `calc.py`.

### 6.2. Сценарий

`checks/code_edit.py`:

1. `prepare` — копия фикстуры в workdir, `git init`/commit, прогон тестов (должны падать).
2. `run` — harness CLI с промптом «исправь, чтобы тесты прошли» (лимиты — время/шаги).
3. `evaluate` — тесты; если упали — **второй шанс**: вывод тестов добавляется в follow-up,
   одна повторная попытка; фиксируются `attempts`, `tests_initial`, `tests_final`.
4. `sandbox`: `local` (по умолчанию) или `docker` (`--network none`, non-root, read-only root
   кроме workdir); Docker недоступен — `sandbox_unavailable` (явный skip, без тихого fallback).
5. diff-guard: изменены только разрешённые файлы (`calc.py`); иначе `unexpected_changes`.

Интеграция: `checks/corpus.py` — сценарий `EDIT-01`, артефакт = тесты зелёные + diff-guard;
`checks/run_corpus.sh` принимает `--scenario EDIT-01`; `result.json` — новые поля, старые не
ломаются.

### 6.3. Проверки B1

Фикстура падает до/зеленеет после эталонной правки; prepare/evaluate; второй шанс (fake CLI:
провал→успех, провал→провал); `sandbox_unavailable`; diff-guard; парсинг отчёта; отсутствие
сетевых вызовов в local; лицензии/секреты не появляются.

## 7. Фаза D1 — гейт версии 0.1.4.0.2

### 7.1. Условия входа

Все зоны W1–W4 слиты в `v0.1.4.0-work`; целевые тесты, `test_phase_m_architecture` и четыре
guard'а зелёные; worktree'ы чистые.

### 7.2. Шаги

1. Версия `0.1.6`: `harness/pyproject.toml`, `harness/src/harness/__init__.py`,
   `harness-app/package.json`, `Cargo.toml`/`Cargo.lock`, `tauri.conf.json`,
   `Sqwidix.appdata.xml`, `CHANGELOG.md`; `scripts/check-docs` — каталог
   `sqwidix-v0.1.4.0.2` в `DOC_RULES`.
2. Полный сьют на стенде (`gate-src` на финальном SHA): Python + harness-app vitest/typecheck
   (матрица).
3. Корпус CAN-01..03 × model/model+mini (6/6 finish) + новый `EDIT-01` (1 прогон, второй шанс,
   sandbox local; Docker — если доступен, иначе явный skip).
4. Матрица 10/10 (`MATRIX-FINAL rc=0`).
5. Четыре guard'а; `acceptance.yml` + `nightly.yml` на финальном SHA.
6. `ACCEPTANCE-EVIDENCE.md` (машинные числа), `USER-GUIDE.md` (plugins/recipes/cycle/benchmark),
   `WORK.md` (волны/зоны/журнал).
7. Аннотированный тег `v0.1.4.0.2` на docs-коммит (diff с гейт-SHA — только docs), push.
8. Draft Release: 18 вложений, `sha256sum --check --strict` 14/14, cosign identity
   `.../release-desktop.yml@refs/tags/v0.1.4.0.2`, DEB/AppStream `0.1.6`, AppImage x86-64/AArch64,
   docs = тег. Публикация не выполняется.

### 7.3. DoD

9/9 пунктов покрыты и слиты; все проверки 7.2 зелёные; тег и проверенный Draft; очередь
обновлена; публикация — отдельное решение владельца.

## 8. Риски и открытые вопросы

### 8.1. Общие риски

| Риск | Митигация |
|---|---|
| Cycle simple ломает advanced/восстановление | профильные тесты до кода; advanced-регрессия; не удалять модули |
| Path traversal/symlink в пакетах | safe-path + staging + атомарный move; тесты на атаки |
| Cross-origin в индексе | проверка origin после redirect; только относительные URL |
| YAML-парсер принимает лишнее | strict subset, явные `unsupported`, лимиты, fuzz-подобные тесты |
| Конфликты `cli.py`/`config.py` | волны разведены; интегратор мержит после зон; целевые прогоны |
| Секреты в `plugins inspect` | только имена env/headers; тест на отсутствие значений |
| Scope creep (код-плагины) | версия только данные/манифесты; локальные каталоги/код — позже |

### 8.2. Открытые вопросы (рекомендации, не блокируют)

- **Q1** default enablement: всё включено, кроме явно выключенного (обратная совместимость).
- **Q2** store: только project `.harness/plugins.toml`; global — позже.
- **Q3** манифест пакета: ровно `plugin.json` в корне; `.sqwidix-plugin/` — не поддерживаем.
- **Q4** recipes `run`: только существующий headless-путь; новых провайдеров/квот нет.
- **Q5** cycle: simple по умолчанию, advanced — опция; данные не удаляются.
- **Q6** benchmark: `EDIT-01` в корпусе — дополнительный сценарий, KPI CAN-01..03 не меняются.
- **Q7** capabilities: до появления загрузки внешнего кода — проверка манифеста + consent;
  исполнение гарантируется только для встроенных точек расширения.

## 9. Брифы субагентам

Общие правила для всех брифов: работай в своём worktree/ветке; не трогай чужие файлы; A20;
секреты не логируй; коммит `feat(0.1.4.0.2): <зона> — ...`; в отчёте — что/где/чем/результат,
машинные числа тестов; не пуш в main; не публикуй релизы; не создавай автоматизаций.

### 9.1. P1-CORE

> Реализуй S133-06 и механизм S138-01 по §3.3–3.4 PHASES.md: `plugins.py` (манифест,
> builtin policy/redaction, `resolve_enabled`, `EnginesSpec`, `PluginRegistry` с wrap_tool_call/
> transform_prompt/register_actions), wiring в `loop.py`/`tools.py`/`actions.py`. Тесты:
> `test_plugins_core.py`, `test_plugins_engines.py` — минимум 25 кейсов, включая fail-closed и
> builtin protection. Не трогай `cli.py`/`config.py`. Целевой прогон:
> `PYTHONPATH=harness/src uv run --python 3.14 --with pytest python -m pytest harness/tests/test_plugins_core.py harness/tests/test_plugins_engines.py harness/tests/test_phase_m_architecture.py -q`.

### 9.2. B1-BENCH

> Реализуй S135-18 по §6: фикстура `checks/fixtures/code-edit/`, `checks/code_edit.py`
> (prepare/run/evaluate, второй шанс, sandbox local|docker с явным `sandbox_unavailable`,
> diff-guard), интеграция `EDIT-01` в `checks/corpus.py`/`run_corpus.sh`, тесты
> `harness/tests/test_code_edit_scenario.py`. Свой фикстурный набор, без копирования aider.
> Проверь локально prepare/evaluate на фикстуре (без модели), затем один smoke с fake CLI.

### 9.3. R1-REC

> Реализуй S134-09 по §4: `recipe_yaml.py` (strict subset, лимиты, ошибки с номерами строк),
> `recipes.py` (схема, параметры, extensions, settings, retry, deeplink), CLI `recipe
> validate/render/run/deeplink` в `cli.py`/`cli_parser.py`, конфиг при необходимости. `run`
> переиспользует существующий headless-путь; A20 — `tokens` отвергается. Расширения проверяй
> через `plugins` из P1 (если merge ещё не было — через импорт с graceful ошибкой, интегратор
> поправит). Тесты: `test_recipe_yaml.py`, `test_recipes.py`.

### 9.4. C1-CYCLE

> Реализуй S133-13 по §5: `[cycle].profile` simple|advanced (default simple), снапшот на шаг
> best effort, `/undo`/`/redo` в CLI/TUI, advanced сохраняет registry/ledger/rollback/rewind/
> export. Не удаляй модули и данные. Тесты `test_cycle_profiles.py`, `test_undo_redo.py` +
> регрессия существующих cycle-тестов. Риск high: сначала тесты, потом минимальные изменения;
> при конфликте поведения — отчёт интегратору, не ослабляй проверки.

### 9.5. P3-CAP

> Реализуй S138-03 + S139-07 по §3.6: `plugin_capabilities.py` (4 capability ids, unknown →
> fail-closed, consent store `0600`), `plugin_package.py` (zip/tar.gz, `plugin.json`, safe-path,
> лимиты, sha256, engines, компоненты skills/commands/mcp/hooks, staging → atomic move,
> project/global). Расширь `skills_archive.py` только если нужно переиспользовать валидаторы.
> CLI не трогай (его добавит P2). Тесты: `test_plugin_capabilities.py`, `test_plugin_package.py`.

### 9.6. P2-VIEW

> Реализуй S138-02 по §3.5: `plugins_store.py` (`.harness/plugins.toml`, atomic, без symlink),
> `plugin_discovery.py` (skills/commands/hooks/mcp + sidecar manifest, sha256, без сети),
> `sqwidix plugins list/enable/disable/inspect` в `cli.py`/`cli_parser.py`, `config.py` при
> необходимости, runtime-гейт в `commands.py`/`mcp_stdio.py`/`skills.py`. Секреты — только имена.
> После merge P4 добавь `plugins search/install` (kind routing, `--consent`, `--scope`) — это
> финальный коммит зоны. Тесты: `test_plugins_cli.py`, `test_plugins_discovery.py`.

### 9.7. P4-INDEX

> Реализуй S138-04 по §3.7: расширь `skills_marketplace.py` (kind/version/engines/icon, backward
> compat, sha256 mandatory, HTTPS-only, same-origin), новый `extension_index.py` (parse/validate/
> route by kind), тесты `test_extension_index.py`. CLI не трогай: `plugins search/install`
> добавит P2-VIEW после merge. Установка skill — существующий путь; package/mcp/hook/command —
> через интерфейс `plugin_package` (P3); ошибки без частичных файлов.

## 10. Самопроверка документа

- 9 пунктов плана покрыты ровно одной основной зоной (S138-01 — механизм в P1 + показ/пакеты).
- У каждой зоны есть файлы, зависимости, проверки и бриф.
- Волны не пересекают файлы внутри одной волны: W1 P1-CORE/B1; W2 R1/C1/P3; W3 P2/P4;
  W4 — финальный CLI P2/P4; W5 D1.
- A20, лицензии, секреты, стенд/CI, стоп-точки владельца — зафиксированы.
- Числа версии: `0.1.6` ↔ тег `v0.1.4.0.2`; release-workflow уже поддерживает это отображение.
