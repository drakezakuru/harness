

def test_feed_read_action_is_parsed_with_bounded_fields():
    import pytest

    from swarmdeck.agents.actions import ActionError, FeedRead, parse_action

    action = parse_action('{"action":"feed_read","platform":"telegram","feed_id":null,"query":"кредиты","limit":30}')
    assert isinstance(action, FeedRead) and action.platform == "telegram" and action.query == "кредиты" and action.limit == 30
    with pytest.raises(ActionError):
        parse_action('{"action":"feed_read","limit":50}')
