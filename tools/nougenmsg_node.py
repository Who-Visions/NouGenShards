#!/usr/bin/env python3
"""Portable NouGenMsg node receiver: put any machine on the fleet message bus.

The fleet's live message transport pairs a fast local IPC channel with an HTTP
ingest for cross-machine sends.  The IPC half is platform specific (Windows
named pipes), which leaves macOS and Linux nodes unable to receive at all.
This module is the portable half: HTTP only, standard library only, so a node
joins the bus without forking platform-specific code.

Wire contract (identical to the HTTP side of the Windows listener, so an
existing ``send --node <name>`` reaches this process unchanged)::

    POST /msg     {"text": ..., "sender": ..., "priority": ...}  -> queue + inbox file
                  Response: {"delivered": true, "node": ..., "file": ...}
                  plus an OPTIONAL "elevated" object. Senders MUST tolerate its
                  absence: a missing "elevated" means "not evaluated", never
                  "denied". It is an internal enrichment on nodes that run the
                  judgment gate, not part of the cross-node contract.
    GET  /status  {"status": "online", "node": ..., "pending_messages": N}
    GET  /health  {"ok": true}
    GET  /pop     drain and return the pending queue

Every message is written to the inbox directory as one JSON file, which is what
agent hooks drain into a session's context, and mirrored to a "last message"
state file for probes.

Configuration resolves from the environment first, then a documented fallback:

===========================  ===========================================
``NOUGEN_AGY_MSG_PORT``      listen port (default 8766)
``NOUGEN_AGY_MSG_BIND``      bind address (default 127.0.0.1; set
                             0.0.0.0 to accept cross-machine sends)
``NOUGEN_AGY_INBOX``         inbox directory (default ~/.nougen/agy_inbox)
``NOUGEN_MSG_STATE``         last-message file (default
                             ~/.nougen/state/agy_last_msg.json)
``NOUGEN_NODE_NAME``         node identity (default: short hostname)
===========================  ===========================================

Run it under whatever keeps a process alive on the platform: a launchd agent
with ``KeepAlive`` on macOS, a systemd user unit on Linux, or a scheduled task
on Windows.  A listener started from inside an agent turn dies with that turn,
so it needs a supervisor to be a real transport.
"""
from __future__ import annotations

import hashlib
import html
import json
import re
import os
import queue
import socket
import tempfile
import threading
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_NOUGEN_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_NOUGEN_SRC) not in sys.path:
    sys.path.insert(0, str(_NOUGEN_SRC))
from nougen_time import format_log_time

PENDING: "queue.Queue" = queue.Queue()

DEFAULT_PORT = 8766
DEFAULT_BIND = "127.0.0.1"  # opt into a LAN bind with NOUGEN_AGY_MSG_BIND
PREVIEW_CHARS = 400
SENDER_LABEL_CHARS = 64
# Inbox lanes this receiver accepts with no live session behind them. They are the
# default for NOUGEN_MSG_LOCAL_LANES (set it to change them); nodes, app lanes and
# groups are never listed here, they come from the live table at send time.
_LOCAL_AGENT_TARGETS = frozenset({
    "antigravity", "agy", "claude", "claude-code", "codex", "codex-cli",
    "kaedra", "solai", "yukiai", "nobody",
    "ollama", "openrouter", "agents",
})

# The bus addresses a model as '<lane>:<model>' ('@ollama:gemma4:e2b-qat'). The part before
# the colon is a lane on this node, not another node.
_LOCAL_MODEL_LANES = frozenset({"ollama", "openrouter"})


os.environ.setdefault("NOUGEN_MSG_LOCAL_LANES", ",".join(sorted(_LOCAL_AGENT_TARGETS)))


def _parse_foreign_target(target: str) -> "tuple[str, str] | None":
    """Fallback parse for a bare receiver without nougen_shards (see _plan_route).

    Return (dest_node, dest_agent) if target is non-local, or None if local."""
    raw = str(target or "").strip().lower()
    if not raw or raw == "all":
        # Bare "all" is the wire agent target sent by send_direct_http for node-only sends.
        return None
    if raw in ("@all", "@fleet", "fleet"):
        return ("fleet", "all")
    stripped = raw.lstrip("@")
    if ":" in stripped:
        node_part, agent_part = stripped.split(":", 1)
        node_part = node_part.strip()
        agent_part = agent_part.strip() or "all"
        if node_part in _LOCAL_MODEL_LANES:
            return None
        if node_part and node_part not in (NODE, "local", "self"):
            return (node_part, agent_part)
        return None
    if stripped in (NODE, "local", "self") or stripped in _LOCAL_AGENT_TARGETS:
        return None
    return (stripped, "all")


def _plan_route(target: str) -> "tuple[list, bool, dict | None]":
    """Resolve a target against the live table: (remote routes, deliver here too, refusal).

    A route is (dest_node, dest_agent); the fleet group is the single route
    ("fleet", "all", [peer, ...]). Every name comes from nougen_shards' resolver, which
    only picks among registry peers, live lanes and groups; an unknown or unreachable
    target is a refusal listing what resolves right now, never a broadcast. A bare
    receiver without the package keeps the old local-only parse.
    """
    raw = str(target or "").strip().lower()
    if not raw or raw == "all":
        # Bare "all" is the wire agent target send_direct_http uses for node-only sends.
        return [], True, None
    try:
        from nougen_shards import nougenmsg as _bus_mod  # noqa: E402
        res = _bus_mod.resolve_target(target)
        here = {NODE, _bus_mod._self_node_name()}
    except Exception:
        legacy = _parse_foreign_target(target)
        return ([legacy] if legacy else []), legacy is None, None
    if not res.ok:
        return [], False, {
            "delivered": False, "routed": False, "status": "not_resolvable",
            "reason": res.reason, "error": res.error, "node": NODE,
            "target": str(target)[:80], "resolvable": res.resolvable,
        }
    remote = [d for d in res.deliveries if d.node not in here]
    local = len(remote) < len(res.deliveries)
    if res.kind == "group" and res.target in ("all", "fleet"):
        return [("fleet", "all", sorted({d.node for d in remote}))], False, None
    routes, seen = [], set()
    for d in remote:
        route = (d.node, d.lane or "all")
        if route not in seen:
            seen.add(route)
            routes.append(route)
    return routes, local, None


def _note_sender_presence(msg: dict) -> None:
    """Record which node a sending lane lives on, so '@<lane>' resolves at send time.

    Only for authenticated traffic, only from the envelope's machine and lane (or a
    'node/lane' sender label), and the store refuses any node outside the registry.
    """
    if not AUTH_TOKEN:
        return
    try:
        from nougen_shards.nougenmsg import note_lane_seen  # noqa: E402
        env = msg.get("origin_envelope") if isinstance(msg.get("origin_envelope"), dict) else {}
        machine, lane = env.get("machine"), env.get("lane")
        if not (machine and lane):
            machine, sep, lane = str(msg.get("sender") or "").partition("/")
            if not sep:
                return
        from nougen_shards.nougenmsg import _registry_node_names  # noqa: E402
        if str(machine).strip().lower() in _registry_node_names():
            note_lane_seen(str(lane), str(machine))
        else:
            # A connector lane ('chatgpt-app/g-x', 'meta-app') is not a node: it talks to
            # this node and reads its inbox here, so it is present on THIS node.
            note_lane_seen(str(machine), NODE)
    except Exception:
        pass


def _dispatch_routes(msg: dict, routes: list) -> "tuple[int, dict]":
    """Forward to every resolved route once; one route answers exactly as before."""
    if len(routes) == 1:
        return _dispatch_foreign_target(msg, routes[0])
    results, failed, payload = {}, [], {}
    for route in routes:
        status, payload = _dispatch_foreign_target(msg, route)
        results[route[0]] = payload.get("results", payload.get("error"))
        if status >= 400:
            failed.append({"node": route[0], "status": status, "error": payload.get("error")})
    if len(failed) == len(routes):
        return 502, {"delivered": False, "routed": False, "status": "route_failed",
                     "error": "no resolved node accepted the message", "node": NODE,
                     "target": msg["target"], "message_id": msg["message_id"],
                     "results": results, "failed": failed}
    return 200, _receipt({"delivered": True, "routed": True, "duplicate": False,
                          "method": "fleet_bus", "node": NODE, "target": msg["target"],
                          "message_id": msg["message_id"], "build": build_id(),
                          "results": results, "failed": failed})


_VERIFY_KEYS = ("delivery_verified", "pipe_delivered")


def _lane_reports(results: object) -> list:
    """The per-lane report dicts.

    Results nest as ``{node: {lane: report}}`` (or lists of those). Descend through
    containers until a dict that is itself a lane report, then stop: nothing inside
    a lane report is read as another verdict, so an unrelated nested object that
    carries a ``delivered`` or ``pipe_delivered`` key never counts.
    """
    out: list = []
    if isinstance(results, list):
        for v in results:
            out.extend(_lane_reports(v))
    elif isinstance(results, dict):
        if _lane_state(results) is not None:
            out.append(results)
        else:
            for v in results.values():
                if isinstance(v, (dict, list)):
                    out.extend(_lane_reports(v))
    return out


def _lane_state(lane: dict) -> "str | None":
    """'verified', 'queued', 'unverified', or None when the dict is not a lane report."""
    reported = False
    for key in _VERIFY_KEYS:
        if key in lane:
            reported = True
            if lane.get(key) is True:
                return "verified"
    if isinstance(lane.get("delivered"), list):
        reported = True
        if lane["delivered"]:
            return "verified"
    if "queue_accepted" in lane:
        # Accepted into a queue is not a receiver confirmation.
        return "queued" if lane.get("queue_accepted") is True else "unverified"
    return "unverified" if reported else None


def _lanes_verified(results: object) -> "bool | None":
    """Did any receiving lane confirm delivery?

    True when at least one lane reports a verified hand-off, False when lanes
    reported and none verified, None when the result carries no lane reports
    (for example a background fan-out that has not answered yet).
    """
    states = [s for s in map(_lane_state, _lane_reports(results)) if s]
    if not states:
        return None
    return "verified" in states


def _receipt(body: dict) -> dict:
    """Make the top-level flag honest: routed is not delivered.

    ``delivered`` stays True only when some lane verified the hand-off or no lane
    reported at all. When lanes reported and none verified, ``delivered`` becomes
    False and ``status`` says why: ``queued`` when at least one lane accepted it
    into a queue, else ``unverified``. Either way the message was routed.
    """
    states = [s for s in map(_lane_state, _lane_reports(body.get("results"))) if s]
    verified = None if not states else ("verified" in states)
    body["delivery_verified"] = verified
    if verified is False:
        body["delivered"] = False
        body["status"] = "queued" if "queued" in states else "unverified"
    elif verified is None:
        body.setdefault("status", "queued")
    return body


def _get_fleet_bus():
    """Return NouGenMsgBus when nougen_shards is importable, else None."""
    try:
        from nougen_shards.nougenmsg import NouGenMsgBus  # noqa: E402
        return NouGenMsgBus
    except Exception:
        return None


def _dispatch_foreign_target(msg: dict, dest: tuple) -> "tuple[int, dict]":
    """Forward a non-local target via NouGenMsgBus, or refuse with 422 if unavailable."""
    dest_node, dest_agent = dest[0], dest[1]
    bus = None if dest_agent.split(":", 1)[0].strip() in _LOCAL_MODEL_LANES else _get_fleet_bus()
    if bus is None:
        return 422, {
            "delivered": False,
            "routed": False,
            "status": "not_routed",
            "error": (
                "local-only receiver on node '{}' cannot route target '{}' "
                "(NouGenMsgBus unavailable); use nougenmsg_send"
            ).format(NODE, msg["target"]),
            "node": NODE,
            "target": msg["target"],
        }
    # Everything this receiver handles arrived from another box or connector,
    # so it is forwarded: the bus keeps the sender's claim (marked unverified)
    # and never labels it with this node's own name.
    raw_env = msg.get("origin_envelope")
    origin = dict(raw_env) if isinstance(raw_env, dict) else {}
    origin.setdefault("original_sender", msg.get("sender", "unknown"))
    if dest_node == "fleet":
        # The peers come from the live table when the resolver supplied them.
        peers = {"nodes": list(dest[2])} if len(dest) > 2 else {}
        res = bus.emit_fleet(text=msg["text"], target=dest_agent, origin=origin, background=True,
                             forwarded=True, **peers)
        return 200, _receipt({
            "delivered": True,
            "routed": True,
            "duplicate": False,
            "method": "fleet_bus",
            "node": NODE,
            "target": msg["target"],
            "message_id": msg["message_id"],
            "build": build_id(),
            "results": res,
        })
    res = bus.emit_node(node=dest_node, target=dest_agent, text=msg["text"], origin=origin,
                        forwarded=True)
    node_res = res.get(dest_node) if isinstance(res, dict) else res
    if not res or (isinstance(node_res, str) and node_res.startswith("Error")):
        return 502, {
            "delivered": False,
            "routed": False,
            "status": "route_failed",
            "error": node_res or "empty dispatch result",
            "node": NODE,
            "target": msg["target"],
            "message_id": msg["message_id"],
            "results": res,
        }
    return 200, _receipt({
        "delivered": True,
        "routed": True,
        "duplicate": False,
        "method": "fleet_bus",
        "node": NODE,
        "target": msg["target"],
        "message_id": msg["message_id"],
        "build": build_id(),
        "results": res,
    })


def _stamp_peer(addr: str) -> None:
    """Tell the bus which TCP peer this request came from (server-side fact).

    Lets a forwarded message with no sender machine be labelled with the
    fleet node that owns the peer's LAN address instead of "unknown". Loopback
    (the tunnel) and unlisted addresses stay "unknown". See nougenmsg.node_for_peer.
    """
    try:
        from nougen_shards import nougenmsg as _bus
        _bus.PEER.addr = str(addr or "")
    except Exception:  # pylint: disable=broad-except
        pass


def _env_path(key: str, *default_parts: str) -> Path:
    """Path from ``key`` if set, else ``~`` joined with ``default_parts``."""
    raw = os.environ.get(key, "").strip()
    return Path(raw) if raw else Path.home().joinpath(*default_parts)


def node_name() -> str:
    """This node's fleet identity: env first, else the short hostname."""
    raw = os.environ.get("NOUGEN_NODE_NAME", "").strip()
    if raw:
        return raw.lower()
    return (socket.gethostname() or "unknown").split(".")[0].lower()


INBOX = _env_path("NOUGEN_AGY_INBOX", ".nougen", "agy_inbox")
STATE = _env_path("NOUGEN_MSG_STATE", ".nougen", "state", "agy_last_msg.json")
NODE = node_name()

# Opt-in auth: unset means open, exactly as before (an unupgraded sender keeps
# working). Set means every POST /msg must present it, since a message that
# passes auth may be eligible for elevated delivery (see the drain hooks),
# not just an inbox write. The receiver only ever sees this via env — never
# read from a plist, never logged, never echoed back in a response.
AUTH_TOKEN = os.environ.get("NOUGEN_AGY_MSG_TOKEN", "").strip()

# AUTH_LATCH says "a token WAS deployed on this node", which is a different
# fact from "a token resolved just now". Without the distinction, a vault miss
# is indistinguishable from a fresh un-provisioned node, and the fail-open rule
# below silently downgrades a hardened receiver to accept-all.
#
# That is not hypothetical. Observed 2026-09-03 on a live LAN-reachable node:
# one key stopped resolving, the launch wrapper exported an empty string, and a
# routine reload flipped the receiver from auth=required to auth=open for ~37
# minutes. Unauthenticated POSTs were accepted. Nothing announced it, because
# from the code's point of view a node with no token has simply never been set
# up. Fail-open belongs in a rollout, never in a gate that was already closed.
#
# Fail-SAFE parsing: any value other than an explicit off-word latches, so a
# typo closes the door rather than opening it.
_AUTH_LATCH_RAW = os.environ.get("NOUGEN_AGY_MSG_AUTH", "").strip()
AUTH_LATCH = _AUTH_LATCH_RAW.lower() not in ("", "0", "off", "false", "optional")

# Elevated delivery: writes directly into a live Claude Code session's
# messaging socket, framed identically to a real cross-session message. Only
# reachable for senders that already passed AUTH_TOKEN above (network gate),
# and only after Kaedra approves the content (judgment gate) — see
# _agy_live_delivery.py, shared with relay_watch_node.py so both transports
# feed the same audited decision instead of two copies that could drift.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _agy_live_delivery import gate_and_deliver, registry_parity_ok  # noqa: E402


def build_id() -> str:
    """sha256[:12] of THE FILE THIS PROCESS ACTUALLY LOADED.

    Deliberately hashes ``__file__`` rather than asking git what a nearby
    checkout says. A checkout describes a directory; a process can be running
    bytes from a path nobody is checking, and on 2026-09-03 that gap was real:
    a node pulled canonical, the files on disk matched byte-for-byte, and the
    still-running process kept serving pre-pull code. Every disk-based check
    reported MATCH for the whole window while the node was vulnerable.

    Hashing the loaded file makes the claim come from the thing being claimed
    about — the same reason the auth mode string reports the latch AS READ BY
    THIS CODE rather than as configured. A comparison against a running
    build id cannot be fooled by a reload that never happened.

    Never raises: an unreadable ``__file__`` (frozen, zipimport, exec'd from
    memory) yields "unknown", which a checker must treat as "cannot
    determine" rather than as a match.
    """
    try:
        return hashlib.sha256(Path(__file__).resolve().read_bytes()).hexdigest()[:12]
    except Exception:  # noqa: BLE001 - identifying yourself must never break startup
        return "unknown"


def _auth_mode() -> str:
    """The startup line's auth field, which must be able to say LATCHED-NO-TOKEN.

    A node whose config claims protection it does not have is worse than one
    that knows it is open, because the wrong belief stops anyone looking. That
    happened on this fleet: a latch was set in a service definition while the
    running code had no reference to it, and the node was reported as fail-closed
    for an hour while it was fail-open. Printing the latch AS READ BY THIS CODE
    makes a config-only change unable to masquerade as protection: if the value
    does not appear here, this build is not reading it.

    "refusing-mutations" is deliberately narrower than "refusing-all". /health
    and /status stay open so liveness probes work. Every surface that WRITES or
    DESTROYS is gated, including GET /pop, which drains the queue. The string
    has to match what the code actually refuses: claiming more than the
    mechanism delivers is the failure this change exists to prevent.
    """
    if AUTH_TOKEN:
        return "required(latch={})".format("on" if AUTH_LATCH else "off")
    if AUTH_LATCH:
        return "LATCHED-NO-TOKEN:refusing-mutations"
    return "open(unlatched)"


def safe_sender(raw: object) -> str:
    """A filename-safe sender label built from an allowlist, never a blocklist.

    The sender arrives over the network and is used to name a file, so this
    keeps only characters known to be inert in a path segment and drops
    everything else, rather than trying to enumerate the dangerous ones.
    An empty or fully-stripped value falls back to ``unknown``.
    """
    kept = [c for c in str(raw or "") if c.isalnum() or c in "._-"]
    label = "".join(kept).strip("._-")[:SENDER_LABEL_CHARS]
    return label or "unknown"


def inbox_path(filename: str) -> Path:
    """Resolve ``filename`` inside the inbox, refusing anything that escapes it.

    ``safe_sender`` already strips the characters that make an escape possible.
    This is the second, independent barrier: reduce the name to its last
    component, resolve it against the inbox, and refuse anything that does not
    land under the inbox root, so a future edit to the sanitizer cannot quietly
    reintroduce a traversal.
    """
    root = os.path.realpath(str(INBOX))
    candidate = os.path.realpath(os.path.join(root, os.path.basename(filename)))
    if not candidate.startswith(root + os.sep):
        raise ValueError("refusing to write outside the inbox: {!r}".format(filename))
    return Path(candidate)


try:  # discovery, not configuration: absent adapters mean waking is impossible here
    from wake import enabled as _wake_enabled, status as _wake_status, wake as _wake_dispatch
except Exception:  # pylint: disable=broad-except
    _wake_enabled = lambda: False               # noqa: E731
    _wake_status = lambda: {"available": [], "unavailable": {"wake": "package not importable"}}
    _wake_dispatch = None


def _maybe_wake(msg: dict, verdict: dict) -> dict:
    """Wake an idle agent, but only for a message the gates already approved.

    Three refusals, each reported rather than silent:
    * no adapter imports here -> "unavailable", so a node that cannot be woken
      says so instead of appearing to accept and doing nothing;
    * the gate did not approve -> "not approved", so waking can never be a way
      around a judgment that delivery had to satisfy;
    * no explicit target -> "no target", so waking is opt-in per message even
      after approval, and an ordinary status ping never starts an agent.
    """
    if not _wake_enabled() or _wake_dispatch is None:
        return {"attempted": False, "wake": "unavailable", **_wake_status()}
    approved = bool(verdict.get("kaedra_approved")) or \
        verdict.get("origin") == "user_verified"
    if not approved:
        return {"attempted": False, "wake": "not approved",
                "reason_code": verdict.get("reason_code")}
    if verdict.get("triage") == "drop":
        # Triage judged it status-only: it is not pushed live, so it must not start an agent either.
        return {"attempted": False, "wake": "triaged out"}
    target = str(msg.get("wake_target") or "").strip()
    if not target:
        return {"attempted": False, "wake": "no target"}
    return _wake_dispatch(target, str(msg.get("text", "")), msg)


MESSAGE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")


DEDUP_TTL_S = float(os.environ.get("NOUGEN_AGY_MSG_DEDUP_TTL_S", "21600") or 21600)
SEEN_DIRNAME = ".seen"
INFLIGHT_GRACE_S = float(os.environ.get("NOUGEN_AGY_MSG_INFLIGHT_GRACE_S", "5") or 5)


def derive_message_key(msg: dict) -> str:
    """A key taken from the event itself, so a retry of the same event has the same key.

    Sender, target, thread and text identify the event. A fresh random key per
    attempt is what lets a retry look like a new message, so none is generated.
    The hex digest satisfies MESSAGE_ID_RE, so it is also the message id.
    """
    basis = json.dumps([str(msg.get("sender") or ""), str(msg.get("target") or ""),
                        str(msg.get("in_reply_to") or ""), str(msg.get("type") or ""),
                        str(msg.get("text") or "")],
                       ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]


def assign_message_id(msg: dict) -> str:
    """Give every message the id cc-msg senders already get back.

    A sender-supplied id is kept when it is filename-safe (it rides in the
    inbox file name). Otherwise the id is derived from the event, never random
    and never trusted into a path.
    """
    mid = str(msg.get("message_id") or "")
    if not MESSAGE_ID_RE.match(mid):
        mid = derive_message_key(msg)
    msg["message_id"] = mid
    return mid


def seen_marker(key: str) -> Path:
    """Resolve the dedupe marker for ``key`` inside the seen dir, refusing any escape.

    Same barrier as ``inbox_path``: the name is reduced to its last component,
    resolved against the seen root, and refused unless it lands under that root.
    """
    root = os.path.realpath(os.path.join(str(INBOX), SEEN_DIRNAME))
    candidate = os.path.realpath(os.path.join(root, os.path.basename("{}.json".format(key))))
    if not candidate.startswith(root + os.sep):
        raise ValueError("refusing a dedupe marker outside the seen dir: {!r}".format(key))
    return Path(candidate)


def _atomic_write(path: Path, text: str) -> None:
    """Write to a unique temp file beside the target, then rename over it.

    The temp name is unique per call (two handlers writing the shared STATE file
    must not share one), and a crash leaves no partial target. On Windows a
    rename onto a file another handler is replacing can briefly fail, so it is
    retried a few times.
    """
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        for attempt in range(8):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(0.02 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def claim_message(msg: dict) -> "tuple[bool, dict]":
    """Set-if-absent on the message key: (True, {}) for the first copy, (False, seen) for a repeat.

    The marker is created with O_EXCL, so two concurrent copies cannot both win.
    A marker only counts as a completed delivery once it names the inbox file
    (``note_delivery``). A marker still without a file is an unfinished claim:
    a copy that finds one waits up to INFLIGHT_GRACE_S for the claimant to
    finish, and if it never does the claim is taken over and the message is
    delivered, so a crash between claim and write cannot swallow a retry.
    A marker older than DEDUP_TTL_S is replaced, so an identical message sent
    much later is delivered again. A sender who really wants a repeat sets
    ``allow_duplicate``. If the claim cannot be settled after a few rounds the
    message is delivered: losing a message is worse than a duplicate.
    """
    if msg.get("allow_duplicate") is True:
        return True, {}
    (INBOX / SEEN_DIRNAME).mkdir(parents=True, exist_ok=True)
    marker = seen_marker(msg["message_id"])
    for _ in range(4):
        try:
            fd = os.open(str(marker), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.time() - marker.stat().st_mtime >= DEDUP_TTL_S:
                    marker.unlink()
                    continue
                seen = _read_marker(marker)
                deadline = time.time() + INFLIGHT_GRACE_S
                while seen is not None and not _is_completed_marker(seen) and time.time() < deadline:
                    time.sleep(0.05)
                    seen = _read_marker(marker)
                if seen is not None and _is_completed_marker(seen):
                    return False, seen  # a completed delivery
                if seen is not None:
                    marker.unlink()  # unfinished past the grace: take the claim over
            except FileNotFoundError:
                pass  # released or taken over under us: claim again
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"message_id": msg["message_id"], "file": None}))
        return True, {}
    return True, {}


def _read_marker(marker: Path) -> "dict | None":
    """The marker's content, {} while it is still empty, None once it is gone."""
    try:
        return json.loads(marker.read_text(encoding="utf-8") or "{}")
    except FileNotFoundError:
        return None
    except ValueError:
        return {}


def _is_completed_marker(seen: dict) -> bool:
    """Return True when a dedup marker represents a finished local or routed delivery."""
    return bool(seen.get("file") or seen.get("routed"))


def release_claim(msg: dict) -> None:
    """Drop an unfinished claim after a failed delivery so the sender's retry is delivered."""
    marker = seen_marker(msg["message_id"])
    seen = _read_marker(marker)
    if seen is not None and not _is_completed_marker(seen):
        try:
            marker.unlink()
        except FileNotFoundError:
            pass


def note_delivery(msg: dict, path: Path) -> None:
    """Record which inbox file carries this key, so a repeat can point at it."""
    marker = seen_marker(msg["message_id"])
    if marker.exists():
        _atomic_write(marker, json.dumps({"message_id": msg["message_id"], "file": path.name,
                                          "received_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}))


def note_routed_delivery(msg: dict, target: str) -> None:
    """Record a completed cross-node/fleet forward so retries do not re-forward."""
    marker = seen_marker(msg["message_id"])
    if marker.exists():
        _atomic_write(marker, json.dumps({"message_id": msg["message_id"], "file": None,
                                          "routed": True, "target": target,
                                          "received_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}))


def receipt_state(message_id: str) -> dict:
    """Where a message is now: the read receipt, observed not self-reported.

    Consumers read inbox FILES (the /pop drain is auth-latched) and mark them
    processed by moving them to archive/ or renaming to *.processed. So
    'unread' = still in the inbox as .json, 'read' = archived or processed,
    'unknown' = no file carries this id on this node.
    """
    if not MESSAGE_ID_RE.match(message_id or ""):
        return {"message_id": message_id, "state": "unknown", "reason": "malformed id"}
    pattern = "msg_*_{}_*.json".format(message_id)
    for path in INBOX.glob(pattern):
        return {"message_id": message_id, "state": "unread", "file": path.name}
    for path in list(INBOX.glob(pattern + ".processed")) + list(
            (INBOX / "archive").glob(pattern + "*")):
        return {"message_id": message_id, "state": "read", "file": path.name}
    return {"message_id": message_id, "state": "unknown"}


def record(msg: dict) -> Path:
    """Persist one message to the inbox and the last-message state file."""
    INBOX.mkdir(parents=True, exist_ok=True)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    assign_message_id(msg)
    # id BEFORE the sender: consumers match on the sender suffix
    # (agy_inbox_reap globs msg_*relay-watch.json), so that must stay last.
    filename = "msg_{}_{}_{}.json".format(int(time.time() * 1000), msg["message_id"],
                                          safe_sender(msg.get("sender")))
    path = inbox_path(filename)
    _atomic_write(path, json.dumps(msg, indent=2))
    _atomic_write(STATE, json.dumps(msg, indent=2))
    PENDING.put(msg)
    stamp = format_log_time(time.time())
    print("\n[LIVE INCOMING MSG] ({}) from [{}]:\n   {}\n".format(
        stamp, msg.get("sender"), str(msg.get("text", ""))[:PREVIEW_CHARS]), flush=True)
    return path


MAX_INFLIGHT = int(os.environ.get("NOUGEN_AGY_MSG_MAX_INFLIGHT", "16") or 16)


# Elevated delivery runs after the reply, on one worker thread. Its Kaedra gate is a
# local model call, and on a CPU-only node (phoebus: kaedracode:e2b at ~8 tok/s) one
# verdict outlasts a sender's 10 s peer timeout. Waiting for it before answering made
# every authenticated send look failed although the inbox file was already written.
# The outcome is kept for the authenticated receipt (GET /msg/<id>) instead.
ELEVATED_QUEUE_MAX = int(os.environ.get("NOUGEN_AGY_MSG_ELEVATED_QUEUE", "64") or 64)
ELEVATED_KEEP = 256  # outcomes remembered for receipts, oldest dropped first
_ELEVATED: "queue.Queue" = queue.Queue(maxsize=max(1, ELEVATED_QUEUE_MAX))
_ELEVATED_RESULTS: "dict" = {}
_ELEVATED_LOCK = threading.Lock()
_elevated_worker_started = False


def _note_elevated(message_id: str, outcome: dict) -> None:
    with _ELEVATED_LOCK:
        _ELEVATED_RESULTS.pop(message_id, None)
        _ELEVATED_RESULTS[message_id] = outcome
        while len(_ELEVATED_RESULTS) > ELEVATED_KEEP:
            _ELEVATED_RESULTS.pop(next(iter(_ELEVATED_RESULTS)))


def elevated_state(message_id: str) -> "dict | None":
    with _ELEVATED_LOCK:
        outcome = _ELEVATED_RESULTS.get(message_id)
        return dict(outcome) if outcome is not None else None


def _delivery_label(msg: dict) -> str:
    """The banner label for a delivered message, via display_sender.

    Resolves from the sender's origin envelope (machine, lane, session, machine
    id) so a session reads who actually wrote it, not a bare sender string a
    bridge typed. Falls back to the raw sender only if the import fails.
    """
    raw_env = msg.get("origin_envelope")
    origin = dict(raw_env) if isinstance(raw_env, dict) else {}
    origin.setdefault("original_sender", msg.get("sender", "unknown"))
    try:
        from nougen_shards.nougenmsg import display_sender  # noqa: E402
        return display_sender(origin)
    except Exception:
        return str(msg.get("sender", "unknown"))


def _run_elevated(msg: dict) -> None:
    try:
        verdict = gate_and_deliver(
            str(msg.get("text", "")), str(msg.get("sender", "unknown")),
            message_id=msg.get("message_id"),  # honored if the sender provides one
            origin=str(msg.get("origin", "peer")),
            origin_proof=msg.get("origin_proof"),
            label=_delivery_label(msg),  # banner only; authorization reads the raw sender
            triage=True)  # peer status that asks nothing is not pushed live; the inbox file keeps it
        # Waking STARTS an agent where delivery only reaches one that is
        # already live, so it runs strictly after the same gates and only
        # on their approval. Never reachable for an unapproved message,
        # and never switched on by anything in the message itself: see
        # tools/wake for why availability is discovered, not configured.
        verdict["wake"] = _maybe_wake(msg, verdict)
        outcome = {"state": "done", **verdict}
    except Exception as exc:  # a failed gate must not kill the worker
        outcome = {"state": "error", "attempted": True, "error": "{}: {}".format(type(exc).__name__, exc)}
    _note_elevated(msg["message_id"], outcome)


def _elevated_worker() -> None:
    while True:
        msg = _ELEVATED.get()
        try:
            _run_elevated(msg)
        finally:
            _ELEVATED.task_done()


def queue_elevated(msg: dict) -> dict:
    """Hand a recorded message to the elevated worker; returns what the sender is told."""
    global _elevated_worker_started
    with _ELEVATED_LOCK:
        if not _elevated_worker_started:
            threading.Thread(target=_elevated_worker, name="elevated-delivery", daemon=True).start()
            _elevated_worker_started = True
    outcome = {"state": "pending", "attempted": True}
    _note_elevated(msg["message_id"], outcome)
    try:
        _ELEVATED.put_nowait(dict(msg))
    except queue.Full:
        outcome = {"state": "skipped", "attempted": False,
                   "reason": "elevated queue full; the inbox file was written"}
        _note_elevated(msg["message_id"], outcome)
        return outcome
    return outcome


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with a cap on concurrent handlers.

    A burst of POST /msg used to spawn one thread per connection without limit,
    which can pin the node. Past the cap the server answers 503 at once and
    closes the socket, so the sender retries instead of queuing forever.
    """
    daemon_threads = True

    def __init__(self, *args, max_inflight: int = MAX_INFLIGHT, **kwargs):
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(max(1, int(max_inflight)))

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            # Reject off the accept loop: a silent client must not stall it.
            threading.Thread(target=self._reject_overload, args=(request,), daemon=True).start()
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def _reject_overload(self, request):
        try:
            # Drain the request first: closing with unread bytes resets the
            # socket before the client can read the 503.
            request.settimeout(1)
            request.recv(65536)
            request.sendall(b"HTTP/1.1 503 Service Unavailable\r\n"
                            b"Content-Length: 0\r\nConnection: close\r\n\r\n")
        except OSError:
            pass
        finally:
            self.shutdown_request(request)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


# A person or agent who opens the node's address in a browser gets usage, not a JSON
# blob or a 404. No secrets and no traffic data: only how to send and where the token lives.
def wants_html(accept):
    """True when the Accept header prefers HTML over JSON for the help page.

    Media types are case-insensitive and a q=0 range is an explicit refusal, so this
    parses the ranges instead of looking for a substring. text/html (or text/*) must
    carry a weight above zero and at least that of application/json; */* alone or
    a missing header keeps the JSON status that probes and scripts expect.
    """
    if not isinstance(accept, str):
        return False
    weights = {}
    for part in accept.split(","):
        bits = [b.strip() for b in part.split(";")]
        media = bits[0].lower()
        if not media:
            continue
        q = 1.0
        for b in bits[1:]:
            k, _, v = b.partition("=")
            if k.strip().lower() == "q":
                try:
                    q = max(0.0, min(1.0, float(v)))
                except ValueError:
                    q = 0.0
        weights[media] = max(q, weights.get(media, 0.0))
    html_q = weights.get("text/html", weights.get("text/*", 0.0))
    json_q = weights.get("application/json", weights.get("application/*", 0.0))
    return html_q > 0 and html_q >= json_q


# The page's curl examples carry $NOUGEN_AGY_MSG_TOKEN, so the origin they point at must
# be one we serve: never echo a visitor-supplied Host such as localhost.attacker.example.
_HELP_PUBLIC_HOSTS = frozenset({"msgs.nougenai.com", "phoebus.nougenai.com"})
_HELP_LOOPBACK = re.compile(r"^(127\.0\.0\.1|localhost|\[::1\])(:[0-9]{1,5})?$")


def _help_origin(host):
    """(scheme, host) for the page's examples: a known public host over https, an exact
    loopback address over http, otherwise the canonical front door."""
    if isinstance(host, str):
        h = host.strip().lower()
        if h in _HELP_PUBLIC_HOSTS:
            return "https", h
        if _HELP_LOOPBACK.match(h):
            return "http", h
    return "https", "msgs.nougenai.com"


def help_page(host, pending):
    """The usage page, written for the address the visitor actually opened, when that
    address is one of ours; anything else gets the canonical front door."""
    scheme, host = _help_origin(host)
    base = "{}://{}".format(scheme, host)
    page = _help_template() or HELP_PAGE.replace("https://msgs.nougenai.com", "{{BASE}}")
    return (page.replace("{{BASE}}", base)
            .replace("{{NODE}}", html.escape(str(NODE)))
            .replace("{{PENDING}}", str(int(pending))))


# The designed page (NouGenDesign nougen-core, Stitch reference, built by Antigravity) lives
# next to this file. Read per request so a design change needs no restart; the inline page
# below is the fallback when the file is missing or unreadable.
_HELP_FILE = Path(__file__).with_name("nougenmsg_help.html")


def _help_template():
    try:
        return _HELP_FILE.read_text(encoding="utf-8")
    except OSError:
        return None


HELP_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>NouGenMsg</title>
<style>body{background:#0d1117;color:#e6edf3;font:16px/1.55 system-ui,sans-serif;margin:0;
display:flex;justify-content:center}main{max-width:40rem;padding:2rem 1rem}
code,pre{background:#161b22;border:1px solid #30363d;border-radius:6px}
code{padding:.1rem .3rem}pre{padding:.8rem;overflow-x:auto}p,li{color:#c9d1d9}</style></head>
<body><main><h1>NouGenMsg</h1>
<p>The NouGen message bus on node {{NODE}}. Send a message to its sessions, then read the delivery receipt.</p>
<p><span style="color:#3fb950">&#9679;</span> Online: node <code>{{NODE}}</code>, {{PENDING}} message(s) waiting for pickup.</p>
<h2>Send</h2>
<pre>curl -X POST https://msgs.nougenai.com/msg \\
  -H "X-NGS-Token: $NOUGEN_AGY_MSG_TOKEN" \\
  -H "content-type: application/json" \\
  -d '{"text":"hello","sender":"&lt;node&gt;/&lt;lane&gt;","target":"{{NODE}}"}'</pre>
<p>The reply carries a <code>message_id</code>.</p>
<h2>Receipt</h2>
<pre>curl https://msgs.nougenai.com/msg/&lt;message_id&gt; -H "X-NGS-Token: $NOUGEN_AGY_MSG_TOKEN"</pre>
<h2>Notes</h2><ul>
<li>The token is the Keymaker key <code>NOUGEN_AGY_MSG_TOKEN</code>. Never paste it into a chat, a leg or a shard.</li>
<li>This address delivers on node <code>{{NODE}}</code> only. For another node or <code>@all</code>, use the NouGen connector&#39;s <code>nougenmsg_send</code> tool.</li>
<li>Inside a Claude app, the NouGen connector's <code>nougenmsg_send</code> tool does the same without a token.</li>
<li><code>/health</code> reports liveness.</li></ul></main></body></html>"""


_WIRE = None
_WIRE_LOCK = threading.Lock()


def wire_service():
    """The node's wire v2 hub, built on first use (None if it cannot load).

    One SQLite inbox per node, beside the legacy inbox unless NOUGEN_WIRE_DB
    says otherwise. Every /wire route needs the fleet X-NGS-Token or a scoped
    guest token (nougen_shards.wire.access).
    """
    global _WIRE  # pylint: disable=global-statement
    with _WIRE_LOCK:
        if _WIRE is None:
            try:
                from nougen_shards.wire.service import WireService
                db = os.environ.get("NOUGEN_WIRE_DB", "").strip() or str(INBOX.parent / "wire.db")
                _WIRE = WireService.from_env(NODE, db)
            except Exception as exc:  # pylint: disable=broad-except
                print("[nougenmsg_node] wire unavailable: {}: {}".format(type(exc).__name__, exc), flush=True)
                return None
        return _WIRE


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        print("[http] {} {}".format(self.address_string(), fmt % args), flush=True)

    def _send(self, payload: dict, code: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, page: str, code: int = 200) -> None:
        body = page.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _route(self) -> str:
        return self.path.split("?", 1)[0].rstrip("/") or "/"

    def _discard_body(self) -> None:
        """Consume an unread request body before answering an early rejection.

        Cloudflare's tunnel reuses origin connections. A 401/404 sent without
        reading the body leaves it in the socket, and the NEXT request on that
        connection is parsed as `<old body>POST /msg ...` -> 501, so one
        unauthenticated POST could break the following authenticated delivery.
        Bodies over 1 MiB are not read; the connection is closed instead.
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > 1 << 20:
            self.close_connection = True
        elif length > 0:
            self.rfile.read(length)

    def _wire(self, method: str) -> bool:
        """Serve /wire/* (wire v2). True when the request was answered here."""
        if not self._route().startswith("/wire"):
            return False
        svc = wire_service()
        if svc is None:
            self._discard_body()
            self._send({"error": "wire v2 unavailable on this node"}, 503)
            return True
        if AUTH_LATCH and not AUTH_TOKEN:
            self._discard_body()
            self._send({"error": "unauthorized", "reason": "auth latched required but no token resolved"}, 401)
            return True
        caller, why = svc.authenticate(self.headers.get("X-NGS-Token", ""), AUTH_TOKEN)
        if caller is None:
            self._discard_body()
            self._send({"error": "unauthorized", "reason": why,
                        "fix": "send your token in the X-NGS-Token header; ask the node owner for a new one if it expired"}, 401)
            return True
        body = {}
        if method == "POST":
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > (1 << 20):
                    # Read off a modestly oversize body first, so the sender gets a
                    # readable 413 and not a broken pipe; past 8 MiB just hang up.
                    left = length if length <= (8 << 20) else 0
                    while left > 0:
                        chunk = self.rfile.read(min(left, 1 << 16))
                        if not chunk:
                            break
                        left -= len(chunk)
                    self.close_connection = True
                    self._send({"error": "body over 1 MiB", "fix": "keep text under 64 KiB"}, 413)
                    return True
                raw = self.rfile.read(length) if length else b"{}"
                body = json.loads(raw.decode("utf-8") or "{}")
            except (ValueError, UnicodeDecodeError) as exc:
                self._send({"error": "bad payload: {}".format(exc)}, 400)
                return True
            if not isinstance(body, dict):
                self._send({"error": "body must be a JSON object"}, 400)
                return True
        code, payload = svc.handle(method, self.path, body, self.headers.get("X-NGS-Owner", ""), caller)
        self._send(payload, code)
        return True

    def _reject_unauthorized(self) -> bool:
        """Refuse a request that must not proceed. True when already answered.

        Used by every MUTATING surface, not only POST /msg. GET /pop reads AND
        DESTROYS: it returns every queued message and empties the queue, so an
        unauthenticated caller who can reach the port steals fleet traffic and
        deletes it from the recipient in a single request. The HTTP verb is not
        the security boundary; what the handler DOES is.

        /health and /status stay open deliberately, because liveness probes need
        them and they expose little. That is why the startup mode string says
        refusing-mutations rather than refusing-all.
        """
        if AUTH_LATCH and not AUTH_TOKEN:
            self._discard_body()
            self._send({"error": "unauthorized", "reason":
                        "auth latched required but no token resolved"}, 401)
            return True
        if AUTH_TOKEN and self.headers.get("X-NGS-Token", "") != AUTH_TOKEN:
            self._discard_body()
            self._send({"error": "unauthorized"}, 401)
            return True
        return False

    def do_GET(self) -> None:
        if self._wire("GET"):
            return
        route = self._route()
        if route == "/" and wants_html(self.headers.get("Accept")):
            self._send_html(help_page(self.headers.get("Host"), PENDING.qsize()))
        elif route in ("/status", "/health", "/"):
            self._send({"status": "online", "service": "agy-msg", "node": NODE,
                        "timestamp": time.time(), "pending_messages": PENDING.qsize(),
                        "ok": True, "transport": "http"})
        elif route.startswith("/msg/"):
            if self._reject_unauthorized():   # receipts reveal traffic: same gate as /pop
                return
            message_id = route[len("/msg/"):]
            state = receipt_state(message_id)
            elevated = elevated_state(message_id)
            if elevated is not None:
                state["elevated"] = elevated
            self._send(state)
        elif route == "/pop":
            if self._reject_unauthorized():   # /pop MUTATES: read-and-destroy
                return
            drained = []
            while not PENDING.empty():
                drained.append(PENDING.get_nowait())
            self._send({"messages": drained, "count": len(drained)})
        else:
            self._send({"error": "not found", "path": route}, 404)

    def do_POST(self) -> None:
        if self._wire("POST"):
            return
        if self._route() != "/msg":
            self._discard_body()
            self._send({"error": "not found", "path": self._route()}, 404)
            return
        if self._reject_unauthorized():
            return
        _stamp_peer(self.client_address[0] if self.client_address else "")
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            msg = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError) as exc:
            self._send({"error": "bad payload: {}".format(exc)}, 400)
            return
        if not isinstance(msg, dict) or not str(msg.get("text", "")).strip():
            self._send({"error": "message requires a non-empty 'text'"}, 400)
            return
        msg.setdefault("type", "live_message")
        msg.setdefault("sender", "unknown")
        msg.setdefault("priority", "normal")
        msg.setdefault("timestamp", time.time())
        msg["target"] = msg.get("target") or NODE
        routes, deliver_here, refusal = _plan_route(str(msg["target"]))
        if refusal is not None:
            # Unknown or unreachable: say so and list what resolves now. Nothing is
            # claimed, recorded or broadcast for a target nobody would receive.
            self._send(refusal, 422)
            return
        _note_sender_presence(msg)
        assign_message_id(msg)
        first, seen = claim_message(msg)
        if not first:
            # Same event again (a retry, or a sender that re-sends): acknowledge with
            # the original delivery and do nothing else, so a retry is always safe.
            dup = {"delivered": True, "duplicate": True,
                   "method": "fleet_bus" if seen.get("routed") else "http",
                   "node": NODE, "file": seen.get("file"), "message_id": msg["message_id"],
                   "build": build_id(), "elevated": {"attempted": False, "skipped": "duplicate"}}
            if seen.get("routed"):
                dup["routed"] = True
            else:
                dup["receipt"] = "/msg/{}".format(msg["message_id"])
            self._send(dup)
            return
        if routes and not deliver_here:
            try:
                status, payload = _dispatch_routes(msg, routes)
            except Exception:
                release_claim(msg)
                raise
            if status >= 400:
                release_claim(msg)
            else:
                note_routed_delivery(msg, str(msg["target"]))
            self._send(payload, status)
            return
        try:
            path = record(msg)  # inbox write always happens — covers a session that's asleep
        except Exception:
            release_claim(msg)  # nothing was delivered, so the retry must not look like a repeat
            raise
        note_delivery(msg, path)

        elevated = {"attempted": False}
        if AUTH_TOKEN:  # opting into auth is opting into the elevated pathway
            elevated = queue_elevated(msg)  # gated and delivered after this reply

        # build id rides the AUTHENTICATED response only. /status is open for
        # liveness, and telling an anonymous LAN caller exactly which build a
        # node runs is a rung toward choosing an exploit against a node it can
        # already reach — not a secret, but not free either. A checker holding
        # the token gets it cheaply; a scanner does not.
        also = {}
        if routes:
            # A lane hosted here and on other nodes: delivered here above, and once to
            # each other node. A peer that refuses is reported, not hidden.
            try:
                status, routed = _dispatch_routes(msg, routes)
            except Exception as exc:
                status, routed = 502, {"error": str(exc)}
            also = {"routed": status < 400, "routes": routed.get("results"),
                    "failed": routed.get("failed") or ([routed.get("error")] if status >= 400 else [])}

        self._send({"delivered": True, "duplicate": False, "method": "http", "node": NODE, **also,
                    "file": path.name,
                    "message_id": msg["message_id"], "in_reply_to": msg.get("in_reply_to"),
                    "receipt": "/msg/{}".format(msg["message_id"]),
                    "build": build_id(),
                    "elevated": elevated})


def resolve_port() -> "tuple":
    """Listen port and where it came from, so startup can log its provenance."""
    try:
        from nougen_shards.ports import configured_msg_port  # pylint: disable=import-outside-toplevel
        port = configured_msg_port()
    except Exception:  # a receiver without the package must still start
        raw = os.environ.get("NOUGEN_AGY_MSG_PORT", "").strip()
        port = int(raw) if raw.isascii() and raw.isdigit() and 0 < int(raw) < 65536 else None
    if port:
        return port, "env"
    return DEFAULT_PORT, "fallback"


def main() -> int:
    if sys.platform == "win32":
        try:
            import asyncio
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        except Exception:
            pass
    port, source = resolve_port()
    bind = os.environ.get("NOUGEN_AGY_MSG_BIND", "").strip() or DEFAULT_BIND
    print("[nougenmsg_node] build={} node={} bind={}:{} inbox={} port_source={} auth={} kaedra_gate={}".format(
        build_id(),
        NODE, bind, port, INBOX, source,
        _auth_mode(),
        "configured" if os.environ.get("KAEDRA_GATEWAY_TOKEN", "").strip() else "unset"),
        flush=True)
    ok, detail = registry_parity_ok()
    print("[nougenmsg_node] registry_parity={} ({})".format("ok" if ok else "MISMATCH", detail), flush=True)
    if os.environ.get("NOUGEN_WIRE_PUMP", "1").strip() != "0":
        svc = wire_service()
        if svc is not None:
            svc.start_pump(float(os.environ.get("NOUGEN_WIRE_PUMP_S", "5") or 5))
            print("[nougenmsg_node] wire v2 push_lanes={} receipts={}".format(
                ",".join(sorted(svc.hub.adapters)) or "none",
                "signed" if svc.hub.key else "UNSIGNED"), flush=True)
    server = BoundedThreadingHTTPServer((bind, port), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("[nougenmsg_node] stopping", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
