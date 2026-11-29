#!/usr/bin/env python3
"""
Antigravity & Fleet Cross-Session Messaging CLI (`agy msg` / `nougenmsg`).
Delivers structured live-pings and IPC messages across agents and nodes.
"""
import sys
import os
import base64
import json
import time
from typing import Any

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

# Ensure src is in python path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from nougen_time import format_display_time, format_log_time

def _import_bus():
    """Import the bus WITHOUT running nougen_shards/__init__ when possible.

    Measured 2026-09-08 on blade: the pipe write is 10 ms, but importing the
    package costs ~2.2 s (federation -> sqlalchemy) on every send, so a "live"
    ping felt like seconds. nougenmsg.py has no top-level package imports and
    only lazy relative ones (model lanes), so a stub package with __path__ set
    lets those still resolve. NOUGEN_MSG_FAST_IMPORT=0 restores the plain
    import; any failure falls back to it too.
    """
    fast = os.environ.get("NOUGEN_MSG_FAST_IMPORT", "1").strip().lower() not in ("0", "false", "no")
    if fast and "nougen_shards" not in sys.modules:
        import importlib
        import types
        pkg_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src", "nougen_shards"))
        if os.path.isfile(os.path.join(pkg_dir, "nougenmsg.py")):
            stub = types.ModuleType("nougen_shards")
            stub.__path__ = [pkg_dir]
            stub.__package__ = "nougen_shards"
            sys.modules["nougen_shards"] = stub
            try:
                return importlib.import_module("nougen_shards.nougenmsg")
            except Exception:  # pylint: disable=broad-except
                sys.modules.pop("nougen_shards", None)
                sys.modules.pop("nougen_shards.nougenmsg", None)
    import nougen_shards.nougenmsg as _mod  # pylint: disable=import-outside-toplevel
    return _mod


_bus_mod = _import_bus()
NouGenMsgBus = _bus_mod.NouGenMsgBus
get_current_node = _bus_mod.get_current_node
resolve_session = _bus_mod.resolve_session

def print_help():
    print("""
🛰️ Antigravity Fleet Messaging (`agy msg` / `nougenmsg`)

Usage:
  agy msg "<message>"                         Broadcast to all agents across entire fleet
  agy msg @blade "<message>"                  Send to all agents on Blade (Apollo)
  agy msg @blade:antigravity "<message>"      Send to Antigravity on Blade
  agy msg @claude "<message>"                 Send to local Claude Code named pipes
  agy msg @antigravity "<message>"            Send to local Antigravity inbox
  agy msg @codex "<message>"                  Send to local OpenAI Codex inbox
  agy msg @phoebus "<message>"                Send to Phoebus (Mac Mini)
  agy msg --session-id ID --lane codex "<message>"  Attach session provenance

Inspection & Discovery:
  agy msg --peers                             List discovered local pipes and reachable nodes
  agy msg --capacity                          Inspect lane capacity, usage & status before pushing tasks
  agy msg --inbox [--target <antigravity|codex>] Read recent unread messages in inbox
  agy msg --ack <message_id> [--target <antigravity|codex|claude|all>]  Acknowledge and archive one exact message
  agy msg --clear-inbox --confirm             Archive and clear all unread inbox messages (requires --confirm)
  agy msg --wake [--timeout <seconds>]        Run autonomous wake sentry (monitors inbox & relay legs)
  agy msg --help                              Show this help menu
""")

# Fleet house style: every message opens with a [NODE / AGENT] banner and each
# "Key: text" line carries a status glyph. Hand-typing this per send is what
# produced flat prose on the wire (GM, 2026-09-08). Keys resolve env -> default
# so a lane can extend the vocabulary without touching code: set
# NOUGEN_MSG_EMOJI_MAP to a JSON object of {"key": "glyph"}. Pass --raw to send
# text exactly as typed.
_DEFAULT_EMOJI = {
    "incident": "\U0001F534", "alert": "\U0001F534", "outage": "\U0001F534",
    "root cause": "\U0001F3AF", "cause": "\U0001F3AF", "finding": "\U0001F3AF",
    "fix": "\U0001F527", "patch": "\U0001F527", "now": "\U0001F527", "change": "\U0001F527",
    "restart": "♻️", "deploy": "♻️",
    "proof": "✅", "verified": "✅", "done": "✅", "ok": "✅", "alive": "✅",
    "relay": "\U0001F4E1", "leg": "\U0001F4E1", "handoff": "\U0001F4E1",
    "open": "⚠️", "warn": "⚠️", "risk": "⚠️", "still open": "⚠️",
    "blocked": "⛔", "blocker": "⛔",
    "ask": "\U0001F64B", "need": "\U0001F64B", "needs": "\U0001F64B",
    "lesson": "\U0001F4D8", "status": "\U0001F4CA", "next": "➡️",
    "ping": "\U0001F3D3", "pong": "\U0001F3D3", "ack": "\U0001F3D3",
    "lane": "\U0001F6E4️", "claim": "\U0001F6E4️",
}
_BANNER_GLYPH = "\U0001F6F0️"


def _emoji_map() -> dict:
    table = dict(_DEFAULT_EMOJI)
    raw = os.environ.get("NOUGEN_MSG_EMOJI_MAP", "").strip()
    if raw:
        try:
            table.update({str(k).lower(): str(v) for k, v in json.loads(raw).items()})
        except (ValueError, AttributeError):
            print("[!] NOUGEN_MSG_EMOJI_MAP is not a JSON object; using the default glyph table",
                  file=sys.stderr)
    return table


def resolve_agent_label() -> str:
    """Resolve the sender without impersonating another provider.

    Explicit NouGen identity wins.  Otherwise infer the local lane from the
    provider's session markers; an unknown lane remains explicitly unknown.
    """
    label = os.environ.get("NOUGEN_AGENT") or os.environ.get("NOUGEN_LANE")
    if label:
        return label
    if os.environ.get("CODEX_SESSION_ID") or os.environ.get("CODEX_THREAD_ID"):
        return "codex"
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("CLAUDE_CODE_ENTRYPOINT"):
        return "claude-cli"
    if os.environ.get("GEMINI_CLI") or os.environ.get("ANTIGRAVITY_SESSION_ID"):
        return "antigravity"
    print("[i] NouGen sender lane unresolved; banner labels this sender 'unknown-agent'",
          file=sys.stderr)
    return "unknown-agent"


def house_style(text: str, node: str, agent: str) -> str:
    """Decorate a plain message into the fleet banner format.

    Lines already carrying a glyph (first char outside ASCII) or a [TAG] are
    left untouched, so a hand-formatted message round-trips unchanged and
    re-sending a received message does not double-decorate it.
    """
    table = _emoji_map()
    lines = [ln for ln in (text.splitlines() or [text]) if ln.strip()]
    # A bare one-liner with no "Key:" prefix is a nudge, not a report. It goes
    # out exactly as typed so quick pings and the existing CLI contract stay
    # byte-identical; decoration is for structured multi-line traffic.
    if len(lines) == 1:
        key, sep, rest = lines[0].strip().partition(":")
        if not (sep and rest.strip() and key.strip().lower() in table):
            return text
    # Already decorated (first line carries a glyph or [TAG]): pass through so a
    # forwarded or re-sent banner is never wrapped in a second banner.
    head = lines[0].strip()
    if ord(head[0]) > 0x7F or head.startswith("["):
        return "\n".join(ln.strip() for ln in lines)

    # Layout: HEADER (who, when) / SUBJECT (first line) / BODY (status lines,
    # then free text). Rule width is env-tunable for narrow terminals.
    try:
        width = int(os.environ.get("NOUGEN_MSG_RULE_WIDTH", "30"))
    except ValueError:
        width = 30
    heavy, light = "━" * width, "─" * width
    stamp = format_log_time(time.time())
    # Session id in the header (GM, 2026-09-08 14:10 EDT): two sessions on
    # one host both built --dry-run in the same hour, each banner just said
    # "whoart". Host and lane identify a machine; the session identifies who
    # is typing. Short form only; the full id rides in the payload.
    sess = resolve_session()
    who = f"{node.upper()} / {agent.upper()}"
    if sess:
        who += f" / sess {str(sess)[:8]}"

    status: list[str] = []
    free: list[str] = []
    for line in lines[1:]:
        s = line.strip()
        if ord(s[0]) > 0x7F:
            status.append(s)
            continue
        key, sep, rest = s.partition(":")
        k = key.strip().lower()
        if sep and rest.strip() and k in table:
            status.append(f"{table[k]} {key.strip()}: {rest.strip()}")
        else:
            free.append(f"• {s}")

    out = [f"{_BANNER_GLYPH} {who}  ·  {stamp}", heavy,
           f"\U0001F4CC {head}"]
    if status or free:
        out.append(light)
    out.extend(status)
    if status and free:
        out.append(light)
    out.extend(free)
    return "\n".join(out)


# --- Direct HTTP mesh route -------------------------------------------------
# Phoebus benchmarked the node's own :8766 HTTP listener at ~5ms per send
# against ~500ms for the multiplexed ssh exec (relay leg 20260908T194206Z),
# so the HTTP route is the FIRST choice for a remote node and ssh is the
# fallback. Every knob resolves env -> keymaker -> logged fallback constant.
HTTP_ROUTE_FALLBACK_PORT = 8766          # fallback only; NOUGEN_MSG_PORT wins
# Transport alone is ~70ms on the LAN, but an authenticated node runs its
# Kaedra gate before it answers (measured on phoebus 2026-09-08: 1.1s to 10s,
# one 15s miss), so the fallback must cover the gate, not just the wire.
HTTP_ROUTE_FALLBACK_TIMEOUT_S = 15.0     # fallback only; NOUGEN_MSG_HTTP_TIMEOUT_S wins
ROUTE_CHOICES = ("auto", "http", "ssh")


def _route_port(node: str = "") -> tuple:
    """Per-node NOUGEN_NODE_<NODE>_PORT wins over the global keys: receivers
    differ per box (whoart binds 8766, phoebus 8765/8766), and a global port
    cannot describe both hops. Same key name hyperion's sender reads."""
    keys = ["NOUGEN_MSG_PORT", "NOUGEN_AGY_MSG_PORT"]
    if node:
        keys.insert(0, "NOUGEN_NODE_{}_PORT".format(node.upper().replace("-", "_")))
    for key in keys:
        raw = os.environ.get(key, "").strip()
        if raw.isdigit():
            return int(raw), key
    return HTTP_ROUTE_FALLBACK_PORT, "fallback"


NODE_IP_CACHE = os.path.join(os.path.expanduser("~"), ".nougen", "state", "node_ips.json")
RESOLVE_TIMEOUT_S = 3.0


def _ssh_config_hostnames(node: str) -> list:
    """HostName values for every ~/.ssh/config Host block naming `node` as an
    alias. That file is where each box's real mDNS name already lives
    (blade -> blade1tb.local, phoebus -> owner-mac-mini.local)."""
    path = os.path.join(os.path.expanduser("~"), ".ssh", "config")
    found, in_block = [], False
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.strip().split()
                if len(parts) < 2 or parts[0].startswith("#"):
                    continue
                word = parts[0].lower()
                if word == "host":
                    in_block = node.lower() in (p.lower() for p in parts[1:])
                elif word == "hostname" and in_block:
                    found.append(parts[1])
    except OSError:
        pass
    return found


def _resolve_ipv4(name: str) -> str:
    """getaddrinfo with a hard wall-clock cap: an mDNS miss on Windows can
    block far longer than any send should wait."""
    import concurrent.futures
    import socket

    def _lookup() -> str:
        for info in socket.getaddrinfo(name, None, socket.AF_INET, socket.SOCK_STREAM):
            return info[4][0]
        return ""

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(_lookup).result(timeout=RESOLVE_TIMEOUT_S) or ""
    except Exception:
        return ""
    finally:
        pool.shutdown(wait=False)


def _node_ip_cache(update: dict = None) -> dict:
    try:
        with open(NODE_IP_CACHE, encoding="utf-8") as fh:
            cache = json.load(fh)
        if not isinstance(cache, dict):
            cache = {}
    except (OSError, ValueError):
        cache = {}
    if update:
        cache.update(update)
        try:
            os.makedirs(os.path.dirname(NODE_IP_CACHE), exist_ok=True)
            tmp = NODE_IP_CACHE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(cache, fh, indent=1, sort_keys=True)
            os.replace(tmp, NODE_IP_CACHE)
        except OSError:
            pass
    return cache


def _route_node_ip(node: str) -> tuple:
    """Where to POST for `node`, resolved in failsafe order:

    1. NOUGEN_NODE_<NODE>_IP        explicit pin, always wins
    2. live DNS/mDNS                ssh-config HostName(s), <node>, <node>.local
    3. last-known-good cache        ~/.nougen/state/node_ips.json

    DHCP moves the fleet's addresses, so a pinned IP goes stale silently; a
    live lookup follows the box. The cache is the failsafe for the moments
    mDNS does not answer (it drops out on hotspot and some Wi-Fi) - a stale
    address still fails loudly at the POST, and the caller falls back to ssh.
    The second return value names which rung answered, for the route report.
    """
    key = "NOUGEN_NODE_{}_IP".format(node.upper().replace("-", "_"))
    pinned = os.environ.get(key, "").strip()
    if pinned:
        return pinned, key
    candidates = _ssh_config_hostnames(node) + [node, node + ".local"]
    seen = set()
    for name in candidates:
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        ip = _resolve_ipv4(name)
        if ip and not ip.startswith("127."):
            _node_ip_cache({node.lower(): {"ip": ip, "via": name, "ts": int(time.time())}})
            return ip, "resolved:{}".format(name)
    cached = _node_ip_cache().get(node.lower())
    if isinstance(cached, dict) and cached.get("ip"):
        return cached["ip"], "cache:{}".format(cached.get("via", "?"))
    return None, "{} unset; no dns/mdns/cache answer".format(key)


def _route_token() -> str:
    token = os.environ.get("NOUGEN_AGY_MSG_TOKEN", "").strip()
    if token:
        return token
    try:
        from nougen_shards import keymaker  # Keymaker first, never a paste
        return (keymaker.get_secret("NOUGEN_AGY_MSG_TOKEN") or "").strip()
    except Exception:
        return ""


def send_direct_http(node: str, target: str, text: str, origin: dict) -> tuple:
    """POST the message to <node>:<port>/msg. Returns (result_dict, None) on
    delivery or (None, reason) so the caller can fall back to ssh."""
    import urllib.error
    import urllib.request

    ip, ip_key = _route_node_ip(node)
    if not ip:
        return None, ip_key
    port, port_source = _route_port(node)
    raw_timeout = os.environ.get("NOUGEN_MSG_HTTP_TIMEOUT_S", "").strip()
    timeout = float(raw_timeout) if raw_timeout else HTTP_ROUTE_FALLBACK_TIMEOUT_S
    build_envelope = getattr(NouGenMsgBus, "_origin_envelope", None)
    try:
        envelope = build_envelope(origin) if build_envelope else dict(origin or {})
    except Exception as exc:  # never let envelope shaping block delivery
        return None, "origin envelope failed: {}".format(exc)
    payload = {
        "text": text,
        "target": target,
        "sender": (origin or {}).get("original_sender") or get_current_node(),
        "origin": "peer",
        "origin_envelope": envelope,
        "timestamp": time.time(),
        "type": "live_message",
    }
    headers = {"Content-Type": "application/json"}
    token = _route_token()
    if token:
        headers["X-NGS-Token"] = token
    req = urllib.request.Request("http://{}:{}/msg".format(ip, port),
                                 data=json.dumps(payload).encode("utf-8"),
                                 headers=headers, method="POST")
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        return None, "HTTP {} from {}:{} (port source {})".format(exc.code, ip, port, port_source)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, "{}:{} unreachable: {}".format(ip, port, exc)
    ms = (time.perf_counter() - started) * 1000.0
    body["route"] = "http"
    body["ms"] = round(ms, 1)
    body["port_source"] = port_source
    return body, None


def dispatch_node(node: str, target: str, text: str, origin: dict, route: str = "auto") -> tuple:
    """Route a remote send: http first, ssh fallback (auto), or one route only.
    Returns (results_dict, route_used)."""
    if route in ("auto", "http"):
        body, reason = send_direct_http(node, target, text, origin)
        if body is not None:
            return {node: body}, "http"
        if route == "http":
            return {node: "Error: http route failed: {}".format(reason)}, "http"
        print("[i] http route unavailable ({}); falling back to ssh".format(reason), file=sys.stderr)
    return NouGenMsgBus.emit_node(node=node, target=target, text=text, origin=origin), "ssh"


def print_inline_banner(title: str, results: Any, message_text: str = "") -> None:
    border = "=" * 68
    print(f"\n{border}")
    print(f"🛰️  {title}")
    print(border)
    if message_text:
        preview = (message_text[:76] + "...") if len(message_text) > 76 else message_text
        print(f'💬 Message: "{preview}"')
        print("-" * 68)

    if isinstance(results, dict):
        for key, val in results.items():
            if isinstance(val, dict):
                if any(k in val for k in ["status", "delivered", "pipe_delivered", "file"]):
                    status = val.get("status") or ("delivered" if val.get("delivered") else None) or ("online" if val.get("ok") else "unknown")
                    icon = "✅" if status in ["delivered", "queued", "online"] else ("⚠️" if status == "dropped" else "❌")
                    pipe_info = " (Pipe: Active)" if val.get("pipe_delivered") else " (Inbox: Synced)"
                    receipt = val.get("receipt", "")
                    receipt_str = f" | {receipt[:40]}..." if receipt else ""
                    print(f"  {icon} {key.upper():<12} -> Status: {status.upper()}{pipe_info}{receipt_str}")
                else:
                    print(f"  🌐 Node [{key.upper()}]:")
                    for a_k, a_v in val.items():
                        if isinstance(a_v, dict):
                            st = a_v.get("status") or ("delivered" if a_v.get("delivered") else None) or "unknown"
                            ic = "✅" if st in ["delivered", "queued", "online"] else ("⚠️" if st == "dropped" else "❌")
                            p_info = " [Pipe: Active]" if a_v.get("pipe_delivered") else " [Inbox: Synced]"
                            rc = a_v.get("receipt", "")
                            rc_str = f" | {rc[:30]}..." if rc else ""
                            print(f"      {ic} {a_k:<12} -> {st.upper()}{p_info}{rc_str}")
                        else:
                            print(f"      • {a_k}: {a_v}")
            else:
                print(f"  • {key}: {val}")
    else:
        print(f"  {results}")
    print(f"{border}\n")

def main():
    # `--stdin`: read the message body from stdin (multi-line notes survive shells).
    # Without this the flag itself was sent as the message text.
    if "--stdin" in sys.argv:
        body = sys.stdin.read().strip()
        if not body:
            print("[ERROR] --stdin given but stdin was empty; nothing sent.", file=sys.stderr)
            sys.exit(2)
        sys.argv[sys.argv.index("--stdin")] = body
    if len(sys.argv) < 2 or "--help" in sys.argv or "-h" in sys.argv:
        print_help()
        return

    # Discovery
    if "--capabilities" in sys.argv:
        # Probed over ssh by NouGenMsgBus.emit_node to decide whether this
        # receiver can take a base64 body inline instead of an scp'd file.
        print("nougenmsg-capabilities: text-b64, notify_when_idle, auth_handshake")
        return

    # Rich ListAgents command (matching Claude Code ListAgents specification)
    if "list-agents" in sys.argv or "--list-agents" in sys.argv:
        agents = NouGenMsgBus.list_agents_structured()
        border = "=" * 76
        print(f"\n{border}")
        print("🛰️  STRUCTURED AGENT REGISTRY (ListAgents)")
        print(border)
        print(f"  {'NAME':<28} {'KIND':<10} {'NODE':<10} {'STATUS':<8} {'TRANSPORT'}")
        print(f"  {'-'*26} {'-'*8} {'-'*8} {'-'*6} {'-'*26}")
        for a in agents:
            print(f"  {a['name']:<28} {a['kind']:<10} {a['node']:<10} {a.get('status',''):<8} {a.get('transport','')}")
        print(f"{border}\n")
        return

    # Idle Notification Emission
    if "idle" in sys.argv or "--idle" in sys.argv:
        agent = resolve_agent_label()
        status_text = ""
        if "--status" in sys.argv:
            idx = sys.argv.index("--status")
            if idx + 1 < len(sys.argv):
                status_text = sys.argv[idx + 1]
        dispatched = NouGenMsgBus.emit_idle(target_agent=agent, status_summary=status_text)
        print(f"[OK] Emitted idle notification for @{agent} -> {len(dispatched)} subscriber(s) notified.")
        return

    # Idle Subscription
    if "subscribe-idle" in sys.argv or "--subscribe-idle" in sys.argv:
        target = "antigravity"
        if "--target" in sys.argv:
            idx = sys.argv.index("--target")
            if idx + 1 < len(sys.argv):
                target = sys.argv[idx + 1]
        session = resolve_session() or "unknown_session"
        sub = NouGenMsgBus.subscribe_idle(subscriber_session=session, target=target)
        print(f"[OK] Subscribed to idle notifications for @{target} (Sub ID: {sub['id'][:8]}, expires {sub['expires_utc']}).")
        return

    # Inbound Policy Configuration
    if "inbound-policy" in sys.argv or "--inbound-policy" in sys.argv:
        idx = sys.argv.index("inbound-policy") if "inbound-policy" in sys.argv else sys.argv.index("--inbound-policy")
        if idx + 1 < len(sys.argv) and sys.argv[idx + 1] in ("accept", "hold", "refuse"):
            pol = sys.argv[idx + 1]
            res = NouGenMsgBus.set_inbound_policy(pol)
            print(f"[OK] Inbound messaging policy set to: {res['crossSessionInbound']}")
        else:
            res = NouGenMsgBus.get_inbound_policy()
            print(f"Current crossSessionInbound policy: {res['crossSessionInbound']} (isolatePeerMachines: {res['isolatePeerMachines']})")
        return

    if "--peers" in sys.argv or "--list-peers" in sys.argv or "--list-pipes" in sys.argv:
        peers = NouGenMsgBus.list_peers()
        print(f"\n📡 Discovered Peers on Node: [{peers['current_node'].upper()}]")
        print(f"  • Claude Active Pipes: {len(peers['claude_active_pipes'])}")
        for p in peers['claude_active_pipes']:
            print(f"      - {p}")
        print(f"  • Antigravity Active Pipes: {len(peers.get('antigravity_active_pipes', []))}")
        for p in peers.get('antigravity_active_pipes', []):
            print(f"      - {p}")
        print(f"  • Antigravity Inbox Unread: {peers['antigravity_inbox_unread']} message(s)")
        print(f"  • Codex Inbox Unread:       {peers['codex_inbox_unread']} message(s)")
        print(f"  • Reachable Nodes:          {', '.join(peers['nodes_reachable'])}\n")
        return

    # Lane Capacity & Usage Status Probe (/status & /usage inspection)
    if "--capacity" in sys.argv or "--lane-status" in sys.argv or "--lanes" in sys.argv:
        import glob
        border = "=" * 76
        print(f"\n{border}")
        print("📊  FLEET LANE CAPACITY & TELEMETRY PROBE (Pre-Task Governor)")
        print(border)
        
        # 1. Antigravity (/usage)
        agy_brains = glob.glob(os.path.expanduser("~/.gemini/antigravity/brain/*"))
        agy_inbox = glob.glob(os.path.expanduser("~/.nougen/agy_inbox/*.json"))
        agy_active = len(agy_brains)
        agy_queue = len(agy_inbox)
        agy_status = "READY" if agy_queue < 10 else "BUSY"
        print(f"  • [ANTIGRAVITY]  Telemetry: /usage | Sessions: {agy_active} | Queue: {agy_queue} | Status: {agy_status}")
        print("    └─ Capacity: High-throughput reasoning & verification engine (Recommended: Architectural/Synthesis tasks)")

        # 2. Claude Code (/usage)
        claude_projects = os.path.expanduser("~/.claude/projects")
        claude_projs = len(os.listdir(claude_projects)) if os.path.exists(claude_projects) else 0
        claude_pipes = peers['claude_active_pipes'] if 'peers' in locals() else NouGenMsgBus.list_peers()['claude_active_pipes']
        claude_status = "READY" if claude_pipes else "STANDBY"
        print(f"  • [CLAUDE CODE]  Telemetry: /usage | Active Pipes: {len(claude_pipes)} | Projects: {claude_projs} | Status: {claude_status}")
        print("    └─ Capacity: High-context strategy & deep refactoring (Recommended: Planning/Review tasks)")

        # 3. OpenAI Codex (/status)
        codex_inbox = os.path.expanduser("~/.codex/inbox")
        codex_msgs = glob.glob(os.path.join(codex_inbox, "*.json")) if os.path.exists(codex_inbox) else []
        codex_status = "READY" if len(codex_msgs) < 20 else "CONGESTED"
        print(f"  • [CODEX]        Telemetry: /status | Inbound Queue: {len(codex_msgs)} | Status: {codex_status}")
        print("    └─ Capacity: High-volume deterministic execution (Recommended: Test/Codegen/CI tasks)")

        print(f"{border}\n")
        return

    # Inbox reader
    if "--inbox" in sys.argv or "--read-inbox" in sys.argv:
        target = "antigravity"
        if "--target" in sys.argv:
            idx = sys.argv.index("--target")
            if idx + 1 < len(sys.argv):
                target = sys.argv[idx + 1]
        msgs = NouGenMsgBus.read_inbox(target=target)
        border = "=" * 68
        print(f"\n{border}")
        print(f"📬  INBOX: [{target.upper()}] ({len(msgs)} messages)")
        print(border)
        if not msgs:
            print("  (inbox is empty)")
        else:
            for m in msgs:
                ts_str = format_display_time(m.get('timestamp', time.time()), paired=False)
                # sender is WHO spoke (a model lane sets it to "ollama:<model>");
                # source is only the host that wrote the file.
                src = m.get('sender') or m.get('source') or 'unknown'
                dom = f" [{m.get('domain')}]" if m.get('domain') else ""
                mid = m.get('message_id') or m.get('_file') or ""
                mid_str = f" id={mid}" if mid else ""
                print(f"  • [{ts_str}] From: @{src}{dom}{mid_str}")
                print(f"    └─ {m.get('text')}")
        print(f"{border}\n")
        return

    # Exact-message ACK
    if any(cmd in sys.argv for cmd in ("--ack", "ack-message", "--ack-message")):
        idx = -1
        for cmd in ("--ack", "ack-message", "--ack-message"):
            if cmd in sys.argv:
                idx = sys.argv.index(cmd)
                break
        if idx + 1 >= len(sys.argv) or sys.argv[idx + 1].startswith("-"):
            print("[!] Error: --ack requires <message_id>", file=sys.stderr)
            sys.exit(2)
        msg_id = sys.argv[idx + 1].strip()
        target = "antigravity"
        if "--target" in sys.argv:
            t_idx = sys.argv.index("--target")
            if t_idx + 1 < len(sys.argv):
                target = sys.argv[t_idx + 1]
        res = NouGenMsgBus.ack_message(message_id=msg_id, target=target)
        if res.get("acked"):
            print(f"[OK] Acknowledged {msg_id} ({res.get('archived', 0)} file(s) archived from {target} inbox).")
        else:
            print(f"[!] Message {msg_id} not found in {target} inbox.", file=sys.stderr)
            sys.exit(1)
        return

    # Clear inbox (requires explicit bulk confirmation)
    if "--clear-inbox" in sys.argv:
        target = "antigravity"
        if "--target" in sys.argv:
            idx = sys.argv.index("--target")
            if idx + 1 < len(sys.argv):
                target = sys.argv[idx + 1]
        confirmed = "--confirm" in sys.argv or "--yes" in sys.argv
        if not confirmed:
            print(
                "[!] Refusing bulk inbox clear without explicit confirmation. "
                "Prefer `nougenmsg --ack <message_id>` for exact-message ACK, "
                "or pass `--clear-inbox --confirm` to archive all unread messages.",
                file=sys.stderr,
            )
            sys.exit(2)
        archived = NouGenMsgBus.clear_inbox(target=target, confirmed=True)
        print(f"[OK] Archived {archived} message(s) from {target} inbox.")
        return

    # Take Message / Durable Claim Lifecycle
    if any(cmd in sys.argv for cmd in ("take-msg", "--take-msg", "claim-msg", "--claim-msg")):
        idx = -1
        for cmd in ("take-msg", "--take-msg", "claim-msg", "--claim-msg"):
            if cmd in sys.argv:
                idx = sys.argv.index(cmd)
                break
        if idx + 1 >= len(sys.argv):
            print("[!] Error: take-msg requires <msg_id>")
            return
        target_msg_id = sys.argv[idx + 1]
        lane = resolve_agent_label() or "blade-antigravity"
        if "--lane" in sys.argv:
            l_idx = sys.argv.index("--lane")
            if l_idx + 1 < len(sys.argv):
                lane = sys.argv[l_idx + 1]
        lease_s = 300
        if "--lease" in sys.argv:
            ls_idx = sys.argv.index("--lease")
            if ls_idx + 1 < len(sys.argv) and sys.argv[ls_idx + 1].isdigit():
                lease_s = int(sys.argv[ls_idx + 1])
        try:
            from nougen_shards.claim_lifecycle import ClaimLifecycleManager
            mgr = ClaimLifecycleManager()
            claim = mgr.take_msg(target_msg_id, agent_lane=lane, lease_seconds=lease_s)
            print(f"[OK] Task {target_msg_id} CLAIMED by {lane}. Fencing Epoch: {claim['fencing_epoch']}, Lease: {claim['lease_expires_at']:.1f}")
        except Exception as e:
            print(f"[!] Claim failed: {e}")
        return

    # Autonomous Wake Sentry
    if any(cmd in sys.argv for cmd in ("--wake", "wake", "--watch", "watch")):
        timeout_s = 3600
        if "--timeout" in sys.argv:
            idx = sys.argv.index("--timeout")
            if idx + 1 < len(sys.argv) and sys.argv[idx + 1].isdigit():
                timeout_s = int(sys.argv[idx + 1])
        try:
            import antigravity_wake_daemon
            sys.exit(antigravity_wake_daemon.main(timeout_seconds=timeout_s))
        except ImportError:
            daemon_path = os.path.join(os.path.dirname(__file__), "antigravity_wake_daemon.py")
            if os.path.exists(daemon_path):
                import runpy
                mod = runpy.run_path(daemon_path)
                if "main" in mod:
                    sys.exit(mod["main"](timeout_seconds=timeout_s))
                sys.exit(0)
            else:
                print(f"[!] Error: antigravity_wake_daemon.py not found at {daemon_path}", file=sys.stderr)
                sys.exit(1)



    # Parse arguments
    args = sys.argv[1:]
    node = None
    target_agent = "all"
    origin = {}

    # Accept the `send --target-node X --target-agent Y --text ...` shape.
    #
    # Callers across the fleet emit it, but this CLI had no `send` verb and did
    # not know --target-node/--target-agent, so the whole command line fell
    # through to the positional join and was delivered VERBATIM AS THE MESSAGE
    # BODY -- routing flags and all -- to every agent instead of the one
    # addressed. Measured 2026-09-05 across the four inboxes: 97 of 1136
    # messages, 8% of fleet traffic, misrouted this way.
    #
    # The `send` token is only consumed when a flag from that shape follows, so
    # a message that legitimately begins with the word "send" is untouched.
    if args and args[0] == "send" and any(
            flag in args for flag in ("--target-node", "--target-agent", "--text")):
        args = args[1:]

    # --route auto|http|ssh picks the remote transport; auto = http first,
    # ssh fallback. NOUGEN_MSG_ROUTE sets the default without a flag.
    route = os.environ.get("NOUGEN_MSG_ROUTE", "auto").strip().lower() or "auto"
    if "--route" in args:
        idx = args.index("--route")
        if idx + 1 >= len(args):
            print("[!] Error: --route requires one of {}.".format("|".join(ROUTE_CHOICES)))
            return
        route = args[idx + 1].strip().lower()
        args = [value for pos, value in enumerate(args)
                if pos not in (idx, idx + 1)]
    if route not in ROUTE_CHOICES:
        print("[!] Error: --route must be one of {} (got {!r}).".format("|".join(ROUTE_CHOICES), route))
        return

    for flag, field in (("--target-node", "node"), ("--target-agent", "agent")):
        if flag in args:
            idx = args.index(flag)
            if idx + 1 >= len(args):
                print(f"[!] Error: {flag} requires a value.")
                return
            if field == "node":
                node = args[idx + 1]
            else:
                target_agent = args[idx + 1]
            args = [value for pos, value in enumerate(args)
                    if pos not in (idx, idx + 1)]

    # --text takes the whole remainder as the body, so an unquoted message
    # keeps its spaces instead of being re-split.
    explicit_text = None
    if "--text" in args:
        idx = args.index("--text")
        explicit_text = " ".join(args[idx + 1:]).strip()
        args = args[:idx]

    for flag, field in (("--session-id", "session_id"),
                        ("--session-title", "session_title"),
                        ("--sender", "original_sender"),
                        ("--lane", "lane"),
                        ("--trigger-source", "trigger_source"),
                        ("--correlation-id", "correlation_id"),
                        ("--idempotency-key", "idempotency_key"),
                        ("--reply-to", "reply_to")):
        if flag in args:
            idx = args.index(flag)
            if idx + 1 >= len(args):
                print(f"[!] Error: {flag} requires a value.")
                return
            origin[field] = args[idx + 1]
            args = [value for pos, value in enumerate(args)
                    if pos not in (idx, idx + 1)]
    # True only when an upstream node shipped this envelope to us over a hop.
    from_hop = False
    if "--origin-b64" in args:
        idx = args.index("--origin-b64")
        if idx + 1 >= len(args):
            print("[!] Error: --origin-b64 requires a value.")
            return
        encoded = args[idx + 1]
        try:
            padding = "=" * (-len(encoded) % 4)
            decoded = json.loads(base64.urlsafe_b64decode(encoded + padding))
            if isinstance(decoded, dict):
                origin.update(decoded)
                from_hop = True
        except (ValueError, json.JSONDecodeError):
            print("[!] Error: invalid origin envelope.")
            return
        args = [value for pos, value in enumerate(args)
                if pos not in (idx, idx + 1)]

    forced_text = None
    if "--text-b64" in args:
        idx = args.index("--text-b64")
        if idx + 1 >= len(args):
            print("[!] Error: --text-b64 requires a value.")
            return
        encoded = args[idx + 1]
        try:
            padding = "=" * (-len(encoded) % 4)
            forced_text = base64.urlsafe_b64decode(encoded + padding).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            print("[!] Error: invalid --text-b64 payload.")
            return
        args = [value for pos, value in enumerate(args)
                if pos not in (idx, idx + 1)]

    origin.setdefault("session_id", os.environ.get("NOUGEN_SESSION_ID"))
    origin.setdefault("session_title", os.environ.get("NOUGEN_SESSION_TITLE"))
    origin.setdefault("lane", os.environ.get("NOUGEN_LANE"))

    # Check for @destination token
    raw_text = False
    multi_target = None  # a lane on several nodes: sent through send_resolved below
    cleaned_args = []
    for a in args:
        if a.startswith("@") and not node and not multi_target:
            from nougen_shards.nougenmsg import target_unknown
            refusal = target_unknown(a)
            if refusal:
                # Resolved from the live table at send time: an unknown name is refused
                # here, never treated as "everyone on this node".
                print(f"[!] Not sent: {refusal['error']}")
                print(f"    Resolvable now: {' '.join(refusal['resolvable'])}")
                return
            # The live resolver names the deliveries; the legacy parse read a lane it
            # did not know as "every agent on this node".
            from nougen_shards.nougenmsg import resolve_target, _self_node_name
            resolution = resolve_target(a)
            if resolution.kind == "group":
                node, target_agent = "fleet", "all"
            elif len(resolution.deliveries) == 1:
                d = resolution.deliveries[0]
                node = "local" if d.node == _self_node_name() else d.node
                target_agent = d.lane or d.node
            else:
                multi_target = a
        elif a == "--local":
            node = "local"
        elif a == "--raw":
            raw_text = True
        else:
            cleaned_args.append(a)

    if "--target" in cleaned_args:
        idx = cleaned_args.index("--target")
        if idx + 1 < len(cleaned_args):
            target_agent = cleaned_args[idx + 1]
            cleaned_args = [x for i, x in enumerate(cleaned_args) if i not in (idx, idx + 1)]

    # Precedence: an encoded body wins, then an explicit --text, then whatever
    # positional words are left.
    if forced_text is not None:
        text = forced_text
    elif explicit_text is not None:
        text = explicit_text
    else:
        text = " ".join(cleaned_args).strip()
    if not text:
        print("[!] Error: No message text provided.")
        print_help()
        return

    curr = get_current_node()
    # A hop receiver must not re-style: the origin already finalized the text,
    # and re-styling stamped it with THIS box's name and time ("BLADE /
    # CLAUDE-CLI" on WhoArt's message), which also defeated delivery dedupe.
    if not raw_text and not from_hop:
        text = house_style(text, curr, resolve_agent_label())
    if multi_target:
        res = NouGenMsgBus.send_resolved(multi_target, text, origin=origin)
        print_inline_banner(f"RESOLVED: {curr.upper()} -> {multi_target.upper()}", res, text)
        return
    if not node or node == "fleet":
        res = NouGenMsgBus.emit_fleet(text=text, target=target_agent, origin=origin)
        print_inline_banner(f"FLEET BROADCAST: {curr.upper()} -> {target_agent.upper()}", res, text)
    elif node in ["local", curr]:
        res = NouGenMsgBus.live_ping(target=target_agent, text=text, origin=origin,
                                     forwarded=from_hop)
        print_inline_banner(f"LOCAL LIVE-PING: {curr.upper()} -> {target_agent.upper()}", res, text)
    else:
        res, used = dispatch_node(node=node, target=target_agent, text=text, origin=origin, route=route)
        print_inline_banner(f"NODE DISPATCH [{used}]: {curr.upper()} -> {node.upper()} ({target_agent.upper()})", res, text)

if __name__ == "__main__":
    main()
