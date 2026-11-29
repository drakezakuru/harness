import json

import pytest

from swarmdeck.agents.actions import ActionError, TelegramAction, parse_action


@pytest.mark.parametrize(
    "kind",
    [
        "telegram_draft",
        "telegram_media",
        "telegram_chat_context",
        "telegram_status",
        "telegram_sources",
    ],
)
def test_agent_can_use_closed_telegram_action(kind):
    result = parse_action(json.dumps({"action": kind, "payload": {}}))
    assert isinstance(result, TelegramAction)
    assert result.kind == kind


def test_telegram_action_rejects_freeform_shape():
    with pytest.raises(ActionError):
        parse_action('{"action":"telegram_draft","payload":"text"}')
