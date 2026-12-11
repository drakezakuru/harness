# 0.1.3.9 — Предложения (ZCode-самоаудит + резерв Codebuff)

**База разбора: 2f3ccc2 (v0.1.3-work)**
**Дата:** 2026-12-11. **Слот:** 0.1.3.9. **Правило:** A20 — никаких лимитов по токенам;
ограничивают время и шаги. Лицензии: ZCode — `closed (UX-only)` (код закрыт, берём только
идеи); Codebuff/Freebuff — `Apache-2.0` (идеи можно, код не копировался).

Статусы: **взять** = рекомендую в 0.1.4.0; **не брать** = сознательно нет;
**у нас лучше** = у Sqwidix уже строже/полнее, чем у источника.

| id | область | изменение | риск | лицензия | источник | рекомендация |
|---|---|---|---|---|---|---|
| S139-01 | интерфейс / чекпоинты | `ask_user`: опции вопроса получают `preview` (markdown-фрагмент/макет) и заметки владельца; TUI показывает side-by-side | low | closed (UX-only) | ZCode `AskUserQuestion` | **взять** |
| S139-02 | субагенты | role-markdown: поля `disallowed_tools` (deny-list, сужает allow) и `inject_agents_md` (вставить workspace `AGENTS.md` в промпт ребёнка, с лимитом и redaction) | low | closed (UX-only) | ZCode `~/.zcode/agents/*.md` frontmatter | **взять** |
| S139-03 | инструменты | фоновый запуск инструмента (`run_in_background`) с событием в журнал/чат при завершении и командой остановки (аналог `TaskStop`) | medium | closed (UX-only) | ZCode `Bash run_in_background`, `TaskStop` | **взять** |
| S139-04 | мультимодальность | опция «прочитать изображение-артефакт в контекст» (не по умолчанию): `read` понимает PNG/JPG и отдаёт изображение модели, если провайдер поддерживает; скриншоты по-прежнему пишутся в артефакты | medium | closed (UX-only) | ZCode `Read` images/video | **взять** |
| S139-05 | сеть | `web_fetch` через дешёвую малую модель с суммаризацией и кэшем | medium | closed (UX-only) | ZCode `WebFetch` (15-мин кэш, малая модель) | **у нас лучше**: тело в артефакт + хвост в контекст детерминированнее и не тратит второй вызов модели (A20-совместимо) |
| S139-06 | планирование | todo с приоритетами + системные напоминания о неактуальном списке (мягкая коррекция хода) | low | closed (UX-only) | ZCode `TodoWrite`/`TodoRead` + reminders | **взять** |
| S139-07 | плагины | формат плагин-пакета поверх `skills_marketplace`: манифест (`name`, `version`, `skills`, `commands`, `mcp`, `hooks`) + несколько компонентов в одном пакете; установка с проверкой SHA-256 | medium | closed (UX-only) | ZCode `.zcode-plugin/plugin.json`, маркетплейсы 289+67 | **взять** |
| S139-08 | интерфейс | viewer-панели Word/PDF/PPTX/XLSX с `show_in_viewer` и подсветкой цитат | high | closed (UX-only) | ZCode plugin `ui.surfaces` + documents/pdf/presentations/spreadsheets | **не брать**: вне контракта поверхностей (`surfaces.py`: web — тонкий optional, панель — internal), это продуктовый слой |
| S139-09 | MCP | авто-подключение MCP-серверов из workspace-скоупа | high | closed (UX-only) | ZCode `zcode-guide` (workspace MCP trusted by default) | **у нас лучше**: `mcp.py` — только stdio, allow-list инструментов, HTTP probe-only, env-whitelist, fail-closed |
| S139-10 | протокол | канал «системных напоминаний» в наблюдениях цикла: todo, остаток времени/шагов, стиль ответа — отдельным типом наблюдения, не тратящим шаг | low | closed (UX-only) | ZCode system reminders | **взять** |
| S139-11 | протокол | no-progress stop: N подряд шагов без изменения файлов и без нового результата инструмента → корректный `finish partial` с причиной (только корень) | medium | Apache-2.0 | Codebuff `turn-progress` (40 шагов) | **взять** |
| S139-12 | инструменты | truncated-write guard: отказ записи, если аргументы `write`/`str_replace` обрезаны (незакрытый JSON, `finish_reason=length`); не «дожимать» JSON мутационных вызовов | low | Apache-2.0 | Codebuff `truncated-write-guard` | **взять** |
| S139-13 | субагенты | явные предохранители порождения: лимит агентов на один `spawn`-вызов (6) и общий live-лимит дерева (20), в дополнение к `max_children`/`max_depth` | low | Apache-2.0 | Codebuff `MAX_SPAWN_AGENTS_PER_CALL`/`MAX_LIVE_SUBAGENTS_PER_ROOT` | **взять** |
| S139-14 | доверие | y/N trust-gate для репозиторных `.agents`/`mcp.json` с экранированием control-символов и store 0600 | low | Apache-2.0 | Codebuff `agent-dir-trust` | **у нас лучше**: commands — sha256-trust, MCP — allow-list/stdio-only; политика уже строже, y/N слабее хэша |
| S139-15 | протокол | автопочинка битого JSON tool-call и алиасы изобретённых имён инструментов до счётчика ошибок | medium | Apache-2.0 | Codebuff `repair-tool-json`, `TOOL_NAME_ALIASES` | **не брать**: наш строгий протокол и точные коррекции — осознанное решение; автопочинка скрывает деградацию модели |
| S139-16 | инструменты | terminal command broker (process-group root, self-reap) и shell-mismatch hints | medium | Apache-2.0 | Codebuff `run-terminal-command` | **не брать**: `shell` запрещён решением T-32, брокеру нечего обслуживать |
| S139-17 | скиллы | `skill_view` возвращает base directory скилла, чтобы `scripts/`, `references/`, `assets/` резолвились от каталога скилла, а не от workspace | low | Apache-2.0 | Codebuff `formatSkillContent` (skill resource paths) | **взять** |
| S139-18 | планирование | действие «записать план в файл и передать владельцу на ревью» (пауза `waiting_plan`, продолжение по `plan.approve`) | low | Apache-2.0 | Codebuff `create_plan` + `end_turn` | **взять** |

## Сводка

- **взять:** 12 (S139-01, 02, 03, 04, 06, 07, 10, 11, 12, 13, 17, 18).
- **не брать:** 3 (S139-08, 15, 16).
- **у нас лучше:** 3 (S139-05, 09, 14).

## Почему именно так

1. **Сначала дешёвое и A20-совместимое.** S139-11/12/13/17/18 — маленькие, локальные,
   без новых зависимостей; ограничивают шаги/время, не токены.
2. **Ничего не ломает контракт поверхностей.** S139-08 (viewer-панели) отклонён: наш
   `surfaces.py` фиксирует web как тонкий optional, панель — internal; тащить четыре
   вьювера в OSS-ядро противоречит контракту.
3. **Безопасность не ослабляем.** S139-09 (workspace MCP auto-connect) и S139-14 (y/N
   вместо sha256) отклонены как более слабые, чем наши `mcp.py`/`commands.py`.
4. **Строгость протокола сохраняем.** S139-15 отклонён: точные коррекции уже есть
   (`protocol_correction`), а автопочинка мутаций — известный путь к усечённым файлам
   (Codebuff сам запрещает repair для write/str_replace).
5. **Экосистема — по минимуму.** S139-07 берём как формат пакета и проверку SHA-256, без
   UI-панелей и без второго маркетплейса.

## Открытые вопросы владельцу

1. S139-03 (фоновые инструменты): нужен ли фоновый режим в headless `run`, или только в TUI?
2. S139-04 (изображения в контекст): включать ли по умолчанию для моделей с vision или
   только явным флагом?
3. S139-07 (плагин-пакеты): достаточно ли локального формата без сетевого маркетплейса
   в 0.1.4.0?
