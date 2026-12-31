# P005 · Критерий результата · 0.1.5.7 (кандидат)

[Глава 01](../unified-harness/releases/01.md#p005) · [Очередь](../unified-harness/QUEUE.csv) · [A02: трасса](parity.json)

31.12.2026, база `2ef61596dc5245a09def85ac166a2c1abbf811be`, локальный Python 3.14.6, wheel 0.1.52 SHA-256 `cb32af04c6e6e77d98207c590f1b304f5025f762d476e8138b49439e5f4131e4`. В архиве сверены три изменённых модуля с checkout. Вход без личных данных, временный HOME и синтетика.

## Цель и доказательство

`mission_contract.FailingTestFirstContract` хранит очередность repro → fix → verify по кодам выхода, но сам не вызывается из `finish`. Поэтому проверка результата встроена в фактический путь `sqwidix run --goal … --goal-check file:price.txt:<ожидаемый SHA-256> → loop.AgentLoop._goal_finish_gate → goal.verify_goal`. Владелец заранее указывает относительный путь и ожидаемый отпечаток. Только успешный `read` именно этого пути в текущем интервале даёт доказательство; локальный порт перепроверяет содержимое при finish через `workspace_file_sha256`. Нет произвольных команд и новых зависимостей. Проверка не распространяется автоматически на `exit:0` или серверный порт.

- [Красный тест](../../harness/tests/test_phase_h_plan.py): процесс успешно записал `90` вместо `179`; до правки `file:` не разбирался. После правки `exit:0` успешен, но файл отклонён. После исправления заново выполнена проверка в отдельном процессе с новой квитанцией (повторное чтение старой даёт cache hit). Неподтверждённые, устаревшие данные и закрытые пути не дают успеха. `pytest -q harness/tests/test_phase_h_plan.py -k 'goal or artifact'`: 20 passed, 14 deselected за 1.76 с.
- Установленный CLI в доверенной одноразовой папке, `--non-interactive --approval ultra --goal price --goal-check file:price.txt:<SHA-256 от байтов 179>`: loopback-модель прочитала неверный файл, запросила finish, записала верную цену, прочитала и повторила finish. В `session.jsonl` два `goal.verify`: false → true, 5 POST, итоговый exit 0. Ограничители токенов не отправлялись.

## A02

`python3 -I -B checks/direct_parity.py "$V/bin/sqwidix"` с обычной установкой core как в [P001](../sqwidix-v0.1.5.3/WORK.md). [Проверка](../../checks/direct_parity.py) сравнивает две независимые копии [S](../../checks/fixtures/direct-s.json) с единым сценарием. CLI и настоящий `harness_remote.server_runtime.run_server_task` локально, роль coder, разрешены только записи двух файлов. Модель синтетическая; входы посчитаны профилировщиком, не заглушками ядра. По одному `run_task` и `AgentLoop.run` и по 5 обращений к модели. Без прежнего backend; исходный снимок сервера неизменен. `90 != 179` → 4 unittest на каждой копии, скрытые соседние примеры, идентичные имена и байты обоих результатов. CLI с трассой до проверки 2876.149 мс, PSS при первом чтении 45694 КиБ. Серверный PSS не измерен. Это не PG, Roy или перенос между машинами: прежний адаптер не выбран (ACCEPTANCE, строка 63). Полный CI и релиз не выполнялись.

Откат: убрать новый вариант проверки и вернуться к предыдущему CLI, не считать ранее запрошенный файловый критерий пройденным без независимой сверки. Сохранять исходную квитанцию как непроверенную, не заменять проверку одним exit code.

Итоговая выборка: `test_phase_h_plan.py`, `test_v0151_w4.py::test_mission_contract_and_failing_test_first`, `test_server_runtime.py::test_run_writes_file_and_finishes_input_snapshot_untouched`, `test_installed_package.py::test_installed_core_cli_and_modules` из `harness/tests/`: 37 passed за 47.35 с.
