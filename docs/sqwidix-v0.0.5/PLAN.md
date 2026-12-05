# Sqwidix v0.0.5 — стабилизация, совместимость и выпуск

**Статус на 2026-12-04.** v0.0.4 закрыта на финальном SHA `16c7a211621bd773bdc912dca7b2b3b0297fcf5f`: acceptance 4/4, nightly (live + HTTP 502) success, подписанный релиз `47325253736` success. Подписанный набор: 14 строк `SHA256SUMS`, `sha256sum -c` 14/14, `cosign verify-blob` — Verified OK. Репозиторий `drakezakuru/harness` переведён в public по решению владельца. Закреплённый live-маршрут — `free/deepseek/deepseek-v4.1-flash-1017:free` (маршрут `mango367/...` отдаёт HTTP 429).

**Цель v0.0.5.** Влить измеренное ускорение локальных артефактов (`cycle export`, `cycle rewind-points`), убрать дублирование публичных параметров провайдера, подтвердить совместимость старых данных и выпустить подписанный набор 0.0.5 x64/arm64 с полной матрицей проверок.

**Связанные документы:** [v0.0.4 PLAN](../sqwidix-v0.0.4/PLAN.md), [v0.0.4 ACCEPTANCE-EVIDENCE](../sqwidix-v0.0.4/ACCEPTANCE-EVIDENCE.md), [v0.0.4 USER-GUIDE](../sqwidix-v0.0.4/USER-GUIDE.md), [SESSION-HANDOFF](../sqwidix-v0.0.4/SESSION-HANDOFF.md).

---

## 0. Инварианты

1. **Секреты:** только `0600` вне git; значения не печатать в чат, логи, отчёты. Живой ключ — внешний профиль на VPS; в гостевую VM только read-only 9p и выбор в UI.
2. **Публикация:** push/tag/release — только по отдельному разрешению владельца. Репозиторий сейчас public; это не разрешение на тег/релиз.
3. **Замороженный IPC:** `harness:rpc`, `harness:event`, `window.harnessDesktop`, `harness_rpc` не переименовывать.
4. **Sandbox:** `--no-sandbox`, `WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS`, `WEBKIT_ENABLE_DEBUG_PERMISSIONS_IN_SANDBOX` запрещены; отсутствие sandbox = отказ запуска.
5. **Тесты:** полные прогоны только на `amazon-kokoleka`; локально — быстрые точечные проверки.
6. **Гейт:** ручной путь, mock и live — отдельные результаты. HTTP 502 проваливает положительный live; контрольный 502 проходит только с `model_error`, `partial=true`, один запрос.
7. **Документы:** `./scripts/check-docs`, `secret_scan.py`, `rename_guard.py`, `gen_secret_paths.py --check` зелёные до любого «готово».
8. **Грязное дерево и источник истины:** ветка `ui/harness-studio-redesign` содержит чужие правки. Перед стартом создать ветку `v0.0.5-work` из `16c7a21`, перенести в неё `docs/sqwidix-v0.0.5/` и route-патч (`scripts/run-live-acceptance.sh`, `harness/tests/test_roles_eval_benchmark.py`, `.github/workflows/nightly-v004.yml`) и закоммитить. Исполнитель работает только в этой ветке; основное дерево не перезаписывать.

---

## 1. Входное состояние

### 1.1. Закрытые гейты v0.0.4

| Гейт | Доказательство |
|---|---|
| Hosted acceptance | `47290986860` на `16c7a21`: 4/4 success |
| Hosted live + 502 | `47291542242`: live success, http-502 success |
| Установленный GUI-цикл | цикл `c-c082fcee-...`: план, 3 записи, rewind #2, экспорт, диагностика, удаление; данные сохранены |
| Подписанный манифест | `47325253736`: x64/arm64/sign success; 14/14 checksums; Sigstore Verified OK |
| Квота | 110 старых артефактов `swarmdeck` (6,9 ГБ) удалены; репозиторий public |

### 1.2. Измеренный fast-path (кандидат в v0.0.5)

Патч `artifact-fast-r3.patch`, SHA-256 `c12731dda53b11a0689daa58d7486cad20cd70b76a6c7700f65add66c684492d`. Ранняя диспетчеризация только для `python -m ...cli cycle export` и `cycle rewind-points`; console scripts, `cli.main`, IPC и дедлайн не менялись. A/B на одной копии журнала в QEMU TCG: export 14,22–17,26 → 8,26–9,56 с; rewind 13,98–15,16 → 7,88–8,80 с. GUI: 21,66 с чистый экспорт. Тесты: 42/42 целевых, 5/5 wheel, deny-imports `client_session`/`loop`/`tui`. Патч пока не влит в продукт.

Известное ограничение: под параллельной нагрузкой один GUI-прогон всё ещё упирался в 30 с; менять дедлайн без отдельного замера нельзя.

### 1.3. Текущие параметры провайдера

- Endpoint: `https://api.zakapi.tech/v1`.
- Модель: `free/deepseek/deepseek-v4.1-flash-1017:free` (закреплена в `scripts/run-live-acceptance.sh`, `harness/tests/test_roles_eval_benchmark.py`, `.github/workflows/nightly-v004.yml`, `docs/sqwidix-v0.0.5/PLAN.md`; GUI — в `shell.json`).
- Дублирование endpoint/model — задача §3.2.

---

## 2. Рабочие пакеты

### 2.1. WS1 — влить fast-path

1. Переприменить патч на ветку v0.0.5 из `16c7a21` (продуктовые файлы `cli.py`/`cycle_cli.py`/`client_session.py`/тест идентичны `106b8bf`, конфликтов нет), разбив на два коммита: общий вынос парсера/exit codes и ранний вход. После применения прогнать тесты заново на `16c7a21`.
2. Проверить, что `sqwidix`/`harness` console scripts, `python -m sqwidix.cli`, `python -m harness.cli`, `cli.main` и wheel-identity не изменились.
3. Тесты: `harness/tests/test_cycle_artifacts_cli.py` (JSON/Markdown, output `0600`, rewind с реальными версиями, missing cycle, help/argv parity), `test_sqwidix_identity.py`, `test_terminal_entrypoints.py`, `test_installed_package.py`/wheel.
4. A/B на VPS: direct CLI export/rewind до/после на одной копии; записать p50/диапазон, коды, байты, `0600`.
5. GUI: промежуточная сборка `0.0.5-dev` (тот же код, отдельная версия), экспорт JSON и Markdown, rewind #2. Явно указать среду: guest QEMU TCG и native раздельно; entrypoint — комплектный `-m` launcher; N=10 чистых прогонов и 10 под нагрузкой (последние — informational). Наличие новых модулей (`cli.py`, `_cycle_entry.py`, `exit_codes.py`, `cycle_cli.py`) проверить внутри DEB/AppImage.
6. Критерий: цель <30 с на согласованной среде (QEMU TCG и native указывать отдельно) с прежним дедлайном; ни один существующий тест не ослаблен; нет изменения видимого поведения кроме скорости. Дедлайн не менять.

### 2.2. WS2 — один источник публичных параметров провайдера

1. Инвентаризация: `scripts/run-live-acceptance.sh`, `harness/tests/test_roles_eval_benchmark.py`, `.github/workflows/nightly-v004.yml`, docs, GUI defaults.
2. Ввести один публичный data-only источник: модуль `harness/src/harness/live_provider.py` с константами `LIVE_BASE_URL` и `LIVE_MODEL` (без секретов). Shell-скрипт и workflow читают их через `python -c`, тест импортирует напрямую. Env может задавать только путь к внешнему профилю, но не значения. Явная проверка закреплённого endpoint/model сохраняется.
3. GUI оставить с ручным вводом и штатным выбором key-file; старые профили читаются как раньше. **Не менять схему и дефолты `ModelProfile`** (`store.rs`, `main/store.ts`, `config.py`); лишние поля в `shell.json` игнорируются, как сейчас. Сохранённый профиль важнее нового дефолта; смена endpoint/модели — только с подтверждением. Тесты: старый `shell.json` без полей и с лишними полями; env-override значений отвергается.
4. Проверки: изменение одного источника меняет все три потребителя; drift-тест; `secret_scan`/`rename_guard` зелёные.
5. Критерий: нет дублирования endpoint/model в скрипте, тесте и workflow; smoke на VPS и hosted проходит без правок кода.

### 2.3. WS3 — совместимость старых данных и upgrade

1. Фикстуры/копии 0.0.2–0.0.4: профили, JSONL, сессии, контрольные точки. Проверить CLI-запуск, чтение истории, rewind, `--mode careful|ultra`, JSON/JSONL, MCP HTTP connectivity vs stdio execution.
2. Upgrade: установленная 0.0.4 → DEB 0.0.5 в гостевой VM; открыть прежнюю сессию/проект, экспорт, rewind, удаление; SHA данных до/после.
3. Alias: `sqwidix` и `harness` — одинаковый help, коды, ключевые операции; версия wheel.
4. Критерий: старые данные открываются без потери; при отсутствии поля UI объясняет доступные действия.

### 2.4. WS4 — версия, пакеты, подпись

1. Поднять версию 0.0.5 во всех местах: `harness-app/package.json`, `src-tauri/Cargo.toml`/`tauri.conf.json`, `harness/pyproject.toml`, `harness/src/harness/__init__.py`, `harness-app/src-tauri/Cargo.lock`, docs.
2. Собрать x64/arm64, SPDX, `run.sh`, AppImage; 14-строчный `SHA256SUMS`; keyless Sigstore + verify. В release workflow расширить `verify_engine` на новые модули (`cli.py`, `_cycle_entry.py`, `exit_codes.py`, `cycle_cli.py`).
3. Установить/проверить x64 на чистой Ubuntu; arm64 — минимум сборка и проверка имён/SPDX, установку на arm-хосте отметить отдельно. Добавить AppImage smoke с коротким temp path, FUSE/no-FUSE и негатив `--no-sandbox` → exit 1. Привязать nightly к ветке 0.0.5 через `workflow_dispatch`; после rsync — `touch` изменённых файлов.
4. Критерий: манифест соответствует финальным артефактам, подпись проверена, имена `Sqwidix-*` и версия 0.0.5.

### 2.5. WS5 — матрица приёмки

| Поверхность | Что запустить | Что приложить |
|---|---|---|
| CLI / wheel | offline Python, wheel/self-install, fast-path, старые профили, alias, exit codes | SHA, коды, JSON/JSONL, замеры |
| Desktop | typecheck/build, Vitest/Chromium, Electron/Tauri E2E, установленный GUI (guest QEMU TCG), upgrade, AppImage smoke (FUSE/no-FUSE, короткий temp path) | три записи, rewind, restart/resume, сохранность, sandbox; для uninstall указать фактический путь (GUI или dpkg fallback) |
| API | loopback негативы, VPS live, hosted nightly both | UTC, профиль, модель, стадии, коды, число запросов |
| Пакеты | x64/arm64, SPDX, общий manifest, Sigstore verify; arm64 — build/SPDX only | SHA-256, bundle, лог проверки; установка arm64 отдельной строкой |
| Документация | 4 guard, USER-GUIDE, evidence | ссылки на логи и итоги |

### 2.6. WS6 — клиентская приёмка (человеческий проход)

1. **P0: человеческий гейт.** Один named-оператор на чистой Ubuntu 26.04, DEB (и AppImage smoke), без терминала: установка → папка → ключ → Test/Save → план → три подтверждения → rewind #2 → экспорт → диагностика → удаление. Подписанный чек-лист с UTC, ID цикла, SHA проекта/экспорта/диагностики. Релиз блокируется без этого прохода; агентский прогон его не заменяет.
2. **P0: сбои провайдера глазами пользователя.** В установленном GUI проверить 429, 502, timeout, отсутствующий и отозванный ключ. Требования: человеческий текст, понятное действие, проект не изменён, запрос один, нет ложного «успеха». Приложить текст сообщения и SHA файлов до/после.
3. **P0: стресс экспорта и rewind.** На реальной машине (не TCG) 10 подряд GUI-экспортов JSON и Markdown и 10 загрузок rewind-points без `CLI exceeded its deadline`; либо явный retry/fallback и запись в release notes. Заявление «ускорение без изменения поведения» без этого не принимается.
4. **P1: обновление без повторного ввода.** Копия реального профиля 0.0.4 → 0.0.5: ключ, история, отчёты читаются; USER-GUIDE 0.0.5 опубликован и доступен с релизной страницы; строка про arm64 честная («собран, не установлен»).
5. **P1: холодный старт на реальном железе.** Установленный 0.0.5 на медленной машине: прогресс в UI, нет `sidecar unavailable`, resume после закрытия.
6. **P1: старый профиль важнее нового дефолта.** Сохранённый `shell.json` не перезаписывается новым источником; смена endpoint/модели — только с подтверждением.
7. **P2: evidence вместе с релизом.** Ссылка на ACCEPTANCE-EVIDENCE из release notes, раздел «проверено / не проверено» и известные ограничения.

---

## 3. Порядок и зависимости

0. Ветка `v0.0.5-work` из `16c7a21`, перенос docs и route-патча, коммит.
1. WS1 + тесты на `0.0.5-dev` сборке (быстро, изолированно).
2. WS2 (после WS1, чтобы не конфликтовать в parser/imports).
3. WS3 (параллельно с WS2 на копиях данных, upgrade — на `0.0.5-dev`).
4. WS4 — финальная версия 0.0.5 и пакеты после зелёных WS1–WS3 и полного offline-прогона.
5. WS5 — на точных финальных артефактах 0.0.5.
6. WS6 — человеческий проход и стресс-проверки до тега/релиза; без него релиз заблокирован.

Минимальный порядок коммитов: fast-path → config source → версия/доки → релизные артефакты.

---

## 4. Проверки и команды

```bash
# VPS
d=$HOME/sqwidix-v004.K8CshT; cd $d/repo/harness-app/src-tauri
export PATH="$d/rust/bin:$PATH" CARGO_HOME="$d/cargo"
cargo check --locked
cargo test --locked --lib --test parity --test cycle_runtime --test desktop_upgrade --test renderer_origin --test runner_security

cd $d/repo/harness-app
export PATH="$d/venv/bin:$HOME/sqwidix-v003.dpoBqc/tools/node/node_modules/.bin:$PATH"
pnpm typecheck && pnpm test && pnpm build

cd $d/repo/harness
python -m pytest -m 'not server_deps and not live_eval' --ignore=tests/test_installed_package.py -q
```

Дополнительно: `scripts/test-installed-wheel.sh`, Electron E2E, Tauri E2E, `scripts/run-live-acceptance.sh`, `release-desktop.yml`, `nightly-v004.yml` (both). После rsync на VPS — `touch` изменённых файлов, иначе cargo/pytest пропустят пересборку. Для секретов — `tests/test_secrets_guard.py` и review изменённой фикстуры аттестации.

---

## 5. Риски и откаты

| Риск | Мера |
|---|---|
| Free-маршрут нестабилен (429/503) | Не хардкодить альтернативы; при сбое фиксировать код/стадию; смена маршрута — решение владельца |
| Fast-path меняет порядок импортов | Fallback на полный CLI для help/ошибок; deny-imports; byte-parity; откат — удалить ранний вход |
| Дублирование конфигурации | Один источник + drift-тест; откат — вернуть локальные константы |
| arm64 не установлен нативно | Отметить отдельно; не заявлять установку без проверки |
| Квота/хранилище | Репозиторий public; retention; старые артефакты чистить по разрешению |
| Грязное дерево | Только отдельные worktree; не коммитить чужие изменения |
| Тег/релиз | Только по явному разрешению владельца |

---

## 6. Критерии готовности v0.0.5

1. Fast-path влит, A/B подтверждает ускорение, все тесты и guard зелёные; дедлайн и IPC не менялись.
2. Публичные параметры провайдера в одном источнике; GUI-профиль и старые данные совместимы.
3. Upgrade 0.0.4→0.0.5 и открытие старых сессий/проектов проверены; удаление сохраняет данные.
4. Полная матрица §2.5 пройдена на точных артефактах 0.0.5; live и hosted привязаны к SHA.
5. Подписанный `SHA256SUMS` на 14 позиций проверен `cosign verify-blob`; SPDX и имена совпадают.
6. `ACCEPTANCE-EVIDENCE` v0.0.5 заполнен фактами (хост, UTC, версии, SHA, длительности, ссылки).
7. **Человеческий проход WS6 закрыт:** named-оператор на чистой Ubuntu прошёл путь install → цикл → rewind → экспорт → диагностика → удаление; сбои провайдера и стресс экспорта проверены глазами пользователя.
8. Тег, публикация и release notes — после отдельного решения владельца; evidence приложен к релизу.

---

## 7. Что не входит в v0.0.5

Новые UX-возможности, смена провайдера по умолчанию, изменение IPC-контракта, переписывание rewind/snapshot, отказ от keyless Sigstore без решения владельца.
