"""Sign in with ChatGPT (open-source flow): one-time browser sign-in for the bridge.

Usage (inside the container; see README for the SSH tunnel):
    python /app/login_chatgpt.py            sign in (or re-authorize)
    python /app/login_chatgpt.py --status   show who is signed in and token expiry
    python /app/login_chatgpt.py --logout   revoke the refresh token and delete the record

The OAuth redirect is ``http://127.0.0.1:1455/auth/callback``. It must reach this
process from the browser machine, so publish 1455 on the host's loopback and
forward it from the browser machine with ``ssh -L 1455:127.0.0.1:1455 <host>``.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import secrets
import sys
import time
import urllib.parse

import aiohttp
from aiohttp import web

import chatgpt

PORT = int(os.environ.get("SIWC_CALLBACK_PORT", "1455"))
REDIRECT_URI = f"http://127.0.0.1:{PORT}/auth/callback"
APP_NAME = os.environ.get("SIWC_APP_NAME", "Turnstone")


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def jwt_claims(token: str) -> dict:
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def status() -> int:
    cred = chatgpt.load_credential()
    if not cred:
        print("not signed in")
        return 1
    left = cred.get("expires_at", 0) - time.time()
    print(f"signed in: {cred.get('email') or cred.get('subject')}")
    print(f"client_id: {cred.get('client_id')}  host: {cred.get('ext_agent_host_id')}")
    print(f"access token: {'valid for %d min' % (left / 60) if left > 0 else 'expired (refreshed on next request)'}")
    print(f"refresh token: {'present' if cred.get('refresh_token') else 'MISSING - sign in again'}")
    return 0


async def logout() -> int:
    cred = chatgpt.load_credential()
    if not cred:
        print("not signed in")
        return 0
    async with aiohttp.ClientSession() as http:
        async with http.get(chatgpt.AUTH_BASE + "/.well-known/openid-configuration") as r:
            conf = await r.json(content_type=None)
        endpoint = conf.get("revocation_endpoint")
        if endpoint and cred.get("refresh_token"):
            async with http.post(endpoint, data={"token": cred["refresh_token"], "token_type_hint": "refresh_token",
                                                 "client_id": cred["client_id"]}) as r:
                print(f"revocation: HTTP {r.status}")
    os.remove(chatgpt.CRED_PATH)
    print("credential record deleted")
    return 0


async def login() -> int:
    existing = chatgpt.load_credential() or {}
    host = existing.get("ext_agent_host_id") or chatgpt.host_id()
    verifier = b64url(secrets.token_bytes(48))
    challenge = b64url(hashlib.sha256(verifier.encode()).digest())
    state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    params = {
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "scope": chatgpt.SCOPE,
        "resource": chatgpt.RESOURCE,
        "state": state,
        "nonce": nonce,
        "code_challenge_method": "S256",
        "code_challenge": challenge,
        "ext_agent_host_id": host,
    }
    if existing.get("client_id"):
        params["client_id"] = existing["client_id"]
        if existing.get("id_token"):
            params["id_token_hint"] = existing["id_token"]
    else:
        params["client_id"] = "dynamic_agent_client"
        params["agent_name_hint"] = APP_NAME
    url = chatgpt.AUTHORIZE_URL + "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)

    done: asyncio.Future = asyncio.get_running_loop().create_future()

    async def callback(request: web.Request) -> web.Response:
        q = request.query
        if q.get("state") != state:
            return web.Response(status=400, text="state mismatch; start the sign-in again")
        if q.get("error"):
            if not done.done():
                done.set_exception(RuntimeError(f"sign-in refused: {q.get('error')} {q.get('error_description', '')}"))
            return web.Response(text=f"Sign-in was not completed ({q.get('error')}). You can close this tab.")
        client_id = q.get("client_id") or existing.get("client_id")
        if existing.get("client_id") and q.get("client_id") and q["client_id"] != existing["client_id"]:
            done.set_exception(RuntimeError("callback returned a different client_id; rejected"))
            return web.Response(status=400, text="client_id mismatch")
        if not client_id or not q.get("code"):
            done.set_exception(RuntimeError(f"callback missing code/client_id: {sorted(q.keys())}"))
            return web.Response(status=400, text="callback missing code or client_id")
        if not done.done():
            done.set_result((q["code"], client_id))
        return web.Response(text="Signed in to ChatGPT for Turnstone. You can close this tab.")

    app = web.Application()
    app.router.add_get("/auth/callback", callback)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    print("\nOpen this URL in a browser on the machine running the SSH tunnel:\n")
    print(url + "\n", flush=True)
    try:
        code, client_id = await asyncio.wait_for(done, timeout=900)
    except asyncio.TimeoutError:
        print("no sign-in callback within 15 minutes; run the login again", file=sys.stderr)
        return 1
    except RuntimeError as e:
        print(str(e), file=sys.stderr)
        return 1
    finally:
        await runner.cleanup()

    form = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "code_verifier": verifier,
        "redirect_uri": REDIRECT_URI,
        "resource": chatgpt.RESOURCE,
    }
    async with aiohttp.ClientSession() as http:
        async with http.post(chatgpt.TOKEN_URL, data=form) as r:
            text = await r.text()
            if r.status != 200:
                print(f"token exchange failed: HTTP {r.status}: {text[:400]}", file=sys.stderr)
                return 1
            tok = json.loads(text)

    # The ID token came straight from the token endpoint over TLS, so its claims are
    # checked here without a JWKS signature check (OIDC Core 3.1.3.7).
    claims = jwt_claims(tok["id_token"])
    aud = claims.get("aud")
    aud = aud if isinstance(aud, list) else [aud]
    problems = []
    if claims.get("nonce") != nonce:
        problems.append("nonce mismatch")
    if client_id not in aud:
        problems.append("audience mismatch")
    if not str(claims.get("iss", "")).rstrip("/") == chatgpt.AUTH_BASE:
        problems.append(f"unexpected issuer {claims.get('iss')}")
    if claims.get("exp", 0) < time.time():
        problems.append("id token expired")
    granted = (tok.get("scope") or "").split()
    if chatgpt.PLAN_SCOPE not in granted:
        problems.append(f"plan scope not granted (got: {' '.join(granted) or 'none'})")
    if problems:
        print("sign-in rejected: " + "; ".join(problems), file=sys.stderr)
        return 1

    cred = {
        "email": claims.get("email"),
        "issuer": chatgpt.AUTH_BASE,
        "subject": claims.get("sub"),
        "client_id": client_id,
        "ext_agent_host_id": host,
    }
    if existing.get("subject") and existing["subject"] != cred["subject"]:
        print("note: signed in as a different account than before; replacing the record")
    chatgpt.save_credential(chatgpt.apply_token_response(cred, tok))
    print(f"signed in as {cred['email']}; credential saved to {chatgpt.CRED_PATH}")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--logout", action="store_true")
    args = ap.parse_args()
    if args.status:
        sys.exit(status())
    sys.exit(asyncio.run(logout() if args.logout else login()))


if __name__ == "__main__":
    main()
