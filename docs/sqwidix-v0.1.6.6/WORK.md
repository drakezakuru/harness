# P014 · Порядок событий · 0.1.6.6 (кандидат)

[Глава 02](../unified-harness/releases/02.md#p014) · [Очередь](../unified-harness/QUEUE.csv) · [Матрица](../unified-harness/MATRIX.md#p014)

01.01.2027 · база P013 `56c1098`, продукт и тесты `0a1a7684047fb006a9b5f416e62d10c8ea993379`. **A07 проверен локально**, без внешнего сервера, новой задачи или автоматического ответа владельца. Версия не `done`.

## Достижимый путь и изменение

`cycle_protocol.py` валидирует один фрейм, но не владеет клиентским курсором. Живой Desktop: `SidecarProcess.handleStdout → SequenceTracker → CycleSupervisor → IPC → CycleProvider → realCycleReducer`. Python sidecar пишет advanced-поток через `EventLedger.emit`, simple-профиль наблюдается текущим хостом и status, без нового disk-ledger. Идентичность цикла проверяется до продвижения cursor. Старая попытка отделяется объектом текущего supervisor/sidecar и корреляцией RPC; отдельное поле attempt в wire-схему не добавлено. Session может законно смениться внутри того же запуска при plan→execute, поэтому авторитетный снимок текущего sidecar допускает эту смену; чужой cycle, folder и поздние callbacks прежнего sidecar не допускаются.

- Main раньше отвергал оба события 3 в `1,3,3,2` без восстановления. Теперь очередь переставленных событий ограничена 64: результат выдаётся один раз в порядке `1,2,3`. Повтор одного ID на другой позиции, конфликт payload и переполнение — ошибки, не успех. При пропуске существующий RPC `status` запрашивается совместно для всех ожидающих того же запуска; проверенный snapshot дополняется оставшимся хвостом. Добавлено только внутреннее IPC-сообщение `cycleSnapshot`, не новый исполнитель или провайдер.
- Renderer больше не прыгает через gap. Он сохраняет последнюю проекцию, запрашивает один status; если проверенный снимок отстаёт от замеченного события — один существующий `cycle.follow`. Подписка одна, бесконечного буфера событий и дополнительного polling нет. Ошибка сохраняет прежний вид и использует штатный retry/backoff с учётом `autoReconnect`. Явный Resume сбрасывает проекцию и cursor; старое/повторное событие или running-snapshot не открывает terminal заново.
- Status восстанавливает вопрос и отсутствующий запрос разрешения. Восстановленный запрос требует свежего явного owner-ответа через PermissionBroker, без preapproval; старое закрытое ожидание снимается с `by=disconnect`, не отправляется как решение владельца. Срок разрешения берётся из исходного абсолютного `expires_at` без продления при пересчёте. Хвост, пришедший во время status, не откатывается старым снимком; новый оставшийся gap сохраняет необходимость retry. После закрытия sidecar доступен локальный terminal snapshot.
- Python `EventLedger` при загрузке и emit применяет одинаковые правила: строго целый `seq >= 1`, непустой строковый ID, непрерывность, проверка дублей и конфликтов. Прежний reader при загрузке приводил значения через `int` и перезаписывал карты. Отсутствующие ID/seq при emit по-прежнему генерируются для прежних producers.

## Красные сценарии и A07

До исправления: main — **5 failed**; renderer на Node 24 — **13 failed, 13 passed**; Python ledger — **53 failed, 18 passed за 2.77 с**. Ошибка jsdom на системном Node 20 (`ERR_REQUIRE_ESM`) не была результатом теста: использован уже установленный Node 24.22.3, зависимости не менялись.

[Связный CycleProvider](../../harness-app/tests/ui/cycle-event-order.test.tsx): `1 started, 3 current-question, 3 duplicate, 2 stale-question`, затем проверенный status с единственным актуальным вопросом, ответ, один итог и повтор финала. До снимка поздний вопрос не показывается; затем виден ровно один актуальный QuestionCard. Ошибка status и повторное подключение не создают `cycle.start` или `cycle.grant`. Проверены один read-only follow при отставшем снимке, чужие identity, ошибочные номера, same/lower/higher stale running после terminal, legacy без seq и Resume с первым seq 1 либо 42.

[Настоящий JSONL child](../../harness-app/tests/cycle-jsonl-recovery.test.ts) запускается через production `SidecarProcess`, не только тестирует tracker. Дочерний Node-процесс отдаёт 1 и дважды 3 без 2; status восстанавливает вопрос. Переподключение со старым cursor получает snapshot, один `answer` завершает тот же цикл. `start`, `status`, `answer` вызваны по одному, финал имеет одну event identity. Это реальный JSONL transport, но не native Electron-окно и не реальная модель.

Независимое статическое ревью выявило residual gap и закрытый sidecar с вечным `needsSnapshot`. Красный прогон **2 failed, 11 passed**, затем дополнительный stale-snapshot/residual-gap **1 failed, 13 passed**. Исправления проверены до общего прогона. Предположение о запрете любой смены session снято после сверки настоящего plan→execute lifecycle; тест легитимной смены и запрет callbacks старой попытки раздельны.

## Фактические команды и результаты

Свежие `HOME`/`TMPDIR` на `/home` вне checkout, без реальных ключей. Из `harness-app`, Node 24.22.3 / Vitest 5.0.5:

```bash
node node_modules/vitest/vitest.mjs run \
  tests/cycle-jsonl-recovery.test.ts tests/cycle-event-order.test.ts \
  tests/cycle-snapshot-recovery.test.ts tests/protocol-contract.test.ts tests/supervisor.test.ts \
  tests/ui/cycle-event-order.test.tsx tests/ui/connection-recovery.test.tsx \
  tests/ui/phase2-real-cycle.test.tsx tests/bridge-cycle-store.test.ts \
  tests/bridge-child-events.test.ts tests/ui/cycle-outcome-notice.test.tsx \
  --maxWorkers=1 --reporter=dot
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.json
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.node.json
```

**93 passed в 11 файлах за 14.43 с**, оба typecheck прошли. Из корня, Python 3.14 / pytest 9.2.0 с `PYTHONPATH="$PWD/harness/src:$PWD/harness-remote/src"`, `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`:

```bash
python -B -m pytest -p no:cacheprovider -q --tb=short \
  harness/tests/test_event_ledger.py harness/tests/test_protocol_contract.py harness/tests/test_web_stream.py
python -B -m pytest -p no:cacheprovider -q --tb=short \
  harness/tests/test_sidecar_http_subprocess.py \
  harness/tests/test_web_gateway.py::test_sse_live_stream_replay_truncation_and_epoch_resync
python -B -m pytest -p no:cacheprovider -q --tb=short harness/tests/test_z4b_proto_recovery.py \
  -k 'take_over_stdout or context_edit_append_only or memory_session_context or protocol_anti_silent or cli_run_json'
```

**119 passed за 0.63 с**; production Python sidecar на синтетическом loopback-провайдере и реальный SSE reconnect — **2 passed за 4.25 с**; прежние принятые H08-S05-08/S08-11 — **6 passed, 8 deselected за 1.27 с**. Это разные выбранные области, не полный suite. A20 и provider budgets не менялись. Пять guards прошли перед продуктовым коммитом: 5329 файлов, 179 прежних аттестованных находок, 0 новых; unwired — 0 ошибок. Единственная scanner-строка `cycle.py:136` сверена побайтно с `56c1098`, обновлены только существующий whole-file digest и provenance, сканер не менялся.

## Оборванный журнал и откат

При первой записи после оборванного EOF журнал не переписывается: дописывается LF, disk-only `{"_ledger_recovery":"sha256:<digest>"}`, LF и событие. Digest связан с точными сохранёнными байтами предыдущего оборванного фрагмента. Новый reader пропускает invalid JSON/UTF-8 только с непосредственно следующим полным совпадающим marker и выдаёт warning. Повторное открытие после append проверено; полная испорченная строка с LF без marker, standalone marker и семантические конфликты — fail closed. Валидная прежняя строка без LF и CRLF остаются читаемыми. Короткие `os.write` дописываются циклом; при I/O/fsync error нет ACK и изменения in-memory cursor. После такой ошибки требуется reopen/reconcile, а не повтор инструмента.

**Ограничение отката:** новый reader читает корректные прежние журналы, но старый reader не понимает recovered-журнал с marker. После первого recovery-append нельзя обещать откат бинарника с чтением этого файла: сохранить историю и пользоваться новым reader для просмотра/replay; не вырезать полные строки и не переписывать журнал ради старого клиента. До recovery-append возможен прежний клиент с полной загрузкой доступного журнала. Wrong-cycle disk rows, конкурентные writers и fault-injection fsync не исследовались; wire identity проверяется на входе Desktop.

Десять исходных векторов разобраны в [MATRIX](../unified-harness/MATRIX.md#p014) и VECTORS.csv: проверен свой сценарий A07, а не чужое число enum/таблиц/событий или чужие RPC/lease-реестры. Копирования стороннего кода нет. Native Electron E2E, полная сборка, внешний стенд/CI, стресс и power-loss не запускались. Ни тега, ни Draft, ни публикации/выкладки. `main` не менялся; общая очередь продолжается с P015.
