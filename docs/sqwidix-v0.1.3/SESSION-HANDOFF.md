# Sqwidix v0.1.3 — продолжение работы

## Начальная точка

- Базовый тег `v0.1.2` — объект `668951b461194027d33833e186fd9c07738a920a`, коммит `dad4c6482e40fba20a28765be419570fa1337b75`. Ветка `v0.1.3-work` создана с evidence-коммита v0.1.2 `ffea7f0`. Сверить `git rev-parse 'v0.1.2^{}'`, `git ls-remote origin 'refs/tags/v0.1.2*'`, `git merge-base --is-ancestor v0.1.2 HEAD`.
- Прочитать [план](PLAN.md), [остаток](REMAINING.md), [наблюдения](BUGS.md) и [результаты v0.1.2](../sqwidix-v0.1.2/BENCHMARK-RESULTS.md). Начать с `V13-P0`: фикстуры наблюдавшихся ответов и `corpus.py summary` на сохранённых кейсах.
- Полные сьюты и сборки — только на `amazon-kokoleka` и GitHub Actions. Источник для матрицы — `git archive` финального SHA; `desktop_engine` ставить из отдельной копии `engine-src`; `TMPDIR` wheel-сьюта — на диск. Ключ — вне git с правами `0600`.
- `REPO-05` требует Node.js `^22.22.2 || ^24.15.0 || >=26`; на стенде доступен Node 24.22.3 (`~/.npm/_npx/c9870267d9e0f935/node_modules/node/bin`). `REPO-04` — проверить namespace-изоляцию (`sudo unshare -n`) и записать фактический scope.
- Точки входа: `harness/src/harness/loop.py` (формат ответа и коррекции), `checks/corpus.py` и `checks/run_can.sh`/`run_smoke.sh` (корпус), `backend/scripts/code_action_scenario.py` (REPO-04), `harness-app/e2e-electron/`, `harness-app/e2e-tauri/` (нативные сьюзы). Перед изменением сверить владельца контракта по вызовам и тестам.

## Прошлая точка

Итог v0.1.2: все фазы закрыты, Draft Release собран и независимо проверен (18 вложений, `14/14 OK`, `Verified OK`), публикация ждёт отдельного подтверждения владельца. [Приёмка v0.1.2](../sqwidix-v0.1.2/ACCEPTANCE-EVIDENCE.md) · [Handoff v0.1.2](../sqwidix-v0.1.2/SESSION-HANDOFF.md)
