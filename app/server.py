"""turnstone-subscription-bridge: OpenAI-compatible endpoint backed by personal subscriptions.

  POST /v1/responses          ChatGPT plan (Sign in with ChatGPT, open-source flow)
  POST /v1/chat/completions   Claude subscription (official Claude Code CLI, claude-* models)
  GET  /v1/models             models from both backends
  GET  /health                liveness and sign-in state (no auth)

Admin API (used by Turnstone's Models > Subscriptions section):
  GET  /admin/status[?refresh=1]      ChatGPT and Claude Code sign-in state
  GET  /admin/models                  models each signed-in subscription offers
  POST /admin/chatgpt/login/start     -> {authorize_url}
  POST /admin/chatgpt/login/finish    {redirect_url} (the address the browser ended on)
  POST /admin/chatgpt/logout

Every /v1 and /admin route requires ``Authorization: Bearer $SUBBRIDGE_API_KEY``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import shutil
import time

import aiohttp
from aiohttp import web

import chatgpt
import claude_bridge

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("subbridge")

API_KEY = os.environ.get("SUBBRIDGE_API_KEY", "")
if len(API_KEY) < 24:
    raise SystemExit("SUBBRIDGE_API_KEY must be set to a random value of at least 24 characters")


def _err(status: int, message: str, typ: str = "invalid_request_error") -> web.Response:
    return web.json_response({"error": {"message": message, "type": typ}}, status=status)


@web.middleware
async def auth(request: web.Request, handler):
    if request.path.startswith(("/v1/", "/admin/")):
        header = request.headers.get("Authorization", "")
        token = header[7:] if header.startswith("Bearer ") else ""
        if not secrets.compare_digest(token.encode(), API_KEY.encode()):
            return _err(401, "invalid API key", "authentication_error")
    try:
        return await handler(request)
    except chatgpt.NotSignedIn as e:
        return _err(401, str(e), "not_signed_in")


async def _json(request: web.Request) -> dict:
    try:
        body = await request.json()
    except (ValueError, json.JSONDecodeError):
        raise web.HTTPBadRequest(text='{"error":{"message":"body must be JSON"}}', content_type="application/json")
    if not isinstance(body, dict) or not body.get("model"):
        raise web.HTTPBadRequest(text='{"error":{"message":"model is required"}}', content_type="application/json")
    return body


async def responses(request: web.Request) -> web.StreamResponse:
    body = await _json(request)
    if claude_bridge.is_claude_model(body["model"]):
        return _err(400, "Claude models are served on /v1/chat/completions (use the chat API surface)")
    return await request.app["chatgpt"].responses(request, body, request.app["http"])


async def chat_completions(request: web.Request) -> web.StreamResponse:
    body = await _json(request)
    if not claude_bridge.is_claude_model(body["model"]):
        return _err(400, "ChatGPT models are served on /v1/responses (use the responses API surface)")
    return await request.app["claude"].chat(request, body)


async def models(request: web.Request) -> web.Response:
    data = [{"id": m["id"], "object": "model", "owned_by": "claude-subscription"}
            for m in await claude_models(request.app)]
    for m in await request.app["chatgpt"].list_models(request.app["http"]):
        data.append({"id": m.get("slug"), "object": "model", "owned_by": "chatgpt-plan",
                     "display_name": m.get("display_name")})
    return web.json_response({"object": "list", "data": data})


CLAUDE_LOGIN_COMMAND = "docker compose exec -it subbridge claude auth login"
CLAUDE_STATUS_TTL_S = 60
CLAUDE_MODELS_TTL_S = 1800
PENDING_LOGIN_TTL_S = 900


async def claude_status(app: web.Application, refresh: bool = False) -> dict:
    """What `claude auth status` reports (no credentials are read by the bridge)."""
    ts, cached = app.get("claude_status", (0.0, None))
    if cached is not None and not refresh and time.time() - ts < CLAUDE_STATUS_TTL_S:
        return cached
    env = {k: v for k, v in os.environ.items() if k not in claude_bridge.STRIP_ENV}
    env.setdefault("USER", "app")
    try:
        proc = await asyncio.create_subprocess_exec(
            claude_bridge.CLAUDE_BIN, "auth", "status", env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
        data = json.loads(out.decode() or "{}")
        result = {
            "signed_in": bool(data.get("loggedIn")),
            "auth_method": data.get("authMethod"),
            "subscription_type": data.get("subscriptionType"),
            "email": data.get("email") or data.get("emailAddress"),
            "cli_version": None,
        }
    except FileNotFoundError:
        result = {"signed_in": False, "error": "Claude Code CLI is not installed in the bridge"}
    except (OSError, ValueError, asyncio.TimeoutError) as exc:
        result = {"signed_in": False, "error": f"could not read Claude Code status ({exc.__class__.__name__})"}
    result["login_command"] = CLAUDE_LOGIN_COMMAND
    app["claude_status"] = (time.time(), result)
    return result


async def claude_models(app: web.Application, refresh: bool = False) -> list[dict]:
    """The account's Claude models (Claude Code's picker), cached; aliases only as a fallback."""
    ts, cached = app.get("claude_models", (0.0, None))
    if cached and not refresh and time.time() - ts < CLAUDE_MODELS_TTL_S:
        return cached
    rows = await claude_bridge.discover_models()
    if rows:
        app["claude_models"] = (time.time(), rows)
        return rows
    log.warning("could not read Claude Code's model list; offering the family aliases only")
    return cached or claude_bridge.fallback_models()


async def admin_status(request: web.Request) -> web.Response:
    refresh = request.query.get("refresh") == "1"
    claude = await claude_status(request.app, refresh)
    if refresh and claude.get("signed_in"):
        request.app.pop("claude_models", None)
    return web.json_response({"chatgpt": chatgpt.status(), "claude": claude})


async def admin_models(request: web.Request) -> web.Response:
    out = {"chatgpt": [], "claude": []}
    for m in await request.app["chatgpt"].list_models(request.app["http"]):
        if m.get("slug"):
            out["chatgpt"].append({"id": m["slug"], "label": m.get("display_name") or m["slug"],
                                   "supports_effort": True})
    if (await claude_status(request.app)).get("signed_in"):
        out["claude"] = await claude_models(request.app)
    return web.json_response(out)


def _prune_pending(app: web.Application) -> None:
    now = time.time()
    for state in [s for s, p in app["pending_logins"].items() if now - p.created > PENDING_LOGIN_TTL_S]:
        del app["pending_logins"][state]


async def admin_chatgpt_login_start(request: web.Request) -> web.Response:
    _prune_pending(request.app)
    pending = chatgpt.begin_login()
    request.app["pending_logins"][pending.state] = pending
    return web.json_response({"authorize_url": pending.authorize_url, "redirect_uri": pending.redirect_uri,
                              "expires_in": PENDING_LOGIN_TTL_S})


async def admin_chatgpt_login_finish(request: web.Request) -> web.Response:
    body = await request.json()
    redirect_url = body.get("redirect_url") if isinstance(body, dict) else None
    if not isinstance(redirect_url, str) or not redirect_url.strip():
        return _err(400, "redirect_url is required")
    query = chatgpt.parse_redirect(redirect_url)
    _prune_pending(request.app)
    pending = request.app["pending_logins"].pop(query.get("state", ""), None)
    if pending is None:
        return _err(400, "This sign-in has expired or was already used. Start the sign-in again.")
    try:
        await chatgpt.complete_login(request.app["http"], pending, query)
    except chatgpt.LoginError as e:
        return _err(400, str(e))
    request.app["chatgpt"].forget_models()
    return web.json_response({"chatgpt": chatgpt.status()})


async def admin_chatgpt_logout(request: web.Request) -> web.Response:
    note = await chatgpt.logout(request.app["http"])
    request.app["chatgpt"].forget_models()
    return web.json_response({"result": note, "chatgpt": chatgpt.status()})


async def health(request: web.Request) -> web.Response:
    claude = await claude_status(request.app)
    return web.json_response({
        "ok": True,
        "chatgpt_signed_in": chatgpt.status()["signed_in"],
        "claude_cli": bool(shutil.which(claude_bridge.CLAUDE_BIN) or os.path.exists(claude_bridge.CLAUDE_BIN)),
        "claude_signed_in": claude.get("signed_in"),
    })


async def on_startup(app: web.Application) -> None:
    app["http"] = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=30))
    claude = await claude_status(app)
    log.info("bridge up: chatgpt_signed_in=%s claude_signed_in=%s",
             chatgpt.status()["signed_in"], claude.get("signed_in"))


async def on_cleanup(app: web.Application) -> None:
    await app["http"].close()


def make_app() -> web.Application:
    app = web.Application(middlewares=[auth], client_max_size=64 * 1024 * 1024)
    app["chatgpt"] = chatgpt.ChatGPTBackend()
    app["claude"] = claude_bridge.ClaudeBackend()
    app["pending_logins"] = {}
    app.router.add_get("/admin/status", admin_status)
    app.router.add_get("/admin/models", admin_models)
    app.router.add_post("/admin/chatgpt/login/start", admin_chatgpt_login_start)
    app.router.add_post("/admin/chatgpt/login/finish", admin_chatgpt_login_finish)
    app.router.add_post("/admin/chatgpt/logout", admin_chatgpt_logout)
    app.router.add_post("/v1/responses", responses)
    app.router.add_post("/v1/chat/completions", chat_completions)
    app.router.add_get("/v1/models", models)
    app.router.add_get("/health", health)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


if __name__ == "__main__":
    web.run_app(make_app(), host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8080")),
                access_log=None)
