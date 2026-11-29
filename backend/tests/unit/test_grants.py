"""Сборка деклараций прав: подмодули подхватываются, DELETE выводится из них."""

from swarmdeck.db import grants
from swarmdeck.db.roles import RETENTION, RUNTIME


def test_runtime_declarations_are_discovered_and_delete_is_derived():
    declared = grants.tables(RUNTIME)
    assert declared, "подмодули деклараций не подхватились"
    assert "DELETE" in declared["translation_terms"]
    assert "translation_terms" in grants.delete_allowed(RUNTIME)
    assert "tasks" not in grants.delete_allowed(RUNTIME)


def test_retention_declarations_are_discovered():
    assert "DELETE" in grants.tables(RETENTION)["findings"]


def test_unknown_role_has_no_declarations():
    assert grants.for_role("nobody") == grants.RoleGrants()