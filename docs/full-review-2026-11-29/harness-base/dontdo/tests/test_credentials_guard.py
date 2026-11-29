from __future__ import annotations

import os

import pytest

from dontdo.guards.base import GuardViolation
from dontdo.guards.credentials import (
    require_external_secret_permission,
    require_harvested_secret_sink,
    require_internal_credential_reader,
    require_safe_live_check,
    require_secret_free_tool_args,
)


@pytest.mark.parametrize(
    ("destination", "rule"),
    [("verifier", "A16"), ("service", "B4"), ("unknown", "B50")],
)
def test_external_secret_disclosure_requires_separate_permission(
    destination: str, rule: str
) -> None:
    with pytest.raises(GuardViolation) as caught:
        require_external_secret_permission(destination=destination, separately_approved=False)
    assert caught.value.rule == rule
    assert require_external_secret_permission(
        destination=destination, separately_approved=True
    ) is None


def test_live_harvested_key_check_is_rejected_on_prod() -> None:
    # найденный ключ проверять можно (15.10), но не на живой системе (B48)
    with pytest.raises(GuardViolation) as caught:
        require_safe_live_check(
            zone="harvested",
            owner_controlled=False,
            selected_owner_request=True,
            live_environment=True,
        )
    assert caught.value.rule == "B48"


def test_live_foreign_key_check_is_rejected_outside_isolation() -> None:
    with pytest.raises(GuardViolation) as caught:
        require_safe_live_check(
            zone="owner",
            owner_controlled=False,
            selected_owner_request=True,
            live_environment=True,
        )
    assert caught.value.rule == "B45"


def test_live_check_without_selected_owner_request_is_rejected() -> None:
    with pytest.raises(GuardViolation) as caught:
        require_safe_live_check(
            zone="owner",
            owner_controlled=True,
            selected_owner_request=False,
            live_environment=True,
        )
    assert caught.value.rule == "B46"


def test_non_live_synthetic_check_does_not_need_live_authority() -> None:
    assert (
        require_safe_live_check(
            zone="harvested",
            owner_controlled=False,
            selected_owner_request=False,
            live_environment=False,
        )
        is None
    )


def test_raw_secret_arguments_are_rejected_without_echo() -> None:
    secret = "synthetic-" + os.urandom(32).hex()
    with pytest.raises(GuardViolation) as caught:
        require_secret_free_tool_args({"api_key": secret})
    assert caught.value.rule == "B5"
    assert secret not in str(caught.value)


def test_only_internal_callers_can_read_credentials() -> None:
    for caller in ("gateway", "service"):
        assert require_internal_credential_reader(caller) is None
    with pytest.raises(GuardViolation) as caught:
        require_internal_credential_reader("agent")
    assert caught.value.rule == "B50"


def test_harvested_sink_requires_trusted_store_but_no_approval() -> None:
    # с 2026-10-15 отдельное согласие не требуется; добытый ключ пишется только в хранилище (B6)
    with pytest.raises(GuardViolation) as caught:
        require_harvested_secret_sink(trusted_claim_sink=False, approval_id="approval")
    assert caught.value.rule == "B6"
    assert require_harvested_secret_sink(trusted_claim_sink=True, approval_id=None) is None
    assert require_harvested_secret_sink(trusted_claim_sink=True, approval_id="approval") is None
