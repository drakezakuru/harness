# Sqwidix v0.1.3

**План на 10 декабря 2026 года.** База — проверенный тег `v0.1.2` (`668951b` → `dad4c64`), ветка `v0.1.3-work` создана с evidence-коммита `ffea7f0`. Тема — «улучшатор агента»: предсказуемый канонический запуск (**6/6 финишей** на тех же лимитах, ≤ 2 ошибки протокола на прогон), корпус одной командой с машинным отчётом, доказанная сетевая изоляция `REPO-04` и браузерные артефактные проверки в CI без пропуска. Итог — проверенный Draft Release `v0.1.3` для Linux x64 и arm64; публикация — отдельное подтверждение владельца.

| Документ | Содержание |
|---|---|
| [PLAN.md](PLAN.md) | Цель, KPI, фазы с оценками, риски, трассируемость |
| [FEATURES.md](FEATURES.md) | Реестр функций `F1..F9`: интерфейс, тесты, приёмка |
| [BUGS.md](BUGS.md) | Наблюдения v0.1.2, открытые гейты и условия закрытия |
| [CLIENT-NEEDS.md](CLIENT-NEEDS.md) | Пользовательские сценарии и решения для владельца |
| [BENCHMARK-CORPUS.md](BENCHMARK-CORPUS.md) | Промпты, лимиты, контракты `run_corpus.sh`/`summary`/`health` |
| [BENCHMARK-RESULTS.md](BENCHMARK-RESULTS.md) | База v0.1.2 и шаблон журнала v0.1.3 |
| [ACCEPTANCE-EVIDENCE.md](ACCEPTANCE-EVIDENCE.md) | Матрица приёмки, DoD и протокол проверки черновика |
| [REMAINING.md](REMAINING.md) | Остаток работ и условия повторной проверки |
| [USER-GUIDE.md](USER-GUIDE.md) | Черновик руководства; финальные команды — после P4 |
| [SESSION-HANDOFF.md](SESSION-HANDOFF.md) | Начальная точка для агента-исполнителя |
| [GOAL-PROMPT.md](GOAL-PROMPT.md) | Готовый текст цели для запуска исполнения |

## Зафиксированные входы

- Базовый тег: `v0.1.2`, объект `668951b461194027d33833e186fd9c07738a920a` → коммит `dad4c6482e40fba20a28765be419570fa1337b75`.
- Ветка: `v0.1.3-work` от `ffea7f0` (пост-тег evidence-коммит v0.1.2, `[skip ci]`).
- Живой маршрут: согласованный ZakAPI `opencode/deepseek-v4.1-flash-1017`; единственный источник значений — `harness/src/harness/live_provider.py`; ключ вне git с правами `0600`.
- Стенд: `amazon-kokoleka` для полных сьютов, матрицы и живых прогонов; GitHub Actions для `acceptance.yml`, `nightly.yml`, `release-desktop.yml`.

[Приёмка v0.1.2](../sqwidix-v0.1.2/ACCEPTANCE-EVIDENCE.md) · [Результаты v0.1.2](../sqwidix-v0.1.2/BENCHMARK-RESULTS.md) · [Остаток v0.1.2](../sqwidix-v0.1.2/REMAINING.md)
