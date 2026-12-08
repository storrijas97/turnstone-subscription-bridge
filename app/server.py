"""turnstone-subscription-bridge: OpenAI-compatible endpoint backed by personal subscriptions.

  POST /v1/responses          ChatGPT plan (Sign in with ChatGPT, open-source flow)
  POST /v1/chat/completions   Claude subscription (official Claude Code CLI, claude-* models)
  GET  /v1/models             models from both backends
  GET  /health                liveness and sign-in state (no auth)

Every /v1 route requires ``Authorization: Bearer $SUBBRIDGE_API_KEY``.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import subprocess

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
    if request.path.startswith("/v1/"):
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
    data = [{"id": m, "object": "model", "owned_by": "claude-subscription"} for m in request.app["claude"].models()]
    for m in await request.app["chatgpt"].list_models(request.app["http"]):
        data.append({"id": m.get("slug"), "object": "model", "owned_by": "chatgpt-plan",
                     "display_name": m.get("display_name")})
    return web.json_response({"object": "list", "data": data})


def _claude_signed_in() -> bool | None:
    try:
        out = subprocess.run([claude_bridge.CLAUDE_BIN, "auth", "status"], capture_output=True, text=True, timeout=20,
                             env={k: v for k, v in os.environ.items() if k not in claude_bridge.STRIP_ENV})
        return '"loggedIn": true' in out.stdout or out.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return None


async def health(request: web.Request) -> web.Response:
    cred = chatgpt.load_credential()
    return web.json_response({
        "ok": True,
        "chatgpt_signed_in": bool(cred and cred.get("refresh_token")),
        "claude_cli": bool(shutil.which(claude_bridge.CLAUDE_BIN) or os.path.exists(claude_bridge.CLAUDE_BIN)),
        "claude_signed_in": request.app["claude_status"],
    })


async def on_startup(app: web.Application) -> None:
    app["http"] = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=30))
    app["claude_status"] = _claude_signed_in()
    log.info("bridge up: chatgpt_signed_in=%s claude_signed_in=%s",
             bool((chatgpt.load_credential() or {}).get("refresh_token")), app["claude_status"])


async def on_cleanup(app: web.Application) -> None:
    await app["http"].close()


def make_app() -> web.Application:
    app = web.Application(middlewares=[auth], client_max_size=64 * 1024 * 1024)
    app["chatgpt"] = chatgpt.ChatGPTBackend()
    app["claude"] = claude_bridge.ClaudeBackend()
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
