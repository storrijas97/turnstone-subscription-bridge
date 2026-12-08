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
import json
import logging
import os
import time
import uuid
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
