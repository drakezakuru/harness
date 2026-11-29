"""apimail (drakezakuru.com) — catch-all ящик, чтение через admin API.

GET {MAIL_BASE}/admin/mails?address=<addr>&limit=N&offset=0
  Headers: x-admin-auth: <key>, User-Agent: curl/8.5.0
  Ответ: {"results": [{"id", "raw" (MIME), ...}]}

Пароль ящика не нужен: любой адрес @drakezakuru.com принимается, читаем админкой.
"""
import email as email_module
import email.utils
import random
import re
import string
import time

import requests

from . import config

CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")


def parse_code_from_raw(raw, sender_hint="deepseek", since_ts=None):
    """Разобрать MIME письма → (code, subject); code=None, если кода нет.

    Шестизначный код ищется в text/plain|text/html; sender_hint фильтрует
    письма по From+Subject; since_ts отсекает письма старее (Date - 60s).
    """
    msg = email_module.message_from_string(raw or "")
    subj = str(email_module.header.make_header(
        email_module.header.decode_header(msg.get("Subject", ""))))
    frm = str(msg.get("From", ""))
    if sender_hint and sender_hint.lower() not in (frm + subj).lower():
        return None, subj
    if since_ts:
        try:
            ts = email_module.utils.mktime_tz(
                email_module.utils.parsedate_tz(msg.get("Date", "")))
            if ts and ts < since_ts - 60:
                return None, subj
        except Exception:
            pass
    body = ""
    for part in msg.walk():
        if part.get_content_type() in ("text/plain", "text/html"):
            payload = part.get_payload(decode=True)
            if payload:
                body += payload.decode("utf-8", "ignore") + "\n"
    m = CODE_RE.search(body)
    return (m.group(1) if m else None), subj


class MailClient:
    def __init__(self, base=None, admin_key=None, domain=None):
        self.base = (base or config.MAIL_BASE).rstrip("/")
        self.key = admin_key or config.MAIL_ADMIN_KEY
        self.domain = domain or config.MAIL_DOMAIN
        self.session = requests.Session()
        self.session.headers.update({
            "x-admin-auth": self.key,
            "User-Agent": config.MAIL_UA,
            "Accept": "application/json",
        })

    # ── генерация адреса ─────────────────────────────────
    def new_address(self, prefix=None):
        prefix = prefix or ("ds" + "".join(random.choices(string.ascii_lowercase + string.digits, k=10)))
        return f"{prefix}@{self.domain}"

    # ── список писем ─────────────────────────────────────
    def list_mails(self, address, limit=10, offset=0):
        r = self.session.get(f"{self.base}/admin/mails",
                             params={"address": address, "limit": limit, "offset": offset},
                             timeout=25)
        if r.status_code != 200:
            raise Exception(f"mail list {address}: {r.status_code} {r.text[:200]}")
        return r.json().get("results", [])

    # ── ожидание письма с 6-значным кодом ────────────────
    def wait_code(self, address, sender_hint="deepseek", timeout=None,
                  poll=None, since_ts=None):
        """Ждёт письмо и возвращает (code, subject, mail_id) или (None, ...)."""
        timeout = timeout or config.MAIL_TIMEOUT_SEC
        poll = poll or config.MAIL_POLL_SEC
        deadline = time.time() + timeout
        seen = set()
        while time.time() < deadline:
            try:
                mails = self.list_mails(address, limit=15)
            except Exception as exc:
                print(f"  [mail] ошибка списка: {str(exc)[:120]}")
                mails = []
            for m in sorted(mails, key=lambda x: x.get("id", 0), reverse=True):
                mid = m.get("id")
                if mid in seen:
                    continue
                seen.add(mid)
                code, subj = parse_code_from_raw(m.get("raw", ""),
                                                 sender_hint=sender_hint,
                                                 since_ts=since_ts)
                if code:
                    return code, subj, mid
            print(f"  [mail] кода пока нет ({int(deadline - time.time())}s осталось)...")
            time.sleep(poll)
        return None, None, None