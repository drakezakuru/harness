# L8-CODE-ACTION — мелкий кодер: code-as-action и карта репозитория

Лёгкий агент отдаёт **один Python-блок** вместо десятка вызовов инструментов. Рантайм исполняет
блок в рабочем каталоге с жёсткими лимитами (время, память, сеть выключена) и возвращает
наблюдение. Вместо чтения всего дерева агент видит карту: файлы, символы (класс/функция/метод),
размеры и поиск по имени символа; карта кэшируется по `mtime_ns` + размеру.

## Точки подключения

| Файл | Символ | Роль |
|---|---|---|
| `backend/swarmdeck/agents/actions.py` | `Code`, `RepoMapView`, `parse_action` | Новые действия `code` и `repo_map`; поля ограничены разбором (память, таймаут, размер ответа). |
| `backend/swarmdeck/agents/repo_map.py` | `RepoMapCache`, `RepoMap`, `Symbol`, `FileEntry` | AST-карта: классы/функции/методы + размер файла; поиск; кэш по отпечатку (путь, `mtime_ns`, размер); `render()` урезает контекст до `max_chars`. |
| `backend/swarmdeck/runtime/code_action.py` | `execute_code`, `CodeLimits`, `CodeResult` | Исполнение одного блока: `unshare --net`, `RLIMIT_AS`/`RLIMIT_CPU`, kill-таймаут, запрет сокетов как запасной рубеж, наблюдение с пометками лимитов. |
| `backend/swarmdeck/services/aci_contract.py` | `ACTION_LIMITS["code"|"repo_map"]` | Контракт ACI: 20 000 символов / 60 с для блока, 20 000 / 20 с для карты. |
| `backend/swarmdeck/agents/loop.py` | `AgentPort.code/repo_map`, `_execute` | Dispatch действий в цикле; наблюдение попадает в историю сообщением `РЕЗУЛЬТАТ code/repo_map`. |
| `backend/swarmdeck/agents/service_port.py` | `ServicePort.code`, `ServicePort.repo_map` | Порт: границы рабочего каталога, кэш карты на запуск, отказы `ToolRefused` вместо тишины. |
| `backend/swarmdeck/services/code_action_pilot.py` | `run_pilot`, `compare_modes`, `generation_two` | Пилот 3×2: правка функции, новый тест, конфиг; сравнение шагов, токенов, времени. |
| `backend/scripts/code_action_scenario.py` | `run_scenario` | Сквозной прогон: карта 1000 файлов → точечная правка → проверка сети/времени/памяти; JSON-эвиденс. |

## Ограничения исполнения

- **Сеть:** `unshare --net` создаёт сетевое пространство имён только с loopback; внутри блока
  дополнительно подменяются `socket.socket`, `create_connection`, `getaddrinfo`, `socketpair`.
  Если `unshare` недоступен или прав не хватает, блок всё равно не может открыть сокет, а в
  наблюдении стоит `network_namespace=false` и limitation `network_scope=python-socket-denial`.
- **Время:** `subprocess.communicate(timeout=...)` + `killpg(SIGKILL)`; код выхода 124 и
  `timed_out=true` в наблюдении. Дополнительно `RLIMIT_CPU`.
- **Память:** `RLIMIT_AS` в дочернем процессе (128–2048 МБ, по умолчанию 512); попытка выделить
  больше заканчивается `MemoryError`, а не убийством узла.
- **Рабочий каталог:** блок стартует в `root` агента; путь проверен портом, вне каталога — отказ.
- **`code` не должен тихо падать:** ненулевой код, таймаут и усечение видны вObservation; `bash`
  остаётся отдельным действием, code-as-action его не подменяет.

## Пилот и поколение 2

`three_tasks()` задаёт три задачи: `edit-function`, `new-test`, `config`. Каждая прогоняется в
режимах `code_action` (один блок) и `tool_call` (последовательность реальных файловых действий
`repo_map → read_file → edit_file/write_file → read_file`). Измерения: число шагов, размер
действий, `wall_sec` и оценка токенов `chars/4`. **Настоящие токены модели — `null`**: в этой
среде нет платного вызова, подставлять выдуманные числа запрещено. `source=local-scripted`
означает, что ответ агента подан сценарием, но файлы меняются и проверяются по-настоящему.

`DEFAULT_MODEL = own/gpt-6.1-sol`, `generation_two()` запускает тот же пилот с `generation=2`.
Фактическая смена дефолта и перезапуск контроллера после gate — действие контроллера, не пакета.

Запуск:
```
PYTHONPATH=backend:harness/src:. python -m swarmdeck.services.code_action_pilot --out /tmp/pilot.json
PYTHONPATH=backend:harness/src:. python -m swarmdeck.services.code_action_pilot --generation 2 --out /tmp/pilot-g2.json
PYTHONPATH=backend:harness/src:. python backend/scripts/code_action_scenario.py --out /tmp/scenario.json
```
