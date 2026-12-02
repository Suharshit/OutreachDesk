"""Local MCP server (stdio) for Claude Desktop.

When Outreach Desk is hosted on Vercel you don't need this file: add the
hosted connector URL in Claude instead (see README). Never print to stdout here.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from outreach import db  # noqa: E402
from outreach.mcp_tools import mcp  # noqa: E402

db.init_db()

if __name__ == "__main__":
    mcp.run()
