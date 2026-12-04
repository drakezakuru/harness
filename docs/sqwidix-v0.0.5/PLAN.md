# Sqwidix v0.0.5 — закрытие v0.0.4 и стабилизация

**Статус:** план. Решение владельца 2026-12-03: сначала закрыть v0.0.4, затем выпускать 0.0.5.
**Цель:** довести релиз v0.0.4 до полной приёмки (ручной клиентский путь, hosted CI, arm64, подпись) и вынести в 0.0.5 только то, что останется после этого. Этот документ самодостаточен: исполнитель не должен опираться на переписку или память сессии.

**Связанные документы:** [v0.0.4 PLAN](../sqwidix-v0.0.4/PLAN.md), [v0.0.4 ACCEPTANCE-EVIDENCE](../sqwidix-v0.0.4/ACCEPTANCE-EVIDENCE.md), [v0.0.4 USER-GUIDE](../sqwidix-v0.0.4/USER-GUIDE.md), [SESSION-HANDOFF](../sqwidix-v0.0.4/SESSION-HANDOFF.md).

---

## 0. Инварианты (не нарушать)

1. **Секреты:** ключи/пароли только в файлах `0600` вне git; значения не печатать в чат, логи, отчёты. Живой ключ провайдера — только внешний профиль на тестовом VPS; в гостевую VM он попадает лишь как read-only 9p-файл и выбирается в UI Sqwidix.
2. **Публикация:** push/tag/release — только по отдельному разрешению владельца. Hosted CI можно проверить push-ем ветки лишь если владелец это разрешил в текущей сессии.
3. **Замороженный IPC:** `harness:rpc`, `harness:event`, `window.harnessDesktop`, `harness_rpc` не переименовывать.
4. **Sandbox:** `--no-sandbox`, `WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS`, `WEBKIT_ENABLE_DEBUG_PERMISSIONS_IN_SANDBOX` запрещены; отсутствие sandbox = отказ запуска.
5. **Тесты:** полные прогоны только на `amazon-kokoleka`; локально — быстрые точечные проверки.
6. **Гейт:** зелёные тесты не заменяют ручной клиентский путь; mock/live не подменяют друг друга; `HTTP 502` = FAILED.
7. **Документы:** `./scripts/check-docs`, `python3 -I -B scripts/secret_scan.py`, `python3 -I -B scripts/rename_guard.py`, `python3 -I -B scripts/gen_secret_paths.py --check` должны быть зелёными до любых «готово».

---

## 1. Входное состояние (факты на 2026-12-03)

### 1.1. Код и исправления

- Ветка `ui/harness-studio-redesign`, HEAD `6cb7182`. Рабочее дерево сильно изменено — не перезаписывать чужие правки.
- Исправлен блокер медленного старта: `harness-app/src-tauri/src/cycle/process.rs`, константа `START_ACK = 60s` для команды `start` (общий дедлайн остаётся 15s).
- Регрессия `harness-app/src-tauri/tests/cycle_runtime.rs::slow_cold_start_is_accepted_within_the_start_deadline` (sidecar отвечает через 17s).
- Результаты: `cycle_runtime` 5/5 (включая slow-start), `parity` 5/5; лог `/home/ubuntu/sqwidix-v004.K8CshT/logs/v4-cycle-timeout-test-r3.txt`.

### 1.2. Артефакты (актуальные для проверки исправления)

| Артефакт | Байт | SHA-256 |
|---|---:|---|
| `Sqwidix-0.0.4-linux-x64.deb` (новый, START_ACK) | 179 815 258 | `3668bc844eb5bbc52662e43af93c177edd164137079bed54930ebcfd75ddaa31` |
| `Sqwidix-0.0.4-linux-x64.AppImage` (новый) | 77 220 344 | `149cbc57c7b48925362529d64b35f358e014ec10e45d9051d0d62934152fb1be` |
| `Sqwidix-Electron-0.0.4-linux-amd64.deb` (не менялся) | 162 260 340 | `17f76e662de25cef7716fdb72ad8d14736a029af2054768b2e46ec6540d49b43` |

Путь сборки: `/home/ubuntu/sqwidix-v004.K8CshT/v004-startack.7P2gtQCq/art/`. Старый манифест `release-manifest.8VkrOiRY/` содержит прежние Tauri SHA — **устарел**, его нельзя публиковать.

### 1.3. Что уже доказано

- Python offline: 2 362 passed, 0 skip (`v4-offline-python-r6.txt`).
- Vitest 405 / Chromium 71 / typecheck+build; Electron sandboxed E2E 2/2; Tauri native E2E проходил на прежней сборке.
- Чистая установка/удаление Tauri DEB в Ubuntu 26.04 (контейнер), CLI движка без системных Python/Node, сохранение проекта/профиля/сессии.
- В гостевой VM: установка исходного DEB через **GNOME Software Install + polkit**; настройка реального провайдера через UI (`https://api.zakapi.tech/v1`, `free/deepseek/deepseek-v4.1-flash-1017:free`, Test model → HTTP 200, Save; до 2026-12-03 проверка шла на `mango367/deepseek-v4.1-flash-1017`, у которого провайдер ограничил маршрут HTTP 429); удаление через **GNOME Software + polkit** (`dpkg.log`: `remove sqwidix:amd64 0.0.4`, 11:42 UTC).
- Установленный бинарник: `WebKitWebProcess` с `Seccomp=2`, `NoNewPrivs=1`, вложенный PID namespace.

### 1.4. Что осталось (гейты 0.0.4)

1. Установить **исправленную** сборку и пройти полный GUI-цикл с реальным провайдером: план → три записи → rewind #2 → экспорт → диагностика.
2. Удаление после этого прогона с проверкой сохранности проекта/профиля/артефактов (snapshots до/после).
3. Hosted CI (`acceptance-v004.yml`) — зелёный прогон.
4. Release pipeline: arm64 (ubuntu-22.04-arm), Sigstore keyless подпись, SPDX в workflow, финальный `SHA256SUMS`, проверка имён `Sqwidix-*`.
5. Nightly live: успешный и провальный (502 → `model_error`) след в hosted-среде.
6. Обновить таблицу ACCEPTANCE-EVIDENCE и зафиксировать финальные SHA/логи.

---

## 2. Среда для ручного пути

### 2.1. VPS и каталоги

- Хост: `amazon-kokoleka` (Ubuntu 26.04, 8 vCPU, без KVM).
- Рабочий каталог: `/home/ubuntu/sqwidix-v004.K8CshT/` (repo, venv, rust, cargo, logs, артефакты).
- Инструменты: `~/sqwidix-v003.dpoBqc/tools/{node,python,browsers}`, Rust `1.93.1` в `$d/rust/bin`.
- Живой профиль: `~/.harness/smoke-zakapi.toml` и `~/.harness/keys/zakapi.key` (`0600`); значение не читать.

### 2.2. Гостевая VM (уже создана)

- Каталог: `/home/ubuntu/sqwidix-v004.K8CshT/p3-manual-desktop.wdYUSYq1/` (vm, seed, proof, download).
- Контейнер: `sqwidix-p3-manual-wdYUSYq1` (QEMU TCG, `-m 8G -smp 4`, VNC 127.0.0.1:5900 → порт 16080, SSH 16081).
- База: официальный Ubuntu 26.04 cloud image, SHA `7b90593f…`; cloud-init поставил `ubuntu-desktop-minimal`, GDM, GDebi, Synaptic, Nautilus.
- Гостевые учётки: `tester` (пароль в `guest-login.pass`, `0600`) и `proof` (ключ `guest-proof`, `0600`).
- Файл `vnc.pass` (`0600`) хранит пароль VNC; команда `set_password` доступна через QMP-сокет `vm/qmp.sock`.
- Профиль Sqwidix в госте: `~/.local/share/com.drakuru.sqwidix/` (shell.json, sessions/desktop.toml), ключ провайдера монтируется в `/home/tester/provider-input/zakapi.key` через read-only 9p.
- Проверенный DEB лежит на `~/Desktop/Acceptance/` внутри гостя.

Команда монтирования ключа (в госте, повторять после ребута):

```bash
sudo install -d -m 0700 -o tester -g tester /home/tester/provider-input
sudo mount -t 9p -o trans=virtio,version=9p2000.L,ro,nosuid,nodev,noexec,access=1000 sqwidix-provider /home/tester/provider-input
```

### 2.3. Доступ к консоли (локально)

Фоновые процессы между ходами умирают: туннель и сервер консоли нужно поднимать **в том же ходе**, где идёт браузерная работа.

```bash
# 1) SSH-туннель только на loopback
ssh -N -T -L 127.0.0.1:16080:127.0.0.1:16080 amazon-kokoleka &

# 2) приватная копия noVNC (H.264-предчек отключён: IAB не имеет WebCodecs)
python3 -I -B /home/deck/.cache/sqwidix-v004-manual.a7pEYIxV/serve-console.py \
  /home/deck/.cache/sqwidix-v004-manual.a7pEYIxV &

# 3) страница-консоль (передаёт пароль VNC и, по кнопке, пароль tester)
#    http://127.0.0.1:16086/operator.html
```

Особенности:

- Вкладка IAB живёт только пока жив сервер; после падения создать новую через `agent.browsers.open(...)`.
- Сон экрана: `gsettings set org.gnome.desktop.session idle-delay 0` и `lock-enabled false` уже применены; при блокировке — разбудить вводом и ввести пароль кнопкой `Enter guest password and submit`.
- VNC-пароль и пароль tester не печатать; они читаются страницей из `access.txt` (`0600`) через закрытые маршруты `/operator-vnc`, `/operator-guest`.

### 2.4. Управление GUI через AT-SPI (надёжнее координат)

В гостя установлен `python3-pyatspi`. Скрипт `/tmp/ui.py` (создаётся заново, если VM перезапускалась):

- `list|click <pid> <role> <name-prefix>` — список/нажатие кнопок (`role=button`, `check box`…).
- `get <pid> entry <name>` — прочитать текст поля.
- `setv <pid> entry <name> <text>` — ввод с проверкой; известен дефект: первый символ/часть строки могут теряться при быстрой инъекции. Если `MISMATCH`, повторить; текст держать коротким, латиницей.

Полезные имена: `Start` (после нажатия становится `Starting…`), `Approve edits`, `Allow once`, `Preview rollback`, `Apply rollback`, `Export cycle`, `Uninstall`.

Проверка процессов установленного приложения (без GUI):

```bash
pgrep -u tester -x sqwidix-desktop
sudo grep -E '^(NSpid|NoNewPrivs|Seccomp):' /proc/<web_process_pid>/status
```

---

## 3. Runbook: закрыть клиентский путь 0.0.4

### Шаг 1. Поставить исправленную сборку

Пакет `sqwidix-0.0.4-startack.deb` уже доставлен в `~/Desktop/Acceptance/` гостя (SHA `3668bc84…`). Если его нет — скопировать scp-ем и `install -o tester -g tester -m 0644`.

Предпочтительный GUI-путь:

1. `Files → Desktop/Acceptance → двойной клик по sqwidix-0.0.4-startack.deb`.
2. GNOME Software → **Install** → polkit-пароль tester.
3. Проверить: `dpkg-query -W -f='${db:Status-Abbrev} ${Version}\n' sqwidix` → `ii 0.0.4`; `/usr/bin/sqwidix-desktop` существует; профиль `sqwidix-tauri` загружен.

Если Software показывает «Unable to Show App Details» или не даёт Install (та же версия), допустимый запасной путь: удалить пакет через Software («Uninstall» + polkit), затем снова открыть локальный DEB и нажать Install. CLI `dpkg -i` — только как последнее средство, с пометкой в приёмке.

### Шаг 2. Запустить приложение и цикл

1. Запустить Sqwidix из GNOME (значок приложения).
2. Профиль уже содержит провайдера и ключ (проверить `shell.json`: `model=free/deepseek/deepseek-v4.1-flash-1017:free`, `baseUrl=https://api.zakapi.tech/v1`). При необходимости повторить `Test model` → HTTP 200.
3. Включить **Use real cycles** (Settings → General), режим `ask`, **Plan before edit** включён.
4. Цель (короткая, латиницей): «Change only message.txt by writing three separate revisions: first, second, third. Do not touch other files. Plan should list only message.txt.»
5. Start → дождаться плана → **Approve edits** → ответить на вопрос (если появится) → три раза **Allow once** (по одному на запись).

Ожидаемо: три `write` в `message.txt`, без других изменений.

### Шаг 3. Rewind #2, экспорт, диагностика

1. Rewind → выбрать **After write #2** → **Preview rollback** → **Apply rollback** → нативное подтверждение.
2. Проверить содержимое файла: ровно `second\n`.
3. Export → формат `json` → **Export cycle** → подтверждение; Diagnostics → **Create diagnostics bundle** → подтверждение.
4. Артефакты: `…/sessions/exports/*.json`, `…/sessions/diagnostics/*.json` — `0600`, без секретов.

### Шаг 4. Снимки и удаление

```bash
# до удаления
proof-collector before-remove   # см. collector в p3-manual-desktop.../proof/collect-after-ui.sh
# удалить пакет через GNOME Software (Uninstall + polkit)
proof-collector after-remove
verify-uninstall                 # diff SHA проекта/профиля/ключей и артефактов
```

Проект `~/Documents/Sqwidix-demo/message.txt` должен остаться с содержимым второй записи; профиль, ключ, экспорт и диагностика — на месте.

### Шаг 5. Записать доказательства

В [ACCEPTANCE-EVIDENCE v0.0.4](../sqwidix-v0.0.4/ACCEPTANCE-EVIDENCE.md):

- время UTC, точный SHA установленного DEB, модель, `HTTP 200`;
- ID цикла, три `write_seq`, SHA второй записи, факт применения отката;
- пути и права артефактов; SHA проекта до/после удаления;
- пометка «проход выполнен агентом/человеком» — честно.

---

## 4. Автоматические проверки перед финалом

На VPS (в порядке дешевизны):

```bash
d=$HOME/sqwidix-v004.K8CshT; cd $d/repo/harness-app/src-tauri
export PATH="$d/rust/bin:$PATH" CARGO_HOME="$d/cargo"
cargo check --locked
cargo test --locked --lib --test parity --test cycle_runtime \
  --test desktop_upgrade --test renderer_origin --test runner_security

cd $d/repo/harness-app
export PATH="$d/venv/bin:$HOME/sqwidix-v003.dpoBqc/tools/node/node_modules/.bin:$PATH"
pnpm typecheck && pnpm test && pnpm build

cd $d/repo/harness
python -m pytest -m 'not server_deps and not live_eval' \
  --ignore=tests/test_installed_package.py -q
```

Дополнительно: `scripts/test-installed-wheel.sh` (5 passed, 0 skip), Electron E2E (2 passed), Tauri E2E (полный цикл, включая закрытие/резюм), `scripts/run-live-acceptance.sh` на закреплённом профиле.

**Внимание:** `rsync -a` сохраняет старый mtime — после синхронизации исходников на VPS делать `touch` изменённых файлов, иначе cargo/pytest пропустят пересборку (уже случалось).

---

## 5. Оставшиеся релизные гейты (P5)

### 5.1. Hosted CI

- Workflow `acceptance-v004.yml` (docs/guards, offline+wheels, renderer/Chromium, desktop-native с Tauri E2E).
- Запустить можно только с разрешения владельца: push ветки или `workflow_dispatch` из его репозитория.
- Проверить отсутствие skip в установочных/Rust-тестах (JUnit scope уже используется).

### 5.2. Release pipeline

- `release-desktop.yml`: x64 и arm64, `--frozen-lockfile`, `--locked`, `Sqwidix-*`, SPDX, `SHA256SUMS` (сейчас ожидается 14 строк: 2 arch × (deb+electron deb+AppImage+run.sh+3 SPDX) — пересчитать при изменении состава).
- arm64 собирать на `ubuntu-22.04-arm`; проверить, что `freeze-engine.py` берёт aarch64-архив (пин уже есть).
- Sigstore: keyless `cosign sign-blob` + `verify-blob` с `--certificate-identity` workflow.
- Локальный манифест пересобрать из **финальных** артефактов; старый `release-manifest.8VkrOiRY` не публиковать.

### 5.3. Nightly live

- `nightly-v004.yml` требует `vars.SQWIDIX_ENABLE_LIVE=1` и секрет `SQWIDIX_LIVE_PROVIDER_KEY`.
- Успешный прогон и отдельный негативный (502 → `model_error`) должны быть в hosted-логах.

### 5.4. Документация

- Обновить SHA/даты/логи во всех таблицах, USER-GUIDE при изменении поведения.
- `ACCEPTANCE-EVIDENCE` не помечать завершённой, пока ручной путь и hosted-гейты не закрыты.

---

## 6. Известные ловушки и решения

| Симптом | Причина | Решение |
|---|---|---|
| `sidecar exited before acknowledging start` | холодный старт >15s (TCG/медленный диск) | исправлено `START_ACK=60s`; не откатывать |
| Cargo/pytest не видят правок после rsync | сохранён mtime | `touch` файлов на VPS |
| noVNC не инициализируется в IAB | нет `WebCodecs H.264` | приватная копия viewer с `supportsWebCodecsH264Decode=false` |
| Экран VM чёрный | DPMS Off + блокировка | разбудить вводом; ввести пароль tester; idle-delay уже 0 |
| `gdebi`/`pkexec` из SSH падают с «textual authentication agent» | нет controlling tty | запускать GUI-установку из сессии (Files/Software); pkexec из SSH не использовать |
| Software не предлагает Install для той же версии | version equality | удалить пакет через Software и установить заново |
| AT-SPI ввод теряет символы | быстрая инъекция | короткий текст, `setv` с проверкой и повтором |
| AppImage падает `bwrap not found` | GTK-плагин Tauri переписал пути WebKit | собирать AppImage скриптом `packaging/repack-appimage.sh` (системный WebKit, без библиотеки внутри) |
| Фоновые туннели умирают | процессы живы только в рамках хода | поднимать туннель+консоль в том же ходе, где идёт браузер |

---

## 7. Definition of done

1. Ручной путь (или явно помеченный агентский) на установленной исправленной сборке: install → real provider HTTP 200 → plan/grants → 3 writes → rewind #2 → export/diagnostics `0600` → uninstall; проект/профиль целы.
2. `cargo` (все наборы, включая slow-start), Python offline, Vitest/Chromium, Electron E2E, Tauri E2E — зелёные, без skip.
3. Hosted CI зелёный; arm64-пакеты собраны; Sigstore-подпись проверена; SPDX и `SHA256SUMS` приложены.
4. `ACCEPTANCE-EVIDENCE.md` содержит команды, хост, UTC, числа, SHA и пути логов; `check-docs`/`secret_scan`/`rename_guard`/`gen_secret_paths --check` зелёные.
5. Только после этого — решение владельца о теге/публикации.

---

## 8. Порядок выполнения

1. Пересобрать и зафиксировать финальные артефакты (после любых правок кода): Tauri deb+AppImage, Electron deb; пересчитать SHA/размеры; сгенерировать SPDX локально.
2. Прогнать автоматические наборы (раздел 4).
3. Пройти runbook (раздел 3) в VM; записать доказательства.
4. Закрыть hosted CI/arm64/подпись/nightly (с разрешения владельца на push).
5. Обновить документы и только затем обсуждать тег v0.0.4.
6. Всё, что останется после этого (новые функции, улучшения UX) — отдельный скоуп v0.0.5 поверх закрытого 0.0.4.
