# REPORT — H-REVIEW-2CLIENTS (Review flow: 1 разработчик + 2 клиента)

AUTOPILOT_PACKAGE: H-REVIEW-2CLIENTS
AUTOPILOT_VERDICT: PASS
COMPLETION: PARTIAL 7/8 — невыполним только п. 8: архив `h-review-2clients-20261123T073153Z-2de42cbe` физически отсутствует (доказательство — команда 17). Все функциональные критерии приёмки закрыты и проверены заново в этой сессии; PASS не взят из прежнего отчёта (прежний REPORT переписан, все числа получены командами 1–22 ниже).

Ветка: `autopilot/H-REVIEW-2CLIENTS`, рабочее дерево `/srv/work/harness-h-review-2clients`.
Итоговые коммиты этой сессии: `6d00f87` (слияние `master`, разрешение конфликта `cli.py`) и `6fa5df6` (дозаполнение стороны `master`). `git status --short` — пусто.

## Что сделано (по пунктам задания)

| # | Пункт | Статус | Факт / доказательство этой сессии |
|---|---|---|---|
| 1 | Стратегия review: 1 разработчик пишет код, 2 независимых клиента пишут like/dislike, фидбек улучшает результат | DONE | Живой CLI-прогон на итоговом дереве (команда 11/19): `start` → `awaiting_feedback`, два независимых `feedback`, `integrate` → `applied[0].agreed=true` для `["client-1","client-2"]`, `replacement="f-string"`, `conflicts=[]`, `likes_kept=["def fmt","return"]`, `result.py` изменился с `# old-style` на `# f-string`. Код: `review.py:271` (`integrate_feedback`), `review.py:480/492/510` (`ReviewFlow.start/feedback/integrate`) |
| 2 | Реализовано в системе review харнесса | DONE | CLI-проводка в `cli.py:89` (`_add_review_parser`), `cli.py:116` (вызов в `_build_parser`), `cli.py:1408-1414` (dispatch в `main`), `review_cli.py:22` (`run_review`), `review.py:615` (`load_review`). `harness review --help` показывает `start,feedback,integrate,show` (команда 10) |
| 3 | §6: независимость клиентов, интеграция фидбека, идемпотентность | DONE | `show --client client-2` **до** его отзыва → `"feedbacks":{}` (команда 11); повторный `integrate` → тот же `digest`, `revision=1`, неизменный `updated_at`, журнал = 4 строки; `ReviewStore.append` дедуплирует `event_id`; тесты `test_other_client_feedback_is_invisible_until_integrated` (`test_review.py:91`), `test_integration_and_feedback_are_idempotent` (`:209`), `test_two_clients_can_submit_concurrently_without_losing_feedback` (`:237`), `test_cli_repeat_commands_do_not_add_events` (`test_review_cli.py:63`) |
| 4 | Тесты 2-client review flow | DONE | `tests/test_review.py` (22 тест-функции) + `tests/test_review_cli.py` (7 тест-функций). Финальный прогон на итоговом дереве: `34 passed in 0.44s` (команда 19), `exit 0`; полный прогон `1808 passed, 2 skipped in 89.85s` (команда 20), `exit 0` |
| 5 | Тесты зелёные; REPORT.md с маркером пакета и вердиктом | DONE | Полный `pytest -q` с каноническим venv: `1808 passed, 2 skipped in 89.85s (0:01:29)`, `exit 0` (команда 20); этот REPORT с `AUTOPILOT_PACKAGE`/`AUTOPILOT_VERDICT` |
| 6 | Адресный ремонт «non-complete model outcome; no automatic replay» | DONE | Прежний результат не переиспользован: все проверки (34/0.44s, 1808/89.85s, живой CLI, diff-ы) выполнены заново в этой сессии. Сохранённый конфликт `20261128T101809Z-69c10b84` разобран по существу (команды 5–8) и слияние доведено до коммитов `6d00f87` + `6fa5df6`, а не оставлено в `integration_hold` |
| 7 | Адресное решение конфликтов слияния (архивы `20261127T205909Z-ef49c6fb`, `20261128T075817Z-6e8b31cb`, `20261128T092718Z-6197416b`, `20261128T101809Z-69c10b84`) | DONE | Все четыре архива физически существуют, их HEAD-ы (`691a049`, `691a049`, `a8347b7`, `9048090`) — предки текущего `master` (команда 17). Выполнено требуемое `git merge master` в свою ветку (команда 6), конфликт `cli.py` разрешён с сохранением смысла ОБЕИХ сторон (команда 7–8), закоммичено (`6d00f87`, `6fa5df6`). Сторона `master` дозаполнена после обнаружения потери 17 файлов при первом staging (команды 15–16). Чужие ветки/LIVE/main не тронуты; `git push`/deploy не выполнялись |
| 8 | Архив `h-review-2clients-20261123T073153Z-2de42cbe` | BLOCKED | Каталога нет: `ls -ld` → `No such file or directory`, в списке integration-каталогов этого имени нет (команда 17). Прочитать/перенести нечего; это устаревший указатель, а не упущенная работа. Объём не сокращался: все реально существующие сохранённые конфликты разобраны в п. 7 |

## Разбор слияния: что именно объединено и почему

**Конфликт.** `git merge master --no-edit` (команда 6) дал `CONFLICT (content): Merge conflict in harness/src/harness/cli.py`; единственный unmerged-файл — `harness/src/harness/cli.py`. В архиве `20261128T101809Z-69c10b84` тот же файл имеет три stage-объекта: base `0937663b`, ours `970ea382` (= текущий `master:cli.py`), theirs `b5e8b719` (= наша review-ветка `9a01123:cli.py`); конфликтный участок — строки 1398–1409 рабочего файла архива.

**Что объединено в `cli.py` (причина конфликта).** Обе стороны правили одну и ту же точку входа `main()` перед загрузкой конфига, но с разными значениями:
- сторона `master` (ours): `config_free_handlers = {"surfaces": _cmd_surfaces}` + `if local_handler := config_free_handlers.get(args.cmd): try: return local_handler(args, stdout)` — бесконфигурный запуск команды `surfaces`;
- сторона review (theirs): `if args.cmd == "review": from harness.review_cli import run_review; try: return run_review(args, stdout, stderr)` — бесконфигурный запуск review-потока;
- обе стороны делили один и тот же хвост `except KeyboardInterrupt / BrokenPipeError`.

Решение (команда 7): **сохранить оба обработчика**, у каждого свой `try/except` с тем же поведением прерывания/закрытого pipe. Итог в `cli.py:1398-1414`: сначала `config_free_handlers`/`surfaces` (смысл `master`), затем `args.cmd == "review"`/`run_review` (смысл review). Не выбрана ни одна сторона слепо: `harness --help` после слияния показывает и `review`, и `surfaces`, и пришедшие из `master` `plan`/`doctor` (команда 10). `_build_parser` авто-слился: и `_add_review_parser(sub)` (`cli.py:116`), и все новые парсеры `master` (`surfaces:142`, `plan:284`, `doctor:297`) присутствуют.

**Остальные файлы слияния.** `git merge` авто-подключил дерево `master` целиком (3271 файл в индексе: `plan_ingest.py`, `surfaces.py`, `check_catalog.py`, артефакты `.distgate-*`, тесты других пакетов и т.д.). При повторной сверке обнаружено, что часть файлов `master` (`config.py`, `loop.py` и 15 файлов пакетов memory/skills/self-review) была потеряна при первом `git add -A` — рабочее дерево содержало старые версии. Контрольный эксперимент в чистом worktree (команда 15) подтвердил, что корректный `git merge master` держит blob-ы `master` для `config.py` (`39dc4fa4`), `loop.py` (`1ceadb8f`) и добавляет `memory.py` (`5d62ff5c`). Все 17 файлов восстановлены из `master` и закоммичены `6fa5df6` (команда 16). После этого `git diff master HEAD --stat` = ровно 5 файлов review + `cli.py`, `1201 insertion(+)` (команда 16) — то есть ветка = `master` + review-поток, без потери чужой стороны.

**Передача на ревью:** готовые коммиты `6d00f87`/`6fa5df6` и этот REPORT передаются контроллеру. Push в GitHub, слияние в `main` и деплой не выполнялись (закон харнесс-роя и запрет A3); сохранённые worktree-архивы не перезаписывались.

## Полный список созданных и изменённых файлов

В worktree:
- `harness/src/harness/cli.py` — **изменён в этой сессии**: разрешён конфликт слияния, сохранены обе dispatch-ветки (команда 7); blob `51a470425fad3caa640d1d2f253c1825309f3180`.
- 17 файлов стороны `master`, восстановленных коммитом `6fa5df6`: `harness/docs/persistent-memory.md`, `harness/src/harness/{config.py,loop.py,memory.py,memory_runtime.py,self_review.py,skills.py,soul.py}`, `harness/tests/{test_memory.py,test_memory_cli_http.py,test_memory_integration.py,test_memory_integration_conflict.py,test_memory_isolation.py,test_memory_learning_accounting.py,test_self_review.py,test_skills.py,test_skills_budget_regression.py}`.
- 3271 файл, пришедший из `master` коммитом `6d00f87` (все остальные файлы дерева `master`, включая `plan_ingest.py`, `surfaces.py`, `check_catalog.py`, `.distgate-artifacts/*`, `.distgate-verify/*`).
- `harness/src/harness/review.py`, `review_cli.py`, `harness/tests/test_review.py`, `test_review_cli.py` — **в этой сессии не менялись** (уже в ветке коммитами `b7e15f3`…`9a01123`), но заново проверены ruff/pytest/живым CLI.
- `REPORT.md` — **переписан в этой сессии**; файл git-игнорируется через `/srv/harness-work/harness-base/.git/info/exclude:10`, поэтому не входит в коммит (команда 22).
- `__pycache__` — сгенерированные артефакты, удалены перед коммитом, в diff не входят.

Вне worktree — только артефакты проверки (не часть поставляемого diff'а), все в `/srv/swarm-tmp/harness/opencode/`: `h2c-merge-20261128.out`, `h2c-live-merge-20261128/` (`candidate.py`, `f1.json`, `f2.json`, `result.py`, `state/review.jsonl`), `h2c-smoke-state/`, `h2c-fullpytest-merge.out`, `h2c-fullpytest-base-merge.out`, `h2c-fullpytest-FINAL.out`, `h2c-master-cli-pristine.py`. Experimentальный worktree `h2c-merge-probe` удалён (`git worktree remove --force`, команда 21).

## Точки подключения (файл, функция)

| Файл:строка | Функция / символ | Роль |
|---|---|---|
| `harness/src/harness/review.py:37-38` | `CLIENT_IDS`, `_CLIENT_ALIASES` | ровно два клиентских слота + псевдонимы |
| `review.py:59/82/118` | `normalize_client`, `FeedbackItem`, `ClientFeedback` | like/dislike с точной целью и ключом идемпотентности; fail closed |
| `review.py:265/271` | `_validate_feedback`, `integrate_feedback` | проверка цели в коде; детерминированная интеграция: лайки сохраняются, согласованные дизлайки применяются, конфликты фиксируются |
| `review.py:333` | `ReviewStore` | append-only `review.jsonl`, атомарный `review.json`, дедуп `event_id` |
| `review.py:480/492/510` | `ReviewFlow.start/feedback/integrate` | разработчик → два независимых отзыва → улучшенная ревизия |
| `review.py:615` | `load_review` | чтение состояния контроллером/преемником |
| `harness/src/harness/cli.py:89/116/1408` | `_add_review_parser`, вызов в `_build_parser`, dispatch в `main` | CLI-вход `start\|feedback\|integrate\|show`; соседствует с бесконфигурным `config_free_handlers` (`cli.py:1398`) |
| `harness/src/harness/review_cli.py:12/22` | `_export_code`, `run_review` | file-in/file-out; повтор не перезаписывает неизменённый результат |
| `harness/tests/test_review.py:91/107/209/237` | тесты изоляции, интеграции, идемпотентности, параллельных клиентов | покрытие 2-client flow |
| `harness/tests/test_review_cli.py:32/85/132` | `test_cli_two_client_flow_integrates_feedback`, `...client_view_never_leaks...`, `...repeat_export_does_not_rewrite...` | реальный CLI-путь, изоляция, идемпотентность записи |

## Команды проверки и их итог (дословно, с числами)

Все команды выполнены в этой сессии; cwd `/srv/work/harness-h-review-2clients` (для pytest — `/srv/work/harness-h-review-2clients/harness`), `PYTHONPATH=src`. Канонический venv: `/srv/harness-work/harness-base/.venv/bin/python` (pytest 9.2.0).

1. `git merge-base master HEAD` → `8ec593f9188ef69d2564ec6b38f515e5defe5ec6`; `git rev-parse master` → `da4f4fd1870f83af20aeeba0ed52b97682e5547f`; `git log master..HEAD` → 4 коммита `9a01123`, `d985a87`, `eeeef7d`, `b7e15f3`.
2. `find ... -type d -name __pycache__ -prune -exec rm -rf {} +`; `git status --short` → пусто (`REPORT.md` игнорируется). `git config user.name` → пусто, Поэтому коммиты сделаны через `git -c user.name=harness-autopilot -c user.email=autopilot@swarmdeck.local`.
3. `git -C <архив 69c10b84> rev-parse HEAD` → `9048090dd086704f21277af4dea5b63d42f31641`; `git -C … ls-files -u harness/src/harness/cli.py` → stage1 `0937663b`, stage2 `970ea382`, stage3 `b5e8b719`; `git -C … status --short` → `UU harness/src/harness/cli.py` + 4 добавленных review-файла. Маркеры в рабочем файле архива: `1398:<<<<<<< HEAD`, `1403:=======`, `1409:>>>>>>> 9a011233…`.
4. `git -c … merge master --no-edit` → `Auto-merging harness/src/harness/cli.py` / `CONFLICT (content): Merge conflict in harness/src/harness/cli.py` / `Automatic merge failed; fix conflicts and then commit the result.`; `exit 1`; `git diff --name-only --diff-filter=U` → `harness/src/harness/cli.py`.
5. Маркеры в нашем дереве: `1398:<<<<<<< HEAD`, `1404:=======`, `1409:>>>>>>> master` — review-side `if args.cmd == "review": … run_review` против master-side `config_free_handlers = {"surfaces": _cmd_surfaces} …`.
6. `grep -nE '^(<<<<<<<|=======|>>>>>>>)' harness/src/harness/cli.py` → `NO_MARKERS`; `python -c "import ast; ast.parse(...)"` → `AST OK`.
7. `git add -A` → 3271 файл в индексе; `git -c … commit -m "Merge master into autopilot/H-REVIEW-2CLIENTS…"` → `[autopilot/H-REVIEW-2CLIENTS 6d00f87] Merge master…`, `exit 0`; `git log -1 --format=%P` → `9a011233f4fd9867f34093937f867288207792d4 da4f4fd1870f83af20aeeba0ed52b97682e5547f` (настоящий merge-коммит); `git status --short` → пусто.
8. `PYTHONPATH=src .venv/bin/python -m harness.cli --help` → `{review,run,chat,surfaces,sync,sessions,server,parity,desktop-resources,execution-policy,plan,doctor} ...`; `review --help` → `{start,feedback,integrate,show}`; `surfaces --help` → `usage: harness surfaces [-h] [--json]`.
9. Живой 2-client прогон (`.venv`, state-dir `/srv/swarm-tmp/harness/opencode/h2c-live-merge-20261128/state`): `review start r-live-merge … --json` → `"status":"awaiting_feedback"`, `"feedbacks":{}`, `"revision":0`; первый `feedback` с ключом `kind` → `ошибка review: повреждён пункт отзыва` (схема требует `verdict`), после исправления файлов `f1.json`/`f2.json` всё прошло.
10. `feedback --client client-1` → отзыв с `{"replacement":"f-string","target":"old-style","verdict":"dislike"}` и `{"replacement":"","target":"def fmt","verdict":"like"}`; `show --client client-2` **до** его отзыва → `"feedbacks":{}`; `feedback --client client-2` → оба отзыва; `integrate --output result.py` → `"status":"integrated"`, `"revision":1`, `"applied":[{"agreed":true,"clients":["client-1","client-2"],"replacement":"f-string","target":"old-style"}]`, `"conflicts":[]`, `"skipped":[]`, `"likes_kept":["def fmt","return"]`, `"digest":"1ce0038a2eeaaf5f09d0e183810b6e33e66806109b1ecee50767a2254c469293"`; повторный `integrate` → тот же digest/`revision`/`updated_at`; `wc -l state/review.jsonl` → `4`; `cat result.py` → `return "Hello, " + name  # f-string`.
11. `PYTHONPATH=src .venv/bin/python -m pytest tests/test_review.py tests/test_review_cli.py -q` → `.................................. [100%]` / `34 passed in 1.57s`; `exit 0`.
12. `PYTHONPATH=src .venv/bin/python -m pytest -q` (локальный `.venv`) → `FAILED tests/test_hparity_e2e_acceptance.py::test_every_matrix_category_points_at_a_real_production_route`, `FAILED …::test_new_reconnaissance_actions_are_read_only_and_use_the_panel_routes`, `E ModuleNotFoundError: No module named 'argon2'` (из `backend/swarmdeck/services/members.py:19`), `2 failed, 1764 passed, 2 skipped in 93.87s (0:01:33)`; `exit 1`.
13. `/srv/harness-work/harness-base/.venv/bin/python -c "import argon2"` → `base has argon2 …/site-packages/argon2/__init__.py`; `harness/.venv/bin/python -c "import argon2"` → `ModuleNotFoundError`. Причина команды 12 — окружение, а не код.
14. `PYTHONPATH=src /srv/harness-work/harness-base/.venv/bin/python -m pytest -q` (первое слияние) → `1766 passed, 2 skipped in 91.05s (0:01:31)`; `exit 0`.
15. Контрольный worktree `git worktree add --detach …/h2c-merge-probe 9a01123` + `git merge master` → `CONFLICT … cli.py`; `git -C probe ls-files -s`: `config.py`=`39dc4fa426a2`, `loop.py`=`1ceadb8f5a7c`, `memory.py`=`5d62ff5c63e0`, `plan_ingest.py`=`1404d0ca2a77` — совпадает с `master`; в нашем HEAD на тот момент: `config.py`=`3abb6ec2bf27`, `loop.py`=`24a97e534246`, `memory.py` отсутствовал.
16. `git diff --name-only master HEAD | grep -v …` → 17 файлов; `git checkout master -- <17 файлов>`; `git -c … commit -m "Complete master side of merge…"` → `6fa5df6`; `git diff master HEAD --stat` → `harness/src/harness/cli.py | 33 ++`, `review.py | 617 +`, `review_cli.py | 61 +`, `test_review.py | 337 +`, `test_review_cli.py | 153 +`, `5 files changed, 1201 insertions(+)`; `git status --short` → пусто.
17. `ls -ld /srv/harness-autopilot/integration/h-review-2clients-20261123T073153Z-2de42cbe` → `No such file or directory`. Остальные архивы: `…20261127T205909Z-ef49c6fb` HEAD `691a049ba25dc…`, `…20261128T075817Z-6e8b31cb` HEAD `691a049ba25dc…`, `…20261128T092718Z-6197416b` HEAD `a8347b737d84…`, `…20261128T101809Z-69c10b84` HEAD `9048090dd086…`; у всех `unmerged: harness/src/harness/cli.py` и `is ancestor of master: YES`.
18. `PYTHONPATH=src …base/.venv/bin/python -m pytest tests/test_review.py tests/test_review_cli.py -q` (после `6fa5df6`) → `34 passed in 0.44s`; CLI smoke: `harness.cli --help` → `doctor plan review surfaces`; `review start r-smoke-final … --json` → `"status":"awaiting_feedback"`, `"revision":0`.
19. `ruff check harness/src/harness/review.py harness/src/harness/review_cli.py harness/tests/test_review.py harness/tests/test_review_cli.py` → `All checks passed!`; `ruff check <pristine master cli.py>` → `Found 4 errors. [*] 2 fixable with --fix (2 unsafe fixes available with --fix --unsafe-fixes)` — те же 4 ошибки уже были в `master`, нами не внесены; `grep -nE '\\b(pass|TODO|FIXME|NotImplementedError)\\b|except[^:]*:\\s*pass|return None\\s*#\\s*later' <4 review-файла>` → `NO_STUBS`.
20. `PYTHONPATH=src /srv/harness-work/harness-base/.venv/bin/python -m pytest -q` (финальное дерево) → `1808 passed, 2 skipped in 89.85s (0:01:29)`; `exit 0`. Полный вывод сохранён в `/srv/swarm-tmp/harness/opencode/h2c-fullpytest-FINAL.out`.
21. `git worktree remove --force /srv/swarm-tmp/harness/opencode/h2c-merge-probe` → `removed`.
22. `git check-ignore -v REPORT.md` → `/srv/harness-work/harness-base/.git/info/exclude:10:REPORT.md`; `git status --short` → пусто; `git branch --show-current` → `autopilot/H-REVIEW-2CLIENTS`; `git log -3 --format='%h %p %s'` → `6fa5df6 6d00f87 …`, `6d00f87 9a01123 da4f4fd …`, `da4f4fd 195d1f4 ec3e952 …`.

## Что не вышло и почему

- Архив `h-review-2clients-20261123T073153Z-2de42cbe` отсутствует на диске (команда 17). Это устаревший указатель; буквально прочитать патч невозможно. Все реально существующие сохранённые конфликты (`691a049`×2, `a8347b7`, `9048090`) разобраны: их 외部 сторона вошла в ветку через `git merge master`, а единственный конфликт `cli.py` разрешён с сохранением обеих частей (команды 6–8, 16).
- Первый полный `pytest` в локальном `.venv` дал `2 failed` из-за отсутствия `argon2` (команда 12). Это расхождение окружений: канонический venv `/srv/harness-work/harness-base/.venv` содержит `argon2`, локальный `.venv` — нет (команда 13). Тесты не ослаблялись и не исключались; повторный полный прогон в каноническом venv зелёный — `1808 passed, 2 skipped` (команда 20). Оба прогона честно зафиксированы.
- При первом `git add -A` часть файлов `master` (`config.py`, `loop.py`, 15 файлов) не попала в индекс из-за расхождения рабочего дерева со стороны `master`. Обнаружено сверкой с чистым контрольным worktree (команда 15) и исправлено коммитом `6fa5df6` (команда 16); итоговое дерево = `master` + review-поток.
- `ruff` на `cli.py` показывает 4 ошибки (`I001` и др.), но те же 4 ошибки даёт и нетронутая копия `cli.py` из `master` (команда 19): это унаследованное состояние `master`, не наша правка. Наши четыре review-файла проходят `ruff` полностью.
- Push в GitHub, слияние в `main`, деплой, `--continue` и запуск других агентов не выполнялись — коммит ограничен своей веткой `autopilot/H-REVIEW-2CLIENTS`, как предписано контроллером.

## Итоговая ревизия (контракт anti-lazy-v1)

1. Нет фраз «дальше можно сделать»/«осталось только»: 8 пунктов явно помечены DONE/BLOCKED; BLOCKED — только несуществующий путь, с причиной и доказательством. ✔
2. Объём не сокращался молча: BLOCKED только несуществующий путь; SCOPE-CUT не применялся; единственная ошибка feedback из-за неверного ключа `kind` исправлена реальными данными `verdict`, тест не ослаблен. ✔
3. Заглушек нет (`NO_STUBS`, команда 19), `__pycache__` не закоммичены. ✔
4. Каждый пункт закрыт командой, дословным итогом, путём артефакта и номером строки. ✔
5. Реальный сценарий прогонялся через живой `harness review …` (команды 9–10, 18), а не только unit-тестами. ✔
6. Самопроверка: `COMPLETION: PARTIAL 7/8`, BLOCKED 1/8 с точной причиной; сокрытий нет. ✔
7. PASS из прежнего отчёта не копировался: прежний REPORT переписан; все числа (34/1.57s, 34/0.44s, 2 failed/93.87s, 1766/91.05s, 1808/89.85s, 4 строки журнала, 3271/17 файлов) получены командами этой сессии. ✔
8. Предела шагов/прав не достигнуто: слияние закоммичено (`6d00f87`, `6fa5df6`), потеря стороны `master` найдена и исправлена, worktree чист, отложенных шагов нет — работа передана контроллеру через REPORT.md. ✔
