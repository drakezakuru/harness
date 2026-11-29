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


def test_search_and_install_marketplace_skill(tmp_path: Path) -> None:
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

    server, base = _serve_files({
        "/skills/skills-index.json": index,
        "/skills/zaebal/SKILL.md": skill_md,
    })
    try:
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
    finally:
        server.shutdown()


def test_install_rejects_bad_sha256_and_unsafe_slug(tmp_path: Path) -> None:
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
    server, base = _serve_files({
        "/skills-index.json": index,
        "/badskill/SKILL.md": b"tampered content",
    })
    try:
        reg_url = f"{base}/skills-index.json"
        with pytest.raises(MarketplaceError, match="SHA-256"):
            install_marketplace_skill("badskill", registry_url=reg_url, target_root=tmp_path)
        with pytest.raises(MarketplaceError, match="недопустимое имя"):
            install_marketplace_skill("../evil", registry_url=reg_url, target_root=tmp_path)
    finally:
        server.shutdown()


def test_cli_skills_search_install_list(tmp_path: Path) -> None:
    skill_md = b"# Cloud Skill\n\nLoaded from remote registry.\n"
    index = json.dumps({
        "version": 1,
        "skills": [
            {
                "name": "cloud-demo",
                "description": "Cloud marketplace demo skill",
                "tags": ["cloud", "demo"],
                "path": "cloud-demo",
                "visibility": "public",
            }
        ],
    }).encode("utf-8")
    server, base = _serve_files({
        "/skills-index.json": index,
        "/cloud-demo/SKILL.md": skill_md,
    })
    try:
        reg_url = f"{base}/skills-index.json"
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
    finally:
        server.shutdown()
