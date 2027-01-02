# P023 · Приоритет игры и интерфейса · 0.1.7.5 (кандидат)

[Глава 03](../unified-harness/releases/03.md#p023) · [Очередь](../unified-harness/QUEUE.csv) · [Машинное evidence](recovery-profile.json)

02.01.2027 · база P022 `8d5e11f33e092c04ae98446e3cbeafc96fd1a112`, продукт и тесты `9643e7f35e13e56cc413eed6c0ab3f69a43d1e5f`. **Локально проверены C04 для выдачи ещё не начатых детей, устойчивого восстановления и сохранения очереди; A23 — короткое сравнение installed CLI.** Это не полный нагрузочный/релизный гейт, не версия `done`.

## Существующий путь и границы изменения

Ориентир `distributed/scaling.py` содержит stateless `AutoScaler.desired()` и логический `WorkerPool`, не обычный local CLI. Его busy-slot non-preemption уже полезен, но cooldown/hysteresis/healthy streak там нет. Read-only lookup подтвердил отдельный optional module-main/programmatic путь; архитектурную границу не ломали, distributed в минимальное ядро не импортировали. Нового task store или параллельного scheduler не создавали.

- В существующем stdlib `resource_passport.py` добавлены `ResourceGovernor`/`ResourceIssuance`. Измеренная нехватка RAM/CPU/temp либо stale/unknown закрывает выдачу; уменьшение hard cap действует сразу. Консервативная стоимость child остаётся 256 MiB/250 millicores плюс owner reserve 512 MiB/0.25 core, как в P022. Это оценки, не peak workload measurements или atomic reservations.
- Выход из ограничения требует дополнительного запаса 256 MiB/0.25 core и свежих уникальных наблюдений на протяжении 5 секунд. Затем возвращается один слот; каждый следующий уровень требует собственного устойчивого запаса. Gap между уникальными снимками больше TTL 15 s, stale, неизвестный ресурс и регресс часов не приносят recovery credit. Повторное чтение того же snapshot не заменяет новый замер.
- Root checkpoint сохраняет только schema/slots/limited/max_slots, не прежний healthy streak и не полномочие на capacity. Resume ограниченного состояния начинает с нуля; смена max_parallel читается относительно сохранённого cap и тоже требует нового подтверждения ёмкости. Неверный тип/схема/набор полей fail-closed.
- `ChildManager` использует существующую owner-bound `_pending` очередь и recipe/resume/rights bindings. `wait_children` выбирает только допустимую часть, повторяет проверку перед следующим dispatch и после ожидания readers. Фактический `_run_child` проверяет до observer/worktree/model; поздний отказ `ResourceDeferred` означает **эффект не начался**, а не terminal receipt. Известный не начатый ID возвращается в прежнюю очередь с исходными привязками; unknown-эффекты сюда не попадают и не replay-ятся.
- Уже работающий reader может штатно закончить; Python-потоки и trusted процессы принудительно не останавливаются. Непустая управляемая очередь не позволяет model finish закрыть checkpoint как completed: отчёт становится `waiting_resources`, partial, finished=false. После обычного wait или явного Resume выдаётся прежняя очередь, не новый start/spawn.
- Удержанный background переносится в ту же pending очередь как foreground для последующего ожидания. Старое background-владение заканчивается атомарно с requeue; оно не вправе финализировать ребёнка, который уже выдан другому waiter. Не создаётся ложный crash/result до исполнения.
- Полностью held batch освобождает неиспользованный cycle reservation через `Budget.release_cycle()`, без расхода и утечки; пакет с реально исполненной частью сохраняет прежний учёт cycle. Бюджет — время/шаги/циклы, token ceilings не добавлены.
- Sidecar/Python/TypeScript reducers согласованно принимают `waiting_resources` как stopped/partial с checkpoint. Desktop показывает «Ожидание ресурсов» и обычный Resume. `resource_issuance` — служебная metadata, не сброс permission timeout. Строгие TS поля legacy child.started/finished дополнены уже существующим Python `task_id`, иначе эти события создавали gap перед child feed; неизвестные поля продолжают отвергаться.

Сохранены stdlib-only ядро, относительные новые импорты, девять core-команд и ToolPort/ChildStrategy.spawn сигнатуры. Нового shell/model action, внешнего кода и runtime-зависимостей нет. Лицензии MIT core/remote и AGPL-3.0-or-later Desktop не менялись. Тесты используют приватные HOME/temp, synthetic metrics и loopback provider; A20 проверен по POST keys.

## Red → green и узкое ревью

Отдельные машинные прогоны, не сумма уникальных тестов:

| Сценарий до изменения | Red |
|---|---|
| Норма–пик–дрожание–норма; очередь и Resume | 9 failed, 0.53 s |
| Pressure во время выдачи пакета, busy reader | 2 failed, 2 deselected, 6.17 s |
| Deferred background получил ложный terminal | 1 failed, 1 passed, 4 deselected, 0.17 s |
| Clock reviewer: duplicate скрывает gap; преждевременный следующий слот; cap 4→2/2→4 | 4 failed, 7 deselected, 0.26 s |
| Queue reviewer: поздний background отказ; ownership race; расход cycle без исполнения | 3 failed, 6 deselected, 0.44 s |
| Python strict validator не принимает waiting_resources | 1 failed, 22 deselected, 0.14 s |
| UI protocol/metadata/headline | 3 failed, 34 passed, 3.73 s |
| Task-bound child.started отвергнут по task_id | 1 failed, 11 skipped, 0.400 s |

Clock reviewer и queue reviewer делали только адресный статический разбор, тесты/сборки не запускали. Родитель воспроизвёл находки и исправил их. Короткий follow-up трёх queue fixes не нашёл оставшихся concrete defects **в этих блоках**; clock fixes повторно независимым ревью не проверялись. Ни общего clean bill, ни независимого подтверждения всех результатов не заявляется. Read-only Explore не смог записать собственный worklog из-за ограничений своего типа; это отмечено в родительском журнале, чужие журналы не читались.

В совместимости четыре прежних P022 expectations изменены адресно: при pressure очередь теперь удерживается, а один здоровый snapshot не разрешает немедленный retry/new spawn. Сохранены проверки нулевых child вызовов, конкретного resource_ram_headroom и exact recipe/ID. Успешное восстановление ждёт 5 s synthetic time; не подмена policy на fail-open.

Расширенный первый прогон: **345 passed, 1 failed за 64.32 s**. Причина отдельного старого fallback fixture — test stand расположен внутри `.git`: Git из пустого `.git` marker обнаруживал родительский репозиторий и создавал реальный worktree вместо ожидаемого отказа. Проверено `rev-parse`; только этой фикстуре задан `GIT_CEILING_DIRECTORIES=tmp_path`. Product fallback и assertions видимого journal/error не менялись. Изолированный повтор зелёный; окончательный набор — ниже.

## Installed CLI и настоящий Electron

[Installed scenario](../../checks/direct_recovery.py): свежий установленный `cli.main sidecar`, JSONL start, настоящий session/checkpoint/child и loopback HTTP. Resource wrapper меняет только process-local RAM/CPU и wall clock; OS memory/квоты не истощаются.

1. Ребёнок `root.1`/task_id принят при 8192 MiB. До wait память fixture падает до 16 MiB; ребёнок не стартует, ordinary input.txt read доходит до следующего POST.
2. Model finish сохраняет partial `waiting_resources`, finished=false и тот же owner-bound queue/recipe; первый процесс закрывается с exit 1.
3. Новый installed sidecar получает **явный Resume** того же cycle/session. Первый healthy snapshot выдачу не открывает; через 5 s новых synthetic facts возвращается один слот.
4. Тот же `root.1` реально запускается один раз, завершает работу, queue пустеет; final finish non-partial/exit 0. **8 POST, 1 child start**, входной файл неизменён; token ceilings отсутствуют.

```bash
python3 -I -B checks/direct_recovery.py "$ENGINE/bin/sqwidix" /absolute/new/private/output
```

Final native `cycle-real-sidecar.spec.ts -g 'P023|P022|P021|P001|P017: close'`: **6 passed за 35.7 s**. Реальные Electron main/preload/sandbox/renderer и installed sidecar. P023 повторяет удержание, UI Allow и кнопку Resume; подтверждает same session/cycle, один исходный child ID, один child_spawned и engine agent_started, один resume, восемь POST. P022 поздний headroom, P021 quota/stale, healthy S и P017 close/relaunch также прошли. Наборы ранних повторов перекрываются и не суммируются как уникальные native tests.

Первый native P023 не засчитан: engine журнал показывал один успешный child и пустую queue, но Desktop не принимал task_id legacy событий, из-за чего child feed терялся на gap. После отдельного unit red и exact TS parity реальная UI-проверка прошла. Не заменяли native assertions искусственными событиями или одним engine journal.

## A23 · короткое сопоставление исходного SHA и кандидата

[Сценарий](../../checks/compare_resources.py), исходный installed P022 `8d5e11f`/product `c39cba9`, кандидат `9643e7f`; один Linux host, чередование base/candidate, **3 повтора × 4 профиля × 2 движка = 24 samples**. [Профиль](recovery-profile.json) хранит все сырые времена/peak RSS/result hashes и min/median/max, а не только средние.

| Профиль | Медиана base, s | Медиана candidate, s | Peak RSS median base→candidate, KiB |
|---|---:|---:|---:|
| S | 1.5441 | 1.3599 | 57628 → 58760 |
| M | 1.8162 | 1.9079 | 64664 → 64888 |
| idle | 1.0718 | 0.9706 | 52580 → 52648 |
| long-feed | 2.0095 | 2.1527 | 71204 → 71116 |

Целевые bytes/hash одинаковы между всеми повторами; S четыре unittest и независимый пример проходят. M — canonical CSV `199;10` + `100;0` → **279**, неверная вторая строка → line 2, плюс два независимых reader child checks. Это **не** полный parallel/conflict/worker-loss M-гейт. Long-feed — 20 дополнительных чтений; idle — readiness/shutdown после 0.3 s, не длительный простой.

Время включает synthetic HTTP, init и файловую систему; память — Linux wait4 ru_maxrss отдельного CLI, не PSS дерева Electron. В этой серии M медленнее на ~0.092 s и лента на ~0.143 s; M получает дополнительные замеры/журналирование выдачи. Лента не использует child queue, поэтому её разница не изолирована как эффект governor. При трёх повторах фон/кэш/init могут менять величину: ускорение или статистическая значимость **не заявляются**. Наблюдаемые регрессии сохранены, полный A23/perf gate остаётся отдельной работой, не скрыт зелёным exit.

## Окончательные выборочные проверки

Python 3.14.6 / pytest 9.2.0, private HOME/TMPDIR на `/home`, `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`:

```bash
PYTHONPATH="$PWD/harness/src:$PWD/harness-remote/src" \
 python -B -m pytest -p no:cacheprovider -q --tb=short \
 harness/tests/test_resource_held_queue.py harness/tests/test_resource_recovery.py \
 harness/tests/test_action_headroom.py harness/tests/test_resource_cost.py \
 harness/tests/test_child_pending_restore.py harness/tests/test_child_owner_restore.py \
 harness/tests/test_max_children_per_batch.py harness/tests/test_phase_i_subagents.py \
 harness/tests/test_limits.py harness/tests/test_budget_pre.py \
 harness/tests/test_protocol_contract.py harness/tests/test_resume.py \
 harness/tests/test_midflight_control.py harness/tests/test_phase_m_architecture.py
```

**346 passed за 63.56 s**, это выбранные файлы, не полный suite. Desktop Node 24.22.3 / Vitest 5.0.5:

```bash
node node_modules/vitest/vitest.mjs run \
 tests/protocol-contract.test.ts tests/ui/cycle-display-status.test.tsx \
 tests/ui/cycle-terminal-truth.test.tsx tests/ui/cycle-receipt.test.tsx \
 tests/ui/cycle-event-order.test.tsx tests/cycle-window-lifetime.test.ts \
 tests/cycle-snapshot-recovery.test.ts --maxWorkers=1 --reporter=dot
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.json
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.node.json
```

**80 passed в 7 файлах за 8.95 s**, оба typecheck exit 0. Main/preload/renderer build и verify-build прошли; renderer entry **189955 bytes** <320 kB. Сборки/venv/logs в `.git/sqwidix-local/stand/p023/`, короткий temp `.tmp/p023`, отдельный собственный Xvfb. Worktree dist был своим symlink на stand/app-dist и удалён после native; пользовательская сборка/config не менялась. Оба свежих wheels поставлены offline/no-deps; **253 harness + 1 sqwidix + 22 remote** Python-файла совпали с веткой побайтово.

Пять precommit guards exit 0: scanner **5372 файлов / 179 прежних аттестованных / 0 новых**, unwired **275 modules / 250 reachable / 0 errors**. После evidence все пять повторены с exit 0: scanner **5374 / 179 / 0**, unwired без изменений; очередь **23 verified / 112 waiting**, зависимости P023 verified. Rules/allowlists/attestations не ослаблялись. VECTORS.csv/REUSE.csv машинно сверены: назначений P023 нет.

[Машинный профиль](recovery-profile.json), SHA-256 `c2360852a251a61af389bec3a2850b620079d0344109ad6efa7b95ce8fbd6b44`: exact wheels/build SHA и размеры, machine summaries/log hashes red/green, installed receipts, native и 24 raw A23 samples. Это агрегат выполненных команд, не release attestation.

## Откат и пределы

Откат — ручная пауза и консервативный резерв с сохранённой очередью; неизвестные эффекты не запускать повторно. Новая waiting_resources причина и task_id parity требуют согласованного main/engine reader; старый strict reader может отвергнуть сообщение. Восстановление прежним двоичным движком без governor не подтверждено; новый reader считает legacy checkpoint без governor допустимым, но перед реальной выдачей измеряет факты.

Реализована **локальная выдача ещё не начатых children**, не остановка уже исполняемой компиляции/браузера, не глобальный scheduler между сессиями и не automatic wake daemon. Возобновление — на обычных wait/issuance границах либо явном Resume; без provider busy-poll от отдельного нового сервиса. Не было реальной игры, истощения RAM/quota, PSI/cgroup, Windows/macOS, full suite/CI, stress, sustained pressure, energy или полного A23 benchmark. Без выигрыша на маленьком M не предлагается расширять parallelism.

Теги/Draft/Release, публикация пакетов, production и push main не выполнялись. Следующая карточка — P024.
