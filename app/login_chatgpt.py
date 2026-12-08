"""Sign in with ChatGPT (open-source flow) from a terminal.

The Turnstone console's Models > Subscriptions section does the same thing in the
browser; this is the command-line alternative.

Usage (inside the container; see README for the SSH tunnel):
    python /app/login_chatgpt.py            sign in (or re-authorize)
    python /app/login_chatgpt.py --status   show who is signed in and token expiry
    python /app/login_chatgpt.py --logout   revoke the refresh token and delete the record

The OAuth redirect is ``http://127.0.0.1:1455/auth/callback``. Either forward that
port from the browser machine (``ssh -L 1455:127.0.0.1:1455 <host>``) so the callback
reaches this process, or, when the browser shows "can't connect", paste the address
from its address bar here.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

import aiohttp
from aiohttp import web

import chatgpt

PORT = int(os.environ.get("SIWC_CALLBACK_PORT", "1455"))


def show_status() -> int:
    st = chatgpt.status()
    if not st["signed_in"]:
        print("not signed in")
        return 1
    print(f"signed in: {st['email']}; access token valid for {st['access_token_minutes']} min "
          "(refreshed automatically)")
    return 0


async def read_pasted_address(done: asyncio.Future) -> None:
    """Accept the redirect address pasted on stdin (no tunnel needed)."""
    loop = asyncio.get_running_loop()
    while not done.done():
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            return
        if "code=" in line and not done.done():
            done.set_result(chatgpt.parse_redirect(line))


async def login() -> int:
    pending = chatgpt.begin_login()
    done: asyncio.Future = asyncio.get_running_loop().create_future()

    async def callback(request: web.Request) -> web.Response:
        if not done.done():
            done.set_result(dict(request.query))
        return web.Response(text="Sign-in received. You can close this tab and return to the terminal.")

    app = web.Application()
    app.router.add_get("/auth/callback", callback)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    print("\nOpen this URL in a browser and approve access:\n")
    print(pending.authorize_url + "\n")
    print("If the browser ends on a \"can't connect\" page, paste that page's address here and press Enter.",
          flush=True)
    paste = asyncio.create_task(read_pasted_address(done))
    try:
        query = await asyncio.wait_for(done, timeout=900)
    except asyncio.TimeoutError:
        print("no sign-in within 15 minutes; run the login again", file=sys.stderr)
        return 1
    finally:
        paste.cancel()
        await runner.cleanup()
    try:
        async with aiohttp.ClientSession() as http:
            cred = await chatgpt.complete_login(http, pending, query)
    except chatgpt.LoginError as e:
        print(str(e), file=sys.stderr)
        return 1
    print(f"signed in as {cred['email']}; credential saved to {chatgpt.CRED_PATH}")
    return 0


async def logout() -> int:
    async with aiohttp.ClientSession() as http:
        print(await chatgpt.logout(http))
    return 0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--logout", action="store_true")
    args = ap.parse_args()
    if args.status:
        sys.exit(show_status())
    sys.exit(asyncio.run(logout() if args.logout else login()))


if __name__ == "__main__":
    main()
