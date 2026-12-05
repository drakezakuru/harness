# Sqwidix v0.0.5 — приёмка

**Статус: `IN PROGRESS`.** Собраны и измерены артефакты 0.0.5 из ветки `v0.0.5-work`; arm64, 14-строчный манифест, подпись и человеческий проход WS6 остаются открытыми (см. «Открытые гейты»). Ниже — только факты: команда, хост, UTC, SHA, числа, путь к артефакту.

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
| `V5-WS4` | arm64 сборка/SPDX/имена, 14-строчный манифест, подпись | ⏳ в работе |
| `V5-WS5` | матрица CLI/Desktop/API/пакеты/доки на финальных артефактах | ⏳ частично |
| `V5-WS6` | человеческий проход named-оператором | ⛔ не выполнен (не агентская работа) |

## WS1 — fast-path

### Тесты (amazon-kokoleka, 2026-12-05)

| Прогон | Команда | Результат |
|---|---|---|
| Целевые CLI | `pytest tests/test_cycle_artifacts_cli.py tests/test_sqwidix_identity.py tests/test_terminal_entrypoints.py -q` | **28 passed**, 11.08 с (14:20 UTC) |
| Deny-imports + parity | `pytest tests/test_cycle_artifacts_cli.py -k "module_cycle or help_and_usage" -v` | **8 passed**: 2 deny-import (`sqwidix.cli`, `harness.cli`) + 6 help/argv parity, 4.78 с |
| Wheel | `PYTHON=…/venv/bin/python bash scripts/test-installed-wheel.sh` | **5 passed, 0 skip**, 25.71 с (`logs/wheel.txt`) |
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

### Модули внутри пакетов (14:05 UTC)

Проверено в трёх payload: Tauri DEB, Electron DEB, AppImage (`--appimage-extract`). В каждом:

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

### AppImage smoke (11:45–11:52 UTC)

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

## Открытые гейты

1. **arm64** — собирается в docker под `qemu-user` (binfmt `qemu-aarch64`), образ `sqwidix-arm64-build2`. Установка/запуск на реальном arm64 не выполнялась и не заявляется.
2. **14-строчный `SHA256SUMS`** — собирается из 7 файлов x64 + 7 файлов arm64 после завершения arm64-сборки.
3. **Подпись** — keyless Sigstore требует OIDC-идентичность (GitHub Actions). Без push доступна только локальная пара ключей: `cosign sign-blob --key` + `verify-blob` на тестовом blob → **Verified OK**. Keyless остаётся открытым до разрешения владельца на push/tag.
4. **nightly dispatch на ветке 0.0.5** — требует push, не выполнялся.
5. **WS6 человеческий проход** — named-оператор на чистой Ubuntu не привлекался; агентский прогон его не заменяет. Установка, upgrade, rewind, удаление и sandbox-негативы проверены технически; GUI-путь install → ключ → Test/Save → план → 3 подтверждения → rewind #2 → экспорт → диагностика → удаление глазами пользователя, 10+10 GUI export/rewind и холодный старт — **не выполнены**.

## Правила заполнения

- Только факты: команда, хост, UTC, версия/SHA, числа, путь к артефакту.
- Skip установочных/Rust-тестов — не прохождение.
- Live: фиксировать модель, маршрут, `HTTP 200`; `502` — провал, если это положительный сценарий.
- Секреты не записывать; только пути и права.
- Тег и публикация — после отдельного решения владельца.
