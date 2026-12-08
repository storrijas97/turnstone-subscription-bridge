"""Inert MCP server: advertises the client's tool schemas to Claude Code, never runs them.

Started by Claude Code as a stdio MCP server (one per request). It answers
``initialize`` and ``tools/list`` from the JSON file given as argv[1], and leaves
``tools/call`` unanswered on purpose: the bridge reads the model's tool_use from
the stream and stops Claude Code before any tool would run, so the client
(Turnstone) executes the tool in its own sandbox and sends the result back on the
next request. Blocking here also keeps Claude Code from starting a second model
request after the first one ends in tool_use.
"""

import json
import sys


def main() -> None:
    with open(sys.argv[1], encoding="utf-8") as f:
        tools = json.load(f)
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        method, mid = msg.get("method"), msg.get("id")
        if mid is None:  # notification
            continue
        if method == "initialize":
            ver = (msg.get("params") or {}).get("protocolVersion") or "2025-06-18"
            result = {
                "protocolVersion": ver,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "turnstone-tools", "version": "1"},
            }
        elif method == "tools/list":
            result = {"tools": tools}
        elif method == "ping":
            result = {}
        elif method == "tools/call":
            continue  # never answered; the bridge stops Claude Code first
        else:
            out.write(json.dumps({"jsonrpc": "2.0", "id": mid,
                                  "error": {"code": -32601, "message": "method not found"}}) + "\n")
            out.flush()
            continue
        out.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
