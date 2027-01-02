# P024 · Главная и лёгкая модели · 0.1.7.6 (кандидат)

[Глава 03](../unified-harness/releases/03.md#p024) · [Очередь](../unified-harness/QUEUE.csv) · [Матрица H19](../unified-harness/MATRIX.md#p024) · [Машинное evidence](models-profile.json)

02.01.2027 · база P023 `c9ebec8427abed7ae6ddb2c3a091154796d164d0`, продукт и тесты `683fd7d97d9d4de928a8ecdc6b942bd2b6b8764e`. **C05: основной маршрут, необязательная лёгкая модель для недорогого чтения и явный возврат решения родителю.** Не полный C05-релизный гейт, не версия `done`.

## Существующий путь и минимальная правка

Ориентир `model_orchestrator.py` уже содержит оценку сложности, а `config.py`/`cli.py`/`AgentLoop` — необязательную полную конфигурацию `[model.mini]` и `mini_route`. Новый router или model action не добавлялся. Найденный действующий путь: установленный CLI → `_default_deps`/`SidecarServer` → `run_task` → `AgentLoop` → существующий `ChildManager` → дочерний цикл.

- Прежнее автоматическое правило отправляло на mini **любого** researcher/finder, даже с явно сложной задачей, либо любую trivial-задачу, включая пишущего coder. Теперь автоматический mini требует эффективного read-only набора инструментов и отсутствия признаков COMPLEX. Недорогая исследовательская роль или trivial read-only задача может использовать mini; complex, writable и неклассифицированная задача остаются на основной модели с разными причинами. Это консервативная эвристика, не доказательство фактической сложности.
- Приоритет явной модели/профиля сохранён: per-invocation и role/profile не заменяются автоматической mini. Root по-прежнему использует основной либо ранее настроенный architect/editor/profile-маршрут. Новых прав, токенных лимитов, fallback-кандидатов и неявного generation probe нет.
- Выбор записывается через существующий журнал как `model_route` с model/route/reason. `describe_step` выводит эти метаданные в существующую ленту, renderer относит событие к служебным: прежнее предупреждение owner deny/permission timeout не сбрасывается замером/выбором маршрута.
- Child feed для автоматически выбранной mini показывает её Model ID, а не `inherit`. Additive `child_spawned` формируется после определения дочерней модели, до её выполнения; legacy observer и worktree/isolation проверки не ослаблялись. Идентичности cycle/session/child/task_id и формат event DTO не менялись.
- Если mini не завершила задачу, существующая partial-квитанция ребёнка получает именованный `return_to_main`: какой маршрут не завершился и что решение передано родителю. Host не повторяет тот же запрос на другой модели. Главная получает наблюдение, может выполнить собственное разрешённое чтение и закончить по фактическому результату. Полный итог родителя не превращает отказ ребёнка в успешно выполненную дочернюю работу.
- В sidecar optional mini строится из её **полного ModelConfig**, отдельно от кэша явных Model ID. Раньше одинаковый Model ID на двух endpoints возвращал основной транспорт вместо mini. Теперь endpoint/key/параметры mini не теряются из-за совпадения имени. Programmatic deps_factory без mini не получает скрытую замену на реальный HTTP/main transport.
- Подсказка root больше не требует делегировать всякий короткий поиск: mini необязательна, простая задача не нуждается в лишних агентах; сложные решения остаются основной модели. Само решение, нужно ли делегирование, расширяется в следующей P025.

Ядро остаётся stdlib-only, новые импорты не добавляют зависимостей. Девять core-команд и абстрактные сигнатуры ToolPort сохранены. Сторонний код не копировался; лицензии core/remote MIT и Desktop AGPL-3.0-or-later не менялись. A20 проверяется в loopback POST: `max_tokens`, `max_completion_tokens`, `max_output_tokens` не отправляются.

## Red → green и независимое ревью

Отдельные прогоны, не сумма уникальных тестов:

| Регрессия до исправления | Фактический red |
|---|---|
| Complex researcher и trivial writer ошибочно auto-mini; нет причины выбора и return_to_main | 4 failed, 1 passed, 1.00 s |
| Реальный sidecar с одним Model ID на двух endpoints не вызывает mini | 1 failed, 3.28 s |
| Model-route metadata стирает прежний permission timeout | 1 failed, 24 skipped, 1.94 s |
| Read-only custom reader на main ошибочно помечен main_for_non_read_only | 1 failed, 5 deselected, 0.42 s |

Узкий статический reviewer проверил selection/precedence, endpoint separation, failure receipt и затронутую observer/worktree границу. Единственная подтверждённая находка — последняя ложная reason-метка; родитель воспроизвёл её красным тестом и разделил `main_for_unclassified_task`/`main_for_non_read_only`. Reviewer тесты/сборки/installed/native не запускал, результаты самостоятельно не подтверждал. Финальная reason-правка не проходила ещё одно независимое ревью; clean bill всего проекта не заявляется.

Ранние native failures не считаются продуктовыми red: wrapper-файл синтетического mini-ключа содержал raw value вместо требуемого `SQWIDIX_API_KEY=VALUE`. Исправлена только одноразовая 0600 фикстура, проверка чтения/формата ключа не менялась. После этого оба P024 native прошли, затем повторены на окончательном wheel.

## Установленный CLI/sidecar

[Воспроизводимый сценарий](../../checks/direct_models.py) запускает настоящий installed executable вне checkout, HTTP-модели и JSONL sidecar без замены model object. На каждый случай новые приватные HOME/temp/work, provider только `127.0.0.1`, реальные ключи/пользовательский HOME не используются.

| Случай | Main POST | Mini POST | Наблюдаемый результат |
|---|---:|---:|---|
| Без mini, S | 5 | 0 | finish, non-partial; calc.py и четыре unittest, независимые примеры; детей нет |
| Healthy mini | 3 | 2 | чтение/finish ребёнка на mini, reason inexpensive_read_only; родитель получил квитанцию |
| Mini HTTP 401 | 4 | 1 | ребёнок partial/return_to_main; основной сам читает файл и завершает; повтор mini не выполняется |
| Complex researcher | 5 | 0 | ребёнок остаётся на main, reason complexity_requires_main |
| Один Model ID на двух endpoints | 3 | 2 | mini использует собственный endpoint, основной не подменяет его |

Во всех пяти случаях input.txt сохраняет исходные bytes/hash; POST не содержит token ceilings. Отрицательные проверки не принимают модельное утверждение за исполнение: проверяются фактический endpoint, число запросов, observation следующего main POST и журнал маршрута. В S `price(199,10)=179`, четыре unittest и независимые `price(251,17)=208`, `price(1,1)=0` прошли.

```bash
python3 -I -B checks/direct_models.py "$ENGINE/bin/sqwidix" /absolute/new/private/output
```

Это проверка настроенных маршрутов, не выбор «подлинной» или объективно лучшей модели и не измерение их качества на реальном провайдере.

## Настоящий Electron

Финальный `cycle-real-sidecar.spec.ts -g 'P024|P023|P001|P017: close'`: **5 passed за 33.4 s**. Реальные main/preload/sandbox/renderer, installed sidecar и два loopback HTTP endpoints с одинаковым Model ID.

- Healthy: main 3 POST, mini 2 POST; child feed показывает mini Model ID, completed и наблюдённый текст прочитанного файла; journal подтверждает `mini/inexpensive_read_only`.
- Mini 401: main 4 POST, mini 1 POST; в настоящем Subagents UI child остаётся partial и виден return_to_main. Основной выполняет своё чтение и заканчивает non-partial без ложного успеха mini.
- Без mini обычный S завершился; P023 held queue/Resume и P017 close/relaunch сохранили прежние идентичности и не повторили действия.

Desktop пока не имеет нового mini-редактора настроек. Native wrapper добавляет `[model.mini]` **только в приватную копию main-generated конфигурации стенда**, затем exec обычного installed CLI. Это проверка проводки движка/отображения, а не заявленная настройка mini через продуктовый UI. Provider и native selections/consent — синтетические; модельные клиенты и выполнение настоящие. Ранний native-second 2 passed за 12.0 s перекрывает финальные два сценария и не суммируется с ними как новые тесты.

## Окончательные выборочные проверки

Python 3.14.6 / pytest 9.2.0, private HOME/TMPDIR на `/home`, `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`:

```bash
PYTHONPATH="$PWD/harness/src:$PWD/harness-remote/src" \
 python -B -m pytest -p no:cacheprovider -q --tb=short \
 harness/tests/test_optional_light_model.py harness/tests/test_sidecar_light_model.py \
 harness/tests/test_model_orchestrator.py harness/tests/test_v0146_i1_template_profile_route.py \
 harness/tests/test_v0146_z2_children_events.py harness/tests/test_llm_profiles.py \
 harness/tests/test_resume.py harness/tests/test_intent_boundaries.py \
 harness/tests/test_phase_m_architecture.py harness/tests/test_v0142_z5_providers.py
```

**122 passed за 23.65 s**, не полный suite. Отдельный прежний providers-файл дал **14 passed за 2.38 s**; он входит в 122 и не прибавляется к ним. Node 24.22.3 / Vitest 5.0.5:

```bash
node node_modules/vitest/vitest.mjs run \
 tests/protocol-contract.test.ts tests/ui/cycle-display-status.test.tsx \
 tests/ui/cycle-terminal-truth.test.tsx tests/ui/cycle-receipt.test.tsx \
 tests/ui/cycle-event-order.test.tsx tests/cycle-window-lifetime.test.ts \
 tests/cycle-snapshot-recovery.test.ts --maxWorkers=1 --reporter=dot
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.json
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.node.json
```

**80 passed в 7 файлах за 8.87 s**, оба typecheck exit 0. Main/preload/renderer build и verify-build прошли, renderer entry **189955 bytes** <320 kB. Стенд `.git/sqwidix-local/stand/p024/`, короткий temp `.tmp/p024`, отдельный Xvfb; library path задан только своему Xvfb. Wheels из собственных source copies собраны уже установленным setuptools и поставлены offline/no-deps; **253 harness + 1 sqwidix + 22 remote** Python-файла побайтово совпали с веткой. Пользовательские сборки/configs не менялись.

Пять precommit guards exit 0: secret scan **5378 файлов / 179 прежних аттестованных / 0 новых**, unwired **275 modules / 250 reachable / 0 errors**. После добавления machine profile и verified evidence все пять повторены с exit 0: scanner **5379 / 179 / 0**, unwired без изменений; очередь **24 verified / 111 waiting**, зависимости P024 verified. Guard rules/allowlists/attestations не ослаблялись.

[Машинный профиль](models-profile.json), SHA-256 `1cd8cde06b80290c79daa5adca7e6f921bdda287299b072449400e2dad05d32e`: exact wheel/build SHA и размеры, red/green summaries и log hashes, пять installed receipts, native-наблюдения, четыре отдельных vector decisions и три неизменных historical REUSE rows. Агрегат выполненных команд, не release attestation.

## Индивидуальный разбор

Прочитаны только локальные описания поведения, сторонний код не переносился. Источник Hermes после переезда: `infra/lore/reverse/hermes-full-reverse/cleanroom/12-conformance-tests.md:304–307`. Все четыре назначения отдельно отражены в [VECTORS](../unified-harness/VECTORS.csv), H19 в MATRIX; эти внешние константы и ladder не становятся API Sqwidix.

- **PROV-010:** последовательные aux parameter rungs, память отказов параметров и embedded errors — не main/light selection. Token ceiling rungs из источника противоречат A20 и не переносятся. `na/not_applicable` для P024, не pass этих чужих сценариев.
- **PROV-011:** конкретные transient retry counts и Retry-After caps Hermes не задают собственный C05 выбор. Transport retries P024 не меняла; 401 fixture проверяет один отказ и возврат решения, не conformance transient ladder. `na/not_applicable`.
- **PROV-012:** Nous OAuth/model refresh, credential rotation, discovery fallback/quarantine TTL — другая поверхность. Mini здесь только явно настроенный полный маршрут, без поиска провайдеров и ротации секретов. `na/not_applicable`.
- **PROV-013:** межчанковый aux watchdog, сокетное владение и close-race не являются выбором модели. P024 не проводила streaming stall эксперименты и не заявляет эти гарантии по HTTP 401. `na/not_applicable`.

Три [REUSE](../unified-harness/REUSE.csv) назначения прочитаны в `proposals-registry.json:1922,2472,2560`; исходные `take/deferred/needs_decision` **сохранены**, не принято новое решение владельца:

- **H08-S05-04:** `env:`/`!command` ссылки и in-process cache уже есть в config/HttpModel. Синтетические unit/loopback tests проверили разрешение указателя, отсутствие значения в dump и cache behavior. Это не добавление нового secret store и не основание менять deferred на accepted.
- **H08-S08-12:** helper `validate_route_on_save` с offline/rate limit и host-header helpers проверены существующими тестами. Но helper не доказан как обязательный вызов при сохранении из Desktop; заголовки и автоматический probe не расширялись. Не путать pass helper с полной product wiring.
- **H08-S09-05:** StreamStartBuffer, typed cooldown/FailoverOrchestrator helpers и zero-cost endpoint diagnostics проверены тем же файлом. CLI doctor вызывает endpoint section, но FailoverOrchestrator/typed cooldown helpers не обнаружены в действующем local composition root. Mini→main здесь возврат решения родителю, не provider failover. Полная proposal wiring не заявлена; deferred остаётся.

Устаревшие пути корня источников в исторической MATRIX/SOURCES не использовались: фактическое описание прочитано из `infra/lore/reverse`, без доступа к секретам или чужим worklogs.

## Откат и пределы

Откат — убрать optional mini и использовать один основной маршрут. Journal kind/поля необязательны для legacy checkpoint, новых wire DTO нет; откат ветки возвращает прежнюю эвристику и скрывает причину, не отменяя выполненные чтения/эффекты. Неизвестный исход запроса не превращается в право на replay.

Настоящий основной generation fallback, если владелец настроил его ранее, не менялся; фраза об отсутствии автоматического повтора относится к **новой P024 передаче решения mini→parent**, а не отменяет существующие transport retries. Простая no-mini S проверена без агентов; полная политика делегирования M и разовое пожелание «один» относятся к P025. Не было real-provider/quality/perf/energy испытаний, полного suite/CI, Windows/macOS, streaming stall/watchdog, новых retries/credential discovery или автоматической проверки секретов.

Релиз/тег/Draft, публикация пакетов, production и push main не выполнялись. Следующая карточка — P025.
