# Sqwidix v0.1.4.9: руководство

Внутренняя версия пакета: `0.1.20`. Десктопный пакет — Electron для Linux (`amd64` и `arm64`).

## Что нового в v0.1.4.9

### Desktop (Electron)
- **Производительность ленты и diff**: `CycleFeed` и `StudioDiffViewer` мемоизированы, лента по умолчанию показывает последние 20 шагов с кнопкой раскрытия более ранних (`Show earlier steps (+N)`), а diff сохраняет постраничное окно по 120 строк с переключателем полного показа (`Show all / Collapse to page`).
- **Модульный `Composer`**: панель ввода разделена на `ComposerMenus`, `ComposerModelPopover` и `ComposerChips`.
- **Безопасный импорт пресетов (`presets.import`)**:
  - Архив выбирается только через нативный диалог (`preset.chooseArchive`); путь на диске не передаётся в renderer и представлен одноразовым `archiveId`.
  - Проверяются расширение (`.tar.gz`, `.tgz`, `.tar`), отсутствие симлинков и размер файла (`1..20 MiB`).
  - Операция мутации требует нативного подтверждения (`confirm.request`) и поддерживает явный флаг `presetImportTrust`.
  - Открывается из раздела настроек **Presets** через диалог `ImportPresetDialog`.
- **Устойчивость подключения к циклу**: добавлены экспоненциальный backoff переподключения (`1s → 2s → 4s → 8s → 15s`), дедупликация событий по `seq` (`CycleSeqDeduper`) и корректная очистка таймеров при размонтировании.
- **Адаптивность и вёрстка**: устранены переполнения на узких экранах (`320px`, русский UI `18px`) в настройках, исправлены перекрытие заголовка чата водяным знаком и усечение `.st-project-group`.

### Ядро (`sqwidix`)
- **Диагностика JSONL-журналов**: `_append_jsonl` вызывает `fh.flush()`; добавлены `read_jsonl_diagnostics()` и `diagnose_session_journals()`.
- **Надёжное освобождение слотов субагентов**: `children.py` гарантированно освобождает `_live`-слоты и записывает финальный отчёт при `cycles_exhausted` или исключениях.
- **Согласованность лимитов**: поля `repeated_actions_read_only` и `no_progress_read_only_steps` включены в `_LIMITS_FIELDS` и `_LIMITS_RANGES` при roundtrip checkpoint'а.

## Ограничения
- `S136-08` (адаптер SWE-bench) остаётся отложенным.
- 9 неподключённых модулей-кандидатов сохранены в `scripts/unwired-allowlist.json` до ревизии в `v0.1.5.0`.

## Лицензии
Ядро `sqwidix` и `sqwidix-remote` — MIT; Desktop `harness-app` — AGPL-3.0-or-later. Подробности — `THIRD_PARTY_NOTICES.md`.
