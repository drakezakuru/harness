#!/usr/bin/env python3
"""Автоматически обновляет `sha256` и метаданные в `skills/skills-index.json` и `.claude-plugin/marketplace.json`."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)


def _parse_frontmatter(text: str) -> dict[str, Any]:
    m = _FRONTMATTER_RE.match(text.lstrip("\ufeff"))
    if not m:
        return {}
    out: dict[str, Any] = {}
    for line in m.group(1).splitlines():
        if ":" not in line or line.lstrip().startswith("#"):
            continue
        k, v = line.split(":", 1)
        key = k.strip()
        val = v.strip().strip('"').strip("'")
        if key == "tags" and val.startswith("[") and val.endswith("]"):
            out[key] = [item.strip().strip('"').strip("'") for item in val[1:-1].split(",") if item.strip()]
        else:
            out[key] = val
    return out


def sync_skills(repo_root: Path) -> dict[str, Any]:
    skills_dir = repo_root / "skills"
    index_path = skills_dir / "skills-index.json"
    marketplace_path = repo_root / ".claude-plugin" / "marketplace.json"

    existing_index: dict[str, dict[str, Any]] = {}
    if index_path.exists():
        try:
            loaded = json.loads(index_path.read_text(encoding="utf-8"))
            for item in loaded.get("skills", []):
                if isinstance(item, dict) and item.get("name"):
                    existing_index[str(item["name"])] = item
        except (OSError, json.JSONDecodeError):
            pass

    entries: list[dict[str, Any]] = []
    plugins: list[dict[str, Any]] = []
    for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
        slug = skill_md.parent.name
        raw = skill_md.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        meta = _parse_frontmatter(raw.decode("utf-8", errors="replace"))
        prev = existing_index.get(slug, {})
        name = str(meta.get("name") or prev.get("name") or slug)
        description = str(meta.get("description") or prev.get("description") or "")
        tags = meta.get("tags") if isinstance(meta.get("tags"), list) else prev.get("tags", [])
        visibility = str(prev.get("visibility") or "public")
        entries.append({
            "name": name,
            "description": description,
            "tags": list(tags),
            "path": slug,
            "sha256": digest,
            "visibility": visibility,
        })
        plugins.append({
            "name": name,
            "description": description,
            "source": "./",
            "strict": False,
            "skills": [f"./skills/{slug}"],
            "sha256": digest,
        })

    index_payload = {"version": 1, "skills": entries}
    index_path.write_text(json.dumps(index_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if marketplace_path.exists():
        try:
            mp = json.loads(marketplace_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            mp = {}
    else:
        marketplace_path.parent.mkdir(parents=True, exist_ok=True)
        mp = {
            "name": "harness-skills",
            "owner": {"name": "drakezakuru"},
            "metadata": {
                "description": "Harness curated skills marketplace (compatible with Claude Code, Antigravity, Codex, and Harness CLI)",
                "version": "1.0.0",
            },
        }
    mp["plugins"] = plugins
    marketplace_path.write_text(json.dumps(mp, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"skills": len(entries), "index_path": str(index_path), "marketplace_path": str(marketplace_path)}


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync sha256 hashes in skills-index.json and marketplace.json")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parent.parent), help="Repository root")
    args = parser.parse_args()
    result = sync_skills(Path(args.root).resolve())
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
