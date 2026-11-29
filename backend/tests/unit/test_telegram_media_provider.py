"""MuseMediaProvider, square_png и render_emoji без сети и БД."""

import base64
import io

import pytest
from PIL import Image

from swarmdeck.services.telegram_media import (
    MAX_MEDIA_BYTES,
    MuseMediaProvider,
    render_emoji,
    square_png,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError


class Resp:
    def __init__(self, payload, fail=False):
        self.payload, self.fail = payload, fail

    def raise_for_status(self):
        if self.fail:
            raise RuntimeError("500")

    def json(self):
        return self.payload


class Client:
    def __init__(self, resp):
        self.resp, self.calls = resp, []

    async def post(self, path, json):
        self.calls.append((path, json))
        return self.resp


def ok(data: bytes):
    return Resp({"data": [{"b64_json": base64.b64encode(data).decode()}]})


def png(width, height):
    buf = io.BytesIO()
    Image.new("RGB", (width, height), "red").save(buf, format="PNG")
    return buf.getvalue()


async def test_quote_returns_price_or_none():
    provider = MuseMediaProvider(Client(None), {"image": "0.1"})
    assert await provider.quote("image", "x") == "0.1"
    assert await provider.quote("video", "x") is None


@pytest.mark.parametrize(
    ("kind", "path", "body", "mime"),
    [
        ("image", "/images/generations", {"prompt": "p", "n": 1}, "image/png"),
        ("video", "/videos/generations", {"prompt": "p", "clips": 1}, "video/mp4"),
        ("voice", "/audio/speech", {"input": "p", "json": True}, "audio/mpeg"),
        ("emoji", "/images/generations", {"prompt": "p", "n": 1}, "image/png"),
    ],
)
async def test_generate_maps_kind_to_path_body_and_mime(kind, path, body, mime):
    client = Client(ok(b"data"))
    result = await MuseMediaProvider(client, {}).generate(kind, "p")
    assert client.calls == [(path, body)]
    assert (result.content, result.mime_type) == (b"data", mime)


@pytest.mark.parametrize(
    "resp",
    [
        Resp({}, fail=True),
        Resp({"data": []}),
        Resp({"data": [{"b64_json": 5}]}),
        Resp({"data": [{"b64_json": "!!не base64!!"}]}),
        Resp({"data": [{"b64_json": "A" * (MAX_MEDIA_BYTES * 2 + 1)}]}),
    ],
)
async def test_generate_provider_failures_become_dependency_unavailable(resp):
    with pytest.raises(SwarmError) as info:
        await MuseMediaProvider(Client(resp), {}).generate("image", "p")
    assert info.value.code == ErrorCode.dependency_unavailable


def test_square_png_center_crops_to_requested_size():
    out = Image.open(io.BytesIO(square_png(png(40, 20), 16)))
    assert out.size == (16, 16) and out.format == "PNG"


@pytest.mark.parametrize("size", [0, 1025])
def test_square_png_rejects_bad_size(size):
    with pytest.raises(SwarmError) as info:
        square_png(png(4, 4), size)
    assert info.value.code == ErrorCode.payload_too_large


def test_square_png_rejects_oversized_bytes_and_pixels():
    with pytest.raises(SwarmError):
        square_png(b"0" * (MAX_MEDIA_BYTES + 1))
    old = Image.MAX_IMAGE_PIXELS
    try:
        with pytest.raises(SwarmError) as info:
            square_png(png(4001, 4001))
        assert info.value.code == ErrorCode.payload_too_large
    finally:
        Image.MAX_IMAGE_PIXELS = old


@pytest.mark.parametrize("name", ["terminal", "check", "cross", "braces", "slash"])
def test_render_emoji_known_names_are_deterministic_pngs(name):
    first = render_emoji(name)
    assert first == render_emoji(name)
    assert Image.open(io.BytesIO(first)).size == (100, 100)


def test_render_emoji_unknown_name_is_unsupported():
    with pytest.raises(SwarmError) as info:
        render_emoji("нет")
    assert info.value.code == ErrorCode.unsupported_feature
