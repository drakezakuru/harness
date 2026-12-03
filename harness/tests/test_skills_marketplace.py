from __future__ import annotations

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path

import pytest

from harness.cli import main as cli_main
from harness.skills_kb import SkillKnowledgeBase
from harness.skills_marketplace import (
    MarketplaceError,
    install_marketplace_skill,
    list_installed_skills,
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


def _mock_https(monkeypatch, files: dict[str, bytes]) -> str:
    import socket

    base = "https://skills.example.test"
    monkeypatch.setattr(
        "harness.network_gate.socket.getaddrinfo",
        lambda host, port, *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )

    def fake_fetch(url: str, *, max_bytes: int, timeout: float = 10.0) -> bytes:
        assert url.startswith(base + "/")
        rel = url[len(base):]
        if rel not in files:
            raise MarketplaceError(f"HTTP 404: {rel}")
        return files[rel][:max_bytes]

    monkeypatch.setattr("harness.skills_marketplace._fetch_bytes", fake_fetch)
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
        search_marketplace("audit", registry_url="http://127.0.0.1:9999/skills-index.json")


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
