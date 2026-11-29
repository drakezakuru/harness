# Hermes skills — reference subset

This directory documents the *skill-set format* used by SwarmDeck. The idea of
carrying agent lessons as versioned, scoped instruction bundles follows the
Hermes reverse-engineering reference (`hermes-reverse`, MIT). No Hermes source
code is included here: only a small, self-authored schema description and
example YAML documents that exercise the subset implemented by
`swarmdeck.skills.loader`.

## Schema (safe YAML subset)

```yaml
slug: lowercase-name        # [a-z0-9]+([-_][a-z0-9]+)*
version: MAJOR.MINOR.PATCH  # non-negative integers
applies:                    # conditions; empty axis = no restriction
  swarms: [roy, scout]
  models: []
  tools: []
disabled: false             # disabled sets are never shown to agents
conflicts_with: []          # explicit slug conflicts (symmetric)
origin: roy-lessons         # opaque provenance label, optional
instructions: |             # agent-visible text
  Line one.
  Line two.
```

Supported syntax: mappings, flow/block sequences, quoted and plain scalars,
booleans, `null`, and literal/folded block scalars (`|`, `|-`, `|+`, `>`).
Multiple sets may be separated by `---`.

## Files

- `roy-lessons.yaml` — swarm-scoped set.
- `deepseek-quirks.yaml` — model-scoped set.
- `browser-care.yaml` — tool-scoped set.
- `conflict-pair.yaml` — two sets with overlapping scopes and different text;
  used to document deterministic conflict detection.
- `disabled-experiment.yaml` — a reviewed-but-disabled set.

These are examples for format discussion and fixtures, not production data.
