# 0.1.4.0.1 — декомпозиция фаз, волны и брифы субагентов

Версия: `0.1.4.0.1` (первая после собирающей `0.1.4.0`).
Ветка подготовки: `prep/0.1.4.0.1`, база `e7bca6b`.
Статус: план исполнения. Этот документ не меняет код, не запускает субагентов и не создаёт тег.

Источники:

- [PLAN.md](PLAN.md) — 10 пунктов версии и главная фича «автодробление планов на зоны».
- [decisions.json](decisions.json) — решения владельца 2026-12-11, целевая версия каждого пункта.
- [WORK.md](../sqwidix-v0.1.4.0/WORK.md) — формат фаз, волн, DoD и журнала собирающей версии.
- [РАСШИРЕНИЯ.md](../harness/РАСШИРЕНИЯ.md) — таблица «цель → механизм», сверяемая тестом.

База `e7bca6b` — провизорная: это вершина `v0.1.4.0-work` на момент подготовки. Реализация
`0.1.4.0.1` начинается от финального SHA `0.1.4.0` после его гейта (см. D1 и вопрос Q1).
До этого работают только документы и ветка подготовки.

## 0.1. Обозначения

- `F-01` — главная фича версии: автодробление обширного плана на зоны и выполнение зонами-субагентами.
- `A1`, `B1`, `C1` — фазы кода; `D1` — гейт версии, не содержит пунктов плана.
- `A1-Z1`, `B1-P`, `C1-CMP` — зоны реализации: набор файлов, который меняет один субагент.
- «Волна» — группа зон, запускаемых параллельно (2–3 субагента). «Батч» — часть волны при
  нехватке слотов; батчи внутри волны идут последовательно.
- «Горячий файл» — файл, который по смыслу должна менять не одна зона (`config.py`, `loop.py`,
  `cli.py`, `cli_parser.py`). Такие файлы получают ровно одного владельца в конкретной волне;
  пересечение владения — ошибка планирования, а не повод для merge-конфликта.

## 0.2. Правила версии

- **A20.** Бюджет — только время (`seconds`) и шаги (`steps`/`cycles`). В конфиге, брифах,
  промптах и проверках нет лимитов по токенам, килобайтам и «ориентирам». Структурные пределы
  (число зон, число правил, длина шаблона) — это защита разбора, а не бюджет выполнения.
- **Лицензии.** Код берётся только MIT / Apache-2.0 / BSD. AGPL / FSL / GPL — чтение UX без
  копирования кода и фрагментов. В этой версии AGPL-источники: S133-10 (flecten, UX-only),
  S133-03 (flecten, UX-only); остальные пункты — MIT/Apache-2.0.
- **Секреты.** Ключи только в файлах `0600` вне git; секреты не логируются, не попадают в
  брифы, отчёты зон, журнал и `zones.json`. Все строки, идущие в отчёт, проходят `redact`.
- **Ветки.** Каждая зона — свой worktree и ветка от текущей вершины интеграционной ветки.
  Ветку `v0.1.4.0-work` не трогаем. Push, тег и релиз — только в D1 и только по процедуре.
- **Коммиты.** Один логический коммит на зону (допустимы несколько внутри ветки зоны, merge —
  `--no-ff`). Сообщение: `feat(0.1.4.0.1): <zone> — <краткий итог>`. Документный коммит
  подготовки — отдельный.
- **Проверки.** Перед merge зоны — зелёные затронутые тесты. После каждого merge — повторный
  прогон затронутых тестов и четыре guard на слитом дереве. Полный корпус и матрица — один раз
  на финальном SHA в D1.
- **Язык документов.** Русский, как в существующих планах; идентификаторы кода — английские.

## 1. Покрытие пунктов плана (10/10, каждый ровно одной фазой)

| ID | Область | Фаза | Зона | Чем доказывается |
|---|---|---|---|---|
| `S132-06` | approvals | A1 | A1-Z1 | `test_permissions_policy.py::test_policy_toml_*`, `test_policy_deny_hides_action` |
| `S133-02` | права | A1 | A1-Z1 | `test_permissions_policy.py::test_permissions_order_last_match`, `test_deny_before_jev` |
| `S133-03` | права | A1 | A1-Z2 | `test_saved_approvals.py`, `test_confirm_choices.py` |
| `S137-16` | права | A1 | A1-Z1 | `test_permissions_policy.py::test_path_glob_last_match`, `test_path_outside_workspace_floor` |
| `S133-10` | приёмка | B1 | B1-P + B1-I | `test_acceptance_revisions.py` |
| `S134-02` | multi-agent | B1 | B1-R + B1-I | `test_child_delegation.py` |
| `S134-05` | skills | C1 | C1-PR | `test_path_rules.py` |
| `S137-05` | сравнение моделей | C1 | C1-CMP | `test_compare.py::test_arena_lite_isolated_runs` |
| `S137-06` | сравнение моделей | C1 | C1-CMP | `test_compare.py::test_diff_summary_and_metrics` |
| `S137-11` | маркетплейс | C1 | C1-SRC | `test_skills_sources.py` |
| `F-01` | главная фича | B1 | B1-P + B1-R + B1-I | `test_zone_plan.py`, `test_zone_run.py::test_zone_run_demo` |

Сверка: A1 — 4 пункта (`S132-06`, `S133-02`, `S133-03`, `S137-16`); B1 — 2 пункта
(`S133-10`, `S134-02`) плюс `F-01`; C1 — 4 пункта (`S134-05`, `S137-05`, `S137-06`, `S137-11`);
D1 — 0 пунктов, только гейт. Итого 10/10, дублей нет.

## 2. Фазы, зоны и волны

### 2.1. Сводка фаз

| Фаза | Цель | Пункты | Зоны | Зависит от |
|---|---|---|---|---|
| A1 | Единая политика прав: `[permissions]`, `policy.toml`, path-glob, сохранённые решения | 4 | A1-Z1, A1-Z2 | база `0.1.4.0` |
| B1 | Автодробление плана на зоны, волновой запуск, изоляция, merge, отчёт; приёмочные ревизии; делегирование child-разговором | 2 + `F-01` | B1-P, B1-R, B1-I | A1 (для config/loop), база `0.1.4.0` |
| C1 | `compare` (Arena-lite), path-triggered rules, несколько источников скиллов | 4 | C1-CMP, C1-SRC, C1-PR | B1 (для loop), база `0.1.4.0` |
| D1 | Гейт версии, тег, Draft Release, независимая проверка; публикация — стоп владельца | 0 | один оператор гейта | A1, B1, C1 |

### 2.2. План волн

Волны идут последовательно; внутри волны зоны параллельны и не пересекаются файлами.
Каждая зона ветвится от текущей вершины интеграционной ветки после merge предыдущей волны.

| Волна | Параллельно | Зоны и файлы | Почему так |
|---|---|---|---|
| W1 | 2 | `A1-Z1` (`permissions.py`, `approvals.py`, `config.py`, точки approval в `loop.py`) ∥ `C1-CMP` (`compare.py`, `cli.py`, `cli_parser.py`, doc команд) | разные горячие файлы: A1 не трогает `cli.py`; C1-CMP не трогает `config.py`/`loop.py` |
| W2 | 2 | `A1-Z2` (`saved_approvals.py`, `_confirm` в `loop.py`, `cli.py`, `tui/chat_repl.py`, `.gitignore`) ∥ `B1-P` (`zone_plan.py`, `zone_merge.py`, `acceptance.py`, фикстуры) | A1-Z2 — единственный владелец `loop.py`/`cli.py` в волне; B1-P — только новые модули |
| W3 | 3 | `B1-R` (`children.py`, `zone_run.py`, `execution_base.py`) ∥ `C1-SRC` (`skills_sources.py`, `skills_marketplace.py`, `cli.py`, `cli_parser.py`) ∥ `C1-PR` (`path_rules.py`, `_done_step` в `loop.py`) | три непересекающихся набора: дети/изоляция, CLI скиллов, loop path-rules |
| W4 | 1 | `B1-I` (`actions.py`, `loop.py`, `config.py`, `cli.py`, `cli_parser.py`, `modes.py`, `РАСШИРЕНИЯ.md`) | последний владелец горячих файлов; зависит от B1-P и B1-R |
| W5 | 1 | `D1` — гейт | только после зелёного слияния всех зон; код не меняется, кроме hotfix-зоны |

Правило merge: каждая зона мержится в интеграционную ветку по одной, в порядке
`волна → батч → zone_id`. Перед merge проверяется манифест владения; после merge — затронутые
тесты и четыре guard. Провал проверки откатывает только этот merge до pre-merge SHA и помечает
зону `rejected`; остальные зоны и волны продолжаются. Полный гейт — один раз в D1.

## 3. Фаза A1 — политика прав и подтверждений

### 3.1. Цель и пункты

Свести четыре решения о правах в один детерминированный движок, который проверяется **до JEV**,
не может быть ослаблен рабочей папкой и объясняет каждое решение в журнале.

- `S132-06` — декларативные правила `.harness/policy.toml`: `prefix`/линейный `regex` →
  `allow|deny|ask`; `deny` убирает действие из списка, предложенного модели; ограничение длины
  и числа правил.
- `S133-02` — `[permissions]`: упорядоченные правила `{action, resource, effect}`, последнее
  совпавшее побеждает, по умолчанию `ask`; `deny` и жёсткий пол сильнее JEV; `allow` не отменяет
  JEV для опасных действий.
- `S133-03` — сохранённые разрешения `once` / `always` / `reject` с project-scope и policy epoch;
  `always` сохраняет предложенный паттерн и не перекрывает `deny`/пол; `reject` отклоняет все
  ожидающие запросы сессии; `allow_session` — только текущая сессия и текущая эпоха.
- `S137-16` — path-glob правила `allow/ask/deny` с last-match-wins для `read`/`write` внутри
  workspace.

### 3.2. Зоны файлов A1

| Зона | Можно менять | Нельзя менять | Пункты |
|---|---|---|---|
| A1-Z1 | `harness/src/harness/permissions.py` (новый), `harness/src/harness/approvals.py`, `harness/src/harness/config.py`, `harness/src/harness/loop.py` (только вызовы `confirmation_reason` и сборка `system_prompt`), `harness/tests/test_permissions_policy.py`, `harness/tests/test_approvals_policy.py` | `cli.py`, `cli_parser.py`, `saved_approvals.py`, `tui/`, `acp.py`, `sidecar.py` | S132-06, S133-02, S137-16 |
| A1-Z2 | `harness/src/harness/saved_approvals.py` (новый), `harness/src/harness/loop.py` (`_confirm`, `_approval_block`, state/restore), `harness/src/harness/cli.py` (только confirmation callback), `harness/src/harness/tui/chat_repl.py` (только confirmation), `.gitignore`, `harness/tests/test_saved_approvals.py`, `harness/tests/test_confirm_choices.py` | `permissions.py`, `config.py`, `approvals.py`, `actions.py`, `cli_parser.py`, `acp.py`, `sidecar.py` | S133-03 |

### 3.3. Механизм A1

#### 3.3.1. Единая модель правила

```text
PermissionRule:
  order: int          # порядок в источнике, стабильный
  action: str         # имя из actions.py или "*"
  resource: str       # "any" | "path:<glob>" | "url:<glob>" | "skill:<id>" | "role:<id>" | "server:<id>"
  effect: str         # "allow" | "deny" | "ask"
  origin: str         # "host_permissions" | "workspace_policy" | "path_glob"
  raw: str            # исходная строка для журнала (без секретов)
```

`resource` матчится только по соответствующему полю действия: `path` для `read/write/edit/grep/
search_*`, `url` для `web_*`/`browser_open`, `tool`/`server` для `mcp_call`, `name` для
`skill_view`, `role` для `spawn`. Правило с неподдерживаемым для действия ресурсом не совпадает
и не является ошибкой (кроме синтаксиса).

#### 3.3.2. Порядок решения

Проверка выполняется ровно один раз перед JEV, в таком порядке:

1. Собрать совпавшие правила из `[permissions]` (host) и `.harness/policy.toml` (workspace).
2. Внутри `[permissions]` действует last-match-wins. Workspace-политика **доверенной** папки
   может только усиливать: её `deny`/`ask` перекрывают host `allow`, её `allow` не перекрывает
   host `deny`/`ask`.
3. Любой действующий `deny` — отказ без запроса и без JEV; действие не выполняется, в журнал
   `permission_denied` с `rule` и `origin`.
4. `[approvals].human_only` — запрос владельцу; его не отменяют `allow`, `always`, auto-approve.
5. Явный `ask` — запрос владельцу.
6. Жёсткий пол SAFETY (`danger_reason`/`secret_reason`) — запрос владельцу, даже если правило
   говорит `allow`; `deny` шага 3 уже сработал раньше.
7. Сохранённое `always` текущей эпохи и auto-approve класса снимают только «режимный» вопрос,
   но не `deny`, не `human_only` и не пол.
8. Явный `allow` снимает режимный вопрос; JEV всё равно выполняется.
9. Если совпадений нет — режим: `careful`/`always` спрашивает перед изменяющим/сетевым,
   `ultra`/`smart` разрешает рутину, неизвестный режим — fail-closed (`ask`).
10. JEV получает действие после шагов 1–9. `allow` не отменяет JEV; `deny` до JEV не доходит.

`reject` — отдельное состояние сессии: все ожидающие подтверждения получают отказ, новые
запросы в этой сессии сразу отклоняются до явного сброса. Это не «deny-правило» и не пишется
в project-store.

#### 3.3.3. `policy.toml`

Файл `.harness/policy.toml`, только если рабочая папка доверена (`trust.py`), иначе его `allow`
игнорируется с событием `policy_allow_ignored_untrusted`; `deny`/`ask` из недоверенного файла
тоже не применяются, чтобы не давать чужому репозиторию управлять владельцем.

```toml
[[rule]]
action = "write"
match = "prefix:harness/src/harness/"
effect = "allow"

[[rule]]
action = "browser_click"
match = "glob:*buy*"
effect = "deny"
```

- `match` — `prefix:<строка>`, `glob:<* и ?>` или `regex:<линейный поднабор>`.
- Линейный regex: литералы, `.`, классы символов, якоря, `*`, `+`, `?` к одному символу;
  запрещены группы, альтернация, backreference, lookaround, вложенные квантификаторы, `{m,n}`.
  Нарушение — ошибка загрузки, а не «пропуск правила».
- Пределы: до 64 правил, правило до 160 символов, шаблон до 128 символов.
- `deny` с `match = "prefix:"` (пустой префикс = все ресурсы действия) убирает действие из
  списка, который видит модель: `PermissionPolicy.advertised_actions()` вычитает его из
  `system_prompt`; исполнение всё равно проверяет `deny`.

#### 3.3.4. `[permissions]`

```toml
[[permissions.rules]]
action = "write"
resource = "path:docs/**"
effect = "allow"

[[permissions.rules]]
action = "read"
resource = "path:docs/private/**"
effect = "deny"
```

Строгий разбор: неизвестный ключ/эффект/действие — `ConfigError` при старте. Порядок правил —
порядок в массиве, last-match-wins. `resource = "any"` допустим только для `deny`/`ask`, чтобы
нельзя было одним `allow` открыть все пути. Path-правила применяются только к относительным
путям внутри workspace; абсолютный путь или `..` до правила не нормализуется и уходит в SAFETY
пол (запись вне workspace), а не в `allow`.

#### 3.3.5. Сохранённые решения и policy epoch

`harness/src/harness/saved_approvals.py`:

- Store: `<workspace>/.harness/approvals.json`, атомарная запись, режим `0600`, добавлен в
  `.gitignore`. Схема: `{schema: 1, scope: "project", epoch, entries: [...], updated_at}`.
- `epoch` = sha256 от канонического JSON `[approvals]` + `[permissions]` + байтов
  `policy.toml` + версии схемы. При несовпадении epoch сохранённые `always` не применяются
  (не удаляются), в журнал `approval_epoch_changed`.
- `once` — только текущий вызов, на диск не пишется. `allow_session` — только текущая сессия
  и текущая эпоха, в памяти. `always` — project-scope, хранит предложенный паттерн (путь, URL,
  ID скилла/роли), а не «разрешить всё».
- `always` не перекрывает `deny`, `human_only` и SAFETY пол: при конфликте побеждает более
  строгий источник, событие `approval_save_refused`.
- `reject` выставляет `session_rejected` и отклоняет все ожидающие подтверждения; сброс —
  только новой сессией или явной командой владельца.

#### 3.3.6. Конфиг-ключи A1

| Секция и ключ | Тип | По умолчанию | Пределы |
|---|---|---|---|
| `[permissions] rules` | массив таблиц | пусто | до 64 |
| `[approvals] human_only` | массив строк | пусто | до 64, как сейчас |
| `[approvals] auto_approve` | массив классов | пусто | классы из `APPROVAL_CLASSES` |
| `[approvals] saved` | bool | `true` | `once/always/reject` включены |
| `[approvals] store` | строка | `.harness/approvals.json` | только путь внутри workspace |

Ключей `tokens`, `max_kb`, `budget_kb` нет и они отвергаются строгим разбором (A20).

#### 3.3.7. События и статусы A1

События журнала: `permission_rule_loaded`, `permission_denied`, `permission_ask`,
`permission_allowed`, `permission_rule_error`, `policy_allow_ignored_untrusted`,
`approval_saved`, `approval_save_refused`, `approval_epoch_changed`, `approval_rejected_all`.
Новых терминальных статусов нет: отказ — наблюдение; неинтерактивный `ask` — существующий
`permission_required`.

#### 3.3.8. Тесты A1

- `test_permissions_policy.py`: матрица «источник × эффект × действие»; last-match-wins;
  `deny` до JEV; `allow` не отменяет пол и JEV; path-glob только внутри workspace; `*` в
  `resource` разрешён только для `deny/ask`; недоверенная папка не даёт `allow`; линейный regex
  отвергает группы/альтернацию/backreference; `deny` убирает действие из prompt.
- `test_saved_approvals.py`: атомарная запись `0600`; `once` не на диске; `always` живёт при
  той же эпохе; смена эпохи инвалидирует; `always` не перекрывает `deny`/`human_only`;
  `reject` отклоняет все ожидающие; project-scope не видит соседний проект.
- `test_confirm_choices.py`: CLI-ответы `o/a/r`; bool-совместимость старых адаптеров;
  неинтерактивный запуск не спрашивает; `acp.py`/`sidecar.py` не меняются и продолжают
  работать в режиме `once/reject`.
- Регрессии: `test_approvals_policy.py`, `test_permissions_matrix.py`, `test_loop.py`,
  `test_config_cli.py`.

### 3.4. Риски A1

| Риск | Проявление | Мера |
|---|---|---|
| Ошибка приоритета правил | `allow` обходит `deny` или пол | таблица решений на 8 источников × 5 эффектов; property-тест «deny всегда побеждает» |
| Недоверенный `policy.toml` ослабляет права | чужой репозиторий добавляет `allow` | trust gate; `allow` недоверенного файла игнорируется, событие в журнале |
| ReDoS в regex | зависание проверки прав | только линейный поднабор; тесты на отказ групп/альтернации/вложенных квантификаторов |
| Устаревшие `always` после смены политики | сохранённое разрешение шире новой политики | epoch-хэш; при смене — игнор и событие |
| Ломается старый bool-confirm | CLI/TUI/ACP перестают спрашивать | `confirm` остаётся bool-совместимым; новые choice-значения только в `confirm_action` |

### 3.5. Бриф субагенту A1-Z1

**Роль:** implementer, foreground, один worktree от текущей вершины интеграционной ветки.
**Цель:** единый движок прав и path-glob, проверка до JEV; без сохранённых решений и без
изменения CLI.
**Файлы:** `harness/src/harness/permissions.py` (новый), `harness/src/harness/approvals.py`,
`harness/src/harness/config.py`, точечные вызовы в `harness/src/harness/loop.py`,
`harness/tests/test_permissions_policy.py`, `harness/tests/test_approvals_policy.py`.
**Запреты:** не менять `cli.py`, `cli_parser.py`, `saved_approvals.py`, `tui/`, `acp.py`,
`sidecar.py`, `roles/`, `roles/manifest.json`; не добавлять лимиты по токенам/КБ; не пушить;
не трогать `v0.1.4.0-work`; не создавать тег.
**Критерии приёмки:** `[permissions]` и `policy.toml` разбираются строго; last-match-wins;
`deny` до JEV; `allow` не отменяет пол/JEV; path-glob только внутри workspace; `deny` скрывает
действие из prompt; таблица решений покрыта тестами; `python -m pytest harness/tests/
test_permissions_policy.py harness/tests/test_approvals_policy.py harness/tests/
test_permissions_matrix.py -q` зелёный.
**Отчёт:** файлы, коммит SHA, число тестов, найденные отклонения, открытые вопросы.

### 3.6. Бриф субагенту A1-Z2

**Роль:** implementer, foreground, worktree от вершины после A1-Z1.
**Цель:** `once/always/reject` с project-store и epoch, выбор в CLI/TUI; bool-совместимость.
**Файлы:** `harness/src/harness/saved_approvals.py` (новый), `_confirm`/`_approval_block`/
state в `harness/src/harness/loop.py`, только confirmation в `harness/src/harness/cli.py`,
`harness/src/harness/tui/chat_repl.py`, `.gitignore`, `harness/tests/test_saved_approvals.py`,
`harness/tests/test_confirm_choices.py`.
**Запреты:** не менять `permissions.py`, `config.py`, `approvals.py`, `actions.py`,
`cli_parser.py`, `acp.py`, `sidecar.py`; store — только `0600` внутри workspace; секреты не
логировать; не пушить.
**Критерии приёмки:** `always` сохраняет конкретный паттерн и не перекрывает `deny`/`human_only`;
`reject` отклоняет все ожидающие; `once` не на диске; смена epoch инвалидирует `always`;
CLI/TUI предлагают `once/always/reject`; старый bool-confirm работает; тесты зелёные.
**Отчёт:** файлы, SHA, тесты, поведение при epoch-конфликте.

## 4. Фаза B1 — автодробление планов на зоны

### 4.1. Цель и пункты

Харнесс сам превращает широкий план в зоны по владению файлами, генерирует самодостаточные
брифы, запускает зоны волнами по 2–3 в изолированных worktree, мержит последовательно с
проверкой владения и после merge, изолирует падения и выдаёт машинный отчёт.

- `F-01` — главная фича; критерии в [PLAN.md](PLAN.md), раздел 1.
- `S133-10` — критерии приёмки с ревизиями; tool_result закрывается только успешным вызовом
  инструмента в текущей ревизии; steer или замечание ревьюера повышает ревизию; finish
  блокируется, пока есть open/blocked критерии.
- `S134-02` — делегирование child-разговором: `target=local|cloud`, `isolation=worktree|shared`,
  обязательный самодостаточный бриф, явный `isolation_note` при деградации worktree→shared,
  `parent_conversation_id`.

### 4.2. Зоны файлов B1

| Зона | Можно менять | Нельзя менять | Пункты |
|---|---|---|---|
| B1-P | `harness/src/harness/zone_plan.py` (новый), `harness/src/harness/zone_merge.py` (новый), `harness/src/harness/acceptance.py` (новый), `harness/tests/test_zone_plan.py`, `test_zone_merge.py`, `test_acceptance_revisions.py`, `harness/tests/fixtures/zone-plan-worklike.md`, `zone-map.toml` | `loop.py`, `children.py`, `actions.py`, `config.py`, `cli.py`, `cli_parser.py` | `F-01`, `S133-10` |
| B1-R | `harness/src/harness/children.py`, `harness/src/harness/zone_run.py` (новый), `harness/src/harness/execution_base.py` (только необязательный prefix/worktree-план), `harness/tests/test_zone_run.py`, `test_child_delegation.py` | `loop.py`, `actions.py`, `config.py`, `cli.py`, `modes.py` | `F-01`, `S134-02` |
| B1-I | `harness/src/harness/actions.py`, `harness/src/harness/loop.py`, `harness/src/harness/config.py`, `harness/src/harness/cli.py`, `harness/src/harness/cli_parser.py`, `harness/src/harness/modes.py`, `docs/harness/РАСШИРЕНИЯ.md`, интеграционные тесты `test_phase_b1_integration.py` | `children.py`, `zone_plan.py`, `zone_merge.py`, `acceptance.py`, `zone_run.py`, `permissions.py`, `saved_approvals.py` | `F-01`, `S133-10`, `S134-02` |

### 4.3. Механизм F-01

#### 4.3.1. Вход и инварианты

Вход: markdown-план в формате WORK.md (пункты `S1xx-xx`, area, risk, license, source),
необязательный `zone-map.toml`, чистый git-worktree и хост-allowlist проверок.

Инварианты, нарушение которых — отказ до запуска субагентов (`fail-closed`):

- база — git-репозиторий, `git status --porcelain` пуст, `base_sha` записан;
- каждый пункт получил хотя бы один файл/каталог владения;
- ни один файл не принадлежит двум зонам; пересечение каталогов и вложенных путей — тоже
  пересечение;
- нет циклов зависимостей;
- все `checks` зоны существуют в `[verification].allowlist` хоста;
- зон не больше `max_zones`; `parallel` в диапазоне 2–3;
- ни один путь не абсолютный, не содержит `..`, не является секретным путём.

#### 4.3.2. Разбор пунктов плана

`zone_plan.parse_plan_items(text)`:

- заголовки `##`/`###` задают секции; строка пункта — `- [ ] **S1xx-xx** · area · risk ·
  license · source` и продолжения до следующего пункта;
- из текста извлекаются ID (регулярка `S\d{3}-\d{2}`), area, ссылки на другие ID (зависимости)
  и упоминания путей (`instructions.path_mentions`);
- расширенные поля пункта (строки с отступом):

```text
      files: harness/src/harness/approvals.py, harness/src/harness/config.py
      depends: S133-02
      checks: pytest_permissions
      acceptance: pytest_permissions, contains:permission_denied
```

- `files` — явное владение; `depends` — явная зависимость; `checks` — ID из
  `[verification].allowlist`; `acceptance` — критерии приёмки (см. 4.3.10).
- Неизвестное поле пункта — ошибка `unknown_item_field`, а не молчаливый игнор.

#### 4.3.3. Владение файлами и конфликты

`zone_plan.assign_ownership(items, zone_map)`:

1. Для каждого пункта файлы = `files` пункта ∪ `zone_map.items[id]` ∪
   `zone_map.areas[area]` ∪ упоминания путей из текста.
2. Нормализация: posix-путь относительно workspace, без `./`, без абсолютных путей, без `..`,
   без секретных путей. Каталог — это префикс с `/`.
3. Пункт без файлов — `unassigned_item` (ошибка); `zone_map` — единственный способ назначить
   WORK-подобный план без ручного распределения по каждой зоне.
4. Union-find: пункты, у которых пересекаются файлы или каталоги, попадают в одну зону. Это
   гарантирует, что разные зоны не владеют одним файлом.
5. Пересечение проверяется консервативно: равные пути; один путь — префикс другого; каталог
   содержит файл; два glob-шаблона с потенциальным пересечением. Любое сомнение — конфликт,
   а не «попробуем смержить».
6. Манифест владения: `{zone_id: [path, ...]}`; файл, не попавший ни в одну зону, менять
   нельзя. Если зона изменила чужой файл — `ownership_violation`, зона отклоняется до merge.

`zone-map.toml` (пример):

```toml
[areas]
approvals = ["harness/src/harness/approvals.py", "harness/src/harness/permissions.py"]
"сравнение моделей" = ["harness/src/harness/compare.py"]

[items.S132-06]
files = ["harness/src/harness/approvals.py", "harness/src/harness/config.py"]
```

#### 4.3.4. Зоны, зависимости, волны

- ID зоны: `z-<первый по сортировке id пункта в нижнем регистре>`, при коллизии — `-2`, `-3`.
- `zone.depends` = объединение `depends` пунктов и ссылок на ID, отображённое на зоны;
  самозависимость отбрасывается; цикл — `dependency_cycle`.
- `zone.checks` = объединение `checks` пунктов.
- `zone.role` = `implementer` для пишущих зон; в v1 других ролей нет, неизвестный тип —
  `unsupported_zone_role`.
- Волны: уровни Кана по зависимостям. Внутри уровня зоны сортируются по `zone_id` и режутся
  на батчи не больше `parallel`. Батчи выполняются последовательно; между волнами —
  merge-барьер. Зона, чья зависимость упала, получает `skipped` и не запускается.

#### 4.3.5. Бриф зоны

Бриф — протокол, а не «пожелание». Он пишется до spawn в
`<session>/zones/<run_id>/<zone_id>/BRIEF.md` (0600), хэш sha256 фиксируется в журнале и
`zones.json`. Обязательные разделы:

```text
# Бриф зоны <zone_id>
## Цель
<одна фраза и список пунктов>
## Пункты
<ID, полный текст, risk, license, source>
## Владение файлами
<точные пути и globs; всё остальное менять нельзя>
## База и ветка
<base_sha, branch, worktree>
## Запреты
<не пушить; не трогать другие зоны; не менять версию/тег; не логировать секреты;
 не добавлять лимиты по токенам/КБ>
## Правила
<A20; лицензии MIT/Apache-2.0/BSD; секреты 0600; чужие файлы не менять>
## Проверки
<check_id и команда; полный сьют — только гейт>
## Критерии приёмки
<ID критерия, требуемое доказательство, текущая ревизия>
## Отчёт
<JSON-схема зоны; finish.report обязателен>
## Коммит
<сообщение и trailer>
```

Бриф самодостаточен: субагент не обязан читать PLAN.md или WORK.md. Если в брифе нет файла,
пункта, проверки или критерия — это ошибка планирования, а не повод догадываться.

#### 4.3.6. Изоляция worktree и ветки

- Для каждой зоны: `git worktree add -b <branch> <worktree> <base_sha>`; ветка
  `zones/<run_id>/<zone_id>`, каталог под общим `worktrees_root` сессии.
- Зона работает только в своём worktree; `workspace` ребёнка указывает на него.
- Для зон деградация worktree→shared запрещена: если worktree не создан, зона `failed`
  с `worktree_unavailable`, а не пишет в общую папку. Это отличается от одиночного child,
  где S134-02 разрешает деградацию только с явным `isolation_note`.
- После завершения и merge worktree удаляется; при `keep_worktrees=true` остаётся для разбора,
  путь пишется в отчёт. Ветки не удаляются до конца run.

#### 4.3.7. Внутренний spawn зоны

В 0.1.4.0 нет spawnable-роли с правом записи: `implementer` не входит в `spawnable`, а
`roles/manifest.json` заморожен. Поэтому зоны запускает **внутренний** `ChildManager.spawn_zone`,
не доступный модели:

- роль фиксирована `implementer`; `spawn_zone` проверяет, что роль входит в закрытый
  `ZONE_ROLES = {"implementer"}`, и не принимает роль от модели;
- модельный `spawn` по-прежнему не может породить `implementer`; тест
  `test_child_delegation.py::test_model_cannot_spawn_implementer` это фиксирует;
- права ребёнка — пересечение роли и прав корня, бюджеты — `[plan_split].zone_steps` и
  `zone_seconds`, но не шире `[limits]`; никаких токенов;
- `spawn_zone` передаёт бриф как `goal` и структурированный `brief`, `base_sha`, `worktree`,
  `keep_worktree`, `parent_conversation_id`; возвращает `child_id`;
- после завершения `ChildManager` отдаёт `ChildReport` с полями `commit_sha`, `branch`,
  `worktree`, `changed_files`, `status`, `report`.

После `finish` ребёнка harness (не ребёнок) делает детерминированный коммит, если worktree
грязный: `git add -A`, `git -c user.name=sqwidix -c user.email=sqwidix@localhost commit -m
"zone <zone_id>: <title>"`. Push не выполняется. Если коммит не создан и изменений нет —
зона `failed` (`no_changes`), а не «успех без доказательств».

Действия `plan_split` и `plan_run` доступны только корню в build-фазе; в plan-фазе их нет,
потому что единственная разрешённая запись там — `plan_write`. `plan_split` пишет только под
`<session>/zones/`; `plan_run` не запускается в read-only режиме. Если `[plan_split].enabled =
false`, действия не выдаются корню, а CLI `plan run` включает их явно на один запуск
(`Deps.plan_split_enabled=true`).

#### 4.3.8. Merge и проверка после каждого merge

Интеграция идёт в отдельном worktree и ветке, а не в рабочей папке владельца:

- `zones/<run_id>/integration` от `base_sha`; owner-ветка не меняется;
- перед merge: `changed_files = git diff --name-only <base_sha>..<zone_sha>`; каждое имя
  проверяется по манифесту зоны и по уже слитым файлам; чужой файл — `ownership_violation`,
  зона `rejected`, merge не выполняется;
- merge: `git merge --no-ff --no-edit <zone_branch>` в integration-worktree; конфликт —
  `merge_conflict`, `git merge --abort`, зона `rejected`;
- после merge: затронутые тесты зоны + четыре guard (`scripts/check-docs` +
  `gen_secret_paths.py --check`, `scripts/secret_scan.py`, `scripts/rename_guard.py`);
  любой красный результат — `git reset --hard <pre_merge_sha>`, зона `rejected`
  (`check_failed`), следующие зоны продолжаются;
- в `zones.json` пишутся `pre_merge_sha`, `merge_sha`, `checks`, `reason`; в `PLAN-RUN.md` —
  человеческая сводка;
- финальная ветка `zones/<run_id>/integration` остаётся для владельца; автоматического
  fast-forward в `v0.1.4.0.1-work` нет. Промоушен — отдельная явная команда D1/владельца.

#### 4.3.9. Изоляция падений и статусы

| Статус зоны | Когда | Что дальше |
|---|---|---|
| `planned` | бриф создан, spawn ещё не было | ждёт волну |
| `running` | ребёнок запущен | ждём `wait_zone` |
| `completed` | ребёнок finish, коммит и отчёт валидны | готов к merge |
| `failed` | crash, timeout, steps, `no_changes`, невалидный отчёт | не мержится; зависимые `skipped` |
| `rejected` | `ownership_violation`, `merge_conflict`, `check_failed`, `acceptance_open` | не мержится; дерево откатано |
| `merged` | merge и проверки зелёные | файлы в integration |
| `skipped` | зависимость не `merged` | причина в отчёте |
| `cancelled` | остановка владельцем/корнем | поздний результат отбрасывается |

Статус run: `planned`, `running`, `completed` (все зоны merged), `partial` (часть merged,
часть failed/rejected/skipped), `failed` (ни одна зона не merged или ошибка планирования),
`cancelled`. Падение одной зоны не отменяет остальные: планировщик ловит исключение, пишет
`plan.zone.rejected` и продолжает батч.

#### 4.3.10. Конфиг-ключи B1 (A20)

| Ключ | Тип | По умолчанию | Пределы | Смысл |
|---|---|---|---|---|
| `[plan_split] enabled` | bool | `false` | — | автоматический запуск после одобрения плана; `plan run` включает явно |
| `[plan_split] parallel` | int | `3` | 2–3 | зон в батче/волне |
| `[plan_split] max_zones` | int | `12` | 1–32 | предохранитель разбора |
| `[plan_split] zone_steps` | int или `off` | `60` | 1–500 | шаги одной зоны |
| `[plan_split] zone_seconds` | число или `off` | `1800` | 60–86400 | секунды одной зоны |
| `[plan_split] check_timeout_s` | число | `600` | 1–3600 | таймаут одной проверки |
| `[plan_split] keep_worktrees` | bool | `false` | — | оставить worktree для разбора |
| `[plan_split] guard_checks` | массив строк | `["guards"]` | до 8 | check_id, прогоняемые после merge |
| `[plan_split] base_clean_required` | bool | `true` | — | требовать чистую базу |

Строгий разбор отвергает `tokens`, `max_kb`, `context_kb` и любые неизвестные ключи.
`zone_steps`/`zone_seconds` могут быть `off`, но не могут быть «мягким ориентиром»: это
единственные бюджеты зоны (A20).

#### 4.3.11. События журнала B1

`plan.split.started`, `plan.split.rejected` (reason, conflicts/unassigned), `plan.split.ready`
(zones, waves, matcher), `plan.zone.brief` (zone, brief_sha256, files, checks),
`plan.wave.started`, `plan.zone.started` (zone, branch, worktree, base_sha, role, steps,
seconds), `plan.zone.finished` (status, commit, changed_files, tests, blockers),
`plan.zone.merge.started`, `plan.zone.merged` (pre/post sha, checks), `plan.zone.rejected`
(reason, pre_merge_sha), `plan.wave.finished`, `plan.run.finished` (totals, report path).
Существующие `child.started`/`child.finished` сохраняются; дублей между ними и `plan.zone.*`
нет: `child.*` — про ребёнка, `plan.zone.*` — про зону и merge.

#### 4.3.12. Машинный отчёт

`<session>/zones/<run_id>/zones.json`:

```json
{
  "schema": 1,
  "run_id": "zr-...",
  "plan_sha256": "...",
  "base_sha": "...",
  "integration_branch": "zones/zr-.../integration",
  "started_at": "...",
  "finished_at": "...",
  "config": {"parallel": 3, "zone_steps": 60, "zone_seconds": 1800},
  "status": "partial",
  "waves": [{"index": 0, "batches": [["z-s132-06"]]}],
  "zones": [{
    "id": "z-s132-06",
    "title": "Права: policy.toml",
    "wave": 0,
    "items": ["S132-06"],
    "files": ["harness/src/harness/approvals.py"],
    "brief_sha256": "...",
    "role": "implementer",
    "branch": "zones/zr-.../z-s132-06",
    "worktree": "...",
    "status": "merged",
    "commit_sha": "...",
    "changed_files": ["harness/src/harness/approvals.py"],
    "checks": [{"id": "pytest_permissions", "status": "pass"}],
    "acceptance": [{"id": "S132-06/1", "status": "met"}],
    "reason": null
  }],
  "totals": {"merged": 1, "failed": 0, "rejected": 0, "skipped": 0}
}
```

`PLAN-RUN.md` — короткая сводка: run_id, база, ветка интеграции, таблица зон, принятые/
отклонённые, открытые блокеры. Все строки проходят `redact`; секреты и тела файлов не пишутся.

#### 4.3.13. Демо и приёмка F-01

Фикстура `harness/tests/fixtures/zone-plan-worklike.md` содержит 7 пунктов и ≥6 зон, две волны,
одну явную зависимость и один файл-конфликт в отдельной фикстуре. Тест
`test_zone_run.py::test_zone_run_demo` запускает планировщик на временном git-репозитории с
фейковым runner (без модели и сети) и проверяет: 6+ зон, 2 волны, брифы, изоляцию,
последовательный merge, отчёт. Отдельный тест
`test_zone_run.py::test_zone_run_conflict_before_spawn` доказывает, что при пересечении файлов
spawn не вызывается.

Критерии PLAN.md по F-01: план ≥6 зон режется автоматически; пересечение ловится до запуска;
волна 2–3 идёт параллельно в изолированных worktree; merge последовательный; каждая зона имеет
бриф и машинный отчёт; провал зоны не отменяет остальные; бюджеты только секунды/шаги; демо
собирается без ручного распределения по зонам.

#### 4.3.14. S133-10: критерии приёмки с ревизиями

`acceptance.py`:

```text
Criterion(id, text, kind, required, revision, status, evidence[])
kind = "tool_result" | "check" | "manual"
status = "open" | "met" | "blocked"
```

- `tool_result` закрывается только успешным (`ok`) вызовом инструмента в текущей ревизии;
  записываются step, action, revision, короткое доказательство (redacted).
- `check` закрывается успешным `VerificationRunner` с тем же check_id в текущей ревизии.
- `steer` владельца (`_apply_steers`) повышает ревизию и переоткрывает все не-manual критерии;
  событие `acceptance.revision` с причиной `steer`.
- Замечание ревьюера: `ChildReport` роли `reviewer` с `verdict != pass` и непустыми
  `findings` повышает ревизию с причиной `reviewer`; пустой `pass` — не повышает.
- `finish` с open/blocked критериями не принимается: цикл получает наблюдение со списком ID и
  требуемым доказательством, шаг продолжается. При исчерпании времени/шагов отчёт честно
  `partial`, критерии остаются в отчёте. Токен-бюджетов нет (A20).
- Состояние `AcceptanceBoard` входит в checkpoint/restore; отчёт `Report` содержит
  `acceptance: {revision, met, open, blocked}`.
- События: `acceptance.opened`, `acceptance.closed`, `acceptance.revision`,
  `acceptance.finish_blocked`.

Зона использует те же критерии: бриф перечисляет `acceptance:` пункта, отчёт зоны содержит
`criteria[]`; зона с open/blocked required-критерием не становится `completed` и не мержится
(`acceptance_open`).

#### 4.3.15. S134-02: делегирование child-разговором

`spawn` получает необязательные параметры:

| Параметр | Значения | Правило |
|---|---|---|
| `target` | `local` (по умолчанию), `cloud` | `cloud` без серверного транспорта — `target_unavailable`, без тихого local-fallback |
| `isolation` | `shared` (по умолчанию), `worktree` | `worktree` создаёт worktree; при провале без `isolation_note` — отказ |
| `brief` | объект `{objective, files, done_when, checks}` | обязателен при `isolation=worktree` или `target=cloud`; `goal` остаётся совместимым |
| `isolation_note` | непустая строка | обязателен при деградации worktree→shared; пишется в журнал `child_isolation_degraded` |
| `parent_conversation_id` | id сессии родителя | валидируется, попадает в recipe/отчёт; не секрет |

Модельный `spawn` с `target=cloud` в локальном профиле не деградирует в local; зоны используют
только `isolation=worktree` и без деградации. `brief` проходит `redact`; файлы брифа — только
относительные пути.

#### 4.3.16. Тесты B1

- `test_zone_plan.py`: разбор 7 пунктов; 6+ зон; `files/depends/checks/acceptance`;
  `unassigned_item`; `file_overlap` до spawn; `dependency_cycle`; last-match не применим,
  но порядок зон детерминирован; бриф содержит все обязательные разделы; хэш стабилен.
- `test_zone_merge.py`: `changed_files`; `ownership_violation`; merge-план argv без shell;
  rollback-план; pre/post SHA; чужой файл не мержится.
- `test_zone_run.py`: волны 2–3; батчи; worktree на зону; base_sha у всех один; падение одной
  зоны не отменяет другие; `skipped` зависимостей; `zones.json`/`PLAN-RUN.md`; события;
  `parallel=4` и `tokens` в конфиге отвергаются.
- `test_acceptance_revisions.py`: tool_result в текущей ревизии; steer повышает; reviewer
  повышает; текст модели не закрывает; finish блокируется; budget-исчерпание даёт partial.
- `test_child_delegation.py`: `target=cloud` без сервера; `brief` обязателен; `isolation_note`
  при деградации; `parent_conversation_id`; модельный `spawn` не может породить `implementer`.
- `test_phase_b1_integration.py`: действия `plan_split`/`plan_run` в `ACTIONS` и в
  `РАСШИРЕНИЯ.md`; CLI `plan split`/`plan run`; `plan_split`/`plan_run` недоступны детям;
  `config dump` содержит `[plan_split]`; старые тесты `test_phase_m_extensions.py` зелёные.

### 4.4. Риски B1

| Риск | Проявление | Мера |
|---|---|---|
| Нет spawnable-роли с записью | зоны некому выполнять | внутренний `spawn_zone` только для `implementer`, не из модели; тест запрета |
| Неявное владение файлами | зона меняет чужой файл | manifest + проверка `changed_files` до merge; `ownership_violation` |
| Недетерминированные зоны | разные разбиения от запуска к запуску | сортировка ID, union-find, хэш брифа, фикстура |
| Гонка при параллельном spawn | общий worktree/ветка | отдельный worktree и ветка на зону; base SHA один; `parallel` 2–3 |
| Merge ломает дерево | красные тесты после merge | post-merge проверки и `git reset --hard` только в integration-worktree |
| Секреты в брифе/отчёте | утечка в журнал | `redact` на всех полях; секретные пути отвергаются; отчёт без тел файлов |
| Токен-бюджеты просачиваются | нарушение A20 | строгий конфиг; тест на отказ `tokens`/`max_kb`; бриф без КБ |
| Пустой план/одна зона | фича не проверена | демо ≥6 зон; тест «одна зона — допустимо, но демо требует 6» |

### 4.5. Бриф субагенту B1-P

**Роль:** implementer, foreground; только новые модули и фикстуры, без горячих файлов.
**Цель:** чистый детерминированный планировщик зон, merge-план и `AcceptanceBoard`.
**Файлы:** `harness/src/harness/zone_plan.py`, `harness/src/harness/zone_merge.py`,
`harness/src/harness/acceptance.py`, `harness/tests/test_zone_plan.py`,
`harness/tests/test_zone_merge.py`, `harness/tests/test_acceptance_revisions.py`,
`harness/tests/fixtures/zone-plan-worklike.md`, `harness/tests/fixtures/zone-map.toml`.
**Запреты:** не менять `loop.py`, `children.py`, `actions.py`, `config.py`, `cli.py`,
`cli_parser.py`, `modes.py`, `roles/`; не вызывать модель, сеть и git из чистых функций;
не вводить бюджеты по токенам/КБ; не пушить.
**Критерии приёмки:** ≥6 зон из фикстуры; пересечение файлов — ошибка до spawn; зависимости и
волны детерминированы; бриф самодостаточен и хэшируется; `AcceptanceBoard` поддерживает
ревизии; тесты зелёные; `git diff --check` чистый.
**Отчёт:** API новых модулей, SHA, тесты, открытые вопросы по формату плана.

### 4.6. Бриф субагенту B1-R

**Роль:** implementer, foreground; изоляция и запуск зон, без CLI/loop.
**Цель:** `spawn_zone` с worktree/branch/base_sha, сбор `commit_sha`/`changed_files`, волновой
runner, изоляция падений, S134-02 в `children.py`.
**Файлы:** `harness/src/harness/children.py`, `harness/src/harness/zone_run.py`,
`harness/src/harness/execution_base.py` (только необязательный prefix/план worktree),
`harness/tests/test_zone_run.py`, `harness/tests/test_child_delegation.py`.
**Запреты:** не менять `loop.py`, `actions.py`, `config.py`, `cli.py`, `modes.py`,
`zone_plan.py`, `acceptance.py`; не ослаблять `MAX_SPAWNS_PER_CALL`/`MAX_LIVE_CHILDREN`;
не пушить; не писать в общую папку при провале worktree.
**Критерии приёмки:** каждая зона — свой worktree/ветка от одного base SHA; commit SHA и
changed files в `ChildReport`; провал worktree — `failed`, не shared; падение зоны не роняет
runner; `spawn_zone` недоступен модели; `target=cloud` без сервера — ошибка; `isolation_note`
обязателен при деградации; тесты зелёные.
**Отчёт:** новые поля `ChildReport`, API runner, SHA, тесты, найденные гонки.

### 4.7. Бриф субагенту B1-I

**Роль:** implementer, foreground; интеграция в действия/цикл/конфиг/CLI, последний владелец
горячих файлов.
**Цель:** действия `plan_split`/`plan_run`, CLI `plan split`/`plan run`, конфиг `[plan_split]`,
гейт `finish` по критериям, ревизия от steer/reviewer, параметры `spawn` S134-02, обновление
таблицы расширений.
**Файлы:** `harness/src/harness/actions.py`, `harness/src/harness/loop.py`,
`harness/src/harness/config.py`, `harness/src/harness/cli.py`,
`harness/src/harness/cli_parser.py`, `harness/src/harness/modes.py`,
`docs/harness/РАСШИРЕНИЯ.md`, `harness/tests/test_phase_b1_integration.py`.
**Запреты:** не менять модули B1-P/B1-R, `permissions.py`, `saved_approvals.py`;
не добавлять действия в `roles/manifest.json`; не давать `plan_split`/`plan_run` детям;
не менять существующие терминальные статусы; не пушить.
**Критерии приёмки:** `plan split` создаёт `zones.json` и брифы; `plan run` выполняет волны
2–3 и merge; `plan_split`/`plan_run` есть в `ACTIONS` и `РАСШИРЕНИЯ.md`; `test_phase_m_extensions`
зелёный; `finish` блокируется открытыми критериями; steer/reviewer повышают ревизию; `spawn`
принимает `target/isolation/brief/isolation_note/parent_conversation_id`; `config dump`
round-trip; тесты зелёные.
**Отчёт:** SHA, тесты, изменения протокола, что осталось для D1.

## 5. Фаза C1 — сравнение моделей, path-triggered rules, источники скиллов

### 5.1. Цель и пункты

- `S137-05` — `sqwidix compare` (Arena-lite): N прогонов одной задачи разными моделями в
  изолированных workdir, сводка, ручной выбор победителя; без нового TUI.
- `S137-06` — сводка diff по файлам (additions/deletions) и метрики на прогон (шаги, время,
  tool calls) в отчёте compare.
- `S134-05` — path-triggered rules: gitignore-глобы, инжект в extended_content результата
  инструмента, dedupe once per conversation, не в сообщение пользователя.
- `S137-11` — несколько источников реестра: `skills sources add/list/remove`, совместимость
  с Claude-форматом.

### 5.2. Зоны файлов C1

| Зона | Можно менять | Нельзя менять | Пункты |
|---|---|---|---|
| C1-CMP | `harness/src/harness/compare.py` (новый), `harness/src/harness/cli.py` (только команда compare), `harness/src/harness/cli_parser.py` (только compare), `docs/harness/РАСШИРЕНИЯ.md` (только строка compare), `harness/tests/test_compare.py` | `loop.py`, `config.py`, `children.py`, `skills_*` | S137-05, S137-06 |
| C1-SRC | `harness/src/harness/skills_sources.py` (новый), `harness/src/harness/skills_marketplace.py`, `harness/src/harness/cli.py` (только sources), `harness/src/harness/cli_parser.py` (только sources), `harness/tests/test_skills_sources.py` | `loop.py`, `config.py`, `compare.py`, `path_rules.py` | S137-11 |
| C1-PR | `harness/src/harness/path_rules.py` (новый), `harness/src/harness/loop.py` (только `_done_step`/extended_content), `harness/tests/test_path_rules.py` | `actions.py`, `config.py`, `cli.py`, `skills_*`, `compare.py` | S134-05 |

### 5.3. S137-05/S137-06: compare

CLI: `sqwidix compare --task-file TASK.md --profile <имя> [--profile ...] [--runs N]
[--out DIR] [--keep] [--json]`, `sqwidix compare pick <run_id> [--out DIR]`.

- Модели — только сохранённые `[profiles.<name>]`; неизвестный профиль — ошибка до запуска.
- Каждый прогон: отдельный workdir (`worktree` от base SHA для git; копия — только с явным
  `--allow-copy` и `isolation_note`), `ephemeral=true`, отдельная сессия, лимиты `[limits]`,
  без записи в основную папку и без push.
- `compare.json`: `schema`, `task_sha256`, `base_sha`, `runs[]` (`run_id`, `profile`, `model`,
  `isolation`, `status`, `exit_code`, `steps`, `seconds`, `tool_calls`, `files[]`
  `{path, additions, deletions}`, `total_additions`, `total_deletions`, `session_id`,
  `error`), `winner: null`. `compare.md` — таблица и ручной выбор.
- S137-06: diff по `git diff --numstat <base>..<run>`; для не-git копии — построчный diff
  через `difflib` с пометкой `method=copy`; метрики из `session.jsonl` (шаги, tool calls,
  wall time), не из слов модели. Токены не бюджет (A20); usage может быть показан справочно.
- Провал одного прогона не отменяет остальные; `status=failed`, `error` с типом.
- Победитель — только `compare pick`; автоматического ранжирования нет.
- Новый TUI не добавляется; вывод — текст/JSON и файлы отчёта.

### 5.4. S134-05: path-triggered rules

- Источник: `.harness/rules/*.md` с frontmatter `paths:` (glob или список globs), как у
  S135-10; невалидный frontmatter — fail-closed с `path_rule.error`, правило не грузится.
- Триггер: успешный tool result, у которого есть путь (read/write/edit/grep/search/...);
  каталог раскрывается в список файлов.
- Инжект: блок `<path_rule>` добавляется в `extended_content` **результата инструмента**, а не
  отдельным сообщением пользователя; один раз на правило за разговор (dedupe по rule id).
- События: `path_rule.injected`, `path_rule.deduped`, `path_rule.error`; в журнал — id правила
  и путь, без тела файла.
- Секретные пути и symlink не триггерят; содержимое правила проходит `redact`.

### 5.5. S137-11: источники скиллов

- Store: `~/.config/sqwidix/skills-sources.json`, `0600`, схема
  `{schema, sources: [{name, url, format: "sqwidix"|"claude", enabled}]}`.
- CLI: `sqwidix skills sources add <url> --name <slug> [--format ...]`,
  `list`, `remove <name>`; `--json` для машинного вывода.
- Claude-формат: индекс `{"skills": [{name, description, path, ...}]}` адаптируется в
  `MarketplaceSkill`; Sqwidix-формат — существующий индекс.
- Только HTTPS (кроме явного localhost для тестов); network gate, размер индекса ограничен
  структурно; код скиллов не исполняется при поиске; установка — существующий
  `skills install` с проверкой sha256/архива.
- Поиск идёт по источникам в порядке `name`; дубликаты имён — первый источник побеждает,
  конфликт пишется в отчёт; `list` показывает источник и формат.
- Секреты/токены в URL не логируются; URL с credentials отвергается.

### 5.6. Конфиг и события C1

Новых конфиг-ключей нет, кроме существующих `[profiles]`, `[verification]`, `[skills]`,
`[limits]`. События: `compare.started`, `compare.run.finished`, `compare.report`,
`compare.pick`; `path_rule.injected`/`deduped`/`error`; `skills.source.added`/`removed`/
`source.error`. Все — в session.jsonl, без секретов.

### 5.7. Тесты C1

- `test_compare.py`: 2 профиля × 2 прогона в изолированных workdir; основная папка не
  меняется; diff additions/deletions; steps/time/tool calls; провал одного прогона; `pick`
  пишет winner; JSON-схема; не-git без `--allow-copy` — ошибка.
- `test_path_rules.py`: правило срабатывает на read; повторно не инжектится; невалидный
  frontmatter не грузится; не в сообщении пользователя; секретный путь не триггерит;
  symlink не триггерит; dedupe после resume.
- `test_skills_sources.py`: add/list/remove; `0600`; HTTPS-only; Claude-формат; дубликаты;
  поиск по двум источникам; удаление не ломает установленные скиллы.
- Регрессии: `test_skills_marketplace.py`, `test_skills_progressive.py`, `test_phase_l_skills.py`,
  `test_cli_full.py`, `test_phase_m_extensions.py`.

### 5.8. Риски C1

| Риск | Мера |
|---|---|
| compare пишет в основную папку | только worktree/копия с явным `--allow-copy`; тест «main не изменён» |
| diff в не-git врёт | `method=copy`, честная пометка; без git по умолчанию отказ |
| path-rule раздувает контекст | dedupe once; один короткий блок; компакция уже есть |
| недоверенный индекс скиллов | HTTPS, network gate, sha256, без исполнения кода |
| Claude-формат отличается | адаптер с явной валидацией; неизвестные поля игнорируются с отчётом |

### 5.9. Брифы C1

**C1-CMP.** Файлы: `compare.py`, точечно `cli.py`/`cli_parser.py`, строка `compare` в
`РАСШИРЕНИЯ.md`, `test_compare.py`. Запреты: не менять `loop.py`, `config.py`, `children.py`,
`skills_*`; не добавлять TUI; не пушить. Приёмка: изолированные workdir, diff и метрики,
ручной pick, провал одного прогона не отменяет другие, тесты зелёные.

**C1-SRC.** Файлы: `skills_sources.py`, `skills_marketplace.py`, точечно `cli.py`/
`cli_parser.py` (sources), `test_skills_sources.py`. Запреты: не менять `loop.py`,
`config.py`, `compare.py`, `path_rules.py`; не исполнять код скиллов; не логировать URL с
credentials; не пушить. Приёмка: add/list/remove, `0600`, HTTPS-only, Claude-формат, поиск по
нескольким источникам, тесты зелёные.

**C1-PR.** Файлы: `path_rules.py`, только `_done_step`/extended_content в `loop.py`,
`test_path_rules.py`. Запреты: не менять `actions.py`, `config.py`, `cli.py`, `skills_*`,
`compare.py`; не инжектить в сообщение пользователя; не повторять правило; не пушить.
Приёмка: инжект в результат инструмента, dedupe, fail-closed frontmatter, секретные пути,
тесты зелёные.

## 6. Фаза D1 — гейт версии 0.1.4.0.1

### 6.1. Условия входа

- Все зоны A1/B1/C1 слиты в интеграционную ветку; `git status` чистый; `git diff --check`
  чистый; `prep/0.1.4.0.1` содержит только документы подготовки, код — в интеграционной ветке.
- База реализации — финальный SHA `0.1.4.0`, а не провизорный `e7bca6b` (Q1).
- Нет незакоммиченных правок в `v0.1.4.0-work`; ветка `v0.1.4.0-work` не тронута.

### 6.2. Шаги гейта

| Шаг | Что делается | Доказательство |
|---|---|---|
| G0 | Зафиксировать финальный SHA `0.1.4.0`, создать `v0.1.4.0.1-work`, перенести/слить зоны | SHA в журнале, чистый worktree |
| G1 | Полный Python-сьют (без `server_deps`/`browser_artifacts`) + `server_deps` в CI; harness-app `vitest` и `pnpm typecheck` | машинные логи, число passed |
| G2 | Четыре guard на слитом дереве: `scripts/check-docs` + `gen_secret_paths.py --check`; `scripts/secret_scan.py`; `scripts/rename_guard.py` | 0 ошибок, вывод guard |
| G3 | Корпус CAN-01..03 × два профиля (`model`, `model+mini`) на `amazon-kokoleka`: K1 6/6 finish, K2 ≤2 protocol errors, K3 ≤8 шагов; `empty_replies` видим в summary | `result.json` и summary, без ручных чисел |
| G4 | Матрица `scripts/run-bench-matrix.sh` — 10/10 | машинный вывод матрицы |
| G5 | Зелёные `acceptance.yml` и `nightly.yml` на финальном SHA | ссылки на прогоны GitHub Actions |
| G6 | Аннотированный тег `v0.1.4.0.1` → Draft Release | тег, draft, вложения |
| G7 | Независимая проверка: isDraft; скачивание; `sha256sum --check --strict` по `SHA256SUMS`; `cosign verify-blob` с identity `.../release-desktop.yml@refs/tags/v0.1.4.0.1`; версия/архитектуры; docs совпадают с тегом | отдельный агент/чистый checkout, отчёт с числами |
| G8 | Публикация релиза — **стоп-точка владельца** | отдельное решение владельца |

Вложения и контрольные суммы не хардкодятся в плане: числа берутся из машинного манифеста
`release-desktop.yml` (в `0.1.4.0` было 18 вложений и 14/14 SHA256; для `0.1.4.0.1` число
пересчитывается из workflow и фиксируется в отчёте G6/G7).

### 6.3. DoD версии

- [ ] 10/10 пунктов покрыты и слиты; таблица раздела 1 сходится с фактическими зонами.
- [ ] `F-01` демо: план ≥6 зон собран харнессом, отчёт `zones.json`/`PLAN-RUN.md` приложен.
- [ ] Корпус ×2 профиля: K1 6/6, K2 ≤2, K3 ≤8; `empty_replies` в summary.
- [ ] Матрица 10/10.
- [ ] Четыре guard зелёные на финальном SHA.
- [ ] Полный Python-сьют и harness-app проверки зелёные; `acceptance.yml` и `nightly.yml` зелёные.
- [ ] Аннотированный тег `v0.1.4.0.1`; Draft Release; независимая проверка вложений, подписи,
      версии, архитектур и docs.
- [ ] Публикация — отдельное решение владельца; до него релиз остаётся draft.

### 6.4. Бриф оператору гейта

**Роль:** reviewer/qa, read-only по коду; меняет только отчёт гейта.
**Цель:** собрать машинные доказательства G0–G7 и честно перечислить блокеры.
**Файлы:** отчёт `docs/sqwidix-v0.1.4.0.1/GATE-REPORT.md` (создаёт оператор), артефакты
прогонов; код не менять.
**Запреты:** не публиковать релиз; не пушить тег повторно; не править числа вручную;
не логировать секреты и токены; не трогать `v0.1.4.0-work`.
**Критерии приёмки:** каждый пункт DoD имеет машинный источник; расхождения перечислены;
публикация остановлена до решения владельца.

## 7. Риски и открытые вопросы

### 7.1. Общие риски

| Риск | Варианты | Решение в плане |
|---|---|---|
| Дрейф базы `e7bca6b` → финальный `0.1.4.0` | (а) начинать от `e7bca6b`; (б) от тега `0.1.4.0`; (в) rebase после гейта | (б)+(в): реализация от финального SHA, prep-ветка документов ребейзится/переносится без кода |
| Горячие файлы `config.py`/`loop.py`/`cli.py` | (а) параллельно с merge-конфликтами; (б) один владелец на волну; (в) «integration zone» | (б)+(в): зоны с горячими файлами сериализованы, merge только после зелёных проверок |
| Нет spawnable-роли с записью | (а) сделать `implementer` spawnable; (б) внутренний `spawn_zone`; (в) новая роль | (б) рекомендуется: манифест не меняется, модель не может обойти; (а)/(в) — отдельное решение владельца |
| Неявное владение для WORK-подобного плана | (а) только `files:`; (б) `zone-map.toml` по area; (в) read-only scout-субагент | (б) по умолчанию + fail-closed; (в) как opt-in позже, не в этой версии |
| Merge в рабочую папку владельца | (а) прямо в текущую ветку; (б) отдельная integration-ветка; (в) cherry-pick вручную | (б): owner-ветка не меняется; промоушен — отдельная команда |
| Сырой regex в `policy.toml` | (а) разрешить любой; (б) линейный поднабор; (в) только prefix/glob | (б): ReDoS-риск ограничен; группы/альтернация/backrefs отвергаются |
| `target=cloud` без облака | (а) тихий local-fallback; (б) ошибка `target_unavailable`; (в) отложить параметр | (б): fail-closed; облако включается, когда есть серверный транспорт |
| Проверки зон вне allowlist | (а) запускать произвольные команды; (б) только `[verification].allowlist`; (в) автодобавлять из плана | (б): preflight `check_unavailable`; новые проверки добавляет владелец хоста |
| compare на не-git папке | (а) копировать по умолчанию; (б) отказ; (в) `--allow-copy` | (б) по умолчанию, (в) явный флаг с `isolation_note` |
| Числа релиза (18/14) устареют | (а) хардкод; (б) машинный манифест | (б): считать из workflow и отчёта, не из этого документа |

### 7.2. Открытые вопросы (для владельца/гейта)

1. **Q1. База реализации.** Начинать `0.1.4.0.1` от финального тега `0.1.4.0` или от
   `e7bca6b`? Рекомендация: от тега; `e7bca6b` — только для подготовки документов.
2. **Q2. Роль исполнителя зоны.** Внутренний `spawn_zone` для `implementer` (рекомендуется,
   без изменения замороженного манифеста) или отдельное решение владельца сделать
   `implementer` spawnable? Второй вариант расширяет модельный `spawn`.
3. **Q3. Назначение файлов для WORK-подобного плана.** Обязательный `zone-map.toml` по area
   (детерминированно, fail-closed) или read-only scout-субагент, который предлагает файлы?
   Рекомендация: map сейчас, scout — отдельной версией.
4. **Q4. Промоушен интеграционной ветки.** Оставлять `zones/<run>/integration` владельцу или
   разрешить `plan run --promote` в указанную ветку при чистом дереве? Рекомендация: только
   отдельная явная команда, не автомат.
5. **Q5. Облачный `target` S134-02.** Включать `cloud` только при настроенном серверном
   транспорте (рекомендуется) или считать `cloud` синонимом текущего сервера? Второй вариант
   скрывает различие локального и удалённого исполнения.
6. **Q6. Публикация.** После независимой проверки Draft Release нужен явный ответ владельца;
   до него тег и draft существуют, публикация запрещена.

## 8. Самопроверка документа

- Покрытие: 10 пунктов, каждый ровно в одной фазе; `F-01` — в B1; D1 — гейт без пунктов.
- A20: в документе нет бюджетов по токенам/КБ; конфиг-ключи — только шаги/секунды; брифы
  запрещают добавлять такие лимиты.
- Лицензии: AGPL/FSL отмечены как UX-only (S133-03, S133-10); код — MIT/Apache-2.0/BSD.
- Секреты: брифы и отчёты требуют `redact`, store `0600`, URL с credentials отвергаются.
- Волны: W1 2 агента, W2 2, W3 3, W4 1, W5 1; пересечения файлов внутри волны нет.
- Merge: последовательный, с проверкой владения до merge и тестами/guard после каждого;
  откат только в integration-worktree.
- Гейт: корпус ×2 профиля, матрица 10/10, четыре guard, `acceptance.yml`/`nightly.yml`, тег,
  Draft Release, независимая проверка, публикация — стоп владельца.
