"""Test setup: isolated DB, two fake sending accounts, a local SMTP sink.

    pytest                                   # SQLite
    TEST_DATABASE_URL=postgresql://... pytest  # Postgres (tables are dropped first!)
"""
import json
import os
import socket
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="outreach-test-"))


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


SMTP_PORT = _free_port()
(TMP / "accounts.json").write_text(json.dumps([
    {"email": "a1@gmail.com", "app_password": "x", "from_name": "Sender One", "daily_limit": 2,
     "signature": "Suharshit\nGhostwriting"},
    {"email": "a2@gmail.com", "app_password": "y", "from_name": "Sender Two", "daily_limit": 2, "signature": "S"},
]))
os.environ.update({
    "OFFICIAL_INBOX": "official@gmail.com", "OFFICIAL_INBOX_APP_PASSWORD": "z",
    "SMTP_HOST": "127.0.0.1", "SMTP_PORT": str(SMTP_PORT), "SMTP_SECURITY": "none",
    "SEND_WINDOW_START": "00:00", "SEND_WINDOW_END": "23:59", "SEND_DAYS": "Mon,Tue,Wed,Thu,Fri,Sat,Sun",
    "MIN_GAP_SECONDS": "0", "MAX_GAP_SECONDS": "0", "OPEN_IGNORE_SECONDS": "0",
    "TRACKING_BASE_URL": "http://testserver", "TRACKING_SECRET": "testsecret123",
    "DRY_RUN": "false", "INBOX_CHECK_MINUTES": "999", "RUN_WORKER": "false",
    "CRON_SECRET": "cronsecret", "MCP_TOKEN": "mcptoken123", "SESSION_SECRET": "sess",
    "DB_PATH": str(TMP / "test.db"), "ACCOUNTS_FILE": str(TMP / "accounts.json"),
    "DATABASE_URL": os.environ.get("TEST_DATABASE_URL", ""),
})
for k in ("VERCEL", "GOOGLE_CLIENT_ID", "ACCOUNTS_JSON", "APP_BASE_URL", "POSTGRES_URL"):
    os.environ.pop(k, None)
sys.path.insert(0, str(ROOT))

if os.environ["DATABASE_URL"]:
    import psycopg
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as c:
        c.execute("DROP TABLE IF EXISTS events, seed_tests, suppression, kv, emails, campaigns CASCADE")


class Sink:
    def __init__(self):
        self.messages: list[bytes] = []

    async def handle_DATA(self, server, session, envelope):
        self.messages.append(envelope.content)
        return "250 OK"


@pytest.fixture(scope="session")
def smtp_sink():
    from aiosmtpd.controller import Controller
    sink = Sink()
    ctl = Controller(sink, hostname="127.0.0.1", port=SMTP_PORT)
    ctl.start()
    yield sink
    ctl.stop()


@pytest.fixture(scope="session")
def client(smtp_sink):
    from fastapi.testclient import TestClient
    from outreach.web import app
    with TestClient(app) as c:
        yield c
