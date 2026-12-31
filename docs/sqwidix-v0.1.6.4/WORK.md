# P012 · Неизвестный исход · 0.1.6.4 (кандидат)

[Глава 02](../unified-harness/releases/02.md#p012) · [Очередь](../unified-harness/QUEUE.csv) · [Регрессии](../../harness/tests/test_intent_boundaries.py)

31.12.2026 · база P011 `c947f7a`, изменение `3ca20bfa25523fea33b15163a76866b4fbd6a8ca`. H08-S09-01 в [REUSE](../unified-harness/REUSE.csv) — `accepted`, `verify_existing`. Проверен живой путь `run_task → AgentLoop._write_checkpoint → resume_task → _resume_claimed → recover_interrupted_session`. Прежний `recover_interrupted_edit` может сам опубликовать правку, поэтому при открытии он не вызывается.

## A06 · проверка на проекте S

До изменения: 7 failed, 14 deselected за 2.70 с. В `resume_task` не было сверки с файловой квитанцией. Скриптовая модель после предупреждения перезаписала изменённый извне файл и заново создала удалённый. Дополнительный красный тест `shared_seq` (1 failed, 24 deselected) выявил подтверждение при двух претендентах на одну квитанцию.

После изменения `write` и `edit` до публикации синхронизируют связь намерения и попытки с ревизией, путём, шагом, номером и ожидаемым SHA-256 версии. Формат `writes.jsonl` не меняется. Ожидаемое и фактическое:

- Три прерывания S через `SystemExit`: до изменения, после записи до квитанции инструмента, после подтверждения. Два открытия без рабочего контекста по-прежнему не догадываются об успехе. Последующее возобновление с контекстом и чтением не переписывает файл: 0 / 1 / 1 публикаций, байты, inode и mtime сохранены.
- В отдельном прогоне прямо через `resume_task` подтверждены `write`, `edit` и создание файла. Нужны уникальная связь в обе стороны, версия `after` и совпадение текущих байтов и режима файла. В журнал добавляется `completed` с исходом `reconciled_write`. Это подтверждение записи, не успех всей задачи и не доказательство запуска тестов.
- Изменение извне, отсутствие файла, один `before` даже при совпавших байтах, чужая попытка, дубликат, общий номер записи и симлинк остаются `unknown_outcome`. Модель запрашивает чтение, повторную запись и `finish`. Запись не выполняется, отчёт частичный с требованием ручной сверки. После двух новых открытий нет второй терминальной строки или повторной правки. Недоступная запись связи останавливает попытку до изменения. Для старых намерений без связи и внешних эффектов автоматического подтверждения нет.

## Проверки и границы

Чистые `HOME` и `TMPDIR` вне checkout, синтетические `FakeModel` и `FakeBridge`, без сети, изменений A20 или стороннего кода:

```bash
PYTHONPATH="$PWD/harness/src:$PWD/harness-remote/src" PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
  python -B -m pytest -p no:cacheprovider -q --tb=short \
  harness/tests/test_{intent_boundaries,tool_intent_lifecycle,checkpoint_on_write,z4b_proto_recovery,session_summary,v0145_z2_session_loop,v0144_z2_loop_safety}.py \
  -k 'intent_boundaries or tool_intent_lifecycle or checkpoint_on_write or crash_recovery or last_in_flight or session_journal_append or hashline_actions_use_real or fail_closed_symlink_directory or rollback_metadata_outside or resume_task or resume_busy or resume_hardens'
```

55 passed, 76 deselected за 13.62 с. [River R14](../unified-harness/MATRIX.md#p012): оба исходных контракта не относятся к файловым операциям. Откат — отключить автоматическую сверку, оставить спорные действия только на ручной проверке. Разблокировка прежней попытки по команде владельца не добавлена. Полный CI, внешний стенд, испытание потери питания, тег, Draft, публикация и выкладка не выполнялись. Версия не `done`.
