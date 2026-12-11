"""S136-02/S136-10: ядро не импортирует продуктовые плоскости; distributed — optional."""

from __future__ import annotations

import ast
from pathlib import Path

from _m_imports import (
    FORBIDDEN_CORE_PREFIXES,
    HARNESS_ROOT,
    all_module_names,
    core_module_names,
    harness_import_closure,
    internal_target,
    is_product,
    module_level_imports,
)


def _core_violations() -> list[str]:
    violations: list[str] = []
    for name in sorted(core_module_names()):
        path = HARNESS_ROOT / f"{name}.py"
        if not path.exists():
            continue
        for raw, line in module_level_imports(path):
            if any(raw.startswith(prefix) for prefix in FORBIDDEN_CORE_PREFIXES):
                violations.append(f"{name}.py:{line}: {raw}")
                continue
            target = internal_target(raw)
            if target is not None and is_product(target):
                violations.append(f"{name}.py:{line}: {raw}")
    return violations


def test_every_module_is_classified_core_or_product():
    """Fail-closed: новый модуль обязан быть явно отнесён к ядру или продукту."""
    names = all_module_names()
    core, products = core_module_names(), {name for name in names if is_product(name)}
    assert core | products == names
    assert core & products == set()
    assert core, "ядро не может быть пустым"


def test_core_modules_do_not_import_product_planes():
    """S136-02: ни один модуль ядра не импортирует server_*/sidecar/distributed/tui/desktop/skills."""
    violations = _core_violations()
    assert violations == [], "ядро импортирует продуктовые плоскости:\n" + "\n".join(violations)


def test_loop_has_no_server_children_import_and_uses_injection():
    source = (HARNESS_ROOT / "loop.py").read_text(encoding="utf-8")
    imports = {raw for raw, _ in module_level_imports(HARNESS_ROOT / "loop.py")}
    assert not any("server_children" in raw for raw in imports)
    assert "ServerChildren" not in source
    assert "children_factory" in source
    assert "from harness.child_transport import ChildTransport, WaitSuspended" in source


def test_child_transport_is_core_and_server_children_reexports_it():
    """S136-02: транспортный контракт живёт в ядре, продукт реэкспортирует те же объекты."""
    from harness import child_transport, server_children

    assert server_children.ChildTransport is child_transport.ChildTransport
    assert server_children.WaitSuspended is child_transport.WaitSuspended
    assert server_children.SpawnReceipt is child_transport.SpawnReceipt
    assert server_children.ChildOutcome is child_transport.ChildOutcome
    assert server_children.WaitResult is child_transport.WaitResult
    assert server_children.consumption_id is child_transport.consumption_id
    imports = module_level_imports(HARNESS_ROOT / "child_transport.py")
    assert [raw for raw, _ in imports if internal_target(raw) is not None] == []  # только stdlib


def test_minimal_profile_closure_excludes_distributed_and_other_planes():
    """S136-10: минимальный профиль не импортирует distributed (и прочие плоскости) даже транзитивно."""
    closure = harness_import_closure({"minimal"})
    assert "distributed" not in closure
    assert {name for name in closure if is_product(name)} == set()


def test_distributed_is_documented_as_optional_plane():
    """S136-10: optional-плоскость помечена в docstring/README/доке, а не наращивается кодом."""
    init_text = (HARNESS_ROOT / "distributed" / "__init__.py").read_text(encoding="utf-8")
    assert "S136-10" in init_text
    assert "optional" in init_text.lower() or "опциональ" in init_text.lower()
    readme = HARNESS_ROOT / "distributed" / "README.md"
    assert readme.exists() and "optional" in readme.read_text(encoding="utf-8").lower()
    docs = (HARNESS_ROOT.parents[2] / "docs" / "harness" / "РАСШИРЕНИЯ.md")
    assert docs.exists()
    assert "distributed" in docs.read_text(encoding="utf-8")


def test_core_has_no_dynamic_product_imports_hidden_in_type_checking():
    """TYPE_CHECKING-импорты продуктов допустимы, но рабочий импорт — нет (проверка выше)."""
    path = HARNESS_ROOT / "tools.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    guarded = [node for node in tree.body if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test)]
    assert guarded, "в tools.py ожидается блок TYPE_CHECKING"
    targets = {internal_target(raw) for node in guarded for raw, _ in _imports_in(node)}
    assert "skills_progressive" in targets  # только типы, без runtime-импорта
    assert "skills_progressive" not in {internal_target(raw) for raw, _ in module_level_imports(path)}


def _imports_in(node: ast.AST) -> list[tuple[str, int]]:
    found: list[tuple[str, int]] = []
    for child in ast.walk(node):
        if isinstance(child, ast.Import):
            found.extend((alias.name, child.lineno) for alias in child.names)
        elif isinstance(child, ast.ImportFrom):
            found.append(("." * child.level + (child.module or ""), child.lineno))
    return found
