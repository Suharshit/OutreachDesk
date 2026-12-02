"""Web UI (FastAPI + Jinja). Runs on http://127.0.0.1:8000 only."""
from __future__ import annotations

import base64
import csv
import hmac
import io
import json
import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware

from . import auth, db, engine, inbox, mailer, stats
from .config import settings

log = logging.getLogger("outreach.web")
HERE = Path(__file__).resolve().parent
PIXEL = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
STATUSES = ["pending_review", "approved", "sent", "bounced", "failed", "rejected"]

_worker: engine.Worker | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _worker
    if storage_ready():
        db.init_db()
    if settings.run_worker:  # local mode; on Vercel an external cron calls /api/tick
        _worker = engine.Worker()
        _worker.start()
    yield
    if _worker:
        _worker.stop_event.set()


def storage_ready() -> bool:
    """On Vercel the filesystem is throwaway, so a Postgres DATABASE_URL is required."""
    return settings.is_postgres or not settings.on_vercel


class AccessLog(BaseHTTPMiddleware):
    """One log line per machine-facing request (connector, cron, discovery), so
    Vercel's runtime logs show what Claude / cron-job.org sent and got back.
    The MCP token and cron key are never logged."""

    WATCH = ("/mcp/", "/.well-known/", "/api/tick")

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if not path.startswith(self.WATCH):
            return await call_next(request)
        shown = path
        if path.startswith("/mcp/"):
            token = path[len("/mcp/"):].strip("/")
            ok = _secret_ok(token, settings.mcp_token)
            shown = f"/mcp/<{'token ok' if ok else 'WRONG TOKEN, len=%d' % len(token)}>" + ("/" if path.endswith("/") else "")
        rpc = ""
        if request.method == "POST" and path.startswith("/mcp/"):
            body = await request.body()
            try:
                payload = json.loads(body or b"null")
                items = payload if isinstance(payload, list) else [payload]
                rpc = ",".join(str(m.get("method")) for m in items if isinstance(m, dict))
                if any(isinstance(m, dict) and m.get("method") == "initialize" for m in items):
                    pv = next(m.get("params", {}).get("protocolVersion") for m in items if m.get("method") == "initialize")
                    rpc += f" protocolVersion={pv}"
            except Exception:  # noqa: BLE001
                rpc = "unparseable body"
        response = await call_next(request)
        log.warning("machine-request %s %s -> %s rpc=[%s] accept=%r ua=%r", request.method, shown,
                    response.status_code, rpc, request.headers.get("accept", ""), request.headers.get("user-agent", "")[:80])
        return response


class EnsureDb(BaseHTTPMiddleware):
    """Creates tables on first use (serverless may skip the lifespan hook) and
    shows the setup page when hosted without a database."""

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path.startswith(("/static/", "/healthz", "/login", "/auth/", "/logout", "/favicon.ico", "/.well-known/")):
            return await call_next(request)
        if not storage_ready():
            return HTMLResponse(SETUP_HTML, status_code=503)
        db.init_db()
        return await call_next(request)


SETUP_HTML = """<!doctype html><meta charset=utf-8><title>Outreach Desk setup</title>
<link rel=stylesheet href=/static/style.css><main><div class=card><h1>Almost there</h1>
<p>Outreach Desk is deployed but has no database yet. Add a Neon <code>DATABASE_URL</code> in
Vercel → Project → Settings → Environment Variables, then redeploy. See README → Hosted setup.</p></div></main>"""

app = FastAPI(title="Outreach Desk", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
# order matters: the last one added runs first (Session must wrap LoginRequired)
app.add_middleware(EnsureDb)
app.add_middleware(auth.LoginRequired)
app.add_middleware(SessionMiddleware, secret_key=settings.session_secret or secrets.token_hex(32),
                   session_cookie="od_session", max_age=60 * 60 * 24 * 30, same_site="lax",
                   https_only=settings.on_vercel)
app.add_middleware(AccessLog)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")


def _localtime(value: str | None, fmt: str = "%d %b %H:%M") -> str:
    dt = db.parse_iso(value) if value else None
    return dt.astimezone(settings.timezone).strftime(fmt) if dt else ""


templates.env.filters["lt"] = _localtime
templates.env.globals["settings"] = settings


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    ctx.setdefault("msg", request.query_params.get("msg", ""))
    ctx.setdefault("user", auth.current_user(request))
    ctx.setdefault("paused", engine.is_paused())
    ctx.setdefault("pending_count", db.scalar("SELECT COUNT(*) FROM emails WHERE status='pending_review'") or 0)
    qs = "&".join(f"{k}={quote(v)}" for k, v in request.query_params.multi_items() if k != "msg")
    ctx.setdefault("here", request.url.path + (f"?{qs}" if qs else ""))
    return templates.TemplateResponse(request, name, ctx)


def back(url: str, msg: str = "") -> RedirectResponse:
    if not url.startswith("/"):
        url = "/"  # only local redirects
    path, _, frag = url.partition("#")
    if msg:
        path += ("&" if "?" in path else "?") + "msg=" + quote(msg)
    return RedirectResponse(path + (f"#{frag}" if frag else ""), status_code=303)


def campaigns_list() -> list[dict]:
    return db.rows("SELECT * FROM campaigns ORDER BY id DESC")


# ---------------------------------------------------------------- dashboard

@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, campaign: int | None = None):
    cid = campaign or None
    return render(
        request, "dashboard.html",
        campaigns=campaigns_list(), campaign_id=cid,
        s=stats.summary(cid), series=stats.daily_series(14, cid), accounts=stats.per_account(cid),
        seed=stats.seed_summary(),
        opened=stats.engagement_list("opened", cid, 25), clicked=stats.engagement_list("clicked", cid, 25),
        replied=stats.engagement_list("replied", cid, 25), bounced=stats.engagement_list("bounced", cid, 25),
        quiet=stats.no_engagement(cid)[:25],
        in_window=engine.in_send_window(), next_send=db.kv_get("next_send_at"),
        last_inbox=db.kv_get("last_inbox_check"), last_sync=db.kv_get("last_tracking_sync"),
        capacity=engine.remaining_capacity_today(),
    )


# ---------------------------------------------------------------- campaigns

@app.get("/campaigns", response_class=HTMLResponse)
def campaigns_page(request: Request):
    items = []
    for c in campaigns_list():
        items.append({**c, "s": stats.summary(c["id"])})
    return render(request, "campaigns.html", items=items)


@app.post("/campaigns")
def campaigns_create(name: str = Form(...), notes: str = Form(""), track_opens: str = Form(""),
                     track_clicks: str = Form("")):
    cid = db.create_campaign(name, notes, bool(track_opens), bool(track_clicks))
    return back(f"/campaigns/{cid}", "Campaign created")


@app.get("/campaigns/{cid}", response_class=HTMLResponse)
def campaign_detail(request: Request, cid: int, status: str = "all", q: str = ""):
    c = db.row("SELECT * FROM campaigns WHERE id=?", (cid,))
    if not c:
        return back("/campaigns", "Campaign not found")
    sql, p = "SELECT * FROM emails WHERE campaign_id=?", [cid]
    if status != "all":
        sql += " AND status=?"
        p.append(status)
    if q:
        sql += (" AND (lower(to_email) LIKE ? OR lower(founder_name) LIKE ? OR lower(company) LIKE ?"
                " OR lower(subject) LIKE ?)")
        p += [f"%{q.lower()}%"] * 4
    sql += " ORDER BY id"
    return render(request, "campaign.html", c=c, emails=db.rows(sql, p), status=status, q=q,
                  statuses=STATUSES, s=stats.summary(cid), accounts=settings.accounts)


@app.post("/campaigns/{cid}/settings")
def campaign_settings(cid: int, name: str = Form(...), notes: str = Form(""), track_opens: str = Form(""),
                      track_clicks: str = Form(""), status: str = Form("active")):
    with db.db() as conn:
        conn.execute("UPDATE campaigns SET name=?, notes=?, track_opens=?, track_clicks=?, status=? WHERE id=?",
                     (name, notes, int(bool(track_opens)), int(bool(track_clicks)), status, cid))
    return back(f"/campaigns/{cid}", "Saved")


@app.post("/campaigns/{cid}/import")
async def campaign_import(cid: int, file: UploadFile):
    """CSV with columns: founder_name,email,company,subject,body[,sender_account,notes]"""
    text = (await file.read()).decode("utf-8-sig")
    items = list(csv.DictReader(io.StringIO(text)))
    res = db.add_email_drafts(cid, items)
    return back(f"/campaigns/{cid}", f"Imported {len(res['added'])}, skipped {len(res['skipped'])}"
                + (": " + "; ".join(f"{s['email']} ({s['reason']})" for s in res['skipped'][:5]) if res["skipped"] else ""))


@app.get("/campaigns/{cid}/export.csv")
def campaign_export(cid: int):
    data = db.rows("SELECT * FROM emails WHERE campaign_id=? ORDER BY id", (cid,))
    cols = ["id", "founder_name", "company", "to_email", "subject", "status", "sent_from", "sent_at",
            "first_opened_at", "open_count", "first_clicked_at", "click_count", "replied_at", "reply_snippet",
            "bounced_at", "bounce_reason", "opted_out", "error"]
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    w.writerows(data)
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f"attachment; filename=campaign-{cid}.csv"})


@app.post("/campaigns/{cid}/bulk")
async def campaign_bulk(request: Request, cid: int):
    form = await request.form()
    ids = [int(i) for i in form.getlist("ids")]
    action = form.get("action")
    n = _bulk(ids, action)
    return back(f"/campaigns/{cid}", f"{action}: {n} email(s)")


def _bulk(ids: list[int], action: str) -> int:
    n = 0
    with db.tx() as conn:
        for i in ids:
            e = conn.execute("SELECT status FROM emails WHERE id=?", (i,)).fetchone()
            if not e:
                continue
            st = e["status"]
            if action == "approve" and st in ("pending_review",):
                conn.execute("UPDATE emails SET status='approved', approved_at=?, updated_at=? WHERE id=?",
                             (db.iso(), db.iso(), i))
                db.add_event(conn, i, "approved")
            elif action == "reject" and st in ("pending_review", "approved", "failed"):
                conn.execute("UPDATE emails SET status='rejected', updated_at=? WHERE id=?", (db.iso(), i))
                db.add_event(conn, i, "rejected")
            elif action == "unapprove" and st == "approved":
                conn.execute("UPDATE emails SET status='pending_review', approved_at=NULL, updated_at=? WHERE id=?",
                             (db.iso(), i))
                db.add_event(conn, i, "unapproved")
            elif action == "retry" and st == "failed":
                conn.execute("UPDATE emails SET status='approved', error=NULL, approved_at=?, updated_at=? WHERE id=?",
                             (db.iso(), db.iso(), i))
                db.add_event(conn, i, "approved", "retry after failure")
            elif action == "restore" and st == "rejected":
                conn.execute("UPDATE emails SET status='pending_review', updated_at=? WHERE id=?", (db.iso(), i))
                db.add_event(conn, i, "restored")
            else:
                continue
            n += 1
    return n


# ------------------------------------------------------------------ review

@app.get("/review", response_class=HTMLResponse)
def review(request: Request, campaign: int | None = None):
    sql, p = "SELECT e.*, c.name AS campaign FROM emails e JOIN campaigns c ON c.id=e.campaign_id WHERE e.status='pending_review'", []
    if campaign:
        sql += " AND e.campaign_id=?"
        p.append(campaign)
    sql += " ORDER BY e.id LIMIT 200"
    items = db.rows(sql, p)
    for e in items:
        e["warnings"] = mailer.lint(e)
        e["preview_subject"] = mailer.fill_placeholders(e["subject"], e)
        acc = settings.account(e["sender_account"]) or (settings.enabled_accounts[0] if settings.enabled_accounts else None)
        body = mailer.fill_placeholders(e["body"], e).rstrip()
        if acc and acc.signature and acc.signature.strip() not in body:
            body += "\n\n" + acc.signature.strip()
        e["preview_body"] = body
        e["contacted"] = db.rows("SELECT campaign_id, status FROM emails WHERE lower(to_email)=? AND id!=? "
                                 "AND status!='rejected'", (e["to_email"].lower(), e["id"]))
    return render(request, "review.html", items=items, campaigns=campaigns_list(), campaign_id=campaign,
                  accounts=settings.accounts)


@app.post("/emails/{eid}/save")
def email_save(request: Request, eid: int, subject: str = Form(...), body: str = Form(...),
               sender_account: str = Form(""), action: str = Form("save"), back_to: str = Form("/review")):
    e = db.row("SELECT * FROM emails WHERE id=?", (eid,))
    if not e:
        return back(back_to, "Not found")
    if e["status"] not in ("pending_review", "rejected", "approved"):
        return back(back_to, f"Cannot edit: status is {e['status']}")
    with db.tx() as conn:
        conn.execute("UPDATE emails SET subject=?, body=?, sender_account=?, updated_at=? WHERE id=?",
                     (subject.strip(), body.replace("\r\n", "\n").strip(), sender_account, db.iso(), eid))
        if subject.strip() != e["subject"] or body.replace("\r\n", "\n").strip() != e["body"]:
            db.add_event(conn, eid, "edited", "edited in review")
    if action == "approve":
        _bulk([eid], "approve")
        return back(f"{back_to}#next", f"Approved {e['to_email']}")
    if action == "reject":
        _bulk([eid], "reject")
        return back(back_to, f"Rejected {e['to_email']}")
    if action == "test":
        r = engine.send_test(eid)
        return back(f"{back_to}#e{eid}", f"Test sent to {r['to']}" if r["ok"] else f"Test failed: {r['error']}")
    return back(f"{back_to}#e{eid}", "Saved")


@app.post("/review/approve")
async def review_approve(request: Request):
    form = await request.form()
    ids = [int(i) for i in form.getlist("ids")]
    n = _bulk(ids, "approve")
    return back(form.get("back_to") or "/review", f"Approved {n} email(s). They will send inside the send window.")


@app.get("/emails/{eid}", response_class=HTMLResponse)
def email_detail(request: Request, eid: int):
    e = db.row("SELECT e.*, c.name AS campaign, c.track_opens, c.track_clicks FROM emails e "
               "JOIN campaigns c ON c.id=e.campaign_id WHERE e.id=?", (eid,))
    if not e:
        return back("/", "Not found")
    events = db.rows("SELECT * FROM events WHERE email_id=? ORDER BY at, id", (eid,))
    return render(request, "email.html", e=e, events=events, warnings=mailer.lint(e), accounts=settings.accounts)


@app.post("/emails/{eid}/action")
def email_action(eid: int, action: str = Form(...)):
    if action == "send_now":
        r = engine.send_email(eid)
        return back(f"/emails/{eid}", f"Sent from {r['from']}" if r["ok"] else f"Not sent: {r['error']}")
    n = _bulk([eid], action)
    return back(f"/emails/{eid}", f"{action}: done" if n else f"{action}: not applicable")


# ---------------------------------------------------------------- accounts

@app.get("/accounts", response_class=HTMLResponse)
def accounts_page(request: Request):
    return render(request, "accounts.html", accounts=stats.per_account(),
                  checks=json.loads(db.kv_get("account_checks", "{}") or "{}"),
                  in_window=engine.in_send_window(), next_send=db.kv_get("next_send_at"),
                  queued=db.scalar("SELECT COUNT(*) FROM emails WHERE status='approved'") or 0)


@app.post("/accounts/test")
def accounts_test():
    checks = {}
    for a in settings.accounts:
        ok1, m1 = mailer.test_login(a)
        ok2, m2 = inbox.test_imap(a.email)
        checks[a.email] = {"ok": ok1 and ok2, "msg": f"{m1} · {m2}"}
    if settings.official_inbox:
        ok, m = inbox.test_imap(settings.official_inbox)
        checks[settings.official_inbox] = {"ok": ok, "msg": m}
    db.kv_set("account_checks", json.dumps(checks))
    return back("/accounts", "Connection test finished")


@app.post("/pause")
def pause():
    engine.set_paused(True)
    return back("/accounts", "Sending paused")


@app.post("/resume")
def resume():
    engine.set_paused(False)
    return back("/accounts", "Sending resumed")


@app.post("/sync")
def sync_now(back_to: str = Form("/")):
    msgs = []
    try:
        res = inbox.check_all_mailboxes()
        r = sum(x.get("replies", 0) for x in res)
        b = sum(x.get("bounces", 0) for x in res)
        errs = [x["mailbox"] for x in res if x.get("error")]
        msgs.append(f"{r} new repl{'y' if r == 1 else 'ies'}, {b} bounce(s)" + (f"; IMAP errors: {', '.join(errs)}" if errs else ""))
    except Exception as ex:  # noqa: BLE001
        msgs.append(f"Inbox check failed: {ex}")
    try:
        t = engine.sync_tracking()
        if not t.get("skipped"):
            msgs.append(f"{t['pulled']} tracking event(s)")
    except Exception as ex:  # noqa: BLE001
        msgs.append(f"Tracking sync failed: {ex}")
    try:
        n = inbox.check_seed_tests()
        if n:
            msgs.append(f"{n} seed result(s)")
    except Exception as ex:  # noqa: BLE001
        msgs.append(f"Seed check failed: {ex}")
    return back(back_to, " · ".join(msgs))


# ---------------------------------------------------------- deliverability

@app.get("/deliverability", response_class=HTMLResponse)
def deliverability(request: Request):
    tests = db.rows("SELECT * FROM seed_tests ORDER BY id DESC LIMIT 200")
    sample = db.row("SELECT subject, body FROM emails WHERE status IN ('approved','pending_review','sent') ORDER BY id DESC LIMIT 1")
    return render(request, "deliverability.html", tests=tests, seed=stats.seed_summary(),
                  suppression=db.rows("SELECT * FROM suppression ORDER BY added_at DESC"),
                  quiet=stats.no_engagement(), sample=sample or {"subject": "", "body": ""},
                  accounts=settings.accounts)


@app.post("/deliverability/seed")
def seed(subject: str = Form(...), body: str = Form(...)):
    r = engine.run_seed_test(subject, body.replace("\r\n", "\n"))
    msg = f"Seed batch {r['batch']}: {r['sent']} sent. Results appear after 'Check now' in a few minutes."
    if r["errors"]:
        msg += " Errors: " + "; ".join(r["errors"][:3])
    return back("/deliverability", msg)


@app.post("/suppression/add")
def suppression_add(email: str = Form(...), reason: str = Form("manual")):
    with db.db() as conn:
        db.suppress(conn, email.strip(), reason)
    return back("/deliverability", f"{email} suppressed")


@app.post("/suppression/remove")
def suppression_remove(email: str = Form(...)):
    with db.db() as conn:
        conn.execute("DELETE FROM suppression WHERE email=?", (email.lower(),))
    return back("/deliverability", f"{email} removed from suppression")


# --------------------------------------------- local tracking (testing only)

@app.get("/o/{token}.gif")
def track_open(request: Request, token: str):
    engine.record_tracking(token, "open", user_agent=request.headers.get("user-agent", ""))
    return Response(PIXEL, media_type="image/gif", headers={"Cache-Control": "no-store, max-age=0"})


@app.get("/c/{token}/{sig}")
def track_click(request: Request, token: str, sig: str, u: str):
    url = u  # already percent-decoded by FastAPI
    if not url.startswith(("http://", "https://")) or not mailer.verify(token, url, sig):
        return Response("Invalid link", status_code=400)
    engine.record_tracking(token, "click", url, request.headers.get("user-agent", ""))
    return RedirectResponse(url, status_code=302)


# ------------------------------------------------------------- sign-in

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, error: str = ""):
    configured = bool(settings.google_client_id and settings.google_client_secret and settings.session_secret)
    return templates.TemplateResponse(request, "login.html", {
        "configured": configured, "error": error, "allowed": settings.allowed_emails,
        "redirect_uri": auth.redirect_uri(request)})


@app.get("/auth/google")
def auth_google(request: Request):
    if not settings.google_client_id:
        return RedirectResponse("/login", status_code=303)
    return auth.google_redirect(request)


@app.get("/auth/callback")
async def auth_callback(request: Request):
    ok, message = await auth.google_callback(request)
    if ok:
        return RedirectResponse("/", status_code=303)
    return RedirectResponse(f"/login?error={quote(message)}", status_code=303)


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/healthz")
def healthz():
    return {"ok": True, "database": "postgres" if settings.is_postgres else "sqlite",
            "storage_ready": storage_ready(), "login": settings.login_required}


# ------------------------------------------------ cron entry point (hosted)

def _secret_ok(given: str, expected: str) -> bool:
    return bool(expected) and bool(given) and hmac.compare_digest(given, expected)


@app.api_route("/api/tick", methods=["GET", "POST"])
def api_tick(request: Request, key: str = "", inbox: int = 0):
    """Called every few minutes by an external cron (and once a day by Vercel Cron).
    Sends at most one email per call; checks replies every INBOX_CHECK_MINUTES."""
    bearer = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if not (_secret_ok(bearer, settings.cron_secret) or _secret_ok(key, settings.cron_secret)):
        return JSONResponse({"error": "unauthorised"}, status_code=401)
    if not engine.in_send_window() and not inbox:
        # keep the database asleep outside the window (Neon free plan counts awake hours)
        return {"skipped": "outside send window"}
    return engine.run_cycle(check_inbox=True if inbox else None)


# ------------------------------------------------- MCP connector (hosted)

@app.api_route("/.well-known/{rest:path}", methods=["GET", "HEAD"])
def well_known(rest: str):
    """Claude's connector first looks for OAuth metadata here. The connector uses
    the secret in its URL instead of OAuth, so answer a plain JSON 404 (a redirect
    to the HTML login page makes the client give up with "couldn't reach")."""
    return JSONResponse({"error": "not found"}, status_code=404)


@app.post("/mcp/{token}")
async def mcp_endpoint(request: Request, token: str):
    if not _secret_ok(token, settings.mcp_token):
        return JSONResponse({"error": "not found"}, status_code=404)
    from . import mcp_http
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
                            status_code=400)
    result = await mcp_http.handle(payload)
    if result is None:
        return Response(status_code=202)
    return JSONResponse(result)


@app.post("/mcp/{token}/")
async def mcp_endpoint_slash(request: Request, token: str):
    return await mcp_endpoint(request, token)


@app.api_route("/mcp/{token}", methods=["GET", "DELETE", "HEAD"])
@app.api_route("/mcp/{token}/", methods=["GET", "DELETE", "HEAD"])
def mcp_no_stream(token: str):
    # Stateless server: no server-to-client SSE stream. 405 is what the MCP spec expects here.
    return Response(status_code=405, headers={"Allow": "POST"})
