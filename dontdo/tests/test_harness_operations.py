import pytest

from dontdo.guards import harness_operations as guard
from dontdo.guards.base import GuardViolation

TREE = "a" * 64


def fingerprint(**override):
    value = {"dev": 1, "ino": 7, "files": 2, "bytes": 10, "tree": TREE}
    value.update(override)
    return value


def item(kind="staging", ref="stg-" + "1" * 32, path=None, **override):
    base = {"staging": "staging", "frozen": "frozen", "revision": "published", "retired_revision": "published"}.get(kind, "staging")
    value = {"kind": kind, "ref": ref, "path": path or f"{base}/{ref}", "fingerprint": fingerprint()}
    value.update(override)
    return value


@pytest.mark.parametrize("preset", sorted(guard.PRESETS))
def test_known_presets_are_accepted(preset):
    assert guard.check_preset_name(preset) == preset


@pytest.mark.parametrize("preset", ["rm", "PYTEST", "", None, 5, "pytest;ls", "git-log"])
def test_unknown_preset_names_are_rejected(preset):
    with pytest.raises(GuardViolation):
        guard.check_preset_name(preset)


@pytest.mark.parametrize("argv", [
    ["/usr/bin/python3", "-m", "pytest", "-q"], ["python", "-m", "mypy", "."], ["npm", "run", "--silent", "build"],
    ["git", "status", "--porcelain=v1"], ["python3.13", "-m", "unittest", "discover"],
])
def test_named_argv_with_allowed_executables_passes(argv):
    assert guard.check_preset_argv("pytest", argv) == argv


@pytest.mark.parametrize("argv", [
    ["bash", "-c", "pytest"], ["sh", "run.sh"], ["python", "-c", "import os"], ["python", "-m", "pip", "install", "x"],
    ["rm", "-rf", "/"], ["ssh", "host"], ["curl", "http://x"], ["env", "python"], ["node", "-e", "1"],
    [], [""], ["python", "-m", "pytest\n; rm"], ["python"] + ["a"] * guard.MAX_ARGV, ["python", "x" * 300],
    ["evil/python-runner", "-m", "pytest"],
])
def test_shells_inline_code_installs_and_unknown_binaries_are_rejected(argv):
    with pytest.raises(GuardViolation):
        guard.check_preset_argv("pytest", argv)


@pytest.mark.parametrize("value", [0, -1, guard.MAX_DEADLINE_S + 1, True, 1.5, "10", None])
def test_deadline_is_a_bounded_integer(value):
    with pytest.raises(GuardViolation):
        guard.check_deadline(value)


def test_deadline_bounds_are_inclusive():
    assert guard.check_deadline(1) == 1 and guard.check_deadline(guard.MAX_DEADLINE_S) == guard.MAX_DEADLINE_S


@pytest.mark.parametrize("path", ["staging/o/n/stg-1", "frozen/abc.g2", "published/rev-x"])
def test_cleanup_paths_inside_allowed_roots_pass(path):
    assert guard.check_cleanup_path(path) == path


@pytest.mark.parametrize("path", [
    "markers/rev-x.json", "results/o/n/r/files", "operations/o/stdout.txt", "../published/x", "/etc/passwd",
    "published", "staging", "published/../markers/x", "other/x", "published//x", "published/x\x00", None, 3,
])
def test_cleanup_never_touches_protected_roots_or_escapes_or_removes_a_root_itself(path):
    with pytest.raises(GuardViolation):
        guard.check_cleanup_path(path)


def test_kind_must_match_its_root_and_have_a_fingerprint():
    guard.check_cleanup_item(item("revision", "rev-a"))
    guard.check_cleanup_item(item("retired_revision", "rev-a"))
    guard.check_cleanup_item(item("frozen", "x.g1"))
    with pytest.raises(GuardViolation):
        guard.check_cleanup_item(item("revision", "rev-a", path="staging/rev-a"))  # revision lives only in published
    with pytest.raises(GuardViolation):
        guard.check_cleanup_item(item("staging", path="published/x"))
    with pytest.raises(GuardViolation):
        guard.check_cleanup_item(item(kind="markers"))
    for bad in ({"fingerprint": None}, {"fingerprint": fingerprint(ino=-1)}, {"fingerprint": fingerprint(tree="zz")},
                {"fingerprint": {"dev": 1}}, {"ref": "a/b"}, {"ref": ""}):
        with pytest.raises(GuardViolation):
            guard.check_cleanup_item(item(**bad))


def test_candidate_sets_reject_duplicates_nesting_and_oversize():
    guard.check_cleanup_candidates([item("staging", "stg-a"), item("revision", "rev-a")])
    with pytest.raises(GuardViolation):
        guard.check_cleanup_candidates([item("staging", "stg-a"), item("staging", "stg-a")])
    parent = item("staging", "stg-a", path="staging/o")
    child = item("staging", "stg-a", path="staging/o/n")
    with pytest.raises(GuardViolation):
        guard.check_cleanup_candidates([parent, child])
    with pytest.raises(GuardViolation) as caught:
        guard.check_cleanup_candidates([item("staging", f"stg-{i}") for i in range(3)], max_items=2)
    assert caught.value.code == "payload_too_large"


def test_a_revision_used_by_unfinished_work_cannot_be_a_candidate():
    guard.check_keep_preserved(["rev-b"], [item("revision", "rev-a")])
    with pytest.raises(GuardViolation) as caught:
        guard.check_keep_preserved(["rev-a"], [item("revision", "rev-a")])
    assert caught.value.code == "state_conflict" and caught.value.rule == "B1"


def test_completion_needs_evidence_not_just_a_zero_exit():
    guard.check_completion_evidence("check.pytest", {"process": {"seen": []}}, 0)
    guard.check_completion_evidence("worker.restart", {"after": {"state": "active"}}, None)
    for kind, observation, exit_status in (
        ("check.pytest", {}, 0), ("check.pytest", {"process": {}}, None),
        ("worker.start", {}, None), ("worker.stop", {"after": {"state": "unavailable"}}, None),
    ):
        with pytest.raises(GuardViolation) as caught:
            guard.check_completion_evidence(kind, observation, exit_status)
        assert caught.value.rule == "B40"


def test_output_refs_stay_inside_operations():
    assert guard.check_output_ref("operations/op/stdout.txt") == "operations/op/stdout.txt"
    for bad in ("stdout.txt", "published/x/y", "operations/x", "operations/../x/y", "/operations/x/y", None):
        with pytest.raises(GuardViolation):
            guard.check_output_ref(bad)


def test_guard_does_not_import_the_application():
    source = open(guard.__file__, encoding="utf-8").read()
    imports = [line for line in source.splitlines() if line.startswith(("import ", "from "))]
    assert not any("swarmdeck" in line or "harness" in line.replace("dontdo.guards", "") for line in imports), imports
