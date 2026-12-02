"""End-to-end flow. Tests run in file order and share one database."""
import asyncio
import email
import re
import threading

from outreach import db, engine, inbox, stats
from outreach.config import settings

STATE: dict = {}


def _draft(name, addr, company, subject, body, **kw):
    from outreach.mcp_tools import Draft
    return Draft(founder_name=name, email=addr, company=company, subject=subject, body=body, **kw)


def test_mcp_tools_add_drafts(client):
    from outreach import mcp_tools as M
    cid = M.create_campaign("Test SaaS founders", "angle", track_opens=True, track_clicks=True)["campaign_id"]
    STATE["cid"] = cid
    drafts = [
        _draft("Asha Rao", "asha@example.com", "Example Labs", "Asha, your PM post",
               "Hi {{first_name}},\n\nLoved the {{company}} post: https://example.com/s?a=1&b=two%20words\n\nWorth a chat?",
               notes="research"),
        _draft("Bo Li", "bo@example.com", "BoCo", "FREE offer!!", "Hi [first name], click here, guaranteed"),
        _draft("Bad", "not-an-email", "", "x", "y"),
        _draft("Cy", "cy@example.com", "CyCo", "Hi Cy", "Hello Cy", sender_account="a2@gmail.com"),
        _draft("Dee", "dee@example.com", "DeeCo", "Hi Dee", "Hello Dee"),
        _draft("Eve", "eve@example.com", "EveCo", "Hi Eve", "Hello Eve"),
        _draft("Fay", "fay@example.com", "FayCo", "Hi Fay", "Hello Fay"),
    ]
    r = M.add_drafts(cid, drafts)
    assert [a["email"] for a in r["added"]] == ["asha@example.com", "bo@example.com", "cy@example.com",
                                                "dee@example.com", "eve@example.com", "fay@example.com"]
    assert r["skipped"][0]["reason"] == "invalid email address"
    assert any("Spam-trigger" in w for w in r["warnings"]["bo@example.com"])
    assert M.add_drafts(cid, drafts[:1])["skipped"][0]["reason"].startswith("already in campaign")
    assert M.check_previously_contacted(["asha@example.com", "new@x.com"])["fresh"] == ["new@x.com"]
    assert M.update_draft(r["added"][1]["id"], body="Hi {{first_name}}, short note.")["ok"]
    STATE["ids"] = {a["email"]: a["id"] for a in r["added"]}


def test_pages_render(client):
    for path in ["/", "/campaigns", f"/campaigns/{STATE['cid']}", "/review", "/accounts", "/deliverability",
                 f"/emails/{STATE['ids']['asha@example.com']}", f"/campaigns/{STATE['cid']}?status=all&q=ASHA",
                 "/login", "/healthz"]:
        r = client.get(path)
        assert r.status_code == 200, (path, r.text[:500])


def test_review_approve_and_send_with_rotation(client, smtp_sink):
    ids = STATE["ids"]
    asha = ids["asha@example.com"]
    body = db.row("SELECT body FROM emails WHERE id=?", (asha,))["body"]
    r = client.post(f"/emails/{asha}/save", data={"subject": "Asha, your PM post", "body": body, "action": "test",
                                                   "back_to": "/review"}, follow_redirects=False)
    assert "Test%20sent" in r.headers["location"]
    client.post(f"/emails/{asha}/save", data={"subject": "Asha, your PM post", "body": body, "action": "approve",
                                              "back_to": "/review"}, follow_redirects=False)
    client.post("/review/approve", data={"ids": [str(ids[e]) for e in ("cy@example.com", "dee@example.com",
                                                                        "eve@example.com", "fay@example.com")]})
    client.post(f"/emails/{ids['bo@example.com']}/save", data={"subject": "x", "body": "y", "action": "reject"})
    results = [engine.tick() for _ in range(6)]
    sent = [r for r in results if r and r.get("ok")]
    assert len(sent) == 4  # 2 accounts x daily_limit 2
    assert sorted(x["from"] for x in sent) == ["a1@gmail.com", "a1@gmail.com", "a2@gmail.com", "a2@gmail.com"]
    cy = db.row("SELECT sent_from FROM emails WHERE id=?", (ids["cy@example.com"],))
    assert cy["sent_from"] == "a2@gmail.com"  # honoured preferred sender
    assert db.row("SELECT status FROM emails WHERE id=?", (ids["fay@example.com"],))["status"] == "approved"
    msgs = [email.message_from_bytes(m) for m in smtp_sink.messages]
    assert all(m["Reply-To"] == "official@gmail.com" for m in msgs)
    STATE["msgs"] = msgs


def test_test_copies_send_even_in_dry_run(smtp_sink, monkeypatch):
    """DRY_RUN blocks founder emails but never the [TEST] copy to your own inbox."""
    monkeypatch.setattr(settings, "dry_run", True)
    before = len(smtp_sink.messages)
    eid = STATE["ids"]["asha@example.com"]
    assert engine.send_test(eid)["ok"]
    assert len(smtp_sink.messages) == before + 1
    last = email.message_from_bytes(smtp_sink.messages[-1])
    assert last["To"] == "official@gmail.com" and last["Subject"].startswith("[TEST]")
    assert engine.send_test(eid, to="stranger@example.com")["ok"] is False  # never to anyone else


def test_atomic_claim_and_lock():
    fay = STATE["ids"]["fay@example.com"]
    assert db.try_lock("x", 60) and not db.try_lock("x", 60)
    db.unlock("x")
    assert db.try_lock("x", 60)
    db.unlock("x")
    # nobody has capacity, so send_email refuses before claiming
    assert engine.send_email(fay)["ok"] is False
    # simulate a crashed send: stuck in 'sending' for long -> recovered as failed
    db.execute("UPDATE emails SET status='sending', updated_at=? WHERE id=?", ("2000-01-01T00:00:00+00:00", fay))
    assert engine.recover_stuck() == 1
    assert db.row("SELECT status FROM emails WHERE id=?", (fay,))["status"] == "failed"


def test_tracking_open_click(client):
    asha = [m for m in STATE["msgs"] if "asha" in (m["To"] or "") and not m["Subject"].startswith("[TEST]")][0]
    html = [p for p in asha.walk() if p.get_content_type() == "text/html"][0].get_payload(decode=True).decode()
    pixel = re.search(r'src="([^"]+)"', html).group(1).replace("http://testserver", "")
    link = re.search(r'href="([^"]+)"', html).group(1).replace("&amp;", "&").replace("http://testserver", "")
    assert client.get(pixel).headers["content-type"] == "image/gif"
    r = client.get(link, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "https://example.com/s?a=1&b=two%20words"
    assert client.get(link[:-3] + "zzz", follow_redirects=False).status_code == 400
    s = stats.summary(STATE["cid"])
    assert s["opened"] == 1 and s["clicked"] == 1


class FakeIMAP:
    def __init__(self, folders):
        self.folders, self.sel = folders, None

    def select(self, f, readonly=False):
        self.sel = f.strip('"')
        return "OK", [b"1"]

    def response(self, k):
        return k, [b"7"]

    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren \\Junk) "/" "[Gmail]/Spam"']

    def logout(self):
        pass

    def uid(self, cmd, *args):
        box = self.folders.get(self.sel, [])
        if cmd == "SEARCH":
            if args[0] == "X-GM-RAW":
                q = args[1].strip('"')
                if "category:promotions" in q:
                    return "OK", [b""]
                want = re.search(r"rfc822msgid:(\S+)", q).group(1)
                return "OK", [b" ".join(str(u).encode() for u, raw in box if f"<{want}>".encode() in raw)]
            return "OK", [b" ".join(str(u).encode() for u, _ in box)]
        ids = [int(x) for x in args[0].split(",")]
        out = []
        for u, raw in box:
            if u in ids:
                data = raw.split(b"\r\n\r\n")[0] + b"\r\n\r\n" if "HEADER.FIELDS" in args[1] else raw
                out += [(f"{u} (UID {u} BODY[] {{{len(data)}}}".encode(), data), b")"]
        return "OK", out


def _msg(frm, subj, body, extra="", msgid=None):
    mid = msgid or f"<{abs(hash(frm + subj))}@x>"
    return (f"From: {frm}\r\nTo: official@gmail.com\r\nSubject: {subj}\r\nMessage-ID: {mid}\r\n{extra}"
            f"Content-Type: text/plain; charset=utf-8\r\n\r\n{body}\r\n").encode()


def test_inbox_replies_bounces_optout_seed(monkeypatch):
    mid = {r["to_email"]: r["message_id"] for r in db.rows("SELECT to_email, message_id FROM emails WHERE message_id IS NOT NULL")}
    # one seed test row from a1 -> official, already sent
    with db.db() as conn:
        conn.execute("INSERT INTO seed_tests(batch,from_account,to_account,subject,message_id,status,created_at) "
                     "VALUES('b','a1@gmail.com','official@gmail.com','Seed','<seed1@x>','sent',?)", (db.iso(),))
    official = {"INBOX": [
        (1, _msg("Asha Rao <asha@example.com>", "Re: Asha", "Sounds good!\r\n\r\nOn Tue, S wrote:\r\n> Hi",
                 f"In-Reply-To: {mid['asha@example.com']}\r\n")),
        (2, _msg("dee@example.com", "Re: Hi Dee", "Not interested, please remove me.")),
        (3, _msg("eve@example.com", "Automatic reply: Hi Eve", "Out of office", "Auto-Submitted: auto-replied\r\n")),
        (4, _msg("random@else.com", "News", "hello")),
    ], "[Gmail]/Spam": [(9, _msg("a1@gmail.com", "Seed", "seed", msgid="<seed1@x>"))]}
    a2 = {"INBOX": [(1, _msg("Mail Delivery Subsystem <mailer-daemon@googlemail.com>", "Delivery Status Notification",
                             "Your message wasn't delivered to cy@example.com\r\n550 5.1.1 The email account that you "
                             "tried to reach does not exist."))]}
    boxes = {"official@gmail.com": official, "a1@gmail.com": {"INBOX": []}, "a2@gmail.com": a2}
    monkeypatch.setattr(inbox, "imap_connect", lambda addr: FakeIMAP(boxes[addr]))
    res = inbox.check_all_mailboxes()
    tot = {k: sum(x.get(k, 0) for x in res) for k in ("replies", "auto_replies", "bounces", "opt_outs")}
    assert tot == {"replies": 2, "auto_replies": 1, "bounces": 1, "opt_outs": 1}
    again = inbox.check_all_mailboxes()
    assert sum(x.get("replies", 0) for x in again) == 0  # deduped
    assert db.is_suppressed("dee@example.com") and db.is_suppressed("cy@example.com")
    assert inbox.check_seed_tests() == 1
    assert stats.seed_summary()["spam"] == 1
    s = stats.summary(STATE["cid"])
    assert (s["replied"], s["bounced"], s["opted_out"]) == (2, 1, 1)


def test_tick_endpoint(client, monkeypatch):
    assert client.get("/api/tick").status_code == 401
    assert client.get("/api/tick?key=wrong").status_code == 401
    r = client.get("/api/tick", headers={"Authorization": "Bearer cronsecret"})
    assert r.status_code == 200 and "send" in r.json()
    monkeypatch.setattr(engine, "in_send_window", lambda now=None: False)
    assert client.get("/api/tick?key=cronsecret").json() == {"skipped": "outside send window"}


def _rpc(client, method, params=None, id_=1, token="mcptoken123"):
    return client.post(f"/mcp/{token}", json={"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}})


def test_mcp_http(client):
    assert _rpc(client, "initialize", token="nope").status_code == 404
    r = _rpc(client, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "t", "version": "1"}}).json()
    assert r["result"]["serverInfo"]["name"] == "outreach-desk"
    note = client.post("/mcp/mcptoken123", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert note.status_code == 202
    tools = {t["name"]: t for t in _rpc(client, "tools/list").json()["result"]["tools"]}
    assert "add_drafts" in tools and "inputSchema" in tools["add_drafts"]
    assert not any(n in tools for n in ("send", "approve", "send_email"))
    r = _rpc(client, "tools/call", {"name": "get_stats", "arguments": {}}).json()
    assert r["result"]["isError"] is False and "summary" in r["result"]["content"][0]["text"]
    r = _rpc(client, "tools/call", {"name": "get_email", "arguments": {"email_id": "x"}}).json()
    assert r["result"]["isError"] is True
    assert _rpc(client, "nope/method").json()["error"]["code"] == -32601


def test_mcp_initialize_negotiates_handshake_versions_only(client):
    from outreach.mcp_http import negotiate
    for v in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"):
        r = _rpc(client, "initialize", {"protocolVersion": v, "capabilities": {}, "clientInfo": {"name": "c", "version": "1"}})
        assert r.json()["result"]["protocolVersion"] == v
    # unknown or modern-only versions get the newest handshake version, never a discover-era one
    assert negotiate("2026-07-28") == "2025-11-25" and negotiate("zzz") == "2025-11-25" and negotiate(None) == "2025-11-25"
    r = _rpc(client, "server/discover", {})
    assert r.json()["error"]["code"] == -32601  # tells modern clients to fall back to initialize


def test_real_mcp_client_over_http(client):
    """The SDK's own HTTP client (auto mode: discover probe, then initialize fallback) must connect."""
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    transport = httpx.ASGITransport(app=client.app)

    async def main():
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            async with streamable_http_client("http://testserver/mcp/mcptoken123", http_client=http) as streams:
                async with ClientSession(streams[0], streams[1]) as s:
                    await s.initialize()
                    names = [t.name for t in (await s.list_tools()).tools]
                    res = await s.call_tool("list_sending_accounts", {})
                    return names, res
    names, res = asyncio.run(main())
    assert "add_drafts" in names and not getattr(res, "is_error", getattr(res, "isError", False))


def test_connector_requests_are_logged_without_token(client, caplog):
    import logging
    caplog.set_level(logging.WARNING, logger="outreach.web")
    r = _rpc(client, "initialize", {"protocolVersion": "2025-06-18"})
    assert r.status_code == 200 and r.json()["result"]["serverInfo"]["name"] == "outreach-desk"  # body still readable
    assert client.post("/mcp/mcptoken123/", json={"jsonrpc": "2.0", "id": 2, "method": "ping"}).json()["result"] == {}
    assert client.get("/mcp/mcptoken123").status_code == 405
    _rpc(client, "ping", token="wrong")
    text = caplog.text
    assert "mcptoken123" not in text
    assert "token ok" in text and "WRONG TOKEN" in text and "initialize protocolVersion=2025-06-18" in text


def test_well_known_is_plain_404_for_connector_discovery(client, monkeypatch):
    monkeypatch.setattr(settings, "google_client_id", "cid")
    for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp/mcptoken123",
                 "/.well-known/oauth-authorization-server"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 404 and r.headers["content-type"].startswith("application/json")


def test_login_required(client, monkeypatch):
    monkeypatch.setattr(settings, "google_client_id", "cid")
    monkeypatch.setattr(settings, "google_client_secret", "sec")
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert client.post("/pause", follow_redirects=False).status_code in (303, 401)
    assert engine.is_paused() is False
    assert client.get("/healthz").status_code == 200  # public
    r = client.get("/auth/google", follow_redirects=False)
    assert r.headers["location"].startswith("https://accounts.google.com/") and "login_hint=official" in r.headers["location"]
    # pixel stays public
    assert client.get("/o/deadbeefdeadbeef.gif").status_code == 200


def test_concurrent_ticks_send_once(client):
    """Two cron calls at the same moment must not double-send."""
    db.execute("DELETE FROM kv WHERE key='next_send_at'")
    db.execute("UPDATE emails SET status='approved', error=NULL WHERE status='failed'")
    settings.accounts[0].daily_limit = 10
    out = []
    ts = [threading.Thread(target=lambda: out.append(engine.tick())) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sum(1 for r in out if r and r.get("ok")) == 1
    settings.accounts[0].daily_limit = 2


def test_stdio_mcp_server_lists_tools():
    import os
    import sys
    from pathlib import Path
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    ROOT = Path(__file__).resolve().parent.parent

    async def main():
        params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "mcp_server.py")], env=dict(os.environ))
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                return [t.name for t in (await s.list_tools()).tools]
    names = asyncio.run(main())
    assert "add_drafts" in names
