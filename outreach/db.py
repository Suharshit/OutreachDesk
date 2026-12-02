"""SQLite storage shared by the web app, the scheduler and the MCP server."""
from __future__ import annotations

import re
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS campaigns (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    notes         TEXT DEFAULT '',
    track_opens   INTEGER DEFAULT 0,
    track_clicks  INTEGER DEFAULT 0,
    status        TEXT DEFAULT 'active',          -- active | archived
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS emails (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id    INTEGER NOT NULL REFERENCES campaigns(id),
    founder_name   TEXT DEFAULT '',
    company        TEXT DEFAULT '',
    to_email       TEXT NOT NULL,
    subject        TEXT NOT NULL,
    body           TEXT NOT NULL,
    sender_account TEXT DEFAULT '',               -- preferred sender (optional)
    notes          TEXT DEFAULT '',               -- research notes / why this founder
    status         TEXT NOT NULL DEFAULT 'pending_review',
        -- pending_review | approved | rejected | sending | sent | failed | bounced
    token          TEXT UNIQUE NOT NULL,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    approved_at    TEXT,
    scheduled_at   TEXT,                          -- optional "not before" time (UTC)
    sent_at        TEXT,
    sent_from      TEXT,
    message_id     TEXT,
    error          TEXT,
    first_opened_at TEXT,
    last_opened_at  TEXT,
    open_count      INTEGER DEFAULT 0,
    first_clicked_at TEXT,
    click_count     INTEGER DEFAULT 0,
    replied_at      TEXT,
    reply_snippet   TEXT,
    bounced_at      TEXT,
    bounce_reason   TEXT,
    opted_out       INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_emails_status ON emails(status);
CREATE INDEX IF NOT EXISTS idx_emails_to ON emails(to_email);
CREATE INDEX IF NOT EXISTS idx_emails_campaign ON emails(campaign_id);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    email_id   INTEGER REFERENCES emails(id),
    type       TEXT NOT NULL,     -- drafted approved rejected sent failed open click reply auto_reply bounce opt_out test
    detail     TEXT DEFAULT '',
    user_agent TEXT DEFAULT '',
    counted    INTEGER DEFAULT 1, -- 0 = recorded but ignored (e.g. open right after send)
    source_key TEXT UNIQUE,       -- dedupe key for synced / IMAP events
    at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_email ON events(email_id);

CREATE TABLE IF NOT EXISTS suppression (
    email    TEXT PRIMARY KEY,
    reason   TEXT DEFAULT '',
    added_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS seed_tests (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    batch        TEXT NOT NULL,
    from_account TEXT NOT NULL,
    to_account   TEXT NOT NULL,
    subject      TEXT NOT NULL,
    message_id   TEXT,
    status       TEXT DEFAULT 'sent',   -- sent | inbox | promotions | spam | missing | error
    note         TEXT DEFAULT '',
    created_at   TEXT NOT NULL,
    checked_at   TEXT
);

CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or utcnow()).astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s)


def local_day_bounds_utc(day_offset: int = 0) -> tuple[str, str]:
    """UTC ISO bounds of 'today' (+offset) in the app's local timezone."""
    now_local = utcnow().astimezone(settings.timezone)
    start = now_local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=day_offset)
    end = start + timedelta(days=1)
    return iso(start), iso(end)


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


@contextmanager
def db():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def tx():
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def init_db() -> None:
    with db() as conn:
        conn.executescript(SCHEMA)


def rows(sql: str, params: Iterable[Any] = ()) -> list[dict]:
    with db() as conn:
        return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]


def row(sql: str, params: Iterable[Any] = ()) -> dict | None:
    with db() as conn:
        r = conn.execute(sql, tuple(params)).fetchone()
        return dict(r) if r else None


def scalar(sql: str, params: Iterable[Any] = ()) -> Any:
    with db() as conn:
        r = conn.execute(sql, tuple(params)).fetchone()
        return r[0] if r else None


def kv_get(key: str, default: str | None = None) -> str | None:
    v = scalar("SELECT value FROM kv WHERE key=?", (key,))
    return default if v is None else v


def kv_set(key: str, value: str) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def add_event(conn: sqlite3.Connection, email_id: int | None, type_: str, detail: str = "",
              user_agent: str = "", counted: bool = True, source_key: str | None = None,
              at: str | None = None) -> bool:
    """Insert an event. Returns False if source_key was already recorded."""
    try:
        conn.execute(
            "INSERT INTO events(email_id,type,detail,user_agent,counted,source_key,at) VALUES(?,?,?,?,?,?,?)",
            (email_id, type_, detail[:2000], user_agent[:500], 1 if counted else 0, source_key, at or iso()),
        )
        return True
    except sqlite3.IntegrityError:
        return False


# ---------------------------------------------------------------- campaigns

def create_campaign(name: str, notes: str = "", track_opens: bool = False, track_clicks: bool = False) -> int:
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO campaigns(name,notes,track_opens,track_clicks,created_at) VALUES(?,?,?,?,?)",
            (name.strip(), notes, int(track_opens), int(track_clicks), iso()),
        )
        return int(cur.lastrowid)


def is_suppressed(email: str) -> bool:
    return scalar("SELECT 1 FROM suppression WHERE email=?", (email.lower(),)) is not None


def suppress(conn: sqlite3.Connection, email: str, reason: str) -> None:
    conn.execute(
        "INSERT INTO suppression(email,reason,added_at) VALUES(?,?,?) ON CONFLICT(email) DO NOTHING",
        (email.lower(), reason, iso()),
    )


def previously_contacted(emails: list[str]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for e in emails:
        hits = rows(
            """SELECT e.id, e.campaign_id, c.name AS campaign, e.status, e.sent_at, e.replied_at
               FROM emails e JOIN campaigns c ON c.id=e.campaign_id
               WHERE lower(e.to_email)=? AND e.status NOT IN ('rejected')""",
            (e.lower().strip(),),
        )
        if hits:
            out[e] = hits
    return out


def add_email_drafts(campaign_id: int, items: list[dict], allow_recontact: bool = False) -> dict:
    """Insert personalised drafts in 'pending_review'. Skips invalid, suppressed
    and already-contacted addresses (unless allow_recontact)."""
    if not row("SELECT id FROM campaigns WHERE id=?", (campaign_id,)):
        raise ValueError(f"Campaign {campaign_id} does not exist")
    added, skipped = [], []
    now = iso()
    with tx() as conn:
        for it in items:
            to = (it.get("email") or it.get("to_email") or "").strip()
            subject = (it.get("subject") or "").strip()
            body = (it.get("body") or "").strip()
            if not EMAIL_RE.match(to):
                skipped.append({"email": to, "reason": "invalid email address"})
                continue
            if not subject or not body:
                skipped.append({"email": to, "reason": "missing subject or body"})
                continue
            if conn.execute("SELECT 1 FROM suppression WHERE email=?", (to.lower(),)).fetchone():
                skipped.append({"email": to, "reason": "on suppression list (bounced / opted out)"})
                continue
            dup = conn.execute(
                "SELECT campaign_id, status FROM emails WHERE lower(to_email)=? AND status!='rejected'",
                (to.lower(),),
            ).fetchone()
            if dup and not allow_recontact:
                skipped.append({"email": to, "reason": f"already in campaign {dup['campaign_id']} ({dup['status']})"})
                continue
            sender = (it.get("sender_account") or "").strip()
            if sender and not settings.account(sender):
                skipped.append({"email": to, "reason": f"unknown sender_account {sender}"})
                continue
            cur = conn.execute(
                """INSERT INTO emails(campaign_id,founder_name,company,to_email,subject,body,sender_account,
                                      notes,token,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (campaign_id, it.get("founder_name", "").strip(), it.get("company", "").strip(), to,
                 subject, body, sender, it.get("notes", ""), secrets.token_hex(10), now, now),
            )
            add_event(conn, cur.lastrowid, "drafted")
            added.append({"id": cur.lastrowid, "email": to})
    return {"added": added, "skipped": skipped}
