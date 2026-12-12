# WORK — исполнение 0.1.4.0.1

Источник: [PLAN.md](PLAN.md) + [PHASES.md](PHASES.md). База реализации — финальный `0.1.4.0`
(рекомендация Q1). Внутренняя semver — `0.1.5`, тег — `v0.1.4.0.1` (Cargo не принимает четыре
числовых компонента). Публикация — отдельное решение владельца.

## Волны и зоны

| Волна | Зоны | Ветки | Коммиты | Статус |
|---|---|---|---|---|
| W1 | A1-Z1, C1-CMP | `impl/0.1.4.0.1-A1-Z1`, `-C1-CMP` | `e6da3f8`, `b21dd04` | слиты |
| W2 | A1-Z2, B1-P | `impl/0.1.4.0.1-A1-Z2`, `-B1-P` | `19da14f`, `97c8a62` | слиты |
| W3 | B1-R, C1-SRC, C1-PR | `impl/0.1.4.0.1-B1-R`, `-C1-SRC`, `-C1-PR` | `7eb28f6`, `69121c2`, `461b06f` | слиты |
| W4 | B1-I | `impl/0.1.4.0.1-B1-I` | `e1133c5` | слита |

Интеграционная ветка — `v0.1.4.0.1-work`; финальный код гейта — `26e58b6`.

## Журнал

- 2026-12-12: W1 — A1-Z1 (движок `[permissions]`/`policy.toml`, path-glob, deny до JEV; 53 новых
  теста), C1-CMP (`sqwidix compare`, 10 тестов); независимые прогоны 136 и 23 passed; merge
  `9ea140d`, `47cfd53`.
- 2026-12-12: W2 — B1-P (`zone_plan`/`zone_merge`/`acceptance`, 43 passed), A1-Z2
  (`once/always/reject`, epoch, события прав; 55 новых, 154 passed); merge `0c407ba`, `59cc2ed`.
  Интеграционный фикс: события прав больше не создают псевдо-агента в `sessions list`;
  `[approvals].saved/store` объявлены в конфиге.
- 2026-12-12: W3 — B1-R (`spawn_zone`, worktree/runner, S134-02; 24 теста), C1-SRC (источники
  скиллов; 13 тестов), C1-PR (path rules; 9 тестов); merge `c5659dc`, `ae1720a`, `36617e7`.
  Redaction-фикстуры аттестованы машинно (`185 attested / 0 unapproved`), baseline импортов
  обновлён.
- 2026-12-12: W4 — B1-I (`plan_split`/`plan_run`, `[plan_split]`, finish-гейт критериев,
  spawn-параметры, унификация path-rules; 15 тестов); merge `33c8147`. Интеграционные фиксы:
  worktree-план вынесен в ядро `zone_worktree.py` (S136-02); события прав пишут `action_type`,
  а не `action` (иначе ломались `query`/`truncated` в журнале); spawn-параметры добавлены в
  `ToolPort`/`JournalingPort`/`LocalTools`/`ServerTools`; user-level path-rules сохранены.
- 2026-12-12: версия `0.1.5`; `zone_run._git` передаёт детерминированную git identity (merge зон
  на чистом CI-раннере). Финальный SHA `26e58b6`.
- 2026-12-12: D1 — полный сьют 3127 passed / 6 skipped / 59 deselected; `acceptance.yml`
  48974100641 — 5/5 success; `nightly.yml` 48974100643 — success; четыре guard'а зелёные.
  Матрица: первый прогон 9/10 (флейк `test_server_worker` под нагрузкой стенда), повторный —
  `MATRIX-FINAL rc=0`, 10/10. Корпус: `model CAN-02` безлимитно — finish, 6 шагов, pe=1,
  артефакт `patrol_static`; `model+mini CAN-02` с лимитами зависал на первом ответе модели и
  запущен безлимитно (решение владельца о снятии лимитов для CAN-02).
- 2026-12-12: тег `v0.1.4.0.1` → run 48978179456 success; Draft независимо проверен:
  18 вложений (имена/размеры 18/18), sha256 14/14 OK, cosign Verified OK, DEB/AppStream `0.1.5`
  (amd64/arm64), AppImage x86-64/AArch64, документы побайтово = тег. Публикация не выполнялась.

## Гейт D1

| Проверка | Результат |
|---|---|
| Полный Python-сьют | 3127 passed, 6 skipped, 59 deselected |
| Корпус CAN-01..03 × model/model+mini | 6/6 finish: 4/1, 4/0, 6/1 (CAN-02 model безлимитно), 6/2, 6/2, 6/3 (CAN-02 mini безлимитно); все ≤8 шагов |
| Матрица 10/10 | `MATRIX-FINAL rc=0` на `26e58b6` (10/10 сьютов) |
| Guard'ы | чисто (secret_scan 185/0, rename 495) |
| `acceptance.yml` | 48974100641 — 5/5 success |
| `nightly.yml` | 48974100643 — success |
| Тег и Draft | `v0.1.4.0.1` (объект `563ac10` → `03aeaf1`); run 48978179456 success; Draft проверен: 18 вложений (18/18 размеров), sha256 14/14, cosign Verified OK, `0.1.5` amd64/arm64, AppImage x86-64/AArch64, docs = тег; публикация не выполнялась |
