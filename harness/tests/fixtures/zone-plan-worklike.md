# 0.1.5.0 — WORK-подобная фикстура планировщика зон

Фикстура для F-01: широкий план, который харнесс режет на зоны без ручного
распределения по каждой зоне. Пути и проверки вымышленные: фикстура проверяет
планировщик, а не файлы репозитория.

## Пункты

- [ ] **S140-01** · planner · risk low · MIT · `internal: zone planner`
      Детерминированный разбор широкого плана: пункты, зависимости и пути.
      files: harness/src/harness/planner_route.py, harness/tests/test_planner_route.py
      checks: pytest_planner
      acceptance: pytest_planner, contains:zone-plan
- [ ] **S140-02** · merge · risk medium · MIT · `internal: zone merge`
      План merge для зоны: argv без shell, проверка владения и откат.
      files: harness/src/harness/planner_merge.py, harness/tests/test_planner_merge.py
      checks: pytest_merge
      acceptance: pytest_merge, contains:ownership_violation
- [ ] **S140-03** · acceptance · risk medium · MIT · `internal: acceptance board`
      Ревизии критериев приёмки: tool_result, steer, reviewer и finish-гейт.
      checks: pytest_acceptance
      acceptance: pytest_acceptance, manual:ревизии-подтверждены
- [ ] **S140-04** · документация · risk low · MIT · `internal: docs`
      Раздел документации о волнах, брифах и последовательном merge.
      checks: check_docs
      acceptance: manual:раздел-документации
- [ ] **S140-05** · cli · risk medium · MIT · `internal: cli`
      Команда явного запуска планировщика без изменения горячих файлов ядра.
      Проверить поведение через harness/tests/test_planner_cli.py.
      checks: pytest_cli
      acceptance: pytest_cli
- [ ] **S140-06** · хранилище · risk medium · MIT · `internal: storage`
      Хранилище результатов зон: чтение и запись отчёта без сети.
      Проверить через harness/tests/test_planner_store.py.
      checks: pytest_store
      acceptance: manual:хранилище-проверено
- [ ] **S140-07** · integration · risk high · MIT · `internal: wire`
      Проводка планировщика в единый отчёт и итоговую сводку.
      files: harness/src/harness/planner_wire.py, harness/tests/test_planner_wire.py
      depends: S140-01
      checks: pytest_wire
      acceptance: pytest_wire, contains:integration

## Правила

- A20: бюджеты — только шаги и секунды; токены и КБ не лимит.
- Код — только MIT/Apache-2.0/BSD; AGPL/FSL — чтение UX без копирования.
- Секреты — только вне git, 0600, без логирования.
