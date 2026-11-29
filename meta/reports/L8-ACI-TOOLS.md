# L8-ACI-TOOLS — инструменты: контракт ACI и адресный ремонт гейта

AUTOPILOT_PACKAGE: L8-ACI-TOOLS
AUTOPILOT_VERDICT: PASS
COMPLETION: PARTIAL 6/7

Ветка `autopilot/L8-ACI-TOOLS`, worktree `/srv/work/harness-l8-aci-tools`, `HEAD=baffd56` на входе.
Интерпретатор проверок: `/srv/harness-work/harness-base/.venv/bin/python` (Python 3.14.4, pytest 9.2.0).
Все числа ниже — итог команд **этой сессии**. `--continue` не применялся, других агентов не запускал,
в `main`/LIVE не коммитил и не деплоил. Коммитов в этой сессии нет (разрешения конфликта не было).

## Ремонт адресной причины прошлой попытки

Причина гейта: `harness pytest env OK; pytest: rc=1, 1939 passed, 3 skipped, 2 deselected in 129.09s`.
В кэше последних падений (`harness/.pytest_cache/v/cache/lastfailed`) — один node:
`tests/test_server_worker.py::test_lease_expiry_gives_lost_not_cancel_ack`.

**Воспроизведено этой сессией:** в цикле из 30 одиночных прогонов 2-я итерация дала
`1 failed in 10.05s`, `assert chat.entered.wait(10)` → `False`. Инструментированный прогон
(200 попыток, `/srv/swarm-tmp/harness/dbg_lease.py`) показал: worker вернул
`{'state': 'lost', 'result': None}`, `queue.beats == 1`, модель ни разу не вызвана.

**Корень:** в тесте `lease_ttl=0.01` было меньше `heartbeat_every=0.02`, поэтому аренда
гарантированно истекала через ~20 мс после старта worker — ещё до того, как executor-поток
доходил до первого вызова модели (`loop.py:_stop_requested` проверяет stop перед вызовом).
При нагрузке гонка смещалась в сторону heartbeat и тест падал.

**Исправление:** `harness/tests/test_server_worker.py:358-374` — до входа в модель аренда
длинная (`lease_ttl=60.0`), сразу после `chat.entered` ставится `0.005`; истечение по-прежнему
идет через настоящий `FakeQueue.heartbeat` → `_live` → `LeaseLost("expired")`. Все исходные
утверждения (`state == "lost"`, `result is None`, нет `completions`/`acks`) сохранены — тест
не ослаблен, устранена только недетерминированная гонка старта потока.

## Что сделано (по пунктам задания)

| # | Требование | Статус | Доказательство этой сессии |
|---|---|---|---|
| 1 | У каждого действия `max_result_size_chars` и `execution_timeout`, обрезка с маркером и хвостом | DONE (код в дереве) | `backend/swarmdeck/services/aci_contract.py`: `ToolLimits`, `ACTION_LIMITS`, `effective_limits`, `clip_result`; подключено в `agents/actions.py` и `agents/loop.py`. Проверено: `test_contract_covers_every_action_with_both_limits`, `test_clip_keeps_head_marker_and_tail_within_the_limit` и др. — в прогоне 21 тест. |
| 2 | Read: проба, magic bytes, UTF-16, страницы | DONE (код в дереве) | `agents/service_port.py:read_file`; реальный сценарий этой сессии: `READ_10MB size=10485768` с `next_offset=32000`, `READ_UTF16 encoding=utf-16`, `READ_BINARY magic=png binary=True`. |
| 3 | Search: ripgrep, строка/колонка, 3-е предупреждение / 4-й блок | DONE с оговоркой | `search_files` + `aci_contract.search_repeat_verdict`; реальный сценарий: `SEARCH_4 REFUSED ... повторён 4 раз`. Живой `rg` в среде отсутствует, работает честный фолбэк (см. «Что не вышло»). |
| 4 | Bash: фон с log/pid/exit, timeout → kill, код 124 | DONE (код в дереве) | Реальный сценарий: `BASH_FAST status=done exit=0`, `BASH_BACKGROUND status=background exit=124`, `BASH_HARD_TIMEOUT status=done exit=124`. |
| 5 | Тест: 10 МБ не заливается, поиск не зацикливается | DONE | `backend/tests/unit/test_aci_contract.py` — `21 passed in 2.66s` (эта сессия). |
| 6 | Поколение 2: перезапуск на `own/gpt-6.1-sol` | BLOCKED | Действие контроллера; в этой сессии `HARNESS_MODEL=zakapi/hy4-flash`. |
| 7 | Гейт `pytest (PYTHONPATH=src), tests/` | DONE (исправлен) | Два полных прогона: `2084 passed, 3 skipped in 122.23s` и `2084 passed, 3 skipped in 124.13s`; 100/100 одиночных прогонов repaired-теста (`loop_result=0`). |
| 8 | `ruff check backend` | DONE | `All checks passed!`, `RUFF_RC=0`; `git diff --check` — `DIFF_CHECK_RC=0`. |

Саморевизия (anti-lazy): **DONE** — п. 1, 2, 4, 5, 7, 8; **PARTIAL** — п. 3 (нет бинарника `rg`);
**BLOCKED** — п. 6 (модель задаётся контроллером). SCOPE-CUT и заглушек (`pass`, `TODO`,
`NotImplementedError`, `except: pass`, фейковых данных вместо вызовов) в новом коде нет.

## Полный список созданных и изменённых файлов

- `harness/tests/test_server_worker.py` — **изменён в этой сессии**: `test_lease_expiry_gives_lost_not_cancel_ack` (строки 358–374), устранена гонка TTL/heartbeat.
- `REPORT.md` — переписан итогами этой сессии.
- `backend/swarmdeck/services/aci_contract.py` — создан ранее в дереве ветки: лимиты, `clip_result`, `probe_bytes`, `decode_bytes`, `search_repeat_verdict`.
- `backend/swarmdeck/agents/actions.py` — изменён ранее: поля лимитов и `offset`, разбор в `parse_action`.
- `backend/swarmdeck/agents/loop.py` — изменён ранее: резка наблюдений, таймауты, счётчик поисков.
- `backend/swarmdeck/agents/service_port.py` — изменён ранее: read/bash/list/search/skills.
- `backend/tests/unit/test_aci_contract.py` — создан ранее: 21 тест.
- `dontdo/imdontdothis.L8-ACI-TOOLS.md` — журнал сессии (общий `imdontdothis.md` не трогался).
- Коммитов, слияний и деплоя в этой сессии не было.

## Точки подключения (файл, функция)

- `harness/tests/test_server_worker.py:358` `test_lease_expiry_gives_lost_not_cancel_ack` — repaired-тест гейта.
- `harness/src/harness/worker_adapter.py:283` `ServerWorker.run_once` — heartbeat-цикл и обработка `LeaseLost`; причина гонки (`loop.py:432` `_stop_requested` до вызова модели).
- `backend/swarmdeck/services/aci_contract.py:45` `ToolLimits`, `:51` `ACTION_LIMITS`, `:105` `effective_limits`, `:117` `clip_result`, `:166` `probe_bytes`, `:191` `search_repeat_verdict`.
- `backend/swarmdeck/agents/actions.py:165` `ReadFile`, `:198` `Bash`, `:208` `ListDir`, `:218` `SearchFiles`, `:279` `parse_action`.
- `backend/swarmdeck/agents/loop.py:391` `_observation_message`, `:717` `_AciPort`, `:744` `_aci_call`, `_execute` (счётчик поисков).
- `backend/swarmdeck/agents/service_port.py:217` `read_file`, `:297` `bash`, `:368` `bash_poll`, `:419` `search_files`.

## Команды проверки и их итог (дословно, с числами)

1. Воспроизведение (до исправления), cwd `harness`, 30 одиночных прогонов: итерация 2 →
   `F [100%]`, `FAILED tests/test_server_worker.py::test_lease_expiry_gives_lost_not_cancel_ack`,
   `1 failed in 10.05s`; причина — `assert False: chat.entered.wait(10)`.
2. Инструментированный прогон `PYTHONPATH=src:../backend:..:tests python /srv/swarm-tmp/harness/dbg_lease.py` →
   `FAIL at iteration 0`, `box {'state': 'lost', 'result': None}`, `queue active {} beats 1`.
3. После исправления, 100 одиночных прогонов repaired-теста → `loop_result=0` (ни одного FAIL).
4. Полный гейт, cwd `harness`, `PYTHONPATH=src … python -m pytest -q tests/` →
   `2084 passed, 3 skipped in 122.23s (0:02:02)`, RC=0.
5. Повтор полного гейта той же командой → `2084 passed, 3 skipped in 124.13s (0:02:04)`, RC=0.
6. Линт из корня: `python -m ruff check backend` → `All checks passed!`, `RUFF_RC=0`;
   `git diff --check` → `DIFF_CHECK_RC=0`.
7. ACI-набор, cwd `backend`, `PYTHONPATH=. … pytest -q tests/unit/test_aci_contract.py` →
   `21 passed in 2.66s`, RC=0.
8. Реальный сценарий `PYTHONPATH=. python /srv/swarm-tmp/harness/l8-aci-real-scenario.py` →
   `READ_10MB {'size': 10485768, 'lines': 1, ..., 'next_offset': 32000, 'page_chars': 4000}`;
   `READ_UTF16 {'size': 54, 'encoding': 'utf-16', ...}`; `READ_BINARY {'magic': 'png', 'binary': True}`;
   `BASH_FAST {'status': 'done', 'exit': 0}`; `BASH_BACKGROUND {'status': 'background', 'exit': 124}`;
   `BASH_HARD_TIMEOUT {'status': 'done', 'exit': 124}`;
   `SEARCH_4 REFUSED search_repeated ACI: поиск 'needle' повторён 4 раз; 4-й и последующие одинаковые поиски заблокированы`.

## Что не вышло и почему

- **PARTIAL — живой ripgrep**: `shutil.which("rg")` в этой среде отсутствует, поиск идёт через
  встроенный сканер с явным limitation. Вызов `rg` проверен subprocess-двойником, не установленным бинарником.
- **BLOCKED — «Поколение 2: own/gpt-6.1-sol»**: выбор модели при перезапуске — действие контроллера;
  в этой сессии env `HARNESS_MODEL=zakapi/hy4-flash`. Следующий шаг — перезапуск контроллером с новым дефолтом.
- **Не перепроверялось в этой сессии**: полный `pytest backend/tests` (в прошлом сеансе был красным
  по унаследованным причинам — 55 ошибок коллекции из-за отсутствующих файлов worktree и внешнего `harness`).
  Эти цифры **не** переносятся как проверка этой сессии; repaired-гейт — harness-прогон, он зелёный (п. 4–5).
- **SCOPE-CUT нет**; тесты не ослаблены (изменена только детерминированность тайминга, все assert'ы сохранены).
- Коммитов, слияний в main/LIVE и деплоя не делал. При требовании разрешения конфликта — коммит только в `autopilot/L8-ACI-TOOLS`.
