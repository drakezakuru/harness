#!/usr/bin/env python3
"""CI guard (W045-16): every core module is wired into a real entry point.

Builds a static import graph (``ast``, stdlib only) of ``harness/src/harness/**``
and ``harness-remote/src/harness_remote/**`` and walks it from the entry points:

* ``[project.scripts]`` and ``[project.entry-points.*]`` of ``harness/pyproject.toml``
  and ``harness-remote/pyproject.toml`` (``sqwidix.cli:main``, the
  ``sqwidix.cli_plugins`` group with ``sidecar``/``web``/``server``/…);
* the long-running services started through the CLI: ``harness.acp``,
  ``harness.cron_runner``, ``harness_remote.sidecar``, ``harness_remote.web_gateway``.

Counted as an import: ``import x``, ``from x import y`` (``y`` too when it is a
module), relative imports, imports inside functions and
``importlib.import_module("literal")`` / ``__import__("literal")``. Importing a
module imports its parent packages. ``sqwidix.*`` is an alias of ``harness.*``;
``harness.X`` falls back to ``harness_remote.X`` like the compat finder in
``harness/__init__.py``.

A module that is not reachable must be listed in ``scripts/unwired-allowlist.json``::

    {"harness.module": {"reason": "...", "since": "0.1.4.5", "wire_by": "0.1.x" | null}}

Exit 1 on an unreachable module outside the allowlist and on a stale allowlist
entry (the module is reachable now or does not exist). Exit 2 on a broken
allowlist or pyproject.
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
import tomllib
from collections import deque
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ALLOWLIST = Path("scripts/unwired-allowlist.json")
# (top-level package, source directory relative to the repository root)
PACKAGES = (("harness", Path("harness/src/harness")), ("harness_remote", Path("harness-remote/src/harness_remote")))
PYPROJECTS = (Path("harness/pyproject.toml"), Path("harness-remote/pyproject.toml"))
SERVICE_ROOTS = ("harness.acp", "harness.cron_runner", "harness_remote.sidecar", "harness_remote.web_gateway")
ALIASES = {"sqwidix": "harness"}
IMPORT_FUNCS = {"import_module", "__import__"}


class GuardError(Exception):
    """Broken input (allowlist, pyproject, syntax)."""


def discover_modules(root: Path) -> dict[str, Path]:
    modules: dict[str, Path] = {}
    for top, rel in PACKAGES:
        base = root / rel
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            parts = list(path.relative_to(base).with_suffix("").parts)
            if "__pycache__" in parts:
                continue
            if parts[-1] == "__init__":
                parts = parts[:-1]
            modules[".".join([top, *parts])] = path
    return modules


def entry_points(root: Path) -> list[str]:
    roots: list[str] = []
    for rel in PYPROJECTS:
        path = root / rel
        if not path.is_file():
            continue
        try:
            project = tomllib.loads(path.read_text(encoding="utf-8")).get("project", {})
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise GuardError(f"{rel}: {exc}") from exc
        groups = [project.get("scripts", {}), project.get("gui-scripts", {})]
        groups.extend(project.get("entry-points", {}).values())
        for group in groups:
            for target in group.values():
                roots.append(str(target).split(":", 1)[0].strip())
    return roots


class Resolver:
    def __init__(self, modules: dict[str, Path]) -> None:
        self.modules = modules

    def canonical(self, name: str) -> str | None:
        top, _, rest = name.partition(".")
        top = ALIASES.get(top, top)
        name = f"{top}.{rest}" if rest else top
        if name in self.modules:
            return name
        if top == "harness" and rest:
            remote = f"harness_remote.{rest}"
            if remote in self.modules:
                return remote
        return None

    def with_parents(self, name: str) -> set[str]:
        found: set[str] = set()
        parts = name.split(".")
        for size in range(1, len(parts) + 1):
            canonical = self.canonical(".".join(parts[:size]))
            if canonical:
                found.add(canonical)
                # A package resolved through the remote fallback imports its own parents too.
                top = canonical.split(".")
                for inner in range(1, len(top)):
                    parent = ".".join(top[:inner])
                    if parent in self.modules:
                        found.add(parent)
        return found


def _package_of(module: str, path: Path) -> str:
    return module if path.name == "__init__.py" else module.rpartition(".")[0]


def _resolve_relative(package: str, level: int, name: str | None) -> str | None:
    parts = package.split(".") if package else []
    if level > 1:
        if level - 1 > len(parts):
            return None
        parts = parts[: len(parts) - (level - 1)]
    if name:
        parts.extend(name.split("."))
    return ".".join(parts) or None


def imports_of(module: str, path: Path, resolver: Resolver) -> set[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError, UnicodeError) as exc:
        raise GuardError(f"{path}: cannot parse ({exc})") from exc
    package = _package_of(module, path)
    targets: set[str] = set()

    def add(name: str | None) -> None:
        if name:
            targets.update(resolver.with_parents(name))

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base = _resolve_relative(package, node.level, node.module) if node.level else node.module
            if base is None:
                continue
            add(base)
            for alias in node.names:
                if alias.name != "*":
                    candidate = f"{base}.{alias.name}"
                    if resolver.canonical(candidate):
                        add(candidate)
        elif isinstance(node, ast.Call):
            func = node.func
            fname = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
            if fname not in IMPORT_FUNCS or not node.args:
                continue
            first = node.args[0]
            if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
                continue
            target = first.value
            if target.startswith("."):
                level = len(target) - len(target.lstrip("."))
                add(_resolve_relative(package, level, target.lstrip(".") or None))
            else:
                add(target)
    targets.discard(module)
    return targets


def reachable(modules: dict[str, Path], roots: list[str]) -> tuple[set[str], list[str]]:
    resolver = Resolver(modules)
    seen: set[str] = set()
    missing_roots: list[str] = []
    todo: deque[str] = deque()
    for root in roots:
        found = resolver.with_parents(root)
        if resolver.canonical(root) is None:
            missing_roots.append(root)
        todo.extend(found)
    while todo:
        current = todo.popleft()
        if current in seen:
            continue
        seen.add(current)
        todo.extend(imports_of(current, modules[current], resolver) - seen)
    return seen, missing_roots


def load_allowlist(path: Path) -> dict[str, dict]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GuardError(f"{path}: {exc}") from exc
    if not isinstance(data, dict):
        raise GuardError(f"{path}: must be a JSON object {{module: entry}}")
    for name, entry in data.items():
        if not isinstance(entry, dict) or set(entry) != {"reason", "since", "wire_by"}:
            raise GuardError(f"{path}: {name}: entry needs exactly reason, since, wire_by")
        if not isinstance(entry["reason"], str) or not entry["reason"].strip():
            raise GuardError(f"{path}: {name}: empty reason")
        if not isinstance(entry["since"], str) or not entry["since"]:
            raise GuardError(f"{path}: {name}: since must be a version string")
        if entry["wire_by"] is not None and not isinstance(entry["wire_by"], str):
            raise GuardError(f"{path}: {name}: wire_by must be a version string or null")
    return data


def check(root: Path, allowlist_path: Path) -> tuple[list[str], dict]:
    modules = discover_modules(root)
    if not modules:
        raise GuardError(f"{root}: no modules under {', '.join(str(rel) for _, rel in PACKAGES)}")
    roots = [*entry_points(root), *SERVICE_ROOTS]
    seen, missing_roots = reachable(modules, roots)
    allow = load_allowlist(allowlist_path)
    unreached = sorted(set(modules) - seen)
    errors = [f"entry point not found: {name}" for name in missing_roots]
    errors += [f"unwired module: {name} ({modules[name].relative_to(root)}) — wire it into an entry point "
               f"or add it to {ALLOWLIST} with a reason" for name in unreached if name not in allow]
    for name in sorted(allow):
        if name not in modules:
            errors.append(f"stale allowlist entry: {name} — module does not exist")
        elif name in seen:
            errors.append(f"stale allowlist entry: {name} — module is reachable now, remove the entry")
    stats = {"modules": len(modules), "reachable": len(seen), "allowlisted": len(allow),
             "unreached": unreached, "roots": roots}
    return errors, stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fail on core modules not reachable from an entry point.")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="repository root")
    parser.add_argument("--allowlist", type=Path, help=f"default: <root>/{ALLOWLIST}")
    parser.add_argument("--list-unreached", action="store_true", help="print every unreachable module and exit 0")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        errors, stats = check(root, args.allowlist or root / ALLOWLIST)
    except GuardError as exc:
        print(f"unwired-guard: ERROR {exc}", file=sys.stderr)
        return 2
    if args.list_unreached:
        print("\n".join(stats["unreached"]))
        return 0
    for error in errors:
        print(f"FAIL: {error}", file=sys.stderr)
    status = "FAIL" if errors else "OK"
    print(f"unwired-guard: {status}: {stats['modules']} modules, {stats['reachable']} reachable from "
          f"{len(stats['roots'])} entry points, {stats['allowlisted']} allowlisted, {len(errors)} errors.")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
