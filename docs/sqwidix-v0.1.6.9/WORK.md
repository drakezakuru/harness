# P017 · Закрыть окно, оставить задачу · 0.1.6.9 (кандидат)

[Глава 02](../unified-harness/releases/02.md#p017) · [Очередь](../unified-harness/QUEUE.csv) · [Матрица](../unified-harness/MATRIX.md#p017) · [Ресурсное наблюдение](window-profile.json)

01.01.2027 · база P016 `8285d35`, продукт и тесты `38caf6aca4a6ff5f2ad9e756a066108ca340654c`. **Локальная приёмка P017/A07 пройдена на Linux.** Не полный гейт выпуска, не версия `done`.

## Существующий путь и минимальное изменение

Исполнитель уже принадлежал main-процессу: `BrowserWindow → sandboxed preload RPC → LocalFolderBridge → CycleSupervisor → SidecarProcess → установленный sqwidix sidecar → AgentLoop`. Проблема находилась не в указанном ориентиром `harness/background.py`, а в `harness-app/src/main/index.ts`: Linux `window-all-closed → app.quit → bridge.shutdown` останавливал задачу вместе с окном. Python-код P017 не менялся.

- Main получает штатный Electron single-instance lock. Закрытие **уничтожает** BrowserWindow/renderer, а не скрывает их. Пока есть активный цикл, незаконченный host/CLI-вызов или подготовка Resume, main остаётся владельцем работы. Повторный обычный запуск того же приватного профиля завершает второй процесс и через `second-instance` создаёт новое защищённое окно у прежнего bridge. `activate` использует тот же путь; новый `cycle.start`, grant или Resume для подключения не нужен.
- Новый renderer подписывается до `cycle.status`. Снимок сохраняет cycle/session/generation, ожидание permission/question/plan, project label, бюджет и итоговые reason/effect/aborted/evidence/not_checked/models/limitations. Строка limitations нормализуется так же, как при live-событии. Для нового run-представления проецируется существующий ring **не более 500 событий**, затем накладываются авторитетные state/seq/identity. Курсор не отматывается. При утрате начала ring есть `history_truncated` и видимое предупреждение: прежние записи остаются в session journal. Полная произвольная подгрузка старого журнала не добавлялась.
- Terminal без findings штатно закрывает sidecar через существующий `shutdown + waitForClose`, с прежней escalation по таймауту, не немедленным kill. Общий helper вызывается и для live terminal, и для terminal из проверенного snapshot после gap. Квитанция остаётся читаемой после выхода процесса. **Исключение:** terminal с непустыми findings остаётся доступен для существующих post-terminal `dismiss/clarify`; до явного Quit/закрытия host это намеренно сохраняет такой sidecar. Это не нулевой idle-профиль для всех видов результатов.
- Без окон и активной работы Linux host начинает orderly shutdown. Завершение последнего host/CLI-вызова повторно проверяет idle без постоянного polling-таймера. Явный Quit по-прежнему закрывает/останавливает работу через P016. Native Stay/Leave принимает решение **до** teardown. При закрытии очищаются owner password и staged key selection. Отсутствие окна не даёт automatic approval, unlock или picker.

Закрытие окна не является миграцией и не обещает работу при выключении устройства, завершении процесса host или потере питания. На macOS сохранена обычная жизнь приложения без окон; Linux-выход после idle не выдаётся за проверку macOS/Windows.

## Red → green и независимое ревью

- Реальный native тест до исправления: **1 failed за 5.8 с** — после закрытия окна `ElectronApplication` уже недоступен к моменту подключения. Это не mock lifecycle.
- Public supervisor status → пустой renderer reducer: **2 failed** на потерянных `verification_failed/interrupt`; дополнительно проверены unknown effect, aborted step, string limitations, evidence, модели и бюджет.
- Независимое read-only ревью выявило потерянную историю, удерживаемый terminal sidecar и интервал Resume перед новой `starting`-сессией. Регрессии родителя: **4 failed, 1 passed за 2.03 с**. Исправлены bounded history projection, orderly cleanup и учёт `resumingFolders`.
- Повторное ревью обнаружило такой же cleanup-пропуск у terminal из `refreshSnapshot`. Отдельный тест сначала **1 failed**, затем общий helper закрыл оба пути. Отчёты агента сами по себе не считаются выполнением тестов.
- В выбранных старых UI-тестах unknown-effect сначала было **2 failed**, тот же результат воспроизведён на базе P016. Fixture посылала событие до initial status и не содержала session для подтверждённого cursor. Добавлены ожидание настоящей status-card и session; исходные warning/assertions оставлены. Новый status-only unknown-effect проверяет отсутствие grant/start.

Ошибки стенда не объявлены продуктовыми red: Xvfb требовал уже имевшуюся `stand/xlib/libnettle.so.8`; длинный TMPDIR превышал Unix socket path limit Electron singleton — использован короткий приватный каталог внутри проекта. В раннем no-window тесте режим Plan закономерно ждал `plan.ready`, поэтому для terminal-сценария выбран обычный build без записей. Summary находится рядом с receipt, не внутри него; journal хранит `kind=start`, а `run_start` — только нормализованное событие. Эти ожидания теста исправлены по реальному контракту.

## Native A07: живой S и отрицательные случаи

`e2e-electron/cycle-real-sidecar.spec.ts`, `-g P017`: **3 passed за 15.4 с**, Node 24.22.3, Electron 45.0.0, Xvfb, настоящий sandbox/preload/main/renderer и установленный non-editable engine. Только loopback mock provider и новые HOME/XDG/TMP/project; старый backend не нужен. Все synthetic POST проверяют отсутствие токенных provider ceilings A20.

1. **S mid-flight → закрыть → обычный запуск приложения.** После двух чтений provider удержан до первой write. Renderer PID исчезает, прежние main/sidecar остаются. После снятия gate без окна появляется permission, но файл не меняется. Обычный второй Electron launch открывает окно **той же** cycle/session/generation; раскрытая лента содержит прежние `шаг 1: read ok` и `шаг 2: read ok`. Только явные owner Allow применяют два файла канонического S. В journal **1 start, 0 resume, 2 completed write intents**; 5 POST `read/read/write/write/finish`. `calc.py` и `test_calc.py` имеют ожидаемые байты, отдельный `python3 -B -m unittest test_calc` проходит. Это одна публикация каждого из двух целевых файлов S, не повтор задачи. Квитанция показывает имя проекта. После финала при ещё открытом окне sidecar PID отсутствует.
2. **Финал полностью без окна.** Read → удержанный finish → закрытие → release. Host сам доходит до `will-quit`, сохраняет одну terminal-квитанцию. После полного нового запуска видны прежний summary и строковые limitations, без дополнительных model calls или Resume. Намеренный partial не превращается в полный успех.
3. **Явный Quit ожидающей задачи.** На реальном owner question `app.close` проходит production Quit/shutdown. Checkpoint имеет `clean_close=true`, `finished=false`; дополнительный вызов модели не происходит.

Существующий `unsent-draft-close.spec.ts` отдельно: **1 passed за 4.6 с** — закрытие Stay и Quit Stay сохраняют draft и живой bridge; Quit Leave штатно завершает приложение. В этом fixture задан `SQWIDIX_E2E_PYTHON` на установленный стендовый Python.

В native измерениях после фактического production `will-quit` Playwright `app.close()` отключает отладочные транспорты, способные удерживать уже завершённый Node. Нельзя приписывать это закрытие тестового inspector продуктовой очистке. Проверки штатного `will-quit` и sidecar exit выполняются **до** transport cleanup; финальный main PID проверяется после него.

## Наблюдение памяти и процессов

Точный [JSON](window-profile.json), SHA-256 `701b4746be8bc2e886522cdf8409f4eae1254e85c16a3c672f3e16eb9e3651f0`, скопирован из `stand/p017/native-final4-profile.json` без пересчёта. `/proc/<owned pid>/{status,smaps_rollup,fd}` для одного S:

| Точка | Main PSS / RSS / fd | Renderer PSS / RSS / fd | Sidecar PSS / RSS / fd |
|---|---|---|---|
| Окно, задача работает | 99082 / 174984 КиБ / 98 | 103582 / 162996 КиБ / 42 | 45121 / 57796 КиБ / 53 |
| Окно уничтожено, задача работает | 112700 / 175148 КиБ / 94 | PID отсутствует | 45123 / 57796 КиБ / 53 |
| Новое окно, финал | 101598 / 177628 КиБ / 113 | 97655 / 157584 КиБ / 37 | PID отсутствует |
| Финальное окно закрыто | PID отсутствует | окно закрыто | PID отсутствует |

Это точечные значения отдельных процессов, **не** общий peak дерева, не CPU/энергопрофиль, не порог ускорения, не доказательство полного охлаждения и не долгий leak/stress-тест. PSS main может увеличиться после выхода renderer из-за перераспределения shared pages; вычитать его как чистую экономию некорректно. Отсутствие PID проверено, а не заменено словом «остановлено» для zombie.

## Выборочные проверки и воспроизведение

Из `harness-app` с Node 24.22.3 и приватными HOME/TMPDIR на `/home`:

```bash
node node_modules/vitest/vitest.mjs run \
  tests/cycle-window-snapshot.test.ts tests/cycle-window-lifetime.test.ts \
  tests/supervisor.test.ts tests/cycle-snapshot-recovery.test.ts \
  tests/cycle-stop-generation.test.ts tests/bridge-parity.test.ts \
  tests/ui/cycle-event-order.test.tsx tests/ui/cycle-terminal-truth.test.tsx \
  tests/ui/cycle-receipt.test.tsx tests/ui/cycle-unknown-effect.test.tsx \
  tests/bridge-cycle-launch.test.ts --maxWorkers=1 --reporter=dot
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.json
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.node.json
```

**68 passed в 11 файлах за 10.66 с**, оба typecheck прошли. Включены прежние `1/3/3/2`, permission, terminal и generation guards P014/P016, новые snapshot/lifetime и visible receipt. Полный suite не запускался.

Собрать **только отдельный стенд**, не пользовательский `dist`:

```bash
node node_modules/vite/bin/vite.js build --mode main
node node_modules/vite/bin/vite.js build --mode preload
node node_modules/vite/bin/vite.js build --mode renderer
node scripts/verify-build.mjs
SQWIDIX_CLI="$ENGINE/bin/sqwidix" \
  node node_modules/@playwright/test/cli.js test \
  --config playwright.electron.config.ts cycle-real-sidecar.spec.ts -g P017
SQWIDIX_E2E_PYTHON="$ENGINE/bin/python" \
  node node_modules/@playwright/test/cli.js test \
  --config playwright.electron.config.ts unsent-draft-close.spec.ts -g 'Electron native close'
```

Здесь `dist` worktree был локальной symlink на `.git/sqwidix-local/stand/p017/app-dist`, установленный `$ENGINE` — `stand/p017/engine`, Xvfb — отдельный дочерний процесс. Короткий TMPDIR — `/home/deck/Desktop/sqwidix/.tmp/p017`, каждому запуску — новые подпапки. Wrapper `stand/p017/run_native.py` передаёт Xvfb только имеющуюся локальную libnettle и завершает только собственный display. Для записи нового resource JSON можно задать `SQWIDIX_WINDOW_PROFILE` на **несуществующий** файл.

Артефакты (внутренняя версия пакетов 0.1.52):

| Артефакт | SHA-256 |
|---|---|
| core wheel | `80e64b9baa5c7d3752a6b348d9a5e9915d3a726d772493a1f128aa26d780034a` |
| remote wheel | `21cc37b9cd7ffbc4abafbf4770101fd3325fa7330c1a745db3a893f2f05c54e5` |
| main `index.cjs` | `c6382bd6d6c4adadc168e3f4253372564e031af0cdcb28e051e8e06d9ef7987f` |
| preload `index.cjs` | `ec269c3654d035df0551f38f8febb7c074ae406609914824db27e31826343a59` |
| renderer entry `index-CpG0TYw2.js`, 187935 байт | `c5877c3b18a8aeaf1707be6fdc275e922459724bdb6bf66f77b3868bf9db1208` |

`verify-build.mjs` прошёл: относительные renderer assets, entry <320 kB, sandboxed main, contextBridge preload. Пять guards прошли перед продуктовым коммитом; secret scan — 5342 файла, 179 прежних аттестованных находок, 0 новых. После добавления evidence все пять повторены с exit 0, secret scan — 5344 файла / 179 прежних / 0 новых; зависимости всех verified проверены по CSV (17 verified, 118 waiting). Manifest, scanner, правила, лицензии, provider ceilings и core API не ослаблялись.

## Источники, откат и пределы

[Разбор R18](../unified-harness/MATRIX.md#p017): `TV-PERS-19` — OS keep-awake, а не window executor; `TV-PERS-20` — token-triggered persistent compaction, не P017 и не допустимый provider ceiling A20. Оба отдельно отмечены неприменимыми в VECTORS. Назначенных P017 прежних REUSE-решений нет; сторонний код не копировался.

Откат: явно сохранить/остановить активную работу и дождаться shutdown, затем вернуть прежний Desktop bundle. История/checkpoint не мигрировали; добавленные поля status необязательны. Не завершать main с активной задачей под видом безопасного отката и не считать повторный start способом чтения результата.

Ограничения: bounded ring, не бесконечная история; post-terminal findings exception выше; настоящее зависание кооперативного worker сохраняет ограничения P016. Windows/macOS, упаковка установщика, полный suite, внешний стенд/CI, sleep/shutdown-device, distributed execution и stress/performance-гейт не проверялись. Тег, Draft, публикация пакетов/релиза и production deploy не выполнялись, `main` не менялся. Следующая карточка — P018.
