"""S136-02/S136-10: общие AST-помощники тестов границ ядра и продуктовых плоскостей."""

from __future__ import annotations

import ast
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
HARNESS_ROOT = TESTS_DIR.parent / "src" / "harness"

# S136-02: продуктовые плоскости. Список fail-closed: тест падает, если в пакете
# появился модуль, не отнесённый ни к ядру, ни к продукту, — решение принимается явно.
PRODUCT_PREFIXES = ("server_", "desktop", "skills", "nextgen_")
PRODUCT_MODULES = frozenset({
    # CLI и его спутники
    "cli", "cli_parser", "cli_plugins", "cli_extras", "cycle_cli", "review_cli", "config_dump", "diagnostics", "_cycle_entry", "cycle_export",
    "cli_presets", "cli_subagents",
    # клиенты сервера/владельца и синхронизация
    "client_session", "owner_client", "parity_client", "sync_transport", "upload_client", "worker_adapter",
    "offline_worker", "persistent_worker", "self_install", "self_install_worker",
    # локальные/продуктовые сценарии
    "local_mode", "project", "project_intake", "plan_ingest", "intake", "ideas", "surfaces", "swarm_monitor", "swarm_runtime", "swarm_helpers", "runtime_context",
    "self_dev", "self_review", "execution_policy", "execution_base", "review", "reviewer", "review_pipeline",
    # пакеты-плоскости
    "tui", "distributed", "sidecar",
})
FORBIDDEN_CORE_PREFIXES = ("harness.server_", ".server_", "harness.sidecar", ".sidecar",
                           "harness.distributed", ".distributed", "harness.tui", ".tui",
                           "harness.desktop", ".desktop", "harness.skills", ".skills")


def all_module_names() -> set[str]:
    """Все модули пакета: top-level *.py (кроме dunder) и каталоги-пакеты."""
    names = {path.stem for path in HARNESS_ROOT.glob("*.py") if not path.stem.startswith("__")}
    names |= {path.name for path in HARNESS_ROOT.iterdir()
              if path.is_dir() and not path.name.startswith("__") and (path / "__init__.py").exists()}
    return names


def is_product(name: str) -> bool:
    return name in PRODUCT_MODULES or name.startswith(PRODUCT_PREFIXES)


def core_module_names() -> set[str]:
    return {name for name in all_module_names() if not is_product(name)}


def module_path(name: str) -> Path:
    return HARNESS_ROOT / f"{name}.py"


def module_level_imports(path: Path) -> list[tuple[str, int]]:
    """Импорты уровня модуля: тела функций/классов и `if TYPE_CHECKING` пропускаются."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[tuple[str, int]] = []

    def walk(statements: list[ast.stmt]) -> None:
        for node in statements:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(node, ast.If):
                if "TYPE_CHECKING" in ast.unparse(node.test):
                    continue
                walk(node.body)
                walk(node.orelse)
                continue
            if isinstance(node, ast.Try):
                walk(node.body)
                walk(node.orelse)
                walk(node.handlers)
                walk(node.finalbody)
                continue
            if isinstance(node, ast.Import):
                found.extend((alias.name, node.lineno) for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                prefix = "." * node.level
                found.append((prefix + base, node.lineno))

    walk(tree.body)
    return found


def internal_target(module_string: str) -> str | None:
    """Top-level имя модуля harness, если импорт внутренний (`harness.foo` или `.foo`)."""
    if module_string.startswith("harness."):
        return module_string.split(".")[1]
    if module_string.startswith(".") and not module_string.startswith(".."):
        tail = module_string.lstrip(".")
        return tail.split(".")[0] if tail else None
    return None


def harness_import_closure(roots: set[str]) -> set[str]:
    """Транзитивное замыкание внутренних импортов уровня модуля от заданных модулей."""
    seen: set[str] = set()
    pending = list(roots)
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        path = module_path(name)
        if not path.exists():
            continue
        for raw, _line in module_level_imports(path):
            target = internal_target(raw)
            if target is not None and target not in seen:
                pending.append(target)
    return seen
