from __future__ import annotations

from pathlib import Path

import pytest

from harness.actions import Action
from harness.remote_mode import RemoteModeConfig, RemoteModeController, RemoteModeError


def test_remote_mode_opt_in_confirmation_and_zero_permission_bypass(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()

    # Disabled by default (opt-in)
    disabled = RemoteModeController(RemoteModeConfig(), owner_secret_token="tok-123")
    with pytest.raises(RemoteModeError, match="opt-in"):
        disabled.start(confirmation_token="tok-123")

    # Wrong token blocked
    ctrl = RemoteModeController(
        RemoteModeConfig(enabled=True, bind_host="127.0.0.1", permission_mode="read_only"),
        owner_secret_token="tok-secret",
    )
    with pytest.raises(RemoteModeError, match="confirmation token"):
        ctrl.start(confirmation_token="wrong")

    ctrl.start(confirmation_token="tok-secret")
    assert ctrl.is_active is True

    # Identical read_only + secret boundary enforced
    ok_write, reason_w = ctrl.authorize_action(Action("write", {"path": "app.py", "content": "x"}), ws)
    assert ok_write is False and reason_w == "read_only_mode"

    ctrl_full = RemoteModeController(
        RemoteModeConfig(enabled=True, permission_mode="full"),
        owner_secret_token="tok-secret",
    )
    ctrl_full.start(confirmation_token="tok-secret")
    ok_env, reason_env = ctrl_full.authorize_action(Action("read", {"path": ".env"}), ws, owner_approved_action=False)
    assert ok_env is False and reason_env is not None
