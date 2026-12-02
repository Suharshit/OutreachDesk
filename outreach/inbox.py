"""Reads Gmail over IMAP (read-only, never marks anything as read) to find
replies, auto-replies, bounces and seed-test placement."""
from __future__ import annotations

import email
import imaplib
import logging
import re
from datetime import timedelta
from email.message import Message
from email.policy import default as default_policy
from email.utils import parseaddr

from . import db
from .config import settings

log = logging.getLogger("outreach.inbox")

HEADER_FIELDS = ("FROM TO SUBJECT DATE MESSAGE-ID IN-REPLY-TO REFERENCES AUTO-SUBMITTED "
                 "X-AUTOREPLY X-AUTORESPOND PRECEDENCE X-FAILED-RECIPIENTS")
AUTO_SUBJECT = re.compile(r"(out of (the )?office|automatic reply|auto[- ]?reply|autoreply|away from|on vacation|on leave)", re.I)
OPT_OUT = re.compile(
    r"(unsubscribe|remove me|take me off|not interested|stop (emailing|sending|contacting)|"
    r"don'?t (email|contact)|do not (email|contact)|no thanks|please stop)", re.I)
BOUNCE_FROM = re.compile(r"(mailer-daemon|postmaster|mail delivery subsystem)", re.I)
EMAIL_IN_TEXT = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")


# ---------------------------------------------------------------- plumbing

def mailbox_password(address: str) -> str | None:
    if settings.official_inbox and address.lower() == settings.official_inbox.lower():
        return settings.official_inbox_password or None
    acc = settings.account(address)
    return acc.app_password if acc and acc.app_password else None


def imap_connect(address: str) -> imaplib.IMAP4_SSL:
    pw = mailbox_password(address)
    if not pw:
        raise RuntimeError(f"No app password configured for {address}")
    m = imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port, timeout=30)
    m.login(address, pw)
    return m


def test_imap(address: str) -> tuple[bool, str]:
    try:
        m = imap_connect(address)
        m.logout()
        return True, "IMAP login OK"
    except Exception as e:  # noqa: BLE001
        return False, f"IMAP: {e}"


def find_spam_folder(m: imaplib.IMAP4_SSL) -> str:
    typ, data = m.list()
    if typ == "OK":
        for line in data or []:
            s = line.decode(errors="ignore") if isinstance(line, bytes) else str(line)
            if "\\Junk" in s:
                name = s.rsplit(' "/" ', 1)[-1].strip()
                return name
    return '"[Gmail]/Spam"'


def _quote(name: str) -> str:
    return name if name.startswith('"') else f'"{name}"'


def search_msgid(m: imaplib.IMAP4_SSL, msgid: str, extra_raw: str = "") -> bool:
    """True if a message with this Message-ID exists in the selected folder."""
    bare = msgid.strip("<>")
    try:  # Gmail extension: fast and reliable
        query = f'rfc822msgid:{bare} {extra_raw}'.strip()
        typ, data = m.uid("SEARCH", "X-GM-RAW", f'"{query}"')
        if typ == "OK":
            return bool(data and data[0] and data[0].split())
    except imaplib.IMAP4.error:
        pass
    if extra_raw:
        return False
    typ, data = m.uid("SEARCH", "HEADER", "Message-ID", f'"<{bare}>"')
    return typ == "OK" and bool(data and data[0] and data[0].split())


def _addr(value: str | None) -> str:
    return parseaddr(value or "")[1].lower()


def _ids(value: str | None) -> set[str]:
    return {x.strip("<>").lower() for x in re.findall(r"<[^>]+>", value or "")}


def _text_of(msg: Message) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and not part.get_filename():
                try:
                    return part.get_content()
                except Exception:  # noqa: BLE001
                    return part.get_payload(decode=True).decode(errors="ignore")
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                raw = part.get_payload(decode=True).decode(errors="ignore")
                return re.sub(r"<[^>]+>", " ", raw)
        return ""
    try:
        return msg.get_content()
    except Exception:  # noqa: BLE001
        payload = msg.get_payload(decode=True)
        return payload.decode(errors="ignore") if payload else ""


def strip_quoted(text: str) -> str:
    out = []
    for line in text.splitlines():
        if line.startswith(">"):
            break
        if re.match(r"^\s*On .+wrote:\s*$", line) or re.match(r"^-{2,}\s*Original Message", line, re.I):
            break
        out.append(line)
    return "\n".join(out).strip()


def is_auto_reply(h: Message) -> bool:
    auto = (h.get("Auto-Submitted") or "").lower()
    if auto and auto != "no":
        return True
    if h.get("X-Autoreply") or h.get("X-Autorespond"):
        return True
    if (h.get("Precedence") or "").lower() in ("auto_reply", "bulk", "junk"):
        return True
    return bool(AUTO_SUBJECT.search(h.get("Subject") or ""))


# ------------------------------------------------------------- new mail scan

def _new_uids(m: imaplib.IMAP4_SSL, address: str, folder: str) -> list[bytes]:
    typ, data = m.select(folder, readonly=True)
    if typ != "OK":
        return []
    uidvalidity = (m.response("UIDVALIDITY")[1] or [b"0"])[0]
    uidvalidity = uidvalidity.decode() if isinstance(uidvalidity, bytes) else str(uidvalidity)
    key = f"imap:{address.lower()}:{folder}"
    state = db.kv_get(key)
    last_uid = 0
    if state:
        v, _, u = state.partition(":")
        if v == uidvalidity:
            last_uid = int(u or 0)
    if last_uid:
        typ, data = m.uid("SEARCH", None, f"UID {last_uid + 1}:*")
    else:
        first_sent = db.scalar("SELECT MIN(sent_at) FROM emails WHERE sent_at IS NOT NULL")
        since = (db.parse_iso(first_sent) if first_sent else db.utcnow()) - timedelta(days=1)
        typ, data = m.uid("SEARCH", None, "SINCE", since.strftime("%d-%b-%Y"))
    uids = [u for u in (data[0].split() if typ == "OK" and data and data[0] else []) if int(u) > last_uid]
    if uids:
        db.kv_set(key, f"{uidvalidity}:{int(uids[-1])}")
    elif not state:
        db.kv_set(key, f"{uidvalidity}:0")
    return uids


def _fetch_headers(m: imaplib.IMAP4_SSL, uids: list[bytes]) -> list[tuple[bytes, Message]]:
    out = []
    for i in range(0, len(uids), 100):
        chunk = b",".join(uids[i:i + 100]).decode()
        typ, data = m.uid("FETCH", chunk, f"(BODY.PEEK[HEADER.FIELDS ({HEADER_FIELDS})])")
        if typ != "OK":
            continue
        for item in data:
            if isinstance(item, tuple):
                meta = item[0].decode(errors="ignore")
                uid_m = re.search(r"UID (\d+)", meta)
                if uid_m:
                    out.append((uid_m.group(1).encode(), email.message_from_bytes(item[1], policy=default_policy)))
    return out


def _fetch_full(m: imaplib.IMAP4_SSL, uid: bytes) -> Message | None:
    typ, data = m.uid("FETCH", uid.decode(), "(BODY.PEEK[])")
    if typ == "OK":
        for item in data:
            if isinstance(item, tuple):
                return email.message_from_bytes(item[1], policy=default_policy)
    return None


def _sent_lookup() -> tuple[dict[str, dict], dict[str, dict]]:
    sent = db.rows("SELECT id,to_email,message_id,sent_from,status,replied_at FROM emails "
                   "WHERE sent_at IS NOT NULL ORDER BY sent_at")
    by_msgid = {s["message_id"].strip("<>").lower(): s for s in sent if s["message_id"]}
    by_addr = {s["to_email"].lower(): s for s in sent}  # latest wins
    return by_msgid, by_addr


def scan_mailbox(address: str) -> dict:
    """Process new mail in one mailbox: replies, auto-replies and bounces."""
    stats = {"mailbox": address, "replies": 0, "auto_replies": 0, "bounces": 0, "opt_outs": 0}
    own = {a.email.lower() for a in settings.accounts} | {settings.official_inbox.lower()}
    by_msgid, by_addr = _sent_lookup()
    if not by_addr:
        return stats
    m = imap_connect(address)
    try:
        uids = _new_uids(m, address, "INBOX")
        for uid, h in _fetch_headers(m, uids):
            sender = _addr(h.get("From"))
            source_key = f"{address.lower()}:{(h.get('Message-ID') or uid.decode()).strip()}"

            # ---- bounces (they go to the sending account, not the reply-to)
            if BOUNCE_FROM.search(h.get("From") or ""):
                full = _fetch_full(m, uid)
                failed = [x.strip().lower() for x in (h.get("X-Failed-Recipients") or "").split(",") if x.strip()]
                text = _text_of(full) if full else ""
                if full and not failed:
                    candidates = {e.lower() for e in EMAIL_IN_TEXT.findall(full.as_string())}
                    failed = [e for e in candidates if e in by_addr and by_addr[e]["sent_from"]
                              and by_addr[e]["sent_from"].lower() == address.lower()]
                reason = ""
                rm = re.search(r"(Diagnostic-Code:.*|5\d\d[ -]5\.\d\.\d.*|The (email )?account .*does(n't| not) exist.*)", text + (full.as_string() if full else ""))
                if rm:
                    reason = rm.group(0).strip()[:300]
                for rcpt in failed:
                    sent = by_addr.get(rcpt)
                    if not sent:
                        continue
                    with db.tx() as conn:
                        if db.add_event(conn, sent["id"], "bounce", reason, source_key=f"{source_key}:{rcpt}"):
                            conn.execute("UPDATE emails SET status='bounced', bounced_at=?, bounce_reason=?, updated_at=? WHERE id=?",
                                         (db.iso(), reason or "bounced", db.iso(), sent["id"]))
                            db.suppress(conn, rcpt, "bounced")
                            stats["bounces"] += 1
                continue

            if sender in own:
                continue

            # ---- match reply to a sent email
            match = None
            for ref in _ids(h.get("In-Reply-To")) | _ids(h.get("References")):
                if ref in by_msgid:
                    match = by_msgid[ref]
                    break
            if not match:
                match = by_addr.get(sender)
            if not match:
                continue

            if is_auto_reply(h):
                with db.tx() as conn:
                    if db.add_event(conn, match["id"], "auto_reply", h.get("Subject") or "", source_key=source_key):
                        stats["auto_replies"] += 1
                continue

            full = _fetch_full(m, uid)
            snippet = strip_quoted(_text_of(full))[:500] if full else ""
            opted_out = bool(OPT_OUT.search(snippet))
            with db.tx() as conn:
                if db.add_event(conn, match["id"], "reply", snippet, source_key=source_key):
                    conn.execute(
                        "UPDATE emails SET replied_at=COALESCE(replied_at, ?), reply_snippet=?, updated_at=? WHERE id=?",
                        (db.iso(), snippet, db.iso(), match["id"]))
                    stats["replies"] += 1
                    if opted_out:
                        conn.execute("UPDATE emails SET opted_out=1 WHERE id=?", (match["id"],))
                        db.add_event(conn, match["id"], "opt_out", "reply matched opt-out wording")
                        db.suppress(conn, match["to_email"], "opted out in reply")
                        stats["opt_outs"] += 1
    finally:
        try:
            m.logout()
        except Exception:  # noqa: BLE001
            pass
    return stats


def check_all_mailboxes() -> list[dict]:
    """Official inbox (replies) + every sending account (bounces, direct replies)."""
    results = []
    boxes = []
    if settings.official_inbox and settings.official_inbox_password:
        boxes.append(settings.official_inbox)
    boxes += [a.email for a in settings.accounts if a.app_password]
    for address in dict.fromkeys(boxes):
        try:
            results.append(scan_mailbox(address))
        except Exception as e:  # noqa: BLE001
            log.warning("Inbox check failed for %s: %s", address, e)
            results.append({"mailbox": address, "error": str(e)})
    db.kv_set("last_inbox_check", db.iso())
    return results


# ------------------------------------------------------------ seed placement

def check_seed_tests(max_age_minutes: int = 30) -> int:
    pending = db.rows("SELECT * FROM seed_tests WHERE status='sent' AND message_id IS NOT NULL")
    if not pending:
        return 0
    updated = 0
    by_box: dict[str, list[dict]] = {}
    for t in pending:
        by_box.setdefault(t["to_account"], []).append(t)
    for box, tests in by_box.items():
        try:
            m = imap_connect(box)
        except Exception as e:  # noqa: BLE001
            for t in tests:
                with db.db() as conn:
                    conn.execute("UPDATE seed_tests SET note=? WHERE id=?", (f"IMAP error: {e}", t["id"]))
            continue
        try:
            spam_folder = find_spam_folder(m)
            for t in tests:
                status = None
                m.select("INBOX", readonly=True)
                if search_msgid(m, t["message_id"]):
                    status = "promotions" if search_msgid(m, t["message_id"], "category:promotions") else "inbox"
                else:
                    m.select(_quote(spam_folder.strip('"')), readonly=True)
                    if search_msgid(m, t["message_id"]):
                        status = "spam"
                age = db.utcnow() - db.parse_iso(t["created_at"])
                if not status and age > timedelta(minutes=max_age_minutes):
                    status = "missing"
                if status:
                    with db.db() as conn:
                        conn.execute("UPDATE seed_tests SET status=?, checked_at=? WHERE id=?",
                                     (status, db.iso(), t["id"]))
                    updated += 1
        finally:
            try:
                m.logout()
            except Exception:  # noqa: BLE001
                pass
    return updated
