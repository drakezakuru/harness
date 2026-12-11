<!-- Источник: hermes-reverse/STATE_AND_MEMORY.md (строки 175,216). Локальная reverse-копия NousResearch/hermes-agent; в README копии закреплён commit f301e86, фактический HEAD sparse-checkout repo/ = e385ca1e7f2f013197f23c7e7bae3e724df7e4b6 (2026-11-09). Лицензия MIT, Copyright (c) 2025 Nous Research. -->
<!-- Skills: SKILL.md + frontmatter, progressive disclosure, skill_manage, hub/quarantine -->

## 5. Skills

### Формат

Директория + `SKILL.md` (YAML frontmatter + markdown) + опциональные `references/`, `templates/`, `assets/`, `scripts/`.

Frontmatter: `name`, `description` (≤60 chars, one sentence), `version`, `author`, `license`, `platforms`, `metadata.hermes.{tags,category,related_skills,config}`, optional `compatibility`, `requires_apps`, `environments`.

Discovery roots: project > local (`$HERMES_HOME/skills`) > `skills.create_dir` > `external_dirs`. Walk prunes excluded dirs и support dirs самого skill. Same-name/same-path duplicates внутри tier'а считаются unloadable, а не silent shadow.

### Progressive disclosure

Системный промпт содержит только `name: description`, сгруппированные по category. Manifest/snapshot cache ключуется по file signatures, platform, disabled set, plugin rows.

`skills_list` → name+description. `skill_view(name)` → full SKILL.md + `linked_files`. `skill_view(name, file_path=...)` → один referenced file. Skills загружаются целиком; offset/limit pagination нет.

### Создание/улучшение

`skill_manage`: create, edit, patch, delete, write_file/remove_file. Writes atomic, per-skill lock, description ≤60, read-before-write: patch/edit существующего skill или overwrite support file требует fresh `skill_view` в том же background review.

Background reviewer предпочитает:

1. patch загруженного skill;
2. существующий umbrella;
3. support file;
4. только потом новый class-level skill.

Запрещено capture'ить environment failures, negative tool claims, one-off narratives, unresolved dead ends.

Curator авто-управляет только `created_by: "agent"` skills; bundled/hub не трогает, pinned exempt, архивирует вместо delete.

### Hub/install

`hermes skills install` идёт через sources (official optional-skills, GitHub, ClawHub, LobeHub):

1. download `SkillBundle` в quarantine;
2. scan (`tools/skills_guard.py`);
3. `install_from_quarantine`: validate paths, refuse symlinks/junctions и category-bucket overwrites;
4. move в `$HERMES_HOME/skills/<category>/<name>`;
5. provenance в `skills/.hub/lock.json` (source, identifier, trust, scan verdict, content hash, path, files, metadata, timestamps).

Uninstall resolve'ит через lock path с component-wise symlink refusal, чтобы `rmtree` не вышел за пределы.
