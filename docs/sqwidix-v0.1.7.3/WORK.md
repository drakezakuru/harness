# P021 · Паспорт нагрузки · 0.1.7.3 (кандидат)

[Глава 03](../unified-harness/releases/03.md#p021) · [Очередь](../unified-harness/QUEUE.csv) · [Матрица R20](../unified-harness/MATRIX.md#p021) · [Машинное evidence](passport-profile.json)

01.01.2027 · база P020 `75c011f`, продукт и тесты `563fdb5e2f6946c72a6a6377d11502bb08dfd18e`. **Локально проверена часть C04 для измерений, EDQUOT и давности.** Не полный C04 recovery/hysteresis-гейт, не версия `done`.

## Существующий путь и изменение

Ориентир `distributed/registry.py` уже измерял RAM/CPU/load и фильтровал heartbeat по TTL. Однако distributed — optional-плоскость; локальные CLI/Desktop не использовали её admission. `desktop-resources` меняет owner API settings, а не измеряет локальный ПК. Подключать весь distributed к минимальному ядру не стали.

- Новый stdlib-модуль `harness/resource_passport.py` читает CPU count/load, RAM available/total, swap free/total из доступных OS-источников; свободные байты/inodes проекта и временной области — через statvfs. Записывает `observed_at`, `age_s`, `fresh`, источник и отдельный результат temp write. Отсутствующий или противоречивый источник не превращается в выдуманное значение.
- Проба временной области — один байт, flush и fsync в TemporaryFile с закрытием. Это **квитанция конкретной записи**, не оценка remaining quota и не гарантия будущей сборки. EDQUOT отличается от ENOSPC и положительного свободного места диска. Файлы проекта не создаются, `project_write_tested=false`; TMPDIR внутри workspace не пробуется и даёт явную недоступность проверки.
- Выбор temp: явный аргумент → TMPDIR/TEMP/TMP → существующий tempfile cache → POSIX `/tmp`. `gettempdir()` не вызывается: его скрытый write/fallback мог бы замаскировать исчерпанную квоту явного TMPDIR. На иной ОС без настроенного temp факт остаётся unavailable. Все эти границы проверены отдельно.
- Живой root `AgentLoop._run_session` после trust gate, до модели/детей, сохраняет `resource_passport`. При EDQUOT/ENOSPC, недоступных критических disk/temp-данных или старом снимке завершает попытку partial/error с конкретным blocker и **без POST**. Resume измеряет заново. Ephemeral с настоящим MemorySession сохраняет отсутствие дисковых проб. Это стартовый gate, не повторная оценка стоимости каждого инструмента P022.
- Существующий `doctor --json` в локальном режиме показывает тот же `resources` и отдельный check; fail не выдаётся за готовность. Новых core CLI-команд нет. Server mode не выдаёт локальную пробу за измерения удалённого узла.
- NodeRegistry теперь требует конечный положительный TTL и finite numeric reader clock; возраст от 0 до TTL. Будущий timestamp, NaN/Infinity и неверный тип now не дают capacity ни через fresh, ни через fresh_observations/is_stale.
- Renderer считает новый journal kind метаданными: служебный замер не стирает permission timeout/rejection до реального действия агента.

Ядро остаётся stdlib-only; новые внутренние импорты относительные, ToolPort и девять core-команд сохранены. `test_phase_m_architecture` подтверждает, что distributed не попал в минимальное ядро. Веса чтения/сборки/браузера, owner headroom и постепенное возобновление — отдельные P022/P023, не выполненная часть этой карточки.

## Red → green и независимое ревью

- Недостоверные часы/TTL: **6 failed, 1 passed за 0.15 с**. Будущий timestamp принимался за свежий; NaN давал противоречивые fresh/is_stale; infinite TTL разрешался. Общая `_fresh_at` исправила три reader-пути.
- Синтетическая quota в run/doctor: **2 failed за 1.11 с**. При EDQUOT задача успевала вызвать модель и закончить full finish; doctor возвращал 0. Теперь отказ до провайдера и отдельный ресурсный fail.
- Новые collector edges: **5 failed, 13 passed за 0.29 с** — тип timestamp, probe внутри workspace, unknown disk capacity и несогласованные free/total. Исправлены до live приёмки.
- Скрытый gettempdir probe отдельно воспроизведён; затем read-only reviewer нашёл cache-before-env. Родитель подтвердил **1 failed, 19 deselected за 0.19 с**: здоровый fallback cache давал `ok` вместо EDQUOT явного TMPDIR. Env получил приоритет над cache. Reviewer тесты не запускал, чужой код не переносился.
- UI metadata: **1 failed, 24 skipped** — resource_passport стирал прежний timeout. Добавлен к существующим NON_ACTION_STEP_KINDS, прежние assertions сохранены.

Ошибки тестовой подготовки не считаются продуктовыми red: для ephemeral нужен MemorySession, не только deps.ephemeral; Resume штатно завершённой сессии запрещён, поэтому fixture заменена настоящей model-error паузой. Doctor checks — mapping по имени, не список. Новые публичные fault-launcher импорты переведены с harness на sqwidix после rename guard, исключения не добавлялись.

## Установленный CLI и настоящий Electron

[Сценарий](../../checks/direct_resources.py) запускает installed CLI вне checkout в новых HOME/work/temp. Process-local fault wrapper вызывает **установленный `cli.main`**, изменяя только tempfile write или timestamp. Здоровый случай идёт обычным executable. Никаких реальных quota/mount исчерпаний, полного tmp или внешнего provider.

| Installed случай | CLI exit | Generation POST | Blocker | Doctor resources |
|---|---:|---:|---|---|
| Синтетический EDQUOT при положительных disk bytes | 1 | 0 | temporary_quota_exceeded | fail, exit 1 |
| Старый measurement | 1 | 0 | resource_observation_stale | новый независимый doctor замер ok, exit 0 |
| Healthy S | 0 | 5 | отсутствует | ok, exit 0 |

В fault случаях исходные файлы неизменны. Healthy S: calc.py и test_calc.py имеют ожидаемые байты, четыре unittest и независимые примеры проходят. Все mock POST проверяют отсутствие token ceilings. Stale-doctor строка означает **повторное свежее измерение**, не превращение прежнего stale снимка в ok.

Native `cycle-real-sidecar.spec.ts -g 'P021|P001|P017: close'`: **4 passed за 21.5 с** — quota gate, stale gate, healthy S и mid-S close/relaunch P017. Настоящие main/preload/sandbox/renderer, installed sidecar и loopback HTTP. Gate виден в receipt как partial/error, journal содержит positive temp bytes и blocker, tool intent отсутствует, provider POST 0. После замены launcher imports на публичный sqwidix оба fault native повторены: **2 passed за 12.2 с**. Это перекрывающиеся выборки, не шесть уникальных native тестов.

## Выборочные проверки и воспроизведение

Python 3.14.6 / pytest 9.2.0, fresh HOME/TMPDIR на `/home`, `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`:

```bash
PYTHONPATH="$PWD/harness/src:$PWD/harness-remote/src" \
  python -B -m pytest -p no:cacheprovider -q --tb=short \
  harness/tests/test_resource_passport.py harness/tests/test_resource_preflight.py \
  harness/tests/test_resource_clock.py harness/tests/test_dist_registry.py \
  harness/tests/test_phase_m_architecture.py harness/tests/test_local_mode.py \
  harness/tests/test_resume.py harness/tests/test_midflight_control.py \
  harness/tests/test_intent_boundaries.py
```

**113 passed за 12.95 с.** Desktop Node 24.22.3 / Vitest 5.0.5:

```bash
node node_modules/vitest/vitest.mjs run \
  tests/ui/cycle-display-status.test.tsx tests/ui/cycle-receipt.test.tsx \
  tests/ui/cycle-terminal-truth.test.tsx tests/ui/cycle-event-order.test.tsx \
  tests/cycle-window-lifetime.test.ts tests/cycle-snapshot-recovery.test.ts \
  tests/protocol-contract.test.ts --maxWorkers=1 --reporter=dot
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.json
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.node.json
```

**78 passed в 7 файлах за 8.03 с**, оба typecheck прошли. Из корня, новый выходной каталог:

```bash
python3 -I -B checks/direct_resources.py "$ENGINE/bin/sqwidix" /absolute/new/private/output
```

Native после сборки main/preload/renderer **на отдельном стенде**, `node scripts/verify-build.mjs`, отдельный Xvfb:

```bash
SQWIDIX_CLI="$ENGINE/bin/sqwidix" \
  node node_modules/@playwright/test/cli.js test \
  --config playwright.electron.config.ts cycle-real-sidecar.spec.ts -g 'P021|P001|P017: close'
```

Стенд `.git/sqwidix-local/stand/p021/`, wrapper `run_native.py`, короткий приватный temp `sqwidix/.tmp/p021`; worktree dist был symlink на stand/app-dist. Пользовательский build/config не менялись. После reviewer fix wheel переустановлен; **253 harness + 1 sqwidix + 22 remote** Python-файла побайтово совпали с веткой. Внутренняя версия wheel 0.1.52, новые зависимости не ставились.

Пять guards перед продуктовым коммитом exit 0: secret scan **5360 файлов / 179 прежних аттестованных / 0 новых**, unwired 275 modules / 250 reachable / 0 errors. После evidence все пять повторены с exit 0: secret scan **5362 / 179 / 0**; по CSV 21 verified и 114 waiting, зависимости verified и шесть назначенных векторов сверены. Scanner/rules/attestation manifest не ослаблялись. Build verify прошёл, renderer entry **189852 байт** <320 kB.

[Машинный профиль](passport-profile.json), SHA-256 `1cd2de1fe4b6483c4bce217708c945ee4c02cdcc697866f0e0436c2b95ccd603`: фактические CLI passports, red/green результаты, exact wheels/main/preload/renderer SHA. Это агрегат выполненных команд, не независимая release-attestation и не performance baseline.

## Индивидуальный разбор векторов

Источник: `infra/lore/reverse/river-full-reverse/cleanroom/12-conformance-tests.md:674–679`. Шесть назначений прочитаны отдельно, код не копировался. R20 в [MATRIX](../unified-harness/MATRIX.md#p021), основания в VECTORS:

- **TV-MOD-01:** repository credential parsing/scrub, protocol URL restrictions и SSH timeouts — не resource passport.
- **TV-MOD-02:** API-key handles, Keychain/DPAPI/import-provider-keys — другая поверхность, секреты не затрагивались.
- **TV-MOD-03:** hosted search/HTTP body/loopback tool records — не локальные ресурсные измерения.
- **TV-MOD-04:** адаптирован локальный аналог machine/memory/disk observation и отказа при недоступном ресурсе. River 30/5 GiB floors и open-file ceilings не копировались; свой EDQUOT/fsync и stale gate проверены. Не полная таблица River.
- **TV-MOD-05:** projector/turn indexes, pagination/window/row constants — не возраст host measurement.
- **TV-MOD-06:** script receipt sender/redact/clip — не OS resource probe, никаких новых внешних сообщений.

Назначенных прежних REUSE-решений P021 нет.

## Откат и пределы

Добавленные journal/doctor поля необязательны для старого читателя. Откат — оставить один локальный исполнитель и явно непроверенные метрики до нового достоверного снимка; не изображать отсутствующий EDQUOT-пробник квитанцией свободной квоты. Root preflight выполняется при старте/Resume, не перед каждым последующим тяжёлым действием. Частичный C04 о постепенном восстановлении и полноценные RAM/CPU admission costs относятся к P022/P023.

Probe не проверяет write quota проекта и не обещает, что следующий крупный файл поместится. Неизвестные RAM/CPU/swap помечены None, а не свободной ёмкостью; эти поля ещё не используются для локальной выдачи тяжёлых шагов. Поддержка ограничена измеренными Linux-источниками; Windows/macOS, cgroup/PSI, full-suite/CI/внешний стенд, stress/peak/energy/длительная история не проверялись. Реальный дефицит не создавался. Тег, Draft, публикация пакетов/релиза и production deploy не выполнялись; main не менялся. Следующая карточка — P022.
