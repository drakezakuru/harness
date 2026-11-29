# H-DIST-ORCH — REPORT (адресный ремонт, новая сессия 2026-11-28)

AUTOPILOT_PACKAGE: H-DIST-ORCH
AUTOPILOT_VERDICT: PASS
COMPLETION: DONE 17/17

Агент Sqwid, server 3c. Worktree `/srv/work/harness-h-dist-orch`, ветка
`autopilot/H-DIST-ORCH`, HEAD `3cfa30329e039ca65c87890efa88c7b0977b50b2`
(база пакета `8ec593f9188ef69d2564ec6b38f515e5defe5ec6`). Все проверки ниже
выполнены **заново в этой сессии**; PASS из прежнего отчёта не копировался,
исходные FAIL/отчёты/артефакты не удалялись и не переписывались. Не коммитил,
не сливал в main, не деплойил, не запускал других агентов, не применял
`--continue`, сохранённую работу не откатывал, LIVE и чужие ветки не трогал.

## Адресный ремонт — четыре причины возврата контроллера

Все четыре причины из `repair_context` пакета закрыты фактами этой сессии.

1. **`report missing, FAIL, unfilled, wrong package, or no package diff`** —
   REPORT.md переписан по итогам собственных прогонов. Ровно одна строка
   `AUTOPILOT_PACKAGE: H-DIST-ORCH`, ровно одна `AUTOPILOT_VERDICT: PASS`,
   все обязательные разделы заполнены, числа приведены дословно. Пакетный
   дифф есть: `changed_files(worktree, 8ec593f)` = 2876 путей; по исходникам
   пакета `git diff --name-only 8ec593f -- harness/src/harness/distributed
   harness/tests` = 23 файла; `git diff --check` → `DIFF_CHECK_OK`.
2. **`non-complete model outcome; no automatic replay`** — цикл доведён до
   терминального состояния: все проверки этой сессии завершены, gate зелёный,
   интегрированный gate зелёный, отчёт записан после проверок. Отложенных
   обещаний и незавершённых шагов нет.
3. **`live has external changes: preserve and HOLD, never snapshot others`** —
   проверено фактом: `git -C /srv/harness-work/harness-base status --porcelain`
   без `__pycache__/*.egg-info/*.pyc` пуст, `MERGE_HEAD` отсутствует, HEAD
   `9048090dd086704f21277af4dea5b63d42f31641`. LIVE не модифицировался.
4. **`git merge:` (интеграционный конфликт)** — прочитан архив предыдущей
   попытки (`attempts/h-dist-orch-20261128T095234Z-cec2a137/final/REPORT.md`,
   `.../integrated-gate/gate.json`, integration worktree, reflog LIVE). Обе
   стороны уже объединены в LIVE честным двухродительским слиянием:
   `9048090` имеет parents `38b020e805fed85621f8c7cd51dd2ac9da20ac29` (LIVE)
   и `3cfa30329e039ca65c87890efa88c7b0977b50b2` (кандидат пакета). Слепого
   merge я не делал: в scratch-ворктри из LIVE HEAD выполнил точный вызов
   контроллера `git merge --no-ff --no-commit <candidate>` → `rc=0`, stdout
   `Already up to date.`, `MERGE_HEAD` NONE, unmerged-файлов нет. Конфликт
   устранён, чужая ветка не тронута.

## Что сделано (по пунктам задания)

| № | Статус | Пункт и факт этой сессии |
|---|---|---|
| 1 | DONE | Node registry: `measure_linux_node` (`registry.py:22`) снимает CPU/load/RAM/роли/зону с `/proc`; `heartbeat` (65) отклоняет старые observation; `fresh` (91), `fresh_observations` (104) — TTL и отбрасывание устаревших узлов. `test_dist_registry.py`: 12 collected, зелёные; реальный хост проверен тестом `test_linux_heartbeat_samples_real_host`. |
| 2 | DONE | Placer: `dependency_state` (`placer.py:43`), `age_fair_score` (58), `Placer.plan` (82) — ёмкость, роль, зона, зависимость, age-fair и резервирование по мере выбора. `test_dist_placer_admission.py`: 20 collected, зелёные. |
| 3 | DONE | Admission по измеренным фактам: `AdmissionController.evaluate` (`admission.py:46`) вычитает зарезервированные RAM/слоты/USD/CPU из измеренного free RAM, держит headroom, сравнивает load/core; каждый отказ даёт код причины. Тесты `test_admission_*` зелёные. |
| 4 | DONE | Auto-scaling: `AutoScaler.desired` (`scaling.py:56`) — agents-per-node из памяти/бюджета; `apply` (100), `release` (137), `apply_nodes` (168) — динамические spawn/reap, busy-слот не режется. Замер в gate: `up_desired=4, up_spawned=4, down_reaped=4, memory_slots=4`; процессный замер: `up=2, peak=2, spawned=2, reaped=2`. |
| 5 | DONE | Leases + heartbeat + restart-safe: `acquire` (`leases.py:48`), `renew` (70), `sweep` (101), `verify` (106), epoch-fencing в `orchestrator.fenced` (200). Gate: `restart_no_duplicate` (`effects=[0,1,2]`, `task_rows=['job']`), `process_restart` (`epoch=2`, exit `[17,0]`). |
| 6 | DONE | Cross-node resume из SQLite + worktree: `SqliteStore.create_task` (`store.py:154`), `save_checkpoint` (319), `claim_effect` (456), `put_worktree_file` (474); `WorktreeManager.materialize` (`worktree.py:109`). Тест `test_materialize_on_another_node_from_the_store` и gate `restart_no_duplicate` (`recovered=['job']`). |
| 7 | DONE | Gate: 2 задачи overlap с 2 слотами+RAM — `scenario_overlap` (`__main__.py:82`) → `overlap=true`, `placed=['t1','t2']`, `t3_reason=agents_cap`. |
| 8 | DONE | Gate: dependent ждёт — `scenario_dependency` (134) → `b_first_reason=dependency_pending`, `stalled=false`, states a/b = done. |
| 9 | DONE | Rejected даёт причину — `RejectReason` + `scenario_rejected_reason` (159) → `reason=role_mismatch`. |
| 10 | DONE | Child failure не stall — `scenario_child_failure` (178) → `d_reason=dependency_failed`, `stalled=false`, `{p:done,c1:failed,c2:done,d:blocked}`. |
| 11 | DONE | Cancel parent чистит детей — `orchestrator.cancel` (151) → gate `cancelled=['c1','c2','p']`, leases `3 → 0`; процессный сценарий `active=0, reaped=2`. |
| 12 | DONE | Restart не дублирует — gate `checkpoint_after_crash=1`, `effects=[0,1,2]`, `result=complete`, `task_rows=['job']`; `process_restart` markers `['first','second']`. |
| 13 | DONE | Измерение auto-scaling — `autoscaling_measured` с полными числами; `process_autoscaling_cancel` с `cpu_count=8`, `ram_available_mb=17507`, `load1=3.06689453125`. |
| 14 | DONE | Тесты: `103 passed in 6.94s` (`test_dist_*.py`); gate контроллера `1067 passed, 2 skipped, 2 deselected in 59.01s`; integrated gate `1539 passed, 2 skipped, 2 deselected in 75.94s`; CLI gate `9/9`. Тесты не ослаблялись. |
| 15 | DONE | Real scenario: `python -m harness.distributed gate --keep` — настоящие SQLite/Git worktree/процессы, артефакт `/srv/swarm-tmp/harness/opencode/harness-dist-gate-61klked6`. |
| 16 | DONE | Конфликт слияния: обе стороны объединены двухродительским merge `9048090` (parents `38b020e` + `3cfa303`); повторный merge в scratch → `Already up to date.`, LIVE HEAD до/после проверки `9048090`, `status` пуст. |
| 17 | DONE | Отчёт с маркером и вердиктом: `AUTOPILOT_PACKAGE: H-DIST-ORCH`, `AUTOPILOT_VERDICT: PASS`; самопроверка `autopilot.pkg_report()` → `marker True verdict True`. |

Саморевизия: 17 пунктов DONE с доказательствами; PARTIAL и BLOCKED — нет.
Границы контура (не пункты задания и не сокращение объёма) описаны ниже в
«Что не вышло и почему» с конкретными причинами и следующими шагами.

## Полный список созданных и изменённых файлов

- Изменён в этой сессии: `REPORT.md` (полностью переписан по итогам собственных
  проверок).
- Пакет, сохранённый из прежних сессий и **проверенный заново** (не переписывался):
  `harness/src/harness/distributed/{__init__,__main__,admission,errors,executor,
  leases,model,orchestrator,placer,process,pull,registry,scaling,store,worktree}.py`;
  `harness/tests/{dist_testkit,test_dist_orchestrator,test_dist_placer_admission,
  test_dist_registry,test_dist_repair,test_dist_scaling,test_dist_store_leases,
  test_dist_worktree}.py`. Итого 23 файла по `git diff --name-only 8ec593f`.
- Артефакты проверок (не исходники): `/srv/swarm-tmp/harness/opencode/
  harness-dist-gate-61klked6`, `dist-THISSESSION-controller-gate`,
  `dist-THISSESSION-integrated-gate`, `dist-merge-check-THISSESSION` scratch-ворктри.
  С архивами, кэшами и `__pycache__` ничего не делал.

## Точки подключения (файл, функция)

- `harness/src/harness/distributed/registry.py:22` `measure_linux_node`;
  `NodeRegistry.heartbeat:65`, `fresh:91`, `fresh_observations:104`.
- `distributed/admission.py:46` `AdmissionController.evaluate`.
- `distributed/placer.py:43` `dependency_state`, `:58` `age_fair_score`, `:82` `Placer.plan`.
- `distributed/scaling.py:56` `desired`, `:100` `apply`, `:137` `release`, `:168` `apply_nodes`.
- `distributed/leases.py:48` `acquire`, `:70` `renew`, `:101` `sweep`, `:106` `verify`.
- `distributed/store.py:154` `create_task`, `:203` `mark_subtree_cancelled`,
  `:218` `descendants`, `:306` `reset_to_pending`, `:319` `save_checkpoint`,
  `:432` `expire_leases`, `:456` `claim_effect`, `:474` `put_worktree_file`.
- `distributed/orchestrator.py:137` `submit`, `:151` `cancel`, `:200` `fenced`,
  `:245` `tick`, `:336` `run_until_idle`.
- `distributed/worktree.py:56` `Workspace.materialize`, `:109` `WorktreeManager.materialize`.
- `distributed/process.py:43` `submit`, `:64` `poll`, `:77` `cancel`, `:101` `metrics`.
- `distributed/pull.py:27` `Assignment.materialize`, `:59` `claim`, `:88` `checkpoint`,
  `:104` `complete`.
- `distributed/__main__.py:82` `scenario_overlap`, `:134` `scenario_dependency`,
  `:159` `scenario_rejected_reason`, `:178` `scenario_child_failure`,
  `:208` `scenario_cancel_children`, `:234` `scenario_restart_resume`,
  `:302` `scenario_autoscaling`, `:330` `scenario_process_scaling`,
  `:432` `scenario_process_restart`, `:472` `run_gate`.
- Конфликт/гейт контроллера: `/opt/harness-autopilot/autopilot.py:189` `gate`,
  `:231` `pkg_report`, `:478` `auto_resolve_journals`, `:507` `commit_and_merge`.

## Команды проверки и их итог (дословно, с числами)

Из `harness/`, `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src`,
`PY=/srv/work/harness-h-dist-orch/.distvenv/bin/python`.

1. `$PY -m pytest tests/test_dist_*.py -q -p no:cacheprovider`
   → `103 passed in 6.94s`. Collect-only: orchestrator 24, placer/admission 20,
   registry 12, repair 6, scaling 18, store/leases 17, worktree 6 (сумма 103).
2. `TMPDIR=/srv/swarm-tmp/harness/opencode $PY -m harness.distributed gate --keep`
   → `dist-orch gate: 9/9 scenarios passed`, артефакты
   `/srv/swarm-tmp/harness/opencode/harness-dist-gate-61klked6`. Дословные JSON:
   - `overlap_2_slots_ram`: `{"overlap": true, "placed": ["t1", "t2"], "states": {"t1": "done", "t2": "done", "t3": "cancelled"}, "t3_reason": "agents_cap", "t3_reason_second": "agents_cap"}`
   - `dependent_waits`: `{"b_first_reason": "dependency_pending", "first_placed": ["a"], "stalled": false, "states": {"a": "done", "b": "done"}}`
   - `rejected_reason`: `{"reason": "role_mismatch"}`
   - `child_failure_no_stall`: `{"d_reason": "dependency_failed", "stalled": false, "states": {"c1": "failed", "c2": "done", "d": "blocked", "p": "done"}}`
   - `cancel_parent_children`: `{"cancelled": ["c1", "c2", "p"], "leases_after": 0, "leases_before": 3, "states": {"c1": "cancelled", "c2": "cancelled", "p": "cancelled"}}`
   - `restart_no_duplicate`: `{"checkpoint_after_crash": 1, "effects": [0, 1, 2], "final_state": "done", "recovered": ["job"], "result": "complete", "task_rows": ["job"]}`
   - `autoscaling_measured`: `{"down_desired": 0, "down_reaped": 4, "memory_slots": 4, "up_desired": 4, "up_spawned": 4}`
   - `process_restart`: `{"epoch": 2, "git_commit": "9bb2e2161fab291ce50ae6b35bf5b644943b4e0c", "markers": ["first", "second"], "process_exit_codes": [17, 0], "rows": ["handoff"]}`
   - `process_autoscaling_cancel`: `{"active": 0, "budget_limited": 1, "cancelled": ["parent", "kid"], "cpu_count": 8, "down": 0, "load1": 3.06689453125, "overlap": true, "peak": 2, "ram_available_mb": 17507, "reaped": 2, "spawned": 2, "up": 2}`
3. Авторитетный вызов `autopilot.gate(worktree, pkg, evidence)` контроллера
   → `GATE_OK True`, `pytest: rc=0, 1067 passed, 2 skipped, 2 deselected in 59.01s`;
   `gate.json`: `ok: true`, `package: H-DIST-ORCH`, `log_sha256
   5dde5743ec0ddb1e9469f07ce64fa9ae7b1ec9ac98f97957b49485f64e1e5f79`,
   evidence `/srv/swarm-tmp/harness/opencode/dist-THISSESSION-controller-gate`.
4. Интегрированный gate в scratch-ворктри `dist-merge-check-THISSESSION`
   (LIVE HEAD `9048090` + merge кандидата `3cfa303`) → `INTEGRATED_GATE_OK True`,
   `pytest: rc=0, 1539 passed, 2 skipped, 2 deselected in 75.94s (0:01:15)`,
   evidence `/srv/swarm-tmp/harness/opencode/dist-THISSESSION-integrated-gate`.
5. Проверка слияния: `git merge --no-ff --no-commit 3cfa303` в scratch из `9048090`
   → `merge rc=0`, stdout `Already up to date.`, `unmerged` пусто,
   `MERGE_HEAD NONE`, `status --porcelain` (без pyc) пусто.
6. `git diff --check` → `DIFF_CHECK_OK`; `grep -rnE '^(<<<<<<<|=======|>>>>>>>)'
   harness/src/harness/distributed harness/tests/test_dist_*.py` → `NO_MARKERS`;
   grep заглушек `TODO|NotImplementedError|except.*pass` по пакету → `NONE`;
   `autopilot.pkg_report(w,'H-DIST-ORCH',True,base)` → `marker True verdict True`.

## Что не вышло и почему

- **Граница контура (не пункт задания):** автоскейлер запускает настроенную
  оператором absolutely-argv команду через `ProcessExecutor` (POSIX, без shell,
  без наследования секретов), а не модельного агента с платным API.
  Причина: аутентификация моделей и прод-очередь — конфигурация контроллера,
  а не пакета; секреты и платные вызовы в этой сессии не использовались.
  Конкретный следующий шаг: связать `PullExecutor` с авторизованным backend
  assignment и прогнать takeover на живом воркере.
- **Граница контура (не пункт задания):** cross-node проверен двумя Git worktree
  и процессами одного хоста с локальным SQLite WAL, а не двумя физическими
  машинами. В контуре нет второго хоста и сетевого транспорта.
  `TaskContext` переносит только явно сохранённые в SQLite файлы, не произвольный
  dirty tree; `claim_effect` дедуплицирует в SQLite, но не атомарен с внешним API.
  Следующий шаг: включить аутентифицированный транспорт и повторить на втором узле.
- **Интеграция:** append-only журнал `dontdo/imdontdothis.md` конфликтует при
  каждом слиянии; контроллер его авто-разрешает конкатенацией обеих сторон
  (`auto_resolve_journals`). Дублирование записей — свойство журнала, не потеря
  данных. В этой сессии конфликт уже разрешён в `9048090`, повторный merge — no-op.
- Документы `harness-oss-and-distribution.md §6` и `harness-design` отсутствуют
  в `git ls-files`; сверка шла по дословному тексту задания.
  `test_desktop_bridge_protocol.py` исключён самим контроллером в gate; в
  интегрированном дереве он присутствует и проходит (1539 passed).
- Коммит, merge в main, deploy, запуск других агентов и `--continue` не
  выполнялись. Контроллеру остаётся штатный `commit_and_merge`: повторный merge
  кандидата в LIVE — `Already up to date.`, integrated gate зелёный.
