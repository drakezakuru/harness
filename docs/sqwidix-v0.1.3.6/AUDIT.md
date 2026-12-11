# Аудит 0.1.3.6 — SWE-agent и mini-swe-agent

**Слот:** `0.1.3.6` серии харнесс-исследований. **База:** `2f3ccc2` (v0.1.3-work).
**Дата разбора:** 11.12.2026. **Режим:** только чтение клонов; код, CLI и скрипты харнессов не исполнялись,
ничего не устанавливалось, живых прогонов моделей нет. Все цифры — машинные (`git rev-parse`, `wc -l`,
`find | wc -l`) либо прямые цитаты из файлов репозитория/официальной документации с указанием пути.

| Харнесс | Репозиторий | Лицензия | Commit SHA клона | Дата коммита | Размер кода (машинно) |
|---|---|---|---|---|---|
| SWE-agent | `https://github.com/SWE-agent/SWE-agent` | MIT | `3ea751c087f32b16e039a2233dd6eefecef325d5` | 2026-07-16 | `sweagent/` — 11 433 строки, 60 `.py`; тесты 2 323 строки / 31 файл; `tools/` (ACI-бандлы) 4 277 строк / 78 файлов; `config/` 24 yaml |
| mini-swe-agent | `https://github.com/SWE-agent/mini-swe-agent` | MIT | `04d809ceab9df28f9adaed044884180159172930` | 2026-09-03 | `src/` — 5 349 строк, 59 `.py`; тесты 9 636 строк; ядро `agents/default.py` — **190 строк** |

Клоны: `/home/deck/.cache/harness-research-2026-12/swe-agent` и
`/home/deck/.cache/harness-research-2026-12/mini-swe-agent` (сравнительные материалы — в `shots/`).

Ключевой внешний факт: официальная документация SWE-agent (`https://swe-agent.com/latest/`, WebFetch
11.12.2026) прямо говорит, что SWE-agent **«has been superseded by mini-swe-agent»** и находится
**«in maintenance-only mode»**. То есть промышленный конвейер «issue → патч» уступил место
минимальному циклу в собственной линейке авторов — это центральный аргумент слота.

---

## 1. SWE-agent

### 1.1 Паспорт

- Язык: Python ≥ 3.11. Зависимости: `litellm`, `swe-rex`, `datasets`, `GitPython`, `ghapi`, `flask`,
  `textual`, `pydantic`, `unidiff` (`pyproject.toml`). Исполнение команд вынесено в отдельный
  Rust-раннер **SWE-ReX**; `sweagent/environment/swe_env.py` (276 строк) — «thin wrapper» вокруг него
  (`docs/background/architecture.md`).
- Идея: **ACI (Agent-Computer Interface)** — не «дать модели терминал», а спроектировать набор
  инструментов и формат взаимодействия под задачу. Статья: arXiv 2405.15793.

### 1.2 Интерфейс (CLI, вывод, что видит пользователь)

`docs/usage/cli.md` и `sweagent/run/run.py`:

- `sweagent run` — одна задача (текст, файл, GitHub issue);
- `sweagent run-batch` — пакет задач, в т.ч. SWE-bench (lite / verified / full / multimodal / multilingual / smith);
- `sweagent run-replay` — повтор действий траектории в окружении;
- `sweagent inspect` / `sweagent inspector` — просмотр траекторий: терминальный пейджер и web-вьюер
  (`sweagent/inspector/server.py` 354 строки на stdlib `http.server`, `inspector_cli.py` 493 строки);
- `sweagent quick-stats`, `merge-preds`, `traj-to-demo`, `remove-unfinished`, `compare-runs`, `run-api`, `shell`.
  Оговорка: `run-api` в `run.py` импортирует `sweagent.api.server`, но пакета `sweagent/api/` в этом SHA нет
  (в дереве только `agent/`, `environment/`, `inspector/`, `run/`, `tools/`, `utils/`); Flask указан в
  зависимостях, но в `sweagent/` не используется — команда в этом клоне нерабочая.

Вывод: rich-логи в консоль (шаг, THOUGHT/ACTION, observation), на диск — каталог эксперимента:
`<instance_id>.traj` (JSON), `config.yaml` (точный конфиг прогона, можно повторить командой
`sweagent run --config config.yaml`), `*.log`. Прогресс пакета — progress bar, отчёт — `results.json`
после `sb-cli` (`docs/usage/trajectories.md`, `sweagent/run/hooks/swe_bench_evaluate.py`).

### 1.3 Функциональность

- **Окружения:** Docker по умолчанию (`python:3.11`), удалённые деплойменты через SWE-ReX (modal/aws —
  `docs/background/architecture.md`); SWE-bench-образы тянутся по имени инстанса.
- **ACI-бандлы** (`tools/*/config.yaml`, `bin/`): `registry` (bash + переменные окружения и состояние),
  `edit_anthropic` (`str_replace_editor`: view / create / str_replace / insert / undo_edit),
  `review_on_submit_m` (submit + повторная проверка diff), `search` (find_file / search_dir / search_file),
  `filemap` (Python-файл без тел функций), `windowed` (open / goto / scroll_up / scroll_down / create),
  `windowed_edit_*`, `submit`, `diff_state`, `web_browser`, `image_tools`, `forfeit`.
- **Принципы ACI** (`docs/background/aci.md`, дословно): линтер при редактировании («do not let the edit
  command go through if the code isn't syntactically correct»), просмотрщик файла по 100 строк,
  поиск, который перечисляет только файлы с совпадениями, и сообщение
  «Your command ran successfully and did not produce any output.» для пустого вывода.
- **Конфигурация:** один yaml на эксперимент: `templates`, `tools.bundles`, `registry_variables`,
  `parse_function`, `history_processors`, `env_variables`; 24 готовых конфига, включая `sweagent_0_7`
  (конфиг статьи) и `benchmarks/`.
- **Хуки:** агентские (`agent/hooks/abstract.py` 139 строк), окружения (`environment/hooks/abstract.py`
  60), прогона (`run/hooks/abstract.py` 67): `open_pr` (244 строки — ветка, коммит, PR из issue),
  `swe_bench_evaluate` (122), `apply_patch` (110).
- **History processors (конденсеры):** 7 штук, 399 строк — `default`, `LastNObservations`,
  `TagToolCallObservations`, `ClosedWindowHistoryProcessor`, `CacheControlHistoryProcessor`, `RemoveRegex`,
  `ImageParsingHistoryProcessor`.
- **Парсеры действий:** 11 классов в `tools/parsing.py` (621 строка): thought_action, XML, function_calling,
  JSON, bash code block, single bash block, action_only, identity, edit_format и др.
- **Повторы попыток:** `RetryAgent` + `ScoreRetryLoop` / `ChooserRetryLoop` с отдельной моделью-ревьюером
  (`agent/reviewer.py` 664 строки): N попыток на инстанс, оценка каждой сабмишена (n_sample=5, среднее,
  штраф за не-submitted), выбор лучшей. Это не субагент-исполнитель, а «судья» качества патча.

### 1.4 Протокол действия (цикл, action space, финал, лимиты)

Цикл (`sweagent/agent/agents.py`):

```
setup(env, problem_statement)          # системный промпт, демонстрации, установка tools, state
while not step.done:
    step = self.step()                 # forward_with_handling(self.messages)
    save_trajectory()                  # .traj перезаписывается каждый шаг
```

`step()` = `forward_with_handling` → `forward`: `model.query(history)` → `parse_actions` → `handle_action`:
проверка blocklist → `exit`-команда → `env.communicate(input=action, timeout=30)` → state-команда →
`handle_submission` (ищет `<<SWE_AGENT_SUBMISSION>>`, читает `/root/model.patch`).

Action space: **bash + специальные команды** (`view` / `create` / `str_replace` / `insert` / `undo_edit`,
`open` / `goto` / `scroll_up` / `scroll_down`, поиск, `submit`). Формат ответа задаёт парсер: по умолчанию
`function_calling` (ровно один tool call), альтернативно — thought + блок кода.

Финал: команда `submit` (пишет патч в `/root/model.patch`) либо `exit`; при ошибке — автосабмит
(`git add -A && git diff --cached > /root/model.patch`).

Лимиты (машинно, `agent/models.py`, `tools/tools.py`, `agent/agents.py`):

| Лимит | Значение по умолчанию | Где |
|---|---|---|
| `per_instance_cost_limit` | **3.0 USD** на инстанс | `GenericAPIModelConfig` |
| `total_cost_limit` | 0 (выкл.) | там же |
| `per_instance_call_limit` | 0 (выкл.) | там же |
| `max_input_tokens` / `max_output_tokens` | из `litellm.model_cost`, иначе None; превышение → `ContextWindowExceededError` | там же |
| `execution_timeout` | 30 с на команду | `ToolConfig` |
| `total_execution_timeout` | 1800 с на инстанс | `ToolConfig` |
| `max_consecutive_execution_timeouts` | 3 | `ToolConfig` |
| `max_requeries` | 3 на шаг | `DefaultAgentConfig` |
| `retry.retries` (API) | 20, пауза 10–120 с | `RetryConfig` |

**Лимита шагов у SWE-agent нет** — ограничивают деньги, время исполнения и число повторных запросов.

### 1.5 Конвейер issue → патч и оценка

1. Источник задачи: `TextProblemStatement`, `FileProblemStatement`, `GithubIssue` (тянет issue через
   `ghapi`), `SWEBenchMultimodalProblemStatement` (`agent/problem_statement.py`, 313 строк).
2. Окружение: Docker-образ инстанса; `SWEEnv` делает reset до `base_commit` (`git fetch/restore/reset/clean`,
   `environment/repo.py`), устанавливает tools, поднимает shell-сессию через SWE-ReX.
3. Прогон: цикл выше; патч = `git diff` из контейнера, сохраняется в `.traj` (`info.submission`).
4. Оценка: `run-batch --instances.type swe_bench` + `--evaluate=True` → `sb-cli submit <subset> <split>
   --predictions_path preds.json --run_id ... --output_dir ...`; отчёт `results.json`; при
   `continuous_submission_every` результаты отправляются ещё во время прогона
   (`run/hooks/swe_bench_evaluate.py`). Параллельность — `ThreadPoolExecutor` (`run/run_batch.py`, 442 строки).
5. Публикация: хук `open_pr` создаёт ветку `swe-agent-fix-#<issue>-<rand>`, коммит и PR (нужен GitHub-токен).

### 1.6 Обработка ошибок

`forward_with_handling` (agents.py 1062–1218) — таблица:

| Событие | Поведение |
|---|---|
| `FormatError` (нет/несколько tool calls, неверные аргументы) | requery с `format_error_template`; до 3 раз на шаг; затем `exit_format` + автосабмит |
| `_BlockedActionError` (blocklist) | requery с `blocklist_error_template`; считается в те же 3 |
| `BashIncorrectSyntaxError` | requery с `shell_check_error_template` |
| `_RetryWithOutput` / `_RetryWithoutOutput` | повтор запроса с/без вывода (служебные токены в observation) |
| `CommandTimeoutError` | прервать сессию; 3 подряд → `exit_command_timeout` + автосабмит |
| `ContextWindowExceededError` | `exit_context` + автосабмит (компакции нет) |
| `CostLimitExceededError` | `exit_cost` + автосабмит; `TotalCostLimitExceededError` — проброс наверх |
| `RetryError` / `SwerexException` / `RuntimeError` / прочее | `exit_api` / `exit_environment_error` / `exit_error` + автосабмит |
| `_ExitForfeit` | `exit_forfeit` |
| `exit`-команда | `exit_command`, без сабмита |
| runtime мёртв | взять `diff` из последнего шага траектории (`attempt_autosubmission_after_error`) |

Guardrails: blocklist команд (`vim`, `vi`, `emacs`, `nano`, `nohup`, `gdb`, `less`, `tail -f`,
`python -m venv`, `make`), standalone (`python`, `python3`, `bash`, `sh`, `su`, …), `block_unless_regex`
для `radare2`/`r2`; фильтрация вывода — шаблоном наблюдения; multiline-команды оборачиваются heredoc
(`guard_multiline_input`).

---

## 2. mini-swe-agent

### 2.1 Паспорт и измерение «эталона достаточности»

- Язык: Python; зависимости — `litellm`/`jinja2`/`pydantic`/`typer`/`rich`/`tenacity` (без своего раннера).
- **Ядро (машинно, `wc -l`):** `agents/default.py` — **190 строк**; `environments/local.py` — 92;
  `models/litellm_model.py` — 164; `run/mini.py` — 109; `run/hello_world.py` — 42. Весь `src/` — 5 349 строк /
  59 файлов (остальное — адаптеры моделей и окружений, batch, inspector).
- Заявленный результат: **>74% SWE-bench verified** (README и `docs/index.md`), «Gemini 3 Pro reaches 74%
  on SWE-bench verified with mini-swe-agent!»; историческая запись «65% on SWE-bench verified in 100 lines
  of python» (24 июля). Формулировка «100 строк» — заявление проекта; на этом SHA файл ядра 190 строк.

### 2.2 Интерфейс

- `mini` — CLI: `-m/--model`, `-t/--task`, `-y/--yolo`, `-l/--cost-limit`, `-c/--config` (можно несколько,
  рекурсивно мержатся), `-o/--output`, `--agent-class`, `--environment-class`, `--exit-immediately`.
- Вывод: rich-консоль, перед каждым ответом модели — `mini-swe-agent (step N, $cost)`, затем
  `role: content`; траектория сохраняется в JSON (по умолчанию `last_mini_run.traj.json`).
- Интерактивный режим (`agents/interactive.py`, 209 строк): `human` / `confirm` / `yolo`, whitelist
  regexp-ов, подтверждение выхода, повышение лимитов вводом с клавиатуры, Ctrl-C с комментарием.
- Просмотр траекторий — отдельная утилита `mini-extra inspector` (`run/utilities/inspector.py`, 316 строк).

### 2.3 Функциональность

- **Одно окружение по умолчанию — bash.** `LocalEnvironment.execute` = `subprocess.Popen(shell=True,
  start_new_session=True)` + `communicate(timeout=30)`, при таймауте `killpg(SIGKILL)`. Никакой
  stateful shell-сессии: каждый шаг независим (обоснование — `docs/faq.md#why-no-shell-session`).
- **Один системный промпт + один instance-промпт** в yaml (`config/default.yaml` 170 строк): «exactly ONE
  bash code block», THOUGHT + команда, рекомендуемый workflow, примеры sed/heredoc, правило
  «directory or environment variable changes are not persistent».
- **Окружения-адаптеры:** local, docker, singularity, bubblewrap, contree, swerex_docker, swerex_modal
  (файлы `environments/*.py`).
- **Модели:** litellm, openrouter, portkey, requesty, «textbased» варианты; tool-call и текстовый разбор;
  retry через tenacity (10 попыток, 4–60 с).
- **Batch:** `run/benchmarks/swebench.py` (275 строк) — datasets, `ThreadPoolExecutor`, `preds.json`
  (`model_patch` на инстанс), траектория на инстанс, subsets full/verified/lite/multimodal/multilingual/
  smith/rebench. `programbench.py` — второй бенчмарк.
- **Чего в ядре НЕТ:** схем инструментов (кроме одного bash-tool для tool-call моделей), approvals
  (только опциональный InteractiveAgent), политики sandbox/прав (sandbox — это выбор environment-класса),
  памяти между запусками, субагентов, компакции контекста, распределённого планировщика, TUI,
  денежной аналитики сверх `cost`.

### 2.4 Протокол действия

`agents/default.py`, `run()` (96–124):

```
messages = [system, user(instance_template)]
while True:
    try: step(); n_consecutive_format_errors = 0
    except FormatError: cost += billed; n_consecutive_format_errors += 1
        if 0 < max_consecutive_format_errors <= n: append exit(RepeatedFormatError)
        else: append error messages
    except InterruptAgentFlow: append messages
    finally: save(output_path)
    if last.role == "exit": break
```

`step()` = `query()` + `execute_actions()`. `query()` **до вызова** проверяет `step_limit`,
`cost_limit`, `wall_time_limit_seconds` и кидает `LimitsExceeded`/`TimeExceeded`; затем `n_calls += 1`,
`model.query`, `cost += message.extra.cost`. `execute_actions()` исполняет **все** действия из ответа
(в batch-конфиге разрешено несколько bash-вызовов) и добавляет наблюдения.

Финал: команда `echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT` — environment видит её первой строкой вывода
с rc=0 и кидает `Submitted`, остаток вывода становится `submission` (`environments/local.py` 45–56).

Лимиты: `step_limit` (0 = без лимита), `cost_limit` = **3.0 USD**, `wall_time_limit_seconds` (0 = без
лимита), `max_consecutive_format_errors` = **3**, `timeout` команды = 30 с.

### 2.5 Конвейер issue → патч и оценка

1. `swebench.py`: `datasets.load_dataset` по имени сабсета → фильтр/слайс/shuffle → на инстанс
   Docker-образ `docker.io/swebench/sweb.eval.x86_64.<id>:latest`.
2. `process_instance`: `agent.run(problem_statement)`; при исключении — `exit_status = type(e).__name__`.
3. Результат: `<instance_id>.traj.json` + `preds.json` c `model_patch` (модель сама делает `git diff`
   и печатает патч — см. `config/benchmarks/swebench.yaml`, раздел Submission).
4. Оценка — внешняя, SWE-bench harness (в репозитории mini оценки нет; в SWE-agent — `sb-cli`).

### 2.6 Обработка ошибок

| Событие | Поведение |
|---|---|
| Нет действия / не тот формат | `FormatError`; счётчик подряд; после 3 → exit `RepeatedFormatError`; иначе — сообщение об ошибке в историю и продолжение |
| `finish_reason=length`/`tool_calls` | отдельный текст format_error: «reached the output token limit… respond more concisely» |
| Лимит шагов/денег | `LimitsExceeded` до вызова модели, exit-сообщение |
| Лимит wall-clock | `TimeExceeded` до вызова |
| Контекст переполнен | `ContextWindowExceededError` в `abort_exceptions` → прогон падает (компакции нет) |
| Ошибка API | tenacity: до 10 попыток, экспоненциальная пауза 4–60 с |
| Таймаут команды | `killpg`, observation с `exception_info`, шаг продолжается |
| Необработанное исключение | `handle_uncaught_exception` пишет exit-сообщение и пробрасывает исключение |
| Нет цены вызова | `cost_tracking=default` → `RuntimeError` (явный отказ, не тихий ноль) |

---

## 3. Сравнение с нами (главный фокус слота)

### 3.1 Протокол: одно JSON-действие против bash-цикла

| | У нас | SWE-agent | mini-swe-agent |
|---|---|---|---|
| Формат ответа | ровно один JSON-объект `{action, params}` | tool call / thought+код (11 парсеров) | один bash-блок (или tool call) |
| Action space | 20 действий (`actions.py`), **shell нет** (T-32) | bash + ACI-команды (edit/scroll/search/submit) | только bash |
| Неизвестное действие | ошибка протокола, счётчик, коррекция | format error → requery (3) | format error → сообщение (3 подряд) |
| Финал | `finish` (summary/report/limitations/partial) | `submit` / `exit` / автосабмит | магическая команда `echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT` |
| Стоимость шага | один вызов модели + одно действие | один вызов + одно действие (возможны requery) | один вызов + список действий |

Наш протокол строже и предсказуемее: схема валидируется до исполнения (`actions.validate`: required /
optional / лишние параметры / `mcp_call.arguments` / `spawn.limits`), каждое действие проходит права роли
и JEV. Их цикл дешевле в реализации, но разбор ответа — эвристика (regex/блоки/tool calls), а «действие»
может быть произвольной bash-командой.

### 3.2 K2 и счётчик ошибок протокола

- У нас: `MAX_PROTOCOL_ERRORS = 5` (`loop.py:70`), ошибка протокола **засчитывается шагом** и попадает в
  `session.jsonl` (`kind=protocol_error`, `code`, `finish_reason`), после 5 подряд — остановка с отчётом и
  уведомлением. K2 — **≤ 2 ошибки протокола на канонический прогон** (`docs/sqwidix-v0.1.3/PLAN.md`).
- У них: отдельного счётчика ошибок протокола **нет**. mini считает только `n_consecutive_format_errors`
  (порог 3, сбрасывается на чистом шаге) и не измеряет их как KPI. SWE-agent считает `n_format_fails`
  внутри шага (3 requery), а после — `exit_format` с автосабмитом; ошибки видны в `.traj`, но метрики
  «сколько ошибок на прогон» нет.
- Следствие: K2 — более строгий гейт, чем их практика. Их ответ на «мусор вместо действия» — дешёвый
  повтор с текстом ошибки, а не остановка. Наш ответ — адресная коррекция по классу
  (`classify_reply`: native_call / control_chars / flat_action) и жёсткий стоп после 5.
- Факты по нашим прогонам (`docs/sqwidix-v0.1.3/BENCHMARK-RESULTS.md`): K1 достигнут — **6/6 финишей**
  в попытке 7 (SHA `21480ae`, `seconds=240`, `steps=8`, 0 повторов); K3 — 5–7 шагов; K2 в попытке 7 —
  3/3/1/2/1/3 (гейт открыт), лучший результат — попытка 5 (все ≤ 2). То есть наш «строгий» протокол
  уже финиширует 6/6, но цена — 1–3 ошибки на прогон; у mini/SWE-agent такие ошибки не считаются вовсе.

### 3.3 Конвейер: CAN-корпус против issue → патч → SWE-bench

| | Наш CAN | Их SWE-bench |
|---|---|---|
| Вход | 3 канонических сценария (`checks/corpus/can-corpus.json`) | датасет issue + Docker-образ инстанса |
| Что делает агент | создаёт артефакт (SVG/HTML) в рабочей папке | правит репозиторий, печатает `git diff` |
| Проверка | браузерная метрика (`checks/corpus.py`: Playwright, `check_svg/ogre/clock`, скриншоты) | внешний SWE-bench harness: тесты репозитория |
| Метрики | `stop_reason`, `protocol_errors`, `steps`, токены, `artifact_passed/reason`, `unknown_usage_calls` | resolve rate (доля пройденных тестов) |
| Оркестрация | `run_corpus.sh` + health gate + один санкционированный повтор + `summary` | `run-batch`/`swebench.py` + `sb-cli`/внешний harness |

Это разные конвейеры: наш измеряет **поведение продукта на своих сценариях** (финиш, шаги, ошибки
протокола, артефакт), их — **качество патча на чужом датасете**. Они дополняют друг друга: у нас нет
внешней сравнимой метрики, у них нет метрик протокола и браузерной проверки артефакта.

### 3.4 Бюджеты: seconds/steps против step_limit/cost/time

| | У нас | SWE-agent | mini |
|---|---|---|---|
| Шаги | `limits.steps` (по умолчанию off) | **нет** | `step_limit` (0 = off) |
| Время | `limits.seconds` / `minutes` (wall-clock окно, отказ до вызова) | `execution_timeout` 30 с + `total_execution_timeout` 1800 с | `wall_time_limit_seconds` + timeout команды 30 с |
| Деньги | `usd` / `hard_usd` — справочные/жёсткий потолок, по умолчанию off | `per_instance_cost_limit` **3.0 USD** — основной лимит | `cost_limit` **3.0 USD** |
| Токены | `limits.tokens` есть в коде, по умолчанию off; **A20: лимитов по токенам не вводим** | `max_input_tokens` / `max_output_tokens` → `ContextWindowExceededError` | нет отдельного лимита, но `finish_reason=length` обрабатывается как ошибка формата |
| Циклы review→fix | `limits.cycles` (отказ до вызова) | `max_attempts` + `cost_limit` у retry loop | нет |

Соответствие A20: у нас бюджеты — **время и шаги** (плюс циклы), деньги справочные; токеновых капов в
промптах и проверках нет. У них деньги — главный лимит, а токеновые капы (context/output) — штатная
часть модели. Это осознанно другое решение, не «мы забыли»: A20 фиксирует запрет.

### 3.5 Размеры плоскостей (машинно, `wc -l`)

| Блок | Строк | Файлов |
|---|---:|---:|
| `harness/src` всего | **40 741** | 128 |
| — ядро цикла (`loop.py` + `actions.py` + `limits.py`) | 1 993 | 3 |
| — минимум без продукта (`loop+actions+limits+model+port+execution_base+session+compaction`) | 3 865 | 8 |
| — цикл-протокол/состояния (`cycle*`) | 1 766 | 5 |
| — модель/клиент | 1 620 | 5 |
| — исполнение/порт/инструменты | 2 130 | 8 |
| — CLI/парсер/поверхности | 2 752 | 4 |
| — TUI | 1 638 | 4 |
| — распределённый планировщик | 3 402 | 15 |
| — sidecar/транспорт/клиенты | 6 003 | 7 |
| — desktop | 842 | 3 |
| — skills | 1 367 | 4 |
| — память | 565 | 3 |
| — self-dev/self-install/review | 2 409 | 7 |
| — хранилище/журналы | 2 899 | 7 |
| — серверный рантайм | 1 395 | 5 |
| — сеть/гейты (JEV, verification, checks, hooks, findings, stages…) | 3 072 | 15 |
| — MCP | 481 | 2 |
| — прочее (config, session, patch, code_search, subagent_registry…) | 6 178 | 27 |
| `harness/tests` | 33 740 | 186 |
| `checks/` (Python) | 1 213 | — |
| `checks/run_*.sh` (shell-раннеры) | 433 | 3 |
| `docs/harness` | 3 679 | — |
| **mini-swe-agent ядро** | **190** | 1 |
| mini-swe-agent `src/` | 5 349 | 59 |
| **SWE-agent `sweagent/`** | **11 433** | 60 |

Соотношение: наше `src` — **×214** к ядру mini (190) и **×3.6** ко всему SWE-agent. Даже «минимум без
продукта» (3 865) — ×20 к ядру mini. Это и есть количественная база «аудита лишнего»: минимализм
доказанно работает на SWE-bench, но наша масса — это продуктовые плоскости (sidecar, distributed,
desktop, skills, память, self-dev), а не сам цикл.

---

## 4. Аудит лишнего

Вердикты: **доказанно нужно** — без этого не идёт ни один прогон, и у них есть прямой аналог;
**избыточно по их меркам** — они решают ту же задачу заметно меньшим кодом или вообще без этого;
**нужно только нам** — аналога нет, это наша продуктовая плоскость (обоснование обязательно).

| # | Подсистема (`harness/src/harness/…`) | Строк | Вердикт | Обоснование / источник |
|---|---|---:|---|---|
| 1 | `loop.py`, `actions.py`, `limits.py` — ядро цикла | 1 993 | **доказанно нужно** | mini делает то же ядро в 190 строках (`agents/default.py`); SWE-agent — 1 294 (`agent/agents.py`). Наши +1 700 строк — это JSON-протокол, роли, JEV-крюк, heartbeat, handoff, steers, дети, чекпоинты, resume |
| 2 | `cycle.py`, `cycle_protocol.py`, `cycle_cli.py`, `cycle_export.py`, `_cycle_entry.py` — контракт sidecar-цикла | 1 766 | **нужно только нам** | 33 события, 10 команд, 14 состояний, 14 причин остановки (`cycle_protocol.py`). Ни у mini, ни у SWE-agent внешнего протокола управления нет; в issue→патч не участвует. Это плоскость desktop/panel |
| 3 | `model.py`, `client_session.py`, `server_model.py`, `live_provider.py`, `model_orchestrator.py` | 1 620 | **доказанно нужно**; fallback/mini — только нам | mini: 164 строки litellm-модели; SWE-agent: 903. У нас дороже из-за резервной модели, стриминга, серверного учёта и `usage_uncertain` |
| 4 | `execution_base.py`, `execution_policy.py`, `port.py`, `tools.py`, `tool_registry.py`, `tool_passport.py`, `commands.py`, `safety.py` | 2 130 | **доказанно нужно**; поверхность действий — наша | SWE-agent tools+parsing+commands = 1 274 строки; mini = 92. У нас 20 действий вместо 1 bash — это замена shell (T-32), а не лишнее; но 20 действий — верхняя граница, которую можно резать |
| 5 | `compaction.py`, `anti_lazy.py`, `validation_policy.py` | 186 | компакция — **доказанно нужно**; anti_lazy — только нам | mini компакции не имеет и падает на `ContextWindowExceededError`; SWE-agent имеет 7 процессоров (399 строк) и всё равно выходит `exit_context`. Наши 84 строки + emergency keep-5 дешевле и не теряют прогон |
| 6 | `cli.py`, `cli_parser.py`, `surfaces.py`, `ui_cards.py` | 2 752 | **доказанно нужно** | mini: `run/mini.py` 109 + interactive 209; SWE-agent: `run/` 3 759 + `inspector/` 523. Наш CLI (2 752) сопоставим с их CLI-слоем; разница — наши продуктовые команды (init/status/review/cancel/sessions/cycle/doctor/sync/parity/server) |
| 7 | `tui/` (chat_repl, chat_progress, chat_sessions) | 1 638 | **нужно только нам** | У mini TUI нет (rich-консоль), у SWE-agent — inspector для траекторий. Наш TUI — primary-поверхность по контракту `surfaces.py`; для issue→патч не нужен |
| 8 | `distributed/` (leases, registry, placer, admission, orchestrator, store…) | 3 402 | **избыточно по их меркам** | SWE-agent гоняет SWE-bench `ThreadPoolExecutor`-ом (442 строки `run_batch.py`); mini — 275 строк `swebench.py`. Ни leases, ни registry, ни placer, ни admission у них нет. Для «issue → патч» это не требуется; нужно только для многоузлового роя |
| 9 | `sidecar.py`, `sync_transport.py`, `sync_preview.py`, `parity_client.py`, `owner_client.py`, `upload_client.py`, `worker_adapter.py` | 6 003 | **нужно только нам** (самый большой блок) | Прямого аналога нет ни у кого: это транспорт desktop↔sidecar↔owner. `run-api` у SWE-agent объявлен, но модуль `sweagent/api` в SHA отсутствует; inspector — это просмотр траекторий, не управление. В минимальном профиле не участвует, но и не «лишнее» — это наш продукт |
| 10 | `desktop_workspace.py`, `desktop_contract.py`, `desktop_resources.py` | 842 | **нужно только нам** | Desktop-плоскость (workspace/contract/resources); аналога нет |
| 11 | `skills*.py` (kb, marketplace, progressive) | 1 367 | **нужно только нам**; marketplace — избыточно | У SWE-agent есть demonstrations и tool bundles, но не skills-каталог; у mini нет ничего. `skills_marketplace.py` (308) — продуктовая витрина без подтверждения спросом |
| 12 | `memory.py`, `memory_runtime.py`, `project_memory.py` | 565 | **нужно только нам** | Память между запусками — наше решение (`docs/harness/persistent-memory.md`); у обоих харнессов история линейная и умирает с прогоном |
| 13 | `self_dev.py`, `self_install*.py`, `self_review.py`, `review.py`, `reviewer.py`, `review_cli.py` | 2 409 | **нужно только нам**; review — частично аналог | SWE-agent `reviewer.py` (664) — LLM-судья сабмишенов с retry loop; наш `review.py`/`self_review.py` ближе к ревью результата, `self_dev`/`self_install` аналогов не имеют |
| 14 | `sqlite_store.py`, `atomic_write.py`, `write_journal.py`, `snapshot.py`, `rollback.py`, `rewind.py`, `handoff.py` | 2 899 | durability — **доказанно нужно**; sqlite/rollback/rewind — только нам | mini пишет JSON-траекторию каждый шаг; SWE-agent — `.traj` + config + логи. Наши `atomic_write`/`write_journal`/`handoff` — та же гарантия; `sqlite_store` (809), `rollback` (323), `rewind` (166) — для panel/desktop |
| 15 | `server_runtime.py`, `server_children.py`, `server_tools.py`, `offline_worker.py`, `persistent_worker.py` | 1 395 | **нужно только нам** | Серверный режим; у SWE-agent объявленный `run-api` без модуля в дереве, у mini — ничего |
| 16 | `jev.py`, `verification.py`, `check_catalog.py`, `check_presets.py`, `hooks.py`, `findings.py`, `intake.py`, `project_intake.py`, `stages.py`, `stop.py`, `steer.py`, `steer_store.py`, `questions.py`, `arbiter.py` | 3 072 | JEV/verification/hooks — **нужно только нам** (hooks — доказанно); arbiter/stages — только нам | Их аналог guardrails — blocklist на ~40 строк (`tools/tools.py`); hooks — 139+67+60 строк у SWE-agent. JEV (дешёвый классификатор + fail-closed), verification, arbiter (91), stages — наших рук дело |
| 17 | `mcp.py`, `mcp_stdio.py` | 481 | **нужно только нам** | MCP-клиент; аналога нет |
| 18 | прочее: `config.py`, `session.py`, `patch.py`, `code_search.py`, `subagent_registry.py`, `swarm_monitor.py`, `soul.py`, `ideas.py`, `notify.py`, `observability.py`, `project.py`, `role_router.py`, `secret_paths.py`, `breakage_report.py`, `children.py`, … | 6 178 | смешанно: config/session/patch/notify — **доказанно нужно**; code_search/subagent_registry/swarm_monitor/soul/ideas — **нужно только нам** | `config.py` 414 и `session.py` 174 — замена их yaml/pydantic-конфига и `.traj`; `patch.py` 389 — аналог `str_replace_editor` + checkpoints; `code_search` 483, `subagent_registry` 551, `swarm_monitor` 277 — продуктовые надстройки |

**Итог аудита лишнего.** Доказанно нужны: ядро, модель, порт/исполнение, компакция, CLI, durability,
hooks. Избыточно по их меркам: `distributed/` (3 402), `skills_marketplace` (308), и — с оговоркой —
`tui/` (1 638) и `sidecar/транспорт` (6 003) для сценария «issue → патч», но они нужны продукту.
Остальное — «нужно только нам» с обоснованием продуктовой плоскости. Главный вывод: **сам цикл у нас
не лишний, лишняя масса — вокруг него**; минимальный исполнимый профиль (3 865 строк) всё ещё в 20 раз
больше ядра mini, и это следующий предмет сокращения, а не текущий дефект.

---

## 5. У нас лучше

1. **Протокол проверяем машинно.** `actions.validate` отвергает неизвестное действие, отсутствующие и
   лишние параметры, неверные типы (`actions.py:75-98`); каждое действие отображается на метод порта или
   обработчик цикла, и это закреплено parity-тестом (T-15/T-38, `КОНТРАКТ-ПОВЕДЕНИЯ.md` §11). У них
   «действие» — свободный bash или tool call; проверка сводится к regex/blocklist.
2. **Метрики протокола как гейт.** K1/K2/K3 + `protocol_errors` в `result.json` + `summary` из
   `result.json` (13 полей, ручная правка запрещена). У mini/SWE-agent метрики ошибок протокола нет —
   есть только resolve rate. Наш K2 строже их практики (см. 3.2).
3. **Остановка вместо обхода.** 5 ошибок протокола → стоп с отчётом, чекпоинтом, handoff и уведомлением;
   «Харнесс не ищет обходные пути сам» (`КОНТРАКТ-ПОВЕДЕНИЯ.md` §7). У них ошибка — повод повторить
   запрос, у SWE-agent — ещё и автосабмит «что получилось».
4. **Компакция вместо падения.** `compact_messages` + `emergency_compact` (84 строки) сохраняют прогон
   при переполнении; mini падает на `ContextWindowExceededError`, SWE-agent выходит `exit_context`
   с автосабмитом. У нас контекст — управляемый ресурс, у них — причина остановки.
5. **Честный учёт неизвестного расхода.** `usage_uncertain` / `unknown_usage_calls` / `note_unknown()`;
   при неизвестной цене деньги не превращаются в ноль. mini при неизвестной цене кидает `RuntimeError`,
   SWE-agent полагается на `litellm`-калькулятор.
6. **Безопасность без shell.** У нас нет `shell` (T-32), запись ограничена рабочей папкой, опасные
   действия идут через JEV с fail-closed, approvals — часть протокола (`permission.request/resolved`).
   У них sandbox — это контейнер, а внутри — свободный bash; guardrail — blocklist из 10–13 строк.
7. **Явный контракт поверхностей.** `surfaces.py` фиксирует cli/tui как primary, web как optional,
   panel как internal, и это проверяется тестом и CLI (`harness surfaces`). У них поверхности
   сложились исторически (CLI + inspector + run-api) без такого контракта.
8. **Долговечность и наблюдаемость.** `session.jsonl` + `jev.log` + `checkpoint.json` + `handoff.json` +
   heartbeat; resume с prior-бюджетом (`_budget_prior`), отказ от resume завершённой сессии. У mini —
   один JSON на прогон, у SWE-agent — `.traj` + логи; resume как штатной процедуры нет.

---

## 6. Ограничения разбора

- Код харнессов не исполнялся: выводы о поведении — по коду и официальной документации, не по прогонам.
- Цифры SWE-bench у SWE-agent/mini — заявления их документации (README/docs), не наши измерения.
- Сравнение размеров — по `wc -l` на указанных SHA; строки не равны сложности, но дают порядок.
- Наши KPI — из `docs/sqwidix-v0.1.3/BENCHMARK-RESULTS.md` (попытки 1–7, SHA `21480ae` для K1 6/6).
