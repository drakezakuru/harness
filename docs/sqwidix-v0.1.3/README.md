# Sqwidix v0.1.3

**План на 10 декабря 2026 года.** База — проверенный тег `v0.1.2` (`668951b` → `dad4c64`), ветка `v0.1.3-work` создана с evidence-коммита `ffea7f0`. Цель — стабильное прохождение канонического корпуса в обоих профилях на фиксированных лимитах без ослабления протокола, воспроизводимый корпус одной командой с машинным отчётом, фактическая сетевая изоляция `REPO-04` и артефактные проверки в CI без пропуска. Итог поставки — проверенный Draft Release `v0.1.3` для Linux x64 и arm64; публикация остаётся за отдельным подтверждением владельца.

| Документ | Содержание |
|---|---|
| [PLAN.md](PLAN.md) | Что делать, зачем и как принять каждую фазу |
| [BUGS.md](BUGS.md) | Наблюдения v0.1.2, открытые гейты и условия закрытия |
| [CLIENT-NEEDS.md](CLIENT-NEEDS.md) | Пользовательские сценарии и решения, которые нужны от владельца |
| [BENCHMARK-CORPUS.md](BENCHMARK-CORPUS.md) | Промпты, лимиты, порядок запуска и критерии зачёта |
| [BENCHMARK-RESULTS.md](BENCHMARK-RESULTS.md) | База v0.1.2 и журнал v0.1.3 |
| [ACCEPTANCE-EVIDENCE.md](ACCEPTANCE-EVIDENCE.md) | Матрица приёмки и протокол проверки Draft Release |
| [REMAINING.md](REMAINING.md) | Остаток работ и условия повторной проверки |
| [USER-GUIDE.md](USER-GUIDE.md) | Черновик руководства; финальные команды — после P4 |
| [SESSION-HANDOFF.md](SESSION-HANDOFF.md) | Начальная точка для агента-исполнителя |

## Зафиксированные входы

- Базовый тег: `v0.1.2`, объект `668951b461194027d33833e186fd9c07738a920a` → коммит `dad4c6482e40fba20a28765be419570fa1337b75`.
- Ветка: `v0.1.3-work` от `ffea7f0` (пост-тег evidence-коммит v0.1.2, `[skip ci]`).
- Живой маршрут: согласованный ZakAPI `opencode/deepseek-v4.1-flash-1017`; единственный источник значений — `harness/src/harness/live_provider.py`; ключ вне git с правами `0600`.
- Стенд: `amazon-kokoleka` для полных сьютов, матрицы и живых прогонов; GitHub Actions для `acceptance.yml`, `nightly.yml`, `release-desktop.yml`.

[Приёмка v0.1.2](../sqwidix-v0.1.2/ACCEPTANCE-EVIDENCE.md) · [Результаты v0.1.2](../sqwidix-v0.1.2/BENCHMARK-RESULTS.md) · [Остаток v0.1.2](../sqwidix-v0.1.2/REMAINING.md)
