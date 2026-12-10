# Sqwidix v0.1.3 — продолжение работы

## Начальная точка

- Базовый тег `v0.1.2` — объект `668951b461194027d33833e186fd9c07738a920a`, коммит `dad4c6482e40fba20a28765be419570fa1337b75`. Ветка `v0.1.3-work` создана с evidence-коммита v0.1.2 `ffea7f0`, план — `4d5fd96`. Сверить `git rev-parse 'v0.1.2^{}'`, `git ls-remote origin 'refs/tags/v0.1.2*'`, `git merge-base --is-ancestor v0.1.2 HEAD`.
- Прочитать [план](PLAN.md) и [реестр функций](FEATURES.md), затем [KPI](PLAN.md#kpi-приёмки-v013), [остаток](REMAINING.md) и [наблюдения](BUGS.md). Начать с `V13-P0` (`F3` `summary` + фикстуры ответов).
- Полные сьюты и сборки — только на `amazon-kokoleka` и GitHub Actions. Источник — `git archive` финального SHA; `desktop_engine` — из `engine-src`; `TMPDIR` wheel-сьюта — на диск; для `REPO-05` — поддерживаемый Node (`~/.npm/_npx/c9870267d9e0f935/node_modules/node/bin`, v24.22.3). Ключ — вне git, `0600`.
- `REPO-04` — `sudo unshare -n` и сравнение `netns_inode`; при недоступности — точная ошибка и ограничение с условием.
- Точки входа: `harness/src/harness/loop.py` (`classify_reply`, `protocol_correction`, `system_prompt`), `checks/corpus.py` (`summary`, `health`), `checks/run_corpus.sh`, `scripts/run-bench-matrix.sh`, `backend/scripts/code_action_scenario.py`. Перед изменением сверить владельца контракта по вызовам и тестам.

## Прошлая точка

Итог v0.1.2: все фазы закрыты, Draft Release собран и независимо проверен (18 вложений, `14/14 OK`, `Verified OK`), публикация ждёт отдельного подтверждения владельца. [Приёмка v0.1.2](../sqwidix-v0.1.2/ACCEPTANCE-EVIDENCE.md) · [Handoff v0.1.2](../sqwidix-v0.1.2/SESSION-HANDOFF.md)
