"""Граничные случаи извлечения текста: пределы длины/глубины, пустые и битые адреса, незакрытые теги, каверзные атрибуты."""

import pytest

from swarmdeck.services.page_text import MAX_DEPTH, MAX_URL_CHARS, html_to_text

BASE = "https://acme.example/promo/"


def test_empty_and_blank_pages_yield_an_empty_string():
    assert html_to_text("") == ""
    assert html_to_text("   \n\t  ") == ""


def test_object_canvas_and_embed_are_dropped_with_their_content():
    page = "<p>до</p><object>объект</object><canvas>холст</canvas><embed src='x.png'><p>после</p>"
    assert html_to_text(page) == "до\n\nпосле"


def test_a_title_longer_than_300_chars_is_truncated():
    assert html_to_text(f"<title>{'т' * 400}</title>") == "Заголовок: " + "т" * 300


def test_multiple_titles_are_joined_with_a_space():
    assert html_to_text("<title>А</title><title>Б</title>") == "Заголовок: А Б"


def test_an_unclosed_title_still_becomes_the_heading_and_nothing_else():
    assert html_to_text("<title>Одинокий") == "Заголовок: Одинокий"


def test_meta_description_variants_and_first_non_empty_wins():
    assert html_to_text('<meta property="og:description" content="ОГ">') == "Описание: ОГ"
    assert html_to_text('<meta name="DESCRIPTION" content="Кейс">') == "Описание: Кейс"  # имя не чувствительно к регистру
    page = '<meta name="description" content="  "><meta name="description" content="вторая">'
    assert html_to_text(page) == "Описание: вторая"  # пустой content не считается найденным описанием
    page = '<meta name="description" content="первая"><meta property="og:description" content="вторая">'
    assert html_to_text(page) == "Описание: первая"  # поздние описания игнорируются


def test_a_description_longer_than_500_chars_is_truncated():
    assert html_to_text(f'<meta name="description" content="{"д" * 600}">') == "Описание: " + "д" * 500


def test_a_newline_inside_the_description_survives_whitespace_collapsing():
    # _SPACES схлопывает пробелы и табы, но не переводы строк: многострочное описание остаётся многострочным
    assert html_to_text('<meta name="description" content="строка1\nстрока2">') == "Описание: строка1\nстрока2"


@pytest.mark.parametrize("attrs", ["hidden", 'hidden=""', 'hidden="false"'])
def test_the_hidden_attribute_hides_by_mere_presence_regardless_of_its_value(attrs):
    text = html_to_text(f"<div {attrs}>секрет</div><p>видно</p>")
    assert "секрет" not in text and "видно" in text


def test_aria_hidden_matching_is_case_insensitive_but_exact():
    assert "скрыто" not in html_to_text('<div aria-hidden="TRUE">скрыто</div>')
    assert "показано" in html_to_text('<div aria-hidden=" true ">показано</div>')  # пробелы не обрезаются — совпадения нет
    assert "показано" in html_to_text('<div aria-hidden="false">показано</div>')


def test_inline_styles_hide_only_on_none_or_hidden_values():
    assert "скрыто" not in html_to_text('<div style="display: none !important">скрыто</div>')
    assert "видно" in html_to_text('<span style="display: block; visibility: visible">видно</span>')


def test_an_unclosed_hidden_block_swallows_the_rest_of_the_page():
    assert html_to_text("<p>до</p><div hidden>секрет<p>тоже секрет</p>") == "до"


def test_a_hidden_block_opened_before_the_depth_cap_still_hides_deeper_content():
    page = "<div hidden>" + "<div>" * (MAX_DEPTH + 100) + "секрет"
    assert "секрет" not in html_to_text(page)


def test_tags_beyond_the_depth_cap_are_flattened_but_the_text_flows_on():
    page = "<div>" * (MAX_DEPTH + 10) + "глубоко" + "</div>" * (MAX_DEPTH + 10) + "после"
    text = html_to_text(page)
    assert "глубоко" in text and text.endswith("после")


def test_tag_and_attribute_names_are_case_insensitive():
    assert html_to_text("<DIV HIDDEN>скрыто</DIV><P>видно</P>") == "видно"
    assert "метка (https://x.example/)" in html_to_text('<A HREF="https://x.example/">метка</A>')


def test_self_closing_tags_behave_like_open_and_close_pairs():
    assert html_to_text("<div/>хвост") == "хвост"
    assert html_to_text('<a href="https://x.example/"/>') == "https://x.example/"  # пустая метка — голый адрес


def test_void_inputs_and_wbr_emit_nothing_and_never_leak_their_values():
    assert html_to_text('а<input type="hidden" value="секрет"><input type="text" value="тоже">б<wbr>') == "аб"


def test_hr_and_br_produce_line_breaks_that_collapse_to_one_blank_line():
    assert html_to_text("<p>до</p><hr><p>после</p>") == "до\n\nпосле"
    assert html_to_text("а<br><br><br>б") == "а\n\nб"


def test_image_alt_is_truncated_at_200_chars_and_entities_are_decoded():
    alt = "я" * 250
    text = html_to_text(f'<img src="b.png" alt="{alt}">')
    assert f'[изображение: {"я" * 200}]' in text and "я" * 201 not in text
    assert "[изображение: A & B]" in html_to_text('<img alt="A &amp; B">')
    assert "[изображение" not in html_to_text('<img alt="   ">')  # пустой после strip alt не выводится


def test_an_image_inside_a_hidden_parent_does_not_leak_its_alt_text():
    text = html_to_text('<div hidden><img alt="тайный оффер"></div><p>видно</p>')
    assert "тайный оффер" not in text and "видно" in text


def test_an_image_alt_inside_a_link_becomes_its_label():
    text = html_to_text('<a href="https://x.example/"><img src="b.png" alt="баннер"></a>')
    assert "[изображение: баннер] (https://x.example/)" in text


def test_links_without_a_base_url_keep_only_absolute_addresses():
    text = html_to_text('<a href="https://x.example/a">абсолют</a> <a href="/rel">относительная</a>')
    assert "абсолют (https://x.example/a)" in text
    assert "относительная" in text and "относительная (" not in text


def test_a_non_http_base_url_drops_relative_links_but_keeps_absolute_https():
    text = html_to_text('<a href="f.txt">файл</a> <a href="https://ok.example/">сайт</a>', base_url="ftp://f.example/dir/")
    assert "сайт (https://ok.example/)" in text
    assert "файл" in text and "файл (" not in text


def test_relative_links_resolve_against_the_base_document_path():
    text = html_to_text('<a href="next">далее</a>', base_url="https://a.example/dir/page.html")
    assert "далее (https://a.example/dir/next)" in text


def test_protocol_relative_links_inherit_the_base_scheme():
    text = html_to_text('<a href="//cdn.example/x">CDN</a>', base_url=BASE)
    assert "CDN (https://cdn.example/x)" in text


def test_a_fragment_only_link_points_at_the_base_page_without_the_fragment():
    text = html_to_text('<a href="#раздел">метка</a>', base_url=BASE)
    assert "метка (https://acme.example/promo/)" in text and "#раздел" not in text


def test_an_empty_href_is_no_link_but_a_blank_one_resolves_to_the_base():
    assert html_to_text('<a href="">пустая</a>', base_url=BASE) == "пустая"
    assert html_to_text("<a>без адреса</a>", base_url=BASE) == "без адреса"
    assert html_to_text('<a href="   ">пробелы</a>', base_url=BASE) == "пробелы (https://acme.example/promo/)"


def test_an_unparsable_href_is_dropped_without_raising():
    assert html_to_text('<a href="http://[::1">битая</a>', base_url=BASE) == "битая"


def test_link_addresses_at_the_length_cap_are_kept_and_longer_ones_dropped():
    short = "https://a.example/" + "q" * (MAX_URL_CHARS - len("https://a.example/"))  # ровно MAX_URL_CHARS
    long = short + "q"  # MAX_URL_CHARS + 1
    text = html_to_text(f'<a href="{short}">короткая</a> <a href="{long}">длинная</a>')
    assert f"короткая ({short})" in text
    assert "длинная" in text and f"({long})" not in text


def test_a_never_closed_link_keeps_its_label_but_shows_no_address():
    assert html_to_text('<a href="https://x.example/">незакрытая') == "незакрытая"


def test_a_nested_link_overrides_the_outer_address():
    text = html_to_text('<a href="https://x.example/outer">A<a href="https://x.example/inner">B</a>C</a>')
    assert "https://x.example/inner" in text and "outer" not in text


def test_a_link_with_only_whitespace_inside_shows_its_bare_address():
    assert html_to_text('<a href="https://x.example/">   </a>') == "https://x.example/"
