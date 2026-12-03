# Sqwidix v0.0.2 — субагенты и роли

**Главное различие:**

- **Агент** — сессия, которая ведёт задачу и может запускать других.
- **Субагент** — отдельная сессия со своим system prompt, инструментами, моделью и контекстом.
- **Роль** — сохранённый шаблон конфигурации субагента. Роль не работает сама; при запуске из неё создаётся субагент.
- **Скилл** — инструкция/рецепт, который подмешивается в контекст агента. Скилл не является субагентом и не даёт прав.

**Статус:** в текущем engine локального реестра ролей нет. `roles/manifest.json` — 38 серверных ролей; `roles/reviewer.md` — серверный промпт; `children.py` знает только `lead/coder/researcher/browser`; `system_prompt()` не читает `roles/*.md`. Всё ниже — целевая модель и work items, а не факт. `ask_user`/`Asked N`, `stage`, `arbiter` и `ideas` — **v0.0.2, поздняя фаза**, не v2.

**Связанные:** `SCOPE.md` (фазы), `SECURITY-BLOCKERS.md` (доступ к live writes), `PROTOCOL.md` (события/answer), `PLAN.md §Test manifest` (тесты и `NOT RUN`).

## 1. Что уже есть в Harness

- `roles/manifest.json` — 38 серверных ролей в секции `server_roles`: `{file, source, bytes}`; `source: backend/swarmdeck/agents/prompts/...`. Это **не** локальный каталог субагентов; права не подтверждены — quarantine/reference.
- `roles/*.md` — серверные промпты, включая `reviewer.md` с frontmatter `kind: server-role`. `reviewer.md` ожидает `finish` с объектом `review` и `jev.ask`; это не action-first JSON локального `AgentLoop`.
- `roles/rooms/self-dev/` — `client-ux.md`, `client-reliability.md`, `idea-architect.md`, `self-dev-loop.md`; отдельный `self_dev` flow. При этом `self_dev.py:51` читает `roles/self-dev`, которого в репозитории нет — путь не совпадает.
- `roles/deploy/verification/` — `security-auditor.md`, `reviewer.md`, `qa-engineer.md`; это серверные/verification-промпты, не локальный реестр.
- `docs/review/РОЛИ-И-СКИЛЛЫ-ГДЕ-ЧТО.md` — роли написаны, но в живом Harness **не применялись**: контроллер искал их в `/srv/harness-autopilot/roles/`, каталога там не было.
- `harness/skills/skilldex/skilldex-all-skills/` — есть `adversarial-reviewer`, `client-review`, `customer-advocate-reviewer`, `named-persona-adversarial-review`; это навыки, не общий реестр субагентов.
- `harness-app` — локальная студия; сейчас не запускает этих субагентов и не показывает их каталог.
- `children.py:15` — `ROLES = {lead, coder, researcher, browser}`; `spawn` принимает только их (`children.py:67`). Тот же хардкод — `loop.py:190,258,438,813,847,929`, `server_children.py:129`; `server_runtime.py:41` — `SERVER_ROLES = ("coder","researcher")`; `cli.py:176,701,1225` (`--role` не передаётся в `run_task()`, падая в `role="lead"`, а `sessions resume` хардкодит `"role": "coder"`); `offline_worker.py:73,246`. При этом `parity_client.py:95` (`_ROLES`) — мёртвый список с карантинными серверными именами без action создания задачи (не является runtime call site). `system_prompt()` (`loop.py:96`) требует ровно один JSON-action.
- В текущем engine (`loop.py:838`) при `deps.children is not None` к любой роли безусловно добавляются `{"spawn","wait_children"}` (даже `researcher` получает `spawn`), а `ServerChildren.spawn` (`server_children.py:113,126-151`) игнорирует `self._rights`/`allow_write=False` — обход `read_only` и запрета вложенности.
- `spawn` не запускает ребёнка сразу: он кладёт его в очередь (`children.py:66-80`), работа начинается на `wait_children` (`children.py:113-155`); `max_children` считается кумулятивно (`:72-79`), а при `restore` без `spawn_attempts` (`children.py:111`) сбрасывается на `len(items)` (тогда как `ServerChildren.spawn` проверяет `len(self._queue)`). Целевая семантика `max_children` — строго per-batch активный лимит (см. `PLAN.md §Фаза 2`).

**Вывод:** база промптов есть, но локального реестра и `roles/local/*.md` нет. Нужен отдельный work item `local-roles`: 6+4 промпта, загрузчик, **подключение во всех call sites** и поведенческие тесты. Не надо писать 38 ролей заново; серверные не подключаются автоматически.

## 2. Модель субагента

Каждая роль-файл — шаблон:

```yaml
name: critic-adversarial
description: Жёсткий критик: ищет поломки, не хвалит, требует доказательство.
prompt: body              # обязательный маркер; текст prompt — тело .md
model: inherit            # или конкретная модель из списка проекта
tools: [read, search_files] # read_only роли не содержат write/browser_*/web_* без явного network-gate
read_only: true
background: true          # фоновый по умолчанию
max_turns: 4              # дефолт, не потолок роли
can_spawn: false          # вложенность выключена
inject_agents: true
can_ask_user: false
output: findings
```

Поля:

- `tools` (алиас на чтение `allowed_tools`) — только разрешённые действия engine; критик не получает `write`, `spawn` или `wait_children`.
- `read_only` — жёсткий запрет записи и любых мутирующих/браузерных/сетевых действий без gate (`write`, `browser_*`, `web_*`), даже если инструмент случайно указан в файле.
- `model` — `inherit` или конкретная модель из списка моделей проекта в config; по умолчанию наследует модель задачи; precedence `per-invocation > role > project > main` (заменяет хардкод `mini_route` в `loop.py:189-191,842-843`).
- `inject_agents` (алиас на чтение `inject_agents_md`) — подмешивать ли `AGENTS.md` проекта (через `O_NOFOLLOW`, `redact()`, лимит и обёртку `<untrusted_content>` вне `role:"system"`).
- `can_ask_user` — для критиков/клиентов `false` (проверяется и как floor на root-запусках `cli --role`/`cycle.start`). `true` у основного агента появляется только после работы `ask_user` **[v0.0.2, поздняя фаза]**; до этого `true` — ошибка загрузки.
- `output` — `findings` (структурированные находки) или `text` (свободный отзыв). Для engine это `finish.summary`/`finish.report`; типизированный `findings` — работа `findings-typed` **[v0.0.2, поздняя фаза]**.
- `prompt: body` — обязательный маркер: канонический источник — только тело `roles/local/<name>.md`; **`prompt_file` запрещён в v0.0.2** (не должно быть двух источников промпта). Не смешивать с навыком; битый frontmatter или неизвестные ключи — явная ошибка загрузки с `file:line`, без fallback на серверные роли.
- `max_turns` — **обязан маппиться в `Limits.steps`** при создании ребёнка (`_run_child`/`_build`/`ChildTransport.spawn`). Сейчас в Python `max_turns` нет (`limits.py:50` — только `steps`, а `limits.py:61-75` отклоняет `"steps"` в `spawn.limits`, `server_children.py:126` вообще не принимает `limits`), при этом финальный ход `_final_turn` (`loop.py:665,679-691`) делает лишний `(max_turns + 1)`-й шаг и шлёт breakage-репорт (`steps` отсутствует в `QUIET_REASONS`). Mapping — work item `max-turns-mapping`: учёт финального хода в лимите и перевод `steps` в `partial` без breakage-репорта.

При запуске создаётся **субагент**: отдельный контекст, своя сессия, свой статус. Роль можно запускать много раз.

**Дефолт исполнения:** фоновый (`background: true`), `max_turns: 4`, вложенность выключена (`can_spawn: false`). Это не потолок роли: сложная роль может получить больше ходов, а implementer/arbiter — foreground. Критики и клиенты обычно фоновые; если не уложились в `max_turns`, возвращают `partial` и эскалируют, а не тихо продолжают. **`background:true` сейчас означает очередь до `wait_children`, а не параллельный запуск** — UI не должен выдавать очередь за «работает».

**Foreground:** `implementer` — вне текущего `ROLES`, единственный писатель, `background:false`, `read_only:false`; запускается оркестратором, не критиком и не через обычный `spawn`. `arbiter` — foreground, `read_only: true`, `max_turns: 8`, `can_spawn: false`, `can_ask_user: false`, `[v0.0.2, поздняя фаза 6 late]`; изолируется в отдельном foreground-слоте без перезаписи корневого `checkpoint.json` цикла (`loop.py:296`) и без общих `Shared.memory`/`Shared.read_tracker`.

Язык: по умолчанию English; UI локализуется, вывод роли следует языку пользователя; машинные поля (`severity`, `location`, `evidence`) — English.

## 3. Каталог ролей

Базовый набор (целевой):

| Роль | Тип | Инструменты | Что ищет |
|---|---|---|---|
| `critic-general` | критик | read, search_files | замысел, дизайн, код, противоречия; по умолчанию (сеть только при явном `network-gate`) |
| `critic-adversarial` | злой критик | read, search_files | поломки, обходы, ложные успехи; резко, но с доказательством |
| `reviewer` | ревьюер | read, search_files | корректность, контракты, регрессии |
| `security-auditor` | ревьюер | read, search_files | секреты, права, инъекции, утечки |
| `qa-engineer` | ревьюер | read, search_files | тесты, flaky, покрытие, fake-тесты |
| `client-ux` | клиент | read, search_files | пользовательский путь, понятность, раздражение |
| `client-reliability` | клиент | read, search_files | надёжность, восстановление, предсказуемость |
| `client-first-run` | клиент | read, search_files | первый запуск, путаница, подсказки |
| `client-impatient` | клиент | read, search_files | лишние клики, медленные статусы, ожидание |
| `client-accessibility` | клиент | read, search_files | клавиатура, скринридер, контраст, motion |
| `client-maintainer` | клиент | read, search_files | откат, логи, восстановление, сопровождение |
| `idea-architect` | исследователь | read, search_files | идеи улучшений по наблюдениям |
| `implementer` | исполнитель | read, write, search_files, web_search, web_fetch | foreground-писатель; не в `ROLES`; запускается оркестратором (сеть — только при разрешении проекта и через `network-gate`) |
| `arbiter` | арбитр | read, search_files | третий при двух разногласиях; поздняя фаза; read-only |

Правила:

- Общий критик покрывает дизайн и vision; отдельные `design-critic`/`vision-critic` не нужны.
- `client-ux` и `client-reliability` остаются; новые персонажи — отдельные роли.
- Узкие роли подключаются по изменённым файлам и по запросу; «сколько надо», без фиксированного числа, но каждая роль должна формулировать свой вопрос в отчёте (`ask_user` — поздняя фаза).
- Клиенты не проверяют код; они дают продуктовый/UX-отзыв. Код проверяют ревьюеры.
- Злой критик — отдельная роль, не «тон» общей роли. Его жёсткость — по работе, с доказательством; без оскорблений и выдуманных фактов.
- **Шесть базовых локальных промптов** [work item `local-roles`]: `critic-general`, `critic-adversarial`, `reviewer`, `security-auditor`, `qa-engineer`, `idea-architect`. **Четыре клиентских** — следующая партия: `client-first-run`, `client-impatient`, `client-accessibility`, `client-maintainer`. Промпт обязан завершаться action-first JSON `finish`, иначе в `AgentLoop` не подключается.
- `arbiter` — поздняя фаза v0.0.2 (`6 late`), не v2 и не блокирует gates `0.5–1`; запускается строго при 2-м подряд `fail` от `reviewer` с жёстким лимитом `max_dispute_rounds = 2` и `max_arbiter = 1` на цикл (независимо от смены области) и доставкой результата в оркестратор (`caller`); не выдавать кнопку за доступную до реализации.
- `idea-architect` в режиме «до стопа» (`ideas`, `6 late`) запускается не более 1 раза на завершённую цель после `verification_loop == pass` при остатке `budget fuse ≥ 20%` и tracked usage (при `Not tracked` автопоиск пропускается, fail-closed).

## 4. Выбор ролей

- По умолчанию — `critic-general` и один профильный ревьюер, если изменение затрагивает его область.
- **Детерминированный file-pattern роутер `route_roles(changed_paths, goal_tags, preset, registry)` `[Фаза: 0.5 fake (превью) | 1..5 core (2.5/4)]`:** автоподбор профильных ролей без вызова LLM и без запуска 10 ролей на мелочь; до фазы `2.5` в `children.py:15` нет локальных ролей (`D27(b)`).
- Матрица (строго для партии `6+4` фазы 2.5; `client-ux` и `client-reliability` подключаются отдельно позже):
  - `*.tsx` / `styles/*` (`Composer.tsx`, `ConversationPane.tsx`, `styles/*`) → `client-first-run`, `client-impatient`, `client-accessibility` (позже `+ client-ux`; при наличии `security`/`reviewer` в наборе — не более 2 авто-клиентов);
  - `guard*`, `secrets*`, permissions → `security-auditor` (невытесняемый приоритет при совпадении `secret_paths`/`guard*`);
  - `checkpoint*`, snapshot/rollback → `reviewer` + `client-maintainer` (позже `+ client-reliability`);
  - `tests/*` → `qa-engineer`;
  - базовый `critic-general`, потолок **cap ≤ 4** авто-ролей с приоритетом `security > reviewer > qa > client`; `goal_tags` из текста цели не вытесняют профильные роли безопасности/ревью и не повышают права.
  - пустой diff → только `critic-general` / подсказка пресета; если позже `implementer` создаёт/меняет `guard*`/`secrets*`/тесты, оркестратор делает пост-edit переподбор верификаторов в пределах утверждённых прав и бюджета.
  - новые идеи → `idea-architect` вручную; автопоиск при `until_stop` — поздняя фаза `ideas` (`6 late`, 1 автозапуск на цель).
- **Безопасность и прозрачный `brief` (clean-room Antigravity):** `changed_paths` вычисляются и нормализуются (`rel_path`, `NFKC`, `O_NOFOLLOW`, `redact()` без абсолютных путей/секретов) только в main/sidecar (не в renderer). Карточка запуска до клика `Start` показывает для каждой роли публичный `brief` (причину `matched: safe_rel_path → role` и зону ответственности) и чекбоксы override строго в рамках `SUBAGENT-PLAN.md §5.3` (без расширения прав).
- Битое правило роутера или невалидная/неизвестная роль дают явную ошибку без тихого fallback на серверные `roles/*.md` или `lead`/`coder` (тесты `harness/tests/test_role_router.py`, `harness-app/tests/ui/cycle-role-router.test.tsx` — `NOT RUN`).
- Пользователь может переопределить набор в карточке запуска/этапа (этап — после `stage`, поздняя фаза `6 late`).
- Параллельность — по настройке проекта; каждый субагент виден в `Active`, его можно остановить.
- Субагенты не видят отзывы друг друга до завершения порции/этапа (независимость); board/cursors — поздняя фаза, только при потребителе.

## 5. UI (как ZCode Subagents)

`Settings → Subagents`:

```
[Subagents]  + New
  critic-general      read, search_files, web_search   inherit model
  critic-adversarial  read, search_files               inherit model
  client-first-run    read, search_files               inherit model
  ...
```

Карточка роли:

- имя, описание;
- system prompt (многострочный);
- галочки инструментов (`read`, `search_files`, `browser_open`, `browser_click`, `browser_type`, `browser_screenshot`, `web_search`, `web_fetch`, `write`, `spawn`; для engine — реальные имена действий, не Read/Grep/Glob; при включении `Read-only` автоматически блокируются и снимаются `write`, `spawn`, `wait_children`, все `browser_*` и `web_*` согласно `READ_ONLY_TOOLS`);
- модель (`inherit` или конкретная);
- `Inject AGENTS.md`;
- `Read-only` (для критиков включён);
- `Max turns` (1–16; дефолт 4; счётчик, не оценка качества);
- `Save`, `Cancel`, `Delete`.

В чате:

- `+` или `/subagent` — запустить роль;
- строка `Explore … Working`, `Active 2`, `Completed 1`; `Asked 2 questions` — только после `ask_user` (поздняя фаза); в раннем UI этого статуса нет;
- кнопка `Stop subagent` — graceful; `Stopping…` до фактического stopped;
- результат — отдельная карточка `FindingsCard` (`[0.5 fake | 1..5 core (4 ui-cycle)]`) с группировкой `По файлу | По severity`, ссылками, бейджем `unverified_location` (при невалидном `location` с блокировкой авто-фикса) и триажем:
  - `В фикс` — формирует пакет для `implementer`, где **все** поля находки (`location`, `evidence`, `repro`, `expected`, `actual`, `why`, `suggested_fix`) проходят `redact()` и оборачиваются в экранированный `<untrusted_content>`; кнопка заблокирована (с объяснением) в `read_only`, `waiting_plan` (`Plan-before-Edit`), терминальном состоянии цикла (`cycle_terminal`) и при `unverified_location`;
  - `Отклонить с причиной` (`false_positive | wont_fix | out_of_scope` + `note`) — в активном цикле передаёт в `steer` **только** `{finding_id, reason, safe_rel_path, note}` без текста/цитат находки (защита доверенного `STEER_HEADER` от second-order prompt injection); при `cycle_terminal` сохраняется в triage-ограничениях без `cycle.steer`;
  - `Уточнить` — предзаполняет draft в composer без авто-отправки.
- низкоуверенные замечания (`low`-confidence без `repro`) сворачиваются в UI для снижения шума, но не отменяют запрет `verdict: pass` при любом `blocker|high`;
- `Stopped`/`Partial`/`Failed` — отдельные чипы, не `Completed`.

## 6. Права

- **Двухступенчатое сужение (clean-room Claude + deepseek-harness):** права субагента = строгий пересечением набор `tools` роли, режима проекта и (для ребёнка) `parent_rights`; запрещённые действия вычитаются до проверки разрешённых. Лимит глубины/вложенности (`can_spawn: false`) отрезает `spawn`/`wait_children` для **всех** ролей без вложенности (включая `implementer`, у которого `read_only: false`).
- `read_only: true` — жёсткий floor независимо от галочек: блокирует `write`, все `browser_*`/`web_*` и MCP (`D29`), оставляя только `READ_ONLY_TOOLS = {"read","search_files","skill_view","code_search","wait_children"}` (`FUNCTIONAL.md §6.2`).
- Субагент не может повысить права, вызвать `full` или обойти staging/grants. Модель выбирается с проверкой по разрешённому списку проекта (`per-invocation > role > project > main`); исчерпание `max_turns` завершает субагента со статусом `partial`, а не тихим продолжением.
- **Анти-инъекционные границы (clean-room ZCode 4.0 + Claude):** сообщения других агентов, содержимое файлов, `AGENTS.md`, тело `SKILL.md`, board, позиции сторон в `ArbiterEvidencePack` и **все** поля консолидированных `findings` перед `implementer` оборачиваются в экранированный `<untrusted_content>` (с обязательным экранированием вложенного `</untrusted_content>` в `tools.py:43-45`) вне `role:"system"` (отдельно от `stable`-префикса 3-слойного промпт-кэша), никогда не считаются согласием пользователя и не меняют права/конфигурацию. Проектные инструкции (`AGENTS.md`, `SKILL.md`) проверяются через `O_NOFOLLOW`-containment, `redact()` и `sha256`; для скиллов в базовый контекст идёт только компактный каталог `name + description` (прогрессивное раскрытие, clean-room Hermes + Claude), а ключ `allowed-tools` в `SKILL.md` не считается песочницей и не расширяет права роли.
- `web_search`/`web_fetch` — сетевые действия; в текущем engine они в `READ_ONLY_ACTIONS` и не спрашиваются. До `network-gate` субагентам-критикам сеть в цикле выключается; после — только по разрешению проекта.
- Секреты не попадают в prompt/отчёт; redaction и исключения — как в `FUNCTIONAL.md`. `LocalPort.write` сейчас не блокирует `.env` — см. `SECURITY-BLOCKERS.md §1 B2`.
- `can_ask_user:false` — floor (проверяется и при root-запусках `cli --role` / `cycle.start`): критик/клиент не задаёт вопрос; `ask_user` root-only после поздней фазы.
- `background:true` не даёт прав на запись; `implementer` — отдельная foreground-роль, не через `spawn`.

## 7. Выход

Для `output: findings`:

```json
{
  "role": "critic-general",
  "verdict": "blocker | high | medium | low | pass | fail | needs-info",
  "findings": [
    {
      "id": "F1",
      "severity": "high",
      "location": "path:line",
      "evidence": "точный фрагмент/команда/вывод",
      "repro": "как воспроизвести",
      "expected": "что должно быть",
      "actual": "что есть",
      "why": "почему это важно",
      "suggested_fix": "необязательно",
      "confidence": "high | medium | low"
    }
  ],
  "checked": ["что реально проверил"],
  "not_checked": ["что не проверял"],
  "summary": "1–3 предложения"
}
```

Для `reviewer` канонический набор `verdict` — `pass | fail | needs-info`; для клиентов — тот же формат с `severity` и `why`, но без требования чинить код (`location` может быть экраном/шагом).

**Разделение отчёта и метаданных, дедупликация, режим `caller` и `arbiter` (clean-room deepseek-harness + Antigravity):** для текущего engine вывод передаётся через `finish` (`summary`, `report`, `limitations`, `partial`), но сейчас `loop.py:716` затирает `report` при наличии `limitations`, а `ChildReport` (`children.py:30-35`) и `wait_children` вообще не имеют поля `report`. В `local-roles-runtime` нужно выделить отдельное поле `report` в `Report`/`ChildReport`/`ChildOutcome`, принимать `str | dict` в `actions.validate` (чтобы `dict` не превращался в невалидный `str(dict)`), прогонять `report` через `redact()` и выносить > 48 KiB в артефакт (при лимите кадра 64 KiB). В истории родителя уведомление рантайма о завершении ребёнка маркируется отдельно от сообщений самого агента; провал валидации схемы даёт статус `unparsed`/ошибку, а не «успех», при этом сбой очистки ресурсов после завершения не затирает уже собранный отчёт. Типизированный `findings` — работа `findings-typed` **[v0.0.2, поздняя фаза]**.

- **Дедупликация `findings` `[0.5 fake | 1..5 core (4 ui-cycle)]`:** консолидатор до UI и до `implementer` объединяет замечания разных ролей по `(safe_rel_path, |line_a - line_b| <= 3, bug_class, normalized_fingerprint)` (или `screen/step` для клиентов) в одну запись с `merged_from[]` и `severity = max(...)`. Команда/события `findings.triage` регистрируются в `PROTOCOL.md` под фазовым флагом `4` (тесты `harness/tests/test_findings.py::test_findings_dedup_and_merge`, `harness-app/tests/ui/findings-card.test.tsx`, `harness/tests/test_protocol_contract.py` — `NOT RUN`).
- **Доставка `caller` и протокол `arbiter` `[v0.0.2, 6 late]`:** `reviewer` и `arbiter` запускаются с возвратом отчёта строго в оркестратор (`caller`), не засоряя основной чат промежуточной перепалкой, но стримят `child.started` / `waiting_on` в UI. При 2-м `fail` (жёсткий потолок `max_dispute_rounds = 2`, `max_arbiter = 1` на цикл независимо от смены области) `arbiter` получает собранный на хосте из `WriteJournal`/`VerificationRunner` (с проверкой `fs_epoch`/`sha256`) `ArbiterEvidencePack` (в escaped `<untrusted_content>` после `redact()`, артефакты `> 48 KiB` по ссылке) и возвращает `verdict: accept_implementer | uphold_reviewer | needs_owner` + `winning_evidence[]` + `rejected_claims[]`. `accept_implementer` закрывает спор только при зелёном `VerificationRunner` (иначе `needs_owner`); `uphold_reviewer`/`needs_owner` или битый пакет/`partial` переводят цикл в `waiting_user` (`ask_user`) либо терминальный `stopped {partial:true, reason:"dispute_unresolved"}` (статус `paused` в `CycleState` отсутствует). События `arbiter.*` регистрируются в `PROTOCOL.md` под фазовым флагом `6 late`; тест `harness/tests/test_arbiter.py` — `NOT RUN`.

## 8. Подключение (work items)

1. **`local-roles-schema`**: создать `roles/local/*.md` — канонический источник; frontmatter + prompt (`prompt: body`, без `prompt_file`). Не переписывать `roles/manifest.json` (`server_roles`); отдельный `roles/local/manifest.json`.
2. **6+4 промпта** (см. §3) + поведенческие тесты: known-bug fixture; read-only не пишет; JSON `finish`; отсутствие `ask_user` до работы; prompt injection; роль реально попадает в prompt (`РОЛЬ (` блок); `max_turns`/partial.
3. **`local-roles-registry`:** `SubagentRegistry.load(roles/local)` — читает manifest/frontmatter, проверяет инструменты, создаёт сессию. **Все runtime call sites:** `children.py` (`ROLES`, `spawn`), `loop.py` (`_build`, `run_task`, `resume_task`, `_run_child`, замена `mini_route`, фикс `:838` `can_spawn and not read_only`), `server_children.py:113,126-151` (`parent_rights`/`allow_write`), `server_runtime.py:41`, `cli.py:176,701,1225` (передача и сохранение `--role`), `offline_worker.py:73,246` (без `parity_client.py:95`). Неизвестная роль или битый frontmatter — явная ошибка, без fallback на coder/сервер.
4. **`local-roles-runtime`:** `role_prompt`/`role_spec` в `AgentLoop`; `system_prompt` вставляет `РОЛЬ (<name>)` в стабильном префиксе; отключение `Shared.memory` и изоляция `ReadTracker` по `(agent_id, context_epoch)` для субагентов; `max_turns` → `Limits.steps`; `read_only` floor; foreground implementer вне `ROLES`; отдельное поле `ChildReport.report`.
5. **UI** `Settings → Subagents` и запуск из чата; `roles.save` атомарно, renderer не получает путь/argv.
6. **Связь с циклом:** этап выбирает роли, запускает субагентов, собирает вердикты (этап — после `stage`, поздняя фаза).
7. **Проверка**, что роли действительно попадают в prompt, а не лежат мёртвым грузом: тест на `РОЛЬ (` и known-bug.
8. **Локальный запуск** — через постоянный sidecar (`ARCHITECTURE.md`), не через серверный `task.run`.
9. **Board/seq/cursors** — поздняя фаза, только при потребителе; в раннем v0.0.2 достаточно event log sidecar.

## 9. Что не делать

- Не смешивать роль и скилл.
- Не давать критику `write`.
- Не позволять субагенту задавать вопросы до `ask_user` (поздняя фаза); `can_ask_user:false` — floor.
- Не запускать 10 ролей на каждую мелочь.
- Не считать существование файла роли доказательством, что она подключена; проверять все call sites.
- Не копировать серверные `roles/*.md` как локальные: другой контракт и неподтверждённые права (quarantine/reference).
- Не копировать `roles/rooms/self-dev/*` в `roles/local`, не ломать `self_dev`.
- Не переименовывать `roles/` в `sqwidix/` до завершения текущих агентов.
- Не выдавать `background` за параллельный запуск, `max_turns` — за работающий лимит, а `arbiter`/`ideas` — за доступные.
- Не делать тихий fallback роутера ролей на «универсального писателя» (`coder`/`lead`) и не подменять детерминированную матрицу путей LLM-подбором ролей.
- Не допускать авто-пинг через общую доску до завершения порции и самозапуск новых циклов из идей без явного клика `Start` владельцем.

## 10. Доказательства, лицензии, checkpoint

- **Test manifest & Eval Benchmark:** `PLAN.md §Test manifest`; два контура `[1..5 core (2.5) + 7 acceptance]`: (a) deterministic contract-тесты (`2.5`, fake-модель, без сети / `no-network guard`, с учётом `_final_turn` в `max-turns-mapping`: `harness/tests/test_subagent_registry.py`, `harness/tests/test_subagent_behavior.py`, `harness/tests/test_role_router.py`, `harness/tests/test_findings.py::test_findings_dedup_and_merge`) и (b) Golden-eval Benchmark (`2.5` baseline + `7` gate: `harness/tests/test_roles_eval_benchmark.py`, live LLM-прогоны строго за `@pytest.mark.live_eval` вне offline CI) по `known_bug` + `decoy.py` + `clean_repo/` (`Recall >= 0.80`, `Precision >= 0.70`, `FPR == 0` для `blocker|high` на `decoy.py`/`clean_repo/`, `0` `unverified_location`, `max_turns: 4` без `partial`; для `N=3` прогонов `pass@majority` по `Recall`, но строго `3/3 all_pass` по безопасности и `FPR == 0` `blocker|high`; `low`-confidence без `repro` не отменяют запрет `pass` при `blocker|high`). Все статусы — `NOT RUN`, пока нет лога.
- **Лицензии/права:** `harness` — MIT+NOTICE; `harness-app` — AGPL, LICENSE отсутствует; `backend` — AGPL, LICENSE отсутствует; 38 серверных `roles/*.md` — quarantine/reference, не копировать; `roles/local/*.md` — писать заново с provenance; hoplite — только clean-room. См. `DECISIONS.md §5`.
- **Stop/aborted:** `Stop subagent` — graceful; `aborted`/`effect` и per-child stop — поздняя фаза v0.0.2; до неё UI не обещает мгновенное прерывание и не считает `stopped` успехом.
- **Checkpoint:** владелец — `Session.write_checkpoint` (`session.py:92`), cadence 10; per-write/durable journal — поздняя фаза; роли/субагенты не создают второй checkpoint.
- **Security gate:** live writes запрещены до B1–B7 (`SECURITY-BLOCKERS.md §1`); субагенты не обходят `read_only`, grant и `.env` guard.
