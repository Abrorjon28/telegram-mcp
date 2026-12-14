"""Start chigwell/telegram-mcp on Render as a remote MCP server for Claude.

Put this file in the root of your fork of https://github.com/chigwell/telegram-mcp.

What it adds on top of the normal server:
- Serves streamable HTTP on Render's port, on all interfaces.
- Moves the MCP endpoint to a secret path, https://<host>/<MCP_SECRET_PATH>/mcp,
  because Claude custom connectors can't send a fixed password header for
  personal accounts. Anyone without the full URL gets a 404.
- Lets in only requests addressed to your Render hostname.
- Adds /healthz, a public "ok" page for the 10-minute keep-awake ping.
"""

import os
import re
import sys

secret = os.environ.get("MCP_SECRET_PATH", "").strip().strip("/")
if len(secret) < 32 or not re.fullmatch(r"[A-Za-z0-9_-]+", secret):
    sys.exit(
        "MCP_SECRET_PATH must be at least 32 characters of letters, digits, '-' or '_'. "
        "Make one with: python -c \"import secrets; print(secrets.token_urlsafe(32))\""
    )

os.environ.setdefault("MCP_TRANSPORT", "http")
os.environ.setdefault("MCP_HOST", "0.0.0.0")
os.environ.setdefault("MCP_PORT", os.environ.get("PORT", "10000"))

render_host = os.environ.get("RENDER_EXTERNAL_HOSTNAME", "").strip()
if render_host and not os.environ.get("MCP_ALLOWED_HOSTS"):
    os.environ["MCP_ALLOWED_HOSTS"] = render_host

import main as telegram_main  # noqa: E402  (imports the server and all its tools)
from starlette.responses import PlainTextResponse  # noqa: E402
from telegram_mcp.runtime import mcp  # noqa: E402

mcp.settings.streamable_http_path = f"/{secret}/mcp"


@mcp.custom_route("/healthz", methods=["GET", "HEAD"])
async def healthz(request):
    return PlainTextResponse("ok")


print(
    f"Serving MCP at https://{render_host or '<your-host>'}/<MCP_SECRET_PATH>/mcp",
    file=sys.stderr,
)
telegram_main.main()
