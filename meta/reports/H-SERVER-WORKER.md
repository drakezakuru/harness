# H-SERVER-WORKER — адресный ремонт серверного worker

AUTOPILOT_PACKAGE: H-SERVER-WORKER
AUTOPILOT_VERDICT: PASS

Проверено в этой сессии в `autopilot/H-SERVER-WORKER` (HEAD `232918a`). Вердикт относится к пакету `harness/src` с фейковой очередью, а не к production-гейту G3. Старый `REPORT.md` заменён; результаты архивных запусков обозначены отдельно.

## Что сделано (по пунктам задания)

1. **DONE — сверены планы и контракт.** `harness/docs/ПЛАНЫ/04-ПЛАН-ФУЛЛ-ХАРНЕСС.md:153–158`, `05-ПЛАН-ДОДЕЛКИ-И-ЗАДАНИЯ-РОЮ.md:157–170`, `harness/docs/КОНТРАКТ-API-WORKER.md:37–94`. `QueuePort` — внутренний порт, а не HTTP/C01 реализация. В дереве уже есть отдельный `backend/swarmdeck/runtime/harness.py::HarnessActuator`, который вызывает общий `run_server_task`, выполняет собственные `prepare`/`begin`/heartbeat и не является реализацией `QueuePort` (см. `:151–237`). Новый контур или прямой доступ к очереди не добавлялся.
2. **DONE — claim, реальная сессия, отчёт.** Сохранён существующий `ServerWorker`: проверка owner/server/run, подготовка проверенной ревизии, `run_server_task`, перенос разрешённых lifecycle-событий, итог с манифестом и расходом вызовов через `QueuePort.complete`. Сквозной тест запускает реальный runtime, пишет `out.txt` и сверяет сохранённый файл, манифест, `session.jsonl` и итог очереди. Очередь и ответы модели фейковые, файловый путь и runtime настоящие.
3. **DONE — исправлены допуск, heartbeat и отмена.** В `run_once` каталог попытки теперь резервируется атомарным `mkdir`; две подачи одной попытки в общий `runs_root` не могут одновременно войти в подготовку. После подготовки снимка, до запуска сессии, worker проверяет lease и отмену. При истечении, отзыве или ошибке транспорта он возвращает `lost`, не отправляя `complete`/`cancel_ack`; подтверждённая отмена до запуска получает ack без сессии. Некорректный или уже истёкший ответ heartbeat не считается продлением. Шесть новых регрессионных случаев; первые три воспроизвели ошибку на исходной реализации.
4. **DONE — проверены пресеты.** Сохранён allowlist `PRESETS` и реализация `run_preset` с дедлайном и кооперативной остановкой. Точечный прогон включает реальный `git status` и реальный subprocess `pytest` с успешным и неуспешным набором.
5. **DONE — сверена интеграция обеих сторон без merge и без съёмки чужого worktree.** Прочитан архив `h-server-worker-20261127T111040Z-0c32a15a/integrated-gate/pytest.log:19–166`: пять отказов approval/prompt и три отказа SQLite session factory (`8 failed, 1240 passed, 2 skipped, 2 deselected in 69.06s (0:01:09)`). Через Git прочитаны diff двух сохранённых интеграционных кандидатов (`7275f18` и `6cd1362`), включая журнал HOLD, изменения `loop.py` и сохранившиеся worker-файлы. `232918a` уже предок чистого `master` `0c6e89e`. Сторона пакета в ветке сохраняет `system_prompt(..., mode)`, проверку секрета и `Deps.session_factory` на run/resume. Сторона LIVE дополнительно сохраняет pre-call budget/child limits, восстановление счётчиков и prompt policy; переносить весь `loop.py` поверх старой базы нельзя без зависимостей `limits`, `children` и других файлов чужого пакета. Поэтому для ревью использован **архив коммита** `0c6e89e`, содержащий обе стороны и оригинальный desktop-контракт, плюс только текущий diff worker и новый тест. Незакоммиченные чужие изменения не читались в снимок и не перезаписывались. Полный прогон без исключений в этом снимке прошёл, включая approval и SQLite.
6. **DONE — устранена причина «missing/unfilled/wrong package/no package diff» для текущей сдачи.** Этот отчёт заполнен результатами текущей сессии, содержит ровно один маркер и вердикт; продуктовый diff `worker_adapter.py` и новый тест присутствуют. Артефакты передаются контроллеру на ревью, без commit, merge, deploy, других агентов или `--continue`.

## Полный список созданных и изменённых файлов

- `harness/src/harness/worker_adapter.py` — изменён: резервирование и проверка допуска, fail-closed для некорректного heartbeat.
- `harness/tests/test_server_worker_admission.py` — создан: истечение и отзыв при подготовке, отмена до старта, конкурентный claim в один каталог, два неверных heartbeat.
- `REPORT.md` — переписан по итогам текущей сессии.

`check_presets.py`, `loop.py`, `safety.py` и прежние worker-тесты — сохранённый код предыдущих коммитов, в этой сессии не менялись. Изолированный снимок для ревью: `/srv/swarm-tmp/harness/opencode/hsw-addressed.8TFPlE`; он вне ветки. Существовавшие на входе `__pycache__/` и `*.egg-info/` не входят в сдачу.

## Точки подключения (файл, функция)

- `harness/src/harness/worker_adapter.py:173` — `QueuePort`; `:283` — `ServerWorker.run_once`; `:434` — `_execute` (пресет или `run_server_task`); `:448` — `_build_result`.
- `harness/src/harness/check_presets.py:32` — `PRESETS`; `:182` — `run_preset`.
- `harness/src/harness/loop.py:57` — `system_prompt`; `:458` — `Deps.session_factory`; `:479,492` — run/resume.
- `harness/tests/test_server_worker.py:242` — сквозной путь от claim до результата; `harness/tests/test_server_worker_admission.py:14,48,75` — новые проверки допуска.

## Команды проверки и их итог (дословно, с числами)

Для команд из `harness/` ниже префикс `P` означает `env PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1 /srv/harness-work/harness-base/.venv/bin/python -m pytest`; Python 3.14.4 / pytest 9.2.0.

| Место и команда | Итог |
|---|---|
| Рабочая ветка до правки: `P -q --timeout=120 tests/` | `1 error in 1.13s`: сбор `test_desktop_bridge_protocol.py` остановлен `FileNotFoundError` по `harness-app/src/shared/bridge-contract.json`. |
| Рабочая ветка до правки: `P -q tests/test_server_worker_admission.py` (первые три случая) | `3 failed in 0.11s` — при потере lease или отмене начиналась сессия. |
| Рабочая ветка: `P -q --timeout=120 tests/test_server_worker*.py` | `52 passed in 6.14s`. |
| Рабочая ветка: `P -q -v tests/test_server_worker.py::test_claim_execute_complete_roundtrip_with_input_revision tests/test_server_worker.py::test_check_preset_pytest_completed_and_failed tests/test_server_worker.py::test_check_preset_git_status_on_input_copy` | `3 passed in 0.83s`. |
| Рабочая ветка: `P -q --timeout=120 tests/ --ignore=tests/test_desktop_bridge_protocol.py` | `1058 passed, 2 skipped in 61.25s (0:01:01)`. |
| Из корня ветки: `env PYTHONPATH=harness/src PYTHONDONTWRITEBYTECODE=1 /srv/harness-work/harness-base/.venv/bin/python -m pytest -q -rs --timeout=120 harness/tests/ --ignore=harness/tests/test_offline_worker.py --ignore=harness/tests/test_persistent_worker.py '--ignore-glob=*test_desktop_bridge_protocol.py' -k 'not cancel_does_not_sync_publish and not cancel_during_heartbeat_finalizer'` | `1008 passed, 2 skipped, 2 deselected in 56.48s` — фильтры гейта из `/opt/harness-autopilot/autopilot.py:197–201`. |
| `harness/` интеграционного снимка: `P -q --timeout=120 tests/` **без исключений** | `1445 passed, 2 skipped in 87.31s (0:01:27)`. |
| `git merge-base --is-ancestor HEAD 0c6e89e` и `git diff --exit-code 6cd1362 0c6e89e -- harness harness-app` | Обе команды `rc=0`, без вывода. |
| `diff -q` для `worker_adapter.py` и `test_server_worker_admission.py` между рабочей веткой и снимком; `git diff --check` | Все `rc=0`, без вывода. |
| Python: вызов `pkg_report(Path.cwd(), "H-SERVER-WORKER", base_commit="HEAD")` с оригинальными функциями `pkg_report` и `changed_files` из `/opt/harness-autopilot/autopilot.py` (загружены через AST без запуска контроллера) | `package_marker=True report_verdict=True`, `rc=0`. |

Снимок собран `git archive 0c6e89e | tar -x -C "$snapshot"`; два проверенных diff наложены через `git apply` только в `$snapshot`. `git -C /srv/harness-work/harness-base status --short --branch` до и после проверки — `## master`, без изменений.

## Что не вышло и почему

- **BLOCKED, только автономный полный прогон старой базы пакета:** в `232918a` нет desktop-контракта. Тест не изменён и не подменён: выполнен с настоящим контрактом в интеграционном снимке, где успешно прошёл весь `tests/`.
- **SCOPE-CUT, production-часть расширенных планов:** регистрация нового C01/PG транспорта, изменения binding/API/ревизий прод-очереди и трансляция tool/JEV событий или двух серверных детей в общий поток не делались: пакет ограничен `harness/src`, контрактом `QueuePort` и фейковой очередью. Существующий `HarnessActuator` не переключался на `ServerWorker`. G3 с живым PostgreSQL, worker recovery и проверкой ресурса на разных узлах не заявлен: локальный `mkdir` защищает один общий `runs_root`, а не заменяет серверный fencing и durable reconciliation. Для G3 место подключения — существующие `HarnessActuator`/`harness_runtime.begin` на отдельном разрешённом стенде.
- **Два штатных skip:** `test_installed_package.py:21`, требуются отдельные `HARNESS_INSTALLED_PYTHON` и `HARNESS_BACKEND_INSTALLED_PYTHON` wheel-install окружения; тесты не ослаблялись. Два deselect гейта покрыты полным интеграционным прогоном.
- **Интеграция и деплой не выполнялись:** текущий патч остаётся в worktree для ревью и gate контроллера. Исторический HOLD не обходился модификацией LIVE.

COMPLETION: DONE 6/6
