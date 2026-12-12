from __future__ import annotations

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path

import pytest

from sqwidix.cli import main as cli_main
from sqwidix.skills_kb import SkillKnowledgeBase
from sqwidix.skills_marketplace import (
    MarketplaceError,
    install_marketplace_skill,
    list_installed_skills,
    parse_marketplace_index,
    search_marketplace,
)


def _serve_files(files: dict[str, bytes]):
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
    return server, f"http://127.0.0.1:{server.server_port}"


def _mock_https(monkeypatch, files: dict[str, bytes], calls: list[str] | None = None) -> str:
    import socket

    base = "https://skills.example.test"
    monkeypatch.setattr(
        "sqwidix.network_gate.socket.getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )

    def fake_fetch(url: str, *, max_bytes: int, timeout: float = 10.0) -> bytes:
        if calls is not None:
            calls.append(url)
        assert url.startswith(base + "/")
        rel = url[len(base):]
        if rel not in files:
            raise MarketplaceError(f"HTTP 404: {rel}")
        return files[rel][:max_bytes]

    monkeypatch.setattr("sqwidix.skills_marketplace._fetch_bytes", fake_fetch)
    return base


def test_search_and_install_marketplace_skill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    skill_md = b"# Zaebal Audit\n\nAlways re-verify assumptions before retrying.\n"
    digest = hashlib.sha256(skill_md).hexdigest()
    index = json.dumps({
        "version": 1,
        "skills": [
            {
                "name": "zaebal",
                "description": "Self-audit protocol for coding agents",
                "tags": ["audit", "review"],
                "path": "zaebal",
                "sha256": digest,
                "visibility": "public",
            },
            {
                "name": "dopamine",
                "description": "Concise Russian chat style",
                "tags": ["style", "chat"],
                "path": "dopamine",
                "visibility": "public",
            },
        ],
    }).encode("utf-8")

    base = _mock_https(monkeypatch, {
        "/skills/skills-index.json": index,
        "/skills/zaebal/SKILL.md": skill_md,
    })
    reg_url = f"{base}/skills/skills-index.json"
    found = search_marketplace("audit", registry_url=reg_url)
    assert [s.name for s in found] == ["zaebal"]

    installed = install_marketplace_skill("zaebal", registry_url=reg_url, target_root=tmp_path)
    assert installed.skill_file.read_bytes() == skill_md
    assert installed.sha256 == digest
    assert len(list_installed_skills(tmp_path)) == 1

    kb = SkillKnowledgeBase.from_skilldex(tmp_path)
    bundle = kb.context_for_task("run audit on assumptions")
    assert [item.record.name for item in bundle.loaded] == ["zaebal"]


def test_install_rejects_bad_sha256_and_unsafe_slug(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    index = json.dumps({
        "version": 1,
        "skills": [
            {
                "name": "badskill",
                "description": "tampered",
                "tags": [],
                "path": "badskill",
                "sha256": "0" * 64,
                "visibility": "public",
            }
        ],
    }).encode("utf-8")
    base = _mock_https(monkeypatch, {
        "/skills-index.json": index,
        "/badskill/SKILL.md": b"tampered content",
    })
    reg_url = f"{base}/skills-index.json"
    with pytest.raises(MarketplaceError, match="SHA-256"):
        install_marketplace_skill("badskill", registry_url=reg_url, target_root=tmp_path)
    with pytest.raises(MarketplaceError, match="недопустимое имя"):
        install_marketplace_skill("../evil", registry_url=reg_url, target_root=tmp_path)
    with pytest.raises(MarketplaceError, match="https"):
        # localhost по http — явный тестовый путь (S138-04); публичный http отвергается.
        search_marketplace("audit", registry_url="http://example.com/skills-index.json")


def test_cli_skills_search_install_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    skill_md = b"# Cloud Skill\n\nLoaded from remote registry.\n"
    index = json.dumps({
        "version": 1,
        "skills": [
            {
                "name": "cloud-demo",
                "description": "Cloud marketplace demo skill",
                "tags": ["cloud", "demo"],
                "path": "cloud-demo",
                "sha256": hashlib.sha256(skill_md).hexdigest(),
                "visibility": "public",
            }
        ],
    }).encode("utf-8")
    base = _mock_https(monkeypatch, {
        "/skills-index.json": index,
        "/cloud-demo/SKILL.md": skill_md,
    })
    reg_url = f"{base}/skills/skills-index.json" if False else f"{base}/skills-index.json"
    out = StringIO()
    rc = cli_main(["skills", "search", "cloud", "--registry", reg_url, "--json"], stdout=out)
    assert rc == 0
    assert json.loads(out.getvalue())["skills"][0]["name"] == "cloud-demo"

    out = StringIO()
    rc = cli_main(
        ["skills", "install", "cloud-demo", "--registry", reg_url, "--root", str(tmp_path), "--json"],
        stdout=out,
    )
    assert rc == 0
    assert json.loads(out.getvalue())["name"] == "cloud-demo"

    out = StringIO()
    rc = cli_main(["skills", "list", "--root", str(tmp_path), "--json"], stdout=out)
    assert rc == 0
    assert json.loads(out.getvalue())["skills"][0]["name"] == "cloud-demo"


# --- S138-04: общий индекс расширений и обязательный sha256 ------------------------------

def test_index_model_kind_version_engines_icon_and_backward_compat() -> None:
    payload = {
        "version": 1,
        "skills": [
            {"name": "legacy", "description": "old index", "tags": [], "path": "legacy"},
            {
                "name": "mcp-demo",
                "description": "MCP server",
                "tags": ["mcp"],
                "path": "mcp-demo.json",
                "kind": "mcp",
                "version": "1.2.3",
                "engines": ">=0.1.0 <0.2.0",
                "icon": "assets/mcp.svg",
            },
        ],
    }
    entries = {entry.name: entry for entry in parse_marketplace_index(payload)}
    assert entries["legacy"].kind == "skill"
    assert entries["legacy"].version is None and entries["legacy"].engines == ""
    assert entries["legacy"].to_dict()["kind"] == "skill"
    mcp = entries["mcp-demo"]
    assert (mcp.kind, mcp.version, mcp.engines, mcp.icon) == (
        "mcp", "1.2.3", ">=0.1.0 <0.2.0", "assets/mcp.svg",
    )
    assert mcp.to_dict()["icon"] == "assets/mcp.svg"


def test_index_rejects_unknown_kind_bad_version_bad_engines_and_icon_traversal() -> None:
    def code_for(**fields) -> str:
        entry = {"name": "demo", "description": "x", "tags": [], "path": "demo", **fields}
        with pytest.raises(MarketplaceError) as caught:
            parse_marketplace_index({"version": 1, "skills": [entry]})
        return caught.value.code

    assert code_for(kind="extension") == "index_kind_invalid"
    assert code_for(version="1.0") == "index_version_invalid"
    assert code_for(engines=">=banana") == "index_engines_invalid"
    assert code_for(icon="../escape.svg") == "index_icon_invalid"
    assert code_for(icon="/absolute.svg") == "index_icon_invalid"
    assert code_for(icon="https://evil.example/icon.svg") == "index_icon_invalid"
    assert code_for(icon="icons/../../escape.svg") == "index_icon_invalid"
    valid = parse_marketplace_index({"version": 1, "skills": [
        {"name": "demo", "description": "x", "tags": [], "path": "demo", "icon": "assets/icon.svg"},
    ]})
    assert valid[0].icon == "assets/icon.svg"


def test_install_requires_sha256_before_component_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    index = json.dumps({
        "version": 1,
        "skills": [{"name": "nosha", "description": "no sha", "tags": [], "path": "nosha"}],
    }).encode("utf-8")
    calls: list[str] = []
    base = _mock_https(monkeypatch, {"/skills-index.json": index}, calls=calls)
    with pytest.raises(MarketplaceError) as caught:
        install_marketplace_skill("nosha", registry_url=f"{base}/skills-index.json", target_root=tmp_path / "root")
    assert caught.value.code == "index_sha256_required"
    assert calls == [f"{base}/skills-index.json"]
    assert not (tmp_path / "root" / "nosha").exists()
    assert not (tmp_path / "root" / "skills-index.json").exists()


def test_install_rejects_cross_origin_and_http_component_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    skill_md = b"# Demo\n"
    digest = hashlib.sha256(skill_md).hexdigest()
    base = "https://skills.example.test"
    monkeypatch.setattr(
        "sqwidix.network_gate.socket.getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )
    calls: list[str] = []
    index_body: dict[str, bytes] = {}

    def fake_fetch(url: str, *, max_bytes: int, timeout: float = 10.0) -> bytes:
        calls.append(url)
        if url.endswith("skills-index.json"):
            return index_body["index"]
        raise AssertionError("payload не должен скачиваться до проверки URL")

    monkeypatch.setattr("sqwidix.skills_marketplace._fetch_bytes", fake_fetch)
    index_body["index"] = json.dumps({
        "version": 1,
        "skills": [{"name": "demo", "description": "x", "tags": [], "path": "demo",
                    "url": "https://evil.example/skill.md", "sha256": digest}],
    }).encode("utf-8")
    with pytest.raises(MarketplaceError) as caught:
        install_marketplace_skill("demo", registry_url=f"{base}/skills-index.json", target_root=tmp_path)
    assert caught.value.code == "index_origin_forbidden"
    assert calls == [f"{base}/skills-index.json"]
    assert not (tmp_path / "demo").exists()

    calls.clear()
    index_body["index"] = json.dumps({
        "version": 1,
        "skills": [{"name": "demo", "description": "x", "tags": [], "path": "demo",
                    "url": "http://example.com/skill.md", "sha256": digest}],
    }).encode("utf-8")
    with pytest.raises(MarketplaceError) as caught:
        install_marketplace_skill("demo", registry_url=f"{base}/skills-index.json", target_root=tmp_path)
    assert caught.value.code == "index_url_invalid"
    assert calls == [f"{base}/skills-index.json"]
    assert not (tmp_path / "demo").exists()


def test_skills_install_picks_skill_entry_when_mixed_index_has_same_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    skill_md = b"# Demo skill\n"
    index = json.dumps({
        "version": 1,
        "skills": [
            {"name": "demo", "description": "mcp entry", "tags": [], "path": "demo.json",
             "kind": "mcp", "sha256": "0" * 64},
            {"name": "demo", "description": "skill entry", "tags": [], "path": "demo",
             "sha256": hashlib.sha256(skill_md).hexdigest()},
        ],
    }).encode("utf-8")
    base = _mock_https(monkeypatch, {"/skills-index.json": index, "/demo/SKILL.md": skill_md})
    installed = install_marketplace_skill("demo", registry_url=f"{base}/skills-index.json", target_root=tmp_path)
    assert installed.skill_file.read_bytes() == skill_md
