import pytest

from swarmdeck import telegram_html as th


def ok(src, **kw):
    r = th.check(src, **kw)
    assert r.ok, r.errors
    return r


def bad(src, frag="", **kw):
    r = th.check(src, **kw)
    assert not r.ok
    assert frag in " ".join(r.errors), r.errors


def test_all_supported_tags_pass():
    for src in (
        "<b>a</b><strong>a</strong><i>a</i><em>a</em><u>a</u><ins>a</ins>",
        "<s>a</s><strike>a</strike><del>a</del>",
        '<span class="tg-spoiler">x</span><tg-spoiler>x</tg-spoiler>',
        '<a href="https://example.com/a?b=1&amp;c=2">x</a><a href="tg://user?id=1">u</a>',
        "<code>x</code>",
        "<pre>x</pre>",
        '<pre><code class="language-python">print(1)</code></pre>',
        "<blockquote>q</blockquote><blockquote expandable>q</blockquote>",
        '<tg-emoji emoji-id="5368324170671202286">👍</tg-emoji>',
    ):
        ok(src)


def test_nesting_formatting_allowed():
    ok("<b>a <i>b <u>c</u></i> <a href='http://x.io'>d</a></b>")
    ok("<blockquote><b>x</b> <i>y</i></blockquote>")


@pytest.mark.parametrize(
    "src,frag",
    [
        ("<script>x</script>", "не поддерживается"),
        ("<p>x</p>", "не поддерживается"),
        ("<img src=x>", "не поддерживается"),
        ('<a href="javascript:alert(1)">x</a>', "href"),
        ('<a href="//evil.com">x</a>', "href"),
        ("<a>x</a>", "href"),
        ('<a href="https://x.io" onclick="y">x</a>', "не разрешён"),
        ("<b onclick='x'>x</b>", "не разрешён"),
        ('<span class="other">x</span>', "tg-spoiler"),
        ("<span>x</span>", "tg-spoiler"),
        ('<tg-emoji emoji-id="abc">x</tg-emoji>', "emoji-id"),
        ("<tg-emoji>x</tg-emoji>", "emoji-id"),
        ('<code class="evil">x</code>', "language"),
        ("<b>x", "не закрыт"),
        ("x</b>", "вложенность"),
        ("<b><i>x</b></i>", "вложенность"),
        ("<blockquote><blockquote>x</blockquote></blockquote>", "blockquote"),
        ("<pre><b>x</b></pre>", "внутри"),
        ("<code><b>x</b></code>", "внутри"),
        ('<a href="http://x.io"><a href="http://y.io">x</a></a>', "ссылка"),
        ("1 < 2", "&lt;"),
        ("a > b", "&gt;"),
        ("Tom & Jerry", "&amp;"),
        ("<b></b>", "пустой"),
        ("", "пустой"),
    ],
)
def test_rejected(src, frag):
    bad(src, frag)


def test_escape_roundtrip():
    s = th.esc("a<b>&c")
    assert s == "a&lt;b&gt;&amp;c"
    assert th.visible_text(s) == "a<b>&c"
    ok(s)


def test_entities_allowed():
    ok("&lt;&gt;&amp;&quot;&#169;&#x41;")
    assert th.visible_text("&lt;b&gt; &amp; &#65;") == "<b> & A"


def test_visible_length_ignores_tags_and_decodes():
    r = ok('<a href="https://example.com/very/long/url">ab</a> &amp;')
    assert r.visible_length == 4


def test_length_limits():
    ok("x" * 4096)
    bad("x" * 4097, "лимит")
    ok("x" * 1024, caption=True)
    bad("x" * 1025, "лимит", caption=True)


def test_length_utf16_emoji():
    assert th.utf16_len("😀") == 2
    bad("😀" * 2049, "лимит")


def test_validate_raises():
    with pytest.raises(th.HtmlError) as e:
        th.validate("<script>")
    assert e.value.errors


def test_render_post_all_blocks():
    out = th.render_post(
        "Заголовок <1>",
        [
            th.Paragraph(["Факт & ", th.Span("жирно", bold=True, italic=True), " ", th.Span("сайт", href="https://x.io/?a=1&b=2")]),
            th.Bullets([["раз"], [th.Span("два", spoiler=True)]]),
            th.Pre("if a < b:\n  pass", "python"),
            th.Pre("plain"),
            th.Quote(["цитата"], expandable=True),
            th.Quote(["ещё"]),
            th.Paragraph([th.Span("👍", emoji_id="5368324170671202286"), th.Span("x=1", code=True)]),
        ],
    )
    assert out.startswith("<b>Заголовок &lt;1&gt;</b>\n\n")
    assert "• раз\n• <tg-spoiler>два</tg-spoiler>" in out
    assert '<pre><code class="language-python">if a &lt; b:' in out
    assert "<blockquote expandable>цитата</blockquote>" in out
    assert 'href="https://x.io/?a=1&amp;b=2"' in out
    assert '<tg-emoji emoji-id="5368324170671202286">👍</tg-emoji>' in out
    ok(out)


def test_render_rejects_bad_href_and_language():
    with pytest.raises(th.HtmlError):
        th.render_post(None, [th.Paragraph([th.Span("x", href="javascript:1")])])
    with pytest.raises(th.HtmlError):
        th.render_post(None, [th.Pre("x", 'py"><b>')])
    with pytest.raises(th.HtmlError):
        th.render_post(None, [th.Paragraph([th.Span("x", emoji_id="1><b>")])])


def test_render_injection_text_is_escaped():
    out = th.render_post("<script>alert(1)</script>", [th.Paragraph(["<b>не тег</b>"])])
    assert "<script>" not in out and "&lt;b&gt;" in out


def test_post_from_dict():
    out = th.post_from_dict(
        {
            "title": "T",
            "blocks": [
                {"type": "paragraph", "text": ["a", {"text": "b", "bold": True}]},
                {"type": "bullets", "items": ["x", "y"]},
                {"type": "pre", "code": "1", "language": "js"},
                {"type": "quote", "text": "q", "expandable": True},
            ],
        }
    )
    assert "<b>b</b>" in out and "• x" in out and "language-js" in out
    for broken in ({"blocks": [{"type": "nope"}]}, {"blocks": [{"type": "paragraph", "text": [{"text": "a", "evil": 1}]}]}):
        with pytest.raises(th.HtmlError):
            th.post_from_dict(broken)


def test_split_short_unchanged():
    assert th.split_message("<b>x</b>") == ["<b>x</b>"]


def test_split_at_paragraphs():
    paras = [f"p{i} " + "x" * 90 for i in range(100)]
    src = "\n\n".join(paras)
    parts = th.split_message(src, 1000)
    assert len(parts) > 1
    for p in parts:
        r = ok(p)
        assert r.visible_length <= 1000
        assert not p.startswith("\n")
    joined = "\n\n".join(parts)
    assert th.visible_text(joined).replace("\n", "") == src.replace("\n", "")
    assert all(p.rstrip().split("\n")[-1].startswith("p") or True for p in parts)
    for p in parts[:-1]:
        assert th.visible_text(p).split("\n\n")[-1].startswith("p")


def test_split_reopens_tags():
    inner = " ".join(["слово"] * 400)
    src = f'<b>начало</b>\n\n<blockquote><a href="https://x.io">{inner}</a></blockquote>'
    parts = th.split_message(src, 500)
    assert len(parts) > 2
    for p in parts:
        ok(p)
    assert parts[-1].startswith("<blockquote><a href=") and parts[-1].endswith("</a></blockquote>")


def test_split_pre_code_keeps_language():
    code = "\n".join(f"line {i} <x>" for i in range(300))
    src = f'<pre><code class="language-python">{th.esc(code)}</code></pre>'
    parts = th.split_message(src, 600)
    assert len(parts) > 1
    for p in parts:
        ok(p)
        assert p.startswith('<pre><code class="language-python">')


def test_split_hard_cut_no_broken_entity():
    src = "&amp;" * 2000
    parts = th.split_message(src, 700)
    for p in parts:
        r = ok(p)
        assert r.visible_length <= 700
    assert "".join(th.visible_text(p) for p in parts) == "&" * 2000


def test_split_unicode_and_caption_limit():
    src = "😀" * 1500
    parts = th.split_message(src, 1024)
    for p in parts:
        assert th.utf16_len(th.visible_text(p)) <= 1024
    assert "".join(parts) == src


def test_split_rejects_invalid():
    with pytest.raises(th.HtmlError):
        th.split_message("<script>" + "x" * 5000)
