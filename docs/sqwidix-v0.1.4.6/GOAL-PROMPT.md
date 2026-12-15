# Sqwidix 0.1.4.6 — промпт цели (`/goal`)

Статус: в [decisions.json](./decisions.json) стоит `awaiting_owner`. Перед запуском владелец отвечает на Q1–Q6 (или «по рекомендациям»). После ответа нужно записать решения в `decisions.json` (`status: decided`, `decided_at`), в раздел «Решения владельца» в `PLAN.md` и подставить их в строку решений ниже.

```text
/goal Выполни версию Sqwidix `0.1.4.6` (внутр. `0.1.17`) в `/home/deck/Desktop/sqwidix` на ветке `v0.1.4.0-work` строго по `docs/PLAN-QUEUE.md`, `docs/sqwidix-v0.1.4.6/PLAN.md`, `docs/sqwidix-v0.1.4.6/decisions.json`, `docs/sqwidix-v0.1.4.6/PHASES.md`, `docs/sqwidix-v0.1.4.6/ZCODE-UX.md` и одобренным макетам `docs/sqwidix-v0.1.4.6/mockups/index.html`. Объём: все 18 пунктов `W046-01`..`W046-18`. Решения владельца: <Q1–Q6 из decisions.json>. Расхождение реализации с макетом считается дефектом.

Организация и неизменные правила:
- Зоны веди параллельно субагентами: до 3 одновременно, каждая в своём worktree `impl/0.1.4.6-<зона>`, `git stash` запрещён. Порядок волн: W1 (`Z1-CORE-PRESETS`, `Z2-CORE-CHILDREN`, `Z3-DESKTOP-BRIDGE`; слияние Z2 → Z1 → Z3) → W2 (`Z4-DESKTOP-SHELL`, `Z5-SETTINGS-PRESETS`) → `D1-GATE`. Вливай последовательно, после каждого слияния — точечные тесты и 5 guards. Контракты 1–4 из PLAN.md фиксированы.
- ZCode закрытый, используем только его UX. Никаких ассетов, CSS, иконок и текстов ZCode; `docs/sqwidix-v0.1.4.6/zcode-ref/` не коммитить.
- Сохраняй неизменными:
  - `dependencies = []` в `harness/pyproject.toml`;
  - A20: только `seconds` и `steps`/`cycles`, без `max_tokens`; чип срока в Desktop предлагает только время и шаги;
  - 9 core-команд в `cli_parser.py` (новая команда `presets` допустима);
  - абстрактные сигнатуры `ToolPort`;
  - относительные импорты;
  - матрицу Electron-only 8/8;
  - главный чанк `index-*.js` < 320 kB.
- Пол безопасности не ослаблять: «полный доступ» не снимает запрет на запись вне папки и в секреты. В пресетах — только ссылки на секреты, а тест проверяет, что `secret_scan` не находит в пресете ничего.
- Пункт закрыт только с живым вызовом и тестом. Обязательны в гейте:
  - визуальные спеки 9 состояний × 2 темы (`W046-16`);
  - Electron e2e «первые 5 минут» на mock-провайдере;
  - тест старого потока событий без child-событий (`W046-10`).
- Полный DoD:
  - локальный гейт: `check-docs`, `gen_secret_paths --check`, `secret_scan`, `rename_guard`, `unwired_guard`, `run_cli_smoke.sh`, точечный `pytest`, в `harness-app` — `typecheck`/`vitest`/`pnpm build`/Playwright;
  - зелёные `acceptance.yml` (5/5) и `nightly.yml` на финальном гейт-SHA;
  - `ACCEPTANCE-EVIDENCE.md` с таблицей «пункт → как проверено» и скриншотами реализации рядом с макетами;
  - `USER-GUIDE.md` и `WORK.md`;
  - аннотированный тег `v0.1.4.6` на docs-коммите;
  - `release-desktop.yml` и независимая проверка Draft Release: 8 вложений, `sha256sum --check --strict` 4/4, `cosign verify-blob`, метаданные `.deb` `0.1.17`, `cmp -s` 2/2;
  - строка 14 в `docs/PLAN-QUEUE.md` → `done`.
- Публикация — по решению Q6 и только после зелёного гейта и успешной независимой проверки. Если что-то не сошлось — не публиковать, остановиться и выдать сводку.
```
