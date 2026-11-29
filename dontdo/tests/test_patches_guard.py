import pytest

from dontdo.guards.base import GuardViolation
from dontdo.guards.patches import MAX_DIFF_BYTES, assert_patch_allowed

DIFF = "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n"


def test_an_ordinary_patch_passes():
    assert_patch_allowed(DIFF, ["backend/swarmdeck/x.py", "panel/src/App.tsx"])


@pytest.mark.parametrize(
    "path",
    ["dontdo/guards/secrets.py", ".git/config", "AGENTS.md", "backend/.env", ".env.production", "deploy/server.key",
     "../etc/passwd", "/etc/passwd", "a/../../b", ".github/workflows/x.yml", "home/id_rsa"],
)
def test_protected_or_unsafe_paths_are_refused(path):
    with pytest.raises(GuardViolation):
        assert_patch_allowed(DIFF, [path])


def test_a_secret_in_the_diff_is_refused_and_not_echoed():
    secret = "sk-" + "Ab3dE6gH" * 5
    with pytest.raises(GuardViolation) as error:
        assert_patch_allowed(DIFF + f"+KEY = '{secret}'\n", ["x.py"])
    assert secret not in str(error.value) and error.value.rule == "B7"


def test_empty_huge_and_binary_patches_and_wrong_file_counts_are_refused():
    for diff in ("", "  \n", "a\x00b"):
        with pytest.raises(GuardViolation):
            assert_patch_allowed(diff, ["x.py"])
    with pytest.raises(GuardViolation):
        assert_patch_allowed("x" * (MAX_DIFF_BYTES + 1), ["x.py"])
    with pytest.raises(GuardViolation):
        assert_patch_allowed(DIFF, [])
    with pytest.raises(GuardViolation):
        assert_patch_allowed(DIFF, [f"f{i}.py" for i in range(201)])
