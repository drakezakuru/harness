"""B44: политика URL и IP для обычного fetch — чистые функции, без сети."""

import ipaddress

import pytest

from dontdo.guards import network as net
from dontdo.guards.base import GuardViolation


def target(url: str, **kw) -> net.FetchTarget:
    return net.parse_fetch_url(url, **kw)


def test_accepts_plain_http_and_https_with_default_ports():
    t = target("http://Example.com/a?b=1")
    assert (t.scheme, t.host, t.port, t.path_query, t.is_ip_literal) == ("http", "example.com", 80, "/a?b=1", False)
    assert target("https://example.com:443").path_query == "/"
    assert target("https://example.com./x").host == "example.com"
    assert target("https://пример.рф/").host == "xn--e1afmkfd.xn--p1ai"
    literal = target("https://[2001:4860:4860::8888]/x")
    assert literal.is_ip_literal and literal.host == "2001:4860:4860::8888"
    assert target("http://example.com:8080/", allowed_ports=(80, 8080)).port == 8080


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd", "ftp://example.com/", "gopher://example.com/", "javascript:alert(1)",
        "data:text/plain,x", "//example.com/", "example.com/path", "", None,
        "http://user:pw@example.com/", "http://example.com@evil.example/",
        "http://example.com:22/", "http://example.com:6379/", "https://example.com:8443/",
        "http://2130706433/", "http://0x7f.0.0.1/", "http://017700000001/", "http://127.1/",
        "http://1.2.3.4.5/", "http://example.123/", "http://abc.def/",
        "http://exa mple.com/", "http://example.com/\r\nHost: evil", "http://example.com\\@evil.example/",
        "http://" + "a" * 3000 + ".example/",
    ],
)
def test_malformed_ambiguous_and_non_http_urls_are_denied(url):
    with pytest.raises(GuardViolation) as caught:
        target(url)
    assert caught.value.rule == "B38" and caught.value.code == "forbidden"


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1", "127.1.2.3", "10.0.0.1", "172.16.5.5", "192.168.1.1", "169.254.169.254",
        "169.254.1.1", "0.0.0.0", "255.255.255.255", "224.0.0.1", "100.64.0.1", "100.100.100.200",
        "192.0.2.1", "::1", "::", "fe80::1", "fc00::1", "fd00:ec2::254", "ff02::1",
        "::ffff:127.0.0.1", "::ffff:7f00:1", "::ffff:10.0.0.1", "64:ff9b::7f00:1",
        "2002:7f00:1::", "2001:0:4136:e378:8000:63bf:80ff:fffe", "::7f00:1",
    ],
)
def test_internal_special_and_embedded_addresses_are_forbidden(address):
    assert net.classify_ip(ipaddress.ip_address(address)) is not None


@pytest.mark.parametrize(
    "address", ["93.184.216.34", "8.8.8.8", "1.1.1.1", "2606:4700:4700::1111", "2001:4860:4860::8888"]
)
def test_public_addresses_pass(address):
    assert net.classify_ip(ipaddress.ip_address(address)) is None


def test_own_networks_are_denied_even_when_publicly_routable():
    own = [ipaddress.ip_network("8.8.8.0/24")]
    assert net.classify_ip(ipaddress.ip_address("8.8.8.8"), own) == "internal_network"
    assert net.classify_ip(ipaddress.ip_address("8.8.4.4"), own) is None


def test_whole_resolution_set_is_checked_and_uncertainty_denies():
    assert [str(i) for i in net.validate_resolution(["93.184.216.34", "2606:4700:4700::1111"])] == [
        "93.184.216.34", "2606:4700:4700::1111",
    ]
    for bad in (["93.184.216.34", "10.0.0.1"], ["93.184.216.34", "::1"], [], ["not-an-address"], ["93.184.216.34", "x"]):
        with pytest.raises(GuardViolation) as caught:
            net.validate_resolution(bad)
        assert caught.value.rule == "B38"


def test_credentials_are_dropped_on_cross_origin_only():
    headers = {"Authorization": "x", "cookie": "y", "Proxy-Authorization": "z", "X-Trace": "1"}
    a, same_site_port = ("https", "a.example", 443), ("https", "a.example", 8443)
    assert net.strip_cross_origin_credentials(headers, a, a) == headers
    for other in (("https", "b.example", 443), ("http", "a.example", 80), same_site_port):
        assert net.strip_cross_origin_credentials(headers, a, other) == {"X-Trace": "1"}


def test_audit_url_hides_userinfo_query_values_fragments_and_token_segments():
    url = "https://user:pw@example.com:8443/path/ABCDEFGHIJKLMNOPQRSTUVWXYZ012345/x?token=abc&b=2#frag"
    safe = net.safe_audit_url(url)
    assert safe == "https://example.com:8443/path/…/x?…"
    assert not {"user", "pw", "token", "frag"} & set(safe.replace("/", " ").replace(":", " ").split())
    assert net.safe_audit_url("http://[2001:db8::1]/a") == "http://[2001:db8::1]/a"
    assert net.safe_audit_url("http://[::1") == "…invalid-url…"


def test_bridge_url_only_loopback_from_owner_list() -> None:
    from dontdo.guards.network import allowed_bridge_url

    env = {"SWARMDECK_BRIDGE_URLS": "http://127.0.0.1:12037/v1, http://10.0.0.5:12038/v1, http://127.0.0.1:8000/v1"}
    assert allowed_bridge_url("http://127.0.0.1:12037/v1", env)
    assert allowed_bridge_url("http://127.0.0.1:12037/v1/", env)
    assert not allowed_bridge_url("http://127.0.0.1:12037/other", env)
    assert not allowed_bridge_url("http://127.0.0.1:12038/v1", env)
    assert not allowed_bridge_url("http://10.0.0.5:12038/v1", env)
    assert not allowed_bridge_url("http://127.0.0.1:8000/v1", env)
    assert not allowed_bridge_url("http://127.0.0.1:12037/v1", {})


def test_search_url_is_exact_configured_loopback_only() -> None:
    from dontdo.guards.network import allowed_search_url

    env = {"SWARMDECK_SEARCH_URL": "http://127.0.0.1:12041"}
    assert allowed_search_url("http://127.0.0.1:12041", env)
    assert allowed_search_url("http://127.0.0.1:12041/", env)
    assert not allowed_search_url("http://127.0.0.1:12042", env)
    assert not allowed_search_url("http://localhost:12041", env)
    assert not allowed_search_url("http://0.0.0.0:12041", env)
    assert not allowed_search_url("http://user@127.0.0.1:12041", env)
    assert not allowed_search_url("http://127.0.0.1:0", {"SWARMDECK_SEARCH_URL": "http://127.0.0.1:0"})
    assert not allowed_search_url("http://127.0.0.1:12041/path", env)
    assert not allowed_search_url("http://127.0.0.1:12041?q=private", env)
    assert not allowed_search_url("http://127.0.0.1:12041?", {"SWARMDECK_SEARCH_URL": "http://127.0.0.1:12041?"})
    assert not allowed_search_url("http://127.0.0.1:12041#", {"SWARMDECK_SEARCH_URL": "http://127.0.0.1:12041#"})
    assert not allowed_search_url("http://127.0.0.1:12041", {})


@pytest.mark.parametrize("url", [
    "http://api.parallel.ai", "https://api.parallel.ai:8443", "https://u:p@api.parallel.ai", "https://api.parallel.ai?x=1",
    "https://api.parallel.ai#f", "https://127.0.0.1", "https://localhost", "https://intranet", "https://db.internal", "https://[::1]", "",
])
def test_registry_host_denies_non_public_or_non_https_tool_addresses(url):
    with pytest.raises(GuardViolation):
        net.registry_host(url)


def test_registry_host_derives_the_lowercase_hostname_and_matches_only_registered_hosts():
    assert net.registry_host("https://API.Parallel.ai:443/") == "api.parallel.ai"
    assert net.allowed_registry_url("https://api.x.com/2/tweets/search/recent", ["api.x.com"])
    assert not net.allowed_registry_url("https://api.x.com.evil.example/", ["api.x.com"])
