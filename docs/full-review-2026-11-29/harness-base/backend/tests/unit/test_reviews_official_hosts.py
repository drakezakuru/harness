"""official_hosts: хосты официальных источников из строки «Источники, официальные:» итогового отчёта (без БД)."""

from swarmdeck.services.reviews import official_hosts


def test_no_official_sources_line_returns_empty():
    assert official_hosts("") == []
    summary = "Что сделать, чтобы получить:\n1. шаг\n\nИсточники, сторонние: https://blog.example.com"
    assert official_hosts(summary) == []


def test_none_after_colon_returns_empty():
    assert official_hosts("Источники, официальные: нет") == []
    assert official_hosts("Источники, официальные:  нет  \nИсточники, сторонние: https://a.example.com") == []
    assert official_hosts("Источники, официальные:\nИсточники, сторонние: https://a.example.com") == []


def test_hosts_are_lowercase_without_port_and_userinfo():
    summary = "Источники, официальные: https://User:Pass@Example.COM:8443/pricing?x=1, http://docs.example.org:8080"
    assert official_hosts(summary) == ["example.com", "docs.example.org"]


def test_duplicates_collapse_keeping_first_seen_order():
    summary = (
        "Источники, официальные: https://b.example.com/a, https://a.example.com, "
        "https://B.Example.com:443/b, https://a.example.com/page"
    )
    assert official_hosts(summary) == ["b.example.com", "a.example.com"]


def test_bare_hosts_in_full_report_and_other_line_ignored():
    summary = (
        "Что это: тариф\n\nЧто сделать, чтобы получить:\n1. шаг\n\n"
        "Источники, официальные: example.com, https://docs.example.org:444/x\n"
        "Источники, сторонние: https://blog.example.net"
    )
    assert official_hosts(summary) == ["example.com", "docs.example.org"]


def test_stray_none_token_among_urls_is_not_a_host():
    assert official_hosts("Источники, официальные: нет, https://a.example.com") == ["a.example.com"]


def test_first_official_line_wins_and_marker_mid_line_ignored():
    summary = "Источники, официальные: https://one.example.com\nИсточники, официальные: https://two.example.com"
    assert official_hosts(summary) == ["one.example.com"]
    assert official_hosts("см. также: Источники, официальные: https://mid.example.com") == []
