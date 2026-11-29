# Skills

| Где | Что | Формат и загрузчик | Почему отдельно |
|---|---|---|---|
| `curated/` | `context-budget`, `evidence-first`, `protocol-json` | YAML SkillSet для `swarmdeck.skills.loader` | У каждого свой `slug`, `version`, `applies`, `conflicts_with`; слияние ломает выбор и конфликт-детект |
| `dopamine/` | Один стиль: `SKILL.md` как точка входа + `talk.md`, `changelog.md`, `readme.md` | `SKILL.md` для `harness.skills_kb`, режимы — обычные `.md` | Это один стиль с тремя режимами, поэтому одна папка, а не три скилла; источник — [AnnenkovLabs/dopamine-talk](https://github.com/AnnenkovLabs/dopamine-talk) (MIT, см. `DOPAMINE-NOTICE.md`) |
| `skilldex/` | Skillser: 7166 `SKILL.md`, сгенерированный индекс на 7164 записи | `SKILL.md` + Harness-индекс | Лежит внутри `skills/`; включается явно через `[skills] root` и грузит только релевантные (`max_skills=5`, бюджет 8000) |
| `hermes-reference/` | Примеры формата Hermes | YAML-фикстуры | Reference, не боевые инструкции; смешивать с live нельзя |
| `self-dev/` | Документация по learned-навыкам | README | Это не навык, а описание механики |
| `skills-index.json` | Публичный индекс `SKILL.md`-навыков | JSON для `harness.skills_kb` | Без `visibility: public` каталоги считаются приватными и не подгружаются |
| `DOPAMINE-NOTICE.md` | MIT-лицензия и attribution | — | Требование лицензии |

## Почему не один общий `SKILL.md`

`curated` и `hermes-reference` — YAML для другого загрузчика (`swarmdeck.skills.loader`), а `dopamine` — `SKILL.md` для `harness.skills_kb`. Один файл не сможет быть одновременно YAML-набором с `slug`/`applies`/`conflicts_with` и текстовым `SKILL.md`; при слиянии сломается выбор скиллов и конфликт-детект. `hermes-reference` — примеры формата, их нельзя подмешивать к рабочим инструкциям.

## Куда добавлять новый навык

- Политика для роя (YAML): `curated/<slug>.yaml` с `slug`, `version`, `applies`, `instructions`.
- Знание для `harness.skills_kb`: `skills/<name>/SKILL.md` плюс запись в `skills-index.json` с `visibility: public`.
- Пример формата: `hermes-reference/`, не в индекс.

## Как включить в CLI

В конфиге Harness:

```toml
[skills]
enabled = true
root = "skills"
```

Путь `root` — от корня проекта. После этого `attach_skills` подгружает релевантные скиллы по задаче.

## Ограничение

Живой автопилот `controller/autopilot.py` этот стор не читает: он собирает промпт из `PREAMBLE`, `LAWS` и файлов ролей. Чтобы стиль влиял на живой рой, нужно отдельное решение — вшить его в `build_prompt` или в конкретную роль. Это не сделано, чтобы не менять поведение всех агентов без явного согласия.
