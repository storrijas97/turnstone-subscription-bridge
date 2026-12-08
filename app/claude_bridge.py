"""Claude subscription backend: drives the official, unmodified Claude Code CLI.

Each OpenAI Chat Completions request becomes one ``claude -p`` run:

* the client's system messages become ``--system-prompt-file`` (Claude Code's own
  agent prompt and built-in tools are turned off with ``--tools ""``);
* the client's tools are advertised through a per-request inert MCP server
  (``inert_mcp.py``) so the model can call them, but nothing runs inside Claude Code;
* the conversation is sent as one stream-json user message (a transcript of earlier
  turns plus the latest message, with images as image blocks);
* the model's first response is streamed back as Chat Completions chunks, and
  Claude Code is stopped as soon as that response ends. Tool calls go back to the
  client, which runs them and sends the results in the next request.

Authentication belongs entirely to Claude Code: the user signs in with
``claude auth login`` inside the container. This module never reads, copies or
forwards Claude credentials, and strips Anthropic API-key variables from the
child environment so requests always use the subscription login.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import tempfile
import time
import uuid
from typing import Any

from aiohttp import web

log = logging.getLogger("subbridge.claude")

CLAUDE_BIN = os.environ.get("CLAUDE_BIN") or shutil.which("claude") or "claude"
MCP_PYTHON = os.environ.get("MCP_PYTHON", "python")
INERT_MCP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "inert_mcp.py")
MAX_CONCURRENCY = int(os.environ.get("CLAUDE_MAX_CONCURRENCY", "2"))
REQUEST_TIMEOUT_S = int(os.environ.get("CLAUDE_REQUEST_TIMEOUT", "900"))
MCP_SERVER = "t"
MCP_PREFIX = f"mcp__{MCP_SERVER}__"

# Model ids the bridge advertises; anything else starting with "claude-" is passed
# to --model unchanged (full model names work too).
ALIASES = {
    "claude-opus": "opus",
    "claude-sonnet": "sonnet",
    "claude-haiku": "haiku",
    "claude-fable": "fable",
}
LABELS = {
    "claude-opus": "Claude Opus (latest)",
    "claude-sonnet": "Claude Sonnet (latest)",
    "claude-haiku": "Claude Haiku (latest)",
    "claude-fable": "Claude Fable (latest)",
}
EFFORTS = {"low", "medium", "high", "xhigh", "max"}
STRIP_ENV = {
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_FOUNDRY_API_KEY",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    "SUBBRIDGE_API_KEY",
}

TRANSCRIPT_PREAMBLE = (
    "The conversation so far is reproduced below, oldest first. Turns marked assistant, "
    "including their tool calls, were written by you. Tool results are the outputs of "
    "those calls. Continue the conversation: reply to the final message as the assistant. "
    "To use a tool, call it through your tool interface; never write tool calls as text "
    "or imitate the transcript markup.\n"
)


FAMILY_ORDER = ["opus", "sonnet", "haiku", "fable", "mythos"]
DISCOVERY_TIMEOUT_S = 60


def _child_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in STRIP_ENV}
    env.setdefault("USER", "app")
    return env


async def discover_models() -> list[dict[str, Any]] | None:
    """The signed-in account's own model picker, from Claude Code's ``initialize`` handshake.

    Only ``initialize`` is written and stdin is closed, so no prompt is sent and no
    usage is consumed. Returns rows for the Subscriptions picker:
    ``{id, label, group, supports_effort, note?}``: one "always the latest" row per
    family alias, then each specific version. ``None`` when the handshake fails.
    """
    cmd = [
        CLAUDE_BIN, "-p", "--model", "sonnet",
        "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
        "--tools", "", "--setting-sources", "", "--strict-mcp-config",
        "--mcp-config", json.dumps({"mcpServers": {}}),
        "--disable-slash-commands", "--no-session-persistence",
    ]
    handshake = json.dumps({"type": "control_request", "request_id": "picker",
                            "request": {"subtype": "initialize"}}) + "\n"
    work = tempfile.mkdtemp(prefix="cc-picker-")
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=work, env=_child_env(), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True, limit=16 * 1024 * 1024)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(handshake.encode()), timeout=DISCOVERY_TIMEOUT_S)
        except asyncio.TimeoutError:
            _kill(proc)
            return None
    except OSError:
        return None
    finally:
        shutil.rmtree(work, ignore_errors=True)
    response = None
    for line in out.decode("utf-8", "replace").splitlines():
        if line.startswith("{"):
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") == "control_response":
                response = (ev.get("response") or {}).get("response") or {}
                break
    if not response or not response.get("models"):
        return None
    plan = str((response.get("account") or {}).get("subscriptionType") or "").lower()
    # Fable is included on Max and on premium Team/Enterprise seats; Pro and standard
    # seats pay usage credits from the first request (support.claude.com/en/articles/15424964).
    fable_note = None
    if "pro" in plan:
        fable_note = "Uses paid usage credits on Pro plans"
    elif "team" in plan or "enterprise" in plan:
        fable_note = "Uses paid usage credits on standard Team/Enterprise seats"

    rows: list[tuple[tuple, dict[str, Any]]] = []
    seen: set[str] = set()
    for i, r in enumerate(response["models"]):
        value = str(r.get("value") or "")
        resolved = str(r.get("resolvedModel") or "").removesuffix("[1m]")
        if not resolved or value == "default":
            continue
        m = re.match(r"claude-([a-z]+)", resolved)
        family = m.group(1) if m else "other"
        rank = FAMILY_ORDER.index(family) if family in FAMILY_ORDER else len(FAMILY_ORDER)
        name = r.get("displayName") or resolved
        base = {"group": family.title(), "supports_effort": bool(r.get("supportsEffort"))}
        if family == "fable" and fable_note:
            base["note"] = fable_note
        if value == family:  # the family alias (opus, sonnet, ...): follows the newest version
            rows.append(((rank, 0, i), {**base, "id": f"claude-{family}",
                                        "label": f"{family.title()} - always the latest (now {name})"}))
        if resolved not in seen:
            seen.add(resolved)
            rows.append(((rank, 1, i), {**base, "id": resolved, "label": name}))
    return [row for _, row in sorted(rows, key=lambda x: x[0])]


def fallback_models() -> list[dict[str, Any]]:
    """Family aliases only, for when the account's picker can't be read."""
    return [{"id": mid, "label": label, "group": mid.split("-")[1].title(), "supports_effort": True}
            for mid, label in LABELS.items()]


def is_claude_model(model: str) -> bool:
    return model in ALIASES or model.startswith("claude-")


def cli_model(model: str) -> str:
    return ALIASES.get(model, model)


def _text_of(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for p in content:
        if isinstance(p, dict) and p.get("type") in ("text", "input_text"):
            parts.append(p.get("text", ""))
    return "\n".join(parts)


def _image_block(part: dict[str, Any]) -> dict[str, Any] | None:
    url = (part.get("image_url") or {}).get("url") if isinstance(part.get("image_url"), dict) else part.get("image_url")
    if not url:
        return None
    m = re.match(r"data:(image/[\w.+-]+);base64,(.*)", url, re.S)
    if m:
        return {"type": "image", "source": {"type": "base64", "media_type": m.group(1), "data": m.group(2)}}
    if url.startswith(("http://", "https://")):
        return {"type": "image", "source": {"type": "url", "url": url}}
    return None


class _Blocks:
    """Builds Anthropic content blocks, merging adjacent text."""

    def __init__(self) -> None:
        self.blocks: list[dict[str, Any]] = []

    def text(self, s: str) -> None:
        if not s:
            return
        if self.blocks and self.blocks[-1]["type"] == "text":
            self.blocks[-1]["text"] += s
        else:
            self.blocks.append({"type": "text", "text": s})

    def content(self, content: Any) -> None:
        if content is None:
            return
        if isinstance(content, str):
            self.text(content)
            return
        for p in content:
            if not isinstance(p, dict):
                continue
            if p.get("type") in ("text", "input_text"):
                self.text(p.get("text", ""))
            elif p.get("type") in ("image_url", "input_image"):
                img = _image_block(p)
                if img:
                    self.blocks.append(img)
                else:
                    self.text("[image omitted]")


def build_prompt(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """Return (system_prompt, user_content_blocks) for one Claude Code run."""
    system_parts: list[str] = []
    convo: list[dict[str, Any]] = []
    for m in messages:
        if m.get("role") in ("system", "developer"):
            system_parts.append(_text_of(m.get("content")))
        else:
            convo.append(m)
    b = _Blocks()
    if len(convo) == 1 and convo[0].get("role") == "user":
        b.content(convo[0].get("content"))
        if not b.blocks:
            b.text("(empty message)")
        return "\n\n".join(p for p in system_parts if p), b.blocks

    latest = convo[-1] if convo and convo[-1].get("role") == "user" else None
    history = convo[:-1] if latest is not None else convo
    b.text(TRANSCRIPT_PREAMBLE + "\n<transcript>\n")
    for m in history:
        role = m.get("role")
        if role in ("user", "assistant"):
            b.text(f"<turn role=\"{role}\">\n")
            b.content(m.get("content"))
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                b.text(f"\n<tool_call id=\"{tc.get('id', '')}\" name=\"{fn.get('name', '')}\">"
                       f"{fn.get('arguments') or '{}'}</tool_call>")
            b.text("\n</turn>\n")
        elif role == "tool":
            name = f" name=\"{m['name']}\"" if m.get("name") else ""
            b.text(f"<tool_result tool_call_id=\"{m.get('tool_call_id', '')}\"{name}>\n")
            b.content(m.get("content"))
            b.text("\n</tool_result>\n")
    b.text("</transcript>\n\n")
    if latest is not None:
        b.text("The latest message, from the user:\n\n")
        b.content(latest.get("content"))
    else:
        b.text("The last entry above is the most recent. Use the tool results to carry on "
               "with the task, or answer the user if it is done.")
    return "\n\n".join(p for p in system_parts if p), b.blocks


def mcp_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    out = []
    for t in tools or []:
        fn = t.get("function") if t.get("type") == "function" else None
        if not fn or not fn.get("name"):
            continue
        out.append({
            "name": fn["name"],
            "description": fn.get("description") or "",
            "inputSchema": fn.get("parameters") or {"type": "object", "properties": {}},
        })
    return out


class ClaudeBackend:
    def __init__(self) -> None:
        self._sem = asyncio.Semaphore(MAX_CONCURRENCY)

    def models(self) -> list[str]:
        return list(ALIASES)

    async def chat(self, request: web.Request, body: dict[str, Any]) -> web.StreamResponse:
        model = body.get("model", "")
        stream = bool(body.get("stream"))
        include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
        system, content = build_prompt(body.get("messages") or [])
        tools = mcp_tools(body.get("tools"))
        if body.get("tool_choice") == "none":
            tools = []
        effort = body.get("reasoning_effort")

        work = tempfile.mkdtemp(prefix="cc-")
        try:
            sys_path = os.path.join(work, "system.md")
            with open(sys_path, "w", encoding="utf-8") as f:
                f.write(system or "You are a helpful assistant.")
            cmd = [
                CLAUDE_BIN, "-p",
                "--input-format", "stream-json", "--output-format", "stream-json",
                "--verbose", "--include-partial-messages",
                "--model", cli_model(model),
                "--system-prompt-file", sys_path,
                "--tools", "",
                "--strict-mcp-config",
                "--setting-sources", "",
                "--no-session-persistence",
                "--disable-slash-commands",
            ]
            env = {k: v for k, v in os.environ.items() if k not in STRIP_ENV}
            env.setdefault("USER", "app")
            if isinstance(effort, str) and effort in EFFORTS:
                cmd += ["--effort", effort]
            elif effort in ("none", "off", "minimal"):
                env["MAX_THINKING_TOKENS"] = "0"
            if tools:
                tools_path = os.path.join(work, "tools.json")
                with open(tools_path, "w", encoding="utf-8") as f:
                    json.dump(tools, f)
                mcp_cfg = {"mcpServers": {MCP_SERVER: {"type": "stdio", "command": MCP_PYTHON,
                                                       "args": ["-I", INERT_MCP, tools_path]}}}
                cmd += ["--mcp-config", json.dumps(mcp_cfg), "--allowedTools", f"mcp__{MCP_SERVER}"]
            log.info("claude request model=%s msgs=%s tools=%s effort=%s",
                     model, len(body.get("messages") or []), len(tools), effort)
            async with self._sem:
                return await self._run(request, cmd, env, work, content, model, stream, include_usage)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    async def _run(self, request, cmd, env, cwd, content, model, stream, include_usage) -> web.StreamResponse:
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True, limit=64 * 1024 * 1024,
        )
        stderr_task = asyncio.create_task(proc.stderr.read())
        cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        created = int(time.time())
        resp: web.StreamResponse | None = None
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        blocks: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}
        stop_reason: str | None = None
        error: str | None = None
        sent_role = False

        async def emit(delta: dict[str, Any], finish: str | None = None, extra: dict | None = None) -> None:
            nonlocal resp, sent_role
            if not stream:
                return
            if resp is None:
                resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
                await resp.prepare(request)
            if not sent_role:
                delta = {"role": "assistant", **delta}
                sent_role = True
            chunk = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                     "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            if extra:
                chunk.update(extra)
            await resp.write(f"data: {json.dumps(chunk)}\n\n".encode())

        try:
            msg = {"type": "user", "message": {"role": "user", "content": content}}
            proc.stdin.write((json.dumps(msg) + "\n").encode())
            await proc.stdin.drain()
            proc.stdin.close()

            deadline = time.monotonic() + REQUEST_TIMEOUT_S
            finished = False
            while not finished:
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=max(1, deadline - time.monotonic()))
                if not line:
                    break
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                et = ev.get("type")
                if et == "stream_event":
                    se = ev.get("event") or {}
                    st = se.get("type")
                    if st == "message_start":
                        u = (se.get("message") or {}).get("usage") or {}
                        usage.update({k: v for k, v in u.items() if isinstance(v, int)})
                    elif st == "content_block_start":
                        cb = se.get("content_block") or {}
                        blocks[se.get("index", 0)] = {"type": cb.get("type"), "id": cb.get("id"),
                                                      "name": cb.get("name"), "json": ""}
                    elif st == "content_block_delta":
                        d = se.get("delta") or {}
                        if d.get("type") == "text_delta":
                            text_parts.append(d.get("text", ""))
                            await emit({"content": d.get("text", "")})
                        elif d.get("type") == "thinking_delta":
                            reasoning_parts.append(d.get("thinking", ""))
                            await emit({"reasoning_content": d.get("thinking", "")})
                        elif d.get("type") == "input_json_delta":
                            blk = blocks.setdefault(se.get("index", 0), {"type": "tool_use", "json": ""})
                            blk["json"] += d.get("partial_json", "")
                    elif st == "message_delta":
                        stop_reason = (se.get("delta") or {}).get("stop_reason") or stop_reason
                        u = se.get("usage") or {}
                        usage.update({k: v for k, v in u.items() if isinstance(v, int)})
                    elif st == "message_stop":
                        finished = True  # first model response is complete; stop here
                elif et == "result":
                    if ev.get("is_error") and not text_parts and not blocks:
                        error = str(ev.get("result") or ev.get("subtype") or "Claude Code error")
                    finished = True
                elif et == "assistant" and not blocks and not text_parts:
                    # Synthetic assistant messages carry API errors (e.g. "API Error: 429 ...").
                    m = ev.get("message") or {}
                    if m.get("model") == "<synthetic>" or ev.get("error"):
                        error = _text_of(m.get("content")) or str(ev.get("error"))
        except asyncio.TimeoutError:
            error = f"Claude Code did not finish within {REQUEST_TIMEOUT_S}s"
        except (ConnectionResetError, asyncio.CancelledError):
            _kill(proc)
            raise
        finally:
            _kill(proc)
            try:
                await asyncio.wait_for(proc.wait(), timeout=10)
            except asyncio.TimeoutError:
                pass

        stderr = (await stderr_task).decode("utf-8", "replace") if stderr_task.done() else ""
        tool_calls = []
        for idx in sorted(blocks):
            blk = blocks[idx]
            if blk.get("type") != "tool_use":
                continue
            name = blk.get("name") or ""
            if name.startswith(MCP_PREFIX):
                name = name[len(MCP_PREFIX):]
            tool_calls.append({"id": blk.get("id") or f"call_{uuid.uuid4().hex[:24]}", "type": "function",
                               "function": {"name": name, "arguments": blk.get("json") or "{}"}})

        if error is None and not text_parts and not tool_calls and stop_reason is None:
            error = "Claude Code exited without a response" + (f": {stderr.strip()[-500:]}" if stderr.strip() else "")
        if error:
            log.warning("claude error: %s", error[:500])
            status = 429 if re.search(r"\b429\b|rate.?limit|usage limit", error, re.I) else 502
            if resp is not None:  # stream already started: report in-band
                await emit({"content": f"\n[bridge error: {error}]"}, finish="stop")
                await resp.write(b"data: [DONE]\n\n")
                await resp.write_eof()
                return resp
            return web.json_response({"error": {"message": error, "type": "claude_code"}}, status=status)

        finish = "tool_calls" if tool_calls else ("length" if stop_reason == "max_tokens" else "stop")
        prompt_tokens = sum(usage.get(k, 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        oai_usage = {"prompt_tokens": prompt_tokens, "completion_tokens": usage.get("output_tokens", 0),
                     "total_tokens": prompt_tokens + usage.get("output_tokens", 0),
                     "prompt_tokens_details": {"cached_tokens": usage.get("cache_read_input_tokens", 0)}}
        log.info("claude done finish=%s tool_calls=%s usage=%s", finish, len(tool_calls), oai_usage)

        if not stream:
            message: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts) or None}
            if reasoning_parts:
                message["reasoning_content"] = "".join(reasoning_parts)
            if tool_calls:
                message["tool_calls"] = tool_calls
            return web.json_response({"id": cid, "object": "chat.completion", "created": created, "model": model,
                                      "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                                      "usage": oai_usage})
        if tool_calls:
            await emit({"tool_calls": [{"index": i, **tc} for i, tc in enumerate(tool_calls)]})
        await emit({}, finish=finish)
        if include_usage:
            await resp.write(f"data: {json.dumps({'id': cid, 'object': 'chat.completion.chunk', 'created': created, 'model': model, 'choices': [], 'usage': oai_usage})}\n\n".encode())
        await resp.write(b"data: [DONE]\n\n")
        await resp.write_eof()
        return resp


def _kill(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
