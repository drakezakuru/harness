# 01 — Планы Harness/SwarmDeck и их статусы

Срез: 2026-11-29. Зона: `harness-docs/{product,harness}`, `ОСТАТОК-HARNESS.md`, `harness/meta/{backlog.json,state.json,reports/*}`. Код: `harness/code` (git master, HEAD `359d5ab`, снапшот-коммиты `4130393`, `359d5ab`).

## 0. Сводка

- Планов: **15** (12 действующих + 3 архивных) + 5 контрактов + 7 техописаний.
- Пакетов/отчётов/записей state: **37/37/37**, расхождений по ID нет. 6 199 dispatch, 365 attempts.
- Вердикты: **37/37 PASS**, но **18 PASS с COMPLETION: PARTIAL**, ещё 1 (L8-REAPER) — PASS с PARTIAL+BLOCKED.
- Незакрытых пунктов: **53**.

## 1. Все планы (свежие → старые)

| # | План | Дата | О чём | Статус |
|---|---|---|---|---|
| 1 | `ОСТАТОК-HARNESS.md` | 29.11 | 5 приоритетов + что работает | Открыт полностью — актуальная очередь |
| 2 | `harness/ПЛАНЫ/H-SCAN-HARNESSES-ВНЕДРЕНИЕ.md` | 28.11 | 15 задач в 3 этапа | Внедрено 2 из 15 (п.6 mini, п.11 code-as-action), 1 частично |
| 3 | `product/H-SCAN-HARNESSES-ОБЗОР-2026-11-28.md` | 28.11 | Исследование 11 харнессов | Реализовано (H-SCAN-HARNESSES 7/7) |
| 4 | `harness/ПРОФИЛЬ-СУПЕРВИЗОРА-RUST.md` | 28.11 | Rust-прототип, adopt/exit | Реализовано, решение **exit** |
| 5 | `harness/ПАРИТЕТ-МАТРИЦА-E2E-2026-11-23.md` | 23.11 | 9 строк паритета, 4 E2E | Частично: живой E2E не делался |
| 6 | `product/гайды/ГАЙД-ПЛОТНЫЙ-РЕЖИМ.md` | 21.11 | L8-DENSE, 100 задач | Реализовано (5 прогонов, 100/100) |
| 7 | `product/гайды/ГАЙД-ЛИМИТЫ-ВОРКЕРА-ENV.md` | 21.11 | `SWARMDECK_ROY_*` | Реализовано (пакет PARTIAL 9/12) |
| 8 | `product/l8-{code-action,verify-first,budget-pre}.md` | 11 | Техописания L8 | Код есть, пакеты PARTIAL |
| 9 | `harness/ПЛАНЫ/10-КОНТЕКСТ-2026-10-23.md` | 23.10 | Handoff автопилота | Заменён; 2 этапа из 12 приняты |
| 10 | `harness/ПЛАНЫ/08-АВТОПИЛОТ-2026-10-22.md` | 22.10 | Очередь 12 этапов | Частично/устарел |
| 11 | `harness/ПЛАНЫ/05-ПЛАН-ДОДЕЛКИ.md` | 22.10 | Этапы 0–9, гейты G0–G9 | G0–G2 закрыты; G3/G8/G9 нет |
| 12 | `harness/ПЛАНЫ/04-ПЛАН-ФУЛЛ-ХАРНЕСС.md` | 22.10 | CLI + Electron + worker + паритет | A DONE, B DONE с оговорками, C/D/E частично |
| 13 | `harness/ПЛАНЫ/03-PERSISTENT-BINDINGS.md` | 22.10 | `harness_binding_v1` | Реализовано (222 passed); PG/JSONB не проверены |
| 14 | `harness/ПЛАНЫ/01-СТРУКТУРА-ПРОЕКТА.md` | окт | Карта файлов | Актуальна |
| 15 | `harness/ПЛАНЫ/00-ОБЗОР.md` | 22.10 | Этапы 1–6 | 1–3b реализованы; 4–6 открыты |
| 16 | `harness/ИДЕИ/ПРИНЯТЫЕ-ИДЕИ.md` | окт | 32 идеи | План, не трекер |
| 17 | `harness/ИСТОЧНИКИ-ИДЕЙ.md` | окт | Происхождение идей | Справочник |
| 18 | `harness/КОНТРАКТ-ПОВЕДЕНИЯ.md` | 22.10 | Канон поведения (T-31…T-38) | Действует |
| 19 | `harness/КОНТРАКТ-API-WORKER.md` | 22.10 | Маппинг Task/Run/Lease | Действует; §5 не закрыт |
| 20 | `harness/КОНТРАКТ-СЕРВЕРНОЙ-ИНТЕГРАЦИИ-v1.md` | 22.10 | Серверный API v1 | Действует |
| 21–23 | `harness/архив/уборка-2026-10-23/ПЛАНЫ/06,07,09` | 22.10 | Волна 1, волна 2, handoff | **Отменены** |

## 2. Статус по пунктам планов

| Пункт | Где | Статус | Доказательство |
|---|---|---|---|
| Этап 1 — наблюдаемость | `00-ОБЗОР.md` §6 | Реализовано | `observability.py`, 8 passed (117) |
| Этап 2 — profile/preview | там же | Реализовано | `profile.py`, `sync_preview.py`, 62/179 passed |
| Этап 3 — offline worker | там же | Реализовано (fake) | `offline_worker.py`, 200 passed; production-адаптера нет |
| Этап 3b — bindings | `03-PERSISTENT-BINDINGS.md` | Реализовано | `harness_bindings.py`, 222 passed |
| Этапы 4–6 | `00-ОБЗОР.md` §5 | Частично/нет | Транспорт H-TRANSPORT-SYNC, UI PARTIAL, живой приёмки нет |
| 04-A транспорт | `04-ПЛАН` §5 | Реализовано | 2058 passed, реальный loopback sshd/rsync |
| 04-B CLI | там же | Реализовано с оговорками | H-CLI-CORE 8/8, H-CLI-FIRST 9/10, H-CLI-INTERACTIVE 15/15 |
| 04-C worker | там же | Частично | SCOPE-CUT: production C01/PG, events, 2 серверных ребёнка, Actuator |
| 04-D Electron | там же | Частично | GUI не подтверждён (нет Xvfb/DISPLAY) |
| 04-E паритет | там же | Частично | 9/9 строк тестами, живой прогон не делался |
| 05-G0–G2 | `05-ПЛАН` §5 | Закрыты | integration-v2 466 passed |
| 05-G3–G9 | там же | Не закрыты | см. пп. 6–12 |
| 08-очередь 12 | `08-АВТОПИЛОТ` | Отменена | `10-КОНТЕКСТ`: 2/12 |
| H-SCAN п.1 handle в DaemonPool | `H-SCAN…ВНЕДРЕНИЕ` | Частично | `session.py:254,298,305,319,331,340`; `tools.py` только submit/shutdown |
| H-SCAN п.2 stream.subagents | там же | Нет | в `stream.py` событий `subagent.*` нет |
| H-SCAN п.3 allow/ask/deny | там же | Нет | `policy.py` без третьего эффекта |
| H-SCAN п.4 профили прав | там же | Нет | профилей нет |
| H-SCAN п.5 финальный ход | там же | Частично | `loop.py:388 _finish`; снятия инструментов нет |
| H-SCAN п.6 mini для research | там же | **Реализовано** | `loop.py:186-187`, `config.py:139,308`, `cli.py:455` |
| H-SCAN п.7 worktree детей | там же | Частично | только `distributed/worktree.py` (исполнители) |
| H-SCAN п.8 step-ledger | там же | Частично | checkpoint.json есть, пошагового ledger нет |
| H-SCAN п.9 write_todos | там же | Нет | grep пуст |
| H-SCAN п.10 progressive skills | там же | Частично | индекс есть (`skills.py:137-146`), ленивой загрузки нет |
| H-SCAN п.11 code-as-action | там же | **Реализовано** | пилот 1.0 vs 4.0 шага |
| H-SCAN п.12–15 | там же | Нет/частично | память есть, FTS нет; self-learning/teams/cron нет |

## 3. Сверка 37 пакетов

| ID | COMPLETION | PASS↔PARTIAL | Доказательство |
|---|---|---|---|
| L10-DELEGATE-SAFETY | PARTIAL 12/16 | да | `:6`; 19 collection-ошибок, 4 архива |
| L8-REAPER | DONE 6/8, PARTIAL 1/8, BLOCKED 1/8 | да | `:6`; две миграции `0097` |
| L8-ROY-ENV | PARTIAL 9/12 | да | `:275` |
| L8-ROY-OVERLAY | PARTIAL 9/11 | да | `:6` |
| H-CLI-CORE | DONE 8/8 | нет | 1940 passed |
| H-SERVER-WORKER | DONE 6/6 (+2 SCOPE-CUT) | частично | `:58`, §53-54 |
| H-REVISIONS | PARTIAL 15/16 | да | архив `…3a300b35` |
| L8-ACI-TOOLS | PARTIAL 6/7 | да | нет `rg`, gen2 |
| L8-OWN-HARNESS | DONE 5/5 | нет | |
| L8-PATCH | PARTIAL 5/6 | да | п.6 gen2 |
| L8-CODE-ACTION | PARTIAL 5/6 | да | п.5 перезапуск |
| L8-VERIFY-FIRST | PARTIAL 4/5 | да | живой пилот 401 |
| L8-METRICS | PARTIAL 10/12 | да | архив `…f2b5011b` |
| L8-BUDGET-PRE | PARTIAL 11/13 | да | 2 BLOCKED |
| L8-FENCING | PARTIAL 4/5 | да | п.5 BLOCKED |
| L9-HERMES-DELIVERY | DONE 7/7 | нет | |
| H-TRANSPORT-SYNC | DONE 10/10 | нет | 2058 passed |
| H-SUBAGENT-TREE | DONE 9/9 (+1 PARTIAL вне объёма) | да | `:107` |
| H-CLI-INTERACTIVE | DONE 15/15 (+2 PARTIAL вне объёма) | да | `:12` |
| H-SERVER-CONTROL | PARTIAL 12/13 | да | архив `…535f1b49` |
| H-DESKTOP-UI | PARTIAL 9/10 | да | нет Xvfb |
| H-SELF-INSTALL | DONE 11/11 | нет | |
| H-CLI-FIRST | PARTIAL 9/10 | да | строка COMPLETION разорвана |
| H-DIST-ORCH | DONE 17/17 | нет | |
| H-RUST-PROFILE | DONE 19/19 | нет | adopt=exit |
| H-INTAKE | DONE 7/7 | нет | |
| H-MEMORY | DONE 9/9 | нет | |
| H-HANDOFF | DONE 12/12 | нет | |
| H-HEARTBEAT | PARTIAL 7/8 | да | архив отсутствует |
| H-BREAKAGE | DONE 5/5 | нет | |
| H-REVIEW-2CLIENTS | PARTIAL 7/8 | да | |
| H-SELF-DEV | DONE 13/13 | нет | |
| H-HERMES-ROOMS | PARTIAL 9/11 | да | |
| H-SCAN-HARNESSES | DONE 7/7 | нет | backlog.json удалён |
| RS-BACKLOG-LINT | PARTIAL 10/12 | да | promptfoo/CrewAI нет |
| RS-MERGE-QUEUE | DONE 8/8 (+2 оговорки) | нет | |
| RS-RECEIPTS | DONE 10/10 | нет | |

Приёмки: первая `2026-11-27T20:44:26Z`, последняя `2026-11-29T00:32:24Z` (H-SELF-DEV).

## 4. Что осталось (53 пункта)

**`ОСТАТОК-HARNESS` (1–5):**
1. Ограниченное ожидание/повтор обеих моделей, остановка по отмене/дедлайну/401/бюджету.
2. Универсальный автономный режим (авто-intake, один блок вопросов).
3. Возобновление серверной задачи после падения исполнителя на стенде.
4. Серверные дети + общий бюджет на стенде, профиль короткого чтения.
5. Понятный прогресс в CLI/TUI (фазы, причины ожидания).

**Планы 04/05 (6–12):**
6. Production-транспорт C01/PG, привязка bindings к узлу (`H-SERVER-WORKER.md:53-54`).
7. Трансляция tool/JEV-событий и двух серверных детей в общий поток.
8. Переключение `HarnessActuator` на `ServerWorker`.
9. G3: живой PG-стенд, worker recovery, fencing на разных узлах.
10. G8: визуальный запуск Electron на дисплее.
11. G9: живой паритет panel ↔ Electron ↔ CLI на реальной модели.
12. Физический quiescence/steer-ack end-to-end.

**H-SCAN-внедрение (13–25):**
13. `stream.subagents`. 14. allow/ask/deny last-match-wins. 15. Профили прав. 16. Формализовать бюджет шагов + финальный ход. 17. Worktree-изоляция детей. 18. Step-ledger. 19. `write_todos`. 20. Progressive disclosure (тело по требованию). 21. Замкнутый цикл самообучения. 22. FTS по сессиям. 23. Агент-команды. 24. Cron + delivery-ledger. 25. Async-дескрипторы в `DaemonPool`.

**Отсутствующие архивы конфликтов (26–37):**
26. `h-heartbeat…05cc559b`. 27. `h-server-control…535f1b49`. 28. `h-revisions…3a300b35`. 29. `h-review-2clients…2de42cbe`. 30. H-CLI-FIRST архив. 31. `l8-budget-pre…29c057b6`. 32. Пустой «git merge:». 33. `l8-metrics…f2b5011b`. 34. L8-ROY-OVERLAY 20261122. 35. L8-ROY-ENV `…5b0d494d`. 36. L8-REAPER `86dbdcf4`, `fce0552e`, `44bec503`. 37. L10 четыре архива + `licensed/hermes-reverse/repo`.

**Окружение/контроллер (38–53):**
38. Полный `pytest backend/tests` — 19 collection-ошибок (нет `deploy/dev-swarm/*`). 39. promptfoo нет. 40. CrewAI нет. 41. Живой `rg` нет. 42. Перезапуск gen2 на `own/gpt-6.1-sol` — прерогатива контроллера. 43. L8-VERIFY-FIRST живой пилот 401. 44. Xvfb/DISPLAY нет. 45. Тяжёлый e2e «диспетчер → корень → дети». 46. Живой серверный REPL. 47. Автопорождение детей корнем. 48. RS-MERGE-QUEUE буквальная проверка в LIVE. 49. `evidence/H-SCAN-HARNESSES-backlog.json` удалён. 50. Лицензия OpenCode не подтверждена. 51. Финальный прогон + установленная сборка вне checkout. 52. PG JSONB/row locks/actuator не проверены. 53. Реальная волна 10 агентов на 8-ГБ узле.

### Расхождения при сверке

- L8-REAPER фиксировал дефект двух миграций `0097` — **уже исправлен** коммитом `6abeddb`; дублей `revision` нет.
- `ОСТАТОК` утверждает, что `test_local_fallback.py` не в git и «312 тестов» — факт: файл отслеживается (7 тестов), отчёты дают 1940–2058 passed. Путь `harness-base/` отсутствует.
- `H-CLI-FIRST.md` имеет разорванную строку `COMPLETION:\nPARTIAL 9/10` — машинный парсер её не увидит.

## 5. Что уже работает (не планировать заново)

**Ядро:** `AgentLoop`, роли, дети, JEV, лимиты, checkpoint/resume, `session.jsonl`/`transcript.jsonl` с редактированием секретов, `observability.py`.

**Модели:** `[model.mini]` — research-дети на отдельной модели (`loop.py:186-187`, `config.py:139,308`, `cli.py:455`); `[model.fallback]` — одно переключение, учёт неизвестного расхода (`model.py:125-162`), 7 тестов; бюджет до вызова (`tokens/seconds/cycles`); `run --resume`.

**Инструменты:** ACI-контракт (лимиты вывода, таймауты, UTF-16, поиск), fuzzy-патчи с `already_applied`, code-as-action + repo map (1.0 vs 4.0 шага), verify-first + машинный гейт, плотный режим (100/100), лимиты воркера из env.

**CLI/сервер:** `init/run/status/review/cancel`, `handoff`, `plan ingest`, `--intake careful|ultra`, коды 0/1/2/4/130; `sync preview/upload/download/diff/apply/rollback` (2034 строки, реальный sshd/rsync, SHA-256, атомарность); пресеты проверок; серверные дети как задачи; distributed (orchestrator/leases/scaling/placer/worktree/store); Rust-профиль.

**Память/процессы:** SQLite-память + навыки + self-review + persona (по умолчанию выключено), handoff, heartbeat, breakage, review 1+2 клиентов, self-dev, intake, durable-доставка Hermes, 2 комнаты Hermes, merge queue, backlog-lint v2 + схемы promptfoo/CrewAI, receipts вне репо.

**Клиенты:** Electron-каркас (28 файлов), `parity/matrix.json` (9 строк), панель урезана до 3 файлов.

**Контроллер:** 37/37 done с `accepted_receipt`, 6 199 dispatch; repair_context; правило «своя ветка, LIVE не трогать».

## 6. Пять выводов

1. Все 37 PASS, но 18 PASS+PARTIAL: «PASS» = зелёный гейт, не полнота. Планировать по COMPLETION.
2. Ни план 04 (A–E), ни план 05 (G0–G9) не закрыты: остались C (production worker), D (визуальный Electron), E (живой паритет).
3. Актуальная очередь — 5 пунктов `ОСТАТОК-HARNESS.md`; остальное либо работает, либо блокеры окружения.
4. H-SCAN-план на 15 задач почти не внедрён (2 сделано, 1 частично), его machine-backlog удалён коммитом `4130393`.
5. Блокеры однотипны: 12 отсутствующих архивов, 19 collection-ошибок, нет promptfoo/CrewAI/rg/Xvfb, модель gen2 выбирает контроллер.
