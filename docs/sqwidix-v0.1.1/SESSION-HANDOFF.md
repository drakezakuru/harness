# Sqwidix v0.1.1 — передача работы

## Точка старта

- Предыдущий релиз принят в `v0.1.0-work`. Проверенный тег `v0.1.0` указывает на `779f676ca306194a681b748b5f6ea4c6ae9754ec`. [Draft Release](https://github.com/drakezakuru/harness/releases/tag/untagged-0ad7c9b0057a2fce600b)
- Исходный общий SHA — `8f1f069156c4b814ab2db36ce2ee03598f94425f`. Тег влит в `v0.1.1-work` коммитом `658561cc4946655d1fff5e41b22ce052e2677820` с сохранением исходных коммитов ветки.
- Стенд v0.1.1 использует выделенные снимки нужного SHA в `~/sqwidix-v011/`, `~/sqwidix-v011/venv`, live-профиль `~/sqwidix-v011/live.toml` (`0600`) и ключ `/home/ubuntu/.harness/keys/zakapi.key` (`0600`).
- Прочитать [план v0.1.1](PLAN.md), [остаток v0.1.1](REMAINING.md) и [приёмку v0.1.0](../sqwidix-v0.1.0/ACCEPTANCE-EVIDENCE.md). Сверить состояние релиза и CI перед началом работ.
- Полные прогоны идут на `amazon-kokoleka` и GitHub Actions. На стенде использовать выделенный checkout или worktree для текущего SHA. Пути к venv, Hermes, Chromium и тестовому PostgreSQL сверить с [handoff v0.1.0](../sqwidix-v0.1.0/SESSION-HANDOFF.md).
- Живой маршрут v0.1.1 — ZakAPI, `https://api.zakapi.tech/v1`, Model ID `opencode/deepseek-v4.1-flash-1017`. Каталог, точный Model ID и один запрос генерации проверены на стенде 09.12.2026.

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
