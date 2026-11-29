from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError

from swarmdeck.browser.transitions import transition
from swarmdeck.wire.c13_browser import BrowserState, SessionOpen, SessionOperation
from swarmdeck.wire.errors import ErrorCode, SwarmError


def test_open_contract_forbids_client_identity_and_handoff_mode() -> None:
    with pytest.raises(ValidationError):
        SessionOpen.model_validate({"mode": "interact", "purpose": "synthetic", "run_id": str(uuid4())})
    with pytest.raises(ValidationError):
        SessionOpen.model_validate({"mode": "handoff_capable", "purpose": "synthetic"})


def test_operation_args_are_typed_and_do_not_admit_raw_browser_controls() -> None:
    common = {"page_ref": None}
    with pytest.raises(ValidationError):
        SessionOperation.model_validate({**common, "kind": "type", "args": {"locator": {"kind": "css", "value": "input"}, "text": "x", "secret_ref": str(uuid4())}})
    with pytest.raises(ValidationError):
        SessionOperation.model_validate({**common, "kind": "navigate", "args": {"url": "https://example.com", "evaluate": "alert(1)"}})
    with pytest.raises(ValidationError):
        SessionOperation.model_validate({**common, "kind": "click", "args": {"locator": {"kind": "xpath", "value": "//button"}}})
    with pytest.raises(ValidationError):
        SessionOperation.model_validate({**common, "kind": "extract", "run_id": str(uuid4()), "args": {}})


def test_browser_lifecycle_rejects_unsupported_transitions() -> None:
    with pytest.raises(SwarmError) as error:
        transition(BrowserState.closed, BrowserState.active_agent)
    assert error.value.code is ErrorCode.state_conflict
    transition(BrowserState.active_agent, BrowserState.handoff_pending)
