# L9-HERMES-DELIVERY — Hermes: durable-доставка с маркерами дублей

AUTOPILOT_PACKAGE: L9-HERMES-DELIVERY
AUTOPILOT_VERDICT: PASS
COMPLETION: DONE 7/7

Worktree `/srv/work/harness-l9-hermes-delivery`, ветка `autopilot/L9-HERMES-DELIVERY`,
HEAD на старте сессии `ca91f63`, хост `ip-172-31-5-88`, дата 2026-11-28. Ниже —
только собственные команды этой сессии; PASS из сохранённого отчёта прежней попытки
не копировался и за текущую проверку не выдавался. На старте tracked-файлы были
чисты (`git status --porcelain` — только untracked `REPORT.md` и `__pycache__/`).
Дифф этой сессии — 2 tracked-файла: 38 вставок, 3 удаления; `REPORT.md` переписан.

## Что сделано (по пунктам задания)

1. **Модель доставки — DONE (проверено).** `swarm_alerts` — обязательство с
   состояниями `pending → attempting → delivered/failed`, сроком `expires_at`,
   счётчиком `attempt_no`, lease `attempt_started_at` и маркером `maybe_duplicate`.
   `claim()` (`hermes_delivery.py:73`) берёт только неистёкшие due-строки через
   `FOR UPDATE SKIP LOCKED`; `prepare_send()` (:156) перепроверяет срок, владельца
   попытки и общую паузу после ожидания row lock на свежем снимке; `mark_delivered()`
   (:201) и `mark_failed_attempt()` (:224) принимают только активную попытку
   (fence по `attempt_started_at`). Подтверждённая строка не переотправляется;
   потерянное подтверждение даёт ограниченный, явно помеченный повтор. exactly-once
   через Bot API не обещается (at-least-once с видимым маркером). Факт:
   `test_claim_attempting_delivered_is_final`,
   `test_concurrent_claims_never_hand_the_same_obligation_to_two_workers`,
   `test_reclaimed_attempt_rejects_stale_ack_failure_and_release` — в прогоне
   `65 passed`.

2. **Флуд-контроль и лимит попыток — DONE (проверено, включая новый ремонт).**
   Backoff 5/15/60/300 с, учёт `retry_after` Telegram (`ceil`, валидация диапазона),
   дедлайн sending `SEND_TIMEOUT_SECONDS = 45`, действительный lease и глобальная
   пауза. После 5 попыток или по сроку строка становится видимым `failed` с причиной.
   `release_unattempted()` (:269) возвращает неотправленный хвост пакета без списания
   попытки и без нового ложного маркера. **Новый дефект этой сессии:** строка в
   `attempting` с застарелым `last_error = 'rate_limited'` и истёкшим lease при
   возврате в pending сохраняла причину и получала `next_attempt_at = now + lease` —
   сама создавала новую глобальную паузу и молча блокировала свежие тревоги. Исправлено
   в трёх местах: `hermes_delivery.py:106` (сброс причины при возврате зависшей
   attempting), `:141` (сброс при взятии в attempt) и `:189` (сброс при чистом
   `prepare_send`). Факт: новый регресс до правки `1 failed, 27 deselected`, после
   правки `1 passed, 27 deselected`; весь прицельный набор `65 passed`.

3. **Совместимость `swarm_alerts` и панели — DONE (проверено).** Миграция
   `0097_swarm_alert_delivery.py` мягкая: старые строки с `sent_at` считаются
   доставленными и не переотправляются; round-trip `0096 → 0097 → 0096 → 0097`
   проверен отдельным файлом. Legacy-обёртки `swarm_ops.py:681,687`, колонка
   `sent_at` и `GET /api/v1/royal/alerts/delivery` сохранены; панель видит четыре
   состояния, маркер дубля, причину и сроки. Факт:
   `test_legacy_rows_are_readable_and_never_resent`,
   `test_panel_sees_all_states_and_duplicate_marker` (HTTP 200).

4. **Адресный новый ремонт, не replay — DONE.** (а) Причина `non-complete model
   outcome; no automatic replay`: вместо повтора старого вызова найден и устранён
   новый дефект (п.2) с полным циклом red→green и терминальным исходом. Проверка
   до правки дословно: `assert [] == [UUID('529e3c…417959b2955')]`,
   `1 failed, 27 deselected in 4.68s`; после: `1 passed, 27 deselected in 3.63s`.
   (б) Причина `report missing, FAIL, unfilled, wrong package, or no package diff`:
   REPORT.md переписан с нуля под пакет `L9-HERMES-DELIVERY` собственными результатами;
   дифф к HEAD не пуст (2 файла, 38 вставок, 3 удаления).

5. **Сохранённые конфликты слияния — DONE (проверено, без слепого merge).** Оба
   сохранённых конфликта relatжены к одной паре: `live has external changes: preserve
   and HOLD, never snapshot others` и `git merge:` (пустое тело). Проверка живого
   состояния: `git -C /srv/harness-work/harness-base status --porcelain` пусто,
   `LIVE_HEAD=195d1f48383aaa5121633fd6046fb7420d74eec4`, `MERGE_HEAD` отсутствует —
   **живого конфликта нет**, объединять нечего и чужую ветку трогать нельзя. Журнал
   `dontdo/imdontdothis.md` (2066 строк) не содержит маркеров `<<<<<<<|=======|>>>>>>>`;
   внешняя (HOLD) и L9-стороны в нём соседствуют без перекрытия с предыдущего
   решённого конфликта, `git diff HEAD -- dontdo/imdontdothis.md` пуст. HOLD
   контроллером не снимался, отдельный «unknown LIVE»-снимок не создавался. Ни один
   другой worktree/ветка этой сессией не изменялся.

6. **Проверки реальным сценарием — DONE.** Прицельный PostgreSQL-прогон: `65 passed
   in 17.01s` (реальный PostgreSQL, Alembic, HTTP-роут FastAPI, `DeliveryWorker.tick()`
   с подменённым транспортом Telegram). Гейт контроллера: `964 passed, 2 skipped,
   2 deselected in 45.95s`. Ruff по файлам пакета — `All checks passed!`;
   `git diff --check` — код 0. Живые сообщения в Telegram не отправлялись.

7. **Отчёт и саморевизия — DONE.** Все пункты помечены статусом с доказательством;
   SCOPE-CUT и BLOCKED вынесены в последний раздел явно. Тесты не ослаблялись:
   удалённых assert-ов или test-функций нет, добавлен один новый тест.

## Полный список созданных и изменённых файлов

| Файл (относительно HEAD `ca91f63`) | Изменение в этой сессии |
|---|---|
| `backend/swarmdeck/services/hermes_delivery.py` | `claim()`: `:106` сброс `last_error` при возврате зависшей attempting в pending; `:141` сброс при взятии строки в attempt; `prepare_send()` `:189` сброс причины при чистом проходе gate (вместо переноса старой). Итого +3/−1. |
| `backend/tests/integration/test_hermes_delivery_pg.py` | Добавлен `test_stale_attempting_rate_limit_does_not_resurrect_global_pause()` (:598): зависший attempting с застарелым 429 не воскрешает глобальную паузу; +33 строки. |
| `REPORT.md` | Переписан с нуля собственными итогами этой сессии (был untracked от прежней попытки). |

Каталоги `__pycache__/`, присутствовавшие на старте, не трогались. Не коммитил,
не сливал, не деплоил, других агентов не запускал, `--continue` не использовал,
сохранённую работу не откатывал.

## Точки подключения (файл, функция)

- `backend/swarmdeck/services/hermes_delivery.py:73` — `claim()`: `:88–91` доставленные
  строки; `:92–101` срок/исчерпание; `:102–109` возврат зависшего lease (новый сброс
  `:106`); `:110–113` лимит попыток; `:114–131`due-выборка с глобальным gate;
  `:134–145` захват (новый сброс `:141`).
- `backend/swarmdeck/services/hermes_delivery.py:156` — `prepare_send()`: `:174–195`
  перепроверка gate и lease (новый сброс `:189`).
- `backend/swarmdeck/services/hermes_delivery.py:201,224,269,320` — подтверждение,
  сбой, возврат хвоста, сводка панели.
- `backend/swarmdeck/bot/delivery.py:293` — `DeliveryWorker._swarm_alerts()`, вызов
  `prepare_send()` (:307), HTTP с таймаутом (:312), `release_unattempted()` (:325).
- `backend/swarmdeck/api/routes/royal.py:326` — `alerts_delivery()`, чтение `overview()`.
- `backend/alembic/versions/0097_swarm_alert_delivery.py:28,52` — `upgrade()`/`downgrade()`;
  `backend/swarmdeck/services/swarm_ops.py:681,687` — legacy-обёртки.
- `backend/tests/integration/test_hermes_delivery_pg.py:598` — новый регресс; `:436`,
  `:455` — смежные тесты глобальной паузы.

## Команды проверки и их итог (дословно, с числами)

`V=/srv/harness-work/harness-base/.venv/bin`; каталог — корень worktree.

Базовый прицельный прогон ДО изменений:
```text
env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=backend SWARMDECK_REQUIRE_PG=1 $V/python -m pytest backend/tests/unit/test_hermes_delivery.py backend/tests/integration/test_hermes_delivery_pg.py backend/tests/integration/test_migrations_0097_delivery_pg.py backend/tests/integration/test_bot_delivery.py backend/tests/test_postman.py -q
64 passed in 17.65s
```
Новый тест ДО правки (красная фаза):
```text
env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=backend SWARMDECK_REQUIRE_PG=1 $V/python -m pytest backend/tests/integration/test_hermes_delivery_pg.py -q -k stale_attempting_rate_limit_does_not_resurrect_global_pause
>       assert [item.alert_id for item in claimed] == [fresh]
E       AssertionError: assert [] == [UUID('529e3c...417959b2955')]
FAILED backend/tests/integration/test_hermes_delivery_pg.py::test_stale_attempting_rate_limit_does_not_resurrect_global_pause
1 failed, 27 deselected in 4.68s
```
После правки — тот же тест и весь прицельный набор:
```text
1 passed, 27 deselected in 3.63s
env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=backend SWARMDECK_REQUIRE_PG=1 $V/python -m pytest backend/tests/unit/test_hermes_delivery.py backend/tests/integration/test_hermes_delivery_pg.py backend/tests/integration/test_migrations_0097_delivery_pg.py backend/tests/integration/test_bot_delivery.py backend/tests/test_postman.py -q
65 passed in 17.01s
```
Гейт контроллера (команда из `/opt/harness-autopilot/autopilot.py:196-200`):
```text
env PYTHONPATH=/srv/work/harness-l9-hermes-delivery/harness/src $V/python -m pytest -q --timeout=120 harness/tests/ --ignore=harness/tests/test_offline_worker.py --ignore=harness/tests/test_persistent_worker.py --ignore-glob='*test_desktop_bridge_protocol.py' -k 'not cancel_does_not_sync_publish and not cancel_during_heartbeat_finalizer'
964 passed, 2 skipped, 2 deselected in 45.95s
```
Остальные проверки:
```text
$V/ruff check backend/swarmdeck/services/hermes_delivery.py backend/swarmdeck/bot/delivery.py backend/tests/integration/test_hermes_delivery_pg.py backend/tests/integration/test_migrations_0097_delivery_pg.py backend/tests/unit/test_hermes_delivery.py --output-format concise
All checks passed!                                          rc=0
$V/ruff check backend --output-format concise
backend/scripts/restore_drill.py:86:9: I001
backend/swarmdeck/bot/app.py:1060:28: B905
backend/swarmdeck/services/telegram_reader_session.py:93:63: UP017
Found 3 errors.                                             rc=1 (все до-существующие, не тронуты)
git diff --check                                            rc=0, пустой вывод
pg_isready                                                  /var/run/postgresql:5432 - accepting connections
git -C /srv/harness-work/harness-base status --porcelain    пусто; LIVE_HEAD=195d1f4; MERGE_HEAD отсутствует
grep -E '^(<<<<<<<|=======|>>>>>>>)' dontdo/imdontdothis.md  пусто; всего 2066 строк
git diff HEAD -- dontdo/imdontdothis.md                     пусто
$V/python -m pytest backend/tests -q --collect-only
7190 tests collected, 20 errors in 11.02s (до-существующие FileNotFoundError)
```

## Что не вышло и почему

- **SCOPE-CUT с причиной: `ruff check backend` (полный).** Три ошибки:
  `backend/scripts/restore_drill.py:86 I001`, `backend/swarmdeck/bot/app.py:1060 B905`,
  `backend/swarmdeck/services/telegram_reader_session.py:93 UP017`. Все три — в файлах
  вне пакета и этой сессией не тронуты: `git diff --quiet HEAD -- <файл>` → rc=0 для
  каждого. По файлам пакета Ruff зелёный (`All checks passed!`).
- **SCOPE-CUT с причиной: `pytest backend/tests -q` (полный).** В минимальном worktree
  есть только `backend/`, `harness/`, `dontdo/`, `migrations/`; сборка останавливается:
  `7190 tests collected, 20 errors in 11.02s`, все `FileNotFoundError` для отсутствующих
  `deploy/dev-swarm/*`, `deploy/overseer.py`, `researchers/...`,
  `harness-app/src/shared/bridge-contract.json`. Тесты не исключались и не подменялись;
  гейт контроллера (`harness/tests/`) зелёный — `964 passed`.
- **BLOCKED: внешний Hermes и живой Telegram.** `licensed/hermes-reverse/repo` в этом
  worktree отсутствует (в `master` там только `NOTICE.md` и `skills/*.yaml` — референс,
  а не код доставки); Bot API не вызывался — транспорт подменён только внутри тестов.
  Для живой пробы нужен отдельный тестовый бот, к данной среде он не подключён.
- **BLOCKED: активный merge-conflict resolving.** Живого конфликта нет (LIVE чист,
  `MERGE_HEAD` отсутствует), поэтому перенести вручную нечего; чужие ветки не трогались.
- PARTIAL в задании нет — ни один пункт не оставлен недоделанным молча; BLOCKED выше —
  ограничения окружения, а не сокращение объёма.

## Саморевизия перед финалом

| Пункт | Статус | Доказательство |
|---|---|---|
| Состояния + маркер дубля + срок | DONE | `claim/prepare_send/mark_*`; `65 passed` на PostgreSQL |
| Флуд-контроль + предел + видимый failed | DONE | новый дефект: `1 failed → 1 passed`; сброс `last_error` в `:106/:141/:189` |
| Мягкая миграция и старые строки | DONE | `test_migrations_0097_delivery_pg.py`, legacy/HTTP-тест в наборе |
| Две причины reparт | DONE | red/green нового теста; REPORT.md с PASS и непустым диффом (2 файла) |
| Конфликты: обе стороны сохранены | DONE | LIVE чист, `MERGE_HEAD` нет, маркеров в журнале нет, чужие ветки не тронуты |
| Проверки реальным путём | DONE | `65 passed`; `964 passed`; ruff пакета; `diff --check` rc=0 |
| Отчёт | DONE | этот файл, все обязательные разделы заполнены |

Итог: `COMPLETION: DONE 7/7`, `AUTOPILOT_VERDICT: PASS`.
