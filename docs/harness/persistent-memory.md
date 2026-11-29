# Persistent memory (H-MEMORY)

Memory is off by default. Enable it in the harness TOML configuration:

```toml
[memory]
enabled = true
user_id = "local-alice"
db_path = "/path/to/private/harness/memory.sqlite3"
context_chars = 2000
review_interval_hours = 24
review_every_n_tasks = 20
max_facts = 50
```

Use a private directory outside the tool workspace. If `db_path` is omitted,
the database is created alongside the configured sessions directory. Use a
different `user_id` for each user of that database. User identifiers scope
queries; they are not authentication or encryption.

Explicit phrases such as `Profile: color=orchid.` and `Remember that the atlas
is purple.` update the profile and facts at the end of a task. Each model call
gets the current persona, profile, facts, and a bounded skill index with selected
procedures in its system message. This block is not written to the conversation
checkpoint, but is visible to the configured model provider. Do not put secrets
in memory directives. Skills are text, not executable tools or permissions.

Complex successful runs save a reusable skill by task/outcome. The skill catalog
matches by title, slug, and tags; only matching bodies that fit the remaining
character budget are loaded. `SkillBook` provides the local management operations
for adding, inspecting, disabling, promoting, and removing procedures.

Self-review is opportunistic: on the first task completion and then at the first
completion after 24 hours or 20 counted tasks, whichever comes first. For a
weekly clock-based review, set `review_interval_hours = 168`; the usage threshold
still applies. Review curates used auto-skills, prunes facts, and atomically
replaces the user-specific `*.base-prompt.txt` without rewriting the persona.
There is no background job while the harness is idle.
