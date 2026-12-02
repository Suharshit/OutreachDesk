"""MCP server: lets Claude load founders + personalised drafts into Outreach Desk.

Claude can create campaigns, add drafts, revise drafts and read analytics.
It can NOT send or approve anything: every email waits in the review queue
until you approve it in the web app.

Run by Claude Desktop over stdio (see README). Never print to stdout here.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

sys.path.insert(0, str(Path(__file__).resolve().parent))

try:  # MCP Python SDK 2.x
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # SDK 1.x
    from mcp.server.fastmcp import FastMCP as _Server  # type: ignore

from outreach import db, engine, mailer, stats  # noqa: E402
from outreach.config import settings  # noqa: E402

db.init_db()

mcp = _Server(
    "outreach-desk",
    instructions=(
        "Outreach Desk is Suharshit's in-house cold email tool. Workflow: "
        "1) list_sending_accounts and check_previously_contacted; "
        "2) create_campaign (or reuse one from list_campaigns); "
        "3) add_drafts with one fully personalised subject + body per founder (plain text, no signature: "
        "the sending account's signature is added automatically; {{first_name}} and {{company}} placeholders are allowed); "
        "4) tell the user to open the Review page at http://127.0.0.1:8000/review to check and approve. "
        "You cannot send or approve emails. Keep bodies short (under ~120 words), one link at most."
    ),
)


class Draft(BaseModel):
    founder_name: str = Field(description="Founder's full name")
    email: str = Field(description="Founder's email address")
    company: str = Field(default="", description="Company name")
    subject: str = Field(description="Personalised subject line")
    body: str = Field(description="Personalised plain-text body, without signature")
    sender_account: str = Field(default="", description="Optional: which sending Gmail must send this. Empty = auto-rotate")
    notes: str = Field(default="", description="Optional research notes shown to the reviewer (not sent)")


def _brief(e: dict) -> dict:
    keys = ("id", "campaign_id", "founder_name", "company", "to_email", "subject", "status", "sender_account",
            "sent_from", "sent_at", "first_opened_at", "open_count", "first_clicked_at", "replied_at",
            "reply_snippet", "bounced_at", "error")
    return {k: e.get(k) for k in keys if e.get(k) not in (None, "", 0)} | {"id": e["id"], "status": e["status"]}


@mcp.tool()
def list_sending_accounts() -> dict:
    """Sending Gmail accounts with today's usage and remaining daily capacity (no passwords)."""
    return {"accounts": engine.account_usage(), "official_inbox": settings.official_inbox,
            "remaining_today": engine.remaining_capacity_today()}


@mcp.tool()
def check_previously_contacted(emails: list[str]) -> dict:
    """Check which addresses were already emailed or are suppressed (bounced / opted out)."""
    contacted = db.previously_contacted(emails)
    suppressed = [e for e in emails if db.is_suppressed(e)]
    return {"already_in_a_campaign": contacted, "suppressed": suppressed,
            "fresh": [e for e in emails if e not in contacted and e not in suppressed]}


@mcp.tool()
def create_campaign(name: str, notes: str = "", track_opens: bool = False, track_clicks: bool = False) -> dict:
    """Create a campaign. Open/click tracking only works once the tracking worker is set up;
    leaving it off gives plain-text emails, which deliver best."""
    cid = db.create_campaign(name, notes, track_opens, track_clicks)
    return {"campaign_id": cid, "tracking_available": settings.tracking_enabled}


@mcp.tool()
def list_campaigns() -> list[dict]:
    """All campaigns with their counts."""
    out = []
    for c in db.rows("SELECT * FROM campaigns ORDER BY id DESC"):
        s = stats.summary(c["id"])
        out.append({"id": c["id"], "name": c["name"], "status": c["status"], "created_at": c["created_at"],
                    "pending_review": s["pending_review"], "queued": s["queued"], "sent": s["sent"],
                    "replied": s["replied"], "bounced": s["bounced"]})
    return out


@mcp.tool()
def add_drafts(campaign_id: int, drafts: list[Draft], allow_recontact: bool = False) -> dict:
    """Add personalised drafts to a campaign. They go to the review queue as 'pending_review'.
    Invalid, suppressed and already-contacted addresses are skipped and reported."""
    result = db.add_email_drafts(campaign_id, [d.model_dump() for d in drafts], allow_recontact)
    warnings = {}
    for a in result["added"]:
        e = db.row("SELECT * FROM emails WHERE id=?", (a["id"],))
        w = mailer.lint(e)
        if w:
            warnings[a["email"]] = w
    result["warnings"] = warnings
    result["review_url"] = f"http://127.0.0.1:8000/review?campaign={campaign_id}"
    return result


@mcp.tool()
def list_emails(campaign_id: int | None = None,
                status: Literal["pending_review", "approved", "rejected", "sent", "failed", "bounced", "all"] = "all",
                limit: int = 100) -> list[dict]:
    """List emails, optionally filtered by campaign and status."""
    sql, p = "SELECT * FROM emails WHERE 1=1", []
    if campaign_id:
        sql += " AND campaign_id=?"
        p.append(campaign_id)
    if status != "all":
        sql += " AND status=?"
        p.append(status)
    sql += " ORDER BY id DESC LIMIT ?"
    p.append(limit)
    return [_brief(e) for e in db.rows(sql, p)]


@mcp.tool()
def get_email(email_id: int) -> dict:
    """Full detail of one email, including body and event timeline."""
    e = db.row("SELECT * FROM emails WHERE id=?", (email_id,))
    if not e:
        return {"error": "not found"}
    e.pop("token", None)
    e["events"] = db.rows("SELECT type, detail, at FROM events WHERE email_id=? ORDER BY at", (email_id,))
    e["warnings"] = mailer.lint(e)
    return e


@mcp.tool()
def update_draft(email_id: int, subject: str | None = None, body: str | None = None,
                 notes: str | None = None, sender_account: str | None = None) -> dict:
    """Revise a draft that is still pending review (or rejected, which sends it back to review)."""
    e = db.row("SELECT * FROM emails WHERE id=?", (email_id,))
    if not e:
        return {"error": "not found"}
    if e["status"] not in ("pending_review", "rejected"):
        return {"error": f"cannot edit an email with status {e['status']}"}
    if sender_account and not settings.account(sender_account):
        return {"error": f"unknown sender_account {sender_account}"}
    with db.tx() as conn:
        conn.execute(
            """UPDATE emails SET subject=COALESCE(?,subject), body=COALESCE(?,body), notes=COALESCE(?,notes),
               sender_account=COALESCE(?,sender_account), status='pending_review', updated_at=? WHERE id=?""",
            (subject, body, notes, sender_account, db.iso(), email_id))
        db.add_event(conn, email_id, "edited", "revised via Claude")
    e = db.row("SELECT * FROM emails WHERE id=?", (email_id,))
    return {"ok": True, "status": e["status"], "warnings": mailer.lint(e)}


@mcp.tool()
def get_stats(campaign_id: int | None = None) -> dict:
    """Dashboard numbers: sent, delivered, bounced, opens, clicks, replies, rates, per-account and seed-test spam placement."""
    return {"summary": stats.summary(campaign_id), "per_account": stats.per_account(campaign_id),
            "spam_placement_seed_tests": stats.seed_summary(),
            "note": "Recipient spam folders are invisible to senders; spam figures come from seed tests to your own inboxes."}


@mcp.tool()
def get_engagement(kind: Literal["opened", "clicked", "replied", "bounced", "no_engagement"],
                   campaign_id: int | None = None) -> list[dict]:
    """Who opened / clicked / replied / bounced, or who has shown no engagement after 5 days (follow-up candidates)."""
    items = stats.no_engagement(campaign_id) if kind == "no_engagement" else stats.engagement_list(kind, campaign_id)
    return [_brief(e) for e in items]


if __name__ == "__main__":
    mcp.run()
