# Harness — чистая сборка (Hermes-style)

Собрано 29.11.2026 из снимка `/home/deck/Desktop/harness/docs/full-review-2026-11-29`.
Цель сборки: **одна папка без мусора, роли и навыки — как файлы, а не разбросанные по коду**.

## Структура

```
harness/
├── README.md                  <- этот файл
├── code/                      <- локальный снимок 359d5ab; HL после H0/P0-0B — a07c190
│   ├── harness/               <- агентское ядро: CLI, TUI, loop, memory, distributed
│   ├── backend/               <- FastAPI: очередь роя, roy_worker, бот, skills-движок
│   ├── harness-app/           <- десктоп-клиент (Electron-only; без Tauri)
│   ├── panel/                 <- панель
│   ├── deploy/                <- юниты, drop-in, автопилоты, promptfoo
│   ├── dontdo/                <- границы: ЗАПРЕТЫ.md, imdontdothis.md
│   ├── migrations/            <- SQL-миграции
│   ├── checks/                <- сценарии реального прогона
│   ├── tests/                 <- сквозные тесты
│   ├── src/, licensed/        <- зеркала/лицензионные подмножества
│   ├── AGENTS.md              <- правила проекта
│   └── ../../../.git          (история сохранена)
├── roles/                     <- 44 роли: 38 серверных + 6 комнат
│   ├── *.md                   <- по одному файлу на роль (frontmatter + промпт)
│   ├── manifest.json          <- карта роль → исходный файл
│   └── rooms/                 <- роли комнат (implement / research / self-dev)
├── skills/                    <- навыки как файлы (Hermes-формат)
│   ├── curated/               <- 3 базовых: protocol-json, evidence-first, context-budget
│   ├── self-dev/README.md     <- как self-dev порождает навыки + чего не хватает
│   └── hermes-reference/      <- 5 YAML-примеров Hermes + NOTICE
├── docs/                       <- вся документация, отдельно от кода
│   ├── МАГНУМ-ОПУС.md         <- мастер-план и статус (v4)
│   ├── ОСТАТОК-HARNESS.md     <- продуктовый бэклог
│   ├── архив/2026-11-29/      <- v1/v2/v3 и журнал исполнения
│   ├── product/               <- документация SwarmDeck
│   ├── harness/               <- контракты ядра, планы, идеи, архив
│   ├── review/                <- ревью-пакеты: оценка, чек-листы, что должно быть
│   ├── reports/               <- 22 отчёта L1–L22 + живое состояние сервера
│   ├── rescue-20261129/       <- спасённый патч mini/fallback
│   ├── full-review-2026-11-29/ <- исходный снимок ревью
│   └── analysis/              <- скрипты разбора логов
├── reference/
│   └── deepseek-harness/      <- скачанный AppImage DeepSeek Harness (данные, не запускать из папки)
├── controller/
│   └── autopilot.py           <- живой контроллер роя с kokoleka
└── meta/
    ├── state.json             <- состояние 37 пакетов
    ├── backlog.json           <- бэклог 37 пакетов
    └── reports/*.md           <- 37 отчётов пакетов
```

**Актуальный план** — [`docs/МАГНУМ-ОПУС.md`](docs/МАГНУМ-ОПУС.md). Старые версии плана и журнал исполнения — в `docs/архив/2026-11-29/`; они сохранены как история, не как действующие инструкции.
Десктопный клиент `harness-app/` — **Electron-only** (Tauri/Rust Desktop удалён в `0.1.4.0.7`); точечный системный Rust вне GUI (`harness/src/harness/rust_supervisor.rs`, `backend/scripts/h_rust_supervisor.rs` под прямой компиляцией `rustc` без Cargo/Tauri) сохранён.

## Что убрано и почему

| Убрано | Объём | Причина |
|---|---|---|
| `live-run*` (10 каталогов) | 4 МБ | следы ручных прогонов агентов, не продукт |
| `.distgate-artifacts/`, `.distgate-verify/` | 34.5 МБ | мусор pytest, источник бинарных конфликтов; контроллер с 28.11 их не коммитит |
| `evidence/` | 1.5 МБ | дампы прогонов |
| `REPORT*.md` в корне репозитория | 7 файлов | отчёты лежат в `meta/reports/`, корень не место |
| `code/docs/`, `code/harness/docs/` | — | слито в `docs/product` и `docs/harness` |
| `code/roles/`, `code/rooms/` | — | перенесено наверх: `roles/`, `roles/rooms/` |
| `H-RUST-PROFILE-bench.json` | — | артефакт замера, не продукт |

Итог: **33 МБ вместо 81 МБ**, 1948 файлов, ноль служебных каталогов в корне.

## Роли — теперь как файлы

Раньше было два несвязанных места:

- `backend/swarmdeck/agents/prompts/role__*.md` — 38 рабочих ролей;
- `roles/` — 6 файлов комнат.

Теперь: `roles/<name>.md` — по одному файлу на роль, с frontmatter:

```markdown
---
name: coder
kind: server-role
source: backend/swarmdeck/agents/prompts/role__coder.md
prompts_from: swarm-autopilot
---
```

`roles/manifest.json` — машинная карта. Роли комнат — в `roles/rooms/`.

## Навыки — теперь как файлы

Раньше навыков-файлов **не было вообще** (`find -name SKILL.md` → 0). Было три источника:

1. `curated_defaults()` прямо в коде `harness/src/harness/skills.py:76-97`;
2. self-dev писал `origin=learned` в `skills-store.json`;
3. Hermes-примеры лежали в `licensed/hermes-reverse/repo/skills/*.yaml`.

Теперь:

- `skills/curated/*.yaml` — 3 базовых навыка в Hermes-формате (`slug/version/applies/disabled/conflicts_with/origin/instructions`);
- `skills/self-dev/README.md` — как рой порождает навыки и три конкретных пробела;
- `skills/hermes-reference/` — 5 примеров + NOTICE (это reference-подмножество, не исходники Hermes).

Движок навыков остался в коде: `backend/swarmdeck/skills/` (`store.py` пишет `skills-store.json`, `conflicts.py` fail-closed).

## Три находки, которые видно из этой сборки

1. **Промпты ролей в живом Harness не применялись.** Контроллер (`controller/autopilot.py:274-283`) читает `/srv/harness-autopilot/roles/<rel>.md`, а такого каталога на kokoleka нет (`ls` → нет; в промптах попыток `grep "РОЛЬ ("` → 0). То есть 38 ролей из репозитория существуют, но рой работал без них — только `preamble.txt` + `LAWS.md`.
2. **Навыки не грузятся файлами.** `SkillBook` в памяти + `skills-store.json` на хосте; каталога `skills/` в LIVE нет.
3. **Self-dev навык — это отчёт, а не правило.** `self_dev.py:814-822` пишет в тело `worked`/`failed` текст цикла, поэтому каждый новый навык описывает конкретный прогон, а не извлекает урок.

Что с этим делать — в `docs/review/ОЦЕНКА-СУБАГЕНТОВ.md`, раздел «Что сделать, чтобы мини-субагенты появились» и ниже (роли/скиллы).

## Как читать

1. `README.md` → `code/AGENTS.md` → `code/dontdo/ЗАПРЕТЫ.md`
2. `docs/review/ОЦЕНКА-СУБАГЕНТОВ.md` — что умеет и чего нет
3. `docs/review/ВОПРОСЫ-РЕВЬЮЕРУ.md` — чек-лист на 27 вопросов
4. `roles/`, `skills/` — как устроены инструкции

Тесты из этой папки **не запускать** на машине владельца: правила проекта требуют VPS. Код считать недоверенным до проверки.

## Чего не хватает, чтобы было «как у Hermes» (без фантазий)

Ниже — только то, что подтверждено кодом этого дерева. Ссылки в формате `code/...:строка`.

### 1. Роли не применялись в живом рое

- Контроллер читает `BASE/'roles'/rel.md` (`controller/autopilot.py:274-283`), где `BASE=/srv/harness-autopilot`.
- На kokoleka каталога `/srv/harness-autopilot/roles` **нет** (`ls` → «NO roles dir on server»), в промптах попыток `grep "РОЛЬ ("` → 0.
- Значит 38 ролей существуют в репозитории, но рой их не получал: работал только на `preamble.txt` + `LAWS.md`.
- **Мини-фикс:** скопировать `roles/*.md` в `/srv/harness-autopilot/roles/development/backend-engineer.md`-совместимые пути по `ROLE_MAP`, затем проверить один прогон на наличие блока `# РОЛЬ (`. Размер: **S**.

### 2. Навыки не грузятся из файлов

- `harness/src/harness/skills.py:37-97` — `Skill` + `curated_defaults()` в коде.
- `backend/swarmdeck/skills/store.py:174-177` — единственное хранилище `skills-store.json`, создаётся в `SkillStore(root)`.
- Каталога `skills/` с YAML в LIVE нет; `find -name SKILL.md` → 0.
- **Мини-фикс:** добавить в `SkillStore` загрузчик каталога `skills/*.yaml` (поля совпадают с `Skill`), грузить при старте, `origin=curated` не перезаписывать. Размер: **S**.

### 3. Self-dev навык — отчёт, а не правило

- `harness/src/harness/self_dev.py:800-822` кладёт в тело `worked`+`failed` текст цикла.
- Итог: slug всегда `self-dev-<idea_id>`, смысл — «что было», без извлечённого правила.
- **Мини-фикс:** отдельный шаг «сформулируй правило одной фразой» + поле `applies` из идеи; файл в `skills/self-dev/`. Размер: **S/M**.

### 4. Нет mini/big тиров на `spawn`

- `children.py:65` принимает только `role, goal`; `model`/`tier` нет.
- `model_orchestrator.py` (WEAK/MEDIUM/STRONG, quality gate, escalation) **не импортируется продом** — только тестами.
- **Мини-фикс:** параметр `tier` в `spawn` + дефолт `inherit`, переиспользовать `model_per_step` (`model_orchestrator.py:519-531`). Размер: **S**.

### 5. Нет публичного handle ребёнка

- `spawn` возвращает строку, `DaemonPool` — `Future` (`src/hermesrooms/tools.py:36-58`).
- У Hermes: `status/wait/cancel/result/reconnect` + `correlation_id` (`rooms/researcher/source/agent/subagent_lifecycle.py:24-84,245-333`).
- **Мини-фикс:** immutable `SubagentHandle` + 5 методов поверх существующего `ChildManager`/`ServerChildren`. Размер: **M**.

### 6. Worktree — не флаг ребёнка

- Изоляция привязана к distributed task (`distributed/worktree.py:56-76`), не к `spawn`.
- У Claude Code — `isolation: worktree` в frontmatter.
- **Мини-фикс:** опция `worktree=true` в `spawn`, использовать `Workspace.materialize`. Размер: **M**.

### 7. Память и скиллы не наследуются серверными детьми

- Локальный ребёнок получает общий `Shared`+`MemoryRuntime` (`loop.py:235-238`), а `run_server_task` (`server_runtime.py:324-383`) его не создаёт.
- **Мини-фикс:** создавать `MemoryRuntime` в `run_server_task` и передавать профиль; фильтр скиллов по роли через существующий `SkillScope`. Размер: **M**.

### 8. Только 2 роли на сервере

- `SERVER_ROLES = {"coder","researcher"}` (`harness_runtime.py:48`), хотя локально есть `browser`/`finder`/`lead`.
- **Мини-фикс:** расширить набор при наличии fence-правил для роли. Размер: **S**.

### 9. Нет потока событий по детям и eval-бенчмарка

- `stream.py:116-215` знает только segment/final/approval boundary.
- Есть 101 `test_*.py`, `checks/real_scenario*.py`, `evidence/*.json` — но нет метрики `steps/usd/escalations/fallbacks/quality_rejects` по субагентам.
- **Мини-фикс:** проекция `subagent.<id>.message|tool|result` + отчёт метрик рядом с `evidence/`. Размер: **M** (без потока — S).

## Порядок внедрения (дешёвое → дорогое)

1. `tier` в `spawn` (S) — сразу даёт мини-агентов.
2. Загрузчик `skills/*.yaml` + копирование ролей на хост (S) — включает 38 ролей и 3 навыка.
3. `SubagentHandle` (M) — публичный API ребёнка.
4. `worktree` + память/профиль + `browser/finder` (M).
5. Поток событий + eval-метрики (M).

Каждый пункт — отдельный пакет роя с собственным acceptance; менять фундамент не требуется.

## Git-состояние этой папки

- `code/.git` содержит историю LIVE до `9b07f23` плюс два локальных коммита чистки:
  - `4130393` — удалены pytest-артефакты и дампы прогонов;
  - `359d5ab` — убраны дубли `roles/`, `rooms/`, `docs/`, `REPORT*.md`.
- `git status` → чисто. Это снимок для чтения, а не ветка для push: не пушить.
