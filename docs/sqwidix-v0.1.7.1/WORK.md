# P019 · Один чат, разные проекты · 0.1.7.1 (кандидат)

[Глава 02](../unified-harness/releases/02.md#p019) · [Очередь](../unified-harness/QUEUE.csv) · [Матрица H18](../unified-harness/MATRIX.md#p019) · [Машинное evidence](scope-profile.json)

01.01.2027 · база P018 `8433f5a`, продукт и тесты `0f6bf11f4f3c13343d7ecb081d6303727da3c9af`. **Локальный C03 пройден: сообщения, черновики и решения не перепутаны между двумя выбранными проектами.** Не полный гейт и не версия `done`.

## Существующая привязка и минимальный фикс

Ориентир `harness/scoped_steering.py` сопоставляет `fileMatch` с owned paths и не является маршрутизатором Desktop-чата. Фактический путь — `StudioProvider / useConversations → Composer / QuestionCard / PermissionCard → CycleProvider → DesktopClient → LocalFolderBridge → CycleSupervisor → конкретный SidecarProcess → durable QuestionStore / permission handler`.

- Выбранная папка имеет устойчивый folder UUID и canonical folder token; cycle принадлежит папке, session — исполнителю. Composer фиксирует project в launch, steer — cycle, ответы — точные question/permission ID. `command` берёт folder из сохранённого cycle, а не перенаправляет на текущий выбранный проект. Backend повторно сверяет folder/cycle и текущий pending ID; один filename не выбирает адресата.
- Черновики уже разделены по conversation thread либо `empty:<folderId>`. Project switch восстанавливает собственный draft и показывает метку папки. Настоящий native тест ниже это проверяет; новый chat-router не добавлялся.
- Найден **один реальный UI-баг**: у двух pending questions одинакового `text` после Next мог остаться custom answer первого вопроса. `DecisionCard` сбрасывал локальный text по `[initial,title]`, а заголовок не является ID. Минимальная правка — **одна строка** `key={cycle + question_id}` у внутренней формы `QuestionCard`. Смена получателя пересоздаёт ввод, не отправляя его автоматически. Текст ответа не переносится в другой pending ID.
- Read-only main/remote review не подтвердил дополнительного wrong-project/session бага. Resume меняет host generation/sidecar и сохраняет engine session; старые callbacks ограждены объектом. Generation fence только у stop не объявляется универсальным: поздний steer того же cycle/session не исследовался как отдельная новая семантика и здесь не менялся.

## Red → green

`tests/ui/cycle-project-scope.test.tsx` перед исправлением: **1 failed, 296 мс** — после q1→q2 с одинаковым заголовком поле содержало `This answer belongs only to the first branch` вместо пустого. Проверяется публичный `cycle.status` DTO → реальный `DesktopClient/CycleProvider/QuestionCard`, не искусственный setter компонента. Одна background и одна foreground question соответствует допустимой durable-очереди. После фикса поле пустое, Send answer disabled до нового ввода; единственный RPC направлен во второй ID с новым текстом.

Первый fixture был без `type:cycle.status` и не открыл карточку; это **не** продуктовый red и исправлено до подтверждения бага. После red минимальная правка и прежние question tests: 3 passed; последний уточнённый background/foreground fixture также passed. Независимое исследование подтвердило, что backend допускает same-text разные UUID и проверяет ID, а не title.

В расширенной выборке было **9 failed / 69 passed** из-за старых `cycle-plan-before-edit` expectations. Тот же файл падал на базе P018. В тестовом helper добавлена session, нужная проверенному cursor; terminal snapshots теперь ожидают очищенные pending plan/questions/permission, как уже делает продукт P014. Assertions безопасности не удалены, production state/seq guards не ослаблялись.

## Native C03 и отрицательные случаи

`harness-app/e2e-electron/cycle-real-sidecar.spec.ts -g 'P019|P001'`: **3 passed за 25.5 с** на Linux, Electron 45.0.0, Node 24.22.3, отдельный Xvfb, реальные main/preload/sandbox/renderer и установленный engine. Новый private HOME/XDG/TMP/project для каждого теста, только loopback mock provider. Все synthetic POST проверяют отсутствие provider token ceilings A20.

1. **Последовательные одинаковые вопросы:** два настоящих `ask_user` с одинаковым text имеют разные UUID, ту же session. После первого ответа новая форма пуста и не отправляет второй ответ сама. На wire два `question.answered` с правильными ID и разными точными owner answers. Файл неизменён, всего 3 POST.
2. **Два проекта с `message.txt`:** до запуска введены разные drafts A/B, переключение возвращает каждый только в свою папку; `.hc-folder` показывает актуальный project label. A читает свой input и ждёт вопрос, B независимо читает свой и задаёт такой же по тексту вопрос. Проверены разные cycle/session/question ID.
   - Ответ B запускает только B write и свой permission. A checkpoint остаётся побайтово прежним до ответа A, A файл не меняется после финала B.
   - **4 отрицательных запроса через настоящий preload/main:** чужой folder с cycle A; question A в cycle B; permission B в cycle A; cycle B с folder A. Все отклонены, ни одной записи до явного собственного Allow.
   - После явных ответов/Allow: **2 starts, 2 answered questions, 2 approved writes**, по одному completed `intent:write` в каждой session. Каждый `message.txt` содержит только ожидаемый текст своего проекта. Оба receipt показывают своё имя папки. Чужой filename не даёт полномочий.
3. **Прямой P001/S:** два ожидаемых изменения, четыре unittest и независимые примеры снова проходят. Это совместимость прямого пути, не ускорение. Наблюдаемые интервалы не используются как performance SLA.

**Предел native-проверки:** несколько `background:true` вопросов сохраняются durable и доступны в `SidecarServer.status`, но не публикуются отдельными live `question` событиями — их испускает foreground `_question_handler`. Ранний native fixture ожидал 3 live events, получил только 1. Это не фикстура доказательства live pager: её заменили последовательными настоящими вопросами; сам pager проверен status/reducer тестом выше. Автоматическая доставка всех background pending в единый список не объявляется выполненной P019; это явный вход для P020, без прямого редактирования журнала/инъекции событий в native тест.

## Выборочные проверки

Из `harness-app`, fresh HOME/TMPDIR на `/home`:

```bash
node node_modules/vitest/vitest.mjs run \
  tests/ui/cycle-project-scope.test.tsx tests/ui/cycle-question.test.tsx \
  tests/ui/cycle-plan-before-edit.test.tsx tests/ui/cycle-composer-handoff.test.tsx \
  tests/ui/steer-receipt.test.tsx tests/ui/multiproject-rail.test.tsx \
  tests/cycle-stop-generation.test.ts tests/cycle-snapshot-recovery.test.ts \
  --maxWorkers=1 --reporter=dot
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.json
node node_modules/typescript/bin/tsc --noEmit -p tsconfig.node.json
```

**78 passed в 8 файлах за 18.16 с**, оба typecheck прошли. Python из корня дерева, test-venv Python 3.14 / pytest 9.2.0, плагины отключены:

```bash
PYTHONPATH="$PWD/harness/src:$PWD/harness-remote/src" \
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
  python -B -m pytest -p no:cacheprovider -q --tb=short \
  harness/tests/test_ask_user_queue.py harness/tests/test_ask_user_contract.py \
  harness/tests/test_resume.py harness/tests/test_chief_responsive.py \
  harness/tests/test_midflight_control.py
```

**30 passed за 9.96 с.** Пять guards перед продуктовым коммитом каждый exit 0; secret scan 5348 файлов / 179 прежних аттестованных находок / 0 новых, unwired 0. После evidence все пять повторены: exit 0, secret scan 5350 / 179 / 0; по CSV 19 verified и 116 waiting, зависимости verified сверены. Ни scanner, ни manifest не менялись.

Native воспроизведение после build main/preload/renderer и `node scripts/verify-build.mjs` **в отдельный dist**, не пользовательский:

```bash
SQWIDIX_CLI="$ENGINE/bin/sqwidix" \
  node node_modules/@playwright/test/cli.js test \
  --config playwright.electron.config.ts cycle-real-sidecar.spec.ts -g 'P019|P001'
```

В этой проверке worktree `dist` временно был symlink на `.git/sqwidix-local/stand/p019/app-dist`; wrapper `stand/p019/run_native.py` запускает только свой Xvfb. Короткий private TMPDIR — `sqwidix/.tmp/p019`, новые подпапки на каждый тест. Installed engine повторно использован из `stand/p017/engine` после побайтового сравнения с веткой: **252 harness + 1 sqwidix + 22 remote** Python-модуля совпали. Изменение только renderer; rebuilt entry `index-Br3uSLBp.js` — **187965 байт**, SHA-256 `a882dc5a34ed6f1e92af14bfac0fe76d8f47f02fbd687b2c356e4364f94a0ac0`; main/preload SHA не изменились. `verify-build` прошёл.

Точные результаты и SHA — [scope-profile.json](scope-profile.json), SHA-256 `aeccd8ab4e33268239e20b83528e628bd88d6b62ab0b2df195f7cd9ee20c08ab`. Это агрегат фактических локальных команд, не release-attestation.

## Разбор назначенных векторов

Прочитаны оригинальные строки `infra/lore/reverse/hermes-full-reverse/cleanroom/12-conformance-tests.md:268–270,286–289`. Сторонний код не копировался. Каждый ID отдельно отражён в VECTORS; H18 в [MATRIX](../unified-harness/MATRIX.md#p019):

- `WARP-GW-001`: свои folder/cycle/session/question UUID вместо Hermes `build_session_key`, Slack/Matrix/JID namespace. Проверен локальный аналог отсутствия смешения; байтовый формат Hermes не воспроизводился.
- `WARP-GW-002`: липкий multiplexed registry и launch authority fallback Hermes не являются LocalFolderBridge API. Нет утверждения, что реализован такой gateway registry.
- `WARP-GW-003`: локальный аналог mismatch отказывается до исполнения. Полные profile/capability/LOCAL-actor/30-second-restoration контракты Hermes здесь не реализуются.
- `WARP-GW-019`: follow/create policy, live config reload и model session pins — не задача маршрутизации P019, наш immutable bound workspace не выдаётся за перенос всего контракта.
- `WARP-GW-020`: multiplex Telegram allowlists и first-profile-wins process env не относятся к проверенному локальному Desktop. Живой incoming бот не включён.
- `WARP-GW-021`: отдельные owner control RPC отвечают до новых model turns, но два message guards и slash `/approve`/`deny` Hermes не портировались. Локальный аналог decisions scoped by ID проверен.
- `WARP-GW-022`: credential scope/unserved secondary platform/shared-route delivery Hermes — не локальный folder switch; такой транспорт не объявлен готовым.

Назначенных прежних REUSE-решений P019 нет. На future Telegram scope требования остаются в release02/P089, без live токена, send или deploy.

## Откат и пределы

Откат — прежняя форма owner-вопроса с явным повторным вводом при смене ID либо независимые project/session представления. Новых форматов persisted истории и миграций нет. Не копировать answer draft в другой вопрос ради восстановления UX.

Не добавлены универсальный unified-chat router или arbitrary cross-project agent actions. Без полного suite, CI/внешнего стенда, Windows/macOS, sleep/device shutdown, stress/peak-resource гейта. Теги, Draft, публикация пакетов/релиза и production deploy не выполнялись; `main` не менялся. Следующая карточка — P020: агрегировать актуальные задачи/вопросы/квитанции и проверить недублируемый ответ между окнами.
