# SPDX-License-Identifier: MIT
"""S133-14: check the *minimal* CLI wheel as data. Never install or import it."""

import ast
import configparser
import re
import sys
from email.parser import BytesHeaderParser
from zipfile import BadZipFile, ZipFile


COMMANDS = frozenset("run chat sessions surfaces doctor init status cancel plan".split())
ENTRY_POINTS = dict.fromkeys(("sqwidix", "harness"), "sqwidix.cli:main")
EXTRA_ONLY = re.compile(
    r"^(?:sync|server|desktop|remote|self_install|parity|execution_policy|"
    r"sidecar|handoff|owner_client|swarmdeck|dontdo|paramiko|asyncssh|rsync|ssh)(?:_|$)"
)


def _modules(source):
    """Inspect all module/class branches without evaluating guards or deferred bodies."""
    pending = [ast.parse(source)]
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        pending.extend(ast.iter_child_nodes(node))
        if isinstance(node, ast.Import):
            yield from (item.name for item in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                yield node.module
            if node.module in {None, "harness", "sqwidix"}:
                yield from (item.name for item in node.names)


def _commands(source):
    """Inspect literal root registrations, not options or nested subcommands."""
    commands = []
    for call in ast.walk(ast.parse(source)):
        if not isinstance(call, ast.Call):
            continue
        func = call.func
        if not (isinstance(func, ast.Attribute) and func.attr == "add_parser"
                and isinstance(func.value, ast.Name) and func.value.id == "sub"):
            continue
        if not call.args or any(kw.arg in {None, "aliases"} for kw in call.keywords):
            commands.append(None)
        else:
            name = call.args[0]
            commands.append(name.value if isinstance(name, ast.Constant)
                            and isinstance(name.value, str) else None)
    return commands


def _extra_only(name):
    return any(EXTRA_ONLY.match(component) for component in name.split("."))


def inspect_surface(cli, parser):
    """Return stable diagnostics without formatting source text or import arguments."""
    failures = set()
    commands = _commands(parser)
    if None in commands:
        failures.add("unresolved command registration")
    if len(commands) != len(set(commands)):
        failures.add("duplicate command")
    if COMMANDS.difference(commands):
        failures.add("missing core command")
    if set(commands).difference(COMMANDS, {None}):
        failures.add("non-core command")
    if any(_extra_only(name) for source in (cli, parser) for name in _modules(source)):
        failures.add("extra-only direct import")
    return sorted(failures)


def _check_metadata(metadata, entry_points):
    failures = set()
    headers = BytesHeaderParser().parsebytes(metadata)
    if headers.defects or headers.get_all("Name") != ["sqwidix"] or not headers["Version"]:
        failures.add("invalid project metadata")
    extras = set(headers.get_all("Provides-Extra", []))
    for dep in headers.get_all("Requires-Dist", []):
        # The minimal profile has zero base dependencies. Only simple, declared
        # extra markers are supported; never evaluate arbitrary marker strings.
        marker = dep.partition(";")[2].strip()
        match = re.fullmatch(r"""extra\s*==\s*(['"])([a-z0-9-]+)\1""", marker)
        if not dep.partition(";")[0].strip() or not match or match[2] not in extras:
            failures.add("base or unresolved dependency")

    cfg = configparser.ConfigParser(interpolation=None)
    cfg.optionxform = str
    cfg.read_string(entry_points.decode("utf-8"))
    if (cfg.defaults() or cfg.sections() != ["console_scripts"]
            or dict(cfg["console_scripts"]) != ENTRY_POINTS):
        failures.add("unexpected entry points")
    return failures


def inspect_wheel(file):
    """Read names and four small members from a local candidate; do not extract it.

    Returns [] for a matching static surface. Invalid ZIP, metadata or Python
    syntax raises; callers must not treat parse errors as a passing result.
    """
    with ZipFile(file) as archive:
        paths = archive.namelist()
        names = set(paths)
        if len(names) != len(paths):
            return ["duplicate wheel member"]
        info = [p for p in paths if re.fullmatch(r"sqwidix-[^/]+\.dist-info/METADATA", p)]
        if len(info) != 1:
            return ["missing or ambiguous distribution metadata"]
        prefix = info[0].rsplit("/", 1)[0]
        required = {prefix + "/entry_points.txt", "harness/cli.py", "harness/cli_parser.py",
                    "sqwidix/__init__.py", "harness/__init__.py"}
        if not required <= names:
            return ["incomplete wheel"]

        def read(name):
            if archive.getinfo(name).file_size > 2 * 1024 * 1024:
                raise ValueError("oversized inspection input")
            return archive.read(name)

        failures = _check_metadata(read(info[0]), read(prefix + "/entry_points.txt"))
        failures.update(inspect_surface(read("harness/cli.py"), read("harness/cli_parser.py")))
        # Also check modules relocated through a wheel's .data/{purelib,platlib}.
        for path in paths:
            if path.endswith((".py", ".pyc", ".pyd", ".so")) and _extra_only(path.replace("/", ".")):
                failures.add("extra-only module in wheel")
        return sorted(failures)


def main(paths):
    if len(paths) != 1:
        print("Usage: minimal_cli_wheel.py <local-core.whl>", file=sys.stderr)
        return 2
    try:
        issues = inspect_wheel(paths[0])
    except (OSError, ValueError, RuntimeError, SyntaxError, BadZipFile, configparser.Error):
        print("Could not inspect wheel; no result.", file=sys.stderr)
        return 2
    if issues:
        print("\n".join(issues), file=sys.stderr)
        return 1
    print("Minimal CLI static surface matched (not a runtime test).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
