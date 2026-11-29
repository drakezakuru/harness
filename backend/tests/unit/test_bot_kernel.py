"""Ядро бота без сети (AC08-01…07, 17, 18, 19): доступ, подписанный callback_data, HTML-безопасный вывод."""

import base64
import uuid
from datetime import date

import pytest

from swarmdeck.bot import callbacks as cb
from swarmdeck.bot.access import BotSettings, Incoming, StrangerLedger, Verdict, authorize
from swarmdeck.bot.render import Button, chunk, esc, mask_secret, safe_label, safe_url, url_button

KEY = b"synthetic-bot-signing-key-0123456789"
OWNER_CHAT, OWNER = 5001, 7001
SETTINGS = BotSettings(owner_user_id=OWNER, owner_chat_id=OWNER_CHAT)
NOW = 1_800_000_000.0


def token(**kw) -> str:
    values = {"action": cb.Action.task_pause, "menu_id": 11, "revision": 3, "expires_at_min": 0, "target": uuid.UUID(int=5)}
    values.update(kw)
    return cb.encode(cb.Callback(**values), key=KEY, chat_id=OWNER_CHAT)


def reason(data, **kw) -> cb.Rejection:
    with pytest.raises(cb.CallbackRejected) as caught:
        cb.decode(data, key=KEY, chat_id=kw.pop("chat_id", OWNER_CHAT), now=NOW, **kw)
    return caught.value.reason


# ---- callback_data -----------------------------------------------------------------------------------


def test_a_token_round_trips_and_stays_within_the_64_byte_bot_api_limit():
    original = cb.Callback(cb.Action.finding_favorite, menu_id=2**32 - 1, revision=2**32 - 1, expires_at_min=2**32 - 1, target=uuid.uuid4())
    data = cb.encode(original, key=KEY, chat_id=-1001234567890)  # самый длинный случай: все поля максимальны, чат — супергруппа
    assert len(data.encode()) <= cb.MAX_BYTES and len(data) == 51
    assert cb.decode(data, key=KEY, chat_id=-1001234567890, now=0) == original
    nothing = cb.Callback(cb.Action.noop)
    assert cb.decode(cb.encode(nothing, key=KEY, chat_id=1), key=KEY, chat_id=1, now=NOW) == nothing  # цель и срок необязательны


def test_every_action_fits_and_the_token_carries_no_readable_text():
    for action in cb.Action:
        data = token(action=action)
        assert len(data) <= cb.MAX_BYTES and data.isascii()
        assert "task" not in data and "cancel" not in data  # смысл действия — только в числовом коде


def test_a_forged_or_foreign_token_is_rejected_by_signature_and_chat_binding():
    good = token()
    raw = bytearray(base64.urlsafe_b64decode(good + "="))
    for index in (2, 12, len(raw) - 1):  # правка нагрузки или подписи
        broken = bytearray(raw)
        broken[index] ^= 0x01
        assert reason(base64.urlsafe_b64encode(bytes(broken)).rstrip(b"=").decode()) is cb.Rejection.bad_signature
    assert reason(good, chat_id=OWNER_CHAT + 1) is cb.Rejection.bad_signature  # кнопка из другого чата
    other_key = cb.encode(cb.Callback(cb.Action.noop), key=b"another-key-another-key-another!!", chat_id=OWNER_CHAT)
    assert reason(other_key) is cb.Rejection.bad_signature
    forged = cb.Callback(cb.Action.system_stop_confirm)  # право на опасное действие чужой подписью не получить
    assert reason(cb.encode(forged, key=b"x" * 32, chat_id=OWNER_CHAT)) is cb.Rejection.bad_signature


@pytest.mark.parametrize("data", ["", "x", "!!!", "а" * 10, "A" * 200, "=" * 51])
def test_malformed_input_is_rejected_without_exceptions_leaking(data):
    assert reason(data) is cb.Rejection.malformed
    assert reason(None) is cb.Rejection.malformed  # type: ignore[arg-type]


def test_unknown_version_and_unknown_action_are_safe_refusals():
    body = bytearray(base64.urlsafe_b64decode(token() + "="))
    future = bytearray(body)
    future[0] = 2
    assert reason(base64.urlsafe_b64encode(bytes(future)).rstrip(b"=").decode()) is cb.Rejection.unknown_version
    # неизвестное действие, но с верной подписью (старый бот после смены списка действий): отказ, а не падение
    unknown = bytearray(body[:-8])
    unknown[1] = 200
    signed = bytes(unknown) + cb._tag(KEY, bytes(unknown), OWNER_CHAT)
    assert reason(base64.urlsafe_b64encode(signed).rstrip(b"=").decode()) is cb.Rejection.unknown_action


def test_ttl_expires_the_button_and_a_missing_ttl_never_does():
    short = token(expires_at_min=cb.expiry(5, now=NOW))
    assert cb.decode(short, key=KEY, chat_id=OWNER_CHAT, now=NOW + 4 * 60).action is cb.Action.task_pause
    with pytest.raises(cb.CallbackRejected) as caught:
        cb.decode(short, key=KEY, chat_id=OWNER_CHAT, now=NOW + 7 * 60)
    assert caught.value.reason is cb.Rejection.expired
    assert cb.decode(token(), key=KEY, chat_id=OWNER_CHAT, now=NOW + 10**9).action is cb.Action.task_pause
    with pytest.raises(ValueError):
        cb.expiry(0)


def test_stale_screens_are_detected_by_menu_instance_and_revision():
    pressed = cb.decode(token(menu_id=11, revision=3), key=KEY, chat_id=OWNER_CHAT, now=NOW)
    assert cb.is_current(pressed, active_menu_id=11, current_revision=3)
    assert cb.is_current(pressed, active_menu_id=11)  # ревизия не важна
    assert not cb.is_current(pressed, active_menu_id=12, current_revision=3)  # более свежий экран не перезаписан старым
    assert not cb.is_current(pressed, active_menu_id=11, current_revision=4)  # цель изменилась после показа экрана


def test_the_command_id_comes_from_the_button_so_a_double_press_is_one_command():
    data = token()
    first = cb.command_id(OWNER_CHAT, data)
    again = cb.command_id(OWNER_CHAT, data)  # другой callback_query.id, та же кнопка
    assert first == again
    assert cb.command_id(OWNER_CHAT, token(action=cb.Action.task_cancel)) != first  # другая кнопка — другая команда
    assert cb.command_id(OWNER_CHAT + 1, data) != first
    assert cb.update_command_id(9001) == cb.update_command_id(9001) != cb.update_command_id(9002)  # повторная доставка update


@pytest.mark.parametrize("bad", [{"menu_id": -1}, {"revision": 2**32}, {"expires_at_min": 2**40}])
def test_encoding_refuses_values_that_do_not_fit(bad):
    with pytest.raises(ValueError):
        token(**bad)
    with pytest.raises(ValueError):
        cb.encode(cb.Callback(cb.Action.noop), key=b"short", chat_id=1)


# ---- доступ ------------------------------------------------------------------------------------------


def update(**kw) -> Incoming:
    values = {"update_id": 1, "kind": "message", "chat_id": OWNER_CHAT, "chat_type": "private", "user_id": OWNER}
    values.update(kw)
    return Incoming(**values)


@pytest.mark.parametrize(
    ("changes", "verdict"),
    [
        ({}, Verdict.owner),
        ({"kind": "callback_query"}, Verdict.owner),
        ({"user_id": OWNER + 1}, Verdict.silent),  # чужой в личке — тишина
        ({"chat_id": OWNER_CHAT + 1}, Verdict.silent),  # владелец, но не в настроенном чате
        ({"chat_type": "group", "chat_id": -100, "user_id": OWNER}, Verdict.refuse),  # группа: даже владельцу — отказ
        ({"chat_type": "supergroup", "chat_id": -1001, "user_id": 999}, Verdict.refuse),  # админ разрешённой группы
        ({"sender_chat_id": -100777}, Verdict.silent),  # сообщение от имени канала/чата
        ({"is_anonymous_admin": True}, Verdict.silent),
        ({"is_bot": True}, Verdict.silent),
        ({"kind": "channel_post", "chat_type": "channel"}, Verdict.silent),
        ({"kind": "edited_message"}, Verdict.silent),  # правка не исполняется как новая команда
        ({"kind": "other"}, Verdict.silent),
        ({"user_id": None}, Verdict.silent),
        ({"chat_id": None}, Verdict.silent),
        ({"chat_type": None}, Verdict.silent),
        ({"chat_type": "channel"}, Verdict.silent),
    ],
)
def test_only_the_configured_owner_in_the_configured_private_chat_is_trusted(changes, verdict):
    assert authorize(update(**changes), SETTINGS) is verdict


def test_the_first_stranger_of_a_day_makes_one_audit_record_and_ids_are_not_kept():
    ledger = StrangerLedger()
    assert ledger.record(date(2026, 10, 9)) is True
    assert ledger.record(date(2026, 10, 9)) is False and ledger.record(date(2026, 10, 9)) is False
    assert ledger.record(date(2026, 10, 10)) is True
    assert ledger.counts == {date(2026, 10, 9): 3, date(2026, 10, 10): 1}  # только счётчики


# ---- вывод -------------------------------------------------------------------------------------------


def test_dynamic_text_is_escaped_and_control_characters_are_dropped():
    assert esc("<b onclick=x>&</b>") == "&lt;b onclick=x&gt;&amp;&lt;/b&gt;"
    assert esc("a\x00b\x1fc\x7fd") == "abcd" and esc("перенос\nи\tтаб") == "перенос\nи\tтаб"
    assert esc("Acme\u202eevil\u2066x\u2069\u200f") == "Acmeevilx"  # bidi не переставляет буквы в названии
    assert esc("&lt;") == "&amp;lt;"  # уже экранированное не считается доверенным


@pytest.mark.parametrize("bad", ["javascript:alert(1)", "data:text/html,<b>", "file:///etc/passwd", "tg://resolve?domain=x",
                                 "ftp://acme.example/", "https:///nohost", "http://", "//acme.example", "", "not a url"])
def test_only_plain_http_links_become_buttons(bad):
    assert safe_url(bad) is None and url_button("Открыть", bad) is None


def test_links_lose_credentials_and_fragments():
    assert safe_url("HTTPS://user:pass@Acme.Example:8443/free?plan=pro#frag") == "https://acme.example:8443/free?plan=pro"
    assert url_button("Открыть", "https://acme.example/free").url == "https://acme.example/free"


def test_buttons_are_validated():
    assert Button("Пауза", callback_data=token()).callback_data == token()
    for bad in (
        {"text": "x"},  # ни callback_data, ни url
        {"text": "x", "callback_data": token(), "url": "https://acme.example/"},  # оба
        {"text": "", "callback_data": token()},
        {"text": "т" * 65, "callback_data": token()},
        {"text": "x", "callback_data": "a" * 65},
        {"text": "x", "callback_data": "я" * 33},  # 66 байт UTF-8
        {"text": "x", "url": "javascript:1"},
        {"text": "x", "url": "https://user:pass@acme.example/"},
    ):
        with pytest.raises(ValueError):
            Button(**bad)


def test_long_text_is_split_into_escaped_parts_within_the_limit_without_breaking_entities():
    line = "<тег> & " * 40  # после экранирования строка заметно длиннее исходной
    text = "\n".join([line] * 30 + ["хвост"])
    parts = chunk(text, limit=300)
    assert all(len(p) <= 300 for p in parts) and len(parts) > 3
    for part in parts:
        assert "<" not in part.replace("&lt;", "").replace("&gt;", "")  # в частях нет живых тегов
        assert not part.endswith("&") and not part.endswith("&am") and not part.endswith("&lt")
    import html

    assert "".join(html.unescape(p) for p in parts).replace("\n", "") == text.replace("\n", "")  # ничего не потеряно


def test_a_single_endless_line_is_cut_on_entity_boundaries():
    parts = chunk("&" * 1000, limit=100)
    assert all(len(p) <= 100 for p in parts) and "".join(parts) == "&amp;" * 1000
    assert all(p.endswith(";") for p in parts)  # ни одного обрубка вида `&am`
    assert chunk("") == [""] and chunk("коротко") == ["коротко"]
    with pytest.raises(ValueError):
        chunk("x", limit=4)


def test_secrets_are_never_shown_in_full():
    key = "sk-" + "a1b2c3d4e5f6g7h8"  # синтетический образец
    masked = mask_secret(key)
    assert masked == "••••g7h8" and key not in masked
    assert mask_secret("short") == mask_secret("tiny") == "••••••••"  # длина короткого секрета не раскрывается
    assert mask_secret("") == "••••••••"
    label = safe_label("<openai>", "1234567890abcdef")
    assert label == "&lt;openai&gt; · 12345678" and key not in label
