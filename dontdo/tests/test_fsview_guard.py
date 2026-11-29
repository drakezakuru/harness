import pytest

from dontdo.guards.base import GuardViolation
from dontdo.guards.fsview import assert_root_allowed, assert_visible_path, is_secret_name


@pytest.mark.parametrize(
    "name",
    [".env", ".env.local", "prod.env", "a.session", "x.key", "cert.PEM", "id_rsa", "id_ed25519.pub", "my_secret.txt",
     "Passwords.csv", "x.dsn", "bot_token", "api-tokens.json", ".git", ".GIT", "credentials.json", ".netrc"],
)
def test_secret_names_are_hidden(name):
    assert is_secret_name(name)
    with pytest.raises(GuardViolation):
        assert_visible_path(f"dir/{name}/x")


@pytest.mark.parametrize("name", ["README.md", "main.py", "environment.md", "idea.txt", ".gitignore", "logs"])
def test_ordinary_names_are_visible(name):
    assert not is_secret_name(name)
    assert_visible_path(f"src/{name}")


@pytest.mark.parametrize("path", ["/etc/swarmdeck", "/etc/swarmdeck/secrets", "/etc", "/"])
def test_roots_crossing_secrets_are_refused(path):
    with pytest.raises(GuardViolation):
        assert_root_allowed(path)


def test_ordinary_root_is_allowed(tmp_path):
    assert_root_allowed(str(tmp_path))
