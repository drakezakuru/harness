"""Тесты проверки сервисов: живость, стабильность сбоев, ведомость."""


from swarmdeck.services import service_check as sc


def test_report_markdown_has_all_sections():
    r = sc.Report(period="2026-10-17T00:00:00Z", checked=5)
    md = r.as_markdown()
    for section in ("ВЕДОМОСТЬ СЕРВИСОВ", "ПЕРИОД:", "ЧТО ПРОВЕРЕНО:", "НАХОДКИ:", "ДЕЙСТВИЯ:"):
        assert section in md


def test_report_lists_failures():
    r = sc.Report(period="now", checked=1)
    r.failures.append(sc.ServiceResult("dashscope2api", False, "порт 12044: refused", "bridge"))
    md = r.as_markdown()
    assert "dashscope2api" in md and "refused" in md


def test_stable_failures_needs_threshold():
    r = sc.Report(period="now", checked=1)
    f = sc.ServiceResult("x", False, "down")
    r.failures.append(f)
    # первый раз — не алертим
    stable, counts = sc.stable_failures(r, {})
    assert stable == [] and counts["x"] == 1
    # второй раз — алертим
    stable, counts = sc.stable_failures(r, counts)
    assert len(stable) == 1 and counts["x"] == 2


def test_recovery_resets_counter():
    r = sc.Report(period="now", checked=1)
    stable, counts = sc.stable_failures(r, {"x": 3})
    assert stable == [] and "x" not in counts


def test_http_alive_treats_4xx_as_alive(monkeypatch):
    class Resp:
        status = 404
        def __enter__(self): return self
        def __exit__(self, *a): return False
    import urllib.error
    def boom(url, timeout):
        raise urllib.error.HTTPError(url, 404, "nf", {}, None)
    monkeypatch.setattr(sc.urllib.request, "urlopen", boom)
    ok, detail = sc._http_alive(12040, "/health")
    assert ok and "404" in detail


def test_file_fresh_detects_missing(tmp_path):
    ok, detail = sc._file_fresh(str(tmp_path / "nope"), 60)
    assert not ok and "нет" in detail
