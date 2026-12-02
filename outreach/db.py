"""Storage shared by the web app, the sender and the MCP server.

Two backends behind one tiny API:
  * Postgres (Neon) when DATABASE_URL is set: the hosted / Vercel mode.
  * SQLite file (data/outreach.db) otherwise: local mode and tests.
SQL is written once with `?` placeholders and portable syntax
(COUNT(*) FILTER, RETURNING, ON CONFLICT), which both engines understand.
"""
from __future__ import annotations

import re
import secrets
import sqlite3
import threading
import time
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
    status        TEXT DEFAULT 'active',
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
    sender_account TEXT DEFAULT '',
    notes          TEXT DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'pending_review',
    token          TEXT UNIQUE NOT NULL,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    approved_at    TEXT,
    scheduled_at   TEXT,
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
    type       TEXT NOT NULL,
    detail     TEXT DEFAULT '',
    user_agent TEXT DEFAULT '',
    counted    INTEGER DEFAULT 1,
    source_key TEXT UNIQUE,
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
    status       TEXT DEFAULT 'sent',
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
PG = settings.is_postgres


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


# ----------------------------------------------------------- connections

class _PgConn:
    """Wraps a psycopg connection so callers can use `?` placeholders."""

    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql: str, params: Iterable[Any] = ()):
        params = tuple(params)
        return self.raw.execute(sql.replace("?", "%s") if params else sql, params or None)

    def executescript(self, script: str) -> None:
        for stmt in script.split(";"):
            if stmt.strip():
                self.raw.execute(stmt)


_local = threading.local()


def _pg_raw():
    import psycopg
    from psycopg.rows import dict_row

    conn = getattr(_local, "pg", None)
    last = getattr(_local, "pg_used", 0.0)
    if conn is not None and not conn.closed and not conn.broken:
        if time.monotonic() - last < 30:
            _local.pg_used = time.monotonic()
            return conn
        try:  # idle for a while: Neon may have scaled to zero / pooler closed it
            conn.execute("SELECT 1")
            _local.pg_used = time.monotonic()
            return conn
        except Exception:  # noqa: BLE001
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
    conn = psycopg.connect(settings.database_url, autocommit=True, row_factory=dict_row,
                           prepare_threshold=None, connect_timeout=15)
    _local.pg = conn
    _local.pg_used = time.monotonic()
    return conn


def _sqlite() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def connect():
    return _PgConn(_pg_raw()) if PG else _sqlite()


@contextmanager
def db():
    if PG:
        yield _PgConn(_pg_raw())
        return
    conn = _sqlite()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def tx():
    if PG:
        raw = _pg_raw()
        with raw.transaction():
            yield _PgConn(raw)
        return
    conn = _sqlite()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


_initialised = False


def init_db() -> None:
    global _initialised
    if _initialised:
        return
    script = SCHEMA
    if PG:
        script = script.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY")
        script = script.replace(" INTEGER ", " BIGINT ")
    with db() as conn:
        conn.executescript(script)
    _initialised = True


def _dict(r) -> dict | None:
    if r is None:
        return None
    return r if isinstance(r, dict) else dict(r)


def rows(sql: str, params: Iterable[Any] = ()) -> list[dict]:
    with db() as conn:
        return [_dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]


def row(sql: str, params: Iterable[Any] = ()) -> dict | None:
    with db() as conn:
        return _dict(conn.execute(sql, tuple(params)).fetchone())


def execute(sql: str, params: Iterable[Any] = ()) -> None:
    with db() as conn:
        conn.execute(sql, tuple(params))


def scalar(sql: str, params: Iterable[Any] = ()) -> Any:
    r = row(sql, params)
    return next(iter(r.values())) if r else None


def kv_get(key: str, default: str | None = None) -> str | None:
    v = scalar("SELECT value FROM kv WHERE key=?", (key,))
    return default if v is None else v


def kv_set(key: str, value: str) -> None:
    execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value))


def try_lock(name: str, seconds: int) -> bool:
    """Lease lock shared by every process/instance (used so two cron calls
    never send at the same time). Expires by itself."""
    now = iso()
    r = row("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value "
            "WHERE kv.value < ? RETURNING key", (f"lock:{name}", iso(utcnow() + timedelta(seconds=seconds)), now))
    return r is not None


def unlock(name: str) -> None:
    execute("DELETE FROM kv WHERE key=?", (f"lock:{name}",))


def add_event(conn, email_id: int | None, type_: str, detail: str = "",
              user_agent: str = "", counted: bool = True, source_key: str | None = None,
              at: str | None = None) -> bool:
    """Insert an event. Returns False if source_key was already recorded."""
    r = conn.execute(
        "INSERT INTO events(email_id,type,detail,user_agent,counted,source_key,at) VALUES(?,?,?,?,?,?,?) "
        "ON CONFLICT(source_key) DO NOTHING RETURNING id",
        (email_id, type_, (detail or "")[:2000], (user_agent or "")[:500], 1 if counted else 0, source_key, at or iso()),
    ).fetchone()
    return r is not None


# ---------------------------------------------------------------- campaigns

def create_campaign(name: str, notes: str = "", track_opens: bool = False, track_clicks: bool = False) -> int:
    r = row("INSERT INTO campaigns(name,notes,track_opens,track_clicks,created_at) VALUES(?,?,?,?,?) RETURNING id",
            (name.strip(), notes, int(track_opens), int(track_clicks), iso()))
    return int(r["id"])


def is_suppressed(email: str) -> bool:
    return scalar("SELECT 1 FROM suppression WHERE email=?", (email.lower(),)) is not None


def suppress(conn, email: str, reason: str) -> None:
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
            new_id = conn.execute(
                """INSERT INTO emails(campaign_id,founder_name,company,to_email,subject,body,sender_account,
                                      notes,token,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?) RETURNING id""",
                (campaign_id, (it.get("founder_name") or "").strip(), (it.get("company") or "").strip(), to,
                 subject, body, sender, it.get("notes") or "", secrets.token_hex(10), now, now),
            ).fetchone()["id"]
            add_event(conn, new_id, "drafted")
            added.append({"id": new_id, "email": to})
    return {"added": added, "skipped": skipped}
