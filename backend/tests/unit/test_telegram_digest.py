from swarmdeck.services.telegram_digest import GOAL_TEMPLATE, build_digest, channel_report


def test_card_posts_are_kept_now_and_only_off_topic_is_dropped():
    # канон 2026-10-15: посты про карты/BIN собираются, отбрасывается только «не по теме»
    posts = [
        ("A", "Free API key for Gemini: https://aistudio.google.com/app/apikey бесплатно"),
        ("B", "B!N: 425881 CVV: Random Free trial active"),
        ("B", "Live Cards free trials via google pay api"),
        ("C", "Погода сегодня хорошая"),
        ("A", "Free API key for Gemini: https://aistudio.google.com/app/apikey бесплатно"),
        ("D", "номер 4111 1111 1111 1111 trial"),
    ]
    text, stats = build_digest(posts)
    assert stats == {"seen": 6, "dropped_card": 0, "dropped_abuse": 0, "off_topic": 1, "duplicate": 1, "kept": 4}
    assert "aistudio.google.com" in text and "425881" in text and "4111" in text


def test_limit_and_template():
    posts = [("A", f"free api credits provider{i} " + "x" * 200) for i in range(100)]
    text, stats = build_digest(posts, max_chars=1000)
    assert len(text) <= 1000 and stats["kept"] < 100
    assert "канон 2026-10-15" in GOAL_TEMPLATE


def test_abuse_posts_are_kept_now():
    text, stats = build_digest([("A", "Бесплатный API: быстрый абуз на несколько аккаунтов"), ("A", "Free API credits from provider, official docs")])
    assert stats["dropped_abuse"] == 0 and stats["kept"] == 2


def test_bins_in_russian_are_kept_now():
    _, stats = build_digest([("A", "free api trial по бинам не проходит")])
    assert stats["dropped_abuse"] == 0 and stats["kept"] == 1


POSTS = [
    ("A", "Бесплатные кредиты OpenAI https://example.com/a"),
    ("A", "погода сегодня хорошая"),
    ("A", "cvv live cards дёшево"),
    ("B", "Free API credits Groq https://example.com/b"),
    ("B", "Free API credits Groq https://example.com/b"),
    ("C", "быстрый абуз на несколько аккаунтов"),
    ("C", "обычная болтовня"),
]


def test_per_channel_counters_add_up_to_the_global_ones_and_the_global_shape_is_unchanged():
    channels: dict = {}
    text, stats = build_digest(POSTS, channels=channels)
    plain_text, plain_stats = build_digest(POSTS)
    assert (text, stats) == (plain_text, plain_stats)  # необязательный параметр ничего не меняет в результате
    for key in stats:
        assert sum(item[key] for item in channels.values()) == stats[key], key
    assert channels["A"] == {"seen": 3, "dropped_card": 0, "dropped_abuse": 0, "off_topic": 1, "duplicate": 0, "kept": 2}
    assert channels["B"] == {"seen": 2, "dropped_card": 0, "dropped_abuse": 0, "off_topic": 0, "duplicate": 1, "kept": 1}
    assert channels["C"] == {"seen": 2, "dropped_card": 0, "dropped_abuse": 0, "off_topic": 1, "duplicate": 0, "kept": 1}


def test_the_report_gives_the_filtered_share_per_channel_and_lists_the_noisiest_first():
    channels: dict = {}
    build_digest(POSTS, channels=channels)
    report = channel_report(channels)
    assert [item["channel"] for item in report] == ["C", "A", "B"]
    by_name = {item["channel"]: item for item in report}
    assert (by_name["C"]["filtered"], by_name["C"]["filtered_share"]) == (1, 0.5)
    assert (by_name["A"]["filtered"], by_name["A"]["filtered_share"]) == (1, 0.33)
    assert (by_name["B"]["filtered"], by_name["B"]["filtered_share"]) == (0, 0.0)  # дубль — не «отброшено фильтром»
    assert by_name["B"]["duplicate"] == 1


def test_the_report_of_nothing_is_empty_and_a_channel_without_posts_has_a_zero_share():
    assert channel_report({}) == []
    zero = {"seen": 0, "dropped_card": 0, "dropped_abuse": 0, "off_topic": 0, "duplicate": 0, "kept": 0}
    assert channel_report({"X": zero})[0]["filtered_share"] == 0.0


def test_ties_are_ordered_by_volume_then_name_so_the_output_is_stable():
    row = {"seen": 4, "dropped_card": 1, "dropped_abuse": 0, "off_topic": 0, "duplicate": 0, "kept": 3}
    big = {**row, "seen": 8, "dropped_card": 2, "kept": 6}
    report = channel_report({"б": row, "а": row, "в": big})
    assert [item["channel"] for item in report] == ["в", "а", "б"]


def test_the_channels_dictionary_is_filled_even_when_the_digest_stops_at_the_size_limit():
    channels: dict = {}
    many = [("A", f"Бесплатные кредиты провайдера номер {n} " + "я" * 200) for n in range(100)]
    _, stats = build_digest(many, max_chars=800, channels=channels)
    assert channels["A"]["seen"] == stats["seen"] and channels["A"]["kept"] == stats["kept"] and stats["kept"] < 100
