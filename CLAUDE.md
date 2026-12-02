# CLAUDE.md: Outreach Desk

In-house cold email tool for Suharshit (solo LinkedIn ghostwriting and newsletter service). Claude writes personalised emails to founders through MCP. Suharshit reviews them by hand. The app then sends from 3 Gmail accounts and tracks results. Everything is free. It is **hosted on Vercel with Neon Postgres** and still runs locally with SQLite for development and tests.

## Architecture (keep it this way unless asked)
- **Sending accounts:** suharshitsingh, suharshitsachdeva, suharshit21 (Gmail, 10–15 a day each). They send cold email only.
- **Official inbox:** suharshit123@gmail.com. It is set as `Reply-To` on every email, is read over IMAP only, and **never sends cold email**.
- Python 3.12 (3.11+ locally), FastAPI + Jinja (server-rendered, no JS framework), and Gmail SMTP/IMAP with app passwords.
- **Two modes, one codebase.** The database backend is chosen by `DATABASE_URL`:
  - **Hosted:** Vercel (`app.py` is the entrypoint) + Neon Postgres. There is no background thread. cron-job.org calls `/api/tick?key=CRON_SECRET` every 2 minutes during the send window, and Vercel Cron calls `/api/tick?inbox=1` once a day as an evening reply sweep. Each call runs `engine.run_cycle()`, which sends at most one email.
  - **Local:** `python run.py` with SQLite (`data/outreach.db`). A `Worker` thread calls `run_cycle()` every 15 seconds.
- **Access:** Google sign-in limited to `ALLOWED_EMAILS` (`outreach/auth.py`). Public paths are only `/login`, `/auth/*`, `/healthz`, `/static`, the tracking `/o/*` and `/c/*` (HMAC-signed), `/api/tick` (needs `CRON_SECRET`) and `/mcp/<MCP_TOKEN>`.
- **MCP:** the tools live in `outreach/mcp_tools.py`. They are served over stdio (`mcp_server.py`, local Claude Desktop) and over stateless HTTP JSON-RPC (`outreach/mcp_http.py`, hosted Claude connector).
- **Tracking:** when hosted, the app serves the pixel and click links itself. `tracker-worker/` (Cloudflare) is only for local mode.

## Non-negotiable rules
1. **Claude/MCP never sends or approves.** Every email passes through `pending_review` and needs a human to approve it in the UI. Don't add a send or approve tool to MCP.
2. **Passwords live only in environment config:** Vercel environment variables (`ACCOUNTS_JSON`, `OFFICIAL_INBOX_APP_PASSWORD`) when hosted, and `accounts.json` / `.env` (gitignored) locally. Never put them in the DB, the MCP output, the logs, the templates or git. `Account.public` is the only safe view.
3. **Deliverability guardrails stay on:** per-account daily caps, the send window, random gaps, the suppression list (bounces and opt-outs), the duplicate check across campaigns, and plain text by default.
4. **Be honest in the metrics.** Recipient spam folders can't be seen, so "spam" comes from seed tests. Opens are approximate. Don't present them as exact.
5. Keep it free: no paid APIs or services. **Neon Free gives 100 CU-hours a month.** `/api/tick` returns before touching the DB when it's outside the send window. Don't add anything that wakes the database around the clock.
7. **Serverless-safe sending:** `tick()` takes the DB lease lock `send`. `send_email()` flips the status approved → sending atomically (`UPDATE … WHERE status='approved' RETURNING`). An email stuck in `sending` is marked `failed` by `recover_stuck()` and never retried automatically. Keep all three.
8. **Portable SQL:** use `?` placeholders (translated for psycopg), `COUNT(*) FILTER (WHERE …)` instead of `SUM(bool)`, `RETURNING id` instead of `lastrowid`, and `ON CONFLICT` upserts. Every query must run on both SQLite and Postgres.
6. MCP SDK: the code supports both `mcp` 2.x (`from mcp.server.mcpserver import MCPServer`) and 1.x (`FastMCP`). Keep the fallback import.

## Code map
| File | Role |
|---|---|
| `app.py`, `vercel.json`, `.python-version` | Vercel entrypoint, function timeout, daily cron |
| `outreach/config.py` | Loads env / `.env`, `ACCOUNTS_JSON` or `accounts.json` → `settings` (incl. hosted settings) |
| `outreach/db.py` | Schema, Postgres/SQLite adapter, `try_lock`, `add_email_drafts` (validation, dedupe, suppression) |
| `outreach/auth.py` | Google OAuth sign-in, `LoginRequired` middleware, allow-list |
| `outreach/mcp_tools.py` / `outreach/mcp_http.py` | MCP tool definitions / hosted HTTP transport |
| `outreach/mailer.py` | MIME build, placeholders `{{first_name}}`/`{{company}}`, signature, tracking URLs (HMAC), `lint()` warnings, SMTP |
| `outreach/engine.py` | `run_cycle()`, `tick()`, rotation and caps, `send_email` (atomic claim), `recover_stuck`, `send_test`, seed tests, tracking ingest/sync, local `Worker` |
| `outreach/inbox.py` | IMAP: replies (thread match, then address match), auto-replies, bounces, opt-out wording, seed placement |
| `outreach/stats.py` | Dashboard and MCP analytics |
| `outreach/web.py` | All routes, including `/login`, `/auth/*`, `/api/tick`, `/mcp/{token}`, `/healthz`, and the `/o/` `/c/` tracking |
| `outreach/templates/` | Jinja pages: dashboard, review, campaigns, campaign, email, accounts, deliverability |
| `mcp_server.py` | Local stdio launcher. Tools: list_sending_accounts, check_previously_contacted, create_campaign, list_campaigns, add_drafts, list_emails, get_email, update_draft, get_stats, get_engagement |
| `tests/` | pytest end-to-end suite (SMTP sink, fake IMAP, tick, MCP HTTP, login, concurrency) |
| `tracker-worker/` | Cloudflare Worker (JS) + D1 schema |

Email status flow: `pending_review → approved → sending → sent → (bounced)`, with side exits to `rejected` and `failed`. Engagement is tracked in separate columns (`first_opened_at`, `replied_at`, `opted_out`, …). Every change also writes a row to `events`.

## How to test changes (no real Gmail needed)
- **Run the suite:** `pip install -r requirements-dev.txt`, then `pytest` (SQLite). For Postgres, run `TEST_DATABASE_URL=postgresql://… pytest`. That run **drops the tables**, so never point it at the production Neon database; use a Neon branch or a local Postgres. Both must pass before pushing.
- Point the app at a local SMTP sink: in `.env` set `SMTP_HOST=127.0.0.1`, `SMTP_PORT=1025`, `SMTP_SECURITY=none`, and run `python -m aiosmtpd -n -l 127.0.0.1:1025`.
- Or use `DRY_RUN=true` (nothing is sent; statuses still move).
- Use `DB_PATH` and `ACCOUNTS_FILE` env vars to keep test data separate.
- Use FastAPI's `TestClient(app)` for routes. Test IMAP logic by monkeypatching `inbox.imap_connect` with a fake that has `select/response/list/uid/logout`.
- Run `python -m pyflakes outreach mcp_server.py run.py` before committing.

## Conventions
- Times are stored as UTC ISO strings (`db.iso()`) and shown in `APP_TIMEZONE` (default Asia/Kolkata) via the Jinja filter `lt`.
- Schema changes: add new columns in `init_db()` with `ALTER TABLE … ADD COLUMN IF NOT EXISTS` on Postgres, and a guarded `ALTER TABLE` on SQLite, so existing databases keep working. Never drop user data. Production is Neon: test migrations on a Neon branch first.
- Deploy: every push to `main` deploys to Vercel production. Work on a branch and open a PR (Vercel builds a preview for it).
- Keep the UI plain and feature-first. Reuse the classes in `static/style.css`.
- Update `README.md` (user-facing) and this file (dev-facing) when behaviour changes.

## Roadmap (ideas, not commitments)
- Follow-up sequences: "if no reply after N days", drafted by Claude and reviewed the same way.
- Subject line A/B tests, compared on reply rate.
- Per-account warm-up schedule (a daily limit that ramps up over time).
- Proper OAuth for the MCP connector, instead of a secret in the URL.
