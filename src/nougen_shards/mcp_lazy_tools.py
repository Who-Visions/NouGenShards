"""Lazy tool surface: a small ``tools/list`` plus search, for hosts that opt in.

A full node advertises every tool schema in ``tools/list`` and the client pays
for that block on every turn. For a host named in ``NOUGEN_MCP_LAZY_HOSTS`` this
ASGI wrapper shrinks the advertised list to the discovery tools plus an optional
pinned core, and lets the agent reach the rest the way Claudecode1's progressive
disclosure did: ``tool_search`` finds a tool, ``tool_describe`` loads its one
schema, ``tool_call`` runs it. No model is involved at any step.

Security shape. ``tool_call`` is virtual: this wrapper rewrites it into the
plain ``tools/call`` for the named tool *before* the request reaches the inner
app. Host scoping (``mcp_host_scope``) and every per-tool gate therefore judge
the real tool name, exactly as if the client had called it directly, and
``tool_call`` can never widen what a host may run. It also refuses to wrap
itself or the other discovery tools.

Deployment config, never code (no operator hostnames in the runtime):
``NOUGEN_MCP_LAZY_HOSTS`` comma list of hosts that get the lazy surface;
``NOUGEN_MCP_LAZY_PINNED`` comma list of tool names kept in the advertised list.
With neither set every request passes through byte for byte.
"""
from __future__ import annotations

import json
import os
from typing import Any, Awaitable, Callable, Dict, Iterable, Optional

from .mcp_host_scope import _bare, _hosts
from .tool_catalog import META_TOOLS

CALL_TOOL: Dict[str, Any] = {
    "name": "tool_call",
    "description": (
        "Run any tool of this server by name. Find one with tool_search, read its schema "
        "with tool_describe, then call it here with its arguments."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Exact tool name from tool_search."},
            "arguments": {"type": "object", "description": "Arguments for that tool, per tool_describe."},
        },
        "required": ["name"],
    },
}


def load_lazy_hosts(env: Optional[Dict[str, str]] = None) -> frozenset:
    env = os.environ if env is None else env
    return frozenset(h for h in (_bare(x) for x in (env.get("NOUGEN_MCP_LAZY_HOSTS") or "").split(",")) if h)


def load_pinned(env: Optional[Dict[str, str]] = None) -> frozenset:
    env = os.environ if env is None else env
    return frozenset(x.strip() for x in (env.get("NOUGEN_MCP_LAZY_PINNED") or "").split(",") if x.strip())


def _error(req_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _unwrap(msg: Any) -> Any:
    """Return (rewritten_message, refusal). A ``tool_call`` becomes the plain call
    it names; anything else is returned unchanged with no refusal."""
    if not (isinstance(msg, dict) and msg.get("method") == "tools/call"):
        return msg, None
    params = msg.get("params")
    if not (isinstance(params, dict) and params.get("name") == "tool_call"):
        return msg, None
    args = params.get("arguments")
    inner = args.get("name") if isinstance(args, dict) else None
    inner_args = args.get("arguments", {}) if isinstance(args, dict) else {}
    if not isinstance(inner, str) or not inner:
        return msg, _error(msg.get("id"), -32602, "tool_call needs a string 'name'")
    if inner in META_TOOLS:
        return msg, _error(msg.get("id"), -32602, f"'{inner}' is a discovery tool: call it directly")
    if inner_args is None:
        inner_args = {}
    if not isinstance(inner_args, dict):
        return msg, _error(msg.get("id"), -32602, "tool_call 'arguments' must be an object")
    rewritten = dict(msg)
    rewritten["params"] = {**{k: v for k, v in params.items() if k not in ("name", "arguments")},
                           "name": inner, "arguments": inner_args}
    return rewritten, None


def _shrink(msg: Any, keep: frozenset) -> Any:
    if isinstance(msg, dict) and isinstance(msg.get("result"), dict) and isinstance(msg["result"].get("tools"), list):
        kept = [t for t in msg["result"]["tools"] if isinstance(t, dict) and t.get("name") in keep]
        if "tool_call" in keep and not any(t.get("name") == "tool_call" for t in kept):
            kept.append(dict(CALL_TOOL))
        msg["result"]["tools"] = kept
    return msg


class LazyToolsMCP:
    """ASGI wrapper; see module docstring."""

    def __init__(self, app: Callable[..., Awaitable[None]], hosts: Optional[Iterable[str]] = None,
                 pinned: Optional[Iterable[str]] = None):
        self.app = app
        self.hosts = load_lazy_hosts() if hosts is None else frozenset(_bare(h) for h in hosts)
        self.keep = frozenset(META_TOOLS) | (load_pinned() if pinned is None else frozenset(pinned))

    async def __call__(self, scope, receive, send):
        if (not self.hosts or scope.get("type") != "http" or scope.get("method") != "POST"
                or not any(h in self.hosts for h in _hosts(scope))):
            return await self.app(scope, receive, send)

        body = b""
        while True:
            event = await receive()
            body += event.get("body", b"")
            if not event.get("more_body"):
                break
        try:
            payload = json.loads(body or b"null")
        except ValueError:
            payload = None

        batch = isinstance(payload, list)
        pairs = [_unwrap(m) for m in (payload if batch else [payload])]
        refusals = [r for _, r in pairs if r]
        if refusals:
            out = json.dumps(refusals if batch else refusals[0]).encode()
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(out)).encode())]})
            await send({"type": "http.response.body", "body": out})
            return
        rewritten = [m for m, _ in pairs]
        if payload is not None and rewritten != (payload if batch else [payload]):
            body = json.dumps(rewritten if batch else rewritten[0]).encode()

        sent = False

        async def replay():
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        start: Dict[str, Any] = {}
        chunks = []

        async def capture(event):
            if event["type"] == "http.response.start":
                start.update(event)
            elif event["type"] == "http.response.body":
                chunks.append(event.get("body", b""))
                if not event.get("more_body"):
                    await flush()

        async def flush():
            raw = b"".join(chunks)
            headers = list(start.get("headers") or [])
            ctype = next((v for k, v in headers if k.lower() == b"content-type"), b"")
            if b"json" in ctype:
                try:
                    data = json.loads(raw)
                    data = [_shrink(m, self.keep) for m in data] if isinstance(data, list) else _shrink(data, self.keep)
                    raw = json.dumps(data).encode()
                except ValueError:
                    pass
            headers = [(k, v) for k, v in headers if k.lower() != b"content-length"]
            headers.append((b"content-length", str(len(raw)).encode()))
            await send({"type": "http.response.start", "status": start.get("status", 200), "headers": headers})
            await send({"type": "http.response.body", "body": raw})

        await self.app(scope, replay, capture)
