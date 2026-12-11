# 0.1.4.0.2 — план версии

**Плагины, расширения и benchmark правки кода**.

Источник — решения владельца 2026-12-11 (опрос 28 отложенных, каждый пункт через виджет): `docs/sqwidix-v0.1.4.0.1/decisions.json`. Ручная правка списка пунктов запрещена.

Тема: плагинная инфраструктура (S133-06, S138-01..04, S139-07) + упрощение cycle (S133-13), recipes (S134-09), сценарий правки кода в корпусе (S135-18).

## Пункты

- [ ] **S133-06** · Плагины · риск medium · MIT · `opencode v2.5.1: plugins.mdx, packages/core/src/plugin/`
      Формализовать плагины: манифест с ID, включение/отключение по ID и wildcard, минус для отключения, встроенные плагины с запретом отключения (политика/redaction). Точки расширения — hooks вокруг вызова инструмента, трансформация агента/промпта, регистрация действий. Локальные каталоги и пакеты — позже.
      *решение: владелец: «в 01402»*
- [ ] **S133-13** · Артефакты · риск high · MIT · `opencode v2.5.1: snapshots.mdx; Sqwidix 2f3ccc2: cycle.py, rollback.py, rewind.py`
      Упростить cycle по умолчанию: снапшот на шаг (best effort) плюс /undo и /redo; реестр циклов, ledger, rollback/rewind/export оставить опцией для не-Git и аудита. Не удалять, а сделать advanced-профилем.
      *решение: виджет*
- [ ] **S134-09** · recipes · риск medium · Apache-2.0 · `goose: crates/goose/src/recipe/mod.rs, documentation/docs/guides/recipes/recipe-reference.md (69c60d3)`
      Recipe YAML: parameters, extensions, settings, retry (max_retries, shell success checks, on_failure, таймауты), deeplink
      *решение: виджет*
- [ ] **S135-18** · benchmark · риск medium · Apache-2.0 · `aider@5dc9490: benchmark/README.md; aider/website/docs/benchmarks.md`
      Сценарий правки существующего кода: стаб, тесты, второй шанс по выводу тестов, Docker/netns, свой фикстурный набор
      *решение: виджет*
- [ ] **S138-01** · plugins/versions · риск low · MIT · `DSH (plugin-manager: engines.dsh, version-exemptions)`
      Объявлять engines (совместимость с версией Sqwidix) в манифесте любого внешнего набора расширений (MCP-набор, hooks-пакет, commands-пакет, skills-pack); несовместимый — отказ с явным exact-version исключением.
      *решение: виджет*
- [ ] **S138-02** · plugins/view · риск medium · MIT · `DSH (plugin-manager: список/тумблеры/inspect) + HE (plugin gate)`
      Единый `sqwidix plugins` (list/enable/disable/inspect) поверх MCP-серверов, hooks, команд и скиллов: имя, тип, enabled, sha256, путь; без установки кода и без сети.
      *решение: виджет*
- [ ] **S138-03** · plugins/capabilities · риск medium · MIT · `HE (исторический референс v0.1.1; PluginContext + capability ids)`
      Capability-манифест внешнего пакета: tools.override, network.egress, fs.write, hooks.install; consent-гейт при установке, неизвестные capability отбрасываются fail-closed.
      *решение: виджет*
- [ ] **S138-04** · plugins/index · риск medium · MIT · `DSH (plugin index / Discover) + наш skills_marketplace.py`
      Расширить индекс маркетплейса скиллов до общего индекса расширений: kind = skill / mcp / hook / command, версия, совместимость, иконка; сохранить HTTPS-only, обязательный sha256 и запрет cross-origin.
      *решение: виджет*
- [ ] **S139-07** · plugins · риск medium · closed (UX-only) · `ZCode .zcode-plugin/plugin.json and marketplaces (289+67)`
      plugin package format over skills_marketplace: manifest (name, version, skills, commands, mcp, hooks) with several components per package, SHA-256 verified install
      *решение: виджет*

## Правила (те же, что в серии)

- A20: бюджет — только время (`seconds`) и шаги (`steps`/`cycles`); токены не лимит; никаких «уложись в N КБ».
- Код — только MIT/Apache-2.0/BSD; AGPL/FSL/GPL — чтение UX, без копирования кода и фрагментов.
- Ключи только в 0600 вне git; секреты не логировать. Новая платная квота/маршрут — отдельное решение владельца.
- Прогоны и полные сьюты — только на `amazon-kokoleka` и GitHub Actions; числа — машинные (`result.json`, отчёты).
- Реализация — субагентами в отдельных worktree/ветках от вершины предыдущей версии; merge последовательно.

## Гейт и DoD

- Корпус CAN-01..03 × 2 профиля (K1 финиша, K2 ≤ 2 ошибок протокола, K3 ≤ 8 шагов) на согласованном маршруте.
- Четыре guard зелёные; полный сьют (Python + harness-app vitest/typecheck) зелёной.
- Зелёные acceptance.yml/nightly.yml на финальном SHA; тег → Draft Release → независимая проверка вложений.
- Публикация — отдельное решение владельца.

_Сгенерировано 2026-12-11 из реестра и решений; обновляется регенерацией, не вручную._
