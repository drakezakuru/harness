# P011 · Запись намерения · 0.1.6.3 (кандидат)

[Глава 02](../unified-harness/releases/02.md#p011) · [Очередь](../unified-harness/QUEUE.csv) · [Регрессии](../../harness/tests/test_intent_boundaries.py)

31.12.2026 · база P010 `58632ea`, ядро и тесты `6173691b1318ce665b22f2645657735c3278ba16`. Локальный `run_task → AgentLoop._execute → Session.append_step / record_tool_intent → WriteJournal.transaction`, восстановление через `recover_interrupted_session` и `resume_task`. `tool_request` после проверки допуска сам по себе не означает запуск. `tool_intent:running` синхронизирует журнал до вызова; `completed` или доказанный `failed` пишутся отдельно от обработчика ошибки инструмента. `interrupted` сохраняет привязку. В случае неопределённости квитанция не выдумывается.

`intent_id` уникален для действия, `attempt_id` взят из `agent_started`. `working_revision` — ревизия общего журнала правок **до** операции, не Git HEAD и не снимок всего проекта. `initial` означает пустую историю, `unversioned` — отсутствие журнала. Для безопасно прочитанного существующего файла сохраняются относительный путь, идентичность, размер и SHA-256, без текста запроса или файла. Старая строка без новых полей читается. Временная сессия не создаёт каталог.

## A06 · ожидаемое и фактическое

- Отказ журнала должен остановить попытку. До исправления: 6 failed, 1 passed — не было запроса, отказы `completed` и `failed` позволяли принять следующий `finish`. Второй прогон 4 failed, 1 passed, 8 deselected выявил три других ложных успеха и расхождение локального счётчика с общей ревизией. Ещё 3 failed, 1 passed, 10 deselected — отказ сохранения версии и потеря ID в `interrupted`.
- После исправления: при отказе запроса, `running`, барьера `fsync`, сохранения версий или `before` целевой файл исходный. При отказе `after`, строки результата инструмента или `completed` файл уже изменён. Отдельно проверена потеря `failed` при отклонённом `edit`. Во всех этих случаях один вызов FakeModel, частичный отчёт, без ложного `finish`. Две последовательные записи S имеют разные ID операций, одну попытку и разные ревизии. Права `session.jsonl` — `0600`.
- [Проект S](../../checks/fixtures/direct-s.json): `SystemExit` до изменения, после публикации до квитанции и после неё. При входе в `before_write` на диске уже есть запрос и `running` с одним ID. После двух открытий и `resume_task` с `read → finish` число публикаций `0 / 1 / 1`, совпали байты, inode и mtime. В первых двух случаях ровно одна строка `interrupted` и пометка неопределённости при каждом открытии; в последнем осталась `completed`. Это проверка консервативного восстановления, не автоматическая сверка P012 и не опыт с отключением питания.

## Локальное воспроизведение

Из корня дерева, чистые `HOME` и `TMPDIR` вне checkout, Python 3.14, pytest 9.2.0, без внешнего провайдера:

```bash
PYTHONPATH="$PWD/harness/src:$PWD/harness-remote/src" PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
  python -B -m pytest -p no:cacheprovider -q --tb=short \
  harness/tests/test_{intent_boundaries,tool_intent_lifecycle,checkpoint_on_write}.py \
  harness/tests/test_{z4b_proto_recovery,session_summary,v0145_z2_session_loop,v0144_z2_loop_safety}.py \
  -k 'intent_boundaries or tool_intent_lifecycle or checkpoint_on_write or crash_recovery or last_in_flight or session_journal_append or hashline_actions_use_real or fail_closed_symlink_directory or rollback_metadata_outside'
```

40 passed, 80 deselected за 10.45 с. [Разбор векторов](../unified-harness/MATRIX.md#p011) — адаптирован принцип записи до исполнения; сторонний код не переносился. A20: провайдеры и бюджеты не менялись. Откат: остановить новый писатель, читать прежние `tool_intent` без дополнительных полей, не воспроизводить спорную правку. Полный CI и внешний стенд не запускались. Нет тега, Draft, публикации или выкладки; версия не `done`.
