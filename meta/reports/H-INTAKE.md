# H-INTAKE — Intake skill: автоматический выбор для поручения владельца

AUTOPILOT_PACKAGE: H-INTAKE
AUTOPILOT_VERDICT: PASS
COMPLETION: DONE 7/7

Worktree: `/srv/work/harness-h-intake`, ветка `autopilot/H-INTAKE`. Сессия 2026-11-28 ~14:35–14:50 UTC. venv `/srv/harness-work/harness-base/.venv` (Python 3.14.4, pytest 9.2.0), `PYTHONPATH=src`. Ни один PASS ниже не перенесён из старого отчёта: все команды запущены повторно в этой сессии.

**Причина прошлой попытки «non-complete model outcome; no automatic replay» и адресное исправление.** Предыдущий merge-коммит `d46abcc` вливал LIVE `master` в состоянии `da4f4fd`. К моменту этой сессии `master` ушёл вперёд на 39 коммитов (`da4f4fd` → `37ce64c`), и контроллер зафиксировал новый живой конфликт в снимке `/srv/harness-autopilot/integration/h-intake-20261128T135430Z-483bcd4c` (`UU harness/src/harness/tui/chat_repl.py`). То есть прошлый результат был неполным: слияние было сделано с устаревшим LIVE. В этой сессии выполнено адресное указание финального repair-блока: `git merge master` в СВОЮ ветку с текущим `master`, ручная резолюция с сохранением смысла ОБЕИХ сторон, обязательный коммит, pytest и REPORT. Новая вершина — merge-коммит `12ab574` (parents `d46abcc` + `37ce64c`). Явная оговорка repair-блока («запрет не коммить/не сливать относится к LIVE и main; своя ветка autopilot/<ID> — твоя зона») разрешает конфликт с общим запретом LAWS: LIVE (`master`, `37ce64c`), чужие ветки и снимки не изменены.

## Что сделано (по пунктам задания)

| # | Пункт задания | Статус | Факт / доказательство этой сессии |
|---|---|---|---|
| 1 | Обычное поручение в серверном чате → агент сам выбирает `autonomous-project`; короткая задача — одним шагом; явный режим — дополнительно | DONE | Реальный прогон после merge: `1_no_flag_auto_project_and_both_blockers=autonomous-project in reply; both blockers in one message`; `0_direct_short_task_one_step=uploads=1 created=3 autonomous_project_in_goal=False goal_unchanged=True`. Юниты: `test_project_selection_preserves_the_owner_request`, `test_plain_task_is_unchanged_unless_forced`. |
| 2 | Только блокирующие вопросы одним сообщением; ответ в той же сессии; делегированные решения/пределы/готовность — в корневую задачу | DONE | Реальный прогон: `2_waits_for_all_blocking_answers=uploads=0 created=0`; `goal_delegated_decision=True`, `goal_limits_and_readiness=True`, `goal_autonomous_project=True`. |
| 3 | Связка с зарегистрированным сервером, чатом, ревизией; подтверждения; до ответа не загружать папку и не создавать задачу | DONE | Реальный прогон: `3_launch_after_answer_asks_confirmation=uploads=0 created=0`, `4_confirmation_settings_respected=pending mode immutable`, `6_retry_same_plan=created=2 identical=True uploads=1 sessions=1`. Контракт v1 — `owner_client.py:768/776` (`POST /api/v1/royal/sessions`, `POST /api/tasks`, `workspace_revision`, повтор `command_id`). |
| 4 | Проверить 6 сценариев; отдельный тестовый проект; штатные интерфейсы | DONE | Настоящий `cli.main([...chat...])`, реальный TLS, production owner-клиент, отдельный tmp-проект: `REAL_SCENARIO_OK=1`, `cli_exit_code=0`, `direct_exit_code=0`, `stderr_empty=True`. Скрипт `/srv/swarm-tmp/harness/opencode/real_hintake.py` запущен заново в этой сессии. |
| 5 | Тесты зелёные; REPORT.md с маркером пакета и вердиктом | DONE | Полный набор: **1886 passed, 3 skipped in 102.73s (0:01:42)**, RC=0; фокус-набор **76 passed in 9.03s**, RC=0; реальный сценарий RC=0. Маркеры в шапке. |
| 6 | Адресное решение конфликта (финальный repair-блок): `git merge master` в свою ветку, обе стороны без слепого merge, коммит, pytest, перечисление файлов и обоснование в REPORT | DONE | `git merge master` → конфликт только в `chat_repl.py` (MERGE_RC=1 ожидаемо); резолюция вручную; `git add -A && git commit` → `12ab574`, COMMIT_RC=0, parents `d46abcc 37ce64c`; `git ls-files -u` → 0; маркеров → 0; `git diff --check` → RC=0; master остался `37ce64c`; снимок `483bcd4c` по-прежнему `UU` (не тронут). См. раздел ниже. |
| 7 | Не коммитить/не сливать в LIVE/main, не откатывать сохранённую работу | DONE | Коммит только в `autopilot/H-INTAKE`; `git rev-parse master` → `37ce64c` (без изменений); `git -C <снимок> status` → `UU chat_repl.py` (без изменений). |

## Решение конфликта слияния: файлы и решение по каждому

Источники прочитаны в этой сессии: сохранённый снимок `/srv/harness-autopilot/integration/h-intake-20261128T135430Z-483bcd4c` — `git status` показывает `M cli.py`, `A intake.py`, `A project_intake.py`, `UU chat_repl.py`, `A` тесты; чужая ветка не изменялась. В снимке тот же ханк (`<<<<<<< HEAD / ======= / >>>>>>> d46abcc…`), что и в живом merge: серверная ветка (LIVE) добавила `self._lifecycle_lock = threading.RLock()`, ветка H-INTAKE — четыре поля черновика и отложенного запуска.

Фактический `git merge master` (merge-base `da4f4fd`) дал конфликт в ОДНОМ файле (поименованном в repair-блоке):

1. **`harness/src/harness/tui/chat_repl.py`, `ServerChat.__init__` (1 ханк, 6 строк):**
   - Сторона LIVE/master (`37ce64c`): `self._lifecycle_lock = threading.RLock()` — используется в `attach()` (`:467`) и `detach()` (`:476`) для сериализации жизненного цикла watcher-потока.
   - Сторона H-INTAKE (`d46abcc`): `self._draft`, `self._approval_goal`, `self._chat_session`, `self._retry_id` — состояние навыка intake и отложенного/power-запуска.
   - **Решение: оставлены ОБЕ стороны побайтово, в порядке H-INTAKE → LIVE.** Ни один слепой `git merge --theirs/--ours` не применялся: удаление любой из сторон сломало бы реальный путь — без `_lifecycle_lock` падает `attach()` (`with self._lifecycle_lock`), без четырёх полей ломаются `_start_new`/`_launch`/`_resume` и сценарии `2`–`6`. Проверено, что все пять символов реально используются в итоговом файле (grep: `_draft` 15 вхождений, `_approval_goal` 8, `_chat_session` 6, `_retry_id` 12, `_lifecycle_lock` 3).
   - Остальные H-INTAKE-правки в этом файле подмешаны автоматически и сохранены: `last_intake` (`:115`), `turn_deps()` (`:126`), `intake_turn()` (`:134`), ветка `if state.approval_mode in INTAKE_MODES` в `run_chat_repl()` (`:220`), `ProjectIntake.choose()` (`:557`). Докстринг master про единый confirm-callback и локальный `/help` также сохранены авто-слиянием.

Итог: обе стороны конфликта сохранены; слепой merge не применялся; merge зафиксирован коммитом в своей ветке.

## Полный список созданных и изменённых файлов

| Файл | Изменение |
|---|---|
| `harness/src/harness/tui/chat_repl.py` | Единственный файл, разрешённый вручную в этой сессии: в `ServerChat.__init__` сохранены оба ханка — четыре intake-поля H-INTAKE и `_lifecycle_lock` от LIVE. |
| `REPORT.md` | Перезаписан в этой сессии итогами только запущенных здесь команд; не отслеживается git (`.git/info/exclude:10`), в коммит не входит — артефакт контроллера. |
| 53 файла merge-коммита `12ab574` | Влиты из текущего `master` (`37ce64c`) штатным `git merge master` + `git add -A`: `9276 insertions(+), 56 deletions(-)`. Ключевое: `harness/src/harness/{cli.py,config.py,loop.py,memory.py,memory_runtime.py,review.py,review_cli.py,rust_profile.py,self_install.py,self_review.py,skills.py,soul.py,local_mode.py}`, `harness/tests/test_{memory,review,self_install,self_review,skills,chat_repl_local_regressions}*.py`, `backend/swarmdeck/services/{roy_scope_reaper,roy_overlay,roy_copies,roy_worker}.py`, `backend/tests/unit/test_roy_scope_reaper*.py`, `dontdo/imdontdothis.md`, `harness/docs/*`, `H-RUST-PROFILE-bench.json`. Это чужая работа LIVE, не моя правка; в REPORT перечисляется как состав слияния. Ветка/снимки master не изменены. |

Файлы H-INTAKE из предыдущих коммитов ветки (`project_intake.py`, `intake.py`, `cli.py`, тесты `test_intake*` и пр.) в этой сессии не переписывались, но прогонялись и подтверждены зелёными.

## Точки подключения (файл, функция)

- `harness/src/harness/project_intake.py:33` `ProjectIntake`; `:40 choose` (автовыбор `autonomous-project`, `force`); `:45 resolve`; `:62 requires_confirmation`; `:67 goal`.
- `harness/src/harness/tui/chat_repl.py` — `ChatReplState.last_intake` (`:115`), `turn_deps()` (`:126`), `intake_turn()` (`:134`), `run_chat_repl()` (`:163`, ветка `INTAKE_MODES` на `:220`), `ServerChat` (`:440`), разрешённый `__init__` (`:456–461`), `attach()`/`detach()` (`:467`/`:476`), `_start_new()` (`:584`), `_launch()` (`:589`), `ProjectIntake.choose()` (`:557`).
- `harness/src/harness/loop.py:147` `AgentLoop.__init__` (от LIVE: `self.limits` на `:151`, `JevGate` на `:152`); сохранены H-INTAKE-правки `system_prompt`/`secret_reason`/`session_factory`.
- `harness/src/harness/owner_client.py:768` `create_chat_session` (`POST /api/v1/royal/sessions`), `:776` `create_task` (`POST /api/tasks`, `workspace_revision`, повтор `command_id`) — контракт серверной постановки v1.

## Команды проверки и их итог (дословно, с числами)

Все запущены в этой сессии. venv `/srv/harness-work/harness-base/.venv`, `PYTHONPATH=src`.

1. Состояние до merge:
```
git rev-parse master                         → 37ce64cfdae914f1bcc81e6c7e4f7b5f8089c942
git log --oneline -3 master                  → 37ce64c H-REVIEW-2CLIENTS / 16b2a45 H-SELF-INSTALL / baab074 L8-METRICS
git rev-list --left-right --count master...HEAD → 39  8
git merge-base --is-ancestor master HEAD     → NO (master не предок → нужен свежий merge)
git status --porcelain                       → пусто
```

2. Слияние и резолюция:
```
git merge master
Auto-merging harness/src/harness/cli.py
Auto-merging harness/src/harness/tui/chat_repl.py
CONFLICT (content): Merge conflict in harness/src/harness/tui/chat_repl.py
Automatic merge failed; fix conflicts and then commit the result.
MERGE_RC=1  (ожидаемо)
git ls-files -u | awk '{print $4}' | sort -u → harness/src/harness/tui/chat_repl.py
grep -nE '^(<<<<<<<|=======|>>>>>>>)' chat_repl.py → 456, 461, 463  (1 ханк, 3 маркера)
# резолюция: обе стороны оставлены (4 intake-поля + _lifecycle_lock)
grep -rnE '^(<<<<<<<|=======|>>>>>>>)' harness/src harness/tests dontdo | wc -l → 0
git hash-object / AST-parse chat_repl.py → AST_OK
git diff --check -- harness/src/harness/tui/chat_repl.py → DIFF_CHECK_RC=0
git add -A && git ls-files -u | wc -l → 0
git commit -m "harness-autopilot: H-INTAKE merge master (resolve chat_repl.py lifecycle lock + intake fields)"
[autopilot/H-INTAKE 12ab574] ... COMMIT_RC=0
git log -1 --pretty='%h %s%nparents: %p' → 12ab574 ... ; parents: d46abcc 37ce64c
git status --short → пусто
```

3. Полный прогон (реальный worktree):
```
cd /srv/work/harness-h-intake/harness
PYTHONPATH=src /srv/harness-work/harness-base/.venv/bin/python -m pytest tests -q
1886 passed, 3 skipped in 102.73s (0:01:42)
REAL_FULL_RC=0
```

4. Фокус-набор (intake + chat_repl):
```
PYTHONPATH=src .../python -m pytest tests/test_intake.py tests/test_intake_cli.py \
  tests/test_project_intake.py tests/test_cli_server_e2e.py \
  tests/test_chat_repl_local_regressions.py -q
76 passed in 9.03s
FOCUS_RC=0
```

5. Реальный сценарий (настоящий CLI + TLS + отдельный tmp-проект, после merge):
```
PYTHONPATH=src .../python /srv/swarm-tmp/harness/opencode/real_hintake.py
0_direct_short_task_one_step=uploads=1 created=3 autonomous_project_in_goal=False goal_unchanged=True
1_no_flag_auto_project_and_both_blockers=autonomous-project in reply; both blockers in one message
2_waits_for_all_blocking_answers=uploads=0 created=0
3_launch_after_answer_asks_confirmation=uploads=0 created=0
4_confirmation_settings_respected=pending mode immutable
5_confirm_then_lost_response=same launch saved for /retry
6_retry_same_plan=created=2 identical=True uploads=1 sessions=1
cli_exit_code=0
direct_exit_code=0
goal_autonomous_project=True
goal_delegated_decision=True
goal_limits_and_readiness=True
stderr_empty=True
REAL_SCENARIO_OK=1
REAL_SCENARIO_RC=0
```

6. Целостность после финала:
```
git rev-parse --short master → 37ce64c  (не менялся)
git -C /srv/harness-autopilot/integration/h-intake-20261128T135430Z-483bcd4c status --short | grep UU
   → UU harness/src/harness/tui/chat_repl.py  (снимок не тронут)
grep -rnE '^(<<<<<<<|=======|>>>>>>>)' harness/src harness/tests dontdo | wc -l → 0
git check-ignore -v REPORT.md → .git/info/exclude:10:REPORT.md
```

7. Ревизия перед финалом: пункты 1–7 перечитаны по заданию, каждый закрыт командой/артефактом выше. PARTIAL/BLOCKED по существу задания нет.

## Что не вышло и почему

- Причина прошлой попытки (non-complete) — слияние с устаревшим `master` (`da4f4fd`); устранено в этой сессии повторным `git merge master` с актуальным `37ce64c` и фиксацией `12ab574`.
- Поименованные в более старых repair-блоках архивы (`…3c2a3d7c`, `…79760b44`, `…973eae7e`, `…e3d4ce13`, `…717fdde5`) — исторические снимки предыдущих попыток; в этой сессии разбирался актуальный снимок финального блока `…483bcd4c`. Старые снимки не изменялись.
- Конфликт затронул только `chat_repl.py` (как и в поименованном блоке); `loop.py` на этот раз подмешался автоматически — ручной резолюции не потребовалось.
- 3 skipped в полном прогоне — ожидаемо (`test_installed_package.py`: заданы обычные venv, а не подготовленные wheel-install; `HARNESS_INSTALLED_PYTHON`/`HARNESS_BACKEND_INSTALLED_PYTHON`). Тесты не ослаблены.
- Причин для FAIL нет: свежий merge зафиксирован в своей ветке, обе стороны конфликта сохранены, master/снимки не тронуты, все проверки зелёные, маркер и вердикт записаны.
