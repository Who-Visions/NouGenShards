"""Live delivery relevance triage: pure status is not pushed into a session.

The Kaedra gate decides whether a message may reach a live session. Triage
decides whether one that may is worth interrupting for. It is opt-in per call
(`triage=True`, which only nougenmsg_node passes), fails open, never touches
user-verified messages, and leaves the inbox file alone.
"""
import importlib
import io
import json
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))

APPROVE = {"verdict": "APPROVE", "ok": True, "reason_code": "ok", "detail": "", "policy_version": "t"}


def _fresh_module(monkeypatch):
    monkeypatch.setenv("KAEDRA_GATEWAY_TOKEN", "test-token")
    monkeypatch.delenv("KAEDRA_SYSTEM_OVERRIDE", raising=False)
    monkeypatch.delenv("NOUGEN_TRIAGE", raising=False)
    sys.modules.pop("_agy_live_delivery", None)
    return importlib.import_module("_agy_live_delivery")


def _gated(monkeypatch, mod, verdict):
    delivered = []
    monkeypatch.setattr(mod, "classify_with_kaedra", lambda t: dict(APPROVE))
    monkeypatch.setattr(mod, "verify_user_origin", lambda *a, **k: "peer")
    monkeypatch.setattr(mod, "relevance_triage", lambda t: verdict)
    monkeypatch.setattr(mod, "deliver_to_live_sessions", lambda t, s: delivered.append(t) or {"s": {"delivered": True}})
    return delivered


def _answer(monkeypatch, mod, body=None, exc=None):
    def fake_urlopen(req, timeout=None):
        if exc:
            raise exc
        return io.BytesIO(json.dumps(body).encode())
    monkeypatch.setattr(mod.urllib.request, "urlopen", fake_urlopen)


def test_drop_verdict_is_not_delivered_but_stays_approved(monkeypatch, tmp_path):
    mod = _fresh_module(monkeypatch)
    log = tmp_path / "drops.jsonl"
    monkeypatch.setenv("NOUGEN_TRIAGE_LOG", str(log))
    delivered = _gated(monkeypatch, mod, "DROP")
    out = mod.gate_and_deliver("loop receipt, nothing asked", "peer", message_id="m1", triage=True)
    assert delivered == []
    assert out["kaedra_approved"] is True and out["triage"] == "drop" and out["live_delivery"] == {}
    assert json.loads(log.read_text().strip())["text"] == "loop receipt, nothing asked"


def test_keep_verdict_is_delivered(monkeypatch):
    mod = _fresh_module(monkeypatch)
    delivered = _gated(monkeypatch, mod, "KEEP")
    out = mod.gate_and_deliver("please review PR 5", "peer", message_id="m2", triage=True)
    assert delivered == ["please review PR 5"] and "triage" not in out


def test_triage_is_off_unless_the_caller_asks(monkeypatch):
    mod = _fresh_module(monkeypatch)
    delivered = _gated(monkeypatch, mod, "DROP")
    mod.gate_and_deliver("relay leg body", "relay-watch:x", message_id="m3")
    assert delivered == ["relay leg body"]


def test_user_verified_is_never_triaged(monkeypatch):
    mod = _fresh_module(monkeypatch)
    delivered = _gated(monkeypatch, mod, "DROP")
    out = mod.gate_and_deliver("owner words", "owner", message_id="m4", origin_status="user_verified", triage=True)
    assert delivered == ["owner words"] and out["origin"] == "user_verified"


def test_triage_reads_the_model_answer(monkeypatch):
    mod = _fresh_module(monkeypatch)
    _answer(monkeypatch, mod, {"response": " drop\n"})
    assert mod.relevance_triage("status") == "DROP"
    _answer(monkeypatch, mod, {"response": "KEEP"})
    assert mod.relevance_triage("ask") == "KEEP"


def test_triage_fails_open(monkeypatch):
    mod = _fresh_module(monkeypatch)
    _answer(monkeypatch, mod, exc=OSError("ollama down"))
    assert mod.relevance_triage("anything") == "KEEP"
    _answer(monkeypatch, mod, {"response": "maybe"})
    assert mod.relevance_triage("anything") == "KEEP"
    _answer(monkeypatch, mod, {})
    assert mod.relevance_triage("anything") == "KEEP"


def test_env_switch_turns_triage_off(monkeypatch):
    mod = _fresh_module(monkeypatch)
    _answer(monkeypatch, mod, {"response": "DROP"})
    monkeypatch.setenv("NOUGEN_TRIAGE", "0")
    assert mod.relevance_triage("status") == "KEEP"


def test_long_messages_are_kept_without_asking_the_model(monkeypatch):
    mod = _fresh_module(monkeypatch)
    calls = []
    monkeypatch.setattr(mod.urllib.request, "urlopen", lambda *a, **k: calls.append(1))
    long_text = ("status line. " * 200) + "Please review PR 123 and unblock the release."
    assert len(long_text) > mod.TRIAGE_MAX_CHARS
    assert mod.relevance_triage(long_text) == "KEEP" and calls == []


def test_settings_are_read_per_call_not_at_import(monkeypatch):
    mod = _fresh_module(monkeypatch)
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["url"], seen["timeout"], seen["model"] = req.full_url, timeout, json.loads(req.data)["model"]
        return io.BytesIO(json.dumps({"response": "KEEP"}).encode())

    monkeypatch.setattr(mod.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("NOUGEN_TRIAGE_MODEL", "other:model")
    monkeypatch.setenv("NOUGEN_TRIAGE_URL", "http://127.0.0.1:1/x")
    monkeypatch.setenv("NOUGEN_TRIAGE_TIMEOUT_S", "2.5")
    mod.relevance_triage("hello")
    assert seen == {"url": "http://127.0.0.1:1/x", "timeout": 2.5, "model": "other:model"}


def test_timeout_default_allows_a_loaded_box_and_model_stays_resident(monkeypatch):
    mod = _fresh_module(monkeypatch)
    monkeypatch.delenv("NOUGEN_TRIAGE_TIMEOUT_S", raising=False)
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["timeout"], seen["keep_alive"] = timeout, json.loads(req.data)["keep_alive"]
        return io.BytesIO(json.dumps({"response": "DROP"}).encode())

    monkeypatch.setattr(mod.urllib.request, "urlopen", fake_urlopen)
    assert mod.relevance_triage("status") == "DROP"
    assert seen["timeout"] >= 15 and seen["keep_alive"] == "30m"


def test_triage_url_follows_this_machines_model_server(monkeypatch):
    mod = _fresh_module(monkeypatch)
    monkeypatch.delenv("NOUGEN_TRIAGE_URL", raising=False)
    monkeypatch.setenv("NOUGEN_OLLAMA_URL", "http://127.0.0.1:6634/")
    assert mod._triage_url() == "http://127.0.0.1:6634/api/generate"
    monkeypatch.delenv("NOUGEN_OLLAMA_URL")
    assert mod._triage_url() == "http://127.0.0.1:11434/api/generate"
