# 0.1.4.0.3 — декомпозиция фаз, волны и брифы субагентов

Источник: `PLAN.md` (2 пункта, решения владельца — «take»). База — вершина `v0.1.4.0-work`
(`da94b87`, код 0.1.4.0.2). Внутренняя semver — `0.1.7`, тег — `v0.1.4.0.3`
(release-workflow: `v0.1.4.0.N` ↔ `0.1.(4+N)`). Оба пункта — UX-чтение AGPL, код не копируется.
Публикация — отдельное решение владельца.

## 0.1. Обозначения и правила

- **Зона** — один субагент, ветка `impl/0.1.4.0.3-<зона>`, отдельный worktree, свой набор файлов.
- **Волна** — 1–2 зоны параллельно, merge последовательный с целевыми тестами после каждой.
- **A20** — бюджет только `seconds`/`steps`/`cycles`; `tokens` не лимит; никаких «уложись в N КБ».
- Код — MIT/Apache-2.0/BSD; AGPL/FSL/GPL — только UX-чтение. Секреты не логировать.
- Полные сьюты — только `amazon-kokoleka`/GitHub Actions; числа — машинные.
- Публикация релиза, новые квоты/маршруты — стоп-точки владельца. Тег/Draft — часть DoD.

## 1. Покрытие пунктов (2/2)

| Пункт | Что делаем | Зона |
|---|---|---|
| S133-09 | Неблокирующий local turn: задача в фоновом worker-потоке на существующем `run_task`, промпт доступен; `/steer`, `/status`, `/stop-worker`, `/queue`; без второй модели | T1-TALKER |
| S133-11 | Структурированные карточки итога из `finish` (изменения/доказательства/ограничения, таблица, KPI), безопасный HTML без скриптов; терминал текстовый | C1-CARDS (+ CLI в I1) |

## 2. Фазы, зоны, волны

| Фаза | Зона | Зависимости | Риск |
|---|---|---|---|
| T1 | T1-TALKER | — | high |
| C1 | C1-CARDS | — | medium |
| I1 | I1-CARD-CLI | T1, C1 | low |
| D1 | оператор гейта | все зоны | — |

| Волна | Зоны | Почему вместе |
|---|---|---|
| W1 | T1-TALKER ∥ C1-CARDS | T1 — `tui/chat_repl.py`/`cli.py`/`steer`; C1 — новые `summary_cards.py` + `loop.py`; файлы не пересекаются |
| W2 | I1-CARD-CLI | единственный владелец `cli.py` в волне: `sessions card` + docs; после merge T1/C1 |
| W3 | D1 | версия `0.1.7`, полный гейт, тег, Draft, проверка |

## 3. T1-TALKER — неблокирующий local turn (S133-09)

### 3.1. Цель

В `sqwidix chat` (локальный offline REPL) ввод задачи больше не блокирует промпт: задача
выполняется в фоновом worker-потоке через существующий `run_task` (та же модель, `deps`,
сессии, handoff, cycle). Пользователь может смотреть статус, отправлять steer, останавливать
worker и ставить задачи в очередь. Вторая модель/маршрут не создаются.

### 3.2. Файлы

| Файл | Что |
|---|---|
| `harness/src/harness/tui/chat_repl.py` | основной цикл REPL: prompt не блокируется, команды, вывод worker |
| `harness/src/harness/tui/worker.py` (новый) | `WorkerController`, `WorkerTask`, очередь, состояния, cancel, steer-store, поток |
| `harness/src/harness/cli.py`, `cli_parser.py` | `chat` без изменений поведения по умолчанию; опциональный `--blocking-turn` для старого режима и `--queue-limit N` (1..8) |
| `harness/src/harness/steer_store.py` | только если нужен мелкий adapter; API `SteerStore`/`LocalSteerTransport` уже есть |
| `harness/tests/test_chat_talker.py`, `test_chat_worker_queue.py` | новые тесты |

`run_task` и `loop.py` не менять, кроме передачи `deps.steer` (уже поддерживается).

### 3.3. Поведение

Состояния: `idle` → `running` → `stopping` → `idle`; очередь FIFO, максимум 8 задач
(`--queue-limit`). Один worker на REPL; вторая задача никогда не стартует параллельно.

- Обычная строка при `idle` — создать сессию, worker-поток, запустить `run_task`, сразу вернуть
  приглашение `sqwidix> `. Поток печатает только финальный отчёт (и ошибки) через
  потокобезопасный `out_fn` с префиксом `[worker]`.
- Обычная строка при `running` — не запускать вторую задачу: сообщение
  `worker_busy: используйте /queue <текст> или /stop-worker`; ничего не терять.
- `/queue <текст>` — поставить задачу в очередь (лимит 8; при переполнении
  `queue_full`, задача не добавляется). `/queue` без аргументов — список (позиция, первые
  80 символов), `/queue clear` — очистить очередь.
- `/status` — состояние, текущая сессия, прошедшее время, длина очереди, последний итог/ошибка
  (без секретов); при `idle` — `worker: idle`.
- `/steer <текст>` — записать steer в `SteerStore` текущей сессии и передать
  `LocalSteerTransport` в `deps.steer`; loop применит его на следующем шаге. Если worker не
  запущен — `steer_unavailable`; текст redacted, пустой — ошибка.
- `/stop-worker` — выставить `CancelToken`/`should_stop`; worker завершает текущий шаг и
  выходит; очередь сохраняется. `/stop-worker --clear` очищает и очередь. Если worker не
  завершился за 5 с — сообщение `worker_stopping`, не убивать процесс.
- `/help` обновить: `queue`, `status`, `steer`, `stop-worker`; старые команды не ломать.
- Ctrl-C: при `running` — один Ctrl-C отправляет stop (REPL не выходит), второй подряд —
  выход с сохранением сессии; при `idle` — прежнее поведение (два Ctrl-C = выход).
- `--blocking-turn` — старый синхронный режим для отладки/тестов (по умолчанию выключен).

### 3.4. Поток и безопасность

- Worker получает копию `Config`/`Deps` (не мутирует состояние REPL), отдельный `sid`,
  `SteerStore(session_dir)`; `deps.steer=LocalSteerTransport(store)`.
- Вывод — через `threading.Lock`; только worker и главный поток печатают, без смешивания строк.
- Исключения worker: `Report` с ошибкой не роняет REPL; печать `worker_error: <класс>` без
  трейсбека/секретов, состояние `idle`, очередь продолжает выполняться.
- Очередь не запускает задачу, пока предыдущая не завершена; при `stopping` новые `/queue`
  принимаются, обычные строки — отклоняются.
- Никаких новых сетевых вызовов/моделей; `model.check()` выполняется перед стартом, как раньше.
- Память/время: очередь ограничена 8, текст задачи ≤32 КиБ, `/status` не читает большие файлы.

### 3.5. Тесты

С fake `run_task`, который блокируется на `threading.Event`:
- prompt возвращается до завершения worker; `idle → running → idle`;
- `/status` показывает running/elapsed/queue; `/queue` добавляет и выполняет последовательно;
- `/queue` лимит/clear; обычная строка при running отклоняется;
- `/steer` пишет в store и передаёт transport; пустой/секретный текст отклоняется;
- `/stop-worker` отменяет, очередь сохраняется; `--clear` очищает; таймаут 5 с — сообщение;
- ошибка worker → `worker_error`, REPL жив; Ctrl-C семантика; `--blocking-turn` — старый путь;
- `model.check()` не вызывается для `/status`/`/queue`/`/steer`; второй модели нет.

## 4. C1-CARDS — структурированные карточки итога (S133-11)

### 4.1. Цель

Из `finish` и финального отчёта строить машинно-читаемую карточку итога для опционального
web-просмотра: секции изменений/доказательств/ограничений/допущений, таблица, KPI-плитки.
Терминал остаётся текстовым; HTML — только безопасная сборка из данных, без произвольного
HTML и скриптов.

### 4.2. Схема (v1)

```json
{
  "version": 1,
  "session": "20261213-...",
  "status": "finish|partial|stopped|error",
  "summary": "…",
  "changes": ["…"],
  "evidence": ["…"],
  "limitations": ["…"],
  "assumptions": ["…"],
  "kpis": [{"label": "steps", "value": 7}, {"label": "seconds", "value": 120}],
  "table": {"columns": ["…"], "rows": [["…"]]},
  "metrics": {"steps": 7, "seconds": 120, "usd": 0.0},
  "generated_at": "2026-12-13T…Z"
}
```

- `summary` — из `finish.summary` (обязателен, ≤4000 символов).
- `limitations`/`assumptions` — из одноимённых параметров (`assumptions` уже валидируется).
- `report` — если это JSON-объект, использовать `changes`/`evidence`/`kpis`/`table` из него
  (строки/скаляры, лимиты); иначе весь `report` — одна строка `evidence`.
- `metrics` — из `Report` (steps/seconds/usd); `kpis` по умолчанию steps/seconds/usd.
- `partial` → `status=partial`; остановка/ошибка — `status=stopped|error` без карточки finish.
- Лимиты: summary ≤4000, каждая секция ≤32 строк по ≤500 символов, table ≤20×8, kpis ≤8,
  общий JSON ≤64 КиБ. Превышение — усечение с пометкой `truncated`, не ошибка запуска.

### 4.3. Механика

- `summary_cards.py`: `card_from_finish(params, report, session_id)`, `card_to_json`,
  `render_html(card)`; чистые функции, stdlib.
- `render_html` собирает фиксированные теги (`section`, `h2`, `ul`, `table`, `dl`) и экранирует
  **все** значения (`html.escape`); никаких `script/style/iframe/on*`, `javascript:` не
  проходят; CSS — только статический inline-набор/классы, без пользовательских стилей.
- `loop.py`: на успешном/partial `finish` записать `<session>/summary-card.json` атомарно
  (`0600`), событие `summary_card` с путём/размером; ошибка записи не ломает finish
  (best effort, событие `summary_card_failed`).
- Терминальный `finish`/Report не меняются; карточка — дополнительный артефакт.
- Никаких сетевых вызовов, новых моделей/маршрутов; HTML не исполняется.

### 4.4. Тесты

- card_from_finish: полный набор, plain report, JSON report, partial, отсутствующие поля,
  усечение секций/таблицы/KPI, лимит JSON, секреты не попадают (redaction).
- render_html: XSS (`<script>`, `onerror`, `javascript:`, кавычки, юникод), отсутствие
  script/style/iframe, экранирование всех полей, детерминизм, пустые секции.
- loop: файл `summary-card.json` создаётся на finish, атомарен, `0600`, partial, ошибка записи
  не меняет Report; старые finish-тесты проходят.

## 5. I1-CARD-CLI — доступ к карточке

### 5.1. Цель

Дать web/CLI доступ к готовой карточке без сети: `sqwidix sessions card <session_id>
[--json|--html]` читает `<session>/summary-card.json` и печатает JSON (по умолчанию) или
безопасный HTML. Файл только внутри `[session].dir`; symlink/секретные пути отвергаются.
Терминал остаётся текстовым: `--html` — для опционального viewer, не для TUI.

### 5.2. Файлы и тесты

`cli.py`, `cli_parser.py`, `harness/tests/test_summary_card_cli.py`. Тесты: session без
карточки → `summary_card_missing`; JSON round-trip; HTML экранирование; path traversal/symlink;
exit codes.

## 6. D1 — гейт версии 0.1.4.0.3

1. Версия `0.1.7`: pyproject, `__version__`, package.json, Cargo.toml/lock, tauri.conf,
   appdata, CHANGELOG; `scripts/check-docs` — каталог `sqwidix-v0.1.4.0.3` в `DOC_RULES`.
2. Полный сьют на стенде + harness-app vitest/typecheck (матрица).
3. Корпус CAN-01..03 × 2 профиля (K1/K2/K3) на согласованном маршруте; CAN-02 — owner-waiver
   (безлимитно, timeout 600), K2 фиксируется фактически.
4. Матрица 10/10; четыре guard'а; `acceptance.yml` + `nightly.yml` на финальном SHA.
5. `ACCEPTANCE-EVIDENCE.md`, `USER-GUIDE.md`, `WORK.md` с машинными числами.
6. Аннотированный тег `v0.1.4.0.3` на docs-коммит (diff с гейт-SHA — только docs), push.
7. Draft Release: 18 вложений, sha256 14/14, cosign, DEB/AppStream `0.1.7`, AppImage x86-64/
   AArch64, docs = тег. Публикация не выполняется.

## 7. Риски и открытые вопросы

| Риск | Митигация |
|---|---|
| Гонки worker/REPL, двойной ввод | один worker, lock на вывод, очередь FIFO, тесты с events |
| Ctrl-C/stop оставляет висящий поток | cancel + join 5 с, daemon, сообщение `worker_stopping` |
| Steer в несуществующую сессию | store создаётся до старта, `steer_unavailable` при idle |
| XSS в HTML-карточке | только сборка из данных + `html.escape`, фиксированные теги, тесты атак |
| Карточка ломает finish | best effort, событие `summary_card_failed`, Report не меняется |
| Конфликт `cli.py` | T1/C1 в W1 без cli; I1 — единственный владелец cli в W2 |

Открытые вопросы (рекомендации): очередь в памяти (не на диске) — ок для первого шага;
`--blocking-turn` оставляем для отладки; HTML-карточка — только для viewer, TUI не меняется;
`summary-card.json` — единственный формат, без БД.

## 8. Брифы

### 8.1. T1-TALKER

> Реализуй S133-09 по §3: `tui/worker.py` (WorkerController/очередь/состояния/cancel/steer),
> неблокирующий цикл в `tui/chat_repl.py`, `--blocking-turn`/`--queue-limit` в cli_parser,
> команды `/status`/`/steer`/`/stop-worker`/`/queue`, Ctrl-C семантика. Используй существующий
> `run_task` и `SteerStore`/`LocalSteerTransport`; вторую модель не создавай. Тесты —
> `test_chat_talker.py`, `test_chat_worker_queue.py` (fake run_task на Event). Целевой прогон:
> `PYTHONPATH=harness/src uv run --python 3.14 --with pytest python -m pytest harness/tests/test_chat_talker.py harness/tests/test_chat_worker_queue.py harness/tests/test_chat_repl_parity.py -q`.

### 8.2. C1-CARDS

> Реализуй S133-11 по §4: `summary_cards.py` (card_from_finish/card_to_json/render_html),
> запись `<session>/summary-card.json` на finish в `loop.py` (best effort, 0600, событие),
> лимиты/усечение, redaction. HTML — только сборка из данных с `html.escape`, без script/style/
> iframe/on*/javascript:. Тесты — `test_summary_cards.py` (+ правки finish-тестов при
> необходимости). CLI не трогай — его добавит I1. Целевой прогон:
> `PYTHONPATH=harness/src uv run --python 3.14 --with pytest python -m pytest harness/tests/test_summary_cards.py harness/tests/test_phase_c_observe.py -q`.

### 8.3. I1-CARD-CLI

> После merge T1/C1 добавь `sqwidix sessions card <id> [--json|--html]` в `cli.py`/
> `cli_parser.py`; читай только `<session.dir>/<id>/summary-card.json` (symlink/секретные пути
> отвергаются), JSON по умолчанию, HTML — безопасный рендер C1. Тесты
> `test_summary_card_cli.py`; обнови USER-GUIDE. Целевой прогон:
> `... pytest harness/tests/test_summary_card_cli.py harness/tests/test_cli_full.py -q`.

## 9. Самопроверка

- 2/2 пункта покрыты: T1 (S133-09), C1 (S133-11); I1 — доступ, D1 — гейт.
- W1 не пересекает файлы; I1 — единственный владелец cli.py в W2.
- A20, лицензии, секреты, стенд/CI, стоп-точки владельца — зафиксированы.
- Версия: `0.1.7` ↔ тег `v0.1.4.0.3`; release-workflow уже поддерживает отображение.
