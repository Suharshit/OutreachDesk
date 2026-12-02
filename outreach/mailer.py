"""Builds and sends one email through a Gmail account over SMTP."""
from __future__ import annotations

import hashlib
import hmac
import html
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from urllib.parse import quote

from .config import Account, settings

URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
PLACEHOLDER_RE = re.compile(r"\{\{\s*(\w+)\s*\}\}")

# Words that commonly trip filters in cold email. Shown as warnings, never blocking.
SPAMMY = [
    "free", "guarantee", "guaranteed", "100%", "act now", "limited time", "risk-free", "cash",
    "earn money", "click here", "buy now", "urgent", "winner", "no obligation", "$$$", "special offer",
]


# ------------------------------------------------------------------ helpers

def first_name(full: str) -> str:
    return (full or "").strip().split(" ")[0] if full else ""


def fill_placeholders(text: str, email: dict) -> str:
    values = {
        "first_name": first_name(email.get("founder_name", "")),
        "name": email.get("founder_name", ""),
        "founder_name": email.get("founder_name", ""),
        "company": email.get("company", ""),
    }
    return PLACEHOLDER_RE.sub(lambda m: values.get(m.group(1), m.group(0)), text)


def sign(token: str, url: str) -> str:
    return hmac.new(settings.tracking_secret.encode(), f"{token}|{url}".encode(), hashlib.sha256).hexdigest()[:20]


def verify(token: str, url: str, sig: str) -> bool:
    return bool(settings.tracking_secret) and hmac.compare_digest(sign(token, url), sig)


def open_url(token: str) -> str:
    return f"{settings.tracking_base_url}/o/{token}.gif"


def click_url(token: str, url: str) -> str:
    return f"{settings.tracking_base_url}/c/{token}/{sign(token, url)}?u={quote(url, safe='')}"


def lint(email: dict) -> list[str]:
    """Pre-send warnings shown on the review screen."""
    warnings = []
    text = f"{email.get('subject','')}\n{email.get('body','')}"
    leftovers = set(PLACEHOLDER_RE.findall(fill_placeholders(text, email)))
    if leftovers:
        warnings.append("Unfilled placeholders: " + ", ".join(sorted(leftovers)))
    if re.search(r"\[(?:name|company|first ?name|insert[^\]]*)\]", text, re.I):
        warnings.append("Looks like a [bracket] placeholder was left in")
    words = len(email.get("body", "").split())
    if words > 180:
        warnings.append(f"Body is {words} words; cold emails under ~120 words tend to do better")
    links = URL_RE.findall(email.get("body", ""))
    if len(links) > 2:
        warnings.append(f"{len(links)} links; one or none is safer for deliverability")
    low = text.lower()
    hits = [w for w in SPAMMY if re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", low)]
    if hits:
        warnings.append("Spam-trigger words: " + ", ".join(hits))
    if len(email.get("subject", "")) > 70:
        warnings.append("Subject is long (over 70 characters)")
    if "!!" in text or "??" in text:
        warnings.append("Repeated punctuation (!! or ??)")
    if email.get("subject", "").isupper():
        warnings.append("Subject is all caps")
    return warnings


def _html_body(text: str, token: str, track_opens: bool, track_clicks: bool) -> str:
    parts = []
    last = 0
    for m in URL_RE.finditer(text):
        parts.append(html.escape(text[last:m.start()]))
        url = m.group(0)
        href = click_url(token, url) if track_clicks else url
        parts.append(f'<a href="{html.escape(href)}">{html.escape(url)}</a>')
        last = m.end()
    parts.append(html.escape(text[last:]))
    escaped = "".join(parts)
    paragraphs = [p.replace("\n", "<br>") for p in re.split(r"\n\s*\n", escaped)]
    body = "".join(f"<p style=\"margin:0 0 12px 0\">{p}</p>" for p in paragraphs)
    pixel = f'<img src="{html.escape(open_url(token))}" width="1" height="1" alt="" style="display:block;border:0">' if track_opens else ""
    return f'<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;line-height:1.5;color:#222">{body}{pixel}</div>'


def build_message(email: dict, account: Account, *, to_override: str | None = None,
                  track_opens: bool = False, track_clicks: bool = False,
                  subject_prefix: str = "") -> EmailMessage:
    subject = subject_prefix + fill_placeholders(email["subject"], email)
    body = fill_placeholders(email["body"], email).rstrip()
    if account.signature and account.signature.strip() not in body:
        body = f"{body}\n\n{account.signature.strip()}"

    tracking = settings.tracking_enabled and (track_opens or track_clicks)
    msg = EmailMessage()
    msg["From"] = formataddr((account.from_name, account.email)) if account.from_name else account.email
    to_addr = to_override or email["to_email"]
    to_name = "" if to_override else email.get("founder_name", "")
    msg["To"] = formataddr((to_name, to_addr)) if to_name else to_addr
    if settings.official_inbox and settings.official_inbox.lower() != account.email.lower():
        msg["Reply-To"] = settings.official_inbox
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=account.email.split("@")[-1])
    msg.set_content(body)  # plain text: always present
    if tracking:
        msg.add_alternative(_html_body(body, email["token"], track_opens, track_clicks), subtype="html")
    return msg


def smtp_connect(account: Account) -> smtplib.SMTP:
    host, port, sec = settings.smtp_host, settings.smtp_port, settings.smtp_security
    if sec == "ssl":
        s: smtplib.SMTP = smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=30)
    else:
        s = smtplib.SMTP(host, port, timeout=30)
        if sec == "starttls":
            s.starttls(context=ssl.create_default_context())
    if sec != "none":  # "none" is only for a local test SMTP server
        s.login(account.email, account.app_password)
    return s


def send(msg: EmailMessage, account: Account, *, own_inbox: bool = False) -> str:
    """Send and return the Message-ID.

    DRY_RUN skips real sends to founders. `own_inbox=True` is for mail that only
    ever goes to your own mailboxes (test copies, seed tests); it is always sent,
    so you can check real delivery while still rehearsing."""
    if settings.dry_run and not own_inbox:
        return msg["Message-ID"]
    with smtp_connect(account) as s:
        s.send_message(msg)
    return msg["Message-ID"]


def test_login(account: Account) -> tuple[bool, str]:
    try:
        with smtp_connect(account):
            pass
        return True, "SMTP login OK"
    except Exception as e:  # noqa: BLE001
        return False, f"SMTP: {e}"
