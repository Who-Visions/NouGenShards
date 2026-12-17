"""Any-to-any NouGenMsg friction fixes (Nov 22 2026).

- the node's nougenmsg tool reports what happened, not "delivered" for a queued
  or failed send;
- Codex sees recent lane-wide drops (the node's fallback inbox writes no thread);
- local senders carry the /msg token so a latched node does not answer 401.
"""
import importlib.util
import json
import time
from pathlib import Path

from nougen_shards import agy_msg
from nougen_shards.nougenmsg import delivery_status

ROOT = Path(__file__).resolve().parents[1]


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_delivery_status_is_honest():
    assert delivery_status({"delivered": False, "status": "not_resolvable"}) == "not_resolvable"
    assert delivery_status({"results": {"phoebus/codex": "ok"}}) == "delivered"
    assert delivery_status({"results": {"blade": {"queued": True, "via": "ssh"}}}) == "queued"
    assert delivery_status({"results": {"a": "ok", "b": "Error: ssh refused"}}) == "partial"
    assert delivery_status({"results": {"b": "Error: ssh refused"}}) == "failed"
    assert delivery_status({"results": {}}) == "failed"
    assert delivery_status(None) == "failed"


def test_delivery_status_duplicate_skip_is_not_a_failure():
    # ping_claude's dedupe shape: the ledger key is only recorded after a
    # delivery succeeds, so duplicate:true means the message already reached
    # this box. It is not "failed" (a caller would retry into the same skip).
    dup = {"delivered": [], "pruned": [], "registered": 0, "inbox_file": None,
           "delivery_verified": False, "errors": [], "target_session": None,
           "duplicate": True}
    assert delivery_status({"results": {"claude": dup}}) == "unverified"
    assert delivery_status({"results": {"claude": dup, "codex": "ok"}}) == "unverified"
    # A truthy non-bool duplicate flag is not the dedupe contract.
    odd = dict(dup, duplicate="yes")
    assert delivery_status({"results": {"claude": odd}}) == "failed"


def test_delivery_status_never_says_delivered_for_an_unverified_or_empty_route():
    sent = {"delivered": ["s1"], "registered": 1, "delivery_verified": False, "errors": []}
    assert delivery_status({"results": {"claude": sent}}) == "unverified"
    assert delivery_status({"results": {"claude": sent, "codex": "ok"}}) == "unverified"
    nobody = {"delivered": [], "registered": 0, "delivery_verified": False, "inbox_file": None}
    assert delivery_status({"results": {"claude": nobody}}) == "failed"
    assert delivery_status({"results": {"claude": nobody, "codex": "ok"}}) == "partial"
    dropped = dict(nobody, inbox_file="/tmp/inbox/m.json")
    assert delivery_status({"results": {"claude": dropped}}) == "queued"
    assert delivery_status({"results": {"codex": "Errored jobs: 0, all clear"}}) == "delivered"


def test_delivery_status_inbox_only_drop_is_queued_not_delivered():
    # Shapes AgentPinger returns when the live pipe misses and only a file is written.
    codex_drop = {"status": "dropped", "file": "/tmp/codex/ping_1.json", "pipe_delivered": False}
    agy_drop = {"status": "dropped", "files": ["/tmp/agy/a.json"], "primary": "/tmp/agy/a.json",
                "pipe_delivered": False}
    codex_saved = {"status": "saved", "file": "/tmp/codex/m.json", "pipe_delivered": False,
                   "delivery_verified": False, "error": "codex pipe receiver not listening"}
    tenant_claude = {"status": "saved", "file": "/tmp/claude/p.json", "pipe_delivered": False,
                     "tenant_scope": "file-inbox-only"}
    for route in (codex_drop, agy_drop, codex_saved, tenant_claude):
        assert delivery_status({"results": {"lane": route}}) == "queued"
    piped = {"status": "delivered", "files": ["/tmp/agy/a.json"], "pipe_delivered": True}
    assert delivery_status({"results": {"antigravity": piped}}) == "delivered"
    assert delivery_status({"results": {"antigravity": piped, "codex": codex_drop}}) == "queued"


def test_keymaker_failure_is_logged_not_silent(monkeypatch, caplog):
    import sys as _sys
    import types as _types
    monkeypatch.delenv("NOUGEN_AGY_MSG_TOKEN", raising=False)
    boom = _types.ModuleType("nougen_shards.keymaker")

    def _get_secret(_name):
        raise OSError("DPAPI 0x8009000B")

    boom.get_secret = _get_secret
    monkeypatch.setitem(_sys.modules, "nougen_shards.keymaker", boom)
    with caplog.at_level("WARNING", logger=agy_msg.__name__):
        assert agy_msg.msg_token() == ""
    assert "no /msg token from keymaker" in caplog.text


def test_non_str_keymaker_token_is_refused_loudly(monkeypatch, caplog):
    import sys as _sys
    import types as _types
    monkeypatch.delenv("NOUGEN_AGY_MSG_TOKEN", raising=False)
    fake = _types.ModuleType("nougen_shards.keymaker")
    fake.get_secret = lambda _name: b"tok-bytes\n"
    monkeypatch.setitem(_sys.modules, "nougen_shards.keymaker", fake)
    with caplog.at_level("WARNING", logger=agy_msg.__name__):
        assert agy_msg.msg_token() == ""
        assert "X-NGS-Token" not in agy_msg.msg_headers()
    assert "is bytes, not str" in caplog.text
    fake.get_secret = lambda _name: "  tok-str \n"
    assert agy_msg.msg_token() == "tok-str"
    fake.get_secret = lambda _name: None
    assert agy_msg.msg_token() == ""


def test_node_tool_uses_delivery_status():
    src = (ROOT / "app.py").read_text(encoding="utf-8")
    body = src[src.index("def nougenmsg(message: str"):]
    body = body[: body.index("\ndef ", 10)]
    assert '"status": delivery_status(res)' in body
    assert '"status": "delivered"' not in body


def test_codex_hook_shows_recent_lane_wide_drops(tmp_path, monkeypatch):
    hook = _load("codex_hook", "tools/eot_hooks/codex_nougen_lifecycle.py")
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    monkeypatch.setattr(hook, "CODEX_INBOXES", [inbox])
    monkeypatch.setattr(hook, "CODEX_EOT_CURSOR", tmp_path / "state" / "cursor.json")
    now = time.time()
    (inbox / "ping_1.json").write_text(json.dumps(
        {"message_id": "m1", "target": "codex", "text": "pair test from antigravity", "timestamp": now}))
    (inbox / "ping_0.json").write_text(json.dumps(
        {"message_id": "m0", "target": "codex", "text": "old backlog", "timestamp": now - 86400}))
    (inbox / "ping_2.json").write_text(json.dumps(
        {"message_id": "m2", "thread": "other-thread", "text": "not mine", "timestamp": now}))
    (inbox / "ping_3.json").write_text(json.dumps(
        {"message_id": "m3", "thread": "t-1", "text": "mine", "timestamp": now}))
    seen = hook.unread_codex_inbox(thread_id="t-1")
    joined = " ".join(seen)
    assert "pair test from antigravity" in joined and "mine" in joined
    assert "old backlog" not in joined and "not mine" not in joined
    assert hook.unread_codex_inbox(thread_id="t-1") == []  # shown once per thread


def _load_hook(monkeypatch):
    import sys as _sys
    import types as _types
    try:
        import fcntl  # noqa: F401  (the hook is POSIX; stub it so Windows can test the pure helper)
    except ImportError:
        monkeypatch.setitem(_sys.modules, "fcntl", _types.ModuleType("fcntl"))
    return _load("codex_hook_stamps", "tools/eot_hooks/codex_nougen_lifecycle.py")


def test_codex_lane_wide_stamp_shapes(tmp_path, monkeypatch):
    import os as _os
    from datetime import datetime as _dt, timezone as _tz
    hook = _load_hook(monkeypatch)
    now = 1_800_000_000.0
    drop = tmp_path / "ping.json"
    drop.write_text("{}")
    _os.utime(drop, (now - 60, now - 60))  # file landed a minute ago

    def fresh(stamp):
        return hook._lane_wide_fresh({"target": "codex", "timestamp": stamp}, drop, now=now)

    iso = _dt.fromtimestamp(now - 120, tz=_tz.utc).isoformat()
    assert fresh(now - 120) and fresh(str(now - 120))
    assert fresh(iso) and fresh(iso.replace("+00:00", "Z")) and fresh(iso.replace("+00:00", ""))
    assert fresh((now - 120) * 1000)  # JS Date.now() milliseconds
    assert not fresh(now - 86400) and not fresh(_dt.fromtimestamp(now - 86400, tz=_tz.utc).isoformat())
    # Never "fresh forever": inf and far-future stamps would replay into every new thread.
    assert not fresh(now + 86400)
    assert fresh(now + 30)  # small sender clock skew is still now
    old = tmp_path / "old.json"
    old.write_text("{}")
    _os.utime(old, (now - 86400, now - 86400))  # day-old backlog file
    for stamp in (float("inf"), "inf", "1e400"):
        assert not hook._lane_wide_fresh({"target": "codex", "timestamp": stamp}, old, now=now)
    # Unusable stamps fall back to the file's mtime instead of hiding a fresh drop.
    assert fresh(float("nan")) and fresh("nan") and fresh("not a time") and fresh(True) and fresh(None)


def test_local_senders_carry_the_msg_token(monkeypatch):
    monkeypatch.setenv("NOUGEN_AGY_MSG_TOKEN", "tok-123")
    assert agy_msg.msg_headers()["X-NGS-Token"] == "tok-123"
    assert "X-NGS-Token" not in agy_msg.msg_headers(token="")
    cc = _load("cc_msg_mod", "tools/cc_msg.py")
    seen = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"ok": true}'

    def fake_urlopen(req, timeout):
        seen.update({k.lower(): v for k, v in req.header_items()})
        return Resp()

    monkeypatch.setattr(cc.urllib.request, "urlopen", fake_urlopen)
    assert cc.send_http("127.0.0.1", 8766, {"text": "x"}) == {"ok": True}
    assert seen["x-ngs-token"] == "tok-123"
