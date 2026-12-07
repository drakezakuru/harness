"""Network gate, default-deny, SSRF / redirect / DNS-rebinding & marketplace tests (SAF-05, SEC-12 / N5)."""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from sqwidix.network_gate import (
    NetworkDeniedError,
    NetworkGate,
    fetch_pinned_public_bytes,
    resolve_and_validate_public_ip,
)
from sqwidix.skills_kb import SkillIndexError, SkillKnowledgeBase, SkillManifest, SkillRecord
from sqwidix.skills_marketplace import MarketplaceError, install_marketplace_skill, search_marketplace


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/admin",
    "http://localhost/secret",
    "http://[::1]/secret",
    "http://169.254.169.254/latest/meta-data/",
    "http://10.0.0.1/internal",
    "http://192.168.1.1/router",
    "http://[::ffff:127.0.0.1]/mapped",
    "file:///etc/passwd",
    "http://user:pass@example.com/",
])
def test_ssrf_and_metadata_blocked(url: str) -> None:
    def fake_resolver(host: str, port: int, **kw):
        mapping = {
            "127.0.0.1": "127.0.0.1",
            "localhost": "127.0.0.1",
            "::1": "::1",
            "169.254.169.254": "169.254.169.254",
            "10.0.0.1": "10.0.0.1",
            "192.168.1.1": "192.168.1.1",
            "::ffff:127.0.0.1": "::ffff:127.0.0.1",
        }
        ip = mapping.get(host, "93.184.216.34")
        fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
        return [(fam, socket.SOCK_STREAM, 6, "", (ip, port))]

    with pytest.raises(NetworkDeniedError):
        resolve_and_validate_public_ip(url, resolver=fake_resolver)


def test_network_gate_default_deny_and_scopes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        "sqwidix.network_gate.socket.getaddrinfo",
        lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))],
    )
    gate = NetworkGate(app_data_dir=tmp_path, folder_token="sha256:abc")
    with pytest.raises(NetworkDeniedError, match="default-deny"):
        gate.authorize("https://example.com/docs")

    asked: list[str] = []

    def ask_once(action: str, url: str, host: str) -> str:
        asked.append(host)
        return "allow_once"

    gate_once = NetworkGate(app_data_dir=tmp_path, folder_token="sha256:abc", ask_fn=ask_once)
    assert gate_once.authorize("https://example.com/1") == "93.184.216.34"
    assert gate_once.authorize("https://example.com/2") == "93.184.216.34"
    assert len(asked) == 2

    # allow_project persists across instances with 7-day TTL
    asks_proj: list[str] = []
    gate_proj = NetworkGate(
        app_data_dir=tmp_path,
        folder_token="sha256:abc",
        ask_fn=lambda a, u, h: (asks_proj.append(h), "allow_project")[1],
    )
    gate_proj.authorize("https://docs.python.org/3/")
    assert len(asks_proj) == 1
    gate_proj2 = NetworkGate(app_data_dir=tmp_path, folder_token="sha256:abc")
    assert gate_proj2.authorize("https://docs.python.org/3/library/") == "93.184.216.34"


def test_redirect_to_loopback_and_rebinding_blocked(monkeypatch) -> None:
    # First DNS returns public IP, redirect targets 127.0.0.1 -> blocked before connecting to 127.0.0.1!
    def resolver(host: str, port: int, **kw):
        if host == "public.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr("sqwidix.network_gate.socket.getaddrinfo", resolver)

    class FakeResp:
        status = 302
        def getheader(self, name: str):
            return "http://127.0.0.1/metadata" if name.lower() == "location" else None
        def read(self, n: int):
            return b""

    class FakeConn:
        def __init__(self, host, pinned_ip, port=None, timeout=20.0, context=None):
            assert pinned_ip == "93.184.216.34"
        def request(self, *a, **kw):
            pass
        def getresponse(self):
            return FakeResp()
        def close(self):
            pass

    monkeypatch.setattr("sqwidix.network_gate._PinnedHTTPSConnection", FakeConn)
    with pytest.raises(NetworkDeniedError):
        fetch_pinned_public_bytes("https://public.example/start")


def test_skills_marketplace_ssrf_blocked(tmp_path: Path) -> None:
    with pytest.raises(MarketplaceError):
        search_marketplace("audit", registry_url="http://127.0.0.1:8080/skills-index.json")
    with pytest.raises(MarketplaceError):
        install_marketplace_skill("audit", registry_url="http://169.254.169.254/skills-index.json", target_root=tmp_path)


def test_skills_kb_blocks_traversal_and_symlinks(tmp_path: Path) -> None:
    from sqwidix.skills_kb import SkillLoader

    root = tmp_path / "skills"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("SECRET", encoding="utf-8")
    (root / "evil").symlink_to(outside)

    loader = SkillLoader(root, SkillManifest())
    with pytest.raises(SkillIndexError):
        loader.load(SkillRecord("evil", "desc", (), "evil", "public"))
    with pytest.raises(SkillIndexError):
        loader.load(SkillRecord("trav", "desc", (), "../secret.txt", "public"))
