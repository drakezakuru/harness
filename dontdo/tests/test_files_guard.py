import pytest

from dontdo.guards.files import download_headers


@pytest.mark.parametrize("media_type", ["text/html", "image/svg+xml", "text/markdown"])
def test_untrusted_documents_are_downloads(media_type):
    headers = download_headers("<report>.html", media_type)
    assert headers["Content-Disposition"].startswith("attachment;")
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Content-Security-Policy"] == "default-src 'none'; sandbox"
    assert headers["Content-Type"] == "text/plain; charset=utf-8"


def test_unknown_content_is_plain_text_and_not_cached():
    headers = download_headers("file.bin", "application/x-unknown")
    assert headers["Content-Type"] == "text/plain; charset=utf-8"
    assert headers["Cache-Control"] == "no-store"


def test_secret_like_filename_is_rejected_without_echo():
    from dontdo.guards.base import GuardViolation

    with pytest.raises(GuardViolation) as caught:
        download_headers("api_key=" + "syntheticsecret000000.txt", "text/plain")
    assert "syntheticsecret" not in str(caught.value)
