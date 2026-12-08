# Sqwidix v0.1.1 — передача работы

## Точка старта

- Рабочая ветка предыдущей версии — `v0.1.0-work`. Контрольный коммит на момент подготовки плана — `ca65e37`. База для разработки v0.1.1 и релизная ветка появятся после проверки тега v0.1.0.
- **Фактическая база:** ветка `v0.1.1-work` создана от `8f1f069` (`v0.1.0-work` + переключение live-маршрута на ZakAPI). Тег `v0.1.0` ещё не создан: открыты `CAN-01..03` и проверка Draft Release.
- **Стенд для v0.1.1:** `~/sqwidix-v011/repo` (checkout `8f1f069`), `~/sqwidix-v011/venv`, live-профиль `~/sqwidix-v011/live.toml` (`0600`), ключ `/home/ubuntu/.harness/keys/zakapi.key` (`0600`).
- Прочитать [план v0.1.1](PLAN.md), [остаток v0.1.1](REMAINING.md) и [приёмку v0.1.0](../sqwidix-v0.1.0/ACCEPTANCE-EVIDENCE.md). Сверить состояние релиза и CI перед началом работ.
- Полные прогоны идут на `amazon-kokoleka` и GitHub Actions. На стенде использовать выделенный checkout или worktree для текущего SHA. Пути к venv, Hermes, Chromium и тестовому PostgreSQL сверить с [handoff v0.1.0](../sqwidix-v0.1.0/SESSION-HANDOFF.md).
- **Живой маршрут v0.1.1:** ZakAPI, `https://api.zakapi.tech/v1`, Model ID `opencode/deepseek-v4.1-flash-1017`, ключ `/home/ubuntu/.harness/keys/zakapi.key` (`0600`, строка `SQWIDIX_API_KEY=`), профиль `~/sqwidix-v010/p2-live.toml`. Preflight 08.12.2026 — HTTP 200, 2,5 с, расход 0.

## Процедура

1. Проверить входные условия, активный маршрут и лимит генерации. Выполнить короткий preflight. При рабочей квоте запустить live-job, затем последовательные стендовые прогоны.
2. Для каждой фазы обновлять [приёмку](ACCEPTANCE-EVIDENCE.md) и [остаток](REMAINING.md). Записывать commit SHA и ссылки на доказательства, а причины пропуска и остановки фиксировать в [результатах бенчмарков](BENCHMARK-RESULTS.md).
3. Сохранить замороженный Desktop IPC и относительные импорты внутри движка. Для ключей действуют B1–B9. При смене расходов или маршрута свериться с решениями владельца. [Входные требования](CLIENT-NEEDS.md)
4. Перед каждым фазовым коммитом выполнить четыре локальные проверки. Каталог v0.1.1 включён в `check-docs`.

```bash
./scripts/check-docs
python3 -I -B scripts/secret_scan.py
python3 -I scripts/rename_guard.py
python3 -I -B tests/test_rename_guard.py -q
python3 -I scripts/gen_secret_paths.py --check
```

Приёмка заканчивается проверенным Draft Release. Публикация требует отдельного согласия владельца.
