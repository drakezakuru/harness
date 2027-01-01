# P016 · Остановка без сирот · 0.1.6.8 (кандидат)

[Глава 02](../unified-harness/releases/02.md#p016) · [Очередь](../unified-harness/QUEUE.csv) · [Матрица](../unified-harness/MATRIX.md#p016) · [Машинный профиль A25](stop-profile.json)

01.01.2027 · база P015 `b6c321f`, продукт и тесты `452ea7f2fbbabcf94cdf8520156052bfed50d9b8`. **Локально проверены отмена по поколениям A08 и ограниченный синтетический профиль A25.** Это не полный ресурсный гейт, не внешний стенд и не версия `done`.

## Живые пути и изменение

Две независимые границы: `CycleProvider.stopCycle → bridge → CycleSupervisor.forwardCommand → SidecarProcess.stop` выбирает правильную попытку, а `run_task → AgentLoop._finish / _emit_death_handoff → owned-worker drain` отвечает за фактический выход. Python sidecar выдаёт terminal после завершения основного и уже запущенного бокового worker. Сигнал отмены сам по себе не является квитанцией остановки.

- Каждый host attempt получает непрозрачный UUID `generation`, отдельный от engine session. Start-ответ, status/snapshot и host live-event projection сообщают его renderer. Stop передаёт `expectedGeneration`; несовпадение отклоняется **до** вызова sidecar. После Resume, включая retained-checkpoint resume в новом host, отсутствующее поколение также даёт `stale_generation`. На первом non-resume запуске сохранена совместимость со старым generation-less stop, но явно переданное чужое поколение не принимается. Python wire не расширялся.
- Старый `stream.stop`, отложенный до завершения start-handshake, сохраняет пару cycle/generation исходной попытки. После нового Resume он не перенаправляется на нового исполнителя. Повтор matching stop в той же активной попытке допускается; reply означает запрос `stopping`, а не manufactured `stopped`. Terminal приходит штатным событием или фактическим onExit.
- Фоновый read-only инструмент получает ID `bg-<owner UUID>-<seq>` вместо повторяющегося `bg-1`. Другая попытка не находит такой старый ID в своей очереди. `stop_background` честно сообщает запрос отмены и отбрасывание позднего результата. Итоговый report следует за join принадлежащих попытке background-вызовов, timed-вызовов и уже запущенных background-детей; ещё не начатая очередь детей при этом **не исполняется**.
- `ToolExecutor.close` закрывает владельца, ждёт вызовы, пережившие timeout, и завершает простаивающие именованные полосы. Это не убийство Python-потока. Внутренний `_FinishAfterModel` переносит финализацию за пределы общего `Budget.model_turn`, иначе ожидание ребёнка могло удерживать нужный ему lock. Общий drain используется и при перехваченном `SystemExit`/`KeyboardInterrupt`; ошибка записи промежуточного события не пропускает закрытие остальных исполнителей.
- Боковой `/btw` также принадлежит попытке. При завершении приём новых вопросов закрывается под state-lock, а текущий worker join-ится **вне** него, до normal/error terminal. После нового start приём открывается вновь. Кооперативное ожидание действительно зависшего вызова может продолжаться: оно не выдаётся за успешное убийство; остаётся существующая host escalation группы процесса.

Глобальный stop-файл уже проверял `owner_nonce` текущего token. Это защищает от старого файла, но не от позднего запроса, заново выбравшего текущую запись по cycle ID; поэтому исправлена именно host-команда. Существующая core CLI `cancel` оставляет постоянный маркер отменённой сессии и запрещает её resume. Эта модель не превращалась здесь в переиспользуемую отмену по поколениям.

## Красные сценарии и ревью

- Python red: **3 failed за 0.44 с** — report раньше завершения фонового чтения, одинаковый `bg-1` у разных owners, отсутствует закрытие ToolExecutor. Отдельный точный background-child/tool red: **1 failed за 0.31 с**. Первоначальный child-модельный тест удерживался общим model lock и не доказывал эту гонку; заменён наблюдаемым медленным инструментом ребёнка.
- Model-lock red: **1 failed за 0.29 с** — terminal drain выполнялся внутри `model_turn`. После переноса lock освобождается до joins. Два старых background-теста обновлены на полный owner-scoped ID, прежние проверки позднего результата сохранены.
- Desktop red: **11 failed** на прежнем коде. Поздний stop и его повтор из G1 вызывали `G2.stop` дважды; отложенный host stream-stop — ещё один такой сценарий. Новые тесты покрывают matching/foreign/missing generation, первый legacy stop и resume в новом host, реальные stop-counters и продолжение нового цикла.
- Независимое статическое ревью выявило обход drain через death-report. Регрессии `SystemExit`/`KeyboardInterrupt`: **2 failed за 0.43 с**, исправлены единым drain. Отдельный sidecar red: **1 failed за 0.72 с** — `stopped` раньше завершения `/btw`. После исправления ревью сняло blocker и не нашло новой lock inversion. Проверена и настоящая pending child queue: normal/stop-финализация её не запускает. Ревью не считается самостоятельным тестовым прогоном.

## A25 · три изолированные команды

[Сценарий](../../checks/direct_stop_lifecycle.py) вызывает существующий `VerificationRunner` с `shell=False`, `sys.executable -I -B -c`, синтетическими argv и без сети/моделей. Одна успешная команда, одна отменяемая после ready-маркера, одна намеренно зависшая с собственным дочерним процессом и timeout 0,4 с. Прогон выполнен родителем после остановки зависшей задачи агента без результатов; измерения агента не приписываются этому профилю.

| Случай | Фактический исход | Полное время | От наблюдаемого запроса отмены до возврата | От начала termination до возврата |
|---|---|---:|---:|---:|
| success | `pass`, exit 0 | 85.702 мс | — | — |
| cancel | `real_fail`, exit неизвестен | 205.378 мс | 157.114 мс | 157.050 мс |
| timeout | `timeout`, exit неизвестен | 559.359 мс | — | 157.644 мс |

При возврате во всех случаях **0 работающих** собственных leader/child. После cancel и timeout leader уже отсутствовал, но child был `Z`: это не живой исполнитель и не отсутствие PID. Одноразовый профилирующий процесс с Linux process-local subreaper сам собирает только своего потомка через `waitpid`; после этого и интервала 200 мс оба PID отсутствуют. Эта уборка тестовым профилировщиком **не выдаётся за reaping в production runner**. При успехе оба PID отсутствовали уже при возврате.

Профилировщик: 12 fd и 1 thread до/после каждого случая; по серии PSS 19952→20027 КиБ, RSS 30052→30396 КиБ. Это память самого профилировщика, не Desktop, не пик памяти всего дерева и не performance baseline. Интервал 200 мс — только точка наблюдения, не утверждение полного остывания. Три артефакта занимают суммарно 59 байт; JSONL-журнал в этом process-only профиле не создаётся (0 байт). [Полный JSON](stop-profile.json), SHA-256 `2e09fa38bcb95601a27260d5982b80336455bd3b3534cc5cf2057365ed20c9b3`.

Воспроизведение из корня дерева с подготовленным test-venv, новым выходным каталогом и свежими `HOME`/`TMPDIR` на диске:

```bash
PYTHONPATH="$PWD/harness/src:$PWD/harness-remote/src" \
  python -B checks/direct_stop_lifecycle.py /absolute/new-private-output-directory
```

Без порогов ускорения, полного stress/performance-гейта или сравнения с другой реализацией.

## Выборочные регрессии

Python 3.14 / pytest 9.2.0, свежие `HOME` и `TMPDIR` вне checkout, `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`, `PYTHONPATH="$PWD/harness/src:$PWD/harness-remote/src"`:

```bash
python -B -m pytest -p no:cacheprovider -q --tb=short \
  harness/tests/test_stop_ownership.py harness/tests/test_stop_side_question.py \
  harness/tests/test_cooperative_cancel.py harness/tests/test_stop_no_child_leak.py \
  harness/tests/test_stop_interrupt.py harness/tests/test_sidecar_lifecycle.py \
  harness/tests/test_phase_c_observe.py harness/tests/test_phase_j_tools.py \
  harness/tests/test_phase_i_subagents.py harness/tests/test_handoff.py \
  -k 'stop_ownership or stop_side_question or cooperative_cancel or stop_no_child_leak or stop_interrupt or sidecar_lifecycle or timeout or background or handoff'
```

**77 passed, 69 deselected за 26.12 с.** Дополнительная совместимость resume/P015/intents/protocol и process-group checks:

```bash
python -B -m pytest -p no:cacheprovider -q --tb=short \
  harness/tests/test_resume.py harness/tests/test_midflight_control.py \
  harness/tests/test_intent_boundaries.py harness/tests/test_protocol_contract.py \
  harness/tests/test_desktop_bridge_protocol.py::test_contract_is_versioned_and_complete \
  harness/tests/test_desktop_bridge_protocol.py::test_exit_code_table_matches_the_cli \
  harness/tests/test_phase_c_observe.py::test_run_bounded_kills_the_whole_group_not_only_the_leader \
  harness/tests/test_phase_c_observe.py::test_a_timed_out_command_hook_kills_its_process_group_and_stays_fail_closed \
  harness/tests/test_phase_c_observe.py::test_run_bounded_returns_output_and_status_without_a_timeout
```

**77 passed за 10.69 с.** Это отдельные выбранные области, не полный suite. Из `harness-app`, установленный Node 24.22.3 / Vitest 5.0.5:

```bash
node node_modules/vitest/vitest.mjs run \
  tests/cycle-stop-generation.test.ts tests/ui/cycle-stop-generation.test.tsx \
  tests/supervisor.test.ts tests/cycle-snapshot-recovery.test.ts tests/cycle-jsonl-recovery.test.ts \
  tests/protocol-contract.test.ts tests/ui/cycle-event-order.test.tsx \
  tests/ui/cycle-terminal-truth.test.tsx tests/bridge-cycle-launch.test.ts \
  --maxWorkers=1 --reporter=dot
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.json
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.node.json
```

**68 passed в 9 файлах за 7.92 с**, оба typecheck прошли. Все пять guards прошли перед продуктовым коммитом: secret_scan — 5338 файлов, 179 прежних аттестованных находок, 0 новых; unwired — 0 ошибок. Scanner, attestation manifest, лицензии и A20 не менялись. Карточке не назначены отдельные VECTORS или прежние REUSE-решения; чужой код не переносился.

## Откат и пределы

Откат — прекратить новые фоновые назначения, сохранить диагностику и текущие checkpoint; не возвращать выбор отмены только по cycle ID для уже возобновлённых попыток. `generation`/`expectedGeneration` добавлены только к host-контракту, engine `ToolPort` и девять core CLI-команд не изменены. После Resume устаревший клиент без поколения получает честный конфликт и должен переподключиться; это fail-closed граница совместимости.

Невозможно принудительно остановить произвольный Python-поток: при зависании кооперативный join не обещает ограниченную задержку или terminal. Неисправимый процесс закрывает существующая host process-group escalation; внезапный `SIGKILL` остаётся `unknown`, не подтверждением атомарной отмены внешнего эффекта. Remote distributed children, Windows, native Electron E2E, полная сборка, внешний стенд/CI, stress и полный A25 performance-гейт не запускались. Нет тега, Draft, пакетов, публикации релиза или production deploy. `main` не менялся. Следующая P017 — отдельная проверка закрытия окна и повторного подключения.
