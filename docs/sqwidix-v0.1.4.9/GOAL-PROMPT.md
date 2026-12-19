# GOAL-PROMPT — Sqwidix v0.1.4.9 (внутр. `0.1.20`)

Выполни Sqwidix v0.1.4.9 (внутр. `0.1.20`) в репозитории `/home/deck/Desktop/sqwidix` (ветка `v0.1.4.0-work`) по `docs/sqwidix-v0.1.4.9/PLAN.md` и `docs/PLAN-QUEUE.md`.

Правила:
1. Работай строго по волнам: W1 (Desktop perf & split: `CycleFeed`/`StudioDiffViewer`/`Composer`/`TODO(merge)`) → W2 (надёжность `cycle/store` reconnect + атомарность `session.py` + очистка слотов `children.py`) → W3 (IPC 5 + безопасный `presets.import --trust` с нативным выбором файла и `confirm.request`) → W4 (ревизия `unwired-allowlist.json` и `BACKLOG.md`, визуальный/perf-прогон) → D1 (бамп `0.1.20`, docs, push).
2. Не ослабляй проверки безопасности (`FullAccessModal`, `PermissionCard`, `redact`, `sanitizeCardHtml`, `confirm.request`), не логируй секреты, соблюдай A20 и лицензии MIT/Apache-2.0/BSD.
3. Экономия памяти (14 GiB RAM): гоняй только затронутые тесты (Vitest/pytest/Playwright), все браузерные и Electron тесты — строго с `--workers=1`. Electron e2e обязательно для W3 (правки main/preload/IPC).
4. Перед коммитом каждой волны: `npm run typecheck`, `npm run build`, `python3 scripts/unwired_guard.py`, `./scripts/check-docs`.
5. Атомарные коммиты по волнам (`feat(0.1.4.9/W1): ...`), веди `docs/sqwidix-v0.1.4.9/WORK.md` и обновляй `docs/PLAN-QUEUE.md`.
6. Пушить на GitHub можно без ожидания CI, но НЕ публикуй релизы и НЕ сливай в `main` без подтверждения владельца.
