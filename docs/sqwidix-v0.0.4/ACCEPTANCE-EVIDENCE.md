# Sqwidix v0.0.4 — приёмка

**Статус: `IN PROGRESS` — не готов к публикации.** Прогоны с локальным fixture-провайдером проверяют настоящий desktop и движок, но не заменяют live-приёмку или ручной клиентский путь. Пакетные результаты относятся только к явно указанным SHA.

**Хост:** `amazon-kokoleka`, отдельная копия `ubuntu`. Если не указано иначе, имена логов ниже относятся к `/home/ubuntu/sqwidix-v004.K8CshT/logs/`; время — UTC 2026-12-02. Локальные полные прогоны не выполнялись.
**Базовая линия:** [v0.0.3 ACCEPTANCE-EVIDENCE](../sqwidix-v0.0.3/ACCEPTANCE-EVIDENCE.md) — 2335 passed / 1 skip / 58 deselected, 385 Vitest, 71 Chromium, mock Electron 1, live_eval 3×, live Electron 2×.

## Phase 0 — документы, сканеры, guard

| Пункт | Доказательство | Результат |
|---|---|---|
| `V4-P0-01` | `./scripts/check-docs`; `python3 -I -B tests/test_check_docs.py -v` | Локально, 2026-12-02: 24 + 7 + 8 документов, 0 ошибок; 11 тестов, в том числе 24 случая с повреждениями в отдельных копиях. |
| `V4-P0-02` | баннеры снимков; правки README; поправка `--check` | Пять баннеров; переходные CLI/UI-аудиты находятся в v0.0.3, ссылки в плане исправлены. Имена колёс сверены с метаданными; поправка v0.0.3 уже была. |
| `V4-P0-03` | [CI docs/guards](../../.github/workflows/acceptance-v004.yml) | Джоб добавлен; его shell-проверки выполнены локально: активные документы, генератор, `server_mode.py` отсутствует, хеш `roles/manifest.json` совпал. Удалённый GitHub Actions run не запускался. |
| `V4-P0-04` | `gen_secret_paths --check`: дрейф → 1, чисто → 0, без записи | Локально: 9 новых CLI-тестов, 34 проверки Python-путей и 3 TS/NFKC passed; исходные хеши и timestamps обоих файлов неизменны. |
| `V4-P0-05` | `python3 -I -B scripts/secret_scan.py`; тесты сканера и точной аттестации | Локально: 4 375 текстовых файлов, 183 точных аттестации, 0 неаттестованных; 17 сфокусированных тестов прошли в раннем прогоне. Новое совпадение или дрейф аттестованного файла дают exit 1. Проверка офлайн. |

Регрессии на `amazon-kokoleka`, 2026-12-02 UTC: Python `2342 passed, 3 skipped, 58 deselected` (17:05; два установочных теста без отдельных wheel-venv и один ожидаемый live skip); Vitest `74 files, 388 passed` (17:04). Логи: `/home/ubuntu/sqwidix-v004.K8CshT/logs/p0-offline-python.txt` и `p0-vitest.txt`. Эти результаты не заменяют обязательные установочные и live-гейты последующих фаз.

## Phase 1 — идентичность `sqwidix`

| Пункт | Доказательство | Результат |
|---|---|---|
| `V4-P1-01` | [Карта имён](./IDENTITY.md), `python3 -I scripts/rename_guard.py`, `tests/test_rename_guard.py` | Четыре негативных/позитивных теста. Guard отдельно применяется к текущему снимку. |
| `V4-P1-02` | `bash scripts/test-installed-wheel.sh` | `amazon-kokoleka`, 2026-12-02: **5 passed, 0 skip**, чистые core/full venv; оба CLI, импорты, wheel происхождение, одинаковый help вне checkout. Лог `p1-wheel-r2.txt`. |
| `V4-P1-03` | `tests/desktop-upgrade.test.ts`, `e2e-electron/desktop-upgrade.spec.ts`, `tests/desktop_upgrade.rs` | Локальный Electron fixture обновления прошёл; 34 целевых TS-теста и 7 отдельных проверок селектора Rust прошли. Полный прогон EC2 и проверка Rust через Cargo отдельно. |
| `V4-P1-04` | полный offline Python; Vitest/Chromium; Electron E2E | `v4-offline-python-r6.txt`: 2 362 passed, 0 skip, 59 deselected с Rust 1.93.1 (21:13). `v4-wheel-final.txt`: 5 passed, 0 skip (20:52). `v4-renderer-chromium-r4.txt`: typecheck, 405 Vitest, 71 Chromium (21:04). `v4-electron-umask002-after.txt`: 2 sandboxed E2E, 7.3 с (21:09, fixture-провайдер). |

## Phase 2 — Tauri runtime и паритет

| Пункт | Доказательство | Результат |
|---|---|---|
| `V4-P2-01` | `cargo --version`; `cargo check --locked`; `cargo build --locked`; `cargo test --locked --lib --test parity --test cycle_runtime --test desktop_upgrade --test renderer_origin --test runner_security` | Cargo 1.93.1; check и build завершились, 24 теста passed, 0 ignored (`v4-tauri-native-final.txt`, 21:01–21:03). |
| `V4-P2-02` | Rust duplex; `node scripts/test-e2e-tauri.mjs` | 4 runtime-теста: настоящий Python с fixture-моделью, stop/close, crash и изоляция, корреляция и resume. Полный нативный Tauri `v4-tauri-e2e-r12.txt` прошёл с `umask 0002` и проверкой sandbox контекста WebView: после штатного закрытия sidecar вышел, свежий процесс возобновил тот же чекпоинт. |
| `V4-P2-03` | матрица CLI/native; `[model]` байт-в-байт; native confirm/picker | Позитивный корпус проверяет argv, stdin, frames и нативные результаты. Tauri r9: выбор папки, отказ в сохранении, повторное сохранение, HTTP 200 от fixture. Приватность ключа и точный TOML дополнительно покрыты нативными тестами. |
| `V4-P2-04` | origin; recursive redaction; NFKC `.ｅｎｖ`; native consent | 2 origin + 2 runner + 4 duplex passed; тесты ключа, диалогов и привязки preview входят в те же 24 Cargo-теста. |
| `V4-P2-05` | `cargo test --locked --test parity`; `pnpm test` | 5 Rust, включая успешное поведение каждой операции; тот же поведенческий корпус проверяет Electron через Vitest. |

## Phase 3 — пакеты, движок, первый запуск

| Пункт | Доказательство | Результат |
|---|---|---|
| `V4-P3-01` | движок внутри `.deb`/AppImage; чистая машина без Python/Node | Оба финальных amd64 DEB установлены в отдельных чистых Ubuntu 26.04 без системных Python/Node. Встроенный CLI запускался непривилегированным пользователем. Полные GUI-сценарии Tauri с движком из извлечённого DEB и AppImage прошли на VPS, отдельно от чистых контейнеров. |
| `V4-P3-02` | actions по SHA; locked install; `Sqwidix-*`; SHA256SUMS/подпись/SBOM | Собраны три amd64-пакета и три локальных SPDX SBOM (Syft 1.33.0, 10 найденных компонентов в каждом, `v4-x64-spdx-local.txt`); `sha256sum -c` подтвердил все 7 файлов, включая launcher. Hosted workflow настроен на x64/arm64 и Sigstore; фактические arm64 и подпись ещё не проверены. |
| `V4-P3-03` | sandbox assert в рантайме; `--no-sandbox` → fail | Оба финальных Tauri payload: флаг и два опасных env-переключателя дают exit 1 (`p3-sandbox-negative-current-engine.txt`). Полный GUI потребовал `NoNewPrivs=1`, `Seccomp=2` и вложенный PID namespace WebKit. AppImage открылся и штатно закрылся с FUSE и без FUSE при штатной короткой длине временных путей (`p3-appimage-launch-current-engine-r4.txt`); два smoke с глубокой временной директорией не прошли WebKit handshake. В Electron E2E проверен sandbox-gated preload; Chromium sandbox после установки на чистом Ubuntu Desktop отдельно не проверен. |
| `V4-P3-04` | первый запуск и модель через UI, без терминала | Автоматизированный путь в обоих окнах прошёл: выбор папки, явные режимы, вставка синтетического ключа, нативное согласие, Test/Save; HTTP 200 получен от fixture. Ручной clean-install E2E с реальным провайдером не выполнен. |
| `V4-P3-05` | uninstall: остатки перечислены; проект цел | Удаление финальных Tauri и Electron DEB прошло на Ubuntu 26.04; SHA файлов проекта и профиля остались прежними, для Tauri проверен также файл сессии. Остатки перечислены в [руководстве](./USER-GUIDE.md#что-остаётся-после-удаления). |

### Проверенные amd64-артефакты

| Артефакт | Размер, байт | SHA-256 | Логи |
|---|---:|---|---|
| Tauri `Sqwidix-0.0.4-linux-x64.deb` | 179 813 872 | `07b1bdae5c3ac3dd8427db496df6461eb18b592cee103b88ccd96187e9fb6af4` | `p3-tauri-artifacts-current-engine.txt`, `p3-tauri-native-current-engine.txt`, `p3-cleanroom-debs-current-engine.txt` |
| Tauri `Sqwidix-0.0.4-linux-x64.AppImage` | 77 224 440 | `76557d3dbdf0d5e08f70f223768f4d74a3a8a728fac6d3b7070a33540c9088c5` | `p3-tauri-artifacts-current-engine.txt`, `p3-tauri-native-current-engine.txt`, `p3-appimage-launch-current-engine-r4.txt` |
| `Sqwidix-Electron-0.0.4-linux-amd64.deb` | 162 260 340 | `17f76e662de25cef7716fdb72ad8d14736a029af2054768b2e46ec6540d49b43` | `p3-electron-artifact-current-engine.txt`, `p3-manifest-current-engine.txt`, `p3-cleanroom-debs-current-engine.txt` |

Неподписанный набор с тремя SPDX SBOM и сверенным `SHA256SUMS`: `/home/ubuntu/sqwidix-v004.K8CshT/v004-final-source.8SbvxntF/release-manifest.8VkrOiRY/`. Это сборки 21:22–21:25 с текущим движком; сверены исходники `snapshot.py`, `sidecar.py` и другие модули. Ранние хеши не перенесены на новый набор. AppImage от стандартного GTK relocator (SHA `bda38a36…`) **не является кандидатом**: пути sandbox helpers становятся относительными. Текущий образ использует системные WebKitGTK и sandbox helpers, не меняя политику хоста. Полный E2E из извлечённого AppImage подтверждён на VPS, не в чистом контейнере.

## Phase 4 — rewind

| Пункт | Доказательство | Результат |
|---|---|---|
| `V4-P4-01` | `pytest tests/test_cycle_artifacts_cli.py tests/test_cycle_snapshot.py tests/test_atomic_write.py tests/test_roles_eval_benchmark.py -m 'not live_eval'` | 26 passed, 1 live deselected (`v4-rewind-guards-final.txt`, 21:06). В том числе байтовая и файловая квоты, ENOSPC до мутации, no-follow, прерванный intent, recovery и GC с сохранением доказательств. |
| `V4-P4-02` | preview/apply привязаны к target; CAS-конфликт | CLI отклоняет чужой target и сравнивает с текущими байтами; оба хоста держат proof вне renderer. Нативный отказ оставляет третью версию, подтверждение восстанавливает вторую. |
| `V4-P4-03` | RPC доступных точек; три записи → откат на вторую в Python/Electron/Tauri | Python CLI + Electron `v4-electron-current-engine.txt` + Tauri `p3-tauri-native-current-engine.txt`: проверено точное содержимое второй записи, не только сообщение интерфейса. |

## Phase 5 — MCP, CI, live

| Пункт | Доказательство | Результат |
|---|---|---|
| `V4-P5-01` | решение `V4-O1`, Python + renderer | stdio — единственный исполняемый транспорт. HTTP — только отдельная проверка connectivity, без исполнения инструментов. MCP/desktop-workspace входят в зелёную Python-регрессию; UI/bridge — в 405 Vitest. |
| `V4-P5-02` | [CI v0.0.4](../../.github/workflows/acceptance-v004.yml); wheel/Rust без skip | На VPS прошли Python, wheel, Vitest/Chromium, Rust и нативные E2E; self-install/Rust JUnit — 36 passed, 0 skip (`v4-self-install-rust-final.txt`). `roles/manifest.json` неизменён. **Hosted GitHub Actions не запускался**; локальный x64 SPDX-набор проверен, общая подпись и arm64 не подтверждены. |
| `V4-P5-03` | `bash scripts/run-live-acceptance.sh`, закреплённый `mango367/deepseek-v4.1-flash-1017`; контролируемый HTTP 502 | `v4-live-r2.txt`: 1 passed, 2 deselected, 112.66 с, статус 0 в 21:05; обе live-fixture проверки прошли. Контролируемый loopback HTTP 502: один запрос, затем `model_error`/partial (`v4-rewind-guards-final.txt`); это не 502 реального провайдера. Первый реальный прогон (`p5-live.txt`, 17:58) не сформировал полный отчёт `clean_repo` и остаётся failed. Hosted nightly не запускался. |

## Клиентский путь (обязателен для релиза)

| Шаг | Доказательство | Результат |
|---|---|---|
| Install | `.deb`/AppImage на чистой Ubuntu | Оба DEB: clean-container install/CLI прошли. AppImage: старт на подготовленном VPS, с FUSE и без FUSE. Clean Desktop GUI-гейт остаётся открыт. |
| First run | чеклист, режим явно | Выбор проекта и переход от симуляции к реальному циклу проверены нативными E2E. Ручной проход не выполнен. |
| Model | ключ создан/выбран в UI, Test/Save | `p3-native-final-private-key.txt`: Test не записал ключ; Save после нативного согласия сохранил файл `0600`, значение отсутствует в `shell.json`. Синтетический ключ, fixture HTTP 200. |
| Cycle | реальный провайдер, план, права, правка | Полный цикл с fixture прошёл в обоих Desktop; отдельный реальный live-бенчмарк прошёл в Python CLI-контуре. Совмещённый ручной сценарий установленного GUI с реальным провайдером не выполнен. |
| Rewind | откат на вторую из трёх записей | Обе нативные программы и Python CLI подтвердили совпадение байтов второй записи. |
| Export/diagnostics | файлы `0600`, без секретов | Нативные mock E2E сверили файлы и редактирование секретов; Tauri сравнил байты UI и диска. |
| Uninstall | удаление, список остатков, проект цел | Оба DEB удалены из чистых контейнеров; данные проекта/профиля сохранены. Не заменяет ручной Desktop-прогон. |

### Отдельная среда для ручной приёмки `V4-P3-04`

2026-12-02, 21:53–21:54 UTC: на `amazon-kokoleka` готова отдельная чистая Ubuntu 26.04.1 LTS amd64 в QEMU TCG (`ubuntu-desktop-minimal 1.570.4`, GDM active, `seat0` greeter; GDebi и Synaptic). База — подписанный Ubuntu cloud image с SHA-256 `7b90593f5532b49b7e3fe3d2743f0d1f0d822e5b07cebcd8e00c0df8069ecab9` (`gpgv` и `sha256sum -c` прошли). Sqwidix и его текущий/старый профиль отсутствуют. Tauri x64 DEB с SHA из таблицы Phase 3 доставлен на Desktop, но намеренно не установлен. Ограничение AppArmor userns активно; TLS к закреплённому провайдеру проверен без ключа и без запроса к API. Исходный SHA `message.txt`: `da68f54607d5f5644954096ce1597c006c5bb9f2497e07441bf064b81003ef8a`. В Desktop штатно присутствует системный Python, Node отсутствует; независимость движка от обоих доказана отдельным минимальным clean-container прогоном. Консоль — через SSH-туннель на loopback. Логи: `/home/ubuntu/sqwidix-v004.K8CshT/p3-manual-desktop.wdYUSYq1/proof/desktop-baseline-verified.txt` и `hand-off-checks.txt`.

Это доказательство подготовки среды, **не** результат ручной приёмки. Для зачёта оператор в гостевой GUI устанавливает DEB, настраивает реальную модель, подтверждает план и три записи, проверяет откат к №2 и экспорт, затем удаляет пакет. Ключ не копируется из тестового хоста в гостя; оператор вводит ключ непосредственно в Sqwidix. Нужны подтверждение оператора, время, модель/HTTP-исход, ID цикла и контрольные суммы до/после удаления. Не прикладывать значения ключей или содержимое полей с секретами.

**Частичный агентский проход (2026-12-03 00:00–03:00 UTC).** Владелец поручил агенту пройти путь самостоятельно; это **не** человеческая приёмка. Использован чистый гостевой диск из абзаца выше; установка выполнена через штатный **Software Install** с нативным polkit-подтверждением (`dpkg`: `sqwidix 0.0.4`, профиль `sqwidix-tauri` загружен). Реальный провайдер настроен через UI: HTTPS-адрес и точная модель `mango367/deepseek-v4.1-flash-1017` сохранены после нативного согласия, **Test model** вернул `HTTP 200`; значение ключа не читалось инструментами. Файл провайдера был подключён к VM как read-only 9p (0600, владелец `tester`) и выбран в штатном диалоге файла.

**Блокер ручного/агентского цикла в этой среде:** в QEMU TCG прогрев `sqwidix sidecar` занимает **14.75 с** (измерено на госте), что упирается в 15-секундный ACK-таймаут супервизора; UI показывает `sidecar unavailable: sidecar exited before acknowledging start`. Тот же код супервизора проходит полный цикл на bare-metal VPS (`p3-tauri-native-current-engine.txt`, `v4-tauri-e2e-r12.txt`), поэтому это ограничение эмуляции (медленный холодный старт), а не воспроизведённый баг продукта; для релиза остаётся проверить старт на реальном железе и, при желании, смягчить ACK-таймаут. Проверки `Seccomp=2`, `NoNewPrivs=1` и вложенный PID namespace процесса WebKit подтверждены для **установленного** экземпляра. Шаги rewind/export/uninstall через UI в этой VM **не выполнены** и остаются открытыми; никакие контрольные суммы «после удаления» не заявлены.

**Обновление 2026-12-03 (START_ACK).** Блокер устранён в коде: `harness-app/src-tauri/src/cycle/process.rs` даёт команде `start` отдельный дедлайн `START_ACK = 60s` вместо общего 15s; регрессия `slow_cold_start_is_accepted_within_the_start_deadline` (sidecar отвечает через 17s) проходит вместе с `cycle_runtime` 5/5 и `parity` 5/5 (`v4-cycle-timeout-test-r3.txt`). Пересобраны Tauri-пакеты с исправлением: `Sqwidix-0.0.4-linux-x64.deb` SHA-256 `3668bc844eb5bbc52662e43af93c177edd164137079bed54930ebcfd75ddaa31` (179 815 258 байт) и AppImage `149cbc57c7b48925362529d64b35f358e014ec10e45d9051d0d62934152fb1be` (77 220 344 байт); Electron DEB не менялся (`17f76e66…`). В той же гостевой VM удаление исходного пакета прошло через **GNOME Software + polkit** (`dpkg.log`: `remove sqwidix:amd64 0.0.4` в 11:42 UTC). Установка уже исправленной сборки и полный GUI-цикл в VM остаются невыполненными и перенесены в [план v0.0.5](../sqwidix-v0.0.5/PLAN.md).

## Правила заполнения

- Только факты: команда, хост, дата/время UTC, числа, путь к артефакту.
- Skip установочных/Rust-тестов — не прохождение.
- Live: фиксировать модель и `HTTP 200`; `502` — `FAILED`.
- Секреты не записывать; только пути и права.
- Клиентский путь проходит человек через UI, без тестовых хелперов.
