# Self-dev навыки (learned)

Сюда попадают навыки, которые рой продуцирует сам через `harness/src/harness/self_dev.py`.

## Как это работает сейчас

- `self_dev.py:814-822` создаёт `Skill(slug="self-dev-<idea_id>", origin="learned")`
  и вызывает `reviewer.skills.add(skill)`.
- Хранилище — `backend/swarmdeck/skills/store.py:174-177`: JSON-файл
  `skills-store.json` в каталоге, переданном в `SkillStore(root)`.
- `harness/src/harness/skills.py:37-97` — тот же `Skill` dataclass и
  `curated_defaults()` (protocol-json, evidence-first, context-budget).

## Чего не хватает (факт, не мнение)

1. Файлов `SKILL.md`/`*.yaml` в репозитории нет — экспорт навыков в файлы
   не реализован: `find . -name SKILL.md` → 0.
2. Навык само-развития всегда один и тот же по смыслу: тексты `worked`/`failed`
   подставляются в тело (`self_dev.py:800-820`), то есть это отчёт цикла,
   а не извлечённое правило.
3. `origin="learned"` и `origin="auto"` разрешены моделью (`skills.py:56-57`),
   но пути «auto» (без self-dev) в коде нет.

## Формат файла (Hermes-совместимый, наш движок его понимает)

```yaml
slug: self-dev-<slug>
title: <до 60 символов>
version: 1
origin: learned
pinned: false
disabled: false
tags: [self-dev, уроки]
applies:
  swarms: [harness]
  models: []
  tools: []
conflicts_with: []
instructions: |
  <правило одной фразой>
  <доказательство: что сломалось и чем проверено>
```

## Что делать, чтобы «как у Hermes»

- Писать навыки файлами в этот каталог и грузить их `loader.py`/`SkillStore`.
- Держать версию и `origin=learned`, не перезаписывать `curated`.
- Конфликтующие версии — через `conflicts_with` (движок `skills/conflicts.py` уже
  fail-closed).
