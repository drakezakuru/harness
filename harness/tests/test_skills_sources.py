"""S137-11: несколько источников реестра скиллов (sqwidix / Claude-формат).

Покрыто: add/list/remove и store 0600, HTTPS-only с явным localhost, отказ от credentials
в URL, адаптер Claude-индекса, поиск по двум источникам в порядке name, первый источник
побеждает дубликаты, удаление источника не трогает установленные скиллы.
"""

from __future__ import annotations

import hashlib
import json
import socket
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path

import pytest

from sqwidix.cli import main as cli_main
from sqwidix.skills_marketplace import MarketplaceError, install_marketplace_skill, list_installed_skills
from sqwidix.skills_sources import (
    SkillsSource,
    SkillsSourcesError,
    add_source,
    adapt_claude_index,
    default_sources_path,
    load_sources,
    remove_source,
    save_sources,
    search_sources,
)


@pytest.fixture
def config_home(tmp_path: Path) -> Path:
    return tmp_path / "config"


@pytest.fixture(autouse=True)
def _isolate_store(monkeypatch: pytest.MonkeyPatch, config_home: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))


@pytest.fixture
def http_base():
    servers: list[ThreadingHTTPServer] = []

    def start(files: dict[str, bytes | None]) -> str:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                body = files.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):  # noqa: A002
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_port}"

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def _sqwidix_index(entries: list[dict]) -> bytes:
    return json.dumps({"version": 1, "skills": entries}, ensure_ascii=False).encode("utf-8")


def _mock_https(monkeypatch: pytest.MonkeyPatch, files: dict[str, bytes]) -> str:
    base = "https://skills.example.test"
    monkeypatch.setattr(
        "sqwidix.network_gate.socket.getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )

    def fake_fetch(url: str, *, max_bytes: int, timeout: float = 10.0) -> bytes:
        assert url.startswith(base + "/")
        rel = url[len(base):]
        if rel not in files:
            raise MarketplaceError(f"HTTP 404: {rel}")
        return files[rel][:max_bytes]

    monkeypatch.setattr("sqwidix.skills_marketplace._fetch_bytes", fake_fetch)
    return base


# --- store и CLI -------------------------------------------------------------------------

def test_add_list_remove_store_is_private_and_has_schema(config_home: Path) -> None:
    add_source("https://skills.example.test/index.json", name="alpha")
    path = default_sources_path()
    assert path == config_home / "sqwidix" / "skills-sources.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload == {
        "schema": 1,
        "sources": [
            {
                "name": "alpha",
                "url": "https://skills.example.test/index.json",
                "format": "sqwidix",
                "enabled": True,
            }
        ],
    }

    add_source("https://claude.example.test/marketplace.json", name="beta", format="claude")
    assert [source.name for source in load_sources()] == ["alpha", "beta"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    removed = remove_source("alpha")
    assert removed.name == "alpha"
    assert [source.name for source in load_sources()] == ["beta"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with pytest.raises(SkillsSourcesError, match="не найден"):
        remove_source("alpha")


def test_add_rejects_duplicate_name() -> None:
    add_source("https://skills.example.test/index.json", name="alpha")
    with pytest.raises(SkillsSourcesError, match="уже добавлен"):
        add_source("https://other.example.test/index.json", name="ALPHA")


def test_cli_sources_add_list_remove() -> None:
    out, err = StringIO(), StringIO()
    rc = cli_main(
        [
            "skills", "sources", "add", "https://skills.example.test/index.json",
            "--name", "alpha", "--format", "claude", "--json",
        ],
        stdout=out,
        stderr=err,
    )
    assert rc == 0, err.getvalue()
    added = json.loads(out.getvalue())
    assert added["source"] == {
        "name": "alpha",
        "url": "https://skills.example.test/index.json",
        "format": "claude",
        "enabled": True,
    }

    out, err = StringIO(), StringIO()
    rc = cli_main(["skills", "sources", "list", "--json"], stdout=out, stderr=err)
    assert rc == 0, err.getvalue()
    listed = json.loads(out.getvalue())["sources"]
    assert listed == [added["source"]]

    out, err = StringIO(), StringIO()
    rc = cli_main(["skills", "sources", "list"], stdout=out, stderr=err)
    assert rc == 0, err.getvalue()
    assert "alpha" in out.getvalue() and "claude" in out.getvalue()

    out, err = StringIO(), StringIO()
    rc = cli_main(["skills", "sources", "remove", "alpha", "--json"], stdout=out, stderr=err)
    assert rc == 0, err.getvalue()
    assert json.loads(out.getvalue())["removed"] == "alpha"
    assert load_sources() == []


def test_cli_sources_error_is_usage_exit() -> None:
    out, err = StringIO(), StringIO()
    rc = cli_main(
        ["skills", "sources", "add", "http://example.com/index.json", "--name", "bad", "--json"],
        stdout=out,
        stderr=err,
    )
    assert rc != 0
    assert "https" in json.loads(out.getvalue())["message"]


def test_list_output_masks_query_tokens() -> None:
    url = "https://skills.example.test/index.json?token=supersecret&mode=full"
    add_source(url, name="tok")
    # В store URL хранится целиком (файл 0600), но в выводе токен маскируется.
    assert load_sources()[0].url == url

    out, err = StringIO(), StringIO()
    rc = cli_main(["skills", "sources", "list", "--json"], stdout=out, stderr=err)
    assert rc == 0, err.getvalue()
    shown = json.loads(out.getvalue())["sources"][0]["url"]
    assert "supersecret" not in shown
    assert "***" in shown
    assert "mode=full" in shown


# --- URL policy --------------------------------------------------------------------------

def test_https_only_except_explicit_localhost() -> None:
    with pytest.raises(SkillsSourcesError, match="https"):
        add_source("http://example.com/index.json", name="plain")
    with pytest.raises(SkillsSourcesError, match="https"):
        add_source("ftp://example.com/index.json", name="ftp")

    local = add_source("http://127.0.0.1:8123/index.json", name="local")
    assert local.url == "http://127.0.0.1:8123/index.json"
    assert [source.name for source in load_sources()] == ["local"]


def test_url_credentials_are_rejected_and_not_echoed() -> None:
    for value, secret in (
        ("https://user:secret@example.com/index.json", "secret"),
        ("https://token@example.com/index.json", "token"),
    ):
        with pytest.raises(SkillsSourcesError, match="учётн") as caught:
            add_source(value, name="cred")
        message = str(caught.value)
        assert secret not in message
        assert "example.com" not in message
    assert load_sources() == []


# --- Claude adapter ----------------------------------------------------------------------

def test_claude_index_is_adapted_and_unknown_fields_reported() -> None:
    payload = {
        "name": "claude-market",
        "vendor": "someone",
        "skills": [
            {
                "name": "review",
                "description": "Code review",
                "path": "./skills/review",
                "tags": ["audit"],
                "vendor_field": "ignored",
            },
            {"name": "not valid!", "description": "skip"},
        ],
    }
    skills, ignored = adapt_claude_index(payload, source_name="claude-a")
    assert [(skill.name, skill.path, skill.tags) for skill in skills] == [
        ("review", "skills/review", ("audit",)),
    ]
    assert "vendor" in ignored
    assert "vendor_field" in ignored


def test_claude_plugins_list_is_accepted() -> None:
    payload = {"name": "market", "plugins": [{"name": "deploy", "description": "Deploy", "source": "./deploy"}]}
    skills, _ = adapt_claude_index(payload, source_name="claude-a")
    assert [(skill.name, skill.path) for skill in skills] == [("deploy", "deploy")]


# --- поиск по источникам ----------------------------------------------------------------

def test_search_two_sources_order_conflicts_and_ignored_fields(http_base) -> None:
    base = http_base({
        "/sq/index.json": _sqwidix_index([
            {"name": "shared", "description": "from sqwidix", "tags": ["review"], "path": "shared"},
            {"name": "only-sq", "description": "sq only", "tags": ["review"], "path": "only-sq"},
        ]),
        "/claude/index.json": json.dumps({
            "name": "claude-market",
            "vendor": "someone",
            "skills": [
                {"name": "shared", "description": "from claude", "tags": ["review"], "path": "shared"},
                {"name": "claude-only", "description": "claude only", "tags": ["review"]},
                {"name": "review-helper", "description": "helper", "tags": ["review"]},
            ],
        }).encode("utf-8"),
    })
    # Добавляем в обратном порядке: поиск всё равно идёт по name, побеждает a-sq.
    add_source(f"{base}/claude/index.json", name="b-claude", format="claude")
    add_source(f"{base}/sq/index.json", name="a-sq")

    result = search_sources("review")
    assert [match.source for match in result.skills if match.skill.name == "shared"] == ["a-sq"]
    assert {match.skill.name for match in result.skills} == {
        "shared", "only-sq", "claude-only", "review-helper",
    }
    assert {(match.source, match.format) for match in result.skills} == {
        ("a-sq", "sqwidix"),
        ("b-claude", "claude"),
    }
    assert result.conflicts == ({"name": "shared", "winner": "a-sq", "ignored": "b-claude"},)
    assert result.ignored_fields == ({"source": "b-claude", "fields": ["vendor"]},)
    assert result.errors == ()


def test_search_skips_disabled_and_survives_broken_source(http_base) -> None:
    base = http_base({
        "/good.json": _sqwidix_index([
            {"name": "demo", "description": "Demo skill", "tags": ["demo"], "path": "demo"},
        ]),
        "/disabled.json": _sqwidix_index([
            {"name": "hidden", "description": "must not load", "tags": ["demo"], "path": "hidden"},
        ]),
    })
    add_source(f"{base}/missing.json", name="a-broken")
    add_source(f"{base}/good.json", name="b-good")
    add_source(f"{base}/disabled.json", name="c-disabled")
    # enabled=false пишем через store напрямую: CLI add всегда включает источник.
    sources = load_sources()
    sources[2] = SkillsSource(
        name=sources[2].name,
        url=sources[2].url,
        format=sources[2].format,
        enabled=False,
    )
    save_sources(sources)

    result = search_sources("demo")
    assert [match.skill.name for match in result.skills] == ["demo"]
    assert [error["source"] for error in result.errors] == ["a-broken"]
    assert "hidden" not in {match.skill.name for match in result.skills}


def test_cli_search_uses_configured_sources(http_base) -> None:
    base = http_base({
        "/index.json": _sqwidix_index([
            {"name": "cloud-demo", "description": "Configured source skill", "tags": ["cloud"], "path": "cloud-demo"},
        ]),
    })
    add_source(f"{base}/index.json", name="main")

    out, err = StringIO(), StringIO()
    rc = cli_main(["skills", "search", "cloud", "--json"], stdout=out, stderr=err)
    assert rc == 0, err.getvalue()
    payload = json.loads(out.getvalue())
    assert payload["skills"][0]["name"] == "cloud-demo"
    assert payload["skills"][0]["source"] == "main"
    assert payload["skills"][0]["format"] == "sqwidix"


# --- установка не зависит от источника ---------------------------------------------------

def test_remove_source_keeps_installed_skills(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    skill_md = b"# Keep Me\n\nInstalled before the source is removed.\n"
    digest = hashlib.sha256(skill_md).hexdigest()
    index = _sqwidix_index([
        {
            "name": "keep-me",
            "description": "Installed skill",
            "tags": ["keep"],
            "path": "keep-me",
            "sha256": digest,
            "visibility": "public",
        }
    ])
    base = _mock_https(monkeypatch, {
        "/skills-index.json": index,
        "/keep-me/SKILL.md": skill_md,
    })
    root = tmp_path / "installed"
    installed = install_marketplace_skill("keep-me", registry_url=f"{base}/skills-index.json", target_root=root)
    assert installed.skill_file.read_bytes() == skill_md

    add_source(f"{base}/skills-index.json", name="alpha")
    remove_source("alpha")

    assert installed.skill_file.read_bytes() == skill_md
    entries = list_installed_skills(root)
    assert [entry["name"] for entry in entries] == ["keep-me"]
    assert entries[0]["sha256"] == digest
