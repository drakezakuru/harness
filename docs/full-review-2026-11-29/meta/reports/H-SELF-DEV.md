# H-SELF-DEV — Харнесс: цикл само-развития (3 гениев) в конце

AUTOPILOT_PACKAGE: H-SELF-DEV
AUTOPILOT_VERDICT: PASS
COMPLETION: DONE 13/13

Ветка `autopilot/H-SELF-DEV`, worktree `/srv/work/harness-h-self-dev`. Интерпретатор
`/srv/harness-work/harness-base/.venv/bin/python` (Python 3.14.4, pytest 9.2.0, ruff 0.17.6).
Все числа ниже получены командами **этой сессии**; PASS не скопирован из старого отчёта.
`--continue` не применялся, других агентов не запускал, `main`/LIVE не трогал, сохранённую
работа не откатывал. Предыдущий REPORT.md (пакет L8-CODE-ACTION) остаётся в git (`git show
HEAD:REPORT.md`), на диске перезаписан отчётом этого пакета — как и требовалось в задании.

## Что сделано (по пунктам задания)

| # | Требование задания | Статус | Факт (команда / путь / строка / число) |
|---|---|---|---|
| 1 | Цикл запускается только после завершения всех задач харнесса: очередь пуста, все `depends_on` done | DONE | `harness/src/harness/self_dev.py:106` `queue_is_empty()` и `:118` `pending_tasks()`; `SelfDevCycle.should_run()` `:613`, проверка в `run()` `:676`. Непустая очередь → `status="skipped"`, `triggered=False`, причина в `reason`, событий `ideas/round` нет. Тест `test_cycle_does_not_fire_while_queue_is_not_empty`; сценарий `queue_status=skipped`. |
| 2 | Разработчик-идеатор осматривает результаты роя, накидывает ≥5 идей улучшений | DONE | `MIN_IDEAS=5` (`:41`), офлайн-идеатор `heuristic_ideator()` `:506` выводит идею из каждого наблюдения и шаблоны до минимума; проверка числа и уникальности `idea_id` в `run()` `:693`. Промпт роли `idea-architect` передаётся в хук (`:689`). Сценарий: `ideas: 5`; юнит: `ideas_at_least_five=True`. |
| 3 | Выбирает лучшую идею | DONE | Детерминированное правило `impact - cost - risk`, затем `idea_id`: `Idea.score` `:207`, `min(...)` в `run()` `:700`; в журнал пишутся `selected` и полный `ranking`. Сценарий: `selected=idea-00`; юнит `test_best_idea_is_chosen_by_deterministic_score`. |
| 4 | Выбранная идея реализуется через цикл роя | DONE | Хук `implementer` (`SelfDevHooks` `:574`), офлайн-реализация `idea_implementer()` `:546`; артефакт передаётся в `ReviewFlow` `:732`. Сценарий: артефакт `alpha/beta/tail`, оба изменения вошли в `final_code` (digest `40da233b…`). |
| 5 | Два независимых клиента-критика придирчиво оценивают: нравится/не нравится, конкретные правки, оценка 1..10 | DONE | `ClientReview` `:231` (лайки, `dislikes` «цель→замена», `rating` 1..10 с проверкой), `CLIENT_ROLES=("client-ux","client-reliability")` `:47`, привязка слотов `ROLE_TO_SLOT` `:49` к reviewer-потоку `review.py`. Независимость проверяется через `flow.client_view()` в каждом раунде (`:750`); раунд пишет `independence_ok=true`, обе оценки и оба отзыва. Тест `test_two_independent_clients_with_ratings_and_distinct_role_prompts`: два разных промпта, `ratings={"client-ux":9,"client-reliability":8}`. |
| 6 | Разработчик интегрирует фидбек обоих | DONE | `ReviewFlow.feedback()` для обоих слотов + `flow.integrate()` `:758`, `integrate_feedback` из `review.py`. Юнит: `test_both_feedbacks_are_integrated_and_converge_after_second_round` → `ALPHA` и `BETA` в финальном коде; конфликтующие замены не перезаписываются молча, а пишутся в `conflicts` (`test_conflicting_replacements_are_recorded_without_silent_overwrite`). |
| 7 | Bounded до 7 раундов | DONE | `MAX_ROUNDS=7` (`:40`), цикл `for number in range(1, self.max_rounds + 1)` `:735`, событие `bounds` `:782`. Тест `test_cycle_is_bounded_to_seven_rounds`: `rounds_used=7`, `converged=False`, `bounds={"rounds":7,"cap":7,"converged":false}`. Сценарий `bounded_rounds=7`, `bounded_converged=false`. |
| 8 | Затем self-review обновляет skills/base prompt по тому, что сработало/провалилось | DONE | `_review_lessons()` `:795`: два факта (`self-dev: сработало…` / `self-dev: провалилось…`), навык `self-dev-<idea_id>` origin=`learned`, `note_task()` и `SelfReview.run(force=True)`; результат пишется в событие `self_review`. Тест `test_self_review_updates_skills_and_base_prompt`: `performed=true`, `prompt_changed=true`, обе строки в `base-prompt.txt`, навык версии 1. Сценарий: `skill_slug=self-dev-idea-00`, `skill_version=1`, `facts=2`. |
| 9 | Журнал: идеи/выбор/оценки клиентов/обновлённые skills | DONE | `self-dev.jsonl` append-only + `self-dev.json` атомарный снимок: `SelfDevStore` `:367`, `append()` `:441`, `put()` `:474`. Фактический порядок событий сценария: `trigger, ideas, selected, round, round, bounds, self_review, result` (8 событий), каждое с детерминированным `event_id`. |
| 10 | Секреты/destructive guarded; owner-гейт на крупное | DONE | `_guard()` `:643` проверяет `contains_secret`/`looks_like_secret_path`/`DANGEROUS_TEXT` для наблюдений и артефакта; `Idea.__post_init__` `:193` отклоняет секреты в тексте идеи. Owner-gate `:717`: `owner_gate`, маркер в `gate`/`title`, или `impact>=9 and risk>=7` — без `owner_approved=True` жёсткий отказ с событием `owner_gate`. Тесты: `test_secrets_and_destructive_input_are_refused_with_journal`, `test_owner_gate_blocks_until_approved` (3 варианта). Сценарий: `guard_error="guard: observation: секрет или путь к секрету"`. |
| 11 | Тесты оркестрации: trigger при пустой очереди, 2 независимых клиента, bounded, идемпотентность | DONE | `harness/tests/test_self_dev.py` — 24 теста; прогон `24 passed in 1.35s`. Идемпотентность: тот же `cycle_id`+вход возвращает сохранённый результат, число событий не растёт; другой вход — `SelfDevError`. `load_self_dev()` `:834` читает снимок с диска. |
| 12 | Роли прописаны в `roles/`, промпт роли подставляется агенту | DONE | `roles/self-dev/{idea-architect,client-ux,client-reliability,self-dev-loop}.md` (121 строка). `load_role()` `:147` читает файл, проверяет непустоту/размер/секреты; `SelfDevCycle._roles()` `:629` и хук `ideator/implementer/critic` получают конкретный текст промпта. Тест: 4 роли загружены, промпты критиков различны; сценарий хранит SHA256 всех четырёх промптов. |
| 13 | Отчёт с маркером пакета и вердиктом, реальный прогон не только unit-тесты | DONE | Этот `REPORT.md`: `AUTOPILOT_PACKAGE: H-SELF-DEV`, `AUTOPILOT_VERDICT: PASS`. Реальный путь: `checks/self_dev_scenario.py` → `SCENARIO PASS checks=12/12 …`, артефакт `evidence/h-self-dev-scenario.json`. |

**Самопроверка по контракту anti-lazy-v1 (п. 6):** каждый пункт 1–13 помечен DONE с фактом;
PARTIAL и BLOCKED — нет; SCOPE-CUT — нет; заглушек `pass`/`TODO`/`NotImplementedError`/
`except: pass` в новом коде нет; прошлый результат за текущую проверку не выдаётся.

## Полный список созданных и изменённых файлов

**Созданы:**
1. `harness/src/harness/self_dev.py` — 838 строк, оркестратор цикла (модель данных, store, хуки, `SelfDevCycle.run`, self-review).
2. `harness/tests/test_self_dev.py` — 24 теста, ~360 строк.
3. `checks/self_dev_scenario.py` — воспроизводимый реальный прогон, 12 проверок, пишет evidence.
4. `evidence/h-self-dev-scenario.json` — артефакт реального прогона (SHA256 промптов, счётчики, флаги проверок).
5. `roles/self-dev/idea-architect.md` — 32 строки.
6. `roles/self-dev/client-ux.md` — 28 строк.
7. `roles/self-dev/client-reliability.md` — 29 строк.
8. `roles/self-dev/self-dev-loop.md` — 32 строки.

**Изменён:** `REPORT.md` — перезаписан отчётом этой сессии (предыдущая версия доступна в
`git show HEAD:REPORT.md`, файл `REPORT.prev-H-HERMES-ROOMS.md` и `REPORT.master-*` не тронуты).

Не создавались: коммиты в LIVE/main, деплой, новые зависимости, сетевые вызовы.

## Точки подключения (файл, функция)

| Точка | Файл:строка | Назначение |
|---|---|---|
| `queue_is_empty` / `pending_tasks` | `harness/src/harness/self_dev.py:106` / `:118` | триггер «очередь пуста, все `depends_on` done» |
| `load_role` / `SelfDevCycle._roles` | `:147` / `:629` | чтение и подстановка промпта роли |
| `Idea` / `Idea.score` / `heuristic_ideator` | `:180` / `:207` / `:506` | идеи и выбор лучшей |
| `ClientReview` / `normalize_client` | `:231` / `:132` | отзыв критика, шкала 1..10, слоты ux/reliability |
| `SelfDevStore.append` / `.get` / `.put` | `:441` / `:451` / `:474` | журнал `self-dev.jsonl`, снимок `self-dev.json`, дедуп `event_id` |
| `SelfDevCycle.run` | `:653` | весь оркестратор: guard → trigger → ideas → selected → 2 критики → интеграция → bounds → self-review → результат |
| `SelfDevCycle._review_lessons` | `:795` | facts + навык + `SelfReview.run(force=True)` |
| `load_self_dev` | `:834` | чтение результата контроллером |
| `ReviewFlow` (переиспользование) | `harness/src/harness/review.py:480` | два независимых слота, интеграция, защита от перезаписи |
| Хуки `SelfDevHooks` | `harness/src/harness/self_dev.py:574` | точка подключения реальных моделей/агентов контроллером |

## Команды проверки и их итог (дословно, с числами)

Все команды выполнялись в этой сессии из `/srv/work/harness-h-self-dev` (или `harness/`),
интерпретатор `/srv/harness-work/harness-base/.venv/bin/python`.

1. Новые тесты:
   `PYTHONPATH=src /srv/harness-work/harness-base/.venv/bin/python -m pytest tests/test_self_dev.py -q`
   → `........................ [100%]`, `24 passed in 1.35s`, код возврата `0`.
   (Предыдущий прогон до косметики: `24 passed in 1.04s`.)

2. Полный прогон харнесса (после всех правок):
   `PYTHONPATH=src /srv/harness-work/harness-base/.venv/bin/python -m pytest tests -q`
   → `2108 passed, 3 skipped in 131.12s (0:02:11)`, `PYTEST_FULL_RC=0`.
   Лог: `/srv/swarm-tmp/harness/opencode/h-self-dev-pytest-full-final.log`.

3. Ревью существующих соседних тестов (базовый уровень перед изменениями):
   `PYTHONPATH=src … -m pytest tests/test_review.py tests/test_self_review.py -q`
   → `37 passed in 0.86s`, код `0` (подтверждает, что интеграция не ломает старые контракты).

4. Линтер:
   `/srv/harness-work/harness-base/.venv/bin/ruff check src/harness/self_dev.py tests/test_self_dev.py ../checks/self_dev_scenario.py`
   → `All checks passed!`, `RUFF_RC=0`.

5. Реальный сценарий (не unit-тест):
   `PYTHONPATH=harness/src /srv/harness-work/harness-base/.venv/bin/python checks/self_dev_scenario.py`
   → `SCENARIO PASS checks=12/12 rounds=2 bounded=7 guard=yes evidence=/srv/work/harness-h-self-dev/evidence/h-self-dev-scenario.json`, `SCENARIO_RC=0`.
   В `evidence/h-self-dev-scenario.json`: `"all_checks_passed": true`, 12 флагов `true`,
   `journal_total_events: 8`, `facts: 2`, `skill_version: 1`, `guard_error` дословно как выше.

6. Состояние дерева: `git status --short` → 5 новых путей (`self_dev.py`, `test_self_dev.py`,
   `checks/self_dev_scenario.py`, `evidence/h-self-dev-scenario.json`, `roles/self-dev/`) и
  изменён `REPORT.md`; чужие файлы не менялись.

## Что не вышло и почему

- **PARTIAL/BLOCKED — нет.** Все 13 пунктов задания закрыты фактами выше; SCOPE-CUT нет.
- **Ограничение (не дефект приёмки): живые вызовы моделей не делались.** В харнессе нет
  валидного ключа/платного прогона для этой сессии, поэтому агенты подключены через
  `SelfDevHooks`: контроллер подставляет model-backed `ideator/implementer/critic`, а офлайн-
  реализация (`heuristic_ideator`, `idea_implementer`, `deterministic_critic`) делает реальную
  детерминированную работу над наблюдениями/артефактом. Промпты ролей при этом читаются
  с диска и передаются в каждый хук — подстановка роли проверена тестом и сценарием. Реальные
  токены/цены не выдумываются и в отчёт не пишутся.
- **Ограничение (не дефект): self-review обновляет SQLite/файл в temp-каталоге сценария, а не
  боевой `/srv/swarmdeck`.** Публикация/деплой — прерогатива контроллера после gate; агент
  в worktree её не выполнял.
- **Исторические предупреждения pytest** (`PytestDeprecationWarning` pytest-asyncio про
  `asyncio_default_fixture_loop_scope`) не относятся к этому пакету и не скрывались: полный
  прогон зелёный, `3 skipped` — штатные пропуски существующих тестов.
- **Границы:** коммит разрешён только в свою ветку `autopilot/H-SELF-DEV`; `main`/LIVE не
  изменялись, деплой и откат сохранённой работы не выполнялись.
