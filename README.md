# Outreach Desk

An in-house cold email desk for the setup in your diagram: three sending Gmail accounts, one official inbox for replies, and Claude to write the personalised emails.

```
Claude ──(MCP: add_drafts)──▶ Review queue ──(you approve)──▶ Sender, which rotates across
                                                              suharshitsingh / suharshitsachdeva / noorplazzz
                                                              (10–15 a day each, random gaps, office hours)
                                                                      │
Founder replies ──Reply-To──▶ suharshit123 ◀──IMAP, read-only── Reply / bounce / opt-out detection
Founder opens / clicks ──▶ Cloudflare tracker (free) ──sync──▶ Dashboard
```

Everything here is free: Python, SQLite, Gmail SMTP/IMAP with app passwords, Cloudflare Workers + D1 for tracking, and Chart.js.

## What it does

| Area | Features |
|---|---|
| **Intake (Claude)** | MCP server for Claude Desktop with these tools: `create_campaign`, `add_drafts` (one personalised subject + body per founder), `check_previously_contacted`, `update_draft`, `list_emails`, `get_stats`, `get_engagement`. Claude **cannot send or approve**. CSV import is there as a fallback. |
| **Manual check** | Review queue with editable subject/body, a choice of sending account, Claude's research notes, a preview as the founder will see it, warnings (leftover placeholders, spam words, too many links, long body, duplicate contact), **Send test to me**, Approve / Reject, and bulk approve. |
| **Sending** | Each email goes out from its own Gmail account (no spoofing), with `Reply-To: suharshit123`. Accounts take turns within their daily limits. There's a send window and send days, plus a random 4–12 minute gap between sends. A global pause button stops everything. Plain text by default. |
| **Tables** | Per-campaign table filterable by status, with search, bulk actions and CSV export. Each email has a detail page with a full timeline. |
| **Dashboard** | Sent, delivered, bounced, opened, clicked, replied (with rates), opted out, spam placement from seed tests, a 14-day chart, per-account health (today/limit, bounce rate, reply rate), and lists of who replied, opened, clicked, bounced or went quiet after 5 days. |
| **Deliverability** | Seed tests that check Inbox, Promotions or Spam for real. Automatic bounce detection. A suppression list (bounces and opt-outs are never emailed again). Auto-replies are recognised and not counted as replies. |

## What the numbers really mean (read once)

- **Replies and bounces are exact.** They are read from Gmail over IMAP.
- **Spam:** no sender can look inside a founder's spam folder, and that includes paid tools. "Spam" on the dashboard comes from **seed tests**: the tool sends your real copy to your own mailboxes and checks which folder it landed in. Use it before every new template. Seeds between your own accounts read a little better than a stranger's inbox would, so also run a free external test now and then (for example mail-tester.com).
- **Opens are approximate.** Apple Mail pre-loads images (false opens), some clients block images (missed opens), and viewing the email in your own Sent folder can register too. Opens in the first 60 seconds are ignored for that reason.
- **Tracking costs some deliverability.** The pixel and rewritten links make the email HTML and less personal-looking. Leave tracking **off** for first-touch emails and judge by replies. If you want opens, turn it on for one campaign and compare its seed test and reply rate.

## Setup (about 30 minutes, once)

### 1. Install
Python 3.11 or newer.
```bash
cd outreach-desk
python -m venv .venv
.venv\Scripts\activate          # Windows   (macOS/Linux: source .venv/bin/activate)
pip install -r requirements.txt
```

### 2. Gmail app passwords (all 4 accounts)
For each of suharshitsingh, suharshitsachdeva, noorplazzz **and** suharshit123:
1. Turn on 2-Step Verification (myaccount.google.com → Security).
2. Go to myaccount.google.com/apppasswords, create one called "Outreach Desk", and copy the 16 characters.

The official inbox's password is only used to **read** replies. It never sends.

### 3. Config
```bash
copy .env.example .env                    # macOS/Linux: cp
copy accounts.example.json accounts.json
```
- `accounts.json`: your three sending accounts, their app passwords, `daily_limit` (start at 10–12) and each one's signature. The signature is added to every email automatically, so Claude shouldn't write one.
- `.env`: set `OFFICIAL_INBOX_APP_PASSWORD`, plus your window and days if you want something different.

Both files stay on your laptop (they're in `.gitignore`). Passwords never go into the database or through Claude.

### 4. Run
```bash
python run.py
```
Open http://127.0.0.1:8000, go to **Accounts & sending**, and click **Test connections**. Every account should show OK.

`DRY_RUN=true` is on by default, so you can go through the whole flow first: drafts, review, approve and "send" all work without anything being sent. Use **Send test to me** to see a real email arrive in suharshit123, then set `DRY_RUN=false` and restart.

> The app sends only while it is running. Keep it open during your send window. On Windows you can add it to Task Scheduler so it starts at log-in.

### 5. Connect Claude (MCP)
Claude Desktop → Settings → Developer → Edit Config. Add the following to `claude_desktop_config.json` (use your real paths):

```json
{
  "mcpServers": {
    "outreach-desk": {
      "command": "C:\\Users\\YOU\\outreach-desk\\.venv\\Scripts\\python.exe",
      "args": ["C:\\Users\\YOU\\outreach-desk\\mcp_server.py"]
    }
  }
}
```
Restart Claude Desktop. "outreach-desk" should now appear in the tools menu.

**How a session goes:**
> Here are 25 founders (name, email, company, notes on each). Check who I've already contacted, create a campaign called "Dec W1 – SaaS founders", and add one personalised email per founder: under 100 words, a specific line about their recent post, one soft ask, and the line "If this isn't relevant, just reply 'no' and I won't follow up."

Claude creates the campaign, skips duplicates, suppressed or invalid addresses, and returns any warnings. You then open **Review**, read and edit, click **Send test to me** for one, and **Approve**. The sender handles the rest.

### 6. Tracking (optional, free): Cloudflare Worker
Skip this if you only care about replies. You need a free Cloudflare account and Node.js.
```bash
cd tracker-worker
npx wrangler login
npx wrangler d1 create outreach-tracker          # copy the database_id into wrangler.toml
npx wrangler d1 execute outreach-tracker --remote --file=schema.sql
npx wrangler secret put SECRET                    # paste a long random string
npx wrangler deploy                               # prints https://outreach-tracker.<you>.workers.dev
```
In `.env`, set `TRACKING_BASE_URL` to that URL and `TRACKING_SECRET` to the same random string, then restart. Tick "Track opens/clicks" on the campaigns you want tracked. The app pulls events every 2 minutes.

Click links are signed (HMAC), so the tracker can't be used as an open redirect. It only stores the token, event type, URL, user agent and time.

## Daily routine
1. Ask Claude to add today's drafts, and check **Review** (badge count in the nav).
2. Approve. The emails go out across the window, about 30–45 a day over three accounts.
3. Answer replies in suharshit123. To reply *as* the account the founder wrote to, set that address up under Gmail → Settings → Accounts → "Send mail as" (or switch into that account).
4. Look at the **Dashboard** once a day. If one account's bounce rate rises above about 3%, or its seed test lands in spam, lower its `daily_limit` or pause it (`"enabled": false`).

## Guardrails built in
- Nothing is sent without your approval, and Claude has no send tool.
- Duplicate check across all campaigns, plus a suppression list (bounces, "not interested / remove me" replies, and manual entries).
- Per-account daily caps, a send window, random gaps, and plain text by default.
- Opt-out wording in replies is detected automatically. Keep a one-line opt-out in your copy: it's polite, it lowers spam complaints, and it keeps you on the right side of anti-spam rules (CAN-SPAM, GDPR for EU founders, and so on).

## Files
```
run.py                 start the web app (also runs the background sender)
mcp_server.py          MCP server Claude Desktop launches
outreach/config.py     .env + accounts.json loading
outreach/db.py         SQLite schema and helpers (data/outreach.db)
outreach/mailer.py     builds messages, lint warnings, SMTP
outreach/engine.py     rotation, caps, window, gaps, seed tests, tracking sync, worker thread
outreach/inbox.py      IMAP: replies, auto-replies, bounces, opt-outs, seed placement
outreach/stats.py      dashboard numbers
outreach/web.py        pages and actions
tracker-worker/        Cloudflare Worker for opens/clicks
sample_drafts.csv      CSV import format
```

## Good next steps
- **Follow-ups:** a "send follow-up after N days if no reply" step, drafted by Claude and reviewed the same way.
- **Subject A/B:** two subjects per campaign, compared on reply rate.
- **Your own domain later:** sending from a domain (with SPF/DKIM/DMARC) unlocks Google Postmaster Tools and scales past personal Gmail. It isn't free, so it's left out here.

## Troubleshooting
- `535 5.7.8 Username and Password not accepted`: wrong or missing app password, or 2-Step Verification is off.
- Test connections passes but nothing sends: check you're inside the send window, that sending isn't paused, that `DRY_RUN` is off, and that an account has capacity left today.
- Replies not showing: click **Check replies & tracking now**. Replies are matched by thread first, then by the founder's address.
- Python can't find a timezone on Windows: `pip install tzdata`. It's already in requirements.
