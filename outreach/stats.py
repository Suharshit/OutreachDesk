"""Analytics shared by the dashboard and the MCP server."""
from __future__ import annotations

from datetime import timedelta

from . import db
from .config import settings


def _where(campaign_id: int | None) -> tuple[str, tuple]:
    return ("WHERE campaign_id=?", (campaign_id,)) if campaign_id else ("", ())


def pct(n: int, d: int) -> float:
    return round(100.0 * n / d, 1) if d else 0.0


def summary(campaign_id: int | None = None) -> dict:
    w, p = _where(campaign_id)
    r = db.row(f"""
        SELECT
          COUNT(*) AS total,
          COUNT(*) FILTER (WHERE status='pending_review') AS pending_review,
          COUNT(*) FILTER (WHERE status='approved') AS queued,
          COUNT(*) FILTER (WHERE status='rejected') AS rejected,
          COUNT(*) FILTER (WHERE status='failed') AS failed,
          COUNT(*) FILTER (WHERE sent_at IS NOT NULL) AS sent,
          COUNT(*) FILTER (WHERE status='bounced') AS bounced,
          COUNT(*) FILTER (WHERE first_opened_at IS NOT NULL) AS opened,
          COUNT(*) FILTER (WHERE first_clicked_at IS NOT NULL) AS clicked,
          COUNT(*) FILTER (WHERE replied_at IS NOT NULL) AS replied,
          COUNT(*) FILTER (WHERE opted_out=1) AS opted_out,
          SUM(open_count) AS total_opens,
          SUM(click_count) AS total_clicks
        FROM emails {w}""", p) or {}
    r = {k: int(v or 0) for k, v in r.items()}
    def _tracked(flag: str) -> int:
        extra = " AND e.campaign_id=?" if campaign_id else ""
        return int(db.scalar(
            f"""SELECT COUNT(*) FROM emails e JOIN campaigns c ON c.id=e.campaign_id
                WHERE e.sent_at IS NOT NULL AND e.status!='bounced' AND c.{flag}=1{extra}""", p) or 0)

    tracked_delivered = _tracked("track_opens")
    click_tracked_delivered = _tracked("track_clicks")
    delivered = r["sent"] - r["bounced"]
    r.update(
        delivered=delivered,
        bounce_rate=pct(r["bounced"], r["sent"]),
        open_rate=pct(r["opened"], tracked_delivered),
        click_rate=pct(r["clicked"], click_tracked_delivered),
        reply_rate=pct(r["replied"], delivered),
        tracked_sent=tracked_delivered,
        click_tracked_sent=click_tracked_delivered,
    )
    start, end = db.local_day_bounds_utc()
    r["sent_today"] = int(db.scalar(
        f"SELECT COUNT(*) FROM emails {w + (' AND' if w else 'WHERE')} sent_at>=? AND sent_at<?", p + (start, end)) or 0)
    return r


def daily_series(days: int = 14, campaign_id: int | None = None) -> dict:
    first, _ = db.local_day_bounds_utc(-(days - 1))
    bounds = [db.local_day_bounds_utc(off) for off in range(-(days - 1), 1)]
    labels = [db.parse_iso(s).astimezone(settings.timezone).strftime("%d %b") for s, _ in bounds]
    extra = " AND campaign_id=?" if campaign_id else ""
    p = (campaign_id,) if campaign_id else ()
    out: dict = {"labels": labels}
    for key, col in (("sent", "sent_at"), ("opened", "first_opened_at"), ("replied", "replied_at"), ("bounced", "bounced_at")):
        stamps = [r["t"] for r in db.rows(f"SELECT {col} AS t FROM emails WHERE {col}>=?{extra}", (first,) + p)]
        out[key] = [sum(1 for t in stamps if s <= t < e) for s, e in bounds]
    return out


def per_account(campaign_id: int | None = None) -> list[dict]:
    from .engine import account_usage
    extra = " AND campaign_id=?" if campaign_id else ""
    p = (campaign_id,) if campaign_id else ()
    out = []
    for u in account_usage():
        r = db.row(f"""SELECT COUNT(*) AS sent, COUNT(*) FILTER (WHERE status='bounced') AS bounced,
                              COUNT(*) FILTER (WHERE first_opened_at IS NOT NULL) AS opened, COUNT(*) FILTER (WHERE replied_at IS NOT NULL) AS replied
                       FROM emails WHERE lower(sent_from)=?{extra}""", (u["email"].lower(),) + p) or {}
        sent_n = int(r.get("sent") or 0)
        bounced_n = int(r.get("bounced") or 0)
        out.append({**u, "sent": sent_n, "bounced": bounced_n, "opened": int(r.get("opened") or 0),
                    "replied": int(r.get("replied") or 0), "bounce_rate": pct(bounced_n, sent_n),
                    "reply_rate": pct(int(r.get("replied") or 0), sent_n - bounced_n)})
    return out


def seed_summary(days: int = 30) -> dict:
    since = db.iso(db.utcnow() - timedelta(days=days))
    r = db.row("""SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE status='inbox') AS inbox, COUNT(*) FILTER (WHERE status='promotions') AS promotions,
                         COUNT(*) FILTER (WHERE status='spam') AS spam, COUNT(*) FILTER (WHERE status='missing') AS missing, COUNT(*) FILTER (WHERE status='sent') AS pending
                  FROM seed_tests WHERE created_at>=? AND status!='error'""", (since,)) or {}
    r = {k: int(v or 0) for k, v in r.items()}
    checked = r["inbox"] + r["promotions"] + r["spam"] + r["missing"]
    r["spam_rate"] = pct(r["spam"], checked)
    r["inbox_rate"] = pct(r["inbox"], checked)
    return r


def engagement_list(kind: str, campaign_id: int | None = None, limit: int = 50) -> list[dict]:
    col = {"opened": "first_opened_at", "clicked": "first_clicked_at", "replied": "replied_at",
           "bounced": "bounced_at"}[kind]
    extra = " AND e.campaign_id=?" if campaign_id else ""
    p = (campaign_id,) if campaign_id else ()
    return db.rows(f"""SELECT e.*, c.name AS campaign FROM emails e JOIN campaigns c ON c.id=e.campaign_id
                       WHERE e.{col} IS NOT NULL{extra} ORDER BY e.{col} DESC LIMIT ?""", p + (limit,))


def no_engagement(campaign_id: int | None = None, older_than_days: int = 5) -> list[dict]:
    """Sent, not bounced, no open/click/reply after N days: candidates for a
    follow-up, and a soft hint that the email may be sitting in spam."""
    cutoff = db.iso(db.utcnow() - timedelta(days=older_than_days))
    extra = " AND e.campaign_id=?" if campaign_id else ""
    p = (campaign_id,) if campaign_id else ()
    return db.rows(f"""SELECT e.*, c.name AS campaign FROM emails e JOIN campaigns c ON c.id=e.campaign_id
                       WHERE e.status='sent' AND e.sent_at<? AND e.first_opened_at IS NULL
                         AND e.first_clicked_at IS NULL AND e.replied_at IS NULL{extra}
                       ORDER BY e.sent_at""", (cutoff,) + p)
