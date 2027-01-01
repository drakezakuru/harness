# P013 · Возобновление на границе хода · 0.1.6.5 (кандидат)

[Глава 02](../unified-harness/releases/02.md#p013) · [Очередь](../unified-harness/QUEUE.csv) · [Матрица](../unified-harness/MATRIX.md#p013)

01.01.2027 · база P012 `466bc20`; требования Telegram отдельно сохранены в `51666e6`. Граница хода — `6bd373c89e94ac60395f232b92487292f920f9f5`, локальный архив и A09 — `9f2f451fef577fe54a0175e965747654de9b8cff`. **P013 проверена локально; это не гейт выпуска.**

## Живой путь и изменение

Первый файл карточки `session_transfer.py` строит текстовый `/handoff`, а не durable checkpoint. Фактический путь: `run_task → AgentLoop._run → _checkpoint → Session.write_checkpoint`, затем `CLI run --resume → _resume_claimed → Session.read_checkpoint → AgentLoop.restore`.

- Обычные действия раньше сохранялись только по `checkpoint_every` (по умолчанию 10). Красный subprocess-прогон: **2 failed, 30 deselected за 17.06 с**. После `SIGKILL` во время следующего POST вариант 10 вернулся к шагу 0 вместо завершённого чтения на шаге 1; в варианте 1 не было курсора журнала. Теперь root сохраняет каждый завершённый ход до следующего вызова модели. Прежняя настройка разбирается для совместимости, но не отменяет обязательное сохранение границы. Это не заявление об ускорении: стоимость дополнительных I/O и PSS не измерялась.
- Писатель назначает `version=3` и `session_seq`, не принимает их из переданного состояния. Читатель сохраняет v1–v3, но отклоняет `true`, дробное число, строку, неизвестную и отсутствующую версии до модели. Отказ `replace` оставляет предыдущий целый checkpoint; оборванный хвост `session.jsonl` его не подменяет. Новая схема или миграция не вводилась.
- Через `run_task/resume_task` восстановлены цель, GoalSpec, сеансовое решение, TODO, незакрытый вопрос и `write_seq`; проверка цели получает новое чтение. Ограничение неизвестных операций P011–P012 не ослаблялось. Существовавший и на P012 сбой JEV-фикстуры с внешним путём `../a.txt` устранён только в тесте: доказанный неудачный `edit` внутри проекта и явный `every_n_steps=1` проверяют восстановление streak без спорной внешней записи.

## A09 · ветка, локальный архив, старое решение

В ходе проверки обнаружено, что локальный `archive` отсутствовал. Раннее предположение о блокере снято реализацией недостающего поведения, не ослаблением A09. [Сквозной тест](../../harness/tests/test_local_session_archive.py) идёт через настоящие `run_task`, `fork_session_at_turn`, CLI `sessions archive/unarchive`, `QuestionStore.answer` и `resume_task`:

- Созданная ветка сохраняет историю и цель, но не live-детей, вопросы или сеансовые разрешения родителя. Тест выявил прежнюю ошибку `child_snapshot_owner_mismatch`; после сброса чужой authority ветка возобновляется. Её запись требует отдельного подтверждения, меняет собственный checkpoint и не меняет три файла родителя: `checkpoint.json`, `session.jsonl`, `questions.jsonl`.
- Архив — только обратимая отметка `lifecycle.json` с `0600`, без удаления, переноса или политики retention. Архивирование удерживает existing run-claim и короткую lifecycle-блокировку вместе с операциями ответов. Занятая сессия отклоняется. Повтор команды идемпотентен. Архив остаётся доступен для чтения, в списке видна метка; `--last` выбирает неархивную сессию. Запуск архивной сессии запрещён до явного `unarchive`.
- Архив и снятие архива меняют поколение. Старый ответ отклоняется из прежнего и заново открытого объекта очереди; родительский вопрос нельзя применить к ветке. Блокирующий вопрос после unarchive перевыпускается с новым устойчивым ID; повторное открытие не создаёт ещё один. Уже отвеченный, но непрочитанный старый вопрос не доставляется ни как blocking, ни как background. Сеансовый допуск из старого checkpoint не восстанавливается; проектный `always` не отзывается этим механизмом.
- Отдельные отрицательные тесты: symlink/hardlink run-lock, симлинк сессии, повреждённая или неизвестная версия lifecycle и отказ записи. Небезопасный lock открывается fail-closed до PID/truncate; общий handoff-lock использует pinned dirfd и проверку regular/dev/nlink. Внешние байты и отсутствие ложной архивной отметки проверены.

Самостоятельный красный A09 дал **1 failed, 1 passed за 1.78 с** на unavailable archive. Независимое статическое ревью выявило дополнительные края; они воспроизведены: **3 failed за 3.51 с** для устаревших ответов, **2 failed за 1.45 с** для связанных lock-файлов, **1 failed за 2.33 с** для старого session grant. После исправлений локальный набор архива и вопросов дал **16 passed за 7.14 с**; повторное ревью сняло замечания. Ревью не выдаётся за запуск тестов.

**Профиль:** локальная Python-сессия с установленной поддержкой host handoff из `harness-remote`, без старого backend или внешнего сервера. В core-only установке без этой поддержки архив явно `unavailable`: неблокируемая имитация не добавлена. Серверные `archive/unarchive` по-прежнему `unavailable`, их контракт не менялся. Native Desktop и Windows в этой карточке не прогонялись.

## Воспроизведение и результат

Linux, свежие `HOME`/`TMPDIR` на диске вне checkout, Python 3.14 / pytest 9.2.0, FakeModel/FakeBridge и loopback HTTP, без реальных ключей. [CLI SIGKILL](../../harness/tests/test_handoff.py) проверяет значения 1 и 10: создаётся предыдущий запуск, затем новый процесс завершает чтение, следующий POST блокируется. Убивается только собственный процесс теста. `handoff` дважды возвращает одну квитанцию `died/unknown`, `from_step=1`, `checkpoint.json`. После добавления повреждённого хвоста checkpoint побайтно прежний; `run --resume` видит прочитанный `fixture`. По четыре POST на профиль, в каждом нет `max_tokens`, `max_completion_tokens`, `max_output_tokens` (A20).

Из корня дерева, `python` из подготовленного тестового venv:

```bash
PYTHONPATH="$PWD/harness/src:$PWD/harness-remote/src" PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
  python -B -m pytest -p no:cacheprovider -q --tb=short \
  harness/tests/test_resume.py harness/tests/test_local_session_archive.py \
  harness/tests/test_checkpoint_on_write.py harness/tests/test_intent_boundaries.py \
  harness/tests/test_v0146_resume_preset_note.py harness/tests/test_handoff.py \
  harness/tests/test_ask_user_contract.py harness/tests/test_ask_user_queue.py \
  harness/tests/test_legacy_compat.py::test_sessions_with_old_checkpoints_resume \
  harness/tests/test_legacy_compat.py::test_unknown_checkpoint_version_is_reported_not_ignored \
  harness/tests/test_sessions_rewind.py::test_task_only_forks_conversation_and_keeps_files_and_history \
  harness/tests/test_v0142_z4_rewind_worktrees.py::test_list_user_turns_and_fork_session_at_turn_preserves_parent \
  harness/tests/test_saved_approvals.py::test_state_restore_binds_generation_and_policy_transition \
  harness/tests/test_z4b_proto_recovery.py::test_safe_git_flags_prevent_fsmonitor_hook_and_path_quoting \
  harness/tests/test_z4b_proto_recovery.py::test_fail_closed_symlink_directory_and_binary_limit \
  harness/tests/test_z4b_proto_recovery.py::test_rollback_metadata_outside_workspace_and_0600_perms \
  harness/tests/test_cli_server_wiring.py::test_archive_is_unavailable_not_emulated \
  harness/tests/test_cli_server_wiring.py::test_local_sessions_fork_and_cancel_are_unavailable_without_server
```

**108 passed за 48.96 с.** Дополнительно строгие тесты аттестаций `dontdo/tests/test_repository_secret_fixtures.py`: **13 passed за 0.12 с**. После остановки secret_scan по whole-file mismatch сверены неизменные canary-строки `test_handoff.py`, `test_resume.py`, `test_cli_server_wiring.py`: обновлены только существующие файловые хеши, прежняя позиция 98→103 и provenance. Новых canary или исключений нет. Все пять guards прошли перед продуктовым коммитом; `secret_scan`: 5325 файлов, 179 прежних аттестованных находок, 0 неразрешённых; unwired — 0 ошибок.

## Векторы, откат и пределы

River `TV-STORE-06…09` не воспроизводились буквально: чужие archive schema/hosted-history/paging/preview не являются контрактом продукта. Для `TV-STORE-15` проверен локальный аналог независимой ветки, без SQL fence/chunking/materialize. Основания в [MATRIX](../unified-harness/MATRIX.md#p013) и VECTORS.csv. Прежние H08-S01-07/S03-06/S10-10 остаются deferred: частичные тесты не меняют решения. H08-S02-13 — существующие snapshot/rewind; H08-S05-10 и S07-03 — ранее принятые границы, проверены выбранными регрессиями. Сторонний код не переносился.

Откат — выключить новый archive-писатель и читать прежний checkpoint v3; для работы с уже архивированной сессией сначала явно снять архив текущим клиентом. Возврат прежней периодичности вновь допускает потерю завершённых шагов. Полный CI, внешний стенд, отключение питания, performance-гейт, тег, Draft, публикация и выкладка не выполнялись. `main` не менялся. Версия не `done`, общая очередь продолжается с P014.
