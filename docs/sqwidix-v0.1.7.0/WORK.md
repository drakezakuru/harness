# P018 · Главный доступен сразу · 0.1.7.0 (кандидат)

[Глава 02](../unified-harness/releases/02.md#p018) · [Очередь](../unified-harness/QUEUE.csv) · [Матрица](../unified-harness/MATRIX.md#p018) · [Машинное evidence](responsive-profile.json)

01.01.2027 · база P017 `43e693c`, тесты `616f810e092753251b14aafba605c6daef8b9456`. **C03 локально проверен на существующем пути; продуктового изменения нет.** Не полный гейт и не версия `done`.

## Путь уже существовал

Указанный ориентир `harness/src/harness/client_session.py` обслуживает owner/server-run и blocking follow, а не локальный ввод Desktop. Переписывать его ради локальной отзывчивости не нужно. Фактический путь:

`Projects → текущая папка → Composer → CycleProvider.startCycle → DesktopClient → preload RPC → LocalFolderBridge.startCycleStream → CycleSupervisor.startCycle → отдельный SidecarProcess → SidecarServer.serve / worker → AgentLoop`.

- `SidecarServer.serve` принимает JSONL-команды отдельно от долгого cycle worker. `status` не ждёт provider; `btw` выполняется отдельным ephemeral worker и не меняет основной checkpoint/цель.
- Desktop возвращает stream ID, не дожидаясь финала исполнителя. `busy/launchInProgress` закрывает короткий grant/start handshake и снимается после него. Active cycle и запрет второго исполнителя проверяются для выбранной папки. Переключение проекта не ждёт работающего A: обычная отправка в свободном B создаёт независимые cycle/session и получает ответ.
- Поэтому добавлены только [core/subprocess regression](../../harness/tests/test_chief_responsive.py) и [native C03](../../harness-app/e2e-electron/cycle-real-sidecar.spec.ts). Отдельный chief daemon, новый planner, платформенный backend, DTO или новая очередь не добавлялись. Red-продуктового бага не заявляется: новые сценарии прошли на базе P017.

Независимый read-only разбор подтвердил folder-scoped путь. Замечено, что старый комментарий `tests/supervisor.test.ts` про «start B» описывал больше, чем тест делал: там был только grant B. Новый native сценарий действительно запускает B. Отчёт агента не считается прогоном.

## Живой C03 и отрицательные случаи

### Два настоящих CLI sidecar + loopback HTTP

Первый проект A и второй B имеют разные `message.txt`, общий session state, отдельные private HOME. A читает свой файл и удерживается в следующем provider POST. До снятия fixture gate:

1. Реальный `status` A возвращает прежний cycle/session и `running`.
2. Реальный `btw` отвечает об ожидании; основной checkpoint остаётся побайтово прежним, текст вопроса не появляется в контексте следующего основного хода.
3. B читает **свой** одноимённый файл и завершает ответ. Явная проверка `not release.is_set()` исключает ложный «параллельный» тест после освобождения A. A по-прежнему `running`, его terminal отсутствует.
4. Попытка `start` поверх работающего A получает настоящий JSONL error `cycle_active`; нет подмены ID, второго model POST для новой задачи или замены checkpoint.
5. После release A штатно завершается. Оба процесса принимают shutdown и выходят с 0. По одному `kind=start`, без resume, файлы неизменны. B-context содержит `urgent-only marker` и не содержит `long-only marker`.

Финальный выбранный прогон: **9 passed за 9.94 с**. Наблюдение C03 внутри него: status **0.619 мс**, независимый ответ B **318.979 мс** от отправки B до terminal до release A. POST: A 2, B 2, BTW 1; все synthetic запросы проверяют отсутствие `max_tokens/max_completion_tokens/max_output_tokens`. Это один замер, не p95, SLA или ускорение.

### Настоящий Electron: обычный composer второго проекта

`P018: another project answers through the composer before the first executor is released`:

- Реальные main/renderer/preload/sandbox и установленный non-editable engine; A ждёт модельную фикстуру после первого чтения.
- Через `Projects → Choose folder` выбран B; обычные Message/Enter, **не** локальный `/btw` шаблон и не RPC вместо кнопки. B отвечает и показывает receipt `urgent-project` до release A.
- Два разных cycle/session, ровно два `cycle.started`, `running A / completed B` из production host status, неизменённый checkpoint A. Изменений файлов нет. После release A приходит его отдельный финал.
- 5 POST, без старого backend и живого owner/provider. Временные данные/файлы только синтетические.

Финальный повтор вместе с прямым P001/S: **2 passed за 11.2 с**, ответ B **1128 мс** от начала выбора папки B, включая UI и запуск исполнителя. Ранний отдельный прогон дал 2329 мс; это отдельное наблюдение, не сравнимый performance baseline. Прямой S снова выполнил два ожидаемых изменения, четыре unittest и независимые примеры; первый полезный step наблюдался на 889 мс, финал на 1452 мс с точки отправки. Эти времена не выдаются за ускорение.

## Выборочные проверки и команды

Python 3.14 / pytest 9.2.0, fresh HOME/TMPDIR на `/home`, `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`, из корня worktree:

```bash
PYTHONPATH="$PWD/harness/src:$PWD/harness-remote/src" \
  python -B -m pytest -p no:cacheprovider -q -s --tb=short \
  harness/tests/test_chief_responsive.py \
  harness/tests/test_midflight_control.py \
  harness/tests/test_sidecar_http_subprocess.py
```

**9 passed за 9.94 с**; `-s` печатает только одну короткую JSON-метрику сценария, не provider payloads. Целевые Desktop regression, Node 24.22.3 / Vitest 5.0.5, из `harness-app`:

```bash
node node_modules/vitest/vitest.mjs run \
  tests/supervisor.test.ts tests/bridge-cycle-launch.test.ts \
  tests/ui/phase2-real-cycle.test.tsx tests/ui/steer-receipt.test.tsx \
  tests/ui/cycle-event-order.test.tsx tests/cycle-window-lifetime.test.ts \
  tests/cycle-window-snapshot.test.ts --maxWorkers=1 --reporter=dot
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.json
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.node.json
```

**56 passed в 7 файлах за 11.75 с**, оба typecheck прошли. Пять guards перед тестовым коммитом — каждый exit 0; secret scan 5345 файлов, 179 прежних аттестованных находок, 0 новых. После evidence все пять повторены с exit 0: secret scan 5347 файлов / 179 прежних / 0 новых; CSV содержит 18 verified и 117 waiting, зависимости verified проверены. Scanner/attestation/rules не менялись. Назначенных P018 VECTORS или прежних REUSE-решений нет.

Собрать main/preload/renderer **в отдельном стенде**, выполнить `node scripts/verify-build.mjs`, затем в отдельном Xvfb:

```bash
SQWIDIX_CLI="$ENGINE/bin/sqwidix" \
  node node_modules/@playwright/test/cli.js test \
  --config playwright.electron.config.ts cycle-real-sidecar.spec.ts -g 'P018|P001'
```

Локально использован wrapper `.git/sqwidix-local/stand/p018/run_native.py`, приватный короткий TMPDIR `/home/deck/Desktop/sqwidix/.tmp/p018`; новый профиль создаётся для каждого теста. Worktree `dist` временно указывал symlink на `stand/p018/app-dist`, пользовательский build не перезаписывался. Единственные дополнительные зависимости — уже установленный Node/Electron/Xvfb; системные пакеты и sandbox flags не ослаблялись.

Installed engine из `stand/p017/engine` повторно использован **после побайтовой сверки** с P018: 252 модуля `harness`, 1 `sqwidix`, 22 `harness_remote` совпали. Продуктовые source и итоговые build SHA те же, что P017. `verify-build.mjs` прошёл, renderer entry 187935 байт <320 kB. Точные SHA main/preload/renderer и машинные результаты — в [responsive-profile.json](responsive-profile.json), SHA-256 `92b4e25b16c07de30ff841dce0fcbd9f159e8e5c29e58584ff7cba52d8b6eb10`. Это сохранённые результаты выполненных команд, не независимая release-attestation.

## Границы и откат

C03 здесь доказывает доступность при **независимом запросе другого выбранного проекта**, не новый универсальный chief-router. Обычный Enter в уже занятом A остаётся follow-up очередью; Ctrl/Meta+Enter без `/btw` — steer. `/btw` использует настоящий backend только для активного real cycle выбранной папки, вне него существующий UI показывает локальный шаблон — такой шаблон **не считается** C03. Отдельные `/chief` или `/status` composer-команды не добавлялись; status доступен карточкой/host API. Sidebar показывает активные задачи, terminal B проверяется карточкой/host status. Расширенное связывание реплик и решений по проекту/сессии — P019.

Откат — убрать только новые тесты/evidence; существующий исполнитель и его state не менялись. Можно открывать независимые сессии по сохранённым ID; reconnect не требует старта новой задачи. Нет заявления о распределённом выполнении, общем бюджете роя или performance-порогах. Windows/macOS, полный suite, CI/внешний стенд, stress и ресурсный peak не запускались. Нет тега, Draft, публикации пакетов/релиза или production deploy; `main` не менялся. Следующая карточка — P019.
