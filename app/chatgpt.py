"""ChatGPT plan backend: OpenAI's "Sign in with ChatGPT" for open-source, self-hosted apps.

Docs: https://developers.openai.com/siwc/token-sharing-open-source

The credential record is created once by ``login_chatgpt.py`` (dynamic client
registration + PKCE) and stored at ``$SUBBRIDGE_DATA/chatgpt.json`` (0600). This
module keeps the access token fresh (1 h lifetime, rotating 30-day refresh token)
and forwards Responses API requests to ``https://api.openai.com/v1/responses``
with the restrictions the plan route requires (``store: false``, ``stream: true``,
no sampling / length / metadata fields, no ``system``-role input items).
Tokens are never logged.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import secrets
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from typing import Any

import aiohttp
from aiohttp import web

log = logging.getLogger("subbridge.chatgpt")

AUTH_BASE = "https://auth.openai.com"
AUTHORIZE_URL = AUTH_BASE + "/api/accounts/authorize"
TOKEN_URL = AUTH_BASE + "/api/accounts/oauth/token"
RESOURCE = "https://api.openai.com/v1"
API_BASE = os.environ.get("CHATGPT_API_BASE", "https://api.openai.com/v1")
SCOPE = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
DATA_DIR = os.environ.get("SUBBRIDGE_DATA", "/data")
CRED_PATH = os.path.join(DATA_DIR, "chatgpt.json")
HOST_ID_PATH = os.path.join(DATA_DIR, "host_id")
APP_NAME = os.environ.get("SIWC_APP_NAME", "Turnstone")
DEFAULT_REDIRECT_URI = f"http://127.0.0.1:{int(os.environ.get('SIWC_CALLBACK_PORT', '1455'))}/auth/callback"

# Fields the plan route rejects (preview limitations page), plus
# previous_response_id (stateless HTTP only) and service_tier overrides.
OMIT_FIELDS = {
    "background", "conversation", "max_output_tokens", "max_tool_calls", "metadata",
    "moderation", "multi_agent", "prompt", "prompt_cache_retention", "safety_identifier",
    "temperature", "top_logprobs", "top_p", "truncation", "user", "previous_response_id",
    "service_tier",
}
# Hosted tools the plan route does not support.
UNSUPPORTED_TOOL_TYPES = {
    "image_generation", "file_search", "code_interpreter", "computer_use_preview",
    "computer_use", "mcp", "tool_search", "local_shell",
}
TERMINAL_REFRESH_ERRORS = {
    "invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
    "refresh_token_invalidated", "refresh_token_reused", "invalid_client",
}
REFRESH_MARGIN_S = 300


class NotSignedIn(Exception):
    pass


def _write_private(path: str, data: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(data)
    os.replace(tmp, path)


def host_id() -> str:
    """Stable per-host ``ext_agent_host_id`` (urn:uuid), created on first use."""
    try:
        with open(HOST_ID_PATH, encoding="utf-8") as f:
            value = f.read().strip()
            if value:
                return value
    except FileNotFoundError:
        pass
    value = f"urn:uuid:{uuid.uuid4()}"
    _write_private(HOST_ID_PATH, value + "\n")
    return value


def load_credential() -> dict[str, Any] | None:
    try:
        with open(CRED_PATH, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def save_credential(cred: dict[str, Any]) -> None:
    _write_private(CRED_PATH, json.dumps(cred, indent=2))


def apply_token_response(cred: dict[str, Any], tok: dict[str, Any]) -> dict[str, Any]:
    """Replace access token, expiry, scopes and (rotated) refresh token together."""
    now = time.time()
    cred["access_token"] = tok["access_token"]
    if tok.get("refresh_token"):
        cred["refresh_token"] = tok["refresh_token"]
    if tok.get("id_token"):
        cred["id_token"] = tok["id_token"]
    cred["token_type"] = tok.get("token_type", "Bearer")
    cred["expires_in"] = int(tok.get("expires_in") or 3600)
    if tok.get("scope"):
        cred["scopes"] = sorted(tok["scope"].split())
    cred["saved_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    cred["expires_at"] = now + cred["expires_in"]
    return cred


class LoginError(Exception):
    pass


@dataclass
class PendingLogin:
    """One in-progress browser sign-in (PKCE verifier, state, nonce)."""

    authorize_url: str
    verifier: str
    state: str
    nonce: str
    host: str
    redirect_uri: str
    existing_client_id: str | None
    created: float = field(default_factory=time.time)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def jwt_claims(token: str) -> dict[str, Any]:
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def begin_login(redirect_uri: str = DEFAULT_REDIRECT_URI) -> PendingLogin:
    """Build the authorize URL: dynamic registration first time, reauthorization after."""
    existing = load_credential() or {}
    host = existing.get("ext_agent_host_id") or host_id()
    verifier = _b64url(secrets.token_bytes(48))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    params = {
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": SCOPE,
        "resource": RESOURCE,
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
    url = AUTHORIZE_URL + "?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    return PendingLogin(url, verifier, state, nonce, host, redirect_uri, existing.get("client_id"))


def parse_redirect(redirect_url: str) -> dict[str, str]:
    """Query parameters from the address the browser was sent back to."""
    query = urllib.parse.urlparse(redirect_url.strip()).query or redirect_url.strip().lstrip("?")
    return {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}


async def complete_login(http: aiohttp.ClientSession, pending: PendingLogin, q: dict[str, str]) -> dict[str, Any]:
    """Exchange the callback's code, validate the ID token and plan scope, save the record."""
    if q.get("state") != pending.state:
        raise LoginError("state mismatch; start the sign-in again")
    if q.get("error"):
        raise LoginError(f"sign-in refused: {q.get('error')} {q.get('error_description', '')}".strip())
    if pending.existing_client_id and q.get("client_id") and q["client_id"] != pending.existing_client_id:
        raise LoginError("callback returned a different client_id; rejected")
    client_id = q.get("client_id") or pending.existing_client_id
    if not client_id or not q.get("code"):
        raise LoginError("the address has no code/client_id; paste the full address from the browser")
    form = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": q["code"],
        "code_verifier": pending.verifier,
        "redirect_uri": pending.redirect_uri,
        "resource": RESOURCE,
    }
    async with http.post(TOKEN_URL, data=form) as r:
        text = await r.text()
        if r.status != 200:
            raise LoginError(f"token exchange failed: HTTP {r.status}: {text[:300]}")
        tok = json.loads(text)
    # The ID token came straight from the token endpoint over TLS, so its claims are
    # checked without a JWKS signature check (OIDC Core 3.1.3.7).
    claims = jwt_claims(tok["id_token"])
    aud = claims.get("aud")
    aud = aud if isinstance(aud, list) else [aud]
    problems = []
    if claims.get("nonce") != pending.nonce:
        problems.append("nonce mismatch")
    if client_id not in aud:
        problems.append("audience mismatch")
    if str(claims.get("iss", "")).rstrip("/") != AUTH_BASE:
        problems.append(f"unexpected issuer {claims.get('iss')}")
    if claims.get("exp", 0) < time.time():
        problems.append("id token expired")
    granted = (tok.get("scope") or "").split()
    if PLAN_SCOPE not in granted:
        problems.append(f"ChatGPT plan access not granted (got: {' '.join(granted) or 'none'})")
    if problems:
        raise LoginError("sign-in rejected: " + "; ".join(problems))
    cred = {
        "email": claims.get("email"),
        "issuer": AUTH_BASE,
        "subject": claims.get("sub"),
        "client_id": client_id,
        "ext_agent_host_id": pending.host,
    }
    save_credential(apply_token_response(cred, tok))
    log.info("chatgpt signed in")
    return cred


async def logout(http: aiohttp.ClientSession) -> str:
    """Revoke the refresh token (best effort) and delete the credential record."""
    cred = load_credential()
    if not cred:
        return "not signed in"
    note = "credential deleted"
    try:
        async with http.get(AUTH_BASE + "/.well-known/openid-configuration") as r:
            conf = await r.json(content_type=None)
        endpoint = conf.get("revocation_endpoint")
        if endpoint and cred.get("refresh_token"):
            async with http.post(endpoint, data={"token": cred["refresh_token"], "token_type_hint": "refresh_token",
                                                 "client_id": cred["client_id"]}) as r:
                note = f"refresh token revoked (HTTP {r.status}); credential deleted"
    except aiohttp.ClientError as exc:
        note = f"revocation failed ({exc.__class__.__name__}); credential deleted"
    os.remove(CRED_PATH)
    log.info("chatgpt signed out")
    return note


def status() -> dict[str, Any]:
    cred = load_credential()
    if not cred or not cred.get("refresh_token"):
        return {"signed_in": False, "email": (cred or {}).get("email")}
    left = cred.get("expires_at", 0) - time.time()
    return {"signed_in": True, "email": cred.get("email"),
            "access_token_minutes": max(0, int(left / 60))}


class ChatGPTAuth:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()

    async def access_token(self, http: aiohttp.ClientSession, *, force: bool = False) -> str:
        cred = load_credential()
        if not cred or not cred.get("refresh_token"):
            raise NotSignedIn("ChatGPT is not signed in; run login_chatgpt.py (see README)")
        if not force and cred.get("expires_at", 0) - time.time() > REFRESH_MARGIN_S:
            return cred["access_token"]
        async with self._lock:  # serialize refreshes of the rotating token
            cred = load_credential() or {}
            if not force and cred.get("expires_at", 0) - time.time() > REFRESH_MARGIN_S:
                return cred["access_token"]
            return await self._refresh(http, cred)

    async def _refresh(self, http: aiohttp.ClientSession, cred: dict[str, Any]) -> str:
        form = {
            "grant_type": "refresh_token",
            "client_id": cred["client_id"],
            "refresh_token": cred["refresh_token"],
            "resource": RESOURCE,
        }
        async with http.post(TOKEN_URL, data=form) as r:
            body = await r.text()
            try:
                tok = json.loads(body)
            except ValueError:
                tok = {}
            if r.status != 200 or "access_token" not in tok:
                code = tok.get("error") if isinstance(tok.get("error"), str) else (tok.get("error") or {}).get("code")
                log.error("chatgpt refresh failed: status=%s code=%s", r.status, code)
                if code in TERMINAL_REFRESH_ERRORS:
                    cred.pop("refresh_token", None)
                    cred.pop("access_token", None)
                    save_credential(cred)
                    raise NotSignedIn(f"ChatGPT sign-in expired ({code}); run login_chatgpt.py again")
                raise web.HTTPBadGateway(text=json.dumps({"error": {"message": f"token refresh failed ({r.status} {code})", "type": "upstream_auth"}}), content_type="application/json")
        save_credential(apply_token_response(cred, tok))
        log.info("chatgpt access token refreshed")
        return cred["access_token"]


def sanitize(body: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in body.items() if k not in OMIT_FIELDS}
    out["store"] = False
    out["stream"] = True
    items = out.get("input")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and item.get("role") == "system":
                item["role"] = "developer"
    elif isinstance(items, str):
        out["input"] = [{"role": "user", "content": items}]
    if isinstance(out.get("tools"), list):
        out["tools"] = [t for t in out["tools"] if not (isinstance(t, dict) and t.get("type") in UNSUPPORTED_TOOL_TYPES)]
        if not out["tools"]:
            out.pop("tools")
            out.pop("tool_choice", None)
    return out


class ChatGPTBackend:
    def __init__(self) -> None:
        self.auth = ChatGPTAuth()
        self._models: tuple[float, list[dict[str, Any]]] = (0.0, [])

    def forget_models(self) -> None:
        self._models = (0.0, [])

    async def list_models(self, http: aiohttp.ClientSession) -> list[dict[str, Any]]:
        ts, cached = self._models
        if cached and time.time() - ts < 600:
            return cached
        try:
            token = await self.auth.access_token(http)
        except NotSignedIn:
            return []
        async with http.get(f"{API_BASE}/models", headers={"Authorization": f"Bearer {token}"}) as r:
            if r.status != 200:
                log.warning("chatgpt model list failed: %s", r.status)
                return cached
            data = await r.json(content_type=None)
        models = [m for m in data.get("models", []) if m.get("visibility", "list") == "list"]
        self._models = (time.time(), models)
        return models

    async def responses(self, request: web.Request, body: dict[str, Any], http: aiohttp.ClientSession) -> web.StreamResponse:
        wants_stream = bool(body.get("stream"))
        payload = sanitize(body)
        dropped = sorted(set(body) & OMIT_FIELDS)
        log.info("chatgpt request model=%s items=%s tools=%s dropped=%s", payload.get("model"),
                 len(payload.get("input") or []), len(payload.get("tools") or []), dropped)
        for attempt in (0, 1):
            token = await self.auth.access_token(http, force=attempt == 1)
            headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                       "Accept": "text/event-stream"}
            upstream = await http.post(f"{API_BASE}/responses", json=payload, headers=headers,
                                       timeout=aiohttp.ClientTimeout(total=None, sock_read=600))
            if upstream.status == 401 and attempt == 0:
                await upstream.read()
                upstream.release()
                continue
            break
        if upstream.status != 200:
            text = await upstream.text()
            upstream.release()
            log.warning("chatgpt upstream %s: %s", upstream.status, text[:500])
            return web.Response(status=upstream.status, text=text,
                                content_type=upstream.content_type or "application/json")
        try:
            if wants_stream:
                resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
                await resp.prepare(request)
                async for chunk in upstream.content.iter_any():
                    await resp.write(chunk)
                await resp.write_eof()
                return resp
            # Non-streaming client: collect the stream, return the final response object.
            final: dict[str, Any] | None = None
            async for raw in upstream.content:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                try:
                    ev = json.loads(line[5:].strip())
                except ValueError:
                    continue
                if ev.get("type") in ("response.completed", "response.failed", "response.incomplete"):
                    final = ev.get("response")
            if final is None:
                return web.json_response({"error": {"message": "stream ended without response.completed", "type": "upstream"}}, status=502)
            return web.json_response(final)
        finally:
            upstream.release()
