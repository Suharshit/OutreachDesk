# CLAUDE.md: Outreach Desk

In-house cold email tool for Suharshit (solo LinkedIn ghostwriting and newsletter service). Claude writes personalised emails to founders through MCP. Suharshit reviews them by hand. The app then sends from 3 Gmail accounts and tracks results. Everything is free and runs locally on his Windows laptop.

## Architecture (keep it this way unless asked)
- **Sending accounts:** suharshitsingh, suharshitsachdeva, noorplazzz (Gmail, 10–15 a day each). They send cold email only.
- **Official inbox:** suharshit123@gmail.com. It is set as `Reply-To` on every email, is read over IMAP only, and **never sends cold email**.
- Python 3.11+, FastAPI + Jinja (server-rendered, no JS framework), SQLite in WAL mode (`data/outreach.db`), and Gmail SMTP/IMAP with app passwords.
- The MCP server (`mcp_server.py`, stdio) runs in its own process and shares the SQLite DB with the web app.
- Optional open/click tracker: a Cloudflare Worker + D1 (`tracker-worker/`). The local app pulls its events through `/api/events` with a bearer secret.

## Non-negotiable rules
1. **Claude/MCP never sends or approves.** Every email passes through `pending_review` and needs a human to approve it in the UI. Don't add a send or approve tool to MCP.
2. **Passwords live only in `accounts.json` and `.env`** (both gitignored). Never put them in the DB, the MCP output, the logs or the templates. `Account.public` is the only safe view.
3. **Deliverability guardrails stay on:** per-account daily caps, the send window, random gaps, the suppression list (bounces and opt-outs), the duplicate check across campaigns, and plain text by default.
4. **Be honest in the metrics.** Recipient spam folders can't be seen, so "spam" comes from seed tests. Opens are approximate. Don't present them as exact.
5. Keep it free: no paid APIs or services.
6. MCP SDK: the code supports both `mcp` 2.x (`from mcp.server.mcpserver import MCPServer`) and 1.x (`FastMCP`). Keep the fallback import.

## Code map
| File | Role |
|---|---|
| `outreach/config.py` | Loads `.env` and `accounts.json` → `settings` |
| `outreach/db.py` | Schema, helpers, `add_email_drafts` (validation, dedupe, suppression) |
| `outreach/mailer.py` | MIME build, placeholders `{{first_name}}`/`{{company}}`, signature, tracking URLs (HMAC), `lint()` warnings, SMTP |
| `outreach/engine.py` | `tick()` scheduler, account rotation and caps, `send_email`, `send_test`, seed tests, tracking ingest/sync, the `Worker` thread |
| `outreach/inbox.py` | IMAP: replies (thread match, then address match), auto-replies, bounces, opt-out wording, seed placement |
| `outreach/stats.py` | Dashboard and MCP analytics |
| `outreach/web.py` | All routes. Also serves local `/o/` and `/c/` tracking (for testing) |
| `outreach/templates/` | Jinja pages: dashboard, review, campaigns, campaign, email, accounts, deliverability |
| `mcp_server.py` | MCP tools: list_sending_accounts, check_previously_contacted, create_campaign, list_campaigns, add_drafts, list_emails, get_email, update_draft, get_stats, get_engagement |
| `tracker-worker/` | Cloudflare Worker (JS) + D1 schema |

Email status flow: `pending_review → approved → sending → sent → (bounced)`, with side exits to `rejected` and `failed`. Engagement is tracked in separate columns (`first_opened_at`, `replied_at`, `opted_out`, …). Every change also writes a row to `events`.

## How to test changes (no real Gmail needed)
- Point the app at a local SMTP sink: in `.env` set `SMTP_HOST=127.0.0.1`, `SMTP_PORT=1025`, `SMTP_SECURITY=none`, and run `python -m aiosmtpd -n -l 127.0.0.1:1025`.
- Or use `DRY_RUN=true` (nothing is sent; statuses still move).
- Use `DB_PATH` and `ACCOUNTS_FILE` env vars to keep test data separate.
- Use FastAPI's `TestClient(app)` for routes. Test IMAP logic by monkeypatching `inbox.imap_connect` with a fake that has `select/response/list/uid/logout`.
- Run `python -m pyflakes outreach mcp_server.py run.py` before committing.

## Conventions
- Times are stored as UTC ISO strings (`db.iso()`) and shown in `APP_TIMEZONE` (default Asia/Kolkata) via the Jinja filter `lt`.
- Schema changes: add new columns with `ALTER TABLE` guarded in `init_db()` so existing local DBs keep working. Never drop user data.
- Keep the UI plain and feature-first. Reuse the classes in `static/style.css`.
- Update `README.md` (user-facing) and this file (dev-facing) when behaviour changes.

## Roadmap (ideas, not commitments)
- Follow-up sequences: "if no reply after N days", drafted by Claude and reviewed the same way.
- Subject line A/B tests, compared on reply rate.
- Per-account warm-up schedule (a daily limit that ramps up over time).
- Start on Windows log-in (Task Scheduler) and the option to host on a free always-on VM.
