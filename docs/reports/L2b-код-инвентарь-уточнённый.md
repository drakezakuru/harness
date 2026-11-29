# L2b — инвентарь кода Harness (уточнённый, 26 возможностей)

Итог: **есть 14 / частично 8 / нет 4** (26 строк). Проверено по коду, код не запускался.

| # | Возможность | Статус | Файл:строка | Тест |
|---|---|---|---|---|
| 1 | Мини-агенты `[model.mini]` | частично | `loop.py:186-191,783`; `config.py:139,203,308`; `cli.py:440-455` | `test_local_fallback.py:97` |
| 2 | Fallback `model.fallback` (локальный) | есть | `config.py:138,203,308`; `model.py:124-162`; `cli.py:440-444`; `loop.py:536-537` | `test_local_fallback.py:63,142,164,187` |
| 3 | Resume `run --resume` | есть | `cli.py:167,618-644`; `loop.py:837-882`; `session.py:92-110` | `test_resume.py:34,68` |
| 4 | Handoff / терминальный статус | есть | `handoff.py:35-36,94-150,259-381` | `test_handoff.py` (36) |
| 5 | Delegation локально | есть | `children.py:15,24,38,53-151`; `loop.py:230-239`; `actions.py:37-38` | `test_loop.py:136,155` |
| 6 | Delegation серверно | есть | `server_children.py:107-330`; `server_runtime.py:330-385` | `test_harness_children_pg.py` (15) |
| 7 | 9 статусов ребёнка | есть | `delegate_safety.py:55-109` | `test_delegate_safety.py:38,59,73` |
| 8 | Публичный handle ребёнка | частично | `delegate_safety.py:186-276`; `harness_children.py:381-397`; `owner_client.py:481-497` | `test_delegate_safety_pg.py:361,375,401` (нет API-теста) |
| 9 | **Cancel ребёнка агентом** | **нет** | `actions.py:26-39` — нет cancel/steer | — |
| 10 | Steer ребёнка (владелец → дерево) | есть | `delegate_safety.py:388-410`; `royal.py:363`; `cli.py:1002` | `test_delegate_safety_pg.py:64,322,343` |
| 11 | Worktree на задачу | частично | `distributed/worktree.py:100-153`; `runtime/harness.py:369` копирует вход, не git-worktree | `test_dist_worktree.py` (6) |
| 12 | Память/профиль | частично | `memory_runtime.py:34-113`; `loop.py:564-571`; только локальный корень | `test_memory_integration.py` |
| 13 | Скиллы skilldex (`skills_kb`) | частично | `skills_kb.py:259-544`; `attach_skills` никем не вызывается | `test_skills_kb.py` (13) |
| 14 | Скиллы процедурные (`SkillBook`) | есть | `skills.py:73-338`; `memory_runtime.py:55-56,91` | `test_memory_learning_accounting.py` |
| 15 | Файловый YAML-загрузчик | частично | `skills/loader.py:202-307` только из строки; `store.py:171-370` — нет чтения каталога | `test_skills.py` |
| 16 | Роли: матрица прав | есть | `capabilities.py:23-190`; `harness_runtime.py:48-50,103-114` | `test_capabilities.py`, `test_roles.py` |
| 17 | **Роли: промпт применяется к запуску** | частично | bundle в БД (`prompts.py:226-286`) → bootstrap (`harness_runtime.py:168-178`), но **не рендерится** в `runtime/harness.py:404-410`; `loop.py:94-119` строит промпт сам | `test_prompts.py`, `test_roles.py` |
| 18 | `model_orchestrator` в проде | **нет** | `model_orchestrator.py:1-533` — только тест | `test_model_orchestrator.py` |
| 19 | `stream.py`: события по детям | **нет** | `src/hermesrooms/stream.py:52-258` — без `child_id` | `test_acceptance_stream.py` |
| 20 | События детей в журнале/SSE | есть | `harness_events.py:60-140`; `royal.py:707-718` | `test_harness_events_pg.py` |
| 21 | Evals: измеримые метрики | частично | `task_metrics.py:1-180`; `kpi.py:128-268`; `verify_first_pilot.py:141` — набора/бенчмарка нет | `test_task_metrics.py` |
| 22 | Autopilot-контроллер | есть | `controller/autopilot.py:266-289,303-360` | — (вне pytest) |
| 23 | Fallback шлюза (сервер) | есть | `gateway/relay.py:137-139,588-593`; `model_fallback.py` | `test_model_fallback.py` |
| 24 | **Fallback серверной модели harness** | **нет** | `server_model.py:36-104` — один `chat` | — |
| 25 | Дети наследуют контекст входа | есть | `tasks.py:1020-1027,1091,1120-1131` | `test_harness_children.py:73` |
| 26 | Публичный result | есть | `api/routes/tasks.py:220`; `harness_results.py:77` | `parity_client.py:139` |

## Точные места встраивания (S/M/L)

1. **Mini (M).** `loop.py:783` — в серверном режиме mini выключен; роль жёстко `researcher` (`loop.py:186`). Встраивать: `loop.py:186,783` + `server_runtime.py:330` + маппинг роль→mini в одном месте.
2. **Публичный handle (M).** `issue_child_handle`/`collect_with_handle`/`verify_handle` готовы, но API-route нет. Добавить рядом с `royal.py:707` + методы в `owner_client.py:520`.
3. **Cancel ребёнка агентом (S/M).** `actions.py:26-39` + `port.py:100-115` + `ChildStrategy`. Серверная реализация уже есть: `delegate_safety.stop_subtree:321`.
4. **Worktree на задачу (L).** Заменить `copy_tree` (`runtime/harness.py:369`) на `WorktreeManager.materialize` + `git_commit` в спеку задачи.
5. **Память серверных детей (M).** Протащить `MemoryConfig` через bootstrap и открывать `MemoryRuntime` в `run_server_task` с общим `db_path`/`user_id`.
6. **skills_kb (M).** Вызвать `attach_skills` (`skills_kb.py:525`) в `AgentLoop.__init__` (`loop.py:190`) и включить `[skills] enabled`.
7. **YAML-нагрузка (S/M).** Добавить `load_skill_sets_from_dir()` в `skills/__init__.py` + прод-потребителя.
8. **Промпт роли (M).** Рендерить `prepared.bootstrap.prompt_bundle` в `runtime/harness.py:400` и передавать префикс в `Deps`/`AgentLoop`.
9. **model_orchestrator (L или удалить).** Подключить как стратегию в `cli.py:446`/`loop.py`, иначе мёртвый код.
10. **stream.py дети (M).** Добавить `child_id` в `_Tick`/`on_tool_progress` (`stream.py:43-52,94`).
11. **Серверный fallback (M).** Обернуть `ServerModel` (`server_model.py:36`) в Fallback-класс с двумя `chat`-бриджами.
12. **Evals (M).** Метрики готовы (`task_metrics.py:178`), нужен фиксированный набор задач.

## Где читаются конфиги/навыки/роли с диска

**Harness:** `config.py:315-350` (TOML + секрет-файл 600); `project.py:27-174` (`harness.toml`, `.harness/project.json`, `.cancelled`, `checkpoint.json`); `memory.py:22` (`memory.sqlite3`); `skills_kb.py:26-28` (`/home/ubuntu/skilldex-all-skills`, `SKILL.md`), `:329-337` (манифест); `skills.py:100` (таблица `skill` в SQLite); `self_dev.py:51,147-162` (`roles/self-dev/*.md`); `soul.py:73-105` (`Persona.from_file`, не используется); `cli.py:1810-1820` (`--skills-dir`).

**Backend:** `config.py:28-38` (env + секреты 600); `core/crypto.py:171-180` (`SWARMDECK_HMAC_KEY_FILE`); `prompts.py:32,281` (сиды `agents/prompts/*.md`); `skills/store.py:177` (`skills-store.json`); `skills/loader.py` (YAML только из строки); `service_port.py:607-639` (`./skills`, `MEMORY.md`); `runtime/harness.py:247-248` (`runs/<task>/attempt-N/work`).

**Controller:** `autopilot.py:19-29` (`/srv/harness-autopilot/{backlog,state}.json`, `preamble.txt`, `LAWS.md`); `:274-289` (`roles/<rel>.md`); `:303-320` (git worktree на пакет).

## 5 главных дыр

1. **Промпты/роли из БД не доезжают до исполнения.** `resolve_bundle` создаёт bundle, кладёт в bootstrap, но `runtime/harness.py:404-410` его не рендерит; `system_prompt` хардкодится в `loop.py:94-119`. Версионирование ролей не влияет на агента.
2. **Навыки не подключены.** `attach_skills`/`SkillKnowledgeBase` не вызываются; YAML-каталоги `harness/skills/**` не читаются никем.
3. **Публичный handle ребёнка не опубликован.** Реализация есть, HTTP-route нет; `set_child_labels` заполняется только тестом.
4. **Память и профиль не наследуются серверными детьми.** `MemoryRuntime` только у локального корня.
5. **Mini и серверный fallback — разные миры.** Mini только для локального `researcher`; серверная модель без fallback; `model_orchestrator` — только тесты.
