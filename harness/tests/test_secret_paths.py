"""Canonical secret-path & VCS/CLI-config policy tests (SEC-08 / N1, SEC-09 / N2)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from dontdo.guards.harness_tools import HarnessToolDenied, WorkspaceTools
from sqwidix.patch import apply_search_replace, apply_unified_diff
from sqwidix.port import ToolError
from sqwidix.secret_paths import (
    POLICY,
    assert_write_path_allowed,
    is_secret_path,
    is_secret_read_denied,
    is_vcs_or_config_path,
)
from sqwidix.snapshot import create_snapshot
from sqwidix.tools import LocalPort

REPO_ROOT = Path(__file__).resolve().parents[2]
TS_GEN = REPO_ROOT / "harness-app" / "src" / "shared" / "secretPaths.generated.ts"
RS_GEN = REPO_ROOT / "harness-app" / "src-tauri" / "src" / "secret_paths_generated.rs"


def _extract_json_array_after(text: str, marker: str) -> list[str]:
    idx = text.index(marker)
    eq = text.index("=", idx)
    sub = text[eq:]
    m = re.search(r"\[([^\]]*)\]", sub)
    assert m is not None, f"missing array after {marker}"
    return json.loads("[" + m.group(1) + "]")


def test_secret_list_parity_py_ts_rs() -> None:
    ts_text = TS_GEN.read_text(encoding="utf-8")
    rs_text = RS_GEN.read_text(encoding="utf-8")

    assert sorted(_extract_json_array_after(ts_text, "SECRET_COMPONENTS")) == sorted(POLICY["components"])
    assert sorted(_extract_json_array_after(rs_text, "SECRET_COMPONENTS")) == sorted(POLICY["components"])
    assert _extract_json_array_after(ts_text, "SECRET_PREFIXES") == POLICY["prefixes"]
    assert _extract_json_array_after(rs_text, "SECRET_PREFIXES") == POLICY["prefixes"]
    assert _extract_json_array_after(ts_text, "SECRET_SUFFIXES") == POLICY["suffixes"]
    assert _extract_json_array_after(rs_text, "SECRET_SUFFIXES") == POLICY["suffixes"]
    assert sorted(_extract_json_array_after(ts_text, "SECRET_EXACT_NAMES")) == sorted(POLICY["exact_names"])
    assert sorted(_extract_json_array_after(rs_text, "SECRET_EXACT_NAMES")) == sorted(POLICY["exact_names"])


@pytest.mark.parametrize("rel", [
    ".env",
    ".env.local",
    ".env.production",
    "sub/.env.dev",
    "credentials.json",
    "secrets.yaml",
    "keys/id_ed25519",
    "keys/id_rsa",
    "keys/id_dsa",
    "keys/id_ecdsa",
    "certs/server.pem",
    "certs/app.key",
    "certs/bundle.p12",
    "certs/cert.pfx",
    "state/user.session",
    ".npmrc",
    ".netrc",
    ".htpasswd",
    ".git-credentials",
    "authorized_keys",
    "known_hosts",
    "harness.env",
    "harness-notify.env",
    "github_pat",
])
def test_matrix_all_layers(tmp_path: Path, rel: str) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("SECRET=123\n", encoding="utf-8")

    assert is_secret_path(rel) is True
    assert is_secret_read_denied(rel) is True

    port = LocalPort(ws)
    with pytest.raises(ToolError):
        port.read(rel)
    with pytest.raises(ToolError):
        port.write(rel, "hacked")
    with pytest.raises(ToolError):
        apply_search_replace(ws, rel, "SECRET", "HACKED")
    with pytest.raises(ToolError):
        apply_unified_diff(ws, f"--- a/{rel}\n+++ b/{rel}\n@@ -1,1 +1,1 @@\n-SECRET=123\n+HACKED\n")
    with WorkspaceTools(ws) as st:
        with pytest.raises(HarnessToolDenied):
            st.read(rel)
        with pytest.raises(HarnessToolDenied):
            st.write(rel, "hacked")

    snap = create_snapshot(ws, tmp_path / "cycle", "c1")
    assert all(f.path != rel for f in snap.files)


def test_read_credentials_json_denied(tmp_path: Path) -> None:
    (tmp_path / "credentials.json").write_text('{"token":"x"}', encoding="utf-8")
    with pytest.raises(ToolError):
        LocalPort(tmp_path).read("credentials.json")


def test_write_id_ed25519_denied(tmp_path: Path) -> None:
    with pytest.raises(ToolError):
        LocalPort(tmp_path).write(".ssh/id_ed25519", "PRIVATE")


def test_pfx_and_npmrc_denied(tmp_path: Path) -> None:
    port = LocalPort(tmp_path)
    with pytest.raises(ToolError):
        port.write("cert.pfx", "x")
    with pytest.raises(ToolError):
        port.write(".npmrc", "//registry/:_authToken=x")


def test_read_allowlist_only_for_read(tmp_path: Path) -> None:
    (tmp_path / ".env.example").write_text("KEY=example\n", encoding="utf-8")
    (tmp_path / "id_ed25519.pub").write_text("ssh-ed25519 AAAA\n", encoding="utf-8")
    (tmp_path / "public.pem").write_text("PUBLIC\n", encoding="utf-8")
    port = LocalPort(tmp_path)
    assert "KEY=example" in port.read(".env.example")
    assert "ssh-ed25519" in port.read("id_ed25519.pub")
    assert "PUBLIC" in port.read("public.pem")
    for fn in (".env.example", "id_ed25519.pub", "public.pem"):
        with pytest.raises(ToolError):
            port.write(fn, "overwrite")


def test_nfkc_and_ads_colon_and_control_chars_rejected() -> None:
    assert is_secret_path("foo:bar") is True
    assert is_secret_path(".env\x00.txt") is True
    # Full-width dot NFKC -> ".env"
    assert is_secret_path("\uff0eenv") is True
    with pytest.raises(ToolError):
        assert_write_path_allowed("file.txt:zone")


def test_vcs_and_config_write_denied(tmp_path: Path) -> None:
    port = LocalPort(tmp_path)
    for rel in (".git/config", ".git/HEAD", "harness.toml", "harness-notify.toml", "desktop.toml", ".harness/cycles/c1/token.json"):
        assert is_vcs_or_config_path(rel) is True
        with pytest.raises(ToolError):
            port.write(rel, "evil")


def test_git_hooks_write_denied(tmp_path: Path) -> None:
    with pytest.raises(ToolError):
        LocalPort(tmp_path).write(".git/hooks/pre-commit", "#!/bin/sh\nevil\n")


def test_harness_toml_write_denied(tmp_path: Path) -> None:
    with pytest.raises(ToolError):
        apply_unified_diff(tmp_path, "--- /dev/null\n+++ b/harness.toml\n@@ -0,0 +1,1 @@\n+x=1\n")


def test_harness_session_artifacts_allowed() -> None:
    assert is_vcs_or_config_path(".harness/sessions/s1/artifacts/log.txt", allow_harness_session_artifacts=True) is False
    assert is_vcs_or_config_path(".harness/cycles/c1/token.json", allow_harness_session_artifacts=True) is True
