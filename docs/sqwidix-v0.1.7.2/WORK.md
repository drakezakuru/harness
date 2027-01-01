# P020 · Общий список дел · 0.1.7.2 (кандидат)

[Глава 02](../unified-harness/releases/02.md#p020) · [Очередь](../unified-harness/QUEUE.csv) · [Матрица R9/R19](../unified-harness/MATRIX.md#p020) · [Машинное evidence](inbox-profile.json)

01.01.2027 · база P019 `5c96980`, продукт и тесты `8004c04fd30b29609ebf6e4a1809291b99fd7c42`. **Локальные A19/C03 пройдены: три задачи, один вопрос, две квитанции; ответ второго окна не применяется повторно.** Не полный гейт, не версия `done`.

## Существующий путь и изменение

`harness/cycle.py` — ориентир реестра исполнителей, не готовый owner inbox. Достижимый Desktop-путь уже имел `CycleProvider.runs → GlobalCycleRail` в правом inspector: `Task menu → Cycle details`. Он показывал только папку/state/step и Stop, без вопроса, цели, квитанции или перехода к решению. Вместо нового хранилища/роутера расширен **существующий** список.

- Одна строка на cycle с folder/goal/status; derived порядок «нужно решение → в работе → завершено/ошибка». У ожидающей задачи видны count/текст вопроса, permission или plan; `Open decision` выбирает исходный проект и открывает его inspector. У terminal — read-only summary, reason, partial, evidence/not_checked/limitations и unknown-effect warning. Исторический receipt остаётся прямо в строке: существующий inspector использует текущий cycle папки, поэтому переход на старую вкладку не выдаётся за корректное открытие любого исторического запуска.
- `File → New window` создаёт ещё одно **штатное защищённое окно того же main/bridge**, не новый исполнитель. Меню содержит accelerator `CmdOrCtrl+Shift+N`; native тест вызывает production MenuItem, а не конструирует BrowserWindow. Синтез OS accelerator в Xvfb не сработал — keyboard E2E для него не заявляется.
- IPC принимает только зарегистрированные main-owned окна, их собственный mainFrame и прежний доверенный URL. Broadcast событий идёт только живым зарегистрированным окнам. Native picker/confirm/unlock привязаны к исходному RPC-окну через `AsyncLocalStorage`, без переноса на соседнее окно после закрытия владельца. Global idle/Quit/activate используют отдельный `lifecycleWindow`, не локальный RPC owner. Закрытие последнего окна очищает staged credentials; явный Quit последовательно закрывает окна с их Stay/Leave **до** teardown bridge.
- `QuestionStore` под существующим lifecycle flock перечитывает durable журнал перед ask/answer/cancel. Читающие pending/get тоже обновляют представление: старый клиент видит принятый ответ. Совпадающий повтор не добавляет запись, конфликтующий получает отказ; устаревшая cancel не затирает принятый answer. Журнал не переписывался, его формат не менялся.
- Sidecar, ожидающий foreground-вопрос, замечает durable ответ другого клиента и доставляет его один раз. Поздний RPC даёт явный `question_already_answered`, не повторный model turn. Background-вопрос публикуется после durable checkpoint и не останавливает worker; accepted background answers публикуются один раз. Добавлен **необязательный bool `background`** в `question.answered`, чтобы его ответ не сбрасывал ожидание другого foreground-вопроса. Python/main/renderer сохраняют эту семантику и валидируют marker.

Бюджеты остались time/steps; stdlib-only ядро, ToolPort и девять core CLI-команд не менялись. Код внешних проектов не переносился. Нового chief daemon, server backend, role/priority enum или отдельной очереди задач нет.

## Red → green и ревью

Все продуктовые red ниже выполнены родителем, не получены из текстового «PASS» агента:

| Сценарий до исправления | Фактический результат |
|---|---|
| Два независимых stale QuestionStore: конфликтующий, совпадающий и одновременный ответ | **3 failed за 0.17 с**: два durable answer и два winners |
| Внешний клиент записал answer, live sidecar продолжает ждать | **1 failed за 2.58 с** |
| Background-вопрос не доходит до live inbox | **1 failed, 1 deselected за 0.79 с** |
| Ответ background сбрасывает отдельный foreground wait | **1 failed, 2 deselected за 0.61 с**; отдельно воспроизведено в host supervisor |
| Async RPC окна A завершён после закрытия A, окно B живо | Native **1 failed за 2.4 с**: появился неожиданный `before-quit` |
| Список без ID/вопросов/квитанций | UI **1 failed**; после расширения прежние Stop/Stop all проверки сохранены |

Добавлены отрицательные и конкурентные случаи: отдельные процессы с заранее загруженными snapshots дают ровно одного durable winner; одинаковый повтор идемпотентен на диске; конфликт видит первый принятый текст; очередь читается до создания session; stale cancel не перезаписывает answer. Фоновое событие/ответ сохраняют текущий running/permission/plan/stopping state; неправильные marker-типы отклоняются.

Read-only агент нашёл два конкретных interleaving — mixed questions и RPC-owner idle. Оба воспроизведены и исправлены родителем. Агент прерывался из-за недоступности модели; **финального независимого clean bill не заявляется**. Новый scope не делегировался повторно пачкой.

Ошибки фикстур не объявлены продуктовыми red: frozen Config сначала меняли напрямую; protocol fixture пропускала обязательный `agent:root`; ранний idle marker ставился до фактического выхода CLI и дал false green. После переноса marker после subprocess completion native red подтверждён. Cleanup после failed assertion сначала ждал Stay и дошёл до timeout; теперь перед очисткой разрешается Leave только тестовой синтетической сессии. Rename guard выявил новое legacy env-имя в fixture: оставлено только `SQWIDIX_CLI`, исключения/rules не менялись.

## Native A19/C03

Собран текущий branch bundle, установлен текущий non-editable core+remote wheel. Linux / Electron 45.0.0 / Node 24.22.3 / Python 3.14, отдельный Xvfb, новые HOME/XDG/TMP/project; provider только `127.0.0.1`. Каждый synthetic POST в общем mock проверяет отсутствие `max_tokens/max_completion_tokens/max_output_tokens`.

**`-g 'P020|P019: sequential'`: 4 passed за 24.0 с.**

1. Три настоящих проекта и sidecar одновременно: A ждёт owner question, B/C удерживаются fixture gate. После release B/C общий список содержит **3 уникальных cycle-строки, 1 вопрос, 2 квитанции**; видны summary и limitations намеренно partial C. `Open decision` выбирает A. Штатное второе окно видит тот же вопрос и отвечает. Старый ответ первого окна отвергнут с `question_already_answered`. После финала A — три receipt; reload второго окна сохраняет те же ID и не создаёт новых задач/финалов. Journal: **1 answer**, events: **3 starts / 1 question.answered / 3 finished**. В конце Quit Leave во втором и Stay в первом сохраняют первое окно, его draft и живой bridge.
2. Async `presets.list` проходит реальный preload/main/CLI. Тестовый wrapper только задерживает команду до маркера и затем запускает настоящий установленный CLI. Пока RPC ждёт, исходное окно закрывается, другое остаётся с draft. После **реального завершения CLI** нет `before-quit`; sibling draft и folder RPC работают. Модель не вызывается. Проверяется production lifecycle, не вызов helper из теста.
3. Настоящий background ask_user → foreground ask_user. Background виден первым в pager. Его ответ не потребляет foreground: host остаётся `waiting_user`, форма второго вопроса пуста и требует нового owner-ввода. Два answer события и один terminal; 3 POST.
4. Прежние P019 sequential same-title вопросы подтверждают раздельные ID/owner answers.

**`-g 'P017|P001'`: 4 passed за 18.3 с.** Реальное закрытие mid-S/relaunch без replay, final без окон, explicit Quit ожидающей задачи и прямой S с двумя ожидаемыми файлами, четырьмя unittest и независимыми примерами. Ресурсные PID-наблюдения здесь повторяют прежний сценарий, но не образуют нового performance-гейта.

**`unsent-draft-close.spec.ts`: 1 passed за 3.1 с.** Stay при обычном закрытии/Quit сохраняет draft и bridge, Leave завершает штатно. Это отдельная выборка, не полный native suite. Отладочный transport Playwright после production `will-quit` закрывается отдельно; не выдаётся за очистку продукта.

## Целевые Python/Desktop проверки

Из корня дерева с fresh HOME/TMPDIR на `/home`, test-venv, `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`:

```bash
PYTHONPATH="$PWD/harness/src:$PWD/harness-remote/src" \
  python -B -m pytest -p no:cacheprovider -q --tb=short \
  harness/tests/test_question_clients.py harness/tests/test_question_external_answer.py \
  harness/tests/test_ask_user_contract.py harness/tests/test_ask_user_queue.py \
  harness/tests/test_local_session_archive.py harness/tests/test_resume.py \
  harness/tests/test_midflight_control.py harness/tests/test_stop_side_question.py \
  harness/tests/test_sidecar_http_subprocess.py harness/tests/test_protocol_contract.py
```

**75 passed за 12.03 с.** Из `harness-app` с Node 24.22.3 / Vitest 5.0.5:

```bash
node node_modules/vitest/vitest.mjs run \
  tests/ui/cycle-inbox.test.tsx tests/ui/cycle-global-rail.test.tsx \
  tests/ui/multiproject-rail.test.tsx tests/ui/cycle-project-scope.test.tsx \
  tests/ui/cycle-question.test.tsx tests/ui/cycle-receipt.test.tsx \
  tests/ui/cycle-event-order.test.tsx tests/ui/cycle-terminal-truth.test.tsx \
  tests/protocol-contract.test.ts tests/ipc-contract.test.ts \
  tests/electron-contract-parity.test.ts tests/cycle-window-lifetime.test.ts \
  tests/cycle-snapshot-recovery.test.ts --maxWorkers=1 --reporter=dot
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.json
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.node.json
```

**70 passed в 13 файлах за 14.02 с**, оба typecheck прошли. Собрать main/preload/renderer отдельно от пользовательского build и выполнить `node scripts/verify-build.mjs`, затем в отдельном Xvfb:

```bash
SQWIDIX_CLI="$ENGINE/bin/sqwidix" \
  node node_modules/@playwright/test/cli.js test \
  --config playwright.electron.config.ts cycle-real-sidecar.spec.ts -g 'P020|P019: sequential'
# Отдельные короткие выборки: -g 'P017|P001' и unsent-draft-close.spec.ts.
```

Стенд: `.git/sqwidix-local/stand/p020/`, wrapper `run_native.py`; short private TMPDIR `sqwidix/.tmp/p020`, новые подпапки на тест. Worktree dist был только symlink на `stand/p020/app-dist`, пользовательская сборка не перезаписывалась. Engine `stand/p020/engine` обновлён после review fixes; побайтово сверены **252 harness + 1 sqwidix + 22 remote** Python-модуля.

Пять guards перед продуктовым коммитом каждый exit 0: secret scan **5353 файла / 179 прежних аттестованных / 0 новых**, unwired 0. После evidence все пять повторены: exit 0, secret scan **5355 / 179 / 0**; CSV содержит 20 verified и 115 waiting, зависимости verified проверены; все шесть назначенных векторов разобраны. Scanner, attestation manifest и правила не ослаблялись. `verify-build` прошёл; renderer entry **189852 байт**, меньше 320 kB.

[Машинное evidence](inbox-profile.json), SHA-256 `208d300df954df7c0b1b17153b9a89d94d9535f10311940c1b7ed979cd168a7e`. В нём exact wheel/main/preload/renderer hashes; это агрегат фактических результатов, не независимая release-attestation.

## Индивидуальный разбор River

Источник: `infra/lore/reverse/river-full-reverse/cleanroom/12-conformance-tests.md:652,657–661`; собственные поведенческие аналоги, без копирования реализации/API.

- **TV-CHIEF-01 / R9:** адаптирована идея «нужно ваше решение» и nonblocking background question, отдельный ровно один ответ. River delegate-only state и notify recipient/alert поля не реализуются здесь.
- **TV-CHIEF-06 / R19:** локальный aggregate по существующим runs проверен на трёх задачах; SQL Query, peer deadline 2s, hosts/paged/cursor River не являются нашим status API.
- **TV-CHIEF-07:** число NeedKind/DeclaredKind/DecisionPriority, declaration_version и USER_COMPLETED — чужой schema contract; новые enum не добавлялись.
- **TV-CHIEF-08:** River board add/update/resolve/list, URL/context и виды merge/decision не являются read-only локальным cycle inbox. Полный board API не заявлен.
- **TV-CHIEF-09:** свой аналог durable ask/answer и rejected stale client пройден A19. Не добавлены resolve по title, owner-self refusal и четыре River request-outcome типа.
- **TV-CHIEF-10:** relayed/published notifications, priority/needs/owner_alert — другая поверхность. Внешние уведомления, Telegram и delivery не включались.

Каждый ID отражён отдельно в VECTORS; назначенных прежних REUSE-решений P020 нет. Ограничение background live discovery из P019 закрыто здесь после checkpoint; это не бесконечная история или активное восстановление всех старых вопросов любого формата.

## Откат и границы совместимости

- Откат UI — показывать состояния отдельных session без общего списка, не удаляя истории. Предварительно штатно остановить/сохранить активную работу и дождаться exit; не использовать restart как replay.
- **Matching bundle:** optional `background` в `question.answered` читается нынешним main/engine; старые strict readers его отвергают. Обновлять/откатывать Desktop и engine согласованно, не выдавать смешанные версии за совместимые. Persisted QuestionStore format не менялся.
- Перечитывание durable question journal выполняется под existing lock; стоимость длинной истории, большого числа клиентов и полная disk-corruption модель здесь не профилировались. Нет p95/CPU/energy/peak/stress утверждений.
- Правое окно статуса по-прежнему ориентировано на current cycle папки; исторический receipt показан inline. Multiple windows делят одну локальную authority, а не независимые multi-owner permissions. При недоступном/закрытом RPC-owner native consent не переносится соседнему окну.

Windows/macOS, OS-menu keyboard delivery, инсталлятор, полный suite, CI/внешний стенд, distributed execution, sleep/device shutdown, stress и полный performance-гейт не проверялись. Тег, Draft, публикация пакетов/релиза и production deploy не выполнялись; `main` не менялся. Следующая P021 — паспорт нагрузки и проверка EDQUOT/давности данных.
