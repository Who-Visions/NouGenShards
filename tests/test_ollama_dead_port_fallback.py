"""An explicit OLLAMA_HOST port that nothing answers on must not pin callers to it.

blade 2026-11-30: Windows excluded-port ranges moved on reboot, the daemon came
back on another port, and the callers that trusted OLLAMA_HOST's explicit port
kept dialing a dead socket (embeddings silently degraded to keyword-only).
"""
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from nougen_shards import agents, darwin_gate, embedding_backfill, ollama_host


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Daemon(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = json.dumps({"models": [{"name": "live-model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_a):
        pass


@pytest.fixture
def live_port(monkeypatch, tmp_path):
    srv = HTTPServer(("127.0.0.1", 0), _Daemon)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    # the default published-URL file lives under the home dir: isolate it from the real one
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    dead = _free_port()
    for k in ("NOUGEN_OLLAMA_URL", "NOUGEN_OLLAMA_HOST", "NOUGEN_OLLAMA_URL_FILE", "OLLAMA_PORT",
              "NOUGEN_OLLAMA_PORT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("OLLAMA_HOST", f"http://127.0.0.1:{dead}")
    monkeypatch.setenv("NOUGEN_OLLAMA_PORTS", str(port))
    yield port, dead
    srv.shutdown()


def test_live_url_falls_back_from_dead_port(live_port):
    port, dead = live_port
    assert ollama_host.live_url(f"http://127.0.0.1:{dead}", timeout=1) == f"http://127.0.0.1:{port}"


def test_live_url_keeps_url_when_nothing_answers(monkeypatch, live_port):
    _port, dead = live_port
    monkeypatch.setenv("NOUGEN_OLLAMA_PORTS", str(_free_port()))
    assert ollama_host.live_url(f"http://127.0.0.1:{dead}", timeout=1) == f"http://127.0.0.1:{dead}"


def test_live_url_uses_published_url_file(monkeypatch, tmp_path, live_port):
    port, dead = live_port
    f = tmp_path / "ollama_url"
    f.write_text(f"http://127.0.0.1:{port}\n", encoding="utf-8")
    monkeypatch.setenv("NOUGEN_OLLAMA_PORTS", str(_free_port()))
    monkeypatch.setenv("NOUGEN_OLLAMA_URL_FILE", str(f))
    assert ollama_host.live_url(f"http://127.0.0.1:{dead}", timeout=1) == f"http://127.0.0.1:{port}"


def test_embedding_backfill_probes_past_dead_explicit_port(live_port):
    port, _dead = live_port
    embedding_backfill.ollama_host.cache_clear()
    try:
        assert embedding_backfill.ollama_host() == f"http://127.0.0.1:{port}"
    finally:
        embedding_backfill.ollama_host.cache_clear()


def test_agents_live_host_probes_past_dead_port(monkeypatch, live_port):
    port, dead = live_port
    monkeypatch.setattr(agents, "OLLAMA_HOST", f"http://127.0.0.1:{dead}")
    assert agents.live_ollama_host() == f"http://127.0.0.1:{port}"


def test_darwin_gate_residents_reach_moved_daemon(monkeypatch, live_port):
    port, dead = live_port
    monkeypatch.setattr(darwin_gate, "OLLAMA_HOST", f"http://127.0.0.1:{dead}")
    assert darwin_gate._ollama_residents() == [{"name": "live-model"}]


def test_embedding_backfill_prefers_nougen_ollama_url(monkeypatch, live_port):
    port, _dead = live_port
    monkeypatch.setenv("OLLAMA_HOST", "0.0.0.0")
    monkeypatch.setenv("NOUGEN_OLLAMA_URL", f"http://127.0.0.1:{port}")
    embedding_backfill.ollama_host.cache_clear()
    try:
        assert embedding_backfill.ollama_host() == f"http://127.0.0.1:{port}"
    finally:
        embedding_backfill.ollama_host.cache_clear()


def test_none_provider_expires_and_recovers(monkeypatch, live_port):
    from nougen_shards import embed_providers
    monkeypatch.setattr(embed_providers, "_RESOLVED", None)
    monkeypatch.setattr(embed_providers, "_ollama_reachable", lambda *a, **k: False)
    monkeypatch.setattr(embed_providers, "onnx_deps_present", lambda: False)
    monkeypatch.delenv("NOUGEN_EMBED_PROVIDER", raising=False)
    monkeypatch.setenv("NOUGEN_EMBED_NONE_TTL_S", "0")
    assert embed_providers.resolve()[0] == "none"
    monkeypatch.setattr(embed_providers, "_ollama_reachable", lambda *a, **k: True)
    assert embed_providers.resolve()[0] == "ollama"  # recovered without a restart


def test_ollama_host_reprobes_after_ttl(monkeypatch, live_port):
    port, dead = live_port
    monkeypatch.delenv("NOUGEN_OLLAMA_URL", raising=False)
    monkeypatch.delenv("NOUGEN_OLLAMA_HOST", raising=False)
    monkeypatch.setenv("NOUGEN_OLLAMA_HOST_TTL_S", "0")
    monkeypatch.setenv("OLLAMA_HOST", f"http://127.0.0.1:{dead}")
    embedding_backfill.ollama_host.cache_clear()
    try:
        assert embedding_backfill.ollama_host() == f"http://127.0.0.1:{port}"
        # the daemon "moves": the env now points at a different live URL, TTL=0 forces a re-probe
        monkeypatch.setenv("NOUGEN_OLLAMA_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("OLLAMA_HOST", f"http://127.0.0.1:{dead}")
        assert embedding_backfill.ollama_host() == f"http://127.0.0.1:{port}"
        monkeypatch.setenv("NOUGEN_OLLAMA_HOST_TTL_S", "3600")
        monkeypatch.setenv("NOUGEN_OLLAMA_URL", f"http://127.0.0.1:{dead}")
        assert embedding_backfill.ollama_host() == f"http://127.0.0.1:{port}"  # inside TTL: cached
    finally:
        embedding_backfill.ollama_host.cache_clear()


def test_default_published_file_used_when_env_unset(live_port, tmp_path, monkeypatch):
    """A process the node launcher did not start has no NOUGEN_OLLAMA_URL_FILE: the default file must still be read."""
    port, dead = live_port
    monkeypatch.delenv("NOUGEN_OLLAMA_PORTS", raising=False)   # the live port is NOT in the probe list
    state = tmp_path / ".nougen" / "state"
    state.mkdir(parents=True)
    (state / "ollama_url").write_text(f"http://127.0.0.1:{port}", encoding="utf-8")
    assert ollama_host.live_url(f"http://127.0.0.1:{dead}", timeout=1.5) == f"http://127.0.0.1:{port}"
    assert ollama_host.discover_ollama_url(timeout=1.5) == f"http://127.0.0.1:{port}"

