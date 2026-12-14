import io
import json

from sqwidix.cli import main
from sqwidix.cli_parser import _build_parser
from sqwidix.trust import TRUST_STORE_ENV


def test_trust_preview_is_non_mutating(tmp_path, monkeypatch):
    store = tmp_path / "trust.toml"
    monkeypatch.setenv(TRUST_STORE_ENV, str(store))
    output = io.StringIO()
    rc = main(["trust", "allow", str(tmp_path), "--no-approve", "--json"], stdout=output)
    assert rc != 0 and not store.exists()
    result = json.loads(output.getvalue())
    assert result["result"] == "declined" and result["discovery"]


def test_session_trust_never_writes_persistent_store(tmp_path, monkeypatch):
    store = tmp_path / "trust.toml"
    monkeypatch.setenv(TRUST_STORE_ENV, str(store))
    rc = main(["trust", "allow", str(tmp_path), "--scope", "session", "--approve"], stdout=io.StringIO())
    assert rc == 0 and not store.exists()


def test_new_options_do_not_require_new_core_commands():
    parser = _build_parser()
    assert parser.parse_args(["doctor", "--verify-sandbox", "--json"]).verify_sandbox
    assert parser.parse_args(["chat", "--sprint-seconds", "90"]).sprint_seconds == 90
    assert parser.parse_args(["plugins", "inspect", "example", "--deep"]).deep
