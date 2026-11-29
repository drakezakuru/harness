# L8-VERIFY-FIRST — проверка раньше письма

Пакет фиксирует порядок работы над кодовой задачей в коде, а не в устной договорённости:
`localize → test-design → code → run-tests → fix`. Следующий шаг выбирает драйвер, а не LLM;
готовность задача получает только от тестов/линта/типов.

## Точки подключения

| Файл | Символ | Роль |
|---|---|---|
| `backend/swarmdeck/agents/verify_first.py:41` | `PIPELINE` | Жёсткий порядок шагов (`Stage` в `verify_first.py:33`). |
| `backend/swarmdeck/agents/verify_first.py:262` | `PipelineRunner` | Драйвер: вызывает шаги по порядку, гоняет fix-цикл, ведёт протокол. Обработчик, вернувший чужой шаг, получает `PipelineProtocolError`. |
| `backend/swarmdeck/agents/verify_first.py:118` | `machine_gate` | Единственный источник «готово»: тесты + линт + типы зелёные. `human_approval` только фиксируется в `ignored_approvals`; «лид посмотрел» не меняет `ready`. |
| `backend/swarmdeck/agents/verify_first.py:167` | `checks_from_named` | Адаптер от имён прогонов `qa_runner.RunSpec`/`RunResult.green` к проверкам гейта. Неизвестное имя не превращается в зелёную проверку. |
| `backend/swarmdeck/agents/verify_first.py:210` | `StageRecord` / `PipelineRun.to_dict()` | Минимальный протокол: шаг, раунд, ok, деталь, проверки. |
| `backend/swarmdeck/agents/verify_first.py:364` | `parallel_units` | Параллелизм только при разных репозиториях либо непересекающихся файлах и фикстурах, и только со своей проверкой на единицу. |
| `backend/swarmdeck/services/verify_first_pilot.py:223` | `run_pilot` | Пилот: 5 задач одного класса × 2 режима (`single`, `pipeline`). Без исполнителя — `PilotUnavailable`, не фиктивные цифры. |
| `backend/swarmdeck/services/verify_first_pilot.py:163` | `compare_modes` | Сравнение по pass@1, токенам в/выход, цене и wall-clock; неизвестные значения остаются `None`. |
| `backend/swarmdeck/services/verify_first_pilot.py:34` | `DEFAULT_MODEL` | `own/gpt-6.1-sol` — дефолт поколения 2; `generation_two()` (ст. 258) не смешивает его с gen1. |
| `backend/swarmdeck/services/verify_first_pilot.py:351` | `main()` | CLI: `--scripted` — проверка механики; без флага — реальный вызов модели, при отсутствии ключа честный отказ с кодом 2. |

## Пайплайн и гейт

1. `localize` — поиск и сужение контекста (реальный адаптер передаёт найденные пути в `ctx.data`).
2. `test-design` — описание проверки до написания кода; тест фиксируется в протоколе.
3. `code` — правка.
4. `run-tests` — прогон тестов/линта/типов; результат разбирается в `CheckOutcome` (например, через `qa_runner.parse_pytest_output` — это не «exit 0 = успех», B40).
5. `fix` — вызывается драйвером, только если гейт красный, затем `run-tests` повторяется. Число раундов ограничено `max_fix_rounds` (по умолчанию 2).

Решение «готово» принимается `machine_gate`: все три проверки присутствуют и зелёные. Красная
проверка, отсутствие результата, неизвестный ключ или несовпадение вида проверки — неготовность
с причиной. Одобрение человека протоколируется как проигнорированное.

## Пилот и поколение 2

`five_tasks()` задаёт 5 задач класса `verify-first/guard-fix` (небольшая правка guard-функции).
Каждая задача прогоняется в режимах `single` и `pipeline`; `compare_modes` отдаёт сводки и
дельту `pipeline − single` по pass@1, токенам, цене USD и среднему wall-clock. Неизвестный расход
или токены не превращаются в ноль (`cost_unknown_tasks`, `tokens_unknown_tasks`).

`ScriptedExecutor` — детерминированный тестовый дублёр: он проверяет, что Measurement-механика
(pass@1, токены, цена, wall-clock, сравнение режимов) работает, и помечает отчёт `source=scripted`.
Это **не** прогон живой модели и не доказательство качества пайплайна. Реальный прогон идёт
через `HttpPilotExecutor` + `build_http_executor()` (клиент и цена из конфигурации харнесса).

Смена дефолта зафиксирована константой: `DEFAULT_MODEL_V1 = deepseek-v4.1-flash-1017`,
`DEFAULT_MODEL = own/gpt-6.1-sol`. `generation_two()` запускает тот же пилот на новой модели
в `generation=2`. Живой перезапуск контроллера после смены дефолта — прерогатива контроллера
после gate (см. `l8-budget-pre.md`, раздел «Поколение 2»), а не этого пакета.

## Известные ограничения этой среды

- В харнесс-воркдере нет настроенного ключа модели: `HttpModel.check()` → True (эндпоинт живой,
  `healthz` 200), но `complete()` → `ModelError: модель не ответила: HTTPError` (401 на `/models`).
  Поэтому реальный пилот честно отказался (`pilot: честный отказ … ModelError`, RC=2), а не
  получил выдуманные числа. Сравнение в отчёте получено на `ScriptedExecutor` и помечено
  `source=scripted`.
- Полный `pytest backend/tests -q` в этом урезанном воркдере не проходит: 19 файлов падают на
  collection из-за отсутствующих `deploy/dev-swarm/*.py`, `deploy/starter/finder-starter.json`,
  `deploy/supervisor.py` (их нет и в base-коммите). Остальные 7929 тестов собираются; прогон
  верхнего уровня `backend/tests/test_*.py` зелёный.
