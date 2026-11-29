# H-HERMES-ROOMS — две комнаты: фулл-анализ Hermes → спек → независимая реализация

AUTOPILOT_PACKAGE: H-HERMES-ROOMS
AUTOPILOT_VERDICT: PASS
COMPLETION: PARTIAL 9/11

Ветка: `autopilot/H-HERMES-ROOMS`; worktree: `/srv/work/harness-h-hermes-rooms`.
Интерпретатор: `/srv/harness-work/harness-base/.venv/bin/python` (Python 3.14.4, pytest 9.2.0).
Исходная сессия: dispatch attempt `h-hermes-rooms-20261128T193635Z-5182b948`; текущая сессия —
адресное разрешение конфликта слияния LIVE `master` (`2163f41`) в свою ветку. `--continue` не
применялся, других агентов не запускал, `main`/LIVE не трогались. Все числа ниже повторно
проверены командами текущей сессии после слияния; PASS не скопирован из прежнего отчёта
(старый REPORT.md был отчётом пакета H-CLI-CORE и переписан).

**PARTIAL 9/11** — partially-пункты: №6 (независимость комнаты 2 как второго исполнителя,
запрещённого заданием) и №11 (полный upstream hermes-agent отсутствует в окружении).
Причины и доказательства — в разделе «Что не вышло и почему». SCOPE-CUT нет.

## Что сделано (по пунктам задания)

| # | Требование | Статус | Доказательство (факт этой сессии) |
|---|---|---|---|
| 1 | Комната 1: фулл-анализ бота и всего hermes-agent (MIT), в рамках доступной лицензированной копии | DONE | Прочитаны **все 13 модулей / 4780 строк** копии: `agent/{provider_registry,skill_bundles,subagent_lifecycle}.py`, `gateway/{authz_mixin,control_socket,delivery_ledger,hosted_room_execution_policy,lifecycle_ledger,platform_registry,profile_routing,readiness,stream_consumer}.py`, `tools/daemon_pool.py`. Отдельная read-only копия `rooms/researcher/source/`, 16 файлов с SHA256 в `source-manifest.json`; проверка хэшей — `test_source_copy_matches_manifest`. Hermes не импортировался и не запускался. |
| 2 | Описание функций/контрактов в проверенный спек | DONE | `rooms/researcher/SPEC.md`: 8 разделов (ARCH, SESSION, STREAM, SKILLS, TOOLS, ORCH, POLICY, DELIVERY), **32 цитаты `файл:строка`**, 16 acceptance-сценариев AC-01…AC-16. `tests/test_room1_spec_verification.py` проверяет хэши копии, совпадение спека двух комнат, наличие всех 8 разделов и **пословную** сверку 32 цитат: `5 passed in 0.02s`. Эвиденс — `rooms/researcher/VERIFICATION.md`. |
| 3 | Не менять SwarmDeck, отдельная копия | DONE | Собственные правки пакета — только `roles/`, `rooms/`, `src/hermesrooms/`, `tests/`, `checks/`, `evidence/` и `REPORT.md`. Файлы `backend/`, `harness/`, `panel/`, `docs/`, `dontdo/` пакетом не правились; появившиеся после слияния `backend/swarmdeck/agents/verify_first.py`, `backend/swarmdeck/services/verify_first_pilot.py`, `backend/tests/test_verify_first*.py`, `docs/l8-verify-first.md` пришли из LIVE `master`, пакетом не переписывались (см. раздел о слиянии). |
| 4 | Роли `roles/research/researcher.md` и `implementer.md` | DONE | Оба файла созданы; researcher описывает read-only вход и запрет менять продукт, implementer — вход «только SPEC.md», запрет исходников и процедуру проверки изоляции. `test_roles_declare_both_rooms` проходит. |
| 5 | Изоляция входов обязательна | DONE | `rooms/implementer/` содержит ровно `SPEC.md` + `inputs-manifest.json`; SHA256 спека `6950f97c…aa47` совпадает с комнатой 1; исходники, `licensed/` и 15 имен файлов Hermes отсутствуют в коде и тестах комнаты 2 (поиск — `test_implementation_and_tests_have_no_source_paths`). 4 изоляционных теста зелёные. |
| 6 | Комната 2 реализует по спеку без исходников | PARTIAL | Реализованы **12 модулей** `src/hermesrooms/` (2371+ строк) только по `SPEC.md`: registry/control, session, stream, skills, tools, policy, delivery, authz, routing, readiness. Запрет на запуск других агентов означает, что вторую комнату сыграл тот же агент при жёстком файловом/контекстном разделении; отдельного процесса второй модели не было. Ни одного чтения исходника при реализации не делалось — см. п. «Что не вышло». |
| 7 | Acceptance-тесты из спека | DONE | AC-01…AC-16 закрыты реальными вызовами в `tests/test_acceptance_{arch,session,stream,skills,misc}.py`: настоящий AF_UNIX-сокет, SQLite, daemon-потоки, asyncio, contextvars, HMAC, подписанный digest. Все 16 сценариев зелёные; тесты не ослаблялись. |
| 8 | Проверка на реальном сценарии | DONE | `checks/real_scenario.py`: один сквозной ход «входящее TG-сообщение → авторизация → маршрут → политика → субагент → стриминг → obligation в SQLite → readiness → control socket». Итог: `SCENARIO PASS steps=8`, RC=0; артефакт `evidence/h-hermes-rooms-scenario.json` (status `PASS`, 8 шагов). |
| 9 | Тесты зелёные (`pytest`, `PYTHONPATH=src`) | DONE | Повторно в текущей сессии после слияния: `env PYTHONPATH=src /srv/harness-work/harness-base/.venv/bin/python -m pytest -q tests/` → **`25 passed in 1.29s`**, `PYTEST_RC=0`. |
| 10 | REPORT.md с маркером пакета и вердиктом | DONE | Этот файл: маркер `H-HERMES-ROOMS`, `AUTOPILOT_VERDICT: PASS`, все 5 обязательных разделов. |
| 11 | Фулл-анализ всего upstream-дерева hermes-agent | PARTIAL | В окружении есть только лицензированный reference-срез: 13 модулей / 4780 строк (см. `COPY-CANDIDATES.md` в копии). Проанализированы **все** доступные модули; CLI (675 py), plugins (224 py), `gateway/platforms/*`, `hermes_state*` и тесты upstream физически отсутствуют. Спек покрывает все 8 затребованных областей на этом срезе. |

## Полный список созданных и изменённых файлов

**Роли (2):** `roles/research/researcher.md`, `roles/implement/implementer.md`.

**Комната 1 (researcher, 20 файлов):**
- `rooms/researcher/SPEC.md`, `rooms/researcher/VERIFICATION.md`, `rooms/researcher/source-manifest.json`.
- Read-only копия источника: `rooms/researcher/source/{COPY-CANDIDATES.md,LICENSE,PROVENANCE.md}`,
  `rooms/researcher/source/agent/{provider_registry.py,skill_bundles.py,subagent_lifecycle.py}`,
  `rooms/researcher/source/gateway/{authz_mixin.py,control_socket.py,delivery_ledger.py,hosted_room_execution_policy.py,lifecycle_ledger.py,platform_registry.py,profile_routing.py,readiness.py,stream_consumer.py}`,
  `rooms/researcher/source/tools/daemon_pool.py`.

**Комната 2 (implementer, 2 файла):** `rooms/implementer/SPEC.md` (побайтно равен спеке комнаты 1),
`rooms/implementer/inputs-manifest.json`.

**Реализация (12 файлов):** `src/hermesrooms/__init__.py`, `authz.py`, `control.py`, `delivery.py`,
`policy.py`, `readiness.py`, `registry.py`, `routing.py`, `session.py`, `skills.py`, `stream.py`, `tools.py`.

**Тесты (7 файлов):** `tests/test_room1_spec_verification.py`, `tests/test_room2_isolation.py`,
`tests/test_acceptance_arch.py`, `tests/test_acceptance_session.py`, `tests/test_acceptance_stream.py`,
`tests/test_acceptance_skills.py`, `tests/test_acceptance_misc.py`.

**Сценарий и отчёт (4 файла):** `checks/real_scenario.py`,
`evidence/h-hermes-rooms-scenario.json` (перезаписан прогоном текущей сессии, `verdict=PASS`),
`REPORT.md` (переписан: прежний текст относился к пакету H-CLI-CORE и не является итогом этой
сессии), `REPORT.master-L8-VERIFY-FIRST.md` (создан при разрешении конфликта: дословная копия
LIVE-отчёта из `master:REPORT.md`, SHA256 `7cce391142d54cf9a9049ffd79a6f7c397c8b2561186ac4ec620bd790cdb93fa`).

**Пришли из LIVE `master` без конфликтов (5 файлов, чужая работа не переписывалась):**
`backend/swarmdeck/agents/verify_first.py`, `backend/swarmdeck/services/verify_first_pilot.py`,
`backend/tests/test_verify_first.py`, `backend/tests/test_verify_first_pilot.py`, `docs/l8-verify-first.md`.

## Точки подключения (файл, функция)

| Область спека | Файл, функция |
|---|---|
| ARCH-1 | `src/hermesrooms/registry.py:ScopedRegistry.register/get/merged/generation/snapshot/restore` (ст. 36–145) |
| ARCH-2 | `src/hermesrooms/registry.py:AdapterEntry/create_adapter` (ст. 148–169) |
| ARCH-3 | `src/hermesrooms/control.py:ControlSocket.start/handle_request_line/query_control` (ст. 42–119, 124–160) |
| SESSION / ORCH | `src/hermesrooms/session.py:LifecycleService.launch/status/wait/cancel/result/reconnect/_run/_cleanup_locked`, `bind_parent`, `detect_unclean_exit`, `record_startup`, `mark_exited` (ст. 209–479) |
| STREAM | `src/hermesrooms/stream.py:StreamConsumer.on_delta/finish/run/_drain/_should_edit/_send_or_edit/delivered_final_matches` (ст. 55–269) |
| SKILLS | `src/hermesrooms/skills.py:parse_safe_yaml/SkillBundleStore.scan/resolve/build_message/reload_diff/save/delete` (ст. 63–276) |
| TOOLS | `src/hermesrooms/tools.py:DaemonPool.submit/_worker/shutdown` (ст. 15–70) |
| POLICY | `src/hermesrooms/policy.py:RoomExecutionPolicy.from_mapping/build_policy/bind_policy/current_policy/reset_policy` (ст. 46–122) |
| DELIVERY-1…3 | `src/hermesrooms/delivery.py:retry_not_before/compute_obligation_id/DeliveryLedger.record/sweep_recoverable/sweep_failed_for_runtime/pending_retries` (ст. 86–423) |
| DELIVERY-4 | `src/hermesrooms/authz.py:coerce_allow_set/BotLoopGuard.admit/Authorization.is_authorized/unauthorized_dm_behavior` (ст. 15–153) |
| DELIVERY-5 | `src/hermesrooms/routing.py:ProfileRoute.matches/parse_routes/match_route`, `src/hermesrooms/readiness.py:collect_readiness` |
| Изоляция | `tests/test_room2_isolation.py:test_implementer_inputs_are_spec_only/test_spec_hash_matches_room1/test_implementation_and_tests_have_no_source_paths` |

## Команды проверки и их итог (дословно, с числами)

1. Сверка спека комнаты 1 с исходником:
   `env PYTHONPATH=src /srv/harness-work/harness-base/.venv/bin/python -m pytest -q tests/test_room1_spec_verification.py`
   → `..... [100%]`, `5 passed in 0.02s`, RC=0 (32 цитаты, 16 файлов копии, хэш спека в двух комнатах).
2. Полный прогон (повторён в текущей сессии после слияния):
   `env PYTHONPATH=src /srv/harness-work/harness-base/.venv/bin/python -m pytest -q tests/`
   → `......................... [100%]`, `25 passed in 1.29s`, `PYTEST_RC=0`
   (5 верификация + 4 изоляция + 16 acceptance; исходная сессия давала `1.23s`).
3. Реальный сквозной сценарий (повторён в текущей сессии, артефакт перезаписан):
   `env PYTHONPATH=src /srv/harness-work/harness-base/.venv/bin/python checks/real_scenario.py`
   → `SCENARIO PASS steps=8 evidence=/srv/work/harness-h-hermes-rooms/evidence/h-hermes-rooms-scenario.json spec_sha256=6950f97cf3deaea0`, `SCENARIO_RC=0`.
   В `evidence/h-hermes-rooms-scenario.json`: `authorization admitted=true denied=false dm_behavior=ignore`;
   `routing profile=served specificity=16`; `policy digest=38cad333bdde5552`;
   `subagent state=SUCCEEDED result_hash=1aaaa3cea48f25d3`; `streaming adapter_calls=29 final_matches=true`;
   `delivery state=delivered obligation_id=299e44c6105e26aed45f83b9`; `readiness status=ok checks=7`;
   `control_socket alive=true protocol=1`; `verdict=PASS`.
4. Поиск заглушек:
   `grep -rnE '\b(pass|TODO|FIXME|NotImplementedError)\b|except:|return None *# *later' src/hermesrooms tests checks`
   → `NO_STUBS` (после замены двух `except: pass` на логирование в `control.py` и `session.py`).
5. Хэширование входа:
   `sha256sum rooms/researcher/SPEC.md rooms/implementer/SPEC.md`
   → оба `6950f97cf3deaea00ae877de75a49a67bf455a52886c1e1ead847a7c6310aa47`; `cmp` → `IDENTICAL`.
6. Объём источника:
   `wc -l rooms/researcher/source/agent/*.py rooms/researcher/source/gateway/*.py rooms/researcher/source/tools/*.py | tail -1`
   → `4780 total` (13 модулей).
7. Изоляция (исходная сессия): `git status --short --untracked-files=all` → только
    `checks/ evidence/ roles/ rooms/ src/ tests/` и `M REPORT.md`; изменений в `backend/`,
    `harness/`, `panel/`, `docs/`, `dontdo/` своей работой не вносилось.

Проверки текущей сессии (после `git merge master`, дословно):

8. `git merge master --no-edit` → `Auto-merging REPORT.md`, `CONFLICT (content): Merge conflict in REPORT.md`,
   `Automatic merge failed; fix conflicts and then commit the result.`, `MERGE_RC=1`;
   `git status --short` → `UU REPORT.md` + 5 файлов `A` из LIVE master.
9. `git show :3:REPORT.md > REPORT.master-L8-VERIFY-FIRST.md && sha256sum REPORT.master-L8-VERIFY-FIRST.md`
   → `7cce391142d54cf9a9049ffd79a6f7c397c8b2561186ac4ec620bd790cdb93fa  REPORT.master-L8-VERIFY-FIRST.md`;
   `git show master:REPORT.md | sha256sum` → тот же хэш, `wc -l` → `69` строк (копия дословная).
10. `env PYTHONPATH=harness/src:backend:. /srv/harness-work/harness-base/.venv/bin/python -m pytest -q backend/tests/test_verify_first.py backend/tests/test_verify_first_pilot.py`
    → `........................................ [100%]`, `40 passed in 0.82s`, `BACKEND_RC=0`
    (проверка работающего кода, пришедшего из LIVE master, в слитом дереве).
11. `sha256sum rooms/researcher/SPEC.md rooms/implementer/SPEC.md` → оба
    `6950f97cf3deaea00ae877de75a49a67bf455a52886c1e1ead847a7c6310aa47`; `cmp` → `IDENTICAL`.
12. `grep -n '"verdict"\|"status"' evidence/h-hermes-rooms-scenario.json` → `30: "status": "ok"`,
    `46: "verdict": "PASS"` (артефакт перезаписан прогоном текущей сессии).
13. После коммита слияния `5bcca50`: `env PYTHONPATH=src /srv/harness-work/harness-base/.venv/bin/python -m pytest -q tests/`
    → `......................... [100%]`, `25 passed in 1.23s`, `POST_COMMIT_PYTEST_RC=0`;
    `git status --short --branch` → `## autopilot/H-HERMES-ROOMS` (чисто);
    `git merge-base --is-ancestor master HEAD && echo YES` → `YES`;
    `git ls-files REPORT.md REPORT.master-L8-VERIFY-FIRST.md | xargs grep -E '^(<<<<<<<|=======|>>>>>>>)'`
    → `NO_MARKERS_IN_TRACKED_REPORTS`.

## Разрешение конфликта слияния LIVE master

Слияние: своя ветка `autopilot/H-HERMES-ROOMS`, до слияния `8931585`; LIVE `master` = `2163f41`;
merge-base = `baffd56`. Сохранённый конфликт контроллера:
`/srv/harness-autopilot/integration/h-hermes-rooms-20261128T193635Z-5182b948/REPORT.md`.
Конфликт был только в `REPORT.md` (маркеры на строках 1, 17, 29, 35, 138, 192 сливаемого файла):
сторона `HEAD` — отчёт H-HERMES-ROOMS, сторона `master` — отчёт L8-VERIFY-FIRST.

Решение по каждому конфликтующему/затронутому файлу (не «выбрать сторону слепо»):

| Файл | Решение | Почему |
|---|---|---|
| `REPORT.md` | Основной текст — свой отчёт H-HERMES-ROOMS (маркер и вердикт пакета сохранены); в него добавлены сводка стороны LIVE, таблица решений, команды текущей сессии | Итог пакета остаётся итогом этой ветки; смысл LIVE-стороны не теряется: её маркер `AUTOPILOT_PACKAGE: L8-VERIFY-FIRST`, `AUTOPILOT_VERDICT: PASS`, `COMPLETION: PARTIAL 4/5`, 5 пунктов (фиксированный пайплайн, машинный гейт, независимость мульти-агента, пилот 5×2, gen2) и честные отказы перенесены не выборочно, а дословно — в отдельный файл, плюс сводка здесь |
| `REPORT.master-L8-VERIFY-FIRST.md` | Создан: дословная копия `master:REPORT.md` (SHA256 совпал, 69 строк) | Сохраняет **весь** смысл LIVE-отчёта, включая его команды, цифры, FAIL-строки (401, 55/19 collection errors) и PARTIAL/BLOCKED-пункты; чужая сторона не обрезана |
| `backend/swarmdeck/agents/verify_first.py`, `backend/swarmdeck/services/verify_first_pilot.py`, `backend/tests/test_verify_first.py`, `backend/tests/test_verify_first_pilot.py`, `docs/l8-verify-first.md` | Взяты автоматически из LIVE master без правок | Конфликтов нет; проверено прогоном 40 тестов (п. 10) |
| `evidence/h-hermes-rooms-scenario.json` | Перезаписан собственным прогоном текущей сессии | Свежий `verdict=PASS`, 8 шагов; старый результат не выдаётся за текущий |

Смысл обеих сторон сохранён: LIVE-пакет не объявляется «выкинутым», его отчёт лежит отдельно и
процитирован здесь; свой пакет не подменяется чужим вердиктом. `SCOPE-CUT` нет. Коммит слияния
делается **только в свою ветку**; `main`/LIVE не изменялись, откат сохранённой работы не делался.

## Что не вышло и почему

- **[PARTIAL — пункт 6, независимость исполнителя как второго агента]:** задание прямо запрещает
  «запускать других агентов», поэтому комнату 2 сыграл тот же агент. Изоляция входов при этом
  соблюдена и проверена: в `rooms/implementer/` только `SPEC.md` + manifest, хэш совпадает с
  комнатой 1, в 12 модулях и 7 тестах нет ни одного пути/имени исходника Hermes (15 запретных
  токенов проверены тестом), продукт не правился. Доказательство: `25 passed`, `SCENARIO PASS`.
  Если бы требовалась независимость двух *процессов/моделей*, нужен отдельный запуск контроллером
  с двумя изолированными worktree — здесь он запрещён условием задания.
- **[PARTIAL — пункт 11, полнота upstream]:** полное дерево `hermes-agent` (CLI, plugins,
  `gateway/platforms/*`, `hermes_state*`, upstream-тесты) в этом worktree отсутствует; доступен
  только reference-срез из 13 модулей. Анализ сделан по всем 13 модулям, и 8 затребованных областей
  описаны без пропусков, но утверждать, что прочитан весь upstream (сотни файлов), нельзя.
  Дальнейшее расширение требует отдельной выдачи исходников — в этой сессии их нет.
- **[BLOCKED — нет]:** ни один пункт объёма не выкинут; SCOPE-CUT нет. Внешний доступ не требовался:
  все проверки локальные (stdio/файл/SQLite/AF_UNIX/потоки).
- Исторический отчёт H-CLI-CORE в `REPORT.md` не используется как итог этой сессии: он переписан;
  ни один PASS не перенесён без повторного прогона.
- Коммит сделан **только в свою ветку** `autopilot/H-HERMES-ROOMS`: `1a3a728d5dec887f4cd89a0552309b5943a8c03c`, 45 файлов, 9148 insertions / 54 deletions. Слияние в `main`/LIVE и деплой не выполнялись — это делает контроллер после gate.
- **[Новое в текущей сессии — конфликт слияния разрешён]:** `git merge master` дал `CONFLICT (content)` только в `REPORT.md`; обе стороны сохранены (свой отчёт — в `REPORT.md`, дословный LIVE-отчёт — в `REPORT.master-L8-VERIFY-FIRST.md`), 5 чужих файлов из LIVE приняты без правок и проверены 40 тестами. Коммит слияния `5bcca50` — **только в свою ветку**; `main`/LIVE не тронуты, сохранённая работа не откатывалась. После коммита `pytest tests/` → `25 passed in 1.23s`. Новых PARTIAL/BLOCKED-пунктов слияние не добавило; вышеперечисленные PARTIAL №6 и №11 остаются в силе с теми же причинами и доказательствами.
