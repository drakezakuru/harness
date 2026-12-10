# Sqwidix v0.1.2 — продолжение работы

## Итог

Все фазы `V12-P0..P4` закрыты 10.12.2026. Аннотированный тег `v0.1.2` (`668951b` → `dad4c64`), проверенный Draft Release и полная матрица — в [приёмке](ACCEPTANCE-EVIDENCE.md) и [результатах](BENCHMARK-RESULTS.md). Публикация ожидает отдельного подтверждения владельца.

## Начальная точка

- Рабочая ветка `v0.1.2-work`, старт с `7654306273604e7fd558e0cd559d82578fe6980c`. Проверенный тег v0.1.1 разворачивается в `e0654c5b2521ad809b2654ed240db964b0b7fae1`. Сверить `git rev-parse 'v0.1.1^{}'` и `git ls-remote origin 'refs/tags/v0.1.1*'`, проверить предка через `git merge-base --is-ancestor v0.1.1 HEAD`.
- Прочитать [план](PLAN.md), [остаток](REMAINING.md) и [результаты v0.1.1](../sqwidix-v0.1.1/BENCHMARK-RESULTS.md). Начать с фикстур P0 и сохранённых наблюдений по CAN.
- Полные сьюты и сборки запускать на `amazon-kokoleka` и GitHub Actions. Использовать отдельный снимок текущего SHA. Пути к стендовым profile, venv и PostgreSQL сверить с предыдущими handoff. Ключ в файле вне git с правами `0600`. [Handoff v0.1.1](../sqwidix-v0.1.1/SESSION-HANDOFF.md)
- Точки входа для ревью: `harness/src/harness/model.py`, `harness/src/harness/loop.py`, `harness/src/harness/cycle_protocol.py`, `harness/src/harness/sidecar.py`, `harness-app/src/renderer/cycle/components/StatusCard.tsx`. Перед изменением сверить владельца контракта по вызовам и тестам.

## Работа и проверки

1. Начать с воспроизведения и теста. Объединять код, фазовые тесты и ссылки на доказательства логическим коммитом.
2. В конце фазы записать SHA, команды и результаты в [приёмку](ACCEPTANCE-EVIDENCE.md). Живые результаты идут также в [журнал корпуса](BENCHMARK-RESULTS.md), открытая работа — в [остаток](REMAINING.md).
3. Перед финальным SHA выполнить четыре локальных guard и проверку диффа.

```bash
./scripts/check-docs
python3 -I -B scripts/secret_scan.py
python3 -I scripts/rename_guard.py
python3 -I -B tests/test_rename_guard.py -q
python3 -I scripts/gen_secret_paths.py --check
git diff --check
```

После приёмки SHA следовать [процедуре черновика](ACCEPTANCE-EVIDENCE.md). Доказательства проверки вложений фиксировать в рабочей ветке после тега.
