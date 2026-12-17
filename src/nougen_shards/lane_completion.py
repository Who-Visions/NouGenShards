"""Completion wakes and local, bounded NouGenMsg routing."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.request

PR = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/\d+")
BROADCAST_TARGETS = frozenset({"all", "@all", "fleet", "@fleet"})


def require_broadcast(target: str, broadcast: bool = False) -> None:
    if target.strip().lower() in BROADCAST_TARGETS and not broadcast:
        raise ValueError("broadcast target requires --broadcast")


def route(text: str, explicit: str | None = None, dispatcher: str | None = None) -> dict:
    from . import nougenmsg
    if explicit:
        require_broadcast(explicit)
        decision = {"to": [explicit], "reason": "explicit", "via": "rule"}
        print("NouGen route: " + json.dumps(decision, sort_keys=True), file=sys.stderr)
        return decision
    fallback = dispatcher or os.environ.get("NOUGEN_DISPATCHER") or os.environ.get("NOUGEN_REPO_OWNER_LANE") or "claude"
    known = set(nougenmsg.resolve_target("all").resolvable)
    known.add(fallback)
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=2) as response:
            models = json.load(response)["models"]
        if not isinstance(models, list) or not all(isinstance(m, dict) for m in models):
            raise ValueError("invalid model discovery")
        preferred = os.environ.get("NOUGEN_ROUTER_MODEL")
        model = preferred or min(models, key=lambda m: m.get("size", float("inf")))["name"]
        payload = json.dumps({"model": model, "stream": False, "format": "json", "prompt":
            f"Choose only necessary recipients from {sorted(known)}. Return JSON {{\"to\": [\"lane\"], \"reason\": \"short reason\"}}. Message: {text}"}).encode()
        request = urllib.request.Request("http://127.0.0.1:11434/api/generate", payload, {"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=4) as response:
            choice = json.loads(json.load(response)["response"])
        names = choice["to"]
        if not isinstance(names, list) or not 1 <= len(names) <= 3 or any(n not in known or n in BROADCAST_TARGETS for n in names):
            raise ValueError("invalid recipients")
        decision = {"to": list(dict.fromkeys(names)), "reason": str(choice["reason"])[:160], "via": model}
    except (OSError, ValueError, KeyError, TypeError, TimeoutError):
        decision = {"to": [fallback], "reason": "deterministic fallback", "via": "rule"}
    print("NouGen route: " + json.dumps(decision, sort_keys=True), file=sys.stderr)
    return decision


def send(text: str, *, target: str | None = None, dispatcher: str | None = None, broadcast: bool = False):
    from .nougenmsg import NouGenMsgBus
    decision = {"to": ["all"], "reason": "explicit broadcast", "via": "rule"} if broadcast else route(text, target, dispatcher)
    if broadcast:
        print("NouGen route: " + json.dumps(decision, sort_keys=True), file=sys.stderr)
    for name in decision["to"]:
        require_broadcast(name, broadcast)
    return [NouGenMsgBus.send_resolved(name, text) for name in decision["to"]]


def done(task: str, status: str, pr: str = "", summary: str = "", to: str | None = None, relay: bool = False, broadcast: bool = False):
    body = json.dumps({"event": "lane.done", "task": task, "status": status, "pr": pr, "summary": summary}, sort_keys=True)
    result = send(body, target=to or os.environ.get("NOUGEN_DISPATCHER") or "claude", broadcast=broadcast)
    if relay:
        subprocess.run(
            [sys.executable, "-m", "nougen_shards.cli", "relay", "create",
             "--goal", f"Lane done: {task}", "--message", body],
            check=True,
        )
    return result


def _warn(text: str) -> None:
    try:
        sys.stderr.write(f"NouGen lane: {text}\n")
    except (OSError, ValueError):
        pass


def run(task: str, command: list[str], *, timeout: float | None = None, to: str | None = None, relay: bool = False):
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        raise ValueError("lane run requires a command")
    output = ""
    status = "fail"
    code = 1
    try:
        proc = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, errors="replace", timeout=timeout)
        output = proc.stdout or ""
        code = proc.returncode
        status = "ok" if code == 0 else "fail"
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or b""
        if isinstance(output, bytes):
            output = output.decode(errors="replace")
        code = 124
    except OSError as exc:
        output = str(exc)
        code = 127
    finally:
        urls = PR.findall(output)
        try:
            delivered = done(task, status, urls[-1] if urls else "",
                             "completed" if status == "ok" else "failed or timed out", to, relay)
            if not any(isinstance(item, dict) and item.get("delivered") for item in delivered or []):
                _warn("the completion message was not delivered.")
        except Exception as exc:  # The job's own exit status and output must survive a notify failure.
            _warn(f"completion message failed ({type(exc).__name__}).")
    try:
        print(output, end="")
    except BrokenPipeError:
        pass
    return code
