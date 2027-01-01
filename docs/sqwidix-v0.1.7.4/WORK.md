# P022 · Резерв для владельца ПК · 0.1.7.4 (кандидат)

[Глава 03](../unified-harness/releases/03.md#p022) · [Очередь](../unified-harness/QUEUE.csv) · [Машинное evidence](headroom-profile.json)

01.01.2027 · база P021 `1325c6685e4dc511539db96a26c7b2c621893989`, продукт и тесты `c39cba9f177c33fb68dc4989791b422e854fa9ad`. **Локально проверена часть C04: запас перед отдельной тяжёлой операцией.** Не полный C04 hysteresis/recovery-гейт и не версия `done`.

## Существующий путь и минимальное изменение

Ориентир `distributed/admission.py` относится к optional node pool. Локальные инструменты через него не проходят; импортировать distributed в минимальное ядро не стали. Найдены действующие границы: `AgentLoop._execute` после эффективных hook/plugin/permission проверок, фактический `_run_child` после отложенной очереди и `VerificationRunner._run_once` перед trusted `Popen`. `commands.py` — prompt templates, не shell. Нового model shell/run_command действия нет.

- В существующий stdlib `resource_passport.py` добавлены `ResourceCost`, host-классификация read/process/build/browser/verification/child и `headroom_blocker`. Оценки RAM MiB / CPU millicores: read 0/0; process, verification и child 256/250; browser 512/250; build 1024/1000. Дополнительно остаются 512 MiB RAM и 0.25 core владельцу. Это **консервативные оценки**, не measured peak, не cgroup quota и не гарантия будущей ёмкости. Известные build executables распознаются по basename/аргументам; неизвестная оболочка команды получает общий verification профиль.
- Дорогой шаг требует свежего измерения с доступными RAM/CPU/load и прежних P021 disk/temp checks. Неизвестный, некорректный, stale или exhausted факт не считается запасом. Light local read не блокируется только из-за RAM/CPU. Предыдущие trust/safety/permission gates не сняты; новый gate не расширяет права.
- `_execute` проверяет уже переписанное разрешённое действие до intent/running/effect. Отказ записывается как `resource_admission`; инструмент не запускается, модель получает наблюдение о невыполнении. Неисправленный отказ заставляет final/summary-card остаться partial с причиной независимо от model claim.
- Отказы сохраняются в checkpoint как hash → reason, без raw tool arguments; Resume не переигрывает их. Только реальное успешное соответствующее действие снимает отказ. Для local spawn enqueue недостаточно: повторный замер делается при `_run_child`, до child observer/worktree/model, а очистка — после полного успешного child finish. Ключ учитывает task_id либо нормализованные role/goal/brief, поэтому implicit local и actual queued execution совпадают.
- `VerificationRunner` сохраняет прежние read_only/waiting_plan/check-ID/hash gates. Каждый запуск, включая flaky retry, измеряется до подготовки и **после** sandbox/scope preparation непосредственно перед `Popen`. Refusal → infra/error_code, без запуска; отказ retry сохраняет предыдущий лог и не выдаётся за flaky/pass.
- Child task state не теряет отказ при сохранении/forwarding/queued restore: schema 2 с непустым `resource_refusals`, legacy schema 1 без поля остаётся читаемой. Malformed mapping и попытка вложить новое поле в legacy state отвергаются. Старый reader не поддерживает schema 2: откат двоичного движка при таком незакрытом состоянии не обещается.
- Renderer относит `resource_admission` к existing metadata kinds: служебное измерение не стирает прежний owner denial/permission timeout.

Ядро осталось stdlib-only; новые внутренние импорты относительные, девять core-команд/ToolPort не менялись. Ни сторонний код, ни новые runtime-зависимости не переносились; лицензии ядра/remote MIT, Desktop AGPL-3.0-or-later сохранены. A20 проверяется в loopback POST: token ceiling fields отсутствуют.

## Red → green и ревью

Первоначальные машинные red, отдельные прогоны (не суммировать как уникальные тесты):

| Граница | Фактический red |
|---|---|
| Low/unknown RAM, CPU и pressure после provider → expensive action | 4 failed, 0.65 s |
| Trusted command / retry без headroom | 3 failed, 0.29 s |
| Refusal через root Resume | 1 failed, 1 passed, 4 deselected, 0.83 s |
| Queued child при позднем падении RAM | 1 failed, 6 deselected, 0.40 s |
| Cost/type/reserve validation | 9 failed, 15 passed, 0.31 s |
| UI resource metadata сбрасывает timeout | 1 failed, 24 skipped, 2.77 s |

Узкий независимый read-only reviewer статически нашёл три конкретные границы: queued refusal никогда не снимался после успеха; child task Resume терял refusal; sandbox preparation могла сделать прежний admission устаревшим. Родитель воспроизвёл **5 failed / 10 deselected за 0.87 s**, включая дополнительный premature clear при одном enqueue. Исправлены canonical key/actual-child clear, versioned child-state и post-preparation remeasure.

Короткое повторное ревью нашло invalid brief: canonicalization подняла ToolError до dispatch handler и завершила сессию `crash`. Родитель подтвердил **1 failed / 17 deselected за 0.40 s**; теперь ошибка валидации становится обычным tool observation и чтение продолжается, сам validator не ослаблен. Reviewer тесты/сборки не запускал; последняя правка handler не прошла ещё одно независимое ревью. Финальный clean bill всего проекта не заявляется.

## Установленный sidecar: trusted build не стартует, read выполняется

[Воспроизводимый сценарий](../../checks/direct_headroom.py) запускается вне checkout через установленный `cli.main sidecar`, настоящий JSONL start, loopback HTTP и свежие HOME/temp/work. Process-local wrapper подставляет только synthetic RAM/CPU. Trusted allowlist содержит маленький executable `cargo`, который пишет marker, а **не настоящую тяжёлую сборку**. Проверяется реальная граница запуска команды без истощения RAM, quota или `/tmp`.

| Synthetic available RAM | Light read дошёл до следующего POST | Marker команды | Verification | Итог |
|---|---|---|---|---|
| 16 MiB | да | отсутствует | infra / resource_ram_headroom | partial / verification_failed, exit 1 |
| неизвестно | да | отсутствует | infra / resource_measurement_unavailable | partial / verification_failed, exit 1 |
| 1024 MiB (стоимость build без owner reserve) | да | отсутствует | infra / resource_ram_headroom | partial / verification_failed, exit 1 |
| 8192 MiB | да | ожидаемые bytes | pass / exit 0 | finish, non-partial, exit 0 |

Каждый случай сделал два synthetic generation POST; исходный input.txt неизменён, checks не обходили trust digest. Отсутствие marker в отрицательном случае подкрепляется отдельными Popen-spy tests, а healthy marker исключает непроводной фиктивный check. Это доказательство admission, не benchmark реальной сборки.

```bash
python3 -I -B checks/direct_headroom.py "$ENGINE/bin/sqwidix" /absolute/new/private/output
```

## Настоящий Electron

Финальный `cycle-real-sidecar.spec.ts -g 'P022|P021|P001|P017: close'`: **5 passed за 28.8 s** на окончательном установленном wheel.

- P022: root startup видит 8192 MiB; fixture меняет RAM на 16 MiB после первого provider reply. Обычный lead запрашивает local researcher, получает реальный owner Allow через UI, затем resource gate отказывает **до** child_spawned/model. Обычный read message.txt после отказа выполнен и виден следующему POST; три POST, zero child_spawned, partial receipt с resource_ram_headroom.
- P021 quota/stale по-прежнему отказывают до provider POST; здоровый S проходит с реальными файлами/проверками.
- P017 close/relaunch сохраняет тот же executor, renderer исчезает при закрытом окне, terminal sidecar/main завершаются без replay.

Использовались настоящие main/preload/sandbox/renderer и локальный installed sidecar; только native selections/consent и provider/resource measurements синтетические. Браузерный native путь не заявляется: первая fixture у lead была отклонена существующим role gate ещё до resource admission и не засчитана. Второй/третий неуспехи fixture — забытое ожидание permission и неверное имя кнопки Allow once; исправлены на existing Cycle details + Allow, gates не обходились. Unit браузерный gate проверен отдельно.

Стенд `.git/sqwidix-local/stand/p022/`, собственный Xvfb через `run_native.py`, короткий temp `sqwidix/.tmp/p022`. `LD_LIBRARY_PATH` задан только своему Xvfb. Build выводился через временный symlink в stand/app-dist; свой symlink удалён после тестов, stand output сохранён, пользовательские сборки/configs не менялись. `setuptools` уже установлен; wheels собраны из собственных source copies и установлены offline/no-deps. Установленные **253 harness + 1 sqwidix + 22 remote** Python-файла побайтово совпали с веткой.

## Окончательные выборочные проверки

Python 3.14.6 / pytest 9.2.0, isolated HOME/TMPDIR на `/home`, `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`:

```bash
PYTHONPATH="$PWD/harness/src:$PWD/harness-remote/src" \
  python -B -m pytest -p no:cacheprovider -q --tb=short \
  harness/tests/test_action_headroom.py harness/tests/test_resource_cost.py \
  harness/tests/test_verification_headroom.py harness/tests/test_verification_loop.py \
  harness/tests/test_verification_output.py harness/tests/test_resume.py \
  harness/tests/test_intent_boundaries.py harness/tests/test_phase_m_architecture.py \
  harness/tests/test_resource_passport.py harness/tests/test_resource_preflight.py \
  harness/tests/test_child_pending_restore.py harness/tests/test_child_owner_restore.py
```

**181 passed за 17.15 s.** Node 24.22.3 / Vitest 5.0.5:

```bash
node node_modules/vitest/vitest.mjs run \
  tests/ui/cycle-display-status.test.tsx tests/ui/cycle-receipt.test.tsx \
  tests/ui/cycle-terminal-truth.test.tsx tests/ui/cycle-event-order.test.tsx \
  tests/cycle-window-lifetime.test.ts tests/cycle-snapshot-recovery.test.ts \
  tests/protocol-contract.test.ts --maxWorkers=1 --reporter=dot
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.json
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.node.json
```

**78 passed в 7 файлах за 8.47 s**, оба typecheck exit 0. main/preload/renderer build и verify-build прошли; renderer entry **189852 bytes** <320 kB. Пять precommit guards exit 0; secret scan **5366 файлов / 179 прежних аттестованных / 0 новых**, unwired **275 modules / 250 reachable / 0 errors**. После добавления evidence все пять повторены с exit 0: secret scan **5368 / 179 / 0**; очередь содержит **22 verified / 113 waiting**, зависимости P022 verified. Guard rules/fixtures/attestations не ослаблялись. VECTORS.csv и REUSE.csv машинно проверены: назначений P022 нет.

[Машинный профиль](headroom-profile.json), SHA-256 `b3a2132b6cdec8bbea24f63acee4b798141e9b26f8831c35a850358a0a1d3042`: red/green machine summaries и log hashes, установленный receipt четырёх случаев, native summary, exact wheel/build SHA и размеры. Агрегат выполненных команд, не release attestation.

## Откат и пределы

Откат карточки — удерживать тяжёлую очередь вручную и оставить безопасные read/паузы, не считать отсутствие измерений свободной ёмкостью. Отказы не переигрываются автоматически. При child schema 2 нужен новый reader; старый движок откажется, безопасный двоичный rollback с unresolved resource state не обещается. Root checkpoint поле необязательное для старых legacy снимков.

Действующие процессы не убиваются, нагрузка только на новых границах; admission не создаёт глобальный atomic RAM/CPU reservation и не предотвращает изменение OS фактов сразу после замера. Light write/edit сохраняют прежнюю safety/disk политику и не получают новой RAM-сметы. CPU load1 — доступный приближённый сигнал, не мгновенный interactive latency. Реальные heavy builds, sustained pressure, peak/PSS/energy benchmark, Windows/macOS, PSI/cgroup, full suite/CI/внешний стенд не проверялись. Полный C04 gradual restore/hysteresis и A23 — следующая P023, не выполненная часть P022.

Тег, Draft/Release, публикация пакетов и production не выполнялись; main не менялся. Следующая карточка — P023.
