# P025 · Решение о делегировании · 0.1.7.7 (кандидат)

[Глава 03](../unified-harness/releases/03.md#p025) · [Очередь](../unified-harness/QUEUE.csv) · [Матрица R21](../unified-harness/MATRIX.md#p025) · [Машинное evidence](delegation-profile.json)

02.01.2027 · база P024 `fc2c159264800ca45f071b4b45c2a1f86cc85119`, продукт и тесты `a2384b76f41934b58ff826715b3676002d834521`. **C05: простая работа без детей, разовое owner solo и объяснение фактической координации при делегировании.** Не полный C05-релизный гейт, не версия `done`.

## Существующий путь и минимальная правка

Живой путь уже есть: установленный CLI/обычный sidecar → `run_task` → `AgentLoop` → существующий `ChildManager.spawn` → очередь/worker → дочерний цикл. Роль, effective tool subset, parent MCP inheritance, транспорт, depth/live/queue limits, изоляция, ресурсные проверки P022/P023 и маршруты моделей P024 не заменены новым scheduler. Первый ориентир карточки `children.py` действительно участвует в этом пути.

- Root получает подсказку сравнить пользу самостоятельной части с ожиданием, проверкой и интеграцией; маленькую задачу сделать самостоятельно. Непересекающиеся `brief.files` — заявленный scope, а не доказательство независимости произвольного кода. Shared-folder writers по-прежнему последовательны.
- `owner_requests_solo` читает **только исходную root-задачу**. Поддерживаются отдельные начальные директивы EN/RU: `Work alone.`, `Without subagents.`, `Работай один.`, `Без помощников.` и варианты помощники/агенты/одна; граница — пунктуация, конец или новая строка, включая пробелы перед LF/CRLF. Не общий natural-language parser; произвольная фраза в середине запроса не обещана. Текст файлов, tool results и модельные сообщения не меняют предпочтение; `subagents.txt` и `alone_helper` не директивы.
- При solo `spawn` отклоняется после проверки доступности роли, но **до confirmation и создания ребёнка**; `plan_run` не обходит это ограничение, `plan_split` остаётся описанием плана. Root продолжает разрешёнными инструментами. Флаг — exact bool в checkpoint одной задачи: same-task Resume сохраняет его, новая сессия не наследует, fork сбрасывает без изменения источника. Новых project policy, CLI flag и midflight переключателя нет.
- Принятый локальный spawn до recipe/start записывает `delegation_decision`: `read_only_check/parent_review`, `shared_writer_serialized/shared_write_barrier`, `isolated_work_requested/revision_checked_merge` или `separate_tool_task/parent_review`. `accepted_not_started` не означает выполненную работу. `scope_basis=declared_brief` не является proof; `isolation_verified=false` не скрывается. Worktree назван запрошенным, не уже проверенным.
- Запись решения flush+fsync выполняется до background child effect; ошибка sink возвращается через существующий allocation rollback и ребёнка не запускает. Тест проверяет реальный вызов `os.fsync` перед child provider callback, **не** power-loss эксперимент. Фактический старт по-прежнему повторно проверяет доступность ресурсов.
- `describe_step` показывает reason/state/integration cost в прежней ленте. Renderer считает решение служебной metadata и не стирает прежний permission timeout. Model route/result доступны по прежним P024/child events, новый task store или wire DTO не добавлен.

## Найденная совместимость default simple profile

Installed solo S обнаружила прежний разрыв: `SimpleWriteJournal` не имел `revision/records`, хотя доэффектный intent/checkpoint код обращался к ним. Default simple write/edit падали с `AttributeError` до публикации исправления. Минимальный adapter теперь возвращает `revision="unversioned"`, пустые records; exact versioned binding выполняется только для настоящего versioned journal.

Atomic transaction/checkpoint callbacks, running/completed tool intent и stop-before-publication сохраняются. Simple не выдумывает `tool_write_binding`, `writes.jsonl`, version blobs или durable after proof. Отдельный negative recovery: даже если файл уже содержит ожидаемые after bytes, незавершённый unversioned intent остаётся `unknown_outcome`, без reconcile и автоматического replay. Это compatibility-фикс живого пути карточки, не добавление versioned recovery в simple.

## Red → green и независимое ревью

Отдельные прогоны; повторяющиеся тесты не суммируются:

| Регрессия до исправления | Фактический red |
|---|---|
| Solo игнорируется, нет решения о координации | 7 failed, 1 passed, 1.10 s |
| `plan_run` обходит solo; `subagents.txt` ошибочно принят за директиву | 2 failed, 13 passed, 1.18 s |
| Delegation metadata стирает прежний timeout | 1 failed, 24 skipped, 2.03 s |
| Пробелы перед newline, отсутствие fsync до effect, simple write/edit adapter | 5 failed, 15 passed, 1.72 s |
| Новый loop→intake import нарушает core boundary; старый тест ждёт отсутствие всех событий после принятия | 2 failed, 197 passed, 23.39 s |

Reviewer сообщил два P2: newline boundary и crash-durable запись rationale. Оба воспроизведены до фикса; узкий повторный review этих двух блоков не нашёл конкретного остаточного дефекта. Reviewer не проверял simple adapter, не запускал installed/native и не выдавал общий clean bill.

Архитектурный red исправлен переносом parser в существующий core `children.py`, без изменения architecture guard или allowlist. В owner-restore тесте до allocation fence по-прежнему нет событий и runner calls; после принятия требуется ровно `delegation_decision/accepted_not_started`, права каталога/recipe, binding и отсутствие раннего runner сохранены.

## Установленный CLI/sidecar: S, solo, M

[Воспроизводимый сценарий](../../checks/direct_delegation.py) использует настоящий installed executable вне checkout и обычный JSONL sidecar. Каждый случай имеет новые приватные HOME/temp/work, HTTP provider только `127.0.0.1`; реальных ключей и пользовательского HOME нет.

| Случай | Provider POST | Реальных детей | Проверенный результат |
|---|---:|---:|---|
| S | 4 | 0 | Root исправляет calc.py; четыре unittest, finish/non-partial |
| Solo, модель просит spawn | 5 | 0 | Host отказывает до spawn confirmation; root сам исправляет calc.py, четыре unittest, finish/non-partial |
| M | 12 | 2 | Два scoped coder приняты до wait, выполняются последовательно; calc.py и totals.py, trusted integration pass, finish/non-partial |

В M `price-part` получает `calc.py`, `csv-part` — `totals.py`, согласован формат `amount;discount`. Host journal у обоих честно сообщает `shared_writer_serialized/shared_write_barrier`, `declared_brief`, `isolation_verified=false`. Root читает оба результата. Доверенный allowlisted `VerificationRunner`, а не model shell action, запускает installed Python `check_integration.py` и проверяет `total("199;10\n100;0")==279`, ValueError с `line 2` для неверной второй строки, `price(251,17)==208` и четыре unittest. Фактическая integration receipt: `279; line 2 rejected; unit tests passed`.

Итоговый calc.py SHA-256 во всех трёх случаях: `6cb7523d5ceadb749deb1040c9af6db8d03e79df1fa83e4097c860c57a08b928`. Synthetic POST проверяются на отсутствие `max_tokens`, `max_completion_tokens`, `max_output_tokens` по A20. Это не benchmark и не полный parallel/conflict/lost-worker M; независимость произвольных частей не доказана по одному brief.

```bash
python3 -I -B checks/direct_delegation.py "$ENGINE/bin/sqwidix" /absolute/new/private/output
```

## Настоящий Electron

После финального wheel и переноса core helper: `cycle-real-sidecar.spec.ts -g 'P025|P001'` — **3 passed за 16.9 s**. Реальные main/preload/sandbox/renderer, composer, installed sidecar и HTTP model client; loopback ответы, native selections/consent — синтетические.

- Solo: 3 POST, 0 permission requests, 0 children; journal `owner_solo/not_started/none`, служебный step виден.
- Обычный researcher: 5 POST, 1 реальная owner permission, 1 actual child; journal `read_only_check/accepted_not_started/parent_review`, isolation_verified false; child observation/result доступны.
- P001 S через Desktop проходит без необязательного mini и старого SwarmDeck.

Предшествующий широкий compatibility run дал **7 passed за 40.4 s**: P017 close/reopen, P023 resource Resume, оба P024 mini случая, оба P025 и P001 S. Он выполнен до parser-only relocation; финальные три **перекрываются** с ним и не превращаются в десять уникальных tests.

## Окончательные выборочные проверки

Python 3.14.6 / pytest 9.2.0, private HOME/TMPDIR на `/home`, `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`:

```bash
PYTHONPATH="$PWD/harness/src:$PWD/harness-remote/src" \
 python -B -m pytest -p no:cacheprovider -q --tb=short \
 harness/tests/test_delegation_decision.py harness/tests/test_child_delegation.py \
 harness/tests/test_intake.py harness/tests/test_resume.py \
 harness/tests/test_v0146_z2_children_events.py harness/tests/test_resource_held_queue.py \
 harness/tests/test_cycle_profiles.py harness/tests/test_intent_boundaries.py \
 harness/tests/test_child_pending_restore.py harness/tests/test_child_owner_restore.py \
 harness/tests/test_optional_light_model.py harness/tests/test_local_session_archive.py \
 harness/tests/test_phase_m_architecture.py
```

**200 passed за 23.77 s**, не полный suite. Отдельно existing REUSE selections: `test_z1d_trust_mcp.py -k h08_s02_03` — **2 passed, 12 deselected за 0.22 s**; `test_z4c_tools_subagents.py -k 'liveness or checked_seat_stop or progress'` — **6 passed, 6 deselected за 0.49 s**. Эти два bounded selections не входят в 200.

Node 24.22.3 / Vitest 5.0.5: protocol-contract, cycle-display-status, cycle-terminal-truth, cycle-receipt, cycle-event-order, cycle-window-lifetime, cycle-snapshot-recovery с `--maxWorkers=1` — **80 passed в 7 файлах за 8.40 s**. Оба `tsc --noEmit` (tsconfig.json/tsconfig.node.json) exit 0; main/preload/renderer build и verify-build exit 0. Renderer entry меньше 320 kB; точные bytes и SHA — в machine profile.

Wheels собраны из собственных source copies уже установленным setuptools, поставлены offline/no-deps в отдельный engine. **253 harness + 1 sqwidix + 22 remote** Python-файла побайтово совпадают с final branch. Стенд `.git/sqwidix-local/stand/p025/`, короткий temp `.tmp/p025`, свой Xvfb с локальным library path только для этого процесса. Пользовательские builds/configs, сторонние процессы и исходный unified-plan не изменены.

Пять precommit guards exit 0: secret scan **5383 файлов / 179 прежних аттестованных / 0 новых**, unwired **275 modules / 250 reachable / 0 errors**. После добавления product SHA и verified evidence все пять повторены с exit 0, те же scanner/unwired counts; очередь **25 verified / 110 waiting**, все зависимости verified. Точные log hashes — в machine profile. Guard rules, architecture boundaries, allowlists и attestations не ослаблялись.

[Машинный профиль](delegation-profile.json), SHA-256 `4f1f6fbeca6bb483011d61be26e368769bd5bcb13f80032ea35af37e051d968e`: red/green log hashes, native overlaps, installed receipts, exact wheel/build sizes и SHA, оба набора guards. Это агрегат фактических проверок, не release attestation.

## Индивидуальный разбор

Чужой код не переносился. Прочитаны локальные clean-room описания: `infra/lore/reverse/river-full-reverse/cleanroom/12-conformance-tests.md:397–402`; шесть индивидуальных `na/not_applicable` в [VECTORS](../unified-harness/VECTORS.csv), R21 в MATRIX:

- **TV-WARP-01:** точные 11 WarpOp и размеры SpawnRelationship/SpawnRole/SendKind — API River, не собственный C05 selector. Чужие DTO/counts не добавлены.
- **TV-WARP-02:** `authority_over` с пятью outcomes и приоритетом delegate→parent→reports_to — чужая authority ladder. Свои role/tool-subset и parent inheritance проверены отдельно, это не River conformance.
- **TV-WARP-03:** user-only/workflow/display/setup наборы действий — не собственный action catalog и не rationale делегирования. Enum sizes не перенесены.
- **TV-WARP-04:** Parent/Captain/ActsForUser `on_behalf_permits`, lifecycle и queued rewrite не имеют соответствующего локального API. Solo сужает одну задачу и не выдаёт новую authority.
- **TV-WARP-05:** cross-warp/new_warp/shared_host spawn topology не соответствует local/worktree/shared Sqwidix. Свои target/isolation gates не выданы за чужой warp namespace.
- **TV-WARP-06:** sibling lookup same-warp/delegate/Retired/self — не поверхность локальной связи детей; sibling routing здесь не добавлялся.

[REUSE](../unified-harness/REUSE.csv) сохраняет исторические `take/accepted/verify_existing`:

- **H08-S02-03:** parent MCP declarations имеют приоритет, ребёнок не расширяет tool subset. Существующий `ChildManager` path и два focused tests проверяют реальное spawn→runner наследование и отказ до runner; новый MCP policy не создавался.
- **H08-S10-11:** existing worker session/activity/resumability, honest unknown/not_verified, checked-seat-stop preconditions и progress проверены шестью focused tests; LocalPort/ACP wiring прочитана. Это не внедрение всей внешней worker taxonomy и не production гарантия принудительного прекращения Python thread. Stop request не объявлен terminal receipt.

Расхождение ориентира с кодом отсутствует: `children.py` уже действующий owner делегирования. Устаревшие пути источников в исторических документах не использовались; actual clean-room после переезда прочитан в `infra/lore/reverse`. Журналы чужих агентов и секреты не открывались.

## Откат и пределы

Для одной задачи использовать supported owner solo, сохранить `plan_split` описание, выполнять доступные части root. Рецепты уже начатых детей и неизвестные эффекты не удаляются и не повторяются автоматически. Source rollback убирает новое предпочтение/rationale, не отменяет исполненные изменения; старый reader не обеспечивает новый solo-контракт. Simple остаётся unversioned, совпадение bytes не разрешает reconciliation.

Ядро stdlib-only; новые внутренние импорты относительные; девять core-команд, ToolPort и лицензии MIT core/remote, AGPL-3.0-or-later Desktop сохранены. Нет нового scheduler/global reservation, доказателя независимости arbitrary code, midflight solo API, реальных provider/quality/perf/energy испытаний, full suite/CI, Windows/macOS, параллельного conflict/lost-worker M или принудительного kill guarantee.

Main/теги/Draft/Release/пакеты/production/живой Telegram не трогались. Следующая карточка — P026 после verified P025.
