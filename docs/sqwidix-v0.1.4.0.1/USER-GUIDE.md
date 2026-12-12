# Sqwidix v0.1.4.0.1 — руководство пользователя

## Установка и обновление

Пакеты — Linux x64 и arm64 (AppImage/DEB). Версия артефактов — `0.1.4.1`, тег — `v0.1.4.0.1`.
Проверка подписи:

```bash
sha256sum --check --strict SHA256SUMS
cosign verify-blob --bundle SHA256SUMS.sigstore.json \
  --certificate-identity 'https://github.com/drakezakuru/harness/.github/workflows/release-desktop.yml@refs/tags/v0.1.4.0.1' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com SHA256SUMS
```

Обновление с v0.1.4.0: завершите активный цикл, закройте приложение, установите пакет в том же
варианте Desktop. Профиль, история и контрольные точки сохраняются. Для CLI проверьте
`sqwidix --version` — ожидается `0.1.4.1`.

## Бюджет: только время и шаги (A20)

Бюджет задачи — `seconds`, `steps`, `cycles`; токены не лимит ни на одном входе.
`[limits].tokens` и cycle-команды с `tokens` отвергаются. В Desktop кнопка «Raise limit»
добавляет минуты к дедлайну; поля «Token limit» нет.

## Права: `[permissions]` и `policy.toml`

Единый движок проверяет действие до JEV. Правила упорядочены, побеждает последнее совпавшее:

```toml
[[permissions.rules]]
action = "write"
resource = "path:docs/**"
effect = "allow"

[[permissions.rules]]
action = "read"
resource = "path:docs/private/**"
effect = "deny"
```

`effect = allow | deny | ask`; `resource = any | path:<glob> | url:<glob> | skill:<id> |
role:<id> | server:<id>`. `any` допустим только для `deny`/`ask`. `deny` срабатывает до JEV,
скрывает действие из списка в промпте и не может быть снят `always` или auto-approve. `allow`
не отменяет JEV и жёсткий пол безопасности. Неизвестный ключ, действие или эффект — ошибка
запуска.

Проектная политика — `.harness/policy.toml`; применяется только в доверенной папке:

```toml
[[rule]]
action = "write"
match = "prefix:harness/src/harness/"
effect = "allow"

[[rule]]
action = "browser_click"
match = "glob:*buy*"
effect = "deny"
```

`match` — `prefix:`, `glob:` (`*`, `?`) или линейный `regex:` (без групп, альтернации,
backreference, lookaround и вложенных квантификаторов). До 64 правил, правило ≤160 символов,
шаблон ≤128. Недоверенная папка не даёт `allow`; событие пишется в журнал.

## Сохранённые подтверждения: once/always/reject

При запросе подтверждения CLI/TUI предлагают:

- `o` / `once` — только этот вызов, на диск не пишется;
- `a` / `always` — сохранить конкретный паттерн (путь, URL, ID скилла/роли) в
  `.harness/approvals.json` (`0600`, project-scope);
- `r` / `reject` — отклонить все ожидающие подтверждения этой сессии; новые запросы сразу
  отклоняются до новой сессии или явного сброса.

Сохранённое `always` действует только при той же эпохе политики (хэш `[approvals]`,
`[permissions]`, `policy.toml` и схемы). После изменения политики оно не применяется, но не
удаляется; в журнале — `approval_epoch_changed`. `always` не перекрывает `deny`, `human_only`
и пол безопасности. Старый ответ `y/да` означает `once`.

## Автодробление плана: `plan split` / `plan run`

Харнесс разбирает широкий markdown-план (как `WORK.md`) на зоны по владению файлами и запускает
их волнами по 2–3 в изолированных worktree:

```bash
sqwidix plan split PLAN.md --config profile.toml
sqwidix plan run <run_id> --config profile.toml
```

В чате/агенте доступны действия `plan_split` и `plan_run` (только корень, только build-фаза).
`plan_split` создаёт `<session>/zones/<run_id>/zones.json`, брифы `BRIEF.md` (sha256 в журнале)
и `PLAN-RUN.md`; `plan_run` выполняет волны, мержит зоны последовательно и пишет машинный отчёт.

Правила и предохранители:

- база — git-репозиторий с чистым `git status`; один `base_sha` для всех зон;
- каждый пункт плана получает файлы (`files:` пункта, `zone-map.toml` или упоминания путей);
  пункт без файлов и пересечение владения — ошибка до запуска;
- зависимости — по `depends:`/ссылкам на ID; цикл — ошибка; упавшая зона даёт `skipped`
  зависимым, но не отменяет остальные;
- проверки зоны — только из `[verification].allowlist`; после merge — затронутые тесты и четыре
  guard'а, иначе зона `rejected` и откат в integration-worktree;
- `plan_run` доступен только с локальным `ChildManager`; модельный `spawn` не может породить
  роль `implementer` — зоны запускает внутренний `spawn_zone`.

```toml
[plan_split]
enabled = false        # автоматический запуск после одобрения плана
parallel = 3           # 2–3 зоны в батче
max_zones = 12         # 1–32
zone_steps = 60        # 1–500 или "off"
zone_seconds = 1800    # 60–86400 или "off"
check_timeout_s = 600  # 1–3600
keep_worktrees = false
guard_checks = ["guards"]
base_clean_required = true
```

`tokens`, `max_kb`, `context_kb` и неизвестные ключи — ошибка.

## Критерии приёмки

В пунктах плана можно задать `acceptance:` (`pytest_x`, `contains:<маркер>`). Критерий
`tool_result` закрывается только успешным вызовом инструмента в текущей ревизии; `check` —
успешной проверкой; `contains:<маркер>` — успешной проверкой, в выводе которой есть маркер.
Steer владельца или замечание ревьюера повышают ревизию и переоткрывают не-manual критерии.
`finish` с открытыми/заблокированными критериями не принимается — цикл получает список ID и
требуемое доказательство. В отчёте — `acceptance: {revision, met, open, blocked}`.

## Делегирование child-разговором

`spawn` принимает дополнительные параметры:

| Параметр | Значения | Правило |
|---|---|---|
| `target` | `local`, `cloud` | `cloud` без серверного транспорта — `target_unavailable`, без тихого local-fallback |
| `isolation` | `shared`, `worktree` | `worktree` создаёт отдельный worktree; при провале — отказ, не shared |
| `brief` | `{objective, files, done_when, checks}` | обязателен при `worktree`/`cloud`; `goal` остаётся совместимым |
| `isolation_note` | непустая строка | обязателен при деградации worktree→shared |
| `parent_conversation_id` | id сессии | валидируется, попадает в отчёт |

## Сравнение моделей: `sqwidix compare`

```bash
sqwidix compare --task-file TASK.md --profile fast --profile big --runs 2 --out cmp/
sqwidix compare pick <run_id> --out cmp/
```

Каждый прогон — отдельный workdir (worktree от base SHA; копия только с `--allow-copy` и
`isolation_note`), отдельная сессия и лимиты, без записи в основную папку и без push.
`compare.json` содержит diff по файлам (`additions`/`deletions`) и метрики (шаги, время,
tool calls); `compare.md` — таблицу. Провал одного прогона не отменяет остальные; победитель —
только вручную через `pick`.

## Источники скиллов

```bash
sqwidix skills sources add https://example/index.json --name community --format claude
sqwidix skills sources list
sqwidix skills sources remove community
sqwidix skills search <запрос>
```

Хранилище — `~/.config/sqwidix/skills-sources.json` (`0600`). Только HTTPS (localhost — для
тестов), URL с credentials отвергается. Поддерживаются форматы `sqwidix` и `claude`
(`{"skills": [...]}` / `{"plugins": [...]}`); поиск идёт по источникам в порядке имени, при
дубликате побеждает первый. Установка — существующий `skills install` с проверкой sha256/архива.

## Path-triggered rules

Файлы `.harness/rules/*.md` с frontmatter `paths:` (glob или список) срабатывают на успешный
результат инструмента с путём: блок `<path_rule>` добавляется в extended_content результата,
один раз на правило за разговор. В сообщение пользователя правило не попадает; тело файла не
пишется в журнал. Невалидный frontmatter — правило не грузится (`path_rule.error`); секретные
пути и symlink не триггерят. Project-правила с `paths:` ведёт только этот канал; user-level
правила (`~/.sqwidix/rules`) загружаются как раньше.

## Диагностика

| Состояние | Действие |
|---|---|
| `permission_denied` | Правило `deny` запретило действие; смотрите `rule`/`origin` в журнале. |
| `permission_required` | Нужно подтверждение владельца; в non-interactive — остановка. |
| `approval_epoch_changed` | Политика изменилась; сохранённые `always` не применяются, подтвердите заново. |
| `unassigned_item` / `file_overlap` | План не размечен по файлам или зоны пересекаются; исправьте `files:`/`zone-map.toml`. |
| `dependency_cycle` | Цикл зависимостей зон; разорвите `depends:`. |
| `check_unavailable` | Проверка зоны не входит в `[verification].allowlist`. |
| `ownership_violation` | Зона изменила чужой файл; merge отклонён. |
| `acceptance_open` | У зоны/задачи остались открытые критерии приёмки; `finish` заблокирован. |
| `target_unavailable` | `spawn target=cloud` без серверного транспорта. |
| `worktree_unavailable` | Worktree не создан; зона не деградирует в shared. |
