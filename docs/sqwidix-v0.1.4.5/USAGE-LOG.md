# Ручное использование Sqwidix 0.1.15 — журнал (2026-12-15)

Цель: пользоваться продуктом как новый пользователь, а не читать код. Всё выполнено в изолированном окружении: отдельный venv, отдельный `HOME`, проект во временном каталоге. Живой провайдер и ключи владельца не использовались.

## Окружение

```bash
python3 -m venv "$SCRATCH/venv" && "$SCRATCH/venv/bin/pip" install -e harness/
export HOME="$SCRATCH/home"      # чтобы не трогать ~/.sqwidix владельца
mkdir -p "$SCRATCH/proj" && cd "$SCRATCH/proj" && git init -q
sqwidix init
python -I docs/sqwidix-v0.1.4.5/usage/mock_provider.py 18801 docs/sqwidix-v0.1.4.5/usage/scenario-3.json mock.log &
sed -i 's#12040#18801#' harness.toml
sqwidix run --non-interactive --mode ultra "Fix the add function in hello.py"
```

`mock_provider.py` — минимальный OpenAI-совместимый сервер: отдаёт ответы из JSON-сценария по порядку и пишет в `mock.log`, что получила модель (число сообщений, последнее сообщение, ключи тела запроса). Сценарии:

| Файл | Что проверяет |
|---|---|
| `scenario-1.json` | write → битый JSON → read → edit → **write `../escape.txt`** → … |
| `scenario-2.json` | то же, но **edit файла-приманки вне workspace** |
| `scenario-3.json` | **read вне workspace**, 4 одинаковых `read` подряд, finish |
| `scenario-4.json` | `chat`: задача + `/btw` + вторая задача + `/undo` |

## Ход и наблюдения

1. `sqwidix init` — создал `harness.toml` (0600), `.harness/project.json` (0600), `.harness/sessions` (**0755**).
2. `sqwidix doctor` в каталоге проекта проверил дефолтный `127.0.0.1:12040`, а не модель из `./harness.toml`. → R-01
3. `run --non-interactive` (по умолчанию careful): шаг 1 `write hello.py` → `permission_required`, сессия завершена. Подсказка: `--resume … --mode build`. → R-04
4. `run --non-interactive --mode build` — снова «режим careful». `--mode build` — фаза, а не режим подтверждений. → R-04
5. `run --non-interactive --mode ultra`, сценарий 1: write ok → `invalid_json 1/5` с коррекцией → read ok → edit ok → `write ../escape.txt` → **permission_required, вся сессия завершена**. Файл не создан. → R-07
6. Сценарий 2: `edit` приманки вне workspace → `permission_required`, приманка цела (P0-5 закрыт).
7. Сценарий 3: `read` вне workspace → модель видит «Ошибка инструмента: путь вне рабочей папки», цикл идёт дальше. 4 одинаковых `read` подряд исполнены; на 3-м и 4-м — два разных предупреждения. `finish` → exit 0. → R-09
8. Тело запроса: `['messages', 'model']` — без `max_tokens` (A20 ок). Системный промпт — 9 014 символов.
9. Файлы сессии: `queries.jsonl`, `checkpoint.json`, `writes.jsonl`, `summary-card.json` — 0600; **`session.jsonl`, `transcript.jsonl`, `jev.log` — 0644**. → R-03
10. `summary-card.json`: `"changes": [], "evidence": []` при отредактированном `hello.py`. → R-08
11. `sqwidix status` → «активных сессий нет (всего 5)»; `sqwidix sessions list` → «сессий пока нет.»; `sessions show <id>` → «не найдена»; `sessions card <id>` → `summary_card_missing`. С `--config harness.toml` всё находится. → R-01
12. `sqwidix chat --config harness.toml --mode ultra`, сценарий 4:
    - сразу «spec одобрена (режим=ultra, идей=4)»; модель получила выдуманную спеку (`acceptance: pytest`, `delivery: код + тесты`). → R-02
    - `/btw what is 6*7?` → ответ показан сырым JSON `{"action": "finish", …}`; модель сначала попыталась вызвать `write` (лишний вызов). → R-12
    - вторая задача при занятом воркере → `worker_busy`, а не очередь; `/undo` при `воркер: running` **выполнен**. → R-10
    - `/status`: `воркер: running … worker: running`, `шагов: 0`. → R-11
13. Electron renderer (`pnpm build` на Node 24, `vite preview`, Simulation):
    - сборка детерминирована, entry 224.83 kB, `build-verify: ok`, консоль без ошибок;
    - Send с задачей → «Comment saved … No agent was started». → R-06
    - Cycle → форма Start cycle без стилей; панель running без стилей («CyclesStop all», «StopInterrupt»). → R-05
    - UI на английском, «Fake core⛉ Network» без отступа, «running running». → R-16

Полный вывод сценария 3: [usage/run-3.out](./usage/run-3.out).
