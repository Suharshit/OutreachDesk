"""Loads settings from .env and sending accounts from accounts.json.

Passwords live only in these two local files. Nothing here is ever exposed
through the MCP server or written to the database.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _bool(name: str, default: bool = False) -> bool:
    v = _env(name, "1" if default else "0").lower()
    return v in ("1", "true", "yes", "on")


def _time(name: str, default: str) -> time:
    h, m = _env(name, default).split(":")
    return time(int(h), int(m))


@dataclass
class Account:
    email: str
    app_password: str
    from_name: str = ""
    daily_limit: int = 12
    signature: str = ""
    enabled: bool = True

    @property
    def public(self) -> dict:
        """Safe view (no password) for UI / MCP."""
        return {
            "email": self.email,
            "from_name": self.from_name,
            "daily_limit": self.daily_limit,
            "enabled": self.enabled,
        }


@dataclass
class Settings:
    timezone: ZoneInfo
    official_inbox: str
    official_inbox_password: str
    accounts: list[Account] = field(default_factory=list)

    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465
    smtp_security: str = "ssl"  # ssl | starttls | none
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993

    send_window_start: time = time(10, 0)
    send_window_end: time = time(18, 30)
    send_days: tuple[int, ...] = (0, 1, 2, 3, 4)  # Mon..Fri
    min_gap_seconds: int = 240
    max_gap_seconds: int = 720

    tracking_base_url: str = ""
    tracking_secret: str = ""
    open_ignore_seconds: int = 60

    inbox_check_minutes: int = 10
    tracking_sync_minutes: int = 2
    dry_run: bool = False
    db_path: Path = ROOT / "data" / "outreach.db"

    # ---- hosted mode (Vercel + Neon)
    database_url: str = ""            # postgres://... ; empty = local SQLite
    app_base_url: str = ""            # https://outreach-desk.vercel.app
    allowed_emails: tuple[str, ...] = ()
    google_client_id: str = ""
    google_client_secret: str = ""
    session_secret: str = ""
    cron_secret: str = ""
    mcp_token: str = ""
    on_vercel: bool = False
    run_worker: bool = True

    @property
    def is_postgres(self) -> bool:
        return self.database_url.startswith(("postgres://", "postgresql://"))

    @property
    def login_required(self) -> bool:
        return bool(self.google_client_id) or self.on_vercel

    def account(self, email: str) -> Account | None:
        email = (email or "").lower()
        for a in self.accounts:
            if a.email.lower() == email:
                return a
        return None

    @property
    def enabled_accounts(self) -> list[Account]:
        return [a for a in self.accounts if a.enabled]

    @property
    def tracking_enabled(self) -> bool:
        return bool(self.tracking_base_url and self.tracking_secret)


DAY_NAMES = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def load_settings() -> Settings:
    accounts_file = Path(_env("ACCOUNTS_FILE", str(ROOT / "accounts.json")))
    accounts: list[Account] = []
    raw = []
    if _env("ACCOUNTS_JSON"):  # hosted: the whole accounts.json content as one env var
        raw = json.loads(_env("ACCOUNTS_JSON"))
    elif accounts_file.exists():
        raw = json.loads(accounts_file.read_text(encoding="utf-8"))
    if raw:
        for item in raw:
            accounts.append(
                Account(
                    email=item["email"].strip(),
                    app_password=item.get("app_password", "").replace(" ", ""),
                    from_name=item.get("from_name", ""),
                    daily_limit=int(item.get("daily_limit", 12)),
                    signature=item.get("signature", ""),
                    enabled=bool(item.get("enabled", True)),
                )
            )

    days = tuple(
        DAY_NAMES.index(d.strip().lower()[:3])
        for d in _env("SEND_DAYS", "Mon,Tue,Wed,Thu,Fri").split(",")
        if d.strip()
    )
    on_vercel = bool(os.getenv("VERCEL"))
    database_url = _env("DATABASE_URL") or _env("POSTGRES_URL")
    db_path = Path(_env("DB_PATH", str(ROOT / "data" / "outreach.db")))
    if not database_url and not on_vercel:
        db_path.parent.mkdir(parents=True, exist_ok=True)
    base_url = _env("APP_BASE_URL").rstrip("/")
    if not base_url and _env("VERCEL_PROJECT_PRODUCTION_URL"):
        base_url = "https://" + _env("VERCEL_PROJECT_PRODUCTION_URL")

    return Settings(
        timezone=ZoneInfo(_env("APP_TIMEZONE", "Asia/Kolkata")),
        official_inbox=_env("OFFICIAL_INBOX"),
        official_inbox_password=_env("OFFICIAL_INBOX_APP_PASSWORD").replace(" ", ""),
        accounts=accounts,
        smtp_host=_env("SMTP_HOST", "smtp.gmail.com"),
        smtp_port=int(_env("SMTP_PORT", "465")),
        smtp_security=_env("SMTP_SECURITY", "ssl").lower(),
        imap_host=_env("IMAP_HOST", "imap.gmail.com"),
        imap_port=int(_env("IMAP_PORT", "993")),
        send_window_start=_time("SEND_WINDOW_START", "10:00"),
        send_window_end=_time("SEND_WINDOW_END", "18:30"),
        send_days=days,
        min_gap_seconds=int(_env("MIN_GAP_SECONDS", "240")),
        max_gap_seconds=int(_env("MAX_GAP_SECONDS", "720")),
        tracking_base_url=(_env("TRACKING_BASE_URL") or (base_url if on_vercel else "")).rstrip("/"),
        tracking_secret=_env("TRACKING_SECRET") or (_env("SESSION_SECRET") if on_vercel else ""),
        open_ignore_seconds=int(_env("OPEN_IGNORE_SECONDS", "60")),
        inbox_check_minutes=int(_env("INBOX_CHECK_MINUTES", "10")),
        tracking_sync_minutes=int(_env("TRACKING_SYNC_MINUTES", "2")),
        dry_run=_bool("DRY_RUN", False),
        db_path=db_path,
        database_url=database_url,
        app_base_url=base_url,
        allowed_emails=tuple(e.strip().lower() for e in _env("ALLOWED_EMAILS", _env("OFFICIAL_INBOX")).split(",") if e.strip()),
        google_client_id=_env("GOOGLE_CLIENT_ID"),
        google_client_secret=_env("GOOGLE_CLIENT_SECRET"),
        session_secret=_env("SESSION_SECRET"),
        cron_secret=_env("CRON_SECRET"),
        mcp_token=_env("MCP_TOKEN"),
        on_vercel=on_vercel,
        run_worker=_bool("RUN_WORKER", not on_vercel),
    )


settings = load_settings()
