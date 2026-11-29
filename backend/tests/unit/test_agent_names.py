from swarmdeck.services.agent_names import POOL, _name, _next_name
from swarmdeck.wire.errors import SwarmError


def test_pool_has_requested_starters_and_distinct_playful_names():
    assert POOL[:20] == (
        "Трудяжка", "Милашка", "Залупашка", "Пирожок", "Бублик", "Шнырь", "Ворчун",
        "Хомяк", "Тихоня", "Бегемотик", "Колобок", "Тараканище", "Мурзилка", "Пончик",
        "Хрюндель", "Ёжик", "Кукурузина", "Бармалей", "Лапоть", "Снуппи",
    )
    assert len(POOL) >= 80 and len(POOL) == len(set(POOL))


def test_names_cycle_through_pool_then_gain_a_never_reused_suffix():
    assert _next_name(set()) == POOL[0]
    used = set(POOL)
    assert _next_name(used) == f"{POOL[0]}-2"
    used.update(f"{name}-2" for name in POOL)
    assert _next_name(used) == f"{POOL[0]}-3"


def test_rename_name_is_trimmed_and_control_characters_are_rejected():
    assert _name("  Новый агент  ") == "Новый агент"
    try:
        _name("нельзя\nтак")
    except SwarmError:
        pass
    else:
        raise AssertionError("control characters must be rejected")
