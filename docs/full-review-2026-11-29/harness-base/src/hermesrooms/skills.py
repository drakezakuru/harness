"""Skill bundles: discovery, slug resolution, reload-diff and disabled re-filter: SKILLS."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Mapping, Optional

_KEY = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.*)$")
_NON_SLUG = re.compile(r"[^a-z0-9]+")


def _scalar(raw: str) -> Any:
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1].replace('\\"', '"').replace("\\'", "'")
    lowered = text.lower()
    if lowered in {"true", "yes", "on"}:
        return True
    if lowered in {"false", "no", "off"}:
        return False
    if lowered in {"null", "~", ""}:
        return None
    return text


def _flow_list(raw: str) -> list[str]:
    inner = raw.strip()[1:-1]
    return [_scalar(part) for part in inner.split(",") if _scalar(part) is not None]


def _parse_doc(lines: list[str]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        indent = len(line) - len(line.lstrip())
        if not stripped or stripped.startswith("#"):
            index += 1
            continue
        match = _KEY.match(stripped)
        if not match or indent != 0:
            index += 1
            continue
        key, value = match.group(1), match.group(2).strip()
        index += 1
        if value in {"|", "|-", "|+", ">", ">-"}:
            block: list[str] = []
            while index < len(lines):
                candidate = lines[index]
                if candidate.strip() and (len(candidate) - len(candidate.lstrip())) <= indent:
                    break
                block.append(candidate)
                index += 1
            base = min((len(item) - len(item.lstrip()) for item in block if item.strip()), default=0)
            text_lines = [item[base:] if len(item) >= base else item for item in block]
            text = "\n".join(text_lines)
            result[key] = text.rstrip() if value.endswith("-") else text.strip("\n")
        elif value.startswith("[") and value.endswith("]"):
            result[key] = _flow_list(value)
        elif value:
            result[key] = _scalar(value)
        else:
            items: list[str] = []
            while index < len(lines) and lines[index].strip().startswith("- "):
                items.append(_scalar(lines[index].strip()[2:]))
                index += 1
            if items:
                result[key] = items
            else:
                result[key] = None
    return result


def parse_safe_yaml(text: str) -> list[dict[str, Any]]:
    """Safe subset: mappings, flow/block sequences, quoted/plain scalars and block scalars."""
    documents: list[list[str]] = []
    current: list[str] = []
    for line in text.splitlines():
        if line.strip() == "---":
            documents.append(current)
            current = []
        else:
            current.append(line)
    documents.append(current)
    parsed = []
    for document in documents:
        if any(line.strip() and not line.strip().startswith("#") for line in document):
            parsed.append(_parse_doc(document))
    return parsed


def slugify(name: str) -> str:
    return _NON_SLUG.sub("-", str(name).strip().lower()).strip("-")


class SkillBundleStore:
    """Read bundles from YAML files; a broken file never breaks discovery."""

    def __init__(self, root: Path, *, available_skills: Optional[Mapping[str, str]] = None) -> None:
        self.root = Path(root)
        self.available_skills = dict(available_skills or {})
        self._cache: dict[str, dict[str, Any]] = {}
        self._cache_mtime: Optional[float] = None

    def _directory(self) -> Path:
        override = os.environ.get("HERMESROOMS_BUNDLES_DIR")
        return Path(override).expanduser() if override else self.root

    def _files(self) -> list[Path]:
        base = self._directory()
        if not base.exists():
            return []
        return sorted(base.glob("*.yaml")) + sorted(base.glob("*.yml"))

    def _max_mtime(self, files: list[Path]) -> float:
        stamps = []
        for path in (self._directory(), *files):
            try:
                stamps.append(path.stat().st_mtime)
            except OSError:
                continue
        return max(stamps, default=0.0)

    @staticmethod
    def _load(path: Path) -> Optional[dict[str, Any]]:
        try:
            documents = parse_safe_yaml(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        for data in documents:
            if not isinstance(data, dict) or not isinstance(data.get("skills"), list):
                continue
            skills = [str(item).strip() for item in data["skills"] if str(item).strip()]
            name = str(data.get("name") or path.stem).strip()
            slug = slugify(name)
            if not name or not skills or not slug:
                continue
            return {
                "name": name,
                "slug": slug,
                "skills": skills,
                "path": str(path),
                "description": str(data.get("description") or "").strip() or f"Load {len(skills)} skills as a bundle",
                "instruction": str(data.get("instruction") or "").strip(),
            }
        return None

    def scan(self) -> dict[str, dict[str, Any]]:
        files = self._files()
        found: dict[str, dict[str, Any]] = {}
        for path in files:
            info = self._load(path)
            if info is None:
                continue
            key = f"/{info['slug']}"
            if key in found:
                continue
            found[key] = info
        self._cache = found
        self._cache_mtime = self._max_mtime(files)
        return found

    def get_bundles(self) -> dict[str, dict[str, Any]]:
        if not self._cache or self._cache_mtime != self._max_mtime(self._files()):
            return self.scan()
        return self._cache

    @staticmethod
    def _normalize(command: str) -> str:
        return str(command).strip().lower().lstrip("/").replace("_", "-")

    def resolve(self, command: str) -> Optional[str]:
        bundles = self.get_bundles()
        target = self._normalize(command)
        for key in bundles:
            if self._normalize(key) == target:
                return key
        return None

    def build_message(
        self,
        command: str,
        *,
        disabled: Any = (),
        user_instruction: str = "",
    ) -> Optional[tuple[str, list[str], list[str]]]:
        key = self.resolve(command)
        if key is None:
            return None
        info = self.get_bundles()[key]
        disabled_set = {str(item) for item in disabled}
        loaded: list[str] = []
        missing: list[str] = []
        skipped_disabled: list[str] = []
        blocks: list[str] = []
        for skill_id in info["skills"]:
            if skill_id in disabled_set:
                skipped_disabled.append(skill_id)
                continue
            payload = self.available_skills.get(skill_id)
            if payload is None:
                missing.append(skill_id)
                continue
            loaded.append(skill_id)
            blocks.append(f"[Loaded as part of the \"{info['name']}\" skill bundle.]\n{payload}")
        if not blocks:
            return None
        lines = [f"Bundle: {info['name']}", info["description"], *blocks]
        if missing:
            lines.append(f"Missing skills: {', '.join(missing)}")
        if skipped_disabled:
            lines.append(f"Disabled skills: {', '.join(skipped_disabled)}")
        if info["instruction"]:
            lines.append(info["instruction"])
        if user_instruction:
            lines.append(user_instruction)
        return "\n\n".join(lines), loaded, missing

    def reload_diff(self) -> dict[str, Any]:
        before = set(self._cache)
        after = set(self.scan())
        return {
            "added": sorted(after - before),
            "removed": sorted(before - after),
            "unchanged": sorted(after & before),
            "total": len(after),
        }

    def _path_for(self, name: str) -> Path:
        slug = slugify(name)
        if not slug:
            raise ValueError("Bundle name normalizes to an empty slug")
        return self._directory() / f"{slug}.yaml"

    def save(
        self,
        name: str,
        skills: list[str],
        *,
        description: str = "",
        instruction: str = "",
        overwrite: bool = False,
    ) -> Path:
        if not str(name).strip():
            raise ValueError("Bundle name is required")
        cleaned = [str(item).strip() for item in skills if str(item).strip()]
        if not cleaned:
            raise ValueError("Bundle must reference at least one skill")
        path = self._path_for(name)
        if path.exists() and not overwrite:
            raise FileExistsError(f"Bundle already exists at {path}")
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [f"name: {name}", "skills:"]
        lines.extend(f"  - {item}" for item in cleaned)
        if description:
            lines.append(f"description: {description}")
        if instruction:
            lines.append("instruction: |")
            lines.extend(f"  {line}" for line in instruction.splitlines())
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.scan()
        return path

    def delete(self, name: str) -> Path:
        path = self._path_for(name)
        if not path.exists():
            raise FileNotFoundError(f"No bundle at {path}")
        path.unlink()
        self.scan()
        return path

    def get(self, name: str) -> Optional[dict[str, Any]]:
        return self.get_bundles().get(f"/{slugify(name)}")
