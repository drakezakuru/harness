# P026 · Короткий бриф ребёнку · 0.1.7.8 (кандидат)

[Глава 03](../unified-harness/releases/03.md#p026) · [Очередь](../unified-harness/QUEUE.csv) · [Матрица R22](../unified-harness/MATRIX.md#p026) · [Машинное evidence](brief-profile.json)

02.01.2027 · база P025 `dbb68d734142d1eb4712a829edfccb9c73ec52de`, продукт и тесты `3fd75a4f4a47172d7c52b157bbc432fbde6c177e`. **Самодостаточная часть без копирования чата; актуальные права и остаток времени/шагов в child request.** Не полный distributed A13 или релизный гейт, не версия `done`.

## Существующий путь и пробел

Ориентир `child_transport.py` уже задаёт stdlib Protocol серверных spawn/wait/collect и consumption ID. Его сигнатуры не нуждаются в новом envelope. Действующий локальный путь: CLI/обычный sidecar → `AgentLoop` → `ChildManager.spawn` → `normalize_brief`/`_brief_goal` → существующая очередь → `_run_child` → новый `AgentLoop` и отдельные messages. Никакого нового транспорта/DTO/scheduler не создавалось.

Уже было и проверено, а не переписано:

- normalized brief несёт objective, workspace-relative files, done_when, checks; секретные/escaping пути и неизвестные поля отвергаются, текст redacted;
- effective role/tool subset и MCP inheritance проверяются до allocation, неизвестная роль возвращает reason; root сохраняет описание своей части;
- новый child conversation не получает родительские assistant/tool observations; свои инструкции/роль/разрешённая project memory строятся отдельно;
- `workspace_capabilities` хранит project facts по устойчивому folder token, даже когда A/B используют один session state dir;
- actual child execution использует прежний общий Budget и stricter child limits, role result schema, safety/permission/resource gates.

Пробел: остаток времени/шагов становился виден модели лишь после срабатывания порогового reminder. При первом запросе и ожидании очереди не было явного актуального host-снимка. Новый тест воспроизвёл это до исправления.

## Минимальное изменение

В `loop.py` добавлен `_child_request_messages`, вызванный **внутри actual `_invoke`, после model_turn lock и budget admission, до exact query journal**. Только depth>0:

- копирует message dicts, не меняя pinned system prefix и durable `self.messages`;
- дописывает в существующее первое user content блок `## Контракт ребёнка` с JSON: effective `allowed_tools`, текущий permission_mode, remaining_seconds, remaining_steps и `finish.params`/role-schema result format;
- остаток времени — минимум действующих seconds/minutes минус elapsed общего дерева, включая время до старта и Resume prior; шаги — действующий child ceiling минус его текущий step;
- если потолок не задан, значение `null`: новый срок/лимит не выдумывается. Ни токенов, ни ограничения длины результата не добавлено;
- каждый новый HTTP invocation, empty-response или разрешённый context-length retry получает свежий снимок, без накопления старых контрактов в истории;
- image-list content получает новую list с текстовой частью, исходные image parts не модифицируются.

Это **описание** действующих прав/остатка, не новая authority или бюджет, не отмена soft-final поведения. `allowed_tools` по-прежнему подчиняются permission/safety/plugin/phase gates; роли не получают shell/spawn/ask_user через metadata. Existing custom result schema остаётся в system и проверяется прежним validator. Изменения deadline accounting/возврата reservations относятся к P029, не спрятаны в бриф.

## Red → green и reviewer

| Отдельный прогон | Результат |
|---|---|
| Новый compact-input/current-budget regression до фикса | 3 failed, 2 passed, 1.13 s |
| Первый focused green с соседними brief/model/event/core guards | 44 passed, 25.97 s |
| Дополнительные empty/413 retry, restored elapsed+step, image-list, query/history границы | 9 passed, 1.50 s |
| Расширенная совместимость до исправления старого ожидания событий | 1 failed, 190 passed, 81.24 s |
| Финальный тот же bounded selection | 191 passed, 81.69 s |

Последний red — прежнее `events==[]` в `test_phase_i_subagents.py` после уже принятого legacy worktree spawn. P025 теперь честно выдаёт delegation_decision. Ожидание заменено ровно на этот kind/reason/isolation_verified=false; assertions `worktree=True`, отсутствие strict marker у legacy и все safety/isolation gates сохранены. Это stale test expectation, не новая worktree политика.

Узкий независимый static review request helper/callsite/tests не нашёл конкретного дефекта. Reviewer тесты/сборки не запускал, parent results не подтверждал. Замеченные пробелы покрытия retry/Resume/image-list закрыты последующими focused tests; custom result schemas дополнительно проверены существующим phase-I набором. Общая безошибочность всего проекта не заявляется.

## Установленный CLI/sidecar

[Сценарий](../../checks/direct_brief.py): настоящий installed executable вне checkout, HTTP-модель и JSONL sidecar, приватные HOME/TMPDIR/work; provider только `127.0.0.1`, реальных keys/HOME нет. Фактические `queries.jsonl.messages` совпали с каждым отправленным HTTP `messages`, включая новый host contract.

| Случай | Provider POST | Реальных детей | Проверенный исход |
|---|---:|---:|---|
| Brief + unknown-role | 7 | 1 | Root читает private observation, получает unknown-role reason, выдаёт researcher только value.txt; child читает 42 и завершает, parent finish/non-partial |
| M с parent delivery pause и fresh-process Resume | 13 | 2 | Два scoped coder завершают price/CSV, root получает synthetic401, второй sidecar Resume продолжает root без повторного child start; trusted integration pass |

В brief оба child requests содержат objective/files/checks/done_when и actual effective read-only tools, seconds ≤40, steps 6→5. Root private goal/observation и synthetic notes соседнего проекта отсутствуют. Отдельный unit test создаёт **два настоящих workspace-keyed project-memory store** в общем state dir: A fact присутствует у A child, B fact отсутствует; это stronger memory-isolation evidence, чем одно отсутствие файла B в HTTP.

M использует прежние P025 parts: calc.py и totals.py, общий формат `amount;discount`, два последовательных writer. Сначала родительский provider отвергает **запрос уже после готовых частей** HTTP401. Его root checkpoint сохраняет две наблюдённые квитанции; shutdown и новый обычный sidecar с явным Resume не выполняют новые children. Первый resumed model input содержит `PRICE-PART-READY-P026` и `CSV-PART-READY-P026` по одному разу. Root дочитывает оба файла и доверенный allowlisted VerificationRunner проверяет `total("199;10\n100;0")==279`, ошибку `line 2`, `price(251,17)==208` и четыре unittest; фактическая receipt `279; line 2 rejected; unit tests passed`.

**Граница A13:** это реальный local engine-parent generation-delivery pause и fresh-process Resume, не убитый worker, не намеренная потеря transport packet до приёма child receipt и не полная distributed exactly-once гарантия. Existing `test_server_children_recovery.py` в финальном selection отдельно проверяет FakeTransport crash-after-spawn, terminal collection, повторный Resume, consumed result IDs и stale attempts; это не реальный сервер.

Status в новом процессе не восстанавливает прежнюю in-memory child list автоматически (наблюдены 2→0), при этом engine history/results доступны и child starts остаются два. Это не скрыто и не исправлялось unrelated UI rewrite. P014 status/tail recovery, 500-event Electron ring и advanced durable EventLedger — отдельная поверхность; simple profile не обещает исторический durable event replay. `verified` карточки не означает устранение произвольно старых UI event gaps или весь A13-гейт будущих P027–P030.

Два ранних live failures — **fixture-only**, не продуктовый red: поиск настоящего newline в сериализованном JSON неверно посчитал child posts; затем fixture ожидала прежние in-memory children в новом sidecar. Исправлены assertions подсчёта и запись фактических status counts, product gates не менялись.

```bash
python3 -I -B checks/direct_brief.py "$ENGINE/bin/sqwidix" /absolute/new/private/output
```

A20 проверяется на всех POST: token ceilings не отправляются. HTTP401 не маскируется как успех первой фазы; профили сохраняют partial/model_error → finish/non-partial.

## Настоящий Electron

`cycle-real-sidecar.spec.ts -g 'P026|P025|P024|P023|P001|P017: close'`: **8 passed за 47.3 s**. Настоящие main/preload/sandbox/renderer, composer, owner Allow и installed sidecar; provider responses и native selection/consent — синтетика.

Новый P026: 6 POST, 1 actual child, 2 child requests. Root private plan/observation не попадают в child exact query, scope/checks видны; effective read-only tools без write/spawn, current time/step limits, одинаковый pinned system. Завершённая child observation получена root. Дополнительно P017 close/reopen, P023 resource queue/Resume, оба P024 mini случая, оба P025 solo/accepted и P001 S сохранили результаты. Эти восемь не суммируются с прежними версиями как новые уникальные tests.

## Окончательные выборочные проверки

Python 3.14.6 / pytest 9.2.0, private HOME/TMPDIR на `/home`, `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`:

```bash
PYTHONPATH="$PWD/harness/src:$PWD/harness-remote/src" \
 python -B -m pytest -p no:cacheprovider -q --tb=short \
 harness/tests/test_child_brief_context.py harness/tests/test_child_delegation.py \
 harness/tests/test_subagent_behavior.py harness/tests/test_subagent_registry.py \
 harness/tests/test_phase_i_subagents.py harness/tests/test_server_children_recovery.py \
 harness/tests/test_child_pending_restore.py harness/tests/test_resume.py \
 harness/tests/test_delegation_decision.py harness/tests/test_optional_light_model.py \
 harness/tests/test_v0146_z2_children_events.py harness/tests/test_phase_m_architecture.py
```

**191 passed за 81.69 s**, bounded selection, не full suite. Прежние 44 и дополнительные 9 входят в финальные 191, не прибавляются к ним.

Node 24.22.3 / Vitest 5.0.5: protocol-contract, cycle-display-status, cycle-terminal-truth, cycle-receipt, cycle-event-order, cycle-window-lifetime, cycle-snapshot-recovery с `--maxWorkers=1` — **80 passed в 7 файлах за 8.83 s**. Оба `tsc --noEmit` (tsconfig.json/tsconfig.node.json), main/preload/renderer build и verify-build exit 0; renderer entry **189955 bytes** <320 kB.

Собственный offline/no-deps engine установлен из source-copy wheels уже установленным setuptools; **253 harness + 1 sqwidix + 22 remote** Python-файла побайтово совпали с final branch. Private stand `.git/sqwidix-local/stand/p026/`, короткий `.tmp/p026`, свой Xvfb/library env; удалён только свой dist symlink, app-dist сохранён. Пользовательские builds/configs, main, исходный unified-plan и чужие процессы не затрагивались.

Пять precommit guards exit 0: secret scan **5387 файлов / 179 прежних аттестованных / 0 новых**, unwired **275 modules / 250 reachable / 0 errors**. После product SHA и verified evidence все пять повторены с exit 0 и теми же counts; очередь **26 verified / 109 waiting**, зависимости verified. Guard rules/allowlists/attestations и architecture test не ослаблялись.

[Машинный профиль](brief-profile.json), SHA-256 `760322358e0cd842ba66c12e68f7426a528852802340a7981ae5be9749739416`: red/green log hashes, exact installed requests, parent Resume receipts, native observations, wheel/build SHA и оба набора guards. Это агрегат проведённых проверок, не release attestation.

## Индивидуальный разбор

Чистое описание прочитано по фактическому relocated пути `infra/lore/reverse/river-full-reverse/cleanroom/12-conformance-tests.md:413–414`, invariants `389–390`. Сторонний код не переносился, новых решений REUSE у P026 нет.

- **TV-WARP-17 / I-WARP-16:** SetParent/SetWaiting, waitingFor в phone_indicator/sidebar_pending и неизменность PHONE_THREAD_FIELDS — чужая topology/UI API, не compact child brief. Индивидуальный `na/not_applicable`, R22; свой project isolation и parent Resume не являются conformance этих handlers.
- **TV-WARP-18 / I-WARP-17:** Chief-of-Staff delegate-only state, notify_recipient=None, owner_alert и nonblocking ask_question delegate/persistent — чужая authority/runtime поверхность. Brief не выдаёт эти полномочия и не добавляет delegate API; отдельный `na/not_applicable`, R22.

## Откат и пределы

Удаление request-time metadata возвращает прежний goal+brief путь, не стирая part descriptions, recipes, partial receipts и root history. Неразрешённую роль/транспорт исполняет сам родитель, не fallback с расширением прав. Неизвестные эффекты не повторяются по одному Resume, старый checkpoint не становится новой authority.

Core stdlib-only и новые internal imports не добавлялись; 9 core CLI, ToolPort, MIT core/remote и AGPL-3.0-or-later Desktop сохранены. Нет нового scheduler/graph/file claims, усиления прав, глобального budget reservation, whole-chat copy, лимитов токенов/длины результата, real-provider quality/perf, full CI/stress, Windows/macOS, forced worker loss, arbitrary old UI-tail recovery или релиза. Следующая карточка — P027 после verified P026.
