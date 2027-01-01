# P015 · Уточнить во время работы · 0.1.6.7 (кандидат)

[Глава 02](../unified-harness/releases/02.md#p015) · [Очередь](../unified-harness/QUEUE.csv) · [Матрица](../unified-harness/MATRIX.md#p015)

01.01.2027 · база P014 `092263a`, продукт и тесты `dbdd468bdb77a6e94344b3e8d7fb715cc36be743`. **Проверена часть A08 про принятие и применение уточнения.** Отмена, повтор отмены и старая отмена после нового запуска относятся к зависимой P016 и здесь не объявляются выполненными. Версия не `done`.

## Достижимый путь и изменение

Первый файл карточки `midflight_steer.py` обслуживает очередь помощников, но прямые локальные уточнения идут через `SidecarServer._handle_steer → SteerStore.submit → AgentLoop._apply_steers → checkpoint → LocalSteerTransport.applied`. Прежний sidecar создавал `request_id=st-<journal seq>` вместо исходного ID, не связывая принятие с применением. Теперь необязательный callback локального транспорта после durable ACK выдаёт отдельное `steer.applied` для каждого оригинального request ID. Прежний интерфейс `SteerTransport` и остальные callers не менялись.

- Основная инструкция применяется только на безопасной границе, попадает в checkpoint до ACK. Ошибка записи checkpoint откатывает цель, GoalSpec, состояние verifier, сообщения и список применённых ID; модель с таким уточнением не вызывается. Отказ ACK не даёт UI-события `applied`, а возобновление повторяет ACK без второй вставки текста. Повтор callback после отказа использует тот же ID; в durable store нет второго ACK. Повтор submit с тем же ID не создаёт ещё одну директиву.
- `note` не меняет цель; `goal` меняет её текст и objective существующего GoalSpec, сохраняя машинные checks владельца. После обоих видов прежние доказательства не считаются свежими; `finish` требует нового результата инструмента. Уточнение, принятое во время модельного `finish`, проверяется на нормальной границе завершения: старый ответ не принимается, новая инструкция попадает в следующий ход. Принудительный final-turn и hard-stop не обходятся.
- `btw` остаётся отдельным ephemeral read-only вопросом без записи в цель/историю. В Desktop это верно также для Ctrl/Meta+Enter и явной кнопки уточнения: slash-текст не превращается в steer. Если BtwProvider недоступен, сохраняется draft, не выполняется мутация. Обычный Enter во время работы остаётся отдельным follow-up поручением, не меняющим текущую цель.
- Desktop регистрирует собственный request ID до RPC, чтобы не потерять быстро пришедшее событие. Лента показывает ID и состояния «Принято / Применено» только по matching host-событиям, без текста инструмента или инструкции. Чужие ID и дубли не создают строк и не понижают applied. Успешный RPC сам не означает applied; ошибка RPC сохраняет draft. Terminal не превращает принятое уточнение в применённое. Квитанция живёт только в памяти текущего окна; восстановление потерянных квитанций после закрытия окна в этой карточке не добавлялось.

## Красные сценарии и локальные доказательства

[Настоящий sidecar subprocess](../../harness/tests/test_midflight_control.py) с loopback OpenAI-совместимым провайдером: второй вызов основной модели блокируется, пока владелец делает `status`, `btw`, дважды отправляет note и goal. До разблокировки нет `applied` и checkpoint побайтно прежний. После неё контекст содержит каждую инструкцию ровно один раз, боковой вопрос не включён в основной контекст; цель изменена только явным goal. Три main POST и один btw POST, в каждом проверено отсутствие `max_tokens`, `max_completion_tokens`, `max_output_tokens` (A20). Прежний код дал **1 failed за 2.97 с**: вместо `owner-note / owner-goal` пришёл единственный `st-13`.

Отдельный красный прогон формальной цели дал **2 failed за 0.53 с**: после уточнения принималось старое чтение. Теперь новый `read` строки действительно возвращает свежую цитату, а прежний `finish` отклонён; кэшированная отсылка не выдаётся за новое доказательство. Для уточнения во время финального ответа корректная сценарная модель дала **1 failed за 0.42 с**, возвращался старый ответ. После исправления пограничные Python-сценарии и прежняя очередь дали **10 passed за 4.74 с**. Первоначальная ошибка устройства тестовой модели (function внутри списка ответов) не считается подтверждением продуктового дефекта.

[UI-квитанции](../../harness-app/tests/ui/steer-receipt.test.tsx): до реализации **13 failed / 3 passed**. Проверены matching/nonmatching ID, два независимых уточнения, повтор applied, RPC failure/draft, note/goal isolation, terminal и `/btw` через Enter/Ctrl/Meta+Enter/кнопку. Независимое статическое ревью новых достижимых дефектов в изменениях не нашло; оно не заменяет запуск.

## Финальное воспроизведение

Linux, свежие `HOME`/`TMPDIR` вне checkout, Python 3.14 / pytest 9.2.0. Из корня дерева, `python` из подготовленного venv:

```bash
PYTHONPATH="$PWD/harness/src:$PWD/harness-remote/src" PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
  python -B -m pytest -p no:cacheprovider -q --tb=short \
  harness/tests/test_midflight_control.py harness/tests/test_steer_queue.py \
  harness/tests/test_server_control_recovery.py harness/tests/test_v0142_z1_chat_ux.py \
  harness/tests/test_v0145_z3_chat.py harness/tests/test_chat_talker.py harness/tests/test_phase_h_plan.py \
  -k 'midflight_control or steer_queue or server_control_recovery or btw or new_task_while_busy or ctrl_s or steer_writes or goal_checks_artifact or goal_without_checks or goal_finish_without_fresh or goal_no_progress'
```

**45 passed, 69 deselected за 8.22 с.** Из `harness-app`, установленный Node 24.22.3 / Vitest 5.0.5:

```bash
node node_modules/vitest/vitest.mjs run \
  tests/ui/steer-receipt.test.tsx tests/ui/phase2-real-cycle.test.tsx \
  tests/ui/cycle-composer-handoff.test.tsx tests/ui/cycle-event-order.test.tsx tests/ui/cycle-receipt.test.tsx \
  --maxWorkers=1 --reporter=dot
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.json
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.node.json
```

**55 passed в 5 файлах за 14.42 с**, оба typecheck прошли. Обнаруженное typecheck сужение union исправлено разделением `steerSent` и `steerFailed`, проверки не исключались. Пять guards прошли перед продуктовым коммитом: secret_scan 5332 файла, 179 прежних аттестованных находок, 0 новых; unwired — 0 ошибок. Манифест исключений и scanner в этой карточке не менялись.

## Векторы и пределы

[H17/R17](../unified-harness/MATRIX.md#p015): исходные WARP-GW-014…018 и River TV-LOOP-22…25 прочитаны как описание поведения. У Sqwidix явный root steer на границе, очередь отдельных follow-up и ephemeral btw, а не interrupt/redirect/fan-out Hermes. Чужие sleep/retire/heartbeat/размеры запросов River не выдаются за проверку applied. Основания по каждому ID записаны в VECTORS.csv; стороннего кода не переносилось.

Откат — вернуть обычную очередь отдельных сообщений и прежнюю проекцию ленты; durable queue/checkpoint читаются прежними callers. Не переносить `st-<seq>` как доказательство применения конкретного request ID. Полный CI, native Electron E2E, Windows, внешний стенд, реальные провайдеры, cancellation-tree A25 и весь A08 не запускались. P016 проверяет оставшуюся часть отмены. Нет тега, Draft, публикации или выкладки; `main` не менялся. Следующая карточка — P016.
