"""Path-scoped steering rules (`fileMatch` globs) loaded only for a worker's `owned_paths`.

Pure Python standard library only.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase


@dataclass(frozen=True)
class ScopedRule:
    name: str
    file_match: tuple[str, ...]
    instruction: str


def _normalize_rel(path: str) -> str:
    return path.strip().replace("\\", "/").lstrip("./")


def match_steering_rules(
    rules: Sequence[ScopedRule],
    owned_paths: Sequence[str],
) -> list[ScopedRule]:
    """Return rules whose `file_match` globs match at least one path in *owned_paths*."""
    norm_paths = [_normalize_rel(p) for p in owned_paths if p and p.strip()]
    if not norm_paths:
        return []
    matched: list[ScopedRule] = []
    for rule in rules:
        patterns = [_normalize_rel(g) for g in rule.file_match if g and g.strip()]
        if any(fnmatchcase(p, pat) for p in norm_paths for pat in patterns):
            matched.append(rule)
    return matched


def render_scoped_rules(rules: Sequence[ScopedRule], *, max_chars: int = 4000) -> str:
    """Render matched steering rules into a compact prompt block."""
    if not rules:
        return ""
    blocks = [f"[{r.name}] {r.instruction.strip()}" for r in rules if r.instruction.strip()]
    out = "\n".join(blocks)
    return out[:max_chars]


__all__ = ["ScopedRule", "match_steering_rules", "render_scoped_rules"]
