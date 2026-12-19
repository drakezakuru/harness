# Sqwidix v0.1.4.8 (внутр. `0.1.19`) — WORK.md

Ветка: `v0.1.4.0-work`. База: `35868ef`.

## План волн
- **W1 (выкинуть и слить дубли):** `W048-01..06` — **done** (`372ba91`)
- **W2 (единая дизайн-система):** `W048-07..10` — **done** (`2c4324f`)
- **W3 (полный проход по экранам):** `W048-11..16` — **done** (`5a74191`)
- **W4 (Empty/Loading/Error, клавиатура, визуальный аудит глазами):** `W048-17..19` — **done**
- **D1 (бамп `0.1.19`, docs, финальные проверки, push):** **done**

## Журнал

### W1 — Dedupe & Cut
- `W048-01`: удалён дубль `settings/ui/icons.tsx`, 5 импортов переведены на канонический `components/icons.tsx`.
- `W048-02`: удалён дубль `settings/ui/SquidAvatar.tsx`, 3 импорта переведены на `components/SquidAvatar.tsx` (в навбаре настроек иконка субагентов переведена на `mono`).
- `W048-03`: `components/PermissionCard.tsx` переведён на собственные иконки `components/icons.tsx` (без `lucide-react`), тег `sq-tag`, клавиши `sq-kbd`, кнопку `sq-icon-btn` — при полном сохранении безопасности (`group.focus()`, `1–4`, `Enter`, `useBeforeLeave`, отказ при альтернативе).
- `W048-04` + `W048-05`: удалён неиспользуемый legacy-слой (`LegacyWorkspace.tsx`, `core/Center.tsx`, `core/LeftDock.tsx`, `core/RightInspector.tsx`, `components/DiffViewer.tsx`, `tests/ui/workspace.test.tsx`); проверка безопасности `sanitizeCardHtml` сохранена в `tests/ui/design_ux.test.tsx`.
- `W048-06`: `SettingsView.tsx` перегруппирован с 13 вкладок в **6 понятных разделов**: *Общее и вид*, *Модели и ключи*, *Субагенты и права*, *Пресеты*, *Инструменты*, *Данные и диагностика* с раскрываемыми блоками `<details className="sx-details">` для редких подразделов; `LEGACY_MAP` сохраняет все прежние deep links.
- Проверки W1: `typecheck` ok, `build` ok, `unwired_guard.py` ok (211 modules, 0 errors), `check-docs` ok, Vitest 7 файлов / 45 тестов ok.

### W2 — Unified Design System
- `W048-07` (`styles/tokens.css`): введена типографическая шкала (`11/12/13/14/16/20/24 px`, `--leading-*`), сетка отступов (`4/8 px` → `--space-1..6`), 3 канонических радиуса (`--radius-control: 8px`, `--radius-card: 12px`, `--radius-dialog: 16px`).
- `W048-08` (`styles/primitives.css`): `.sq-btn` нормализован под `--radius-control` и `--text-base`; добавлены единые примитивы `.sq-empty`, `.sq-loading`, `.sq-error-box` и тона `.sq-tag[data-tone="warn|bad"]`.
- `W048-09`: удалены внешние рамки `.hc-chat` и `.si-pane` (разделение тоном относительно `--bg-shell`), двойные рамки карточек в `cycle.css` (`.cy-card`, `.ss-card`, `.cy-finding-row`), дублирующиеся правила в `app.css` и `chat.css`; `.hc-permission` переведён на спокойный стиль `hc-decide`; `details.sx-details` оформлены как аккуратные раскрывающиеся группы.
- `W048-10`: усилен контраст `--fg-2`/`--fg-3` во всех 4 темах (`zai-dark`, `dark`, `light`, `zai-light`) до WCAG AA ≥ 4.5:1; смягчён `--focus-ring`.
- Проверки W2: `typecheck` ok, `build` ok (639ms), `unwired_guard.py` ok, `check-docs` ok.

### W3 — Screen Polish
- `W048-11` (`presets/presets.css`, `styles/chat.css`): адаптивная сетка пресетов `minmax(min(240px, 100%), 1fr)`, плавный hover, перенос длинных подсказок на узких экранах.
- `W048-12..13` (`styles/chat.css`): единая высота кнопок (`32px`) в карточках решений, единые токены радиусов/отступов.
- `W048-14` (`styles/inspectors.css`): убраны лишние рамки `.si-empty`/`.si-feature`/`.si-progress`/`.si-detail` и `.si-file` (разделение тоном `--card` / `--card-2`).
- `W048-15` (`shell/LeftSidebar.tsx`): исправлен пустой блок `.st-device-icon` в футере сайдбара (иконка `layers`/`server` по активному бэкенду), удалён неиспользуемый импорт `Monitor`.
- Проверки W3: `typecheck` ok, `build` ok (768ms), Vitest `studio-shell` (13/13) + `studio-inspectors` (18/18) ok, `unwired_guard.py` ok, `check-docs` ok.

### W4 — Visual Audit & Polish
- `W048-17..19`: расширен `e2e/mockups-visual.spec.ts` (новые 6 разделов настроек + тест узких окон `360px`/`768px` без горизонтального переполнения в `dark` и `light`).
- Пойманы и исправлены **6 визуальных/копирайтных багов** при просмотре скриншотов глазами:
  1. Гигантский `<h1>` в шапке (`Новая задача` переносилась в 2 строки на `360px`) → `14px` с ellipsis.
  2. Иконки в `.hc-line-toggle` (`Думал 4 с`, `Прочитал 4 файла`) прилипали к тексту → `margin-inline-end: 8px`.
  3. Подпись пресета обрезалась посреди буквы (`инструкции · н`) → аккуратный single-line ellipsis.
  4. Резкая белая рамка `:focus-visible` вокруг всей карточки `DecisionCard` → тонкий `--border-hover`.
  5. Внутренняя чёрная рамка у `textarea` внутри `.hc-composer` → `outline: none` (фокус показывает `.hc-composer:focus-within`).
  6. Утечка `planBeforeEdit = true/false` в русском интерфейсе «Субагенты и права» → убран сырой идентификатор.
- Проверки W4: `e2e/mockups-visual.spec.ts --workers=1` **21/21 passed** (25.4s), `typecheck` ok, `build` ok (644ms), `unwired_guard.py` ok, `check-docs` ok.
