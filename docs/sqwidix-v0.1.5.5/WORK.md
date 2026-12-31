# P003 · Цель из одной фразы · 0.1.5.5 (кандидат)

[Глава 01](../unified-harness/releases/01.md#p003) · [Очередь](../unified-harness/QUEUE.csv)

## P003/C02 · отдельная проверка допуска

База `bba567d`, 31.12.2026. Реальный `run_task → AgentLoop._confirm → SavedApprovals.choose` с синтетической моделью, пустым HOME и временной папкой. В [тесте](../../harness/tests/test_saved_approvals.py) две записи `note.txt` и отказ на `other.txt`. До изменения 3 вопроса вместо 2: повторная нормализация не узнавала уже нормализованное `allow_session`. Добавлен существующий `CHOICE_SESSION` в [словарь](../../harness/src/harness/saved_approvals.py) распознавания. Политика, область действия и время жизни не расширены. После исправления две записи разрешены одним решением, запрос другого пути виден, после отказа файла нет.

`python -m pytest -q -p no:cacheprovider harness/tests/test_saved_approvals.py -k 'repeated_action_only or allow_session or always_never or project_scope or epoch_change or session_grant or always_skips'`: 9 passed, 56 deselected за 1.45 с. Включены соседний проект, смена эпохи, запреты и отсутствие постоянного сохранения. Откат — вернуть прежний словарь: вновь появится повторный вопрос. Отдельная проверка C02 не заменяет P006.
