"""Start chigwell/telegram-mcp on Render as a remote MCP server for Claude.

Put this file in the root of your fork of https://github.com/chigwell/telegram-mcp.

What it adds on top of the normal server:
- Serves streamable HTTP on Render's port, on all interfaces.
- Moves the MCP endpoint to a secret path, https://<host>/<MCP_SECRET_PATH>/mcp,
  because Claude custom connectors can't send a fixed password header for
  personal accounts. Anyone without the full URL gets a 404.
- Lets in only requests addressed to your Render hostname.
- Adds /healthz, a public "ok" page for the 10-minute keep-awake ping.

Login mode: when TELEGRAM_SESSION_STRING is empty or missing, the MCP server
does not start. Instead a one-time login page runs at
https://<host>/<MCP_SECRET_PATH>/login, so the Telegram login is made from
Render's own server. Telegram ends sessions that are made on one computer and
then used at once from a server in another country; logging in here avoids that.
The page shows a QR code to scan, asks for the two-step password if you use
one, and then shows the new session string to put into Render.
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

render_host = os.environ.get("RENDER_EXTERNAL_HOSTNAME", "").strip()
port = int(os.environ.get("PORT", "10000"))


def _has_session() -> bool:
    for key, value in os.environ.items():
        if not value.strip():
            continue
        if key.startswith("TELEGRAM_SESSION_STRING") or key.startswith("TELEGRAM_SESSION_NAME"):
            return True
    return False


def run_login_page() -> None:
    """Serve a one-time QR login page and show the resulting session string."""
    import asyncio
    import datetime
    import html

    import qrcode
    import qrcode.image.svg
    import uvicorn
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.middleware.trustedhost import TrustedHostMiddleware
    from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse
    from starlette.routing import Route
    from telethon import TelegramClient, errors
    from telethon.sessions import StringSession

    from telegram_mcp.client_identity import client_identity_kwargs

    try:
        api_id = int(os.environ.get("TELEGRAM_API_ID", "").strip())
    except ValueError:
        sys.exit("TELEGRAM_API_ID must be set to the number from my.telegram.org")
    api_hash = os.environ.get("TELEGRAM_API_HASH", "").strip()
    if not api_hash:
        sys.exit("TELEGRAM_API_HASH must be set")

    login_path = f"/{secret}/login"
    password_path = f"/{secret}/login/password"
    restart_path = f"/{secret}/login/restart"
    max_qr_tokens = 10  # about 5 minutes of QR codes, then stop until restarted

    state = {
        "phase": "idle",  # idle, starting, scan, password, done, error, expired
        "qr_url": None,
        "message": "",
        "session": None,
        "name": None,
        "client": None,
        "task": None,
    }

    def _reset(phase="idle", message=""):
        state.update(phase=phase, qr_url=None, message=message, session=None, name=None)

    async def _finish(client):
        me = await client.get_me()
        state["session"] = StringSession.save(client.session)
        state["name"] = " ".join(filter(None, [me.first_name, me.last_name])) or "your account"
        state["phase"] = "done"
        state["qr_url"] = None
        # Disconnect so the real server can use this session alone after redeploy.
        await client.disconnect()
        state["client"] = None
        print("Login finished. The session string is on the login page.", file=sys.stderr)

    async def _login_flow():
        client = TelegramClient(StringSession(), api_id, api_hash, **client_identity_kwargs())
        state["client"] = client
        try:
            await client.connect()
            qr = await client.qr_login()
            for _ in range(max_qr_tokens):
                state["qr_url"] = qr.url
                state["phase"] = "scan"
                left = (qr.expires - datetime.datetime.now(tz=datetime.timezone.utc)).total_seconds()
                try:
                    await qr.wait(timeout=max(5.0, left))
                except asyncio.TimeoutError:
                    await qr.recreate()
                    continue
                except errors.SessionPasswordNeededError:
                    state["phase"] = "password"
                    state["qr_url"] = None
                    state["message"] = ""
                    return  # the password form finishes the login
                await _finish(client)
                return
            state["phase"] = "expired"
            state["qr_url"] = None
            await client.disconnect()
            state["client"] = None
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # show a short reason, never secrets
            state["phase"] = "error"
            state["qr_url"] = None
            state["message"] = type(exc).__name__
            print(f"Login failed: {type(exc).__name__}", file=sys.stderr)
            try:
                await client.disconnect()
            except Exception:
                pass
            state["client"] = None

    def _start_flow():
        _reset("starting")
        state["task"] = asyncio.get_running_loop().create_task(_login_flow())

    async def _stop_flow():
        task, client = state.get("task"), state.get("client")
        if task and not task.done():
            task.cancel()
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass
        state["client"] = None
        state["task"] = None

    def _qr_svg(url: str) -> str:
        img = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, box_size=12, border=2)
        return img.to_string(encoding="unicode")

    def _page(body: str, refresh: bool = False) -> HTMLResponse:
        meta = '<meta http-equiv="refresh" content="3">' if refresh else ""
        doc = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">{meta}
<title>Telegram login for Claude</title>
<style>
body {{ font-family: system-ui, sans-serif; max-width: 34rem; margin: 2rem auto; padding: 0 1rem; line-height: 1.5; }}
.qr svg {{ width: 18rem; height: 18rem; background: #fff; }}
textarea {{ width: 100%; height: 9rem; font-family: monospace; font-size: .8rem; }}
input[type=password] {{ font-size: 1rem; padding: .4rem; width: 16rem; }}
button {{ font-size: 1rem; padding: .4rem 1rem; }}
.note {{ color: #555; font-size: .9rem; }}
.err {{ color: #b00020; }}
</style></head><body><h1>Telegram login for Claude</h1>{body}</body></html>"""
        return HTMLResponse(
            doc,
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "DENY",
                "X-Content-Type-Options": "nosniff",
            },
        )

    restart_form = (
        f'<form method="post" action="{restart_path}"><button>Start again</button></form>'
    )

    async def login(request):
        if state["phase"] == "idle":
            _start_flow()
        phase = state["phase"]
        if phase == "starting":
            return _page("<p>Connecting to Telegram…</p>", refresh=True)
        if phase == "scan" and state["qr_url"]:
            url = html.escape(state["qr_url"], quote=True)
            return _page(
                "<p>On your phone, open Telegram, go to <b>Settings &gt; Devices &gt; "
                "Link Desktop Device</b> and scan this code.</p>"
                f'<div class="qr">{_qr_svg(state["qr_url"])}</div>'
                f'<p class="note">On a device where Telegram is already open, you can also '
                f'<a href="{url}">open this login link</a>. The code changes every 30 seconds '
                "and this page refreshes by itself.</p>",
                refresh=True,
            )
        if phase == "password":
            msg = state["message"]
            err = f'<p class="err">{html.escape(msg)}</p>' if msg else ""
            return _page(
                "<p>Telegram accepted the scan. Enter your two-step verification password "
                "to finish.</p>"
                f"{err}"
                f'<form method="post" action="{password_path}" autocomplete="off">'
                '<input type="password" name="password" required autofocus> '
                "<button>Finish login</button></form>"
            )
        if phase == "done":
            session = html.escape(state["session"] or "")
            name = html.escape(state["name"] or "")
            return _page(
                f"<p>Logged in as <b>{name}</b>.</p>"
                "<p>Copy the whole session string below. In Render, open your service, go to "
                "<b>Environment</b>, add <b>TELEGRAM_SESSION_STRING</b> with this value, then "
                "press <b>Save, rebuild, and deploy</b>. The connector then starts instead of "
                "this page.</p>"
                f'<textarea readonly onclick="this.select()">{session}</textarea>'
                '<p class="note">Keep this string secret. Anyone who has it can read your '
                "Telegram. Don't paste it into any chat.</p>"
            )
        if phase == "expired":
            return _page("<p>The QR code expired before it was scanned.</p>" + restart_form)
        msg = html.escape(state["message"] or "unknown error")
        return _page(f'<p class="err">The login stopped: {msg}.</p>' + restart_form)

    async def password(request):
        if state["phase"] != "password" or not state["client"]:
            return RedirectResponse(login_path, status_code=303)
        form = await request.form()
        pw = str(form.get("password", ""))
        client = state["client"]
        try:
            await client.sign_in(password=pw)
        except errors.PasswordHashInvalidError:
            state["message"] = "That password was wrong. Try again."
            return RedirectResponse(login_path, status_code=303)
        except errors.FloodWaitError as exc:
            state["message"] = f"Telegram asks you to wait {exc.seconds} seconds before trying again."
            return RedirectResponse(login_path, status_code=303)
        except Exception as exc:
            state["phase"] = "error"
            state["message"] = type(exc).__name__
            await _stop_flow()
            return RedirectResponse(login_path, status_code=303)
        finally:
            pw = ""
        await _finish(client)
        return RedirectResponse(login_path, status_code=303)

    async def restart(request):
        if state["phase"] in ("error", "expired"):
            await _stop_flow()
            _reset("idle")
        return RedirectResponse(login_path, status_code=303)

    async def healthz(request):
        return PlainTextResponse("ok")

    middleware = []
    if render_host:
        middleware.append(Middleware(TrustedHostMiddleware, allowed_hosts=[render_host]))

    app = Starlette(
        routes=[
            Route("/healthz", healthz, methods=["GET", "HEAD"]),
            Route(login_path, login, methods=["GET"]),
            Route(password_path, password, methods=["POST"]),
            Route(restart_path, restart, methods=["POST"]),
        ],
        middleware=middleware,
    )

    print(
        "No TELEGRAM_SESSION_STRING set, so the MCP server is off and the login page is on: "
        f"https://{render_host or '<your-host>'}/<MCP_SECRET_PATH>/login",
        file=sys.stderr,
    )
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="warning", access_log=False)


if not _has_session():
    run_login_page()
    sys.exit(0)

os.environ.setdefault("MCP_TRANSPORT", "http")
os.environ.setdefault("MCP_HOST", "0.0.0.0")
os.environ.setdefault("MCP_PORT", str(port))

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
