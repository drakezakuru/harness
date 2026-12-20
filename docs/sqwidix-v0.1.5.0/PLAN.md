# Sqwidix v0.1.5.0 — подробный план релиза

Внутренняя версия пакета: `0.1.21` (после `0.1.4.9` / `0.1.20`).  
База: `main` / `v0.1.4.0-work` (тег `v0.1.4.9` стоит на `844145f`).

## 1. Инварианты и ограничения (обязательно для всех волн)
- **A20**: бюджет ограничивается временем и шагами, токены — никогда не жёсткий лимит.
- **Лицензии**: ядро `sqwidix` и `sqwidix-remote` — только MIT/Apache-2.0/BSD (чистый stdlib там, где это уже инвариант); Desktop `harness-app` — AGPL-3.0-or-later.
- **Безопасность**: запрещено ослаблять `FullAccessModal`, `PermissionCard`, `redact`, `sanitizeCardHtml`, `confirm.request`, CSP, `sandbox`, `contextBridge`. Секреты не попадают в логи, промпты, JSONL или renderer.
- **Экономия памяти (14 GiB RAM)**: локально запускать только затронутые тесты (Vitest/pytest/Playwright); все браузерные и Electron-тесты — строго с `--workers=1`.
- **Проверки перед коммитом каждой волны**:
  - `npm run typecheck` (при правках `harness-app`)
  - `npm run build` (при правках `harness-app`)
  - `python3 scripts/unwired_guard.py`
  - `python3 scripts/rename_guard.py`
  - `./scripts/check-docs`
- **Stop-points владельца**: публикация релиза и слияние в `main` — только по явному подтверждению.

---

## 2. Решения по 9 кандидатам `scripts/unwired-allowlist.json`

| Модуль | Решение | Волна | Обоснование |
|---|---|---|---|
| `harness.secret_manager` | **Подключить** | W1 | Per-session opaque placeholders, чтобы секреты не попадали в контекст модели и логи |
| `harness.swarm_monitor` | **Подключить** | W1 + W3 | Stall watchdog + генерация `view.json`, показ статуса субагентов в правой панели |
| `harness_remote.remote_mode` | **Подключить** | W2 | Opt-in переключатель local/remote SSH host mode с fail-closed проверками |
| `harness.ui_cards` | **Подключить** | W3 | Интерактивные UI-карточки результатов инструментов (через `sanitizeCardHtml` / CSP) |
| `harness.sqlite_store` | **Удалить** | W1 | Дублирует рабочие JSONL-сессии (`0600`, атомарная запись, диагностика) |
| `harness.tool_registry` | **Удалить** | W1 | Дублирует существующий каталог инструментов |
| `harness.role_router` | **Удалить** | W1 | Не используется; отдельного сценария авто-роутинга ролей нет |
| `harness.tool_passport` | Оставить в allowlist | — | Барьерный планировщик батчей (оптимизация на будущее) |
| `harness.skills_kb` | Оставить в allowlist | — | Индекс базы знаний скиллов (`skills.root` по умолчанию пуст) |

`S136-08` (адаптер SWE-bench) остаётся отложенным. Серверные и распределённые модули (`harness.distributed*`, `harness_remote.server_*`, `harness.worker_adapter` и др.) в этой версии не трогаются.

---

## 3. Архитектурные и продуктовые задачи (сверх allowlist)

1. **Не раздувать монолит `harness/src/harness/loop.py` (`4 447` строк)**:
   - вынести интеграционные адаптеры для `secret_manager`, `swarm_monitor` и `ui_cards` в отдельные тонкие модули-хелперы, подключаемые из `loop.py` минимальными вызовами;
   - то же правило для `cli.py` (`2 443` строки): новые подкоманды/флаги — в отдельных `cli_*.py`.
2. **Добиться единого CSS-слоя в настройках**:
   - удалить оставшийся legacy `.ss-*` слой в `src/renderer/styles/settings.css` и перевести все разделы настроек на единый `.sx-*` слой (`controls.css` + `settings-mode.css` + токены);
   - устранить расхождение ритма, кнопок, инпутов и хрупкие `@media`-костыли на узких экранах (`320px`).
3. **Усилить UX ленты цикла и первого экрана Desktop**:
   - свёрнутый по умолчанию прогресс шагов в `CycleFeed` («Выполнено N шагов · изменено M файлов») с раскрытием деталей по клику;
   - безопасные карточки инструментов (`ui_cards`) вместо сырого текстового лога там, где есть структурированный результат;
   - явный визуальный приоритет карточек решений (`Approve` / `Diff` / `PermissionCard` / `Stop`);
   - быстрый `Rewind` конкретного шага прямо из карточки результата (с подтверждением, без потери истории других шагов);
   - более спокойный первый/пустой экран Desktop: меньше конкурирующих контролов и служебных бейджей.
4. **Закрыть дыры в CI/документации, которые уже всплыли на `v0.1.4.9`**:
   - расширить `scripts/check-docs`, чтобы он проверял `docs/sqwidix-v0.1.4.6`–`v0.1.4.9` и `v0.1.5.0+` автоматически (сейчас проверка останавливается на `v0.1.4.5`);
   - добавить pre-tag проверку наличия `USER-GUIDE.md` и `ACCEPTANCE-EVIDENCE.md` (чтобы релизный workflow не падал в `publish-release` после сборки `.deb`);
   - сверить и закрыть устаревшие статусы `in_progress` у `0.1.4.6`–`0.1.4.8` в `docs/PLAN-QUEUE.md` (их код уже в `main`, пометить честно с учётом реальных артефактов/тегов).

---

## 4. Волны реализации

### W1 — Чистка allowlist, `secret_manager`, `swarm_monitor`
- Удалить `harness.sqlite_store`, `harness.tool_registry`, `harness.role_router`, их прямые тесты и записи в `scripts/unwired-allowlist.json`.
- Проверить через `grep` отсутствие висячих импортов и упоминаний в коде/документах.
- Подключить `harness.secret_manager` через тонкий модуль-обёртку:
  - замена секретов на opaque placeholders на входе/выходе шагов и при записи журналов/событий;
  - гарантированное отсутствие «сырых» значений секретов в `summary`, JSONL и событиях для Desktop.
- Подключить `harness.swarm_monitor` через тонкий модуль-обёртку:
  - фиксация зависаний субагентов (stall watchdog);
  - атомарная запись `view.json` с правами `0600`.
- Убрать `harness.secret_manager` и `harness.swarm_monitor` из `scripts/unwired-allowlist.json`.
- Тесты:
  - unit/regression pytest на отсутствие утечек секретов (в промпте, JSONL, исключениях, событиях);
  - pytest на срабатывание watchdog и корректный `view.json` при зависании/нормальном завершении/исключении;
  - `python3 scripts/unwired_guard.py`, `python3 scripts/rename_guard.py`.

### W2 — Remote host mode (`harness_remote.remote_mode`)
- Подключить `harness_remote.remote_mode` как opt-in переключатель local/remote SSH host mode:
  - строгая валидация конфигурации и путей;
  - fail-closed поведение при обрыве SSH, невалидном хосте, таймауте или запрещённой операции (честная ошибка без скрытого fallback на небезопасный путь);
  - секреты/ключи SSH не логируются и не передаются в renderer.
- Убрать `harness_remote.remote_mode` из `scripts/unwired-allowlist.json`.
- Тесты:
  - unit-тесты переключения режимов, fail-closed отказов и отсутствия утечек в ошибках;
  - проверка совместимости с `sqwidix doctor` / существующим `cli_extras`.
  - `python3 scripts/unwired_guard.py`, `python3 scripts/rename_guard.py`, `./scripts/check-docs`.

### W3 — `harness.ui_cards`, редизайн `CycleFeed` и Rewind шага
- Прокинуть `harness.ui_cards` через существующий безопасный контракт:
  - строгая валидация схемы payload в main/shared;
  - рендер HTML-фрагментов строго через `sanitizeCardHtml` в sandboxed-контейнере под текущим CSP (никаких `dangerouslySetInnerHTML` в обход санитайзера, никаких внешних скриптов/сети).
- Переработать `CycleFeed`:
  - сгруппированный и свёрнутый по умолчанию прогресс шагов («Выполнено N шагов · изменено M файлов») с раскрытием деталей и сохранением окна производительности;
  - карточки результатов инструментов (`ui_cards`) с аккуратным отображением кода/таблиц/ошибок;
  - чёткий визуальный акцент на `Approve` / `Diff` / `PermissionCard` / `Stop`;
  - кнопка `Rewind` конкретного шага из карточки результата с явным подтверждением.
- Показать данные `swarm_monitor` (`view.json`) в правой панели цикла (кто активен, кто завис, сколько идёт шаг).
- Убрать `harness.ui_cards` из `scripts/unwired-allowlist.json`.
- Тесты:
  - security-тесты на санитизацию XSS/скриптов/ссылок в `ui_cards` и отказ на невалидной схеме;
  - Vitest на группировку/раскрытие `CycleFeed`, `Rewind` и отображение `swarm_monitor`;
  - Electron e2e (`playwright.electron.config.ts --workers=1`) для живого цикла с карточками, правами и diff.

### W4 — Единый `.sx-*` стиль настроек, упрощение первого экрана, визуальный аудит
- Мигрировать оставшиеся legacy `.ss-*` стили настроек на единый `.sx-*` слой (`controls.css` + `settings-mode.css` + CSS-токены) и удалить мёртвый `.ss-*` код.
- Упростить первый/пустой экран Desktop (чёткая точка входа, меньше визуального шума и конкурирующих контролов).
- Визуальный и адаптивный проход с `--workers=1`:
  - `320×568`, `360×640`, `800×600`, `1280×800`;
  - EN и RU, светлая и тёмная темы, размер шрифта 18px (включая `e2e/mockups-visual.spec.ts` и `e2e/studio-layout.spec.ts`).
- Проверка контрастности (WCAG AA), клавиатурной навигации и focus-trap на `Approve` / `FullAccessModal` / `ImportPresetDialog`.

### W5 — Гигиена CI, `check-docs` и `PLAN-QUEUE.md`
- Обновить `scripts/check-docs`:
  - автоматическое обнаружение всех `docs/sqwidix-v0.*` (включая `v0.1.4.6`–`v0.1.4.9` и `v0.1.5.0`);
  - режим проверки релизной готовности документации (`ACCEPTANCE-EVIDENCE.md` + `USER-GUIDE.md` для указанной версии), чтобы отлавливать пропуски до выставления тега.
- Исправить битые ссылки, если появятся в `v0.1.4.6`–`v0.1.4.9`.
- Сверить строки `0.1.4.6`–`0.1.4.8` в `docs/PLAN-QUEUE.md` и обновить их статус на фактический.

### D1 — Релиз `0.1.5.0` (внутр. `0.1.21`)
- Бамп версий `0.1.20` → `0.1.21` (`harness-app/package.json`, `harness/pyproject.toml`, `harness/src/harness/__init__.py`, `harness-remote/pyproject.toml`, `harness-remote/src/harness_remote/__init__.py`).
- Обновить `CHANGELOG.md`, `docs/sqwidix-v0.1.5.0/WORK.md`, `docs/sqwidix-v0.1.5.0/ACCEPTANCE-EVIDENCE.md` и `docs/sqwidix-v0.1.5.0/USER-GUIDE.md`.
- Запушить ветку и дождаться **`Sqwidix Acceptance Gate` 5/5 success**.
- Выставить аннотированный тег `v0.1.5.0`, дождаться сборки Draft Release и независимо проверить:
  - `isDraft: true`, все вложения на месте;
  - `sha256sum --check --strict SHA256SUMS`;
  - `cosign verify-blob --bundle SHA256SUMS.sigstore.json`;
  - `cmp -s` для `ACCEPTANCE-EVIDENCE.md` и `USER-GUIDE.md`.
- Публикация релиза и слияние в `main` — только по отдельному подтверждению владельца.

---

## 5. Риски и меры защиты

| Риск | Мера |
|---|---|
| XSS или небезопасный HTML через `ui_cards` | Строгая JSON-схема + `sanitizeCardHtml` + sandbox + тесты на payload'ы атак |
| Утечка секрета через логи/ошибки/UI | Прогон через `secret_manager` + `redact` + negative-тесты на реальные тестовые маркеры секретов |
| Разрастание `loop.py` / `cli.py` | Новая интеграция выносится в отдельные модули; в `loop.py` — только тонкие вызовы |
| Регрессия узких экранов (`320px ru`) после удаления `.ss-*` | Обязательный прогон `studio-layout.spec.ts --workers=1` и `mockups-visual.spec.ts --workers=1` |
| Падение Draft Release из-за отсутствующей документации | Pre-tag проверка `ACCEPTANCE-EVIDENCE.md` + `USER-GUIDE.md` в `scripts/check-docs` (W5) |
| Ошибка `rename_guard.py` / `bridge-parity.test.ts` | Тесты ядра используют `from sqwidix.*`; новые host-операции сразу добавляются в `bridge-cases.json` |

---

## 6. Критерии готовности `v0.1.5.0`
- Из `scripts/unwired-allowlist.json` убраны 7 записей (4 подключены, 3 удалены); остались только серверные/распределённые модули + `tool_passport` + `skills_kb`.
- `loop.py` не вырос за счёт новой бизнес-логики (адаптеры вынесены).
- Legacy `.ss-*` стили удалены, настройки полностью на едином `.sx-*` слое.
- В `CycleFeed`: свёрнутый прогресс шагов, безопасные `ui_cards`, усиленный акцент на `Approve`/`Diff`, `Rewind` шага, статус `swarm_monitor` в правой панели.
- `scripts/check-docs` проверяет `v0.1.4.6+` и релизную пару `USER-GUIDE.md`/`ACCEPTANCE-EVIDENCE.md`.
- Сквозной CI `Sqwidix Acceptance Gate` **5/5 success**, Draft Release `v0.1.5.0` собран и независимо проверен (`sha256`, `cosign`, `cmp -s`).
