from dontdo.guards.append_only import install_sql
from swarmdeck.db import ddl
from swarmdeck.db.roles import RETENTION, RUNTIME


class _Op:
    def __init__(self) -> None:
        self.statements: list[str] = []

    def execute(self, sql: str) -> None:
        self.statements.append(sql)


def test_create_monotonic_function_executes_a_single_statement_defining_swarmdeck_monotonic() -> None:
    op = _Op()
    ddl.create_monotonic_function(op)
    assert len(op.statements) == 1
    assert "swarmdeck_monotonic" in op.statements[0]


def test_monotonic_creates_a_trigger_passing_the_columns_as_arguments() -> None:
    op = _Op()
    ddl.monotonic(op, "t", "a", "b")
    assert op.statements == [
        "CREATE TRIGGER t_monotonic BEFORE UPDATE ON t "
        "FOR EACH ROW EXECUTE FUNCTION swarmdeck_monotonic('a', 'b')"
    ]


def test_grant_runtime_grants_the_listed_privileges_to_the_runtime_role() -> None:
    op = _Op()
    ddl.grant_runtime(op, "t", "SELECT", "INSERT")
    assert op.statements == [f"GRANT SELECT, INSERT ON t TO {RUNTIME}"]


def test_grant_retention_grants_the_listed_privileges_to_the_retention_role() -> None:
    op = _Op()
    ddl.grant_retention(op, "t", "SELECT", "INSERT")
    assert op.statements == [f"GRANT SELECT, INSERT ON t TO {RETENTION}"]


def test_append_only_executes_exactly_the_guard_statements_in_order() -> None:
    op = _Op()
    ddl.append_only(op, "audit_log")
    assert op.statements == install_sql("audit_log")
