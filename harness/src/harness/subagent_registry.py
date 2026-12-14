"""Canonical local SubagentRegistry (`ROL-02` / `roles/local/*.md`).

Strictly loads clean-room MIT role definitions from `roles/local/` (never falling
back to quarantined server roles in `roles/deploy/verification/` or `roles/rooms/self-dev/`).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from harness.atomic_write import atomic_write_text, safe_open_read_bytes
from harness.port import ToolError
from harness.safety import READ_ONLY_TOOLS, redact

ALWAYS = frozenset({"jev_ask", "finish"})
VALID_ROLE_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
VALID_OUTPUTS = frozenset({"summary", "findings", "implementation"})
VALID_VERDICTS = frozenset({"pass", "fail", "needs-info"})

# S133-21: one JSON schema per role output kind. Unknown keys are rejected (fail-closed),
# types are checked at finish, and no byte/token limits are involved (A20).
RESULT_SCHEMAS: dict[str, dict[str, Any]] = {
    "summary": {
        "required": frozenset({"summary"}),
        "fields": {
            "summary": "str",
            "files": "list[str]",
            "findings": "list[str|dict]",
            "openQuestions": "list[str]",
        },
    },
    "findings": {
        "required": frozenset({"findings"}),
        "fields": {
            "verdict": "verdict",
            "findings": "list[str|dict]",
            "evidence": "list[str]",
        },
    },
    "implementation": {
        "required": frozenset({"filesChanged"}),
        "fields": {
            "filesChanged": "list[str]",
            "testsRun": "list[str]",
            "blockers": "list[str]",
        },
    },
}

_SCHEMA_HINTS = {
    "summary": "summary (строка, обязательна), files (список строк), findings (список), openQuestions (список строк)",
    "findings": "findings (список, обязателен), verdict (pass|fail|needs-info), evidence (список строк)",
    "implementation": "filesChanged (список строк, обязателен), testsRun (список строк), blockers (список строк)",
}
_SERVER_ROLES = ("coder", "researcher", "reviewer", "implementer", "qa-engineer", "security-auditor", "finder")

_PACKAGE_DIR = Path(__file__).resolve().parent
# Never resolve an installed wheel's roles relative to cwd or an adjacent unrelated checkout.
_SOURCE_ROOT = _PACKAGE_DIR.parent.parent.parent
DEFAULT_LOCAL_ROLES_DIR = (
    _SOURCE_ROOT / "roles" / "local"
    if (_PACKAGE_DIR.parent.parent / "pyproject.toml").is_file() and _PACKAGE_DIR.parent.name == "src"
    else _PACKAGE_DIR / "local_roles"
)
MAX_ROLE_BYTES = 64 * 1024

BUILTIN_CORE_TOOLS: dict[str, frozenset[str]] = {
    "researcher": READ_ONLY_TOOLS | frozenset({"browser_open", "browser_screenshot", "web_search", "web_fetch"}) | ALWAYS,
    "browser": frozenset({"browser_open", "browser_click", "browser_type", "browser_screenshot", "web_fetch"}) | ALWAYS,
    "coder": frozenset({"read", "write", "edit", "search_files", "grep", "search_text", "skill_view", "code_search", "code_map", "web_search", "web_fetch"}) | ALWAYS,
    "lead": (
        frozenset({
            "read", "write", "edit", "search_files", "grep", "search_text", "skill_view", "code_search", "code_map",
            "browser_open", "browser_click", "browser_type", "browser_screenshot",
            "web_search", "web_fetch", "spawn", "wait_children",
        })
        | ALWAYS
    ),
}


class RoleNotFoundError(ValueError):
    """Raised when a requested role is missing from the local registry."""


class RoleValidationError(ValueError):
    """Raised when a role definition violates frontmatter/safety schema."""


@dataclass(frozen=True)
class RoleSpec:
    name: str
    title: str
    description: str
    prompt: str
    license: str
    read_only: bool
    can_ask_user: bool
    can_spawn: bool
    spawnable: bool
    output: str
    max_turns: int | None
    model: str | None
    tags: tuple[str, ...]
    tools: frozenset[str]
    # S139-02: a deny-list narrows the computed allow-list; it can never widen it.
    disallowed_tools: frozenset[str] = frozenset()
    inject_agents_md: bool = False
    source_path: str = "builtin"
    builtin: bool = False


def resolve_model(
    *,
    per_invocation: str | None = None,
    role_model: str | None = None,
    project_model: str | None = None,
    main_model: str | None = None,
) -> str | None:
    """Resolve effective model ID by canonical precedence: per-invocation > role > project > main."""
    for candidate in (per_invocation, role_model, project_model, main_model):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _schema_fits(value: Any, kind: str) -> bool:
    if kind == "str":
        return isinstance(value, str) and bool(value.strip())
    if kind == "verdict":
        return isinstance(value, str) and value in VALID_VERDICTS
    if kind == "list[str]":
        return isinstance(value, list) and all(isinstance(item, str) for item in value)
    if kind == "list[str|dict]":
        return isinstance(value, list) and all(isinstance(item, (str, dict)) for item in value)
    return False


def validate_role_result(spec: RoleSpec, report: Any) -> str | None:
    """S133-21: fail-closed check of a role's `finish.report` against its output schema.

    Returns ``None`` when the report is valid, otherwise a short reason naming only
    keys and types (never report content, which may contain secrets).
    """
    schema = RESULT_SCHEMAS.get(spec.output)
    if schema is None:
        return f"неизвестная схема результата {spec.output!r}"
    if isinstance(report, str):
        text = report.strip()
        if not text:
            return "report пуст; ожидается JSON-объект"
        try:
            report = json.loads(text)
        except ValueError:
            return "report не разобрался как JSON-объект"
    if not isinstance(report, dict):
        return "report должен быть JSON-объектом"
    fields: dict[str, str] = schema["fields"]
    unknown = sorted({str(key) for key in report} - set(fields))
    if unknown:
        return "неизвестные поля report: " + ", ".join(unknown)
    missing = sorted(schema["required"] - set(report))
    if missing:
        return "в report нет обязательных полей: " + ", ".join(missing)
    for key, value in report.items():
        if not _schema_fits(value, fields[key]):
            return f"поле report {key!r} не соответствует типу {fields[key]}"
    return None


def role_schema_text(output: str) -> str:
    """Prompt fragment describing the role's required `finish.report` schema."""
    hint = _SCHEMA_HINTS.get(output)
    if hint is None:
        return ""
    return (
        "Структурированный результат роли обязателен: в finish.report верни один JSON-объект с полями "
        f"{hint}. Лишние поля, неверные типы и пустой report отклоняются (fail-closed)."
    )


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if val in ("true", "True"):
        return True
    if val in ("false", "False"):
        return False
    if val in ("null", "None", "~", ""):
        return None
    if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
        return val[1:-1]
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in inner.split(",")]
    if re.fullmatch(r"-?\d+", val):
        return int(val)
    return val


def parse_role_markdown(text: str, *, source_path: str = "<memory>") -> tuple[dict[str, Any], str]:
    """Parse strict YAML-subset frontmatter and prompt body from a role `.md` file."""
    if not text.startswith("---\n"):
        raise RoleValidationError(f"{source_path}: missing YAML frontmatter '---'")
    end = text.find("\n---\n", 4)
    if end == -1:
        # Handle EOF immediately after '---'
        if text[4:].rstrip().endswith("\n---"):
            end = text.rfind("\n---")
            body = ""
        else:
            raise RoleValidationError(f"{source_path}: unterminated YAML frontmatter")
    else:
        body = text[end + 5 :].strip()
    header_lines = text[4:end].splitlines()
    meta: dict[str, Any] = {}
    current_list_key: str | None = None
    for idx, line in enumerate(header_lines, start=2):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- "):
            if current_list_key is None or not isinstance(meta.get(current_list_key), list):
                raise RoleValidationError(f"{source_path}:{idx}: unexpected list item without key")
            meta[current_list_key].append(_parse_scalar(stripped[2:]))
            continue
        if ":" not in line:
            raise RoleValidationError(f"{source_path}:{idx}: invalid frontmatter line")
        key, _, rest = line.partition(":")
        key = key.strip()
        rest_s = rest.strip()
        if not key or key in meta:
            raise RoleValidationError(f"{source_path}:{idx}: empty or duplicate key")
        if rest_s == "":
            meta[key] = []
            current_list_key = key
        else:
            meta[key] = _parse_scalar(rest_s)
            current_list_key = None
    if not body:
        raise RoleValidationError(f"{source_path}: empty role prompt body")
    return meta, body


def _role_from_meta(meta: dict[str, Any], prompt: str, *, source_path: str) -> RoleSpec:
    name = meta.get("name")
    if not isinstance(name, str) or not VALID_ROLE_SLUG.fullmatch(name):
        raise RoleValidationError(f"{source_path}: invalid role name {name!r}")
    lic = meta.get("license")
    if lic != "MIT":
        raise RoleValidationError(f"{source_path}: role {name!r} must declare 'license: MIT' (got {lic!r})")
    for bkey in ("read_only", "can_ask_user", "can_spawn", "spawnable"):
        if bkey in meta and not isinstance(meta[bkey], bool):
            raise RoleValidationError(f"{source_path}: {bkey} must be boolean")
    read_only = bool(meta.get("read_only", True))
    can_ask_user = bool(meta.get("can_ask_user", False))
    can_spawn = bool(meta.get("can_spawn", False))
    spawnable = bool(meta.get("spawnable", not can_spawn))
    if read_only and can_spawn:
        raise RoleValidationError(f"{source_path}: read_only role {name!r} cannot set can_spawn=true")
    output = str(meta.get("output", "findings" if read_only else "summary"))
    if output not in VALID_OUTPUTS:
        raise RoleValidationError(f"{source_path}: invalid output {output!r}")
    max_turns = meta.get("max_turns")
    if max_turns is not None and (isinstance(max_turns, bool) or not isinstance(max_turns, int) or max_turns <= 0):
        raise RoleValidationError(f"{source_path}: max_turns must be positive int or null")
    model = meta.get("model")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise RoleValidationError(f"{source_path}: invalid model {model!r}")
    raw_tags = meta.get("tags", [])
    if not isinstance(raw_tags, list) or not all(isinstance(t, str) for t in raw_tags):
        raise RoleValidationError(f"{source_path}: tags must be list of strings")
    tags = tuple(raw_tags)

    # S139-02: a role may narrow its allow-list and opt into a bounded, redacted
    # workspace AGENTS.md block in the child prompt.
    raw_denied = meta.get("disallowed_tools", [])
    if not isinstance(raw_denied, list) or not all(isinstance(t, str) and t.strip() for t in raw_denied):
        raise RoleValidationError(f"{source_path}: disallowed_tools must be list of strings")
    denied = frozenset(item.strip() for item in raw_denied)
    if len(denied) != len(raw_denied):
        raise RoleValidationError(f"{source_path}: duplicate tool in disallowed_tools")
    protected = denied & ALWAYS
    if protected:
        raise RoleValidationError(f"{source_path}: disallowed_tools cannot remove protocol actions {sorted(protected)}")
    inject_agents_md = meta.get("inject_agents_md", False)
    if not isinstance(inject_agents_md, bool):
        raise RoleValidationError(f"{source_path}: inject_agents_md must be boolean")

    default_tools = (
        (READ_ONLY_TOOLS | ALWAYS)
        if read_only
        else (
            BUILTIN_CORE_TOOLS["lead"]
            if can_spawn
            else (frozenset({"read", "write", "edit", "search_files", "grep", "search_text", "skill_view", "code_search", "code_map"}) | ALWAYS)
        )
    )
    raw_tools = meta.get("tools")
    if raw_tools is not None:
        if not isinstance(raw_tools, list) or not all(isinstance(t, str) for t in raw_tools):
            raise RoleValidationError(f"{source_path}: tools must be list of strings")
        tools = frozenset(raw_tools) | ALWAYS
    else:
        tools = default_tools
    # Deny-list narrows the allow-list before every later floor/intersection check.
    tools = tools - denied

    if read_only:
        illegal = tools - (READ_ONLY_TOOLS | ALWAYS)
        if illegal:
            raise RoleValidationError(f"{source_path}: read_only role {name!r} has non-readonly tools {sorted(illegal)}")
    if not can_spawn:
        tools = tools - frozenset({"spawn", "wait_children"})
    if not can_ask_user:
        tools = tools - frozenset({"ask_user"})

    return RoleSpec(
        name=name,
        title=str(meta.get("title") or name),
        description=str(meta.get("description") or ""),
        prompt=prompt,
        license="MIT",
        read_only=read_only,
        can_ask_user=can_ask_user,
        can_spawn=can_spawn,
        spawnable=spawnable,
        output=output,
        max_turns=max_turns,
        model=model.strip() if isinstance(model, str) else None,
        tags=tags,
        tools=tools,
        disallowed_tools=denied,
        inject_agents_md=inject_agents_md,
        source_path=source_path,
        builtin=False,
    )


def validate_custom_role_markdown(text: str, *, expected_name: str) -> RoleSpec:
    """Validate an imported workspace role before storing or activating it."""
    if not VALID_ROLE_SLUG.fullmatch(expected_name) or len(text.encode("utf-8")) > MAX_ROLE_BYTES:
        raise RoleValidationError("invalid role filename or file too large")
    source = f"{expected_name}.md"
    spec = _role_from_meta(*parse_role_markdown(text, source_path=source), source_path=source)
    if spec.name != expected_name or spec.name in BUILTIN_CORE_TOOLS or spec.name == "arbiter":
        raise RoleValidationError("role name must match filename and cannot overwrite a protected role")
    return spec


def _builtin_specs() -> dict[str, RoleSpec]:
    return {
        "researcher": RoleSpec(
            name="researcher",
            title="Researcher",
            description="Built-in read-only research agent.",
            prompt="Исследуй кодовую базу и внешние источники строго в режиме чтения.",
            license="MIT",
            read_only=True,
            can_ask_user=False,
            can_spawn=False,
            spawnable=True,
            output="summary",
            max_turns=None,
            model=None,
            tags=("builtin", "read-only"),
            tools=BUILTIN_CORE_TOOLS["researcher"],
            source_path="builtin",
            builtin=True,
        ),
        "browser": RoleSpec(
            name="browser",
            title="Browser Agent",
            description="Built-in browser interaction agent.",
            prompt="Взаимодействуй с веб-страницами в рамках доступных browser/web_fetch инструментов.",
            license="MIT",
            read_only=False,
            can_ask_user=False,
            can_spawn=False,
            spawnable=True,
            output="summary",
            max_turns=None,
            model=None,
            tags=("builtin", "browser"),
            tools=BUILTIN_CORE_TOOLS["browser"],
            source_path="builtin",
            builtin=True,
        ),
        "coder": RoleSpec(
            name="coder",
            title="Coder",
            description="Built-in workspace coder agent.",
            prompt="Вноси точечные правки в файлы рабочей папки и проверяй результат.",
            license="MIT",
            read_only=False,
            can_ask_user=False,
            can_spawn=False,
            spawnable=True,
            output="summary",
            max_turns=None,
            model=None,
            tags=("builtin", "coder"),
            tools=BUILTIN_CORE_TOOLS["coder"],
            source_path="builtin",
            builtin=True,
        ),
        "lead": RoleSpec(
            name="lead",
            title="Lead Orchestrator",
            description="Built-in root orchestrator.",
            prompt="Координируй выполнение задачи, делегируй проверки при необходимости и доводи результат до finish.",
            license="MIT",
            read_only=False,
            can_ask_user=False,
            can_spawn=True,
            spawnable=False,
            output="summary",
            max_turns=None,
            model=None,
            tags=("builtin", "lead"),
            tools=BUILTIN_CORE_TOOLS["lead"],
            source_path="builtin",
            builtin=True,
        ),
        "finder": RoleSpec(
            name="finder",
            title="Code Finder",
            description="Built-in fast read-only search and symbol-locator agent.",
            prompt="Быстро находи файлы, символы и определения в проекте с помощью code_search/search_files/read и возвращай точные пути и строки.",
            license="MIT",
            read_only=True,
            can_ask_user=False,
            can_spawn=False,
            spawnable=True,
            output="summary",
            max_turns=None,
            model=None,
            tags=("builtin", "read-only", "finder"),
            tools=READ_ONLY_TOOLS | frozenset({"code_search", "skill_view"}) | ALWAYS,
            source_path="builtin",
            builtin=True,
        ),
    }


class SubagentRegistry:
    """Validated local catalog of subagent roles (`roles/local/*.md` + built-in core roles)."""

    def __init__(self, roles: dict[str, RoleSpec], *, roles_dir: Path | None = None) -> None:
        self._roles: dict[str, RoleSpec] = dict(roles)
        self.roles_dir = roles_dir

    @classmethod
    def load(
        cls,
        roles_dir: Path | None = None,
        *,
        include_builtins: bool = True,
        extra_dirs: tuple[Path, ...] = (),
    ) -> SubagentRegistry:
        roles: dict[str, RoleSpec] = _builtin_specs() if include_builtins else {}
        explicit = roles_dir is not None
        target = Path(roles_dir) if roles_dir is not None else DEFAULT_LOCAL_ROLES_DIR
        if explicit and not target.is_dir():
            raise RoleValidationError(f"local roles directory not found: {target}")

        dirs_to_load: list[Path] = []
        if target.is_dir():
            dirs_to_load.append(target)
        for d in extra_dirs:
            if d.is_dir():
                dirs_to_load.append(d)

        errors: list[str] = []
        custom_dirs = set(extra_dirs)
        for rdir in dirs_to_load:
            custom = rdir in custom_dirs
            try:
                entries = sorted(rdir.glob("*.md"))
            except OSError:
                if not custom:
                    raise
                errors.append("workspace roles directory unreadable")
                continue
            for md_path in entries:
                try:
                    raw, _, _ = safe_open_read_bytes(rdir, md_path.name, max_bytes=MAX_ROLE_BYTES)
                    text = raw.decode("utf-8")
                    if custom:
                        spec = replace(validate_custom_role_markdown(text, expected_name=md_path.stem),
                                       source_path=str(md_path))
                    else:
                        spec = _role_from_meta(*parse_role_markdown(text, source_path=str(md_path)),
                                               source_path=str(md_path))
                        if spec.name == "lead" and include_builtins:
                            spec = replace(spec, tools=spec.tools | BUILTIN_CORE_TOOLS["lead"], builtin=True)
                except (ValueError, OSError, ToolError) as exc:
                    if not custom:
                        raise RoleValidationError(f"invalid local role: {md_path.name}") from exc
                    errors.append(f"invalid role: {redact(md_path.name)}")
                    continue
                roles[spec.name] = spec

        # A wheel without optional catalog data must still provide the sealed read-only roles
        # required by the review/arbiter flow.
        if include_builtins:
            for name in ("reviewer", "arbiter"):
                roles.setdefault(name, RoleSpec(
                    name, name.title(), "Built-in read-only review role.", "Review evidence without editing.",
                    "MIT", True, False, False, name != "arbiter", "findings", None, None,
                    ("builtin", "read-only"), READ_ONLY_TOOLS | ALWAYS, builtin=True,
                ))
        result = cls(roles, roles_dir=target if target.is_dir() else None)
        result.errors = tuple(errors)
        return result

    @staticmethod
    def server_roles() -> tuple[str, ...]:
        """Allowlisted roles permitted on remote worker/server endpoints."""
        return _SERVER_ROLES

    def has(self, name: str) -> bool:
        return name in self._roles

    def get(self, name: str) -> RoleSpec:
        spec = self._roles.get(name)
        if spec is None:
            raise RoleNotFoundError(
                f"неизвестная роль {name!r}; доступные локальные роли: {', '.join(sorted(self._roles))}"
            )
        return spec

    def list_all(self) -> list[RoleSpec]:
        return [self._roles[k] for k in sorted(self._roles)]

    def list_spawnable(self) -> list[RoleSpec]:
        return [self._roles[k] for k in sorted(self._roles) if self._roles[k].spawnable]

    def legacy_roles_map(self) -> dict[str, frozenset[str]]:
        return {name: spec.tools for name, spec in self._roles.items()}

    def allowed_tools(self, name: str, parent_allowed: frozenset[str] | None = None, *, is_root: bool = False) -> frozenset[str]:
        spec = self.get(name)
        allowed = set(spec.tools)
        if spec.read_only:
            allowed &= (READ_ONLY_TOOLS | ALWAYS)
        if parent_allowed is not None:
            allowed &= set(parent_allowed)
        if not is_root:
            allowed -= {"spawn", "wait_children"}
        elif not spec.can_spawn and name != "lead":
            allowed -= {"spawn", "wait_children"}
        if is_root and spec.can_ask_user:
            allowed.add("ask_user")
        else:
            allowed.discard("ask_user")
        allowed |= set(ALWAYS)
        if spec.read_only:
            allowed.discard("write")
        # S139-02: the deny-list is applied last and can only narrow.
        allowed -= set(spec.disallowed_tools)
        return frozenset(allowed)

    def save_custom(self, data: dict[str, Any], target_dir: Path | None = None) -> RoleSpec:
        """Validate and save a custom role `.md` + manifest entry atomically."""
        rdir = Path(target_dir) if target_dir is not None else self.roles_dir
        if rdir is None:
            raise RoleValidationError("no target roles directory configured")
        name = str(data.get("name", "")).strip()
        if not VALID_ROLE_SLUG.fullmatch(name):
            raise RoleValidationError(f"invalid role slug: {name!r}")
        if name in BUILTIN_CORE_TOOLS or name == "arbiter":
            raise RoleValidationError(f"cannot overwrite a protected role {name!r}")
        title = redact(str(data.get("title") or name)).strip()
        desc = redact(str(data.get("description") or "")).strip()
        prompt = redact(str(data.get("prompt") or "")).strip()
        if not prompt:
            raise RoleValidationError("role prompt must not be empty")
        read_only = bool(data.get("read_only", True))
        can_ask_user = bool(data.get("can_ask_user", False))
        can_spawn = bool(data.get("can_spawn", False))
        spawnable = bool(data.get("spawnable", not can_spawn))
        output = str(data.get("output", "findings" if read_only else "summary"))
        max_turns = data.get("max_turns")
        model = data.get("model")
        tags = list(data.get("tags") or [])
        raw_denied = data.get("disallowed_tools") or []
        if not isinstance(raw_denied, list):
            raise RoleValidationError("disallowed_tools must be a list")
        disallowed_tools = list(raw_denied)
        raw_inject = data.get("inject_agents_md", False)
        if not isinstance(raw_inject, bool):
            raise RoleValidationError("inject_agents_md must be boolean")
        inject_agents_md = raw_inject
        meta = {
            "name": name,
            "title": title,
            "description": desc,
            "license": "MIT",
            "read_only": read_only,
            "can_ask_user": can_ask_user,
            "can_spawn": can_spawn,
            "spawnable": spawnable,
            "output": output,
            "max_turns": max_turns,
            "model": model,
            "tags": tags,
            "disallowed_tools": disallowed_tools,
            "inject_agents_md": inject_agents_md,
        }
        spec = _role_from_meta(meta, prompt, source_path=str(rdir / f"{name}.md"))
        lines = ["---"]
        lines.append(f"name: {spec.name}")
        lines.append(f"title: {json.dumps(spec.title, ensure_ascii=False)}")
        lines.append(f"description: {json.dumps(spec.description, ensure_ascii=False)}")
        lines.append("license: MIT")
        lines.append(f"read_only: {'true' if spec.read_only else 'false'}")
        lines.append(f"can_ask_user: {'true' if spec.can_ask_user else 'false'}")
        lines.append(f"can_spawn: {'true' if spec.can_spawn else 'false'}")
        lines.append(f"spawnable: {'true' if spec.spawnable else 'false'}")
        lines.append(f"output: {spec.output}")
        lines.append(f"max_turns: {'null' if spec.max_turns is None else spec.max_turns}")
        lines.append(f"model: {'null' if spec.model is None else json.dumps(spec.model, ensure_ascii=False)}")
        lines.append("tags:")
        for tag in spec.tags:
            lines.append(f"  - {tag}")
        if spec.disallowed_tools:
            lines.append("disallowed_tools:")
            for tool in sorted(spec.disallowed_tools):
                lines.append(f"  - {tool}")
        if spec.inject_agents_md:
            lines.append("inject_agents_md: true")
        lines.append("---")
        lines.append(spec.prompt)
        lines.append("")

        rdir.mkdir(parents=True, exist_ok=True)
        out_path = rdir / f"{spec.name}.md"
        atomic_write_text(out_path, "\n".join(lines), mode=0o600, create_parents=True)
        self._roles[spec.name] = spec

        manifest_path = rdir / "manifest.json"
        entries = []
        if manifest_path.is_file():
            try:
                existing = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(existing, dict) and isinstance(existing.get("roles"), list):
                    entries = [e for e in existing["roles"] if isinstance(e, dict) and e.get("name") != spec.name]
            except (OSError, ValueError):
                entries = []
        entries.append({
            "name": spec.name,
            "file": f"{spec.name}.md",
            "read_only": spec.read_only,
            "can_ask_user": spec.can_ask_user,
            "can_spawn": spec.can_spawn,
            "spawnable": spec.spawnable,
            "output": spec.output,
        })
        entries.sort(key=lambda e: str(e.get("name", "")))
        manifest = {
            "version": 1,
            "license": "MIT",
            "provenance": "clean-room sqwidix v0.0.2 local role catalog",
            "roles": entries,
        }
        atomic_write_text(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", mode=0o600)
        return spec


def default_registry(workspace: Path | None = None) -> SubagentRegistry:
    if workspace is None:
        return SubagentRegistry.load()
    root = Path(workspace).resolve() / ".harness"
    roles = root / "roles"
    if root.is_symlink() or roles.is_symlink():
        return SubagentRegistry.load()
    return SubagentRegistry.load(extra_dirs=(roles,))


# ---------------------------------------------------------------------------
# H08-S10-11: 3-axis worker liveness taxonomy & checked-seat-stop precondition
# ---------------------------------------------------------------------------

SESSION_LIVENESS_VALUES = frozenset({"active", "exited", "stopped", "missing", "unknown", "not_verified"})
ACTIVITY_LIVENESS_VALUES = frozenset({"running", "idle", "waiting", "quiescent", "stalled", "unknown", "not_verified"})
RESUMABILITY_VALUES = frozenset({"resumable", "non_resumable", "requires_reconciliation", "unknown", "not_verified"})
_UNVERIFIED_MARKERS = frozenset({"unknown", "not_verified"})


@dataclass(frozen=True)
class WorkerLiveness:
    """3-axis worker liveness taxonomy (`session` x `activity` x `resumability`).

    Never guesses: missing or unprobed observations remain `"not_verified"` or `"unknown"`.
    """

    session: str = "not_verified"
    activity: str = "not_verified"
    resumability: str = "not_verified"
    verified_at: float | None = None
    evidence: str = ""

    def __post_init__(self) -> None:
        if self.session not in SESSION_LIVENESS_VALUES:
            raise ValueError(f"invalid session liveness value: {self.session!r}")
        if self.activity not in ACTIVITY_LIVENESS_VALUES:
            raise ValueError(f"invalid activity liveness value: {self.activity!r}")
        if self.resumability not in RESUMABILITY_VALUES:
            raise ValueError(f"invalid resumability value: {self.resumability!r}")

    @property
    def is_verified(self) -> bool:
        return (
            self.session not in _UNVERIFIED_MARKERS
            and self.activity not in _UNVERIFIED_MARKERS
            and self.resumability not in _UNVERIFIED_MARKERS
        )

    @property
    def is_live(self) -> bool:
        return self.session == "active" and self.activity in {"running", "idle", "waiting", "stalled"}

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "session": self.session,
            "activity": self.activity,
            "resumability": self.resumability,
            "verified": self.is_verified,
        }
        if self.verified_at is not None:
            payload["verified_at"] = round(self.verified_at, 3)
        if self.evidence:
            payload["evidence"] = self.evidence
        return payload


def classify_worker_liveness(
    *,
    session_alive: bool | None = None,
    session_stopped: bool | None = None,
    session_missing: bool = False,
    executing: bool | None = None,
    waiting: bool | None = None,
    pending_children: int | None = None,
    stalled: bool = False,
    has_resume_state: bool | None = None,
    execution_unknown: bool = False,
    probe_failed: bool = False,
    verified_at: float | None = None,
    evidence: str = "",
) -> WorkerLiveness:
    """Derive honest 3-axis `WorkerLiveness` from observed signals without guessing."""
    fallback = "unknown" if probe_failed else "not_verified"

    if session_missing:
        session = "missing"
    elif session_stopped is True:
        session = "stopped"
    elif session_alive is True:
        session = "active"
    elif session_alive is False:
        session = "exited"
    else:
        session = fallback

    if executing is True:
        if stalled:
            activity = "stalled"
        elif waiting is True:
            activity = "waiting"
        else:
            activity = "running"
    elif executing is False:
        if pending_children is None:
            activity = "unknown"
        elif pending_children > 0:
            activity = "waiting"
        elif session in {"exited", "stopped", "missing"}:
            activity = "quiescent"
        else:
            activity = "idle"
    elif waiting is True:
        activity = "waiting"
    else:
        activity = fallback

    if execution_unknown:
        resumability = "requires_reconciliation"
    elif has_resume_state is True:
        resumability = "resumable"
    elif has_resume_state is False:
        resumability = "non_resumable"
    else:
        resumability = fallback

    return WorkerLiveness(
        session=session,
        activity=activity,
        resumability=resumability,
        verified_at=verified_at,
        evidence=evidence,
    )


@dataclass(frozen=True)
class WorkerSeat:
    """Observed worker identity, seat binding, and 3-axis liveness snapshot."""

    worker_id: str
    seat_id: str
    run_epoch: int = 1
    session_id: str = ""
    liveness: WorkerLiveness = field(default_factory=WorkerLiveness)


@dataclass(frozen=True)
class SeatStopPrecondition:
    """Preconditions verified before a forced stop (`checked-seat-stop`)."""

    worker_id: str
    seat_id: str
    expected_run_epoch: int | None = None
    expected_session_id: str | None = None
    require_live: bool = True
    allow_unverified: bool = False


@dataclass(frozen=True)
class SeatStopResult:
    """Outcome of a precondition-checked forced stop request."""

    ok: bool
    stopped: bool
    reason: str
    worker_id: str = ""
    seat_id: str = ""
    liveness: WorkerLiveness | None = None
    action: str = "checked-seat-stop"

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "ok": self.ok,
            "stopped": self.stopped,
            "reason": self.reason,
            "worker_id": self.worker_id,
            "seat_id": self.seat_id,
            "liveness": self.liveness.as_dict() if self.liveness is not None else None,
        }


def checked_seat_stop(
    current: WorkerSeat | None,
    precondition: SeatStopPrecondition,
    stop_fn: Callable[[WorkerSeat], bool | None],
) -> SeatStopResult:
    """Verify worker identity, seat, epoch/session, and liveness before calling `stop_fn`.

    Refuses stale, mismatched, already-stopped, or unverified forced-stop requests cleanly
    without invoking `stop_fn`.
    """
    if current is None:
        return SeatStopResult(
            ok=False,
            stopped=False,
            reason="seat_missing",
            worker_id=precondition.worker_id,
            seat_id=precondition.seat_id,
        )
    if current.seat_id != precondition.seat_id:
        return SeatStopResult(
            ok=False,
            stopped=False,
            reason="seat_id_mismatch",
            worker_id=current.worker_id,
            seat_id=current.seat_id,
            liveness=current.liveness,
        )
    if current.worker_id != precondition.worker_id:
        return SeatStopResult(
            ok=False,
            stopped=False,
            reason="worker_id_mismatch",
            worker_id=current.worker_id,
            seat_id=current.seat_id,
            liveness=current.liveness,
        )
    if precondition.expected_run_epoch is not None and current.run_epoch != precondition.expected_run_epoch:
        return SeatStopResult(
            ok=False,
            stopped=False,
            reason="stale_run_epoch",
            worker_id=current.worker_id,
            seat_id=current.seat_id,
            liveness=current.liveness,
        )
    if precondition.expected_session_id is not None and current.session_id != precondition.expected_session_id:
        return SeatStopResult(
            ok=False,
            stopped=False,
            reason="session_id_mismatch",
            worker_id=current.worker_id,
            seat_id=current.seat_id,
            liveness=current.liveness,
        )
    if current.liveness.session in {"exited", "stopped", "missing"}:
        return SeatStopResult(
            ok=False,
            stopped=False,
            reason="already_stopped",
            worker_id=current.worker_id,
            seat_id=current.seat_id,
            liveness=current.liveness,
        )
    if precondition.require_live:
        if current.liveness.session in _UNVERIFIED_MARKERS and not precondition.allow_unverified:
            return SeatStopResult(
                ok=False,
                stopped=False,
                reason="liveness_unverified",
                worker_id=current.worker_id,
                seat_id=current.seat_id,
                liveness=current.liveness,
            )
        if current.liveness.session != "active" and not (
            precondition.allow_unverified and current.liveness.session in _UNVERIFIED_MARKERS
        ):
            return SeatStopResult(
                ok=False,
                stopped=False,
                reason="not_live",
                worker_id=current.worker_id,
                seat_id=current.seat_id,
                liveness=current.liveness,
            )

    try:
        outcome = stop_fn(current)
    except Exception as exc:  # noqa: BLE001 — stop failure reported as structured refusal
        return SeatStopResult(
            ok=False,
            stopped=False,
            reason=f"stop_failed:{type(exc).__name__}",
            worker_id=current.worker_id,
            seat_id=current.seat_id,
            liveness=current.liveness,
        )
    if outcome is False:
        return SeatStopResult(
            ok=False,
            stopped=False,
            reason="stop_refused",
            worker_id=current.worker_id,
            seat_id=current.seat_id,
            liveness=current.liveness,
        )
    updated_liveness = replace(current.liveness, session="stopped")
    return SeatStopResult(
        ok=True,
        stopped=True,
        reason="stopped",
        worker_id=current.worker_id,
        seat_id=current.seat_id,
        liveness=updated_liveness,
    )
