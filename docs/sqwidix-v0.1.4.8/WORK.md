# Sqwidix v0.1.4.8 (внутр. `0.1.19`) — WORK.md

Ветка: `v0.1.4.0-work`. База: `35868ef`.

## План волн
- **W1 (выкинуть и слить дубли):** `W048-01..06` — **done**
- **W2 (единая дизайн-система):** `W048-07..10` — next
- **W3 (полный проход по экранам):** `W048-11..16` — pending
- **W4 (Empty/Loading/Error, клавиатура, визуальный аудит глазами):** `W048-17..19` — pending
- **D1 (бамп `0.1.19`, docs, финальные проверки, push):** pending

## Журнал

### W1 — Dedupe & Cut
- `W048-01`: удалён дубль `settings/ui/icons.tsx`, 5 импортов переведены на канонический `components/icons.tsx`.
- `W048-02`: удалён дубль `settings/ui/SquidAvatar.tsx`, 3 импорта переведены на `components/SquidAvatar.tsx` (в навбаре настроек иконка субагентов переведена на `mono`).
- `W048-03`: `components/PermissionCard.tsx` переведён на собственные иконки `components/icons.tsx` (без `lucide-react`), тег `sq-tag`, клавиши `sq-kbd`, кнопку `sq-icon-btn` — при полном сохранении безопасности (`group.focus()`, `1–4`, `Enter`, `useBeforeLeave`, отказ при альтернативе).
- `W048-04` + `W048-05`: удалён неиспользуемый legacy-слой (`LegacyWorkspace.tsx`, `core/Center.tsx`, `core/LeftDock.tsx`, `core/RightInspector.tsx`, `components/DiffViewer.tsx`, `tests/ui/workspace.test.tsx`); проверка безопасности `sanitizeCardHtml` сохранена в `tests/ui/design_ux.test.tsx`.
- `W048-06`: `SettingsView.tsx` перегруппирован с 13 вкладок в **6 понятных разделов**: *Общее и вид*, *Модели и ключи*, *Субагенты и права*, *Пресеты*, *Инструменты*, *Данные и диагностика* с раскрываемыми блоками `<details className="sx-details">` для редких подразделов; `LEGACY_MAP` сохраняет все прежние deep links.
- Проверки W1: `typecheck` ok, `build` ok, `unwired_guard.py` ok (211 modules, 0 errors), `check-docs` ok, Vitest 7 файлов / 45 тестов ok.
