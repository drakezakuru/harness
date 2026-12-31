# P009 · Локальный Desktop · 0.1.6.1 (кандидат)

[Глава 01](../unified-harness/releases/01.md#p009) · [Сырые времена](desktop-ms.json) · [Тест](../../harness-app/e2e-electron/cycle-real-sidecar.spec.ts)

C01, 31.12.2026 · `e7a56be54a63f9f88b38150b21ff3782303f3e34`. Linux, Xvfb, Node 24.22.3, Electron 45.0.0, Python 3.14.6. Собраны main/preload/renderer, `node scripts/verify-build.mjs` прошёл. Установлены локальные колёса sqwidix и sqwidix-remote 0.1.52 в отдельный профиль, без PostgreSQL и запущенного SwarmDeck. Синтетическая модель 127.0.0.1, два свежих HOME.

`cycle.py` хранит локальный реестр. Кнопка Composer → `cycle/store.tsx` → `cycle.grant` → `cycle.start` → `main/bridge.ts` → `CycleSupervisor.startCycle` → установленный sidecar. `cycle.status` локальный; `studio/backends.ts` загружает сохранённый список из localStorage. Зависимости от загрузки удалённых профилей не обнаружено. Сохранены архитектурные решения H08-S01-14, S08-13 и S09-09. H08-S07-06 (цитирование/Design Mode) отложено и к запуску не применялось. Продукт не менялся.

Из `harness-app`: `SQWIDIX_CLI="$V/bin/sqwidix" node node_modules/@playwright/test/cli.js test --config playwright.electron.config.ts cycle-real-sidecar.spec.ts -g 'P001|P009'` — 2 passed за 10.5 с. Оба случая: по одному cycle.started, run_start, finished; две записи разрешены вручную тестом, нет дочерних задач и вопросов, 5 POST без лимитов токенов, итоговые файлы проверены unittest и отдельными примерами. На P009 слушатель owner API принимает соединения, но не отвечает даже на TLS; адрес проверен в локальном TOML. С момента запуска до закрытия Electron соединений с ним не было. Отдельно проверены один клик и checkpoint сессии.

| Вход | cycle.started | run_start | Первое чтение завершено | finished |
|---|---:|---:|---:|---:|
| Enter, контроль P001 на том же дереве | 1140 | 1197 | 1248 | 2461 |
| Send, P009 | 834 | 873 | 933 | 1458 |

Миллисекунды от события в renderer; в [первоначальном P001](../sqwidix-v0.1.5.3/WORK.md) чтение 813 мс. Это одиночные пробы без утверждения о выигрыше. Профилирование PSS, полные серии, стенд, полный CI и выпуск пропущены. Откат — убрать добавленный тест; прежний вход Enter повторно проверен, данные реальных сессий не затрагиваются.
