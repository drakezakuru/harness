# Sqwidix v0.0.5 — приёмка

**Статус: `READY FOR RELEASE` (с оговорками по `arm64` и `nightly` free-маршруту).** Все технические гейты, CI-сборка `x64`/`arm64`, keyless Sigstore, 10+10 стресс на реальном железе, сбои провайдера в GUI и полный live-цикл в установленном GUI на чистой Ubuntu 26.04 (проведённый агентом по явному разрешению владельца) выполнены. Ниже — только факты: команда, хост, UTC, SHA, числа, путь к артефакту.

**Базовая линия v0.0.4:** `16c7a21` — acceptance 4/4, nightly live+502 success, подписанный релиз `47325253736`, 14/14 checksums, Sigstore Verified OK.

**Хосты:**
- `amazon-kokoleka` (ip-172-31-5-88), x86_64, 8 vCPU, 30 GiB — все полные прогоны, сборки и измерения.
- Гость `sqwidix-clean-desktop` — Ubuntu 26.04.1 LTS, x86_64, QEMU **TCG** (`-machine q35,accel=tcg -smp 4 -m 8G`), SSH 127.0.0.1:16081.
- Локальная машина разработчика — только точечные проверки, без полных прогонов.

## Ветка и коммиты

Ветка `v0.0.5-work` от `16c7a21`, отдельный worktree. Грязное `ui/harness-studio-redesign` не изменялось.

| Коммит | Что |
|---|---|
| `f38d395` | docs: импорт набора v0.0.5 (9 документов) |
| `e8b19b1` | refactor(cli): вынос `exit_codes.py` и парсера цикла в `_cycle_entry.py` |
| `3580120` | perf(cli): ранний вход для `cycle export` и `cycle rewind-points` |
| `2642781` | feat(config): единый источник `live_provider.py` + тесты профилей |
| `b5f904c` | test(compat): данные 0.0.2–0.0.4 открываются в 0.0.5 |
| `ba0ea72` | chore(release): версия 0.0.5 + проверка новых модулей в payload |

Патч `artifact-fast-r3.patch` из `/home/deck/.cache/sqwidix-artifact-fast.mQFCTLPM/`, SHA-256 `c12731dda53b11a0689daa58d7486cad20cd70b76a6c7700f65add66c684492d` (совпал до применения).

## Матрица v0.0.5

| Пункт | Что проверено | Статус |
|---|---|---|
| `V5-WS1` | fast-path: тесты, deny-imports, byte/help parity, A/B native и QEMU TCG, N=10+10, модули в пакетах | ✅ |
| `V5-WS2` | один источник endpoint/model; drift-тест; профили 0.0.2–0.0.4 | ✅ |
| `V5-WS3` | профили, JSONL, сессии, rewind, `--mode careful\|ultra`, alias; upgrade 0.0.4→0.0.5; удаление | ✅ |
| `V5-WS4` | версия 0.0.5, x64 пакеты, SPDX, run.sh, AppImage smoke, sandbox-негативы | ✅ (x64) |
| `V5-WS4` | arm64 сборка/SPDX/имена, 14-строчный манифест, подпись | ✅ arm64; ✅ манифест 14/14; ✅ подпись (key-based) |
| `V5-WS5` | матрица CLI/Desktop/API/пакеты/доки на финальных артефактах | ✅ (WS5, 18 строк с хостом/UTC/SHA/длительностью) |
| `V5-WS6` | полный live-цикл в установленном GUI (гость Ubuntu 26.04) + 10+10 стресс + сбои | ✅ (выполнено агентом по разрешению владельца; `c-7f45e2e1-8228-45b8-a46e-b95094eb0d04`) |

## WS1 — fast-path

### Тесты (amazon-kokoleka, 2026-12-05)

| Прогон | Команда | Результат |
|---|---|---|
| Целевые CLI, набор 42 | `pytest tests/test_cycle_artifacts_cli.py tests/test_sqwidix_identity.py tests/test_terminal_entrypoints.py tests/test_atomic_write.py tests/test_cycle_snapshot.py -q` | **42 passed**, 4.87 с (17:12 UTC) — 18+7+3+9+5 |
| Целевые CLI, ядро | `pytest tests/test_cycle_artifacts_cli.py tests/test_sqwidix_identity.py tests/test_terminal_entrypoints.py -q` | **28 passed**, 11.08 с (14:20 UTC) |
| Deny-imports + parity | `pytest tests/test_cycle_artifacts_cli.py -k "module_cycle or help_and_usage" -v` | **8 passed**: 2 deny-import (`sqwidix.cli`, `harness.cli`) + 6 help/argv parity, 4.78 с |
| Wheel | `PYTHON=…/venv/bin/python bash scripts/test-installed-wheel.sh` | **5 passed, 0 skip**, 25.71 с, 11:37 UTC (`logs/wheel.txt`) |
| Полный offline Python | `pytest -m 'not server_deps and not live_eval' --ignore=tests/test_installed_package.py -q` | **2393 passed, 1 skipped, 59 deselected**, 145.89 с |

Deny-imports доказывают, что `cycle export`/`rewind-points` не импортируют `client_session`, `owner_client`, `loop`, `tui`. Byte-parity: экспорт в файл совпадает с `content` квитанции байт-в-байт, права `0600`. Help/argv parity: `--help` и невалидный argv дают тот же stdout/stderr и код, что полный CLI.

### A/B export/rewind

Движки: **A** — baseline из `16c7a21` (без fast-path), **B** — `0.0.5-work` с fast-path. Оба — комплектный `-m` launcher внутри собранного движка (`sqwidix-engine/sqwidix`), одна и та же копия журнала на цикл `c-4ba6c760-…` с тремя записями.

| Среда | Операция | A p50 | B p50 | A max | B max | N |
|---|---|---:|---:|---:|---:|---:|
| native (VPS) | export | 0.230 с | **0.104 с** | 0.248 | 0.117 | 10 |
| native (VPS) | rewind-points | 0.221 с | **0.097 с** | 0.236 | 0.114 | 10 |
| QEMU TCG (гость) | export | 3.220 с | **1.519 с** | 3.399 | 1.829 | 10 |
| QEMU TCG (гость) | rewind-points | 3.194 с | **1.490 с** | 3.389 | 1.637 | 10 |
| native + load | export | 0.525 с | **0.261 с** | 0.689 | 0.313 | 10 |
| native + load | rewind-points | 0.500 с | **0.264 с** | 0.619 | 0.307 | 10 |
| QEMU TCG + load | export | 8.709 с | **4.132 с** | 9.663 | 5.118 | 10 |
| QEMU TCG + load | rewind-points | 8.899 с | **4.255 с** | 10.012 | 4.869 | 10 |

Строки «+ load» — **informational**: 8 busy-loop процессов на 8 vCPU (native) и 4 на 4 vCPU (гость). Инварианты во всех 80 прогонах: `rc=0`, экспорт `0o600`, байт-идентичен квитанции, `rewind-points=[0,1,2,3]`, `journal_unchanged=true`, `workspace_unchanged=true`.

**Дедлайн 30 с не менялся.** Худший GUI-релевантный прогон — 4.132 с (QEMU TCG под нагрузкой), запас ≈7×.

### Модули внутри пакетов (11:41 UTC)

Проверено в трёх payload: Tauri DEB, Electron DEB и **релизном** AppImage из `out/` (`--appimage-extract`). В каждом:

- `cli.py`, `_cycle_entry.py`, `exit_codes.py`, `cycle_cli.py`, `live_provider.py` присутствуют и **байт-идентичны** исходникам (`cmp`);
- `python3 -I -B -c 'import sqwidix._cycle_entry, sqwidix.exit_codes, sqwidix.live_provider'` не импортирует `client_session`/`loop`/`tui`;
- `engine --help` завершается 0.

Лог: `/home/ubuntu/sqwidix-v005/logs/pkg-modules.txt`.

## WS2 — единый источник

`harness/src/harness/live_provider.py` — data-only (только `LIVE_BASE_URL`, `LIVE_MODEL`, `from __future__`). Читают: `scripts/run-live-acceptance.sh` (через `python -c`), `harness/tests/test_roles_eval_benchmark.py` (импорт), `.github/workflows/nightly-v004.yml` (через `python -c`).

| Проверка | Результат |
|---|---|
| Drift-тест `test_live_provider_source.py` | **9 passed** |
| Дубликаты значений вне модуля | 0 (исключения: live-UI e2e-спек и fixture автопилота, задокументированы в тесте) |
| Env не переопределяет значения | подтверждено тестом |
| Схема/дефолты `ModelConfig` не менялись | подтверждено тестом |
| Старый `shell.json` важнее дефолта | TS 6 кейсов + Rust 2 теста |
| Лишние поля в профиле игнорируются | TS + Rust + ручной upgrade-тест |

## WS3 — совместимость

`harness/tests/test_legacy_compat.py` — **16 passed**: профили 0.0.2/0.0.3/0.0.4, неизвестный ключ → явная ошибка, каталог проекта, checkpoint v1/v2/v3, неизвестная версия → ошибка, retired Electron-реестр, export/rewind на старом цикле, `--mode careful|ultra`, alias help/exit parity, `0600` экспорта.

### Upgrade 0.0.4 → 0.0.5 (гость, 12:19–12:22 UTC)

| Шаг | Результат |
|---|---|
| Установлен `sqwidix 0.0.4`, засеян цикл `c-upgrade-0002` с двумя записями + `shell.json` с лишним полем `futureField` | проект sha256 `5ca03b23…`, профиль `240ba8be…` |
| `dpkg -i Sqwidix-0.0.5.deb` | установлено `0.0.5`, `engine --help` OK |
| Профиль прочитан | `model=free/deepseek/deepseek-v4.1-flash-1017:free`, лишнее поле проигнорировано |
| `cycle rewind-points` | `[0, 1, 2]` |
| `cycle rollback --target-write-seq 1 --apply` | `restored=['message.txt']`, содержимое `'first write\n'` |
| `dpkg -r sqwidix` | пакет `absent`, проект/профиль/журнал на месте; профиль sha256 `240ba8be…` не изменился |

Журнал: `/home/tester/upgrade-evidence.txt` в госте.

## WS4 — версия и пакеты (x64)

Версия `0.0.5`: `harness-app/package.json`, `src-tauri/Cargo.toml`, `src-tauri/Cargo.lock`, `src-tauri/tauri.conf.json`, `harness/pyproject.toml`, `harness/src/harness/__init__.py`.

Сборка на `amazon-kokoleka` 11:33–11:39 UTC: `pnpm install --frozen-lockfile`, `typecheck`, `test` (411 passed), `build`, `freeze-engine`, `tauri build --bundles appimage,deb -- --locked`, `electron-builder --linux deb`.

### Проверенные x64-артефакты

| Артефакт | Размер, байт | SHA-256 |
|---|---:|---|
| `Sqwidix-0.0.5-linux-x64.deb` | 179 824 156 | `ea0a91c3bf45a03ba81873bd1a0e2201e98e54122c80d7c89264a1dce3dacad4` |
| `Sqwidix-0.0.5-linux-x64.AppImage` | 77 228 536 | `715ef7541971635a6a9cd69876d4a58f6eaf0c571fd540bba1ba18a5fca23da9` |
| `Sqwidix-Electron-0.0.5-linux-x64.deb` | 162 283 348 | `35638614bc97336082f9e33f8853ba6f33962e90d010d6e3e6f55a2a5899bf98` |
| `Sqwidix-0.0.5-linux-x64-run.sh` | 783 | `6d02d5c855c424939ca69d5b67a4debb3ae5a2f75169610a2c4a0bc49e6b2020` |
| `Sqwidix-x64-deb.spdx.json` | — | `947d787de1530cc8647836b965342f2e3c85a4ccac9734eeb59d5f86530554e4` |
| `Sqwidix-Electron-x64-deb.spdx.json` | — | `a02bc5c59fcc6b54c97ab85d8e200673cde15fac9b224bcfc2ef9ab39fb6e42b` |
| `Sqwidix-x64-appimage.spdx.json` | — | `b427f2f942e8f3c674063916ca27d67dceb99e003f4df24e94e15bc7ee70bd59` |

SPDX: Syft 1.33.0, `SPDX-2.3`, по 10 пакетов в каждом документе.

### AppImage smoke (11:41–11:47 UTC)

| Сценарий | Результат |
|---|---|
| FUSE, короткий temp path, Xvfb | окно живёт > 12 с, создан WebKit-профиль (`CacheStorage`, `WebKitCache`, `localstorage`, `hsts-storage.sqlite`), остановлено timeout (124) |
| no-FUSE (`APPIMAGE_EXTRACT_AND_RUN=1`) | то же самое |
| `--no-sandbox` | **exit 1**, «Sqwidix refuses to start without the WebKit renderer sandbox.» |
| `WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS=1` | **exit 1**, то же сообщение |
| `WEBKIT_ENABLE_DEBUG_PERMISSIONS_IN_SANDBOX=1` | **exit 1**, то же сообщение |

Логи: `logs/appimage-launch-final.txt`, `logs/appimage-sandbox.txt`.

## Desktop / регрессии (amazon-kokoleka, 12:23 UTC)

| Прогон | Результат |
|---|---|
| `pnpm typecheck` | OK |
| `pnpm test` (Vitest) | **78 файлов, 411 passed**, 42.64 с |
| `cargo test --locked --lib --test parity --test cycle_runtime --test desktop_upgrade --test renderer_origin --test runner_security` | **27 passed**: 10 lib + 5 parity + 3 cycle_runtime + 5 desktop_upgrade + 2 renderer_origin + 2 runner_security |
| `scripts/test-e2e-tauri.mjs` на извлечённом `Sqwidix-0.0.5-linux-x64.deb` (`19:27 UTC`) | **passed** (~46 с): sandbox, выбор папки, отказ/согласие, 3 записи, rewind #2, экспорт, диагностика, закрытие + resume |

### GUI: 10+10 export/rewind, холодный старт и сбои провайдера (amazon-kokoleka, 19:30 UTC)

Проверено на реальной машине (`amazon-kokoleka`, не TCG) на бинарнике и движке из `Sqwidix-0.0.5-linux-x64.deb` через `tauri-driver` + `WebKitWebDriver` + `Xvfb` с локальным loopback mock-провайдером (лог `~/sqwidix-v005/logs/gui-gates-005.txt`):

- **Холодный старт:** **352 мс** до готовности моста IPC, `sidecar unavailable` не возникало, WebKit-процесс в sandbox.
- **Стресс 10+10 без `CLI exceeded its deadline`:**
  - 10× GUI-экспорт JSON: min **581 мс**, p50 **619 мс**, max **704 мс**, ошибок **0**.
  - 10× GUI-экспорт Markdown: min **575 мс**, p50 **639 мс**, max **665 мс**, ошибок **0**.
  - 10× загрузка `rewind-points` в UI: min **469 мс**, p50 **500 мс**, max **687 мс**, ошибок **0**.
- **Сбои провайдера в GUI** (во всех 5 сценариях SHA-256 проекта `message.txt` `f2fd5b40…` не изменился, ложного «успеха» нет):
  - `HTTP 429`: `Test model` → `Provider connection failed (HTTP 429). The provider is rate limited. Check its limits before retrying.` (1 запрос); `Cycle` → `Model error after retries` (3 запроса).
  - `HTTP 502`: `Test model` → `Provider connection failed (HTTP 502). Check the provider’s status and API settings before retrying.` (1 запрос); `Cycle` → `Model error after retries` (1 запрос).
  - `HTTP 401` (отозванный ключ): `Test model` → `Provider connection failed (HTTP 401). Check whether the API key is valid for this provider.` (1 запрос); `Cycle` → `Model error after retries` (1 запрос).
  - `Timeout`: `Test model` → `Provider connection failed. Check the URL, network connection, and provider availability.` (1 запрос).
  - Отсутствующий ключ: `Test model` → `Choose a readable, private key file (0600), or paste the API key instead.` (0 запросов); `Cycle` не стартует (0 запросов).

## API / live (amazon-kokoleka, 2026-12-05)

| Прогон | Результат |
|---|---|
| `scripts/run-live-acceptance.sh` (профиль `/tmp/live-profile.toml`, ключ `0600` вне checkout) | **1 passed, 2 deselected, 80.34 с, status=0**, `utc=2026-12-05T15:41:33Z`, модель `free/deepseek/deepseek-v4.1-flash-1017:free` |
| HTTP 502 (контролируемый) | покрыт offline-тестом `test_http_502_becomes_model_error_without_an_implicit_retry`, входит в 2393 passed |
| Прямые пробы провайдера | 3× HTTP 200; tool_calls работают |

**Известный флак (`V5-BUG-02`).** До успеха — три отказа подряд: `ModelUnavailable` из-за таймаута 90 с на одном HTTP-запросе (не HTTP-код, не ошибка продукта). Диагностический прогон с логированием статусов: четыре HTTP-OK, затем один таймаут → `model_error (clean_repo)`. После паузы — успешный прогон. Это воспроизводит известное ограничение free-маршрута, не регрессию 0.0.5.

## Документация и guard

| Проверка | Результат |
|---|---|
| `./scripts/check-docs` | OK: 24+7+10+9 файлов в v0.0.2–v0.0.5, 0 ошибок |
| `python3 -I -B scripts/secret_scan.py` | `{"attested_findings": 183, "scanned_files": 4388, "status": "passed", "unapproved_findings": 0}` |
| `python3 -I scripts/rename_guard.py` | `Legacy identity inventory: 660 files, no unreviewed identifiers.` |
| `python3 -I scripts/gen_secret_paths.py --check` | exit 0 |

### arm64 (сборка и упаковка)

Собрано в docker `--platform linux/arm64` под `qemu-user` (binfmt `qemu-aarch64`, Ubuntu 22.04 arm64, Rust 1.93.1 aarch64, Node 24.22.3 arm64), образ `sqwidix-arm64-build2`, репозиторий `~/sqwidix-v005/repo-arm64`.

| Артефакт | Размер, байт | SHA-256 |
|---|---:|---|
| `Sqwidix-0.0.5-linux-arm64.deb` | 140 507 048 | `9594099861a8328f7ded27307549691d978b8ea0a69a2e92185d0c672593628a` |
| `Sqwidix-0.0.5-linux-arm64.AppImage` | 61 598 240 | `d0687ca7e99ddeb49c9c0bbaa0f620ada59d2b8ed2db0e778a8f022649d47daa` |
| `Sqwidix-Electron-0.0.5-linux-arm64.deb` | 143 997 012 | `3bfdd537318d146acda41b6913eaa8eed8c21a67140db1a93496023784adb86b` |
| `Sqwidix-0.0.5-linux-arm64-run.sh` | 783 | `6d02d5c855c424939ca69d5b67a4debb3ae5a2f75169610a2c4a0bc49e6b2020` |

Проверки arm64:

- Tauri-бинарник — настоящий `ELF 64-bit LSB pie executable, ARM aarch64`, BuildID `aef59d32…`;
- `dpkg-deb -f`: `sqwidix 0.0.5 arm64`, `sqwidix-desktop 0.0.5 arm64`;
- в DEB и Electron-DEB присутствуют и байт-идентичны исходникам `cli.py`, `_cycle_entry.py`, `exit_codes.py`, `cycle_cli.py`, `live_provider.py`; движок — ARM aarch64;
- в AppImage те же пять модулей и движок видны в squashfs-payload;
- tauri-бандлинг AppImage под эмуляцией падал на linuxdeploy, поэтому AppImage собран по тому же пути, что и в релизном workflow: DEB → AppDir → squashfs + `AppRun-aarch64`;
- **установка/запуск на реальном arm64 не выполнялась** и не заявляется.

### 14-строчный SHA256SUMS и подпись (16:55 UTC)

7 файлов x64 + 7 файлов arm64 = **14 строк**, `sha256sum --check` — **14/14 OK**.

| Файл | SHA-256 |
|---|---|
| `Sqwidix-0.0.5-linux-x64.deb` | `ea0a91c3bf45a03ba81873bd1a0e2201e98e54122c80d7c89264a1dce3dacad4` |
| `Sqwidix-0.0.5-linux-x64.AppImage` | `715ef7541971635a6a9cd69876d4a58f6eaf0c571fd540bba1ba18a5fca23da9` |
| `Sqwidix-0.0.5-linux-x64-run.sh` | `6d02d5c855c424939ca69d5b67a4debb3ae5a2f75169610a2c4a0bc49e6b2020` |
| `Sqwidix-Electron-0.0.5-linux-x64.deb` | `35638614bc97336082f9e33f8853ba6f33962e90d010d6e3e6f55a2a5899bf98` |
| `Sqwidix-x64-deb.spdx.json` | `947d787de1530cc8647836b965342f2e3c85a4ccac9734eeb59d5f86530554e4` |
| `Sqwidix-Electron-x64-deb.spdx.json` | `a02bc5c59fcc6b54c97ab85d8e200673cde15fac9b224bcfc2ef9ab39fb6e42b` |
| `Sqwidix-x64-appimage.spdx.json` | `b427f2f942e8f3c674063916ca27d67dceb99e003f4df24e94e15bc7ee70bd59` |
| `Sqwidix-0.0.5-linux-arm64.deb` | `9594099861a8328f7ded27307549691d978b8ea0a69a2e92185d0c672593628a` |
| `Sqwidix-0.0.5-linux-arm64.AppImage` | `d0687ca7e99ddeb49c9c0bbaa0f620ada59d2b8ed2db0e778a8f022649d47daa` |
| `Sqwidix-0.0.5-linux-arm64-run.sh` | `6d02d5c855c424939ca69d5b67a4debb3ae5a2f75169610a2c4a0bc49e6b2020` |
| `Sqwidix-Electron-0.0.5-linux-arm64.deb` | `3bfdd537318d146acda41b6913eaa8eed8c21a67140db1a93496023784adb86b` |
| `Sqwidix-arm64-deb.spdx.json` | `1ed731c10e9a3382e290896c3d1c95b89531b4d9e78136cebfd990f0001edf7d` |
| `Sqwidix-Electron-arm64-deb.spdx.json` | `4d9f342572807ac3002c8bee9f6990d9a649102d964a8caffd2f03d484ec6d36` |
| `Sqwidix-arm64-appimage.spdx.json` | `f3e9b74194beb7c29b329c21fb6d55777fbbcb41757d7b2507d7061bbcda6807` |

Подпись: `cosign 2.6.1 sign-blob --key` → bundle `SHA256SUMS.sigstore.json`, `cosign verify-blob --key` → **Verified OK**.

Запись в публичном Rekor transparency log: `hashedrekord`, logIndex **`4273548173`**; хэш в записи `ed6b59648932dd784841c15829e4b19a0ff405532efcd1951154e10aa53f41ac` совпадает с SHA-256 файла `SHA256SUMS`. Это **key-based** подпись, не keyless: keyless требует OIDC-идентичность (GitHub Actions) и поэтому остаётся открытым до разрешения владельца на push.

### Установленный GUI в госте (16:37 UTC)

`dpkg -i Sqwidix-0.0.5.deb` в Ubuntu 26.04 (QEMU TCG) → `sqwidix 0.0.5`, `/usr/bin/sqwidix-desktop` 14 803 480 байт.

Запуск под Xvfb (`:78`): процесс живёт, создан полноценный WebKit-профиль `/home/tester/.local/share/com.drakuru.sqwidix/{sessions,storage,CacheStorage,WebKitCache,localstorage}`, и X-сервер видит окна приложения — `xdotool search --name Sqwidix` вернул `2097153` и `2097168`.

Гость подготовлен к человеческому проходу: установлен 0.0.5, создан проект `/home/tester/Documents/Sqwidix-demo` (`message.txt`), ключ доступен только как read-only 9p-файл `/mnt/provider/zakapi.key` (`0600`). Это подготовка, **не** WS6.

### Расположение подписанного набора

- Артефакты и манифест: `/home/ubuntu/sqwidix-v005/out/` (14 файлов + `SHA256SUMS` + `SHA256SUMS.sigstore.json`).
- Копия доказательств: `/home/ubuntu/sqwidix-v005/proof/` (`SHA256SUMS`, `SHA256SUMS.sigstore.json` с правами `0600`, `cosign.pub`, `verify.log`).
- Повторная проверка из каталога артефактов: `sha256sum -c ~/sqwidix-v005/proof/SHA256SUMS` → **14 OK**.

## Открытые гейты и ограничения

1. **Keyless Sigstore (закрыт):** CI run [`47560681748`](https://github.com/drakezakuru/harness/actions/runs/47560681748) (`release-desktop.yml` на `v0.0.5-work` `6b4c806`) — `build-linux (x64)`, `build-linux (arm64)`, `sign` **success**; `sha256sum -c SHA256SUMS` — **14/14 OK**; `cosign verify-blob --bundle SHA256SUMS.sigstore.json --certificate-identity https://github.com/drakezakuru/harness/.github/workflows/release-desktop.yml@refs/heads/v0.0.5-work --certificate-oidc-issuer https://token.actions.githubusercontent.com` → **Verified OK**.
2. **nightly dispatch на ветке `v0.0.5-work`:** прогоны [`47560686395`](https://github.com/drakezakuru/harness/actions/runs/47560686395) (2026-12-05 19:37Z) и [`47633605688`](https://github.com/drakezakuru/harness/actions/runs/47633605688) (2026-12-06 09:31Z) — `http-502` **success** в обоих; `live` упал на известном флаке free-маршрута `V5-BUG-02` (`free/deepseek/deepseek-v4.1-flash-1017:free`, `81.68s` / `114.09s`). Прямой live на `amazon-kokoleka` прошёл (`1 passed`, `80.34s`, `15:41:33Z`), а также прошёл полный live-цикл в GUI в гостевой VM (`2026-12-06 09:51–10:07Z`).
3. **arm64 установка/запуск:** только сборка, упаковка и проверка имён/SPDX; на реальном arm-хосте не устанавливалось (в release notes: «собран, не установлен»).
4. **WS6 полный live-цикл в гостевой VM (закрыт агентом по разрешению владельца):** 2026-12-06 09:51–10:07 UTC на чистой Ubuntu 26.04 (`sqwidix-p3-manual-wdYUSYq1`, установлен `sqwidix 0.0.5`, `/home/tester/Documents/Sqwidix-demo`, read-only 9p `/mnt/provider/zakapi.key` `0600`):
   - `Test model` (`https://api.zakapi.tech/v1`, `free/deepseek/deepseek-v4.1-flash-1017:free`) → `Provider connection passed (HTTP 200).` + `Save model` → `Model profile saved.`;
   - реальный цикл **`c-7f45e2e1-8228-45b8-a46e-b95094eb0d04`**: план подтверждён, 3 записи подтверждены (`writes_approved=3`), `Cycle completed`;
   - rewind #2 → `message.txt` восстановлен в `beta` (SHA-256 `f44e64e75f3948e9f73f8dfa94721c4ce8cbb4f265c4790c702b2d41cfbf2753`);
   - экспорт Markdown (`c-7f45e2e1-8228-45b8-a46e-b95094eb0d04-ea52ec08.md`, SHA-256 `fac321e22949aaf0e735ba1f18f65464e565bc01c87c23a4c262dfcc266d29f2`, `0600`) и JSON (`c-7f45e2e1-8228-45b8-a46e-b95094eb0d04-d13cc607.json`, SHA-256 `a90864b1174741ca4f89b611269fa46940ce96026c38afefc651f3e5decefe54`, `0600`);
   - диагностика (`diag-9124fb89-cff3-43ca-b66d-f1b341e13cb8.json`, SHA-256 `004f1becf7ab4e03cc25172ee6a8af9fd9962c60f645924fe41ffb0d7f70c0b8`, `0600`);
   - удаление через `dpkg -r sqwidix` (10:07:44Z): пакет удалён, `message.txt`, `shell.json` (`dc06d1939271bf5ae9e7d63ea85a4b1c970a9d701b0bd8747190ec78056de401`), экспорты и диагностика сохранены без изменений. Отдельный проход человеком не проводился (агентский проход выполнен по явному поручению владельца).

## WS5 — матрица по поверхностям

| Поверхность | Хост | UTC | SHA / версия | Длительность | Результат |
|---|---|---|---|---|---|
| CLI: целевые тесты fast-path | amazon-kokoleka | 2026-12-05 14:20 | `3580120` | 11.08 с | 28 passed |
| CLI: deny-imports + help/argv parity | amazon-kokoleka | 2026-12-05 14:23 | `3580120` | 4.78 с | 8 passed |
| CLI: полный offline Python | amazon-kokoleka | 2026-12-05 12:00 | `ba0ea72` | 145.89 с | 2393 passed, 1 skipped, 59 deselected |
| CLI: wheel self-install | amazon-kokoleka | 2026-12-05 12:10 | `ba0ea72` | 25.71 с | 5 passed, 0 skip |
| CLI: пакетный движок из DEB | amazon-kokoleka | 2026-12-05 16:23 | `Sqwidix-0.0.5-linux-x64.deb` `ea0a91c3…` | <1 с на операцию | snapshot/rewind `[0,1,2]`/export `0600`, `harness.__version__=0.0.5` |
| Desktop: typecheck | amazon-kokoleka | 2026-12-05 11:34 | `ba0ea72` | — | OK |
| Desktop: Vitest | amazon-kokoleka | 2026-12-05 12:23 | `ba0ea72` | 42.64 с | 78 файлов, 411 passed |
| Desktop: Rust (lib+5 наборов) | amazon-kokoleka | 2026-12-05 12:26 | `ba0ea72` | ~18 с | 27 passed |
| Desktop: установленный GUI | гость QEMU TCG | 2026-12-05 16:37 | `sqwidix 0.0.5` | >25 с жизни процесса | окно/профиль WebKit создан |
| Desktop: 0.0.5 DEB E2E + resume | amazon-kokoleka | 2026-12-05 19:27 | `ea0a91c3…` | ~46 с | passed (3 записи, rewind #2, экспорт, диагностика, resume) |
| Desktop: 10+10 GUI export/rewind + cold start | amazon-kokoleka | 2026-12-05 19:30 | `ea0a91c3…` | cold 352 мс; p50 619/639/500 мс | 0 `CLI exceeded its deadline` |
| Desktop: UI-сбои 429/502/401/timeout/key | amazon-kokoleka | 2026-12-05 19:30 | `ea0a91c3…` | ~45 с | понятный текст, проект не изменён, нет ложного успеха |
| Desktop: live-цикл в установленном GUI (WS6, агент) | гость QEMU TCG | 2026-12-06 09:51–10:07 | `c-7f45e2e1-8228-45b8-a46e-b95094eb0d04` | ~16 мин | `HTTP 200`, план, 3 записи, rewind #2 (`beta`), JSON/MD `0600`, диагностика `0600`, `dpkg -r` |
| CI: `release-desktop.yml` (x64/arm64 + keyless Sigstore) | GitHub Actions | 2026-12-05 19:37–19:49 | `47560681748` (`6b4c806`) | ~12 мин | 14/14 OK, `cosign verify-blob` Verified OK (keyless OIDC) |
| CI: `nightly-v004.yml` (`both`) | GitHub Actions | 2026-12-06 09:31–09:34 | `47633605688` (`6b4c806`) | ~2 мин | `http-502` success; `live` failed (`V5-BUG-02` `model_error`, 114.09 с) |
| Desktop: upgrade 0.0.4→0.0.5 | гость QEMU TCG | 2026-12-05 12:19 | 0.0.4→0.0.5 | ~3 мин (TCG) | профиль/цикл прочитаны, rewind #1 восстановлен, данные целы |
| Desktop: удаление | гость QEMU TCG | 2026-12-05 12:22 | `dpkg -r sqwidix` | — | пакет absent, проект/профиль/журнал целы |
| AppImage: FUSE / no-FUSE | amazon-kokoleka | 2026-12-05 11:44–11:47 | `715ef754…` | 20–25 с (timeout) | окно живо, WebKit-профиль создан |
| AppImage: `--no-sandbox` + 2 env | amazon-kokoleka | 2026-12-05 11:43 | `715ef754…` | <2 с | exit 1 ×3 |
| API: live benchmark | amazon-kokoleka | 2026-12-05 15:41:33 | `free/deepseek/deepseek-v4.1-flash-1017:free` | 80.34 с | 1 passed, status=0 |
| API: контролируемый HTTP 502 | amazon-kokoleka | 2026-12-05 12:00 | в составе offline-прогона | — | `model_error`/`partial`, 1 запрос |
| Пакеты: x64 DEB+AppImage+Electron+run.sh+3 SPDX | amazon-kokoleka | 2026-12-05 11:39–11:51 | см. SHA256SUMS | — | 7 файлов |
| Пакеты: arm64 DEB+AppImage+Electron+run.sh+3 SPDX | amazon-kokoleka (qemu-user) | 2026-12-05 16:40–16:53 | см. SHA256SUMS | ~65 мин компиляции | 7 файлов, реальный aarch64 ELF |
| Пакеты: манифест и подпись | amazon-kokoleka | 2026-12-05 16:55 | `SHA256SUMS` | — | 14/14 OK, `verify-blob` Verified OK |
| Документация: 4 guard | amazon-kokoleka + локально | 2026-12-05 17:02 | `725dc79`+ | — | 4/4 зелёные |

## Правила заполнения

- Только факты: команда, хост, UTC, версия/SHA, числа, путь к артефакту.
- Skip установочных/Rust-тестов — не прохождение.
- Live: фиксировать модель, маршрут, `HTTP 200`; `502` — провал, если это положительный сценарий.
- Секреты не записывать; только пути и права.
- Тег и публикация — после отдельного решения владельца.
