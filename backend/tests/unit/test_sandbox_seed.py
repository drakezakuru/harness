"""Заготовка рабочей папки кодера: каталог оператора копируется безопасно, имя — из закрытого алфавита."""

import os

import pytest

from swarmdeck.runtime import seed
from swarmdeck.runtime.seed import SeedError, copy_seed, seed_name


def test_the_directive_is_read_only_from_the_first_line_and_only_from_the_closed_alphabet():
    assert seed_name("@seed: backend-agents\nСделай X") == "backend-agents"
    assert seed_name("@seed:report\r\nX") == "report"
    for bad in ("Сделай X\n@seed: a", "@seed: ../etc", "@seed: A", "@seed: a b", "@seed: ", "x@seed: a", "@seed: " + "a" * 65):
        assert seed_name(bad) is None


def make_seed(root):
    src = root / "seeds" / "demo"
    (src / "pkg").mkdir(parents=True)
    (src / "pkg" / "a.py").write_text("print(1)\n")
    (src / "README.md").write_text("r")
    (src / ".env").write_text("SECRET=1")
    for hidden in (".env.production", "deploy.key", "id_rsa", "cert.pem", "app-secrets.json"):
        (src / hidden).write_text("x")
    (src / ".git").mkdir()
    (src / ".git" / "config").write_text("x")
    (src / "node_modules").mkdir()
    (src / "node_modules" / "m.js").write_text("x")
    os.symlink("/etc/passwd", src / "link.txt")
    os.symlink(src / "pkg", src / "linkdir")
    return root / "seeds"


def test_a_seed_is_copied_without_secrets_links_and_tooling_directories(tmp_path):
    seeds = make_seed(tmp_path)
    dest = tmp_path / "run"
    dest.mkdir()
    assert copy_seed(seeds, "demo", dest) == 2
    assert sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*")) == ["README.md", "pkg", "pkg/a.py"]
    assert (dest / "pkg" / "a.py").read_text() == "print(1)\n"


def test_a_missing_or_escaping_seed_is_refused(tmp_path):
    seeds = make_seed(tmp_path)
    (tmp_path / "outside").mkdir()
    os.symlink(tmp_path / "outside", seeds / "evil")
    dest = tmp_path / "run"
    dest.mkdir()
    for name in ("nope", "evil", "../outside", "Demo"):
        with pytest.raises(SeedError):
            copy_seed(seeds, name, dest)


def test_an_oversized_seed_is_refused(tmp_path, monkeypatch):
    seeds = make_seed(tmp_path)
    monkeypatch.setattr(seed, "MAX_FILES", 1)
    dest = tmp_path / "run"
    dest.mkdir()
    with pytest.raises(SeedError):
        copy_seed(seeds, "demo", dest)
