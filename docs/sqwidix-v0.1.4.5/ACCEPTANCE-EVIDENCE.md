# Sqwidix v0.1.4.5: матрица приёмки

Внутренняя версия: `0.1.16`. Финальный гейт-SHA кода: `0deaad6`. Все зоны слиты последовательно в `v0.1.4.0-work`.

## Объём выпуска

В [решениях](./decisions.json) 17 пунктов (`W045-01`–`W045-17`) по [ревью](./REVIEW.md) и [ручному использованию](./USAGE-LOG.md); решения владельца Q1–Q3 приняты 2026-12-15.

| Волна | Зона | Пункты | Коммиты зоны | Проверка после интеграции |
|---|---|---|---|---|
| W1 | Z2-SESSION-LOOP | 03, 05, 06, 07, 14 | `3e8ea93` → merge `0a245ed` | 56 pytest на слитом дереве; secret_scan |
| W1 | Z1-CLI-CONFIG | 01, 04, 13 (CLI) | `35a68b0` → merge `42196ac` | — |
| W1 | Z3-CHAT | 02, 08, 09, 10 | `7d92061`, `8965cbd`, `7935746` → merge `d459845` | 235 + 200 соседних pytest; стыки W1 — `1b22337` |
| W2 | Z4-ELECTRON-UI | 11, 12, 13 (UI) | `ee45493`, `44906a6`, `195b4cc` → merge `af067cd` | typecheck, 467 Vitest, 80 Playwright, build; ручная проверка формы Start cycle в браузере |
| W2 | Z5-GUARDS-DOCS | 15, 16, 17 | `3a709aa`, `75ac3a0`, `575fb81`, `c7bb408` → merge `d0010b1` | CLI-smoke 6/6 (< 60 с), unwired_guard 9 тестов, check-docs |

Интеграционные коммиты после зон: `17e509a` (тест `test_cli_full` под W045-02 и хеш файла в манифесте сканера — по разрешению владельца; строка находки и её хеш не изменились), `1a8e6ca` (ссылки `dontdo` на `backend/AGENTS.md`), `e13b6c1` (бамп `0.1.16`, CHANGELOG), `0deaad6` (стыки из первого CI: восстановление лимитов субагентов с `denied_in_row`, `chat --approval` без `never`, тест рецептов на `choose_config`).

## Ревью: было → стало

| # | Было (0.1.15) | Стало (0.1.16) | Чем подтверждено |
|---|---|---|---|
| R-01 | `sessions`/`chat`/`doctor` не видят `./harness.toml` | все команды, кроме `init`/`plugins`/`recipe`-данных, находят конфиг вверх до корня git; `doctor` печатает источник | `test_v0145_z1_cli_config.py`, CLI-smoke (корень и подкаталог) |
| R-02 | `chat --mode ultra` подставлял выдуманную спеку | intake только по `--intake`/`/intake`, без выдуманных ответов | `test_v0145_z3_chat.py`, CLI-smoke (лог mock) |
| R-03 | `session.jsonl`/`transcript.jsonl`/`jev.log` 0644 | файлы 0600, каталоги 0700, исправление при resume | `test_v0145_z2_session_loop.py`, CLI-smoke |
| R-04 | `--mode build` не снимал careful, подсказка вела не туда | `--approval`/`--phase`; подсказка называет нужный флаг или жёсткий пол | Z1-тесты, CLI-smoke |
| R-05 | панель цикла без CSS | `cycle.css` на токенах, проверка вычисленных стилей в двух темах | `e2e/cycle-visual.spec.ts`, ручная проверка |
| R-06 | Send сохранял заметку | Send открывает Start cycle с целью; заметка — «+ → Заметка» | `e2e/composer-send-note.spec.ts` |
| R-07 | отказ пола в non-interactive обрывал сессию | наблюдение `denied`, стоп после 2 отказов подряд | Z2-тесты, CLI-smoke (`escape.txt` не создан) |
| R-08 | `changes: []` в карточке | изменения из `writes.jsonl` | Z2-тесты, CLI-smoke |
| R-09 | два предупреждения, без стопа | одно предупреждение, стоп на N+1 | Z2-тесты, CLI-smoke |
| R-10 | `/undo` при занятом воркере | `worker_busy`; задача → очередь | Z3-тесты, CLI-smoke |
| R-11 | дубль `воркер/worker`, нули | одна строка из снапшота | Z3-тесты, CLI-smoke |
| R-12 | `/btw` — сырой JSON | текст ответа | Z3-тесты, CLI-smoke |
| R-13 | `/home/ubuntu/skilldex-all-skills` в дефолте | пустой root = выключено | Z2-тесты |
| R-14 | README/AGENTS не про Sqwidix | новые README и AGENTS; swarmdeck — `backend/AGENTS.md` | check-docs |
| R-15 | неподключённые модули не видны | `unwired_guard` в CI (169 достижимы, 39 в allowlist с причинами) | `test_unwired_guard.py`, job `docs-and-guards` |
| R-16/17 | английский UI, «Good morning», порядок `doctor` | локаль по системе, приветствие без времени суток; «итог» последним | Vitest/Playwright, Z1-тесты |

## Локальный гейт

| Проверка | Результат |
|---|---|
| `check-docs`, `gen_secret_paths --check`, `secret_scan`, `rename_guard`, `unwired_guard` | пройдены; сканер: 5 016 файлов, 183 аттестованные находки, 0 неподтверждённых |
| Целевой Python | все новые и затронутые файлы зон зелёные; 3 падения `test_cli_project` — нет консольного скрипта `harness` в тестовом venv (в CI проходят) |
| `dontdo/tests` | 15 падений локально — те же на базе `073b39e` (окружение: нет браузера/зависимостей); в CI job `server-and-pg` |
| `harness-app` | typecheck, 467 Vitest, `pnpm build`: entry `index-C5h_M0x7.js` **226 325 байт** (< 320 000) |

## GitHub Actions на `0deaad6`

[acceptance.yml, 49594866750](https://github.com/drakezakuru/harness/actions/runs/49594866750): **5/5 success**.

- `core-and-wheels`: 4 546 passed, 1 skipped, 59 deselected; 36 self-install/Rust; 1 browser-artifact; 5 wheel. CLI-smoke входит в основной прогон.
- `server-and-pg`: 58 server_deps + 745 backend.
- `desktop-renderer`: 86 файлов / 467 Vitest, 80 Chromium Playwright.
- `desktop-native`: 3 Electron.
- `docs-and-guards`: success, включая `unwired_guard`.

[nightly.yml, 49594866968](https://github.com/drakezakuru/harness/actions/runs/49594866968): **success** (`http-502`, live пропущен, ключ провайдера не использован).

Первый прогон [49592557518](https://github.com/drakezakuru/harness/actions/runs/49592557518) на `e13b6c1`: 4 543 passed, 3 failed в `core-and-wheels` — исправлено в `0deaad6`.

## Стоп-точка

Тег `v0.1.4.5` ставится на docs-коммит поверх гейта. Release-desktop создаёт Draft: два Electron DEB, два SPDX, SHA256SUMS, подпись, два документа. После независимой проверки — по решению Q1 fast-forward `main` и публикация; итог — в [WORK.md](./WORK.md).
