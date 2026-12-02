"""Sending engine: account rotation, daily caps, send window, random gaps,
plus tracking-event ingestion and the background worker thread."""
from __future__ import annotations

import logging
import random
import secrets
import threading
from datetime import datetime, timedelta

import httpx

from . import db, inbox, mailer
from .config import Account, settings

log = logging.getLogger("outreach.engine")
_send_lock = threading.Lock()


# ---------------------------------------------------------------- capacity

def sent_today(account_email: str) -> int:
    start, end = db.local_day_bounds_utc()
    n = db.scalar("SELECT COUNT(*) FROM emails WHERE lower(sent_from)=? AND sent_at>=? AND sent_at<?",
                  (account_email.lower(), start, end)) or 0
    n += db.scalar("SELECT COUNT(*) FROM seed_tests WHERE lower(from_account)=? AND created_at>=? AND created_at<?",
                   (account_email.lower(), start, end)) or 0
    return int(n)


def last_sent_at(account_email: str) -> datetime | None:
    v = db.scalar("SELECT MAX(sent_at) FROM emails WHERE lower(sent_from)=?", (account_email.lower(),))
    return db.parse_iso(v)


def account_usage() -> list[dict]:
    out = []
    for a in settings.accounts:
        used = sent_today(a.email)
        out.append({**a.public, "sent_today": used, "remaining": max(0, a.daily_limit - used),
                    "has_password": bool(a.app_password)})
    return out


def remaining_capacity_today() -> int:
    return sum(u["remaining"] for u in account_usage() if u["enabled"])


def pick_account(preferred: str = "") -> Account | None:
    if preferred:
        acc = settings.account(preferred)
        if acc and acc.enabled and sent_today(acc.email) < acc.daily_limit:
            return acc
        return None
    candidates = [a for a in settings.enabled_accounts if sent_today(a.email) < a.daily_limit]
    if not candidates:
        return None
    # least used today first, then the one that has rested longest
    def key(a: Account):
        last = last_sent_at(a.email)
        return (sent_today(a.email), last.timestamp() if last else 0)
    return sorted(candidates, key=key)[0]


# ------------------------------------------------------------------ window

def in_send_window(now: datetime | None = None) -> bool:
    local = (now or db.utcnow()).astimezone(settings.timezone)
    if local.weekday() not in settings.send_days:
        return False
    return settings.send_window_start <= local.time() <= settings.send_window_end


def is_paused() -> bool:
    return db.kv_get("paused", "0") == "1"


def set_paused(paused: bool) -> None:
    db.kv_set("paused", "1" if paused else "0")


def next_send_at() -> datetime | None:
    return db.parse_iso(db.kv_get("next_send_at"))


def schedule_next_gap() -> None:
    gap = random.randint(settings.min_gap_seconds, max(settings.min_gap_seconds, settings.max_gap_seconds))
    db.kv_set("next_send_at", db.iso(db.utcnow() + timedelta(seconds=gap)))


# ------------------------------------------------------------------- sends

def _campaign(cid: int) -> dict:
    return db.row("SELECT * FROM campaigns WHERE id=?", (cid,)) or {}


def send_email(email_id: int) -> dict:
    """Send one approved email now (respects caps, ignores window/gap).
    The status flip approved -> sending is atomic, so two workers can never
    send the same email."""
    with _send_lock:
        e = db.row("SELECT * FROM emails WHERE id=?", (email_id,))
        if not e:
            return {"ok": False, "error": "not found"}
        if e["status"] != "approved":
            return {"ok": False, "error": f"status is {e['status']}"}
        if db.is_suppressed(e["to_email"]):
            with db.tx() as conn:
                conn.execute("UPDATE emails SET status='rejected', error='suppressed', updated_at=? WHERE id=?",
                             (db.iso(), email_id))
                db.add_event(conn, email_id, "rejected", "address is on the suppression list")
            return {"ok": False, "error": "suppressed"}
        acc = pick_account(e["sender_account"])
        if not acc:
            return {"ok": False, "error": "no sending capacity left today" if not e["sender_account"]
                    else f"{e['sender_account']} has no capacity left today"}
        claimed = db.row("UPDATE emails SET status='sending', updated_at=? WHERE id=? AND status='approved' RETURNING id",
                         (db.iso(), email_id))
        if not claimed:
            return {"ok": False, "error": "already being sent"}
        camp = _campaign(e["campaign_id"])
        try:
            msg = mailer.build_message(e, acc, track_opens=bool(camp.get("track_opens")),
                                       track_clicks=bool(camp.get("track_clicks")))
            message_id = mailer.send(msg, acc)
        except Exception as ex:  # noqa: BLE001
            with db.tx() as conn:
                conn.execute("UPDATE emails SET status='failed', error=?, updated_at=? WHERE id=?",
                             (str(ex)[:500], db.iso(), email_id))
                db.add_event(conn, email_id, "failed", str(ex))
            log.warning("Send failed for %s: %s", e["to_email"], ex)
            return {"ok": False, "error": str(ex)}
        now = db.iso()
        with db.tx() as conn:
            conn.execute(
                "UPDATE emails SET status='sent', sent_at=?, sent_from=?, message_id=?, error=NULL, updated_at=? WHERE id=?",
                (now, acc.email, message_id, now, email_id))
            db.add_event(conn, email_id, "sent", f"from {acc.email}" + (" (DRY RUN)" if settings.dry_run else ""))
        log.info("Sent #%s to %s from %s", email_id, e["to_email"], acc.email)
        return {"ok": True, "from": acc.email, "message_id": message_id}


def recover_stuck(minutes: int = 10) -> int:
    """An email left in 'sending' (process killed mid-send) becomes 'failed'.
    It may or may not have gone out, so it is never retried automatically."""
    cutoff = db.iso(db.utcnow() - timedelta(minutes=minutes))
    stuck = db.rows("SELECT id FROM emails WHERE status='sending' AND updated_at<?", (cutoff,))
    for r in stuck:
        with db.tx() as conn:
            conn.execute("UPDATE emails SET status='failed', error=?, updated_at=? WHERE id=? AND status='sending'",
                         ("Interrupted while sending. Check the account's Sent folder before retrying.", db.iso(), r["id"]))
            db.add_event(conn, r["id"], "failed", "interrupted while sending")
    return len(stuck)


def send_test(email_id: int, to: str | None = None) -> dict:
    """Send a copy of a draft to yourself (official inbox by default). Not tracked."""
    e = db.row("SELECT * FROM emails WHERE id=?", (email_id,))
    if not e:
        return {"ok": False, "error": "not found"}
    acc = settings.account(e["sender_account"]) if e["sender_account"] else None
    acc = acc or (settings.enabled_accounts[0] if settings.enabled_accounts else None)
    to = to or settings.official_inbox
    if not acc or not to:
        return {"ok": False, "error": "configure accounts.json and OFFICIAL_INBOX first"}
    own = {settings.official_inbox.lower()} | {a.email.lower() for a in settings.accounts}
    if to.lower() not in own:
        return {"ok": False, "error": "test copies can only go to your own inboxes"}
    try:
        msg = mailer.build_message(e, acc, to_override=to, subject_prefix="[TEST] ")
        mailer.send(msg, acc, own_inbox=True)
    except Exception as ex:  # noqa: BLE001
        return {"ok": False, "error": str(ex)}
    with db.tx() as conn:
        db.add_event(conn, email_id, "test", f"test copy sent to {to} from {acc.email}")
    return {"ok": True, "from": acc.email, "to": to}


def next_queued() -> list[dict]:
    return db.rows(
        """SELECT e.* FROM emails e JOIN campaigns c ON c.id=e.campaign_id
           WHERE e.status='approved' AND c.status='active'
             AND (e.scheduled_at IS NULL OR e.scheduled_at<=?)
           ORDER BY e.approved_at, e.id""", (db.iso(),))


def tick() -> dict | None:
    """One scheduler step: send at most one email if everything allows it."""
    if not in_send_window() or is_paused():
        return None
    nxt = next_send_at()
    if nxt and db.utcnow() < nxt:
        return None
    if not db.try_lock("send", 180):
        return None  # another worker / cron call is sending right now
    try:
        for e in next_queued():
            if e["sender_account"] and not pick_account(e["sender_account"]):
                continue  # this one waits for its specific account
            if not e["sender_account"] and not pick_account():
                return None  # every account is at its cap
            result = send_email(e["id"])
            schedule_next_gap()
            return result
        return None
    finally:
        db.unlock("send")


def inbox_check_due() -> bool:
    last = db.parse_iso(db.kv_get("last_inbox_check"))
    return not last or db.utcnow() - last > timedelta(minutes=settings.inbox_check_minutes)


def run_cycle(check_inbox: bool | None = None) -> dict:
    """Everything one cron call (hosted) or one worker loop (local) does."""
    out: dict = {"at": db.iso()}
    out["recovered"] = recover_stuck()
    out["send"] = tick()
    if check_inbox or (check_inbox is None and inbox_check_due()):
        if db.try_lock("inbox", 240):
            try:
                db.kv_set("last_inbox_check", db.iso())  # set first so a slow check is not repeated
                out["inbox"] = inbox.check_all_mailboxes()
                out["seed_updates"] = inbox.check_seed_tests()
            finally:
                db.unlock("inbox")
    try:
        out["tracking"] = sync_tracking()
    except Exception as ex:  # noqa: BLE001
        out["tracking"] = {"error": str(ex)}
    return out


# --------------------------------------------------------------- seed tests

def run_seed_test(subject: str, body: str, from_accounts: list[str] | None = None,
                  to_mailboxes: list[str] | None = None) -> dict:
    """Send the same content from each sending account to each of your own
    mailboxes, then check later whether it landed in Inbox, Promotions or Spam."""
    from_accs = [a for a in settings.enabled_accounts if not from_accounts or a.email in from_accounts]
    boxes = to_mailboxes or ([settings.official_inbox] if settings.official_inbox else []) + \
        [a.email for a in settings.accounts]
    boxes = [b for b in dict.fromkeys(boxes) if b and inbox.mailbox_password(b)]
    batch = db.utcnow().strftime("%Y%m%d-%H%M%S")
    sent, errors = 0, []
    for acc in from_accs:
        targets = [b for b in boxes if b.lower() != acc.email.lower()]
        room = acc.daily_limit - sent_today(acc.email)
        if room < len(targets):
            errors.append(f"{acc.email}: skipped, only {max(room, 0)} of today's sends left (needs {len(targets)})")
            continue
        for box in targets:
            fake = {"subject": subject, "body": body, "to_email": box, "founder_name": "", "company": "",
                    "token": secrets.token_hex(10)}
            try:
                msg = mailer.build_message(fake, acc)
                mid = mailer.send(msg, acc, own_inbox=True)
                status, note = "sent", ""
                sent += 1
            except Exception as ex:  # noqa: BLE001
                mid, status, note = None, "error", str(ex)[:300]
                errors.append(f"{acc.email} -> {box}: {ex}")
            with db.db() as conn:
                conn.execute(
                    "INSERT INTO seed_tests(batch,from_account,to_account,subject,message_id,status,note,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?)", (batch, acc.email, box, subject, mid, status, note, db.iso()))
    return {"batch": batch, "sent": sent, "errors": errors}


# ----------------------------------------------------------------- tracking

def record_tracking(token: str, kind: str, detail: str = "", user_agent: str = "",
                    at: str | None = None, source_key: str | None = None) -> bool:
    e = db.row("SELECT id, sent_at FROM emails WHERE token=?", (token,))
    if not e:
        return False
    at = at or db.iso()
    counted = True
    if kind == "open" and e["sent_at"]:
        # The sender's own client (Sent folder) or instant proxy prefetches fire right after sending.
        if (db.parse_iso(at) - db.parse_iso(e["sent_at"])).total_seconds() < settings.open_ignore_seconds:
            counted = False
    with db.tx() as conn:
        if not db.add_event(conn, e["id"], kind, detail, user_agent, counted, source_key, at):
            return False
        if counted and kind == "open":
            conn.execute("UPDATE emails SET open_count=open_count+1, first_opened_at=COALESCE(first_opened_at, ?), "
                         "last_opened_at=? WHERE id=?", (at, at, e["id"]))
        elif counted and kind == "click":
            conn.execute("UPDATE emails SET click_count=click_count+1, first_clicked_at=COALESCE(first_clicked_at, ?) "
                         "WHERE id=?", (at, e["id"]))
    return True


def sync_tracking() -> dict:
    """Pull new open/click events from the Cloudflare worker."""
    base = settings.tracking_base_url
    if (not settings.tracking_enabled or "127.0.0.1" in base or "localhost" in base
            or (settings.app_base_url and base == settings.app_base_url)):
        return {"skipped": True}  # tracking is served by this app itself
    last = db.parse_iso(db.kv_get("last_tracking_sync"))
    if last and db.utcnow() - last < timedelta(minutes=settings.tracking_sync_minutes):
        return {"skipped": True}
    after = int(db.kv_get("tracking_after", "0") or 0)
    pulled = 0
    with httpx.Client(timeout=20) as client:
        while True:
            r = client.get(f"{base}/api/events", params={"after": after, "limit": 500},
                           headers={"Authorization": f"Bearer {settings.tracking_secret}"})
            r.raise_for_status()
            events = r.json().get("events", [])
            for ev in events:
                record_tracking(ev["token"], ev["type"], ev.get("url") or "", ev.get("ua") or "",
                                at=ev["at"], source_key=f"worker:{ev['id']}")
                after = max(after, int(ev["id"]))
                pulled += 1
            db.kv_set("tracking_after", str(after))
            if len(events) < 500:
                break
    db.kv_set("last_tracking_sync", db.iso())
    return {"pulled": pulled}


# ------------------------------------------------------------------ worker

class Worker(threading.Thread):
    """Local mode only: calls run_cycle() every 15 seconds while the app runs.
    On Vercel there is no worker; an external cron calls /api/tick instead."""

    def __init__(self) -> None:
        super().__init__(daemon=True, name="outreach-worker")
        self.stop_event = threading.Event()

    def run(self) -> None:
        log.info("Background worker started")
        while not self.stop_event.is_set():
            try:
                run_cycle()
            except Exception as ex:  # noqa: BLE001
                log.exception("cycle failed: %s", ex)
            self.stop_event.wait(15)
