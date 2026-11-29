## 0. Вердикт

v2 не потерял L11/L14 полностью, но сжал их до лозунгов. Из 8 S-пунктов L11 ни один не закрыт полностью: 3 присутствуют частично (финал, живой USD, traceback), 1 искажён (breakage: нет `delivered=false`), 4 отсутствуют (tolerant journal, ветки `format_step_line`, retry/doctor, offline-заглушки). P2-3 не содержит файлов, формата вывода и тестов; строка 15 в §8 проверяет только «упавший запуск печатает причину».

Экономика: P0-3 и P1-2 называют правильные симптомы, но два главных предохранителя адресованы не тому слою. `budget_limit` в `roy_job_specs` не управляет контроллером автопилота, а дневной лимит читает `usage_settlements`, куда автопилот не пишет. Плюс zero-cost trap в `apply_pricing`: `cost_usd=0` считается известной ценой, поэтому заливка цен и лимит $5 не сработают на живых логах. Без этих трёх правок P0-3 не остановит серию 108 запусков и не покажет $881.

Числа: локально подтверждены 6 199 dispatch / 365 attempts / 12 385 history, 5 886 exit=1 и 5 895 evidence=unknown (снимок 06:56 UTC; +3 запуска дают 5 889), 22 пакета по 107–108 запусков 25.11, 19/37 не полностью DONE. Серверные `$247.12`, `77.4%`, `~$1 128`, `$881`, `$214.43`, `29/37`, `9 907`, `12 058`, `1 000 000` локально не проверяемы; арифметика сходится, но v2 смешал снимки L14 и L15 без дат.

Режим read-only соблюдён: файлы проекта не менялись, записан только обязательный рабочий отчёт агента.

## 1. Потерянные находки

| # | Источник | Находка | Куда в v2 | Статус |
|---|---|---|---|---|
| 1 | L11 §7 S, стр. 186 | Человеческий финал: `stop_reason`, `exit_code`, `limitations`, `--resume` в `run` и `chat` | P2-3: только `stop_reason` + exit code; `limitations` и `--resume` нет | Сжато |
| 2 | L11 §7 S, стр. 187 | `status`/`sessions list`: последний heartbeat, живой USD из `checkpoint.json`, честное «активна/мертва» по свежести | P2-3: «живой USD/шаг/heartbeat»; источник и freshness не названы | Сжато |
| 3 | L11 §7 S, стр. 188 | Подключить `notifier.send` к `BreakageReporter`; `delivered=false` при отсутствии канала; тест прод-сборки | P2-3: «доставка breakage»; ложный `delivered=true` не упомянут | Искажено |
| 4 | L11 §7 S, стр. 189 | Retry/backoff и журнал доставки в `notify.py`; `harness doctor --notify-test` | Нет | Потеряно |
| 5 | L11 §7 S, стр. 190 | Redacted `str(exc)`, traceback в `artifacts/crash-*.txt`, причина в handoff и `children.py` | P2-3: только «traceback в артефакт» | Сжато |
| 6 | L11 §7 S, стр. 191 | Ветки `progress_heartbeat` и `breakage_report` в `format_step_line` | Нет | Потеряно |
| 7 | L11 §7 S, стр. 192 | Толерантное чтение журнала: битую строку пропускать со счётчиком | Нет | Потеряно |
| 8 | L11 §7 S, стр. 193 | Явно помечать offline-заглушки: «метрики вымышлены», «пресет не исполняется», «steer не доставлен» | Нет | Потеряно |
| 9 | L11 §2, §4, §5 M | Обзор роя, алерты, сборка панели, цена узла/ребёнка в боте | Нет | Потеряно |
| 10 | L14 §7 S1/S2 | Точные 7 цен и алиас `own/ds41`; место, где цена реально читается | P0-3: одна фраза; списка ключей и места нет; механика алиаса неверна | Неверно |
| 11 | L14 §7 S5/S6 | Алерт на unknown-cost и дневной расход; `max_tokens`; запрет `input_usd_per_mtok=0` при `key_file` | Нет | Потеряно |
| 12 | L14 §7 S3/S4 | `budget_limit`, дневной лимит, `BUDGET_AUTOSTOP` | P0-3: слова есть, но `budget_limit` не управляет автопилотом, дневной лимит не видит ledger | Неверный адресат |
| 13 | L14 §7 M9/M11 | Токены/цена попытки в state контроллера; отчёт стоимости по пакету с покрытием | P1-2: только «покрытие» в приёмке; state контроллера не упомянут | Сжато |
| 14 | L14 §7 M13/L15-L18 | Prompt caching, tiering по ролям, недельная ведомость | Нет; P2-2 закрывает только компакцию | Потеряно |
| 15 | L14 §1.3, §3.1 | 29/37 пакетов без ledger; opus `$214.43` = 86.8% записанных денег | Нет | Потеряно |
| 16 | L14 §1.1, §8 | В `roy_usage_ledger` нет `cache_write`; премия за запись кэша не считается | Нет | Потеряно |
| 17 | L14 §8 | Локальный `Budget` при неизвестной цене даёт `$0.00`, а не «неизвестно» | Нет | Потеряно |
| 18 | Новое по коду | Zero-cost trap: `apply_pricing` не переоценивает `cost_usd=0`; `MAX_ATTEMPTS=2` объявлен и не используется | P0-3: кап упомянут, zero-cost нет | Частично |

## 2. Экономика: чего не хватает (с цифрами)

### 2.1. P0-3 не связывает бюджет с тем, кто тратит

37 пакетов автопилота — не `roy_job_specs`: контроллер запускает `opencode` напрямую (`/home/deck/Desktop/harness/controller/autopilot.py:320-360`), а `budget_limit` проверяется только в очереди roy (`/home/deck/Desktop/harness/code/backend/swarmdeck/roy_control/queue.py:545`). Поэтому «0 из 9 907» не остановит ни один из 6 199 dispatch. 29 из 37 пакетов вообще не оставили строки в ledger; их цена есть только в 269 МБ `opencode.jsonl` (`$50.77` по ds41).

Что добавить:

- в state контроллера поля `budget_usd` и `cost_usd` на пакет;
- проверку бюджета перед `Popen` в `launch()` и после терминального исхода в `reconcile()`;
- статус `budget_hold` с причиной и без автоматического повтора;
- `roy_job_specs.budget_limit` — отдельным пунктом для roy-задач, не как замену контроллерному бюджету.

Приёмка: пакет с `budget_usd=5` после исчерпания получает `budget_hold`, четвёртого запуска нет, в `state.json` виден `cost_usd > 0`.

### 2.2. Дневной лимит читает не тот журнал

`known_cost_in_scope` (`/home/deck/Desktop/harness/code/backend/swarmdeck/services/budget_guard.py:191-213`) суммирует только `usage_settlements`, соединённые с `budget_reservations`, и фильтрует `effective_cost_usd.is_not(None)`. Автопилот не создаёт ни резерв, ни settlement, поэтому дневной лимит видит `$7.06`, а ledger — `$247.12`/`$1 128.52`. Даже после заливки цен автопилот останется вне квоты.

Что добавить:

- `budget_guard.collect_inputs` читает `roy_usage_ledger` (`source='opencode'`) вместе с settlements;
- `known_cost_in_scope` возвращает `(total, unknown_calls)`, а не молча выкидывает NULL;
- решение `budget_unknown` при `unknown_calls > 0` в окне, а не только при превышении;
- алерт в `postman_messages` с источником `budget-guard`.

Приёмка: после одного платного вызова с `cost_usd=NULL` дневной страж даёт `budget_unknown` и не пропускает dispatch; после заполнения цены — `cost_usd > 0` и попадание в сумму.

### 2.3. Цены: 7 ключей, место и алиас

Точный список из L14: `own-qwen/hy4-flash` (записать явный 0), `nineaws/gpt-6.1-sol-thinking`, `nineaws/gpt-6.2-astra`, `nineaws/gpt-6.2-sol`, `own-qwen/qwen4-max`, `own/gemini/argon` и алиас `own/ds41`. Это 6 моделей + алиас = 7 ключей; формулировка v2 «7 моделей и алиас» читается как 8.

Место важно:

- node-клиент `roy_budget_client.py:122` читает только `load_price_overrides()` — реестр `/etc/swarmdeck/models.json` или `SWARMDECK_ROY_PRICES_FILE`, но не таблицу `roy_model_prices`;
- HTTP-маршрут `roy_control/routes.py:476-477` дополнительно подмешивает `price_overrides_from_db(session)`.

То есть запись только в `roy_model_prices` не починит node-путь. Нужно либо писать в реестр/файл на узле, либо научить `roy_budget_client` читать БД.

Алиас механически неверен: `_model_keys("own/ds41")` (`roy_budget.py:185-201`) даёт только `("own/ds41", "ds41")`; карты алиасов нет. Цена, заведённая на `deepseek-v4.1-flash-1017`, не найдётся. Нужны ключи `ds41` и `own/ds41` либо явный alias-map.

Приёмка: `resolve_price("own/ds41", overrides) is not None`; SQL по `own/ds41` даёт `cost_usd > 0` на новых строках.

### 2.4. Zero-cost trap: главная причина, почему цены не подействуют

`apply_pricing` (`/home/deck/Desktop/harness/code/backend/swarmdeck/services/roy_budget.py:244-265`) пропускает запись, если `cost_usd is not None`. `parse_line` (`roy_economy.py:303`) превращает `"cost":0` в `Decimal(0)`, а не в `None`. В 37 пакетах все логи писали `"cost":0`, поэтому ledger получает `$0.00` как «известную» цену, `unknown_calls=0`, а `evaluate_job_budget` считает пакет бесплатным. Лимит $5 не сработает.

Что добавить:

- в `apply_pricing` переоценивать `cost_usd == 0` при `tokens_in + tokens_out + cache_read > 0`;
- писать `cost_basis='estimated'`/`price_estimated=true` для переоценённых строк;
- отдельный SQL-критерий «zero-cost with tokens», иначе `<5% NULL` пройдёт, а `$881` останется невидимым.

Приёмка: `count(*) FILTER (WHERE cost_usd=0 AND tokens>0)=0` либо все такие строки имеют `cost_basis='estimated'`; пакет с `budget_usd=5` реально останавливается.

### 2.5. `task_metrics`: ложные нули, partial и NULL outcome

Код подтверждает три отдельные ошибки:

- `task_metrics.py:232-236`: при `calls==0` пишется `tokens=0`, `cost=0`, `cost_known=True`;
- `task_metrics.py:41`: `SUCCESS_OUTCOMES={"completed","partial"}`;
- `task_metrics.py:289-293`: `_solved_condition` дополнительно считает решённым `outcome IS NULL`.

Только убрать `partial` недостаточно: задачи с `outcome=NULL` останутся «решёнными». По L15: 12 058 терминальных задач, 1 649 с `attempt_final` usage (13.7%), 11 566 без step-событий (95.9%), 5 025 coder без шагов. Это и есть источник зелёного и неверного дашборда.

Тесты, которые придётся обновить: `backend/tests/integration/test_task_metrics_pg.py:162` ожидает `cost_usd=0, cost_known=True, usage_calls=0`; `:237` считает `partial` решённым. Без их правки P1-2 упадёт.

### 2.6. `known_cost_in_scope` и NULL

77.4% строк ledger — NULL-цена (`74 476/96 217`). Фильтр `effective_cost_usd.is_not(None)` выкидывает их из квоты; `coalesce(sum(...),0)` превращает результат в ноль. Это не только «недооценка»: квоту можно обойти, используя неоценённую модель. Нужен fail-closed на уровне решения, а не только суммы: `unknown_calls > 0` в окне → `budget_unknown` до dispatch.

### 2.7. `cache_write`

В `roy_usage_ledger` (`backend/alembic/versions/0069_roy_integration.py:129-145`) колонки `cache_write` нет; в `usage_settlements` она есть. Премия за запись кэша (обычно ×1.25) не считается нигде, а `CACHE_READ_FACTOR=0.1` учитывает только чтение. Нужна миграция 0100: `cache_write bigint`, парсинг `cache.write`, цена и backfill. Без этого даже «полные» цены занижают расход.

### 2.8. Локальный `Budget`

`harness/src/harness/model.py:49-52` при `usage_known=False` возвращает `0.0`; `config.py:30-31` задаёт `input_usd_per_mtok=0.0` и `output_usd_per_mtok=0.0`. Это ровно тот случай, когда «неизвестно» превращается в «бесплатно». Нужно:

- `cost_usd()` возвращает `None`/помечает `unknown`, а `Budget` вызывает `note_unknown()`;
- `ModelConfig` с непустым `key_file` и нулевой ценой — ошибка конфигурации;
- `max_tokens` в теле `HttpModel._complete` (сейчас тело только `model` + `messages`).

### 2.9. Кап попыток

В контроллере `MAX_ATTEMPTS = 2` объявлен (`controller/autopilot.py:31`) и нигде не используется. `recover_states` (`:701-705`) прямо пишет «Капов по числу попыток нет». 25.11 — 22 пакета по 107–108 запусков. Нужно:

- использовать `MAX_ATTEMPTS` или заменить его на настраиваемый `max_dispatches`;
- детектор прогресса: K попыток без `step_finish` → `hold_unknown`, а не новый `launch`;
- health-check фактического провайдера (`HARNESS_MODEL`/`opencode.json` baseURL), а не захардкоженного `127.0.0.1:12081`.

### 2.10. Алерты, покрытие и provenance

В `postman_messages` 0 сообщений от `budget-guard`; `budget_reservations` видит `$7.06`. Нужно:

- алерт при unknown-cost > 5% за сутки и при дневном расходе выше лимита;
- в отчёте по пакету показывать `cost_known_tasks`/`cost_unknown_tasks`, а не только средние;
- при backfill 12 058 задач писать `source_missing`/`price_estimated`, иначе оценённые цены неотличимы от фактических;
- отдельный backfill 37 пакетов/6 199 попыток из `opencode.jsonl` с покрытием 37/37.

### 2.11. Факты, которые надо вернуть в §1

- 29/37 пакетов без ledger; 8 в ledger, из них 6 417 строк с NULL-ценой.
- `$214.43` opus = 4 857 вызовов = 86.8% записанных денег; те же вызовы по ds41 — `$8.22`.
- 5 889 — это `reason` из grep логов, а 5 820 (93.9%) — запуски без шага модели; это разные счётчики, в одной строке v2 они сливаются.
- 22 пакета × 107–108 запусков 25.11 — локально подтверждено.
- 37 пакетов стоили `$50.77` по ds41, но этих денег нет в БД.

## 3. UX: минимальный S-блок (файлы, приёмка)

| # | Работа | Файл:строка | Критерий | Приёмка |
|---|---|---|---|---|
| U1 | Человеческий финал | `/home/deck/Desktop/harness/code/harness/src/harness/cli.py:669-671`; `tui/chat_repl.py:237-241` | Печатать `итог`, `причина: <stop_reason>`, `exit: <exit_code>`, `ограничения: <limitations>`, `продолжить: harness run --resume <session>` | Падающий запуск печатает `причина=model_error exit=1`; `--json` не меняется |
| U2 | Живой USD и честный статус | `harness/src/harness/project.py:196,202`; `tui/chat_repl.py:74` | USD и `step` из `checkpoint.json`; `active=false` и `phase=stale`, если `max(mtime(checkpoint), mtime(session.jsonl)) > 2×heartbeat` и отчёта нет | Во время run `harness status` показывает растущий USD и шаг; убитый процесс — «молчит N мин», не «активна» |
| U3 | Доставка breakage | `harness/src/harness/loop.py:775`; `breakage_report.py:203-205`; `server_runtime.py:370` | `BreakageReporter(notifier.send, ...)`; при `_publish is None` возвращать `False`, писать `delivered=false`; на серверном пути — реальный notifier/outbox | `NullNotifier` даёт `delivered=false`; fake notifier — ровно один `send`; retry 3 при `False` |
| U4 | Retry и doctor | `harness/src/harness/notify.py:32-41`; `tui/__init__.py` (doctor) | 3 попытки с backoff; запись `notify_delivery` в журнал; `harness doctor --notify-test` | 500, 500, 200 — 3 вызова, `ok=true`; 500×3 — `ok=false`; doctor печатает результат |
| U5 | Причина краша | `harness/src/harness/loop.py:589-590`; `children.py:119-120` | `str(exc)` + traceback через `session.save_artifact("crash", traceback)` (метод уже редактит секреты); путь в отчёт/breakage/handoff; у ребёнка — текст исключения | Принудительный `TypeError` даёт `artifacts/crash-*.txt`; `sessions show` показывает причину и путь; текст ребёнка не только `ValueError` |
| U6 | Ветки форматтера | `harness/src/harness/tui/__init__.py:59-84` | Обрабатывать `kind=="progress_heartbeat"` и `kind=="breakage_report"` до `action` | Heartbeat — читаемая строка, не сырой JSON; breakage — «поломка …», не `[JEV: ok]` |
| U7 | Толерантный журнал | `harness/src/harness/tui/chat_repl.py:37-49`; `project.py:180` | Построчный `try/except`, счётчик `skipped`; `read_session_records` общий для `status` и `sessions` | Битая строка не роняет `sessions list`/`status`; в конце «пропущено 1 строк» |
| U8 | Offline-заглушки | `harness/src/harness/tui/__init__.py:120-138,151-161` | `simulated: true`, `status: not_executed`, `delivered: false`, текст «метрики вымышлены» | `harness server status --offline` содержит предупреждение; пресет не `queued`; steer не «доставлен» |
| U9 | Полнота heartbeat | `harness/src/harness/progress_heartbeat.py:43-47`; `loop.py:311-315` | В запись добавить `usd`, `phase`, `model`, `attempt`, `delivered`; `why` — причина текущего шага, не всегда goal | `progress_heartbeat` содержит USD и фазу; сбой публикации виден счётчиком |

Принципиально: S-блок надо перенести из P2-3 в P1-5 до Release 1. Иначе первый релиз выкатывает ложь `delivered=true` и финал без причины, а P1-4 smoke этого не ловит.

## 4. Проверка чисел v2

| Число v2 | Вердикт | Доказательство |
|---|---|---|
| `$247.12` записано | Сервер, не проверено | L14 §1.1: 95 947 строк, `sum(cost_usd)=247.12`; локальной БД нет |
| `77.4% NULL (74 476/96 217)` | Сервер, не проверено; снимок отличается от L14 | `74 476/96 217=77.404%`; L14: `74 206/95 947=77.341%`; разница ровно +270 строк и +270 NULL — более поздний снимок L15 |
| `~$1 128` | Сервер, оценка; база цены не зафиксирована | L14: `1 128.52`; `247.12/0.226=1 093`, то есть это не линейная экстраполяция, а расчёт по прайсу/моделям |
| `$881` скрыто | Арифметически верно; сервер | `1 128.52-247.12=881.40` |
| `5 889` мёртвых из `6 199` | Подтверждено косвенно локально; точная цифра — grep логов | Локальный state 06:56 UTC: 6 196 reserved, 6 189 terminal, 5 886 exit=1, 5 895 unknown; в L14 10:45 UTC — 6 199 dispatch и 5 889 dead; разница ровно 3 запуска |
| `5 820 (93.9%)` без шага модели | Логи, локально не проверено | `5 820/6 199=93.886%`; 379 продуктивных = 6 199−5 820 |
| `29 из 37 без ledger` | В v2 отсутствует; сервер, не проверено | L14 §1.3: 8 пакетов в ledger, 29 H-* — 0 строк. Локально 13 пакетов L8/L9/L10, но какие 8 попали в ledger — только БД |
| `$214.43` opus | В v2 отсутствует; сервер, не проверено | L14: 4 857 вызовов; `214.43/247.12=86.77%` записанных денег; по ds41 — `$8.22` |
| `9 907` без `budget_limit` | Сервер, снимок L15 | L14: `0 из 9 903`; L15: `roy_job_specs` 9 907; +4 строки — дрейф снимка |
| `12 058` терминальных задач | Сервер, снимок L15 | L15 §5: 12 058; 1 649 с usage (13.7%); 11 566 без step-событий (95.9%) |
| `1 000 000` дневной лимит | Сервер, не проверено | Код: default 100 (`roy_integration.py:108`), миграция 0069 default 50; живое значение — только БД |
| `$7.06` видит бюджет | Сервер, не проверено | L14 §4.3: `usage_settlements` 36 982 строки, `$7.06`, 26 NULL |
| `108` запусков/пакет/день | Подтверждено локально | 25.11: 22 пакета, 11×108 и 11×107 (граница суток UTC); сумма 2 365 |
| `19 из 37` не полностью DONE | Подтверждено локально; v2 прав, L14 — нет | 37 отчётов: 18 `PARTIAL` + 1 `DONE 6/8, PARTIAL 1/8, BLOCKED 1/8` = 19. L14 «16 PARTIAL + 2 без COMPLETION» — артефакт парсинга переносов строк; H-CLI-FIRST имеет `PARTIAL 9/10` на разорванной строке |
| `37/37 PASS` | Подтверждено по отчётам | Все 37 `REPORT.md` содержат `AUTOPILOT_VERDICT: PASS`; сам гейт — сервер |
| `6 199 / 365 / 12 385` | Подтверждено локально точно | `state.json`: packages 37, sum attempts 365, sum dispatches 6 199, history 12 385, reserved 6 196, terminal 6 189 |
| `96 217` строк ledger | Сервер, снимок L15; не локально | L15 §4; L14 — 95 947 |
| `$50.77` ds41 на 37 пакетов | Логи, локально не проверено | L14 §1.2; 269 МБ логов отсутствуют локально |

### 4.1. Расхождения документации и кода

| Документ | Место в коде | Решение | Статус |
|---|---|---|---|
| v2 P0-3: «алиас `own/ds41` → `deepseek-v4.1-flash-1017`» | `roy_budget.py:185-201`: `_model_keys` даёт только `own/ds41` и `ds41`, alias-map нет | Цену класть на `ds41`/`own/ds41` или добавить alias-map; upstream-id сам не срезолвится | Не исправлено, read-only |
| v2 P0-3: `budget_limit` на autopilot-пакет | `controller/autopilot.py:320-360`: запуск без бюджета; `queue.py:545`: `claim_reason` только для roy-задач | Лимит пакета — в контроллере; `roy_job_specs` — отдельно для roy | Не исправлено |
| v2 P1-2: `SUCCESS_OUTCOMES` не должен считать `partial` | `task_metrics.py:289-293`: `outcome IS NULL` тоже считается решённым | Убрать и `partial`, и `NULL` из `_solved_condition` | Не исправлено |
| v2 P1-2: `known_cost_in_scope` не выкидывает NULL | `budget_guard.py:191-213`: сумма только по settlements/reservations, NULL отфильтрован | Читать ledger, возвращать `unknown_calls`, fail-closed на решении | Не исправлено |
| v2 §1: «5 889 … мост 127.0.0.1:12081» | `04-живое-состояние.md:25`: текущий `HARNESS_MODEL=zakapi/hy4-flash` | 12081 — исторические 24–26.11; health-check должен проверять фактический провайдер | Не исправлено, план устарел в этой части |
| v2 §1: `77.4% (74 476/96 217)` | L14 §1.1: `77.3% (74 206/95 947)` | Зафиксировать дату/запрос снимка; не смешивать L14 и L15 | Не исправлено |
| v2 §1: `9 907` | L14 §4.3: `0 из 9 903`; L15: 9 907 | Указать, что 9 907 — снимок L15; для бюджета важнее controller state, а не эта таблица | Не исправлено |
| L14 §2.4: `DONE 19 / PARTIAL 16 / без COMPLETION 2` | Локальные 37 отчётов: 18 PARTIAL + 1 mixed, 0 без маркера | Верно v2 (19), L14 надо поправить: H-CLI-FIRST и H-DESKTOP-UI имеют `PARTIAL 9/10` | L14 не исправлен |
| `harness/README.md:132-133`: heartbeat в панель | `loop.py:738`: `Deps.observer=None` локально; reader в `observability.py` отсутствует | В локальном режиме heartbeat только журнал/stdout; документ врёт | Не исправлено |
| `harness/README.md:145-158`: breakage retry/`delivered=false` | `breakage_report.py:203-205`: `publish=None` → `True`; `loop.py:775`: `BreakageReporter(None, ...)` | Считать доставленным только реальный `send`; иначе `False` | Не исправлено |
| `AGENTS.md:40`: `cd panel && pnpm ...` | В `panel/` 3 файла, `package.json` нет | Удалить фрагмент или восстановить оболочку; команды физически невозможны | Не исправлено |
| `progress_heartbeat.py:3-5`: «в панель — записью, читает observer» | `observability.py`: только `agent_events`/`agent_summaries`; читателя heartbeat нет | Либо добавить reader, либо исправить docstring | Не исправлено |
| `tui/__init__.py:109-110`: «deterministic adapter» | `:120-138`: CPU/RAM захардкожены, пресет `queued` без исполнения | Это заглушка; помечать `simulated` | Не исправлено |
| `roy_budget.py:10-11` (B29): нет цены → `None` | `model.py:49-52` + `config.py:30-31`: неизвестная цена → `$0.00` | В локальном `Budget` неизвестное должно оставаться неизвестным | Не исправлено |

## 5. Команды приёмки

Все команды — на VPS (по `AGENTS.md` полные прогоны локально не гонять). Обозначения:

```bash
H=/srv/harness-work/harness-base
PSQL='sudo -u postgres psql -d swarmdeck -Atc'
```

### 5.1. Деньги: SQL

Снимок ledger и доля NULL:

```bash
$PSQL "SELECT count(*), count(*) FILTER (WHERE cost_usd IS NULL),
 round(100.0*count(*) FILTER (WHERE cost_usd IS NULL)/count(*),2),
 round(sum(cost_usd),2), min(observed_at), max(observed_at)
 FROM roy_usage_ledger;"
```

Ожидание: `96 217 | 74 476 | 77.40 | 247.12` (или зафиксированный новый снимок).

NULL за 24 часа после заливки цен:

```bash
$PSQL "SELECT round(100.0*count(*) FILTER (WHERE cost_usd IS NULL)/count(*),2)
 FROM roy_usage_ledger WHERE observed_at > now()-interval '24 hours';"
```

Ожидание: `< 5.00`.

Zero-cost with tokens:

```bash
$PSQL "SELECT model,
 count(*) FILTER (WHERE cost_usd=0 AND tokens_in+tokens_out+cache_read>0) AS zero_known,
 count(*) AS calls
 FROM roy_usage_ledger
 WHERE observed_at > now()-interval '30 days'
 GROUP BY 1 ORDER BY zero_known DESC LIMIT 20;"
```

Ожидание: `zero_known=0` для всех платных моделей; для бесплатной `hy4-flash` — явный `cost_basis`/0.

Семь ключей и алиас:

```bash
$PSQL "SELECT model, count(*), count(*) FILTER (WHERE cost_usd IS NULL),
 round(sum(cost_usd),2)
 FROM roy_usage_ledger
 WHERE model IN ('own/ds41','ds41','own-qwen/hy4-flash',
   'nineaws/gpt-6.1-sol-thinking','nineaws/gpt-6.2-astra','nineaws/gpt-6.2-sol',
   'own-qwen/qwen4-max','own/gemini/argon')
 GROUP BY 1 ORDER BY 1;"
```

Ожидание: у платных моделей `cost_usd > 0`; NULL-доля падает.

Цены в таблице:

```bash
$PSQL "SELECT model,input_usd_per_mtok,output_usd_per_mtok
 FROM roy_model_prices ORDER BY 1;"
```

Ожидание: 7 ключей, включая `ds41`/`own/ds41`, а не только upstream-id.

Лимит задачи и дневной лимит:

```bash
$PSQL "SELECT count(*) AS total, count(*) FILTER (WHERE budget_limit IS NULL) AS no_limit
 FROM roy_job_specs;"
$PSQL "SELECT owner_id,daily_limit_usd,window_hours FROM roy_economy_settings;"
```

Ожидание: `no_limit=0`; `daily_limit_usd` = 50–100, не 1 000 000.

Бюджет контроллера (не `roy_job_specs`):

```bash
jq '[.packages[] | select(.status!="done")
     | {id,status,dispatches,cost_usd,budget_usd}]' \
   /srv/harness-autopilot/state.json
```

Ожидание: у каждого пакета есть `budget_usd`; после серии `cost_usd` растёт; при превышении `budget_hold`.

Алерт budget-guard:

```bash
$PSQL "SELECT count(*) FROM postman_messages
 WHERE source='budget-guard' AND created_at > now()-interval '24 hours';"
```

Ожидание: `> 0` при превышении/unknown-cost; 0 допустим только ниже порога.

`task_metrics`: ложные нули и partial:

```bash
$PSQL "SELECT count(*) FILTER (WHERE usage_calls=0 AND cost_known) AS false_known,
 count(*) FILTER (WHERE usage_calls=0) AS zero_calls
 FROM task_metrics;"
$PSQL "SELECT state,outcome,count(*) FROM task_metrics GROUP BY 1,2 ORDER BY 1,2;"
```

Ожидание: `false_known=0`; `partial` не входит в `solved`; `outcome=NULL` не считается решённым.

Покрытие 29/37 и opus:

```bash
$PSQL "SELECT count(*) FROM tasks t
 JOIN roy_job_specs s ON s.task_id=t.id
 WHERE t.goal LIKE '[autopilot] H-%';"
$PSQL "SELECT model,count(*),round(sum(cost_usd),2)
 FROM roy_usage_ledger WHERE model LIKE '%opus%' GROUP BY 1;"
```

Ожидание: первое — 0 (H-* не создавали roy-задач); второе — 4 857 и 214.43 на историческом снимке.

Мёртвые запуски и 108/день:

```bash
jq '[.packages[].history[] | select(.event=="terminal")]
    | {n:length, exit1:(map(select(.exit_code==1))|length),
       unknown:(map(select(.evidence.kind=="unknown"))|length)}' \
   /srv/harness-autopilot/state.json

jq -r '.packages | to_entries[] | .key as $id | .value.history[]
       | select(.event=="reserved") | [$id, (.started_at[0:10])] | @tsv' \
   /srv/harness-autopilot/state.json | sort | uniq -c | sort -rn | head -25
```

Ожидание: 6 189 terminal, 5 886 exit=1, 5 895 unknown на снимке 06:56; 22 пакета по 107–108 за 25.11.

API:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' \
  -H "Authorization: Bearer $SWARMDECK_TOKEN" \
  'http://127.0.0.1:8000/api/task-metrics?days=7'
```

Ожидание: `200`, не `404`.

### 5.2. UX: pytest и ручные сценарии

```bash
cd "$H/harness" && "$H/.venv/bin/python" -m pytest \
  tests/test_cli_project.py \
  tests/test_cli_full.py \
  tests/test_breakage_report.py \
  tests/test_breakage_root_fatal.py \
  tests/test_chat_repl_local_regressions.py \
  tests/test_loop.py \
  tests/test_harness_first_surfaces.py -q
```

Ожидание: `0 failed`, включая новые тесты U1–U8.

Ручной сценарий битого журнала:

```bash
S=~/.harness/sessions/<id>
printf '{broken\n' >> "$S/session.jsonl"
harness sessions list
harness status
```

Ожидание: обе команды завершаются `0`, в выводе «пропущено 1 строк», без traceback.

Ручной сценарий «живой/мёртвый»:

```bash
harness run "долгая задача" &
harness status                  # USD растёт, шаг виден
kill -9 <pid>; sleep 1300
harness status                  # «молчит N мин», active=false
```

Ожидание: до убийства — растущий USD из `checkpoint.json`; после — `phase=stale`, не «активна».

### 5.3. Экономика: pytest

```bash
cd "$H/backend" && SWARMDECK_REQUIRE_PG=1 "$H/.venv/bin/python" -m pytest \
  tests/unit/test_task_metrics.py \
  tests/integration/test_task_metrics_pg.py \
  tests/test_budget_guard.py \
  tests/unit/test_roy_budget.py \
  tests/unit/test_roy_models_registry.py \
  tests/unit/test_roy_economy.py \
  tests/unit/test_roy_usage_opencode.py -q
```

Ожидание: `0 failed`; обновлены `test_task_metrics_pg.py:162` (нули) и `:237` (partial).

### 5.4. Контроллер: C6–C8

```bash
cd "$H" && "$H/.venv/bin/python" -m pytest deploy/harness-autopilot/tests -q
```

Ожидание: C6 «бюджет пакета останавливает серию», C7 «3 попытки без step_finish → hold_unknown», C8 «health-check провайдера → environment_hold, не 108 запусков».

## 6. Минимальный патч плана

1. **Перенести S-блок из P2-3 в P1-5 до Release 1.** Заменить строку P2-3 на ссылку на таблицу §3 и приёмку U1–U8. Иначе Release 1 выкатывает `delivered=true` и финал без причины.

2. **Переписать P0-3.** Вставить точный текст:

```text
- Health-check фактического провайдера (HARNESS_MODEL/opencode.json baseURL, не 127.0.0.1:12081);
  3 отказа подряд → environment_hold, не 108 повторов.
- Кап: MAX_ATTEMPTS=2 (сейчас объявлен в controller.py:31 и не используется) +
  детектор прогресса: 3 попытки без step_finish → hold_unknown.
- Бюджет пакета в контроллере: state['packages'][id]['budget_usd']=$5,
  cost_usd считать из opencode.jsonl; budget_hold без автоповтора.
  roy_job_specs.budget_limit — отдельно для roy-задач, не для 37 пакетов.
- Цены: own-qwen/hy4-flash (явный 0), nineaws/gpt-6.1-sol-thinking,
  nineaws/gpt-6.2-astra, nineaws/gpt-6.2-sol, own-qwen/qwen4-max,
  own/gemini/argon, alias ds41/own/ds41. Node — /etc/swarmdeck/models.json
  или SWARMDECK_ROY_PRICES_FILE; master — roy_model_prices.
- Zero-cost: apply_pricing переоценивает cost_usd=0 при tokens>0;
  cost_basis='estimated'. Иначе $5 не сработает, а $881 останется скрытым.
- Алерт: unknown-cost >5% или дневной расход > лимита → postman budget-guard.
```

3. **Переписать P1-2.** Вставить:

```text
- 0098_task_metrics применить до релиза; /api/task-metrics = 200.
- calls==0 → tokens=NULL, cost=NULL, cost_known=false;
  обновить test_task_metrics_pg.py:162.
- SUCCESS_OUTCOMES={'completed'}; _solved_condition без outcome IS NULL;
  обновить test_task_metrics_pg.py:237.
- known_cost_in_scope: settlements + roy_usage_ledger; вернуть unknown_calls;
  fail-closed budget_unknown; budget_guard читает ledger.
- 0100: cache_write в roy_usage_ledger + цена; backfill.
- model.py: usage_known=false → None, не 0; config: 0-цена + key_file → ошибка;
  HttpModel: max_tokens.
- Backfill 12 058 задач + 37 пакетов/6 199 попыток; source_missing/price_estimated;
  отчёт покрытия 8/37 → 37/37.
```

4. **В §8 заменить строку 15 на четыре:** финал (`stop_reason`/exit/limitations/--resume), статус (живой USD + stale), breakage (`delivered=false`/один раз), журнал (битая строка не роняет). Добавить строки: «бюджет пакета в контроллере», «zero-cost with tokens = 0», «`outcome=NULL` не решён», «ledger coverage 37/37».

5. **В §1 добавить строки:**

```text
| Ledger скрыт | $247.12; NULL 74 476/96 217=77.4% (10:45 UTC); $1 128.52; $881.40 |
| Автопилот вне ledger | 29/37 без строк; $50.77 ds41; 22 пакета ×107–108 запусков 25.11 |
| Переплата opus | 4 857 вызовов, $214.43=86.8%; по ds41 $8.22 |
| Zero-cost trap | 37 пакетов cost:0; apply_pricing не переоценивает |
```

6. **В §7** поставить линию U (UX) до Release 1, а не после; добавить C6–C8 в линию C; в линии M указать, что метрики и ledger-покрытие входят в Release 1.

7. **В §13** добавить: «ledger coverage 8/37 → 37/37», «zero-cost rows → 0/estimated», «opus $214.43 виден отдельной строкой».

После этих правок v2 закрывает L11 S-блок и L14 S/M-минимум; остальное (tiering, caching, weekly statement, swarm UI) можно оставить в P2/P3 с явной пометкой «не входит в Release 1».

COMPLETION: DONE 8/8
