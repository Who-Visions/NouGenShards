"""Completion wakes and local, bounded NouGenMsg routing."""
from __future__ import annotations

import codecs
import io
import json
import locale
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

PR = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/\d+")
BROADCAST_TARGETS = frozenset({"all", "@all", "fleet", "@fleet"})
ERROR_HINT = re.compile(r"error|exception|traceback|fail|fatal|panic|denied|refused|not found", re.IGNORECASE)
ERROR_LIMIT = 300  # characters of the error line carried in the message
LINE_LIMIT = 1 << 20  # an unterminated line is flushed here, so memory stays bounded
DRAIN_SECONDS = 5.0  # a grandchild may keep the pipe open after the job ends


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


def done(task: str, status: str, pr: str = "", summary: str = "", to: str | None = None, relay: bool = False,
         broadcast: bool = False, details: dict | None = None):
    event = {"event": "lane.done", "task": task, "status": status, "pr": pr, "summary": summary}
    body = json.dumps({**(details or {}), **event}, sort_keys=True)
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


def log_dir() -> Path:
    """NOUGEN_LANE_LOG_DIR, else <owner home>/logs/lane."""
    configured = os.environ.get("NOUGEN_LANE_LOG_DIR", "").strip()
    if configured:
        return Path(configured).expanduser()
    from .core import owner_home
    return owner_home() / "logs" / "lane"


def _redact(text: str) -> str:
    from .credential_patterns import redact
    from .tool_activity import redact_secrets
    return redact_secrets(redact(text))


class _Capture:
    """Show job output as it arrives; keep a redacted log and only the facts the message needs."""

    def __init__(self, task: str):
        self.path = ""
        self.pr = ""
        self._file = None
        self._pending = ""
        self._error = ""
        self._last = ""
        self._in_key = False
        self._show = True
        self.fed_at = time.monotonic()
        self._lock = threading.Lock()
        try:
            directory = log_dir()
            directory.mkdir(parents=True, exist_ok=True)
            name = re.sub(r"[^A-Za-z0-9._-]+", "-", task).strip(".-")[:80] or "job"
            path = directory / f"{name}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{os.getpid()}.log"
            self._file = open(path, "a", encoding="utf-8", errors="replace")
            self.path = str(path)
        except OSError as exc:
            _warn(f"could not open a log file ({type(exc).__name__}).")

    def feed(self, text: str) -> None:
        with self._lock:
            self.fed_at = time.monotonic()
            if self._show:
                try:
                    print(text, end="", flush=True)
                except (OSError, ValueError):  # Closed or unencodable stdout: the log still gets it.
                    self._show = False
            *lines, self._pending = (self._pending + text).split("\n")
            for line in lines:
                self._line(line)
            if len(self._pending) > LINE_LIMIT:
                self._line(self._pending)
                self._pending = ""

    def _line(self, line: str) -> None:
        urls = PR.findall(line)
        if urls:
            self.pr = urls[-1]
        # A private key spans lines, so per-line patterns cannot see its body.
        if "PRIVATE KEY-----" in line:
            self._in_key = "-----BEGIN" in line and "-----END" not in line
            safe = "[REDACTED_PRIVATE_KEY]"
        elif self._in_key:
            return
        else:
            safe = _redact(line)
        if self._file:
            try:
                self._file.write(safe + "\n")
                self._file.flush()
            except (OSError, ValueError) as exc:
                _warn(f"log write failed ({type(exc).__name__}).")
                self._file = None
        if safe.strip():
            self._last = safe.strip()
            if ERROR_HINT.search(safe):
                self._error = safe.strip()

    def close(self) -> None:
        with self._lock:
            if self._pending:
                self._line(self._pending)
                self._pending = ""
            if self._file:
                self._file.close()
                self._file = None

    @property
    def error(self) -> str:
        return (self._error or self._last)[:ERROR_LIMIT]


def _pump(stream, capture: _Capture) -> None:
    decoder = io.IncrementalNewlineDecoder(
        codecs.getincrementaldecoder(locale.getpreferredencoding(False))(errors="replace"), translate=True)
    try:
        for chunk in iter(lambda: stream.read1(65536), b""):
            capture.feed(decoder.decode(chunk))
        capture.feed(decoder.decode(b"", final=True))
    except (OSError, ValueError) as exc:
        _warn(f"output capture stopped ({type(exc).__name__}).")


def run(task: str, command: list[str], *, timeout: float | None = None, to: str | None = None, relay: bool = False):
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        raise ValueError("lane run requires a command")
    capture = _Capture(task)
    status = "fail"
    code = 1
    timed_out = False
    try:
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
            reader = threading.Thread(target=_pump, args=(proc.stdout, capture), daemon=True)
            reader.start()
            try:
                code = proc.wait(timeout=timeout)
                status = "ok" if code == 0 else "fail"
            except subprocess.TimeoutExpired:
                timed_out = True
                code = 124
            finally:
                if proc.poll() is None:
                    proc.kill()
                capture.fed_at = time.monotonic()  # Start the idle window when the job ends.
                while reader.is_alive() and time.monotonic() - capture.fed_at < DRAIN_SECONDS:
                    reader.join(0.1)
                if reader.is_alive():
                    _warn("output is still open in a child process; the log may be incomplete.")
                    proc.stdout = None  # Closing under a blocked read would hang.
    except OSError as exc:
        capture.feed(f"{exc}\n")
        code = 127
    finally:
        capture.close()
        error = "" if status == "ok" else capture.error
        if status == "ok":
            summary = "completed (exit 0)"
        else:
            summary = f"timed out (exit {code})" if timed_out else f"failed (exit {code})"
            if error:
                summary += f": {error}"
        if capture.path:
            summary += f" [log: {capture.path}]"
        details = {"exit_code": code, "timed_out": timed_out, "error": error, "log": capture.path}
        try:
            delivered = done(task, status, capture.pr, summary, to, relay, details=details)
            if not any(isinstance(item, dict) and item.get("delivered") for item in delivered or []):
                _warn("the completion message was not delivered.")
        except Exception as exc:  # The job's own exit status and output must survive a notify failure.
            _warn(f"completion message failed ({type(exc).__name__}).")
    return code
