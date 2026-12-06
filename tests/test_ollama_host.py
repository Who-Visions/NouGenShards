"""Rule 0.2 regression: OLLAMA_HOST is a bind address, not a client target."""

import time
import urllib.error

import pytest

from nougen_shards import ollama_host
from nougen_shards.ollama_host import (
    DEFAULT_OLLAMA_PORT,
    api,
    autostart_enabled,
    candidate_ports,
    discover_ollama_url,
    ensure_ollama_url,
    resolve_ollama_url,
    sanitize_ollama_url,
)


@pytest.mark.parametrize("raw", ["0.0.0.0", "http://0.0.0.0", "0.0.0.0:11434", "::", "[::]", "*"])
def test_wildcard_binds_become_dialable(raw):
    """The exact class of value that raised WinError 10049 on 2026-08-05/06."""
    assert sanitize_ollama_url(raw) == f"http://127.0.0.1:{DEFAULT_OLLAMA_PORT}"


def test_empty_and_none_fall_back():
    assert sanitize_ollama_url(None) == f"http://127.0.0.1:{DEFAULT_OLLAMA_PORT}"
    assert sanitize_ollama_url("   ") == f"http://127.0.0.1:{DEFAULT_OLLAMA_PORT}"


def test_bind_shorthand_port_only():
    assert sanitize_ollama_url(":11500") == "http://127.0.0.1:11500"


def test_schemeless_host_gets_scheme_and_port():
    assert sanitize_ollama_url("localhost") == f"http://localhost:{DEFAULT_OLLAMA_PORT}"
    assert sanitize_ollama_url("192.0.2.16") == f"http://192.0.2.16:{DEFAULT_OLLAMA_PORT}"


def test_explicit_port_preserved():
    assert sanitize_ollama_url("http://192.0.2.16:9999") == "http://192.0.2.16:9999"


def test_cloud_url_passes_through_untouched():
    """The opposite case: https://ollama.com is a real client URL, don't force :11434."""
    assert sanitize_ollama_url("https://ollama.com") == "https://ollama.com"
    assert sanitize_ollama_url("https://ollama.com/") == "https://ollama.com"


def test_real_ipv6_literal_is_kept_bracketed():
    assert sanitize_ollama_url("http://[::1]:11434") == "http://[::1]:11434"


def test_no_naive_substring_replacement():
    """A path containing the wildcard text must not be rewritten (old bug)."""
    assert sanitize_ollama_url("http://10.0.0.0:11434") == "http://10.0.0.0:11434"


def test_resolution_order_prefers_explicit_override():
    env = {"NOUGEN_OLLAMA_URL": "http://10.0.0.5:1234", "OLLAMA_HOST": "0.0.0.0"}
    assert resolve_ollama_url(env=env) == "http://10.0.0.5:1234"


def test_resolution_sanitizes_inherited_bind_address():
    assert resolve_ollama_url(env={"OLLAMA_HOST": "0.0.0.0"}) == \
        f"http://127.0.0.1:{DEFAULT_OLLAMA_PORT}"


def test_resolution_falls_back_when_env_empty():
    assert resolve_ollama_url(env={}) == f"http://127.0.0.1:{DEFAULT_OLLAMA_PORT}"


def test_api_join_is_single_slashed():
    base = "http://127.0.0.1:11434"
    assert api("/api/tags", base=base) == f"{base}/api/tags"
    assert api("api/tags", base=base) == f"{base}/api/tags"


# --- live-port discovery + cold-start (dream lane, 2026-08-07) -------------------

def test_candidate_ports_are_env_resolvable(monkeypatch):
    monkeypatch.setenv("NOUGEN_OLLAMA_PORTS", "11500, 11501 ;11500")
    assert candidate_ports() == (11500, 11501)


def test_candidate_ports_lead_with_env_port_then_constants(monkeypatch):
    monkeypatch.delenv("NOUGEN_OLLAMA_PORTS", raising=False)
    monkeypatch.setenv("NOUGEN_OLLAMA_PORT", "11436")
    ports = candidate_ports()
    assert ports[0] == 11436
    assert DEFAULT_OLLAMA_PORT in ports


def test_discovery_finds_the_live_port_when_default_is_dead(monkeypatch):
    """The 2026-08-07 case: 11434 answered nothing, the daemon was on 11436."""
    monkeypatch.delenv("NOUGEN_OLLAMA_PORTS", raising=False)
    monkeypatch.delenv("NOUGEN_OLLAMA_PORT", raising=False)
    monkeypatch.setenv("OLLAMA_HOST", "0.0.0.0")  # portless bind -> pins 11434 without probing
    monkeypatch.setattr(ollama_host, "probe_url",
                        lambda url, timeout=None: url == "http://127.0.0.1:11436")
    assert discover_ollama_url() == "http://127.0.0.1:11436"


def test_discovery_returns_none_when_nothing_answers(monkeypatch):
    monkeypatch.setattr(ollama_host, "probe_url", lambda url, timeout=None: False)
    assert discover_ollama_url() is None


@pytest.mark.parametrize("raw,expected", [("0", False), ("false", False), ("off", False),
                                          ("1", True), ("yes", True), (None, True)])
def test_autostart_is_env_gated(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("NOUGEN_OLLAMA_AUTOSTART", raising=False)
    else:
        monkeypatch.setenv("NOUGEN_OLLAMA_AUTOSTART", raw)
    assert autostart_enabled() is expected


def test_ensure_does_not_spawn_when_daemon_already_live(monkeypatch):
    monkeypatch.setattr(ollama_host, "discover_ollama_url",
                        lambda **kw: "http://127.0.0.1:11436")
    monkeypatch.setattr(ollama_host.subprocess, "Popen",
                        lambda *a, **k: pytest.fail("must not ignite a live daemon"))
    assert ensure_ollama_url() == "http://127.0.0.1:11436"


def test_ensure_ignites_cold_daemon_then_returns_live_url(monkeypatch):
    spawned = []
    results = iter([None, "http://127.0.0.1:11436"])
    monkeypatch.setattr(ollama_host, "discover_ollama_url", lambda **kw: next(results, None))
    monkeypatch.setattr(ollama_host.subprocess, "Popen", lambda *a, **k: spawned.append(a[0]))
    monkeypatch.setattr(ollama_host.time, "sleep", lambda s: None)
    assert ensure_ollama_url(wait_s=10) == "http://127.0.0.1:11436"
    assert spawned and spawned[0][1] == "serve"


def test_ensure_degrades_instead_of_pretending(monkeypatch):
    """A genuinely dead lane returns None -- callers degrade honestly."""
    monkeypatch.setattr(ollama_host, "discover_ollama_url", lambda **kw: None)
    monkeypatch.setattr(ollama_host, "autostart_enabled", lambda: False)
    assert ensure_ollama_url() is None


# --- failed-probe memory (Blade, Dec 5 2026) --------------------------------
# A dead NOUGEN_OLLAMA_URL / ollama_url file pointed at port 9434 while the
# daemon lived on 11434. Each dial to the dead port cost 2.0s and the recall
# path repeated it (498 warnings in the node log). live_url must remember a
# failed probe so a known-dead URL is not re-dialed within a window.

class _FakeResponse:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


class _CountingUrlopen:
    """urlopen spy: counts dials; answers 200 only for URLs in ``live``."""

    def __init__(self, live=()):
        self.calls: list[str] = []
        self.live = set(live)

    def __call__(self, url, timeout=None):
        self.calls.append(url)
        if url.split("/api/tags")[0] in self.live:
            return _FakeResponse()
        raise urllib.error.URLError("connection refused")


@pytest.fixture
def dead_url_env(monkeypatch, tmp_path):
    """Env where every candidate URL is the same dead URL (port 9434)."""
    dead = "http://127.0.0.1:9434"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for k in ("NOUGEN_OLLAMA_URL", "NOUGEN_OLLAMA_HOST", "NOUGEN_OLLAMA_URL_FILE",
              "OLLAMA_PORT", "NOUGEN_OLLAMA_PORT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("OLLAMA_HOST", dead)
    monkeypatch.setenv("NOUGEN_OLLAMA_PORTS", "9434")
    ollama_host.forget_failed_probes()
    return dead


def test_live_url_does_not_redial_recently_failed_url(monkeypatch, dead_url_env):
    """(a) A URL that failed once is NOT re-dialed within the window."""
    dead = dead_url_env
    spy = _CountingUrlopen()
    monkeypatch.setattr("urllib.request.urlopen", spy)
    monkeypatch.setenv("NOUGEN_OLLAMA_FAILED_PROBE_TTL", "60")
    assert ollama_host.live_url(dead, timeout=1) == dead
    assert len(spy.calls) == 1  # one dial: discovery re-probed nothing
    assert ollama_host.live_url(dead, timeout=1) == dead
    assert len(spy.calls) == 1  # second recall dialed nothing at all


def test_failed_probe_is_retried_after_window(monkeypatch, dead_url_env):
    """(b) The same URL IS re-tried once the window expires."""
    dead = dead_url_env
    spy = _CountingUrlopen()
    monkeypatch.setattr("urllib.request.urlopen", spy)
    monkeypatch.setenv("NOUGEN_OLLAMA_FAILED_PROBE_TTL", "60")
    assert ollama_host.live_url(dead, timeout=1) == dead
    assert len(spy.calls) == 1
    # Age the failure past the window without sleeping.
    ollama_host._FAILED_PROBES[dead] = time.monotonic() - 61
    assert ollama_host.live_url(dead, timeout=1) == dead
    assert len(spy.calls) == 2


def test_failed_probe_ttl_env_is_honoured(monkeypatch, dead_url_env):
    """(b, real clock) A tiny TTL lets the re-dial happen after it lapses."""
    dead = dead_url_env
    spy = _CountingUrlopen()
    monkeypatch.setattr("urllib.request.urlopen", spy)
    monkeypatch.setenv("NOUGEN_OLLAMA_FAILED_PROBE_TTL", "0.2")
    assert ollama_host.live_url(dead, timeout=1) == dead
    assert ollama_host.live_url(dead, timeout=1) == dead
    assert len(spy.calls) == 1
    time.sleep(0.25)
    assert ollama_host.live_url(dead, timeout=1) == dead
    assert len(spy.calls) == 2


def test_successful_probe_clears_failure_memory(monkeypatch, dead_url_env):
    """(c) A successful probe clears the failure memory."""
    dead = dead_url_env
    spy = _CountingUrlopen()
    monkeypatch.setattr("urllib.request.urlopen", spy)
    monkeypatch.setenv("NOUGEN_OLLAMA_FAILED_PROBE_TTL", "60")
    assert ollama_host.probe_url(dead, timeout=1) is False
    assert dead in ollama_host._FAILED_PROBES
    assert ollama_host.probe_url(dead, timeout=1) is False
    assert len(spy.calls) == 1  # inside the window: no re-dial
    # Window expires and the daemon is back: the re-probe dials, succeeds,
    # and clears the entry -- so the next failure is a fresh observation.
    ollama_host._FAILED_PROBES[dead] = time.monotonic() - 61
    spy.live.add(dead)
    assert ollama_host.probe_url(dead, timeout=1) is True
    assert dead not in ollama_host._FAILED_PROBES
    spy.live.discard(dead)
    assert ollama_host.probe_url(dead, timeout=1) is False
    assert len(spy.calls) == 3


def test_failed_probe_ttl_resolves_env_then_default(monkeypatch):
    monkeypatch.delenv("NOUGEN_OLLAMA_FAILED_PROBE_TTL", raising=False)
    assert ollama_host.failed_probe_ttl() == ollama_host.DEFAULT_FAILED_PROBE_TTL_S
    monkeypatch.setenv("NOUGEN_OLLAMA_FAILED_PROBE_TTL", "120")
    assert ollama_host.failed_probe_ttl() == 120.0
    monkeypatch.setenv("NOUGEN_OLLAMA_FAILED_PROBE_TTL", "junk")
    assert ollama_host.failed_probe_ttl() == ollama_host.DEFAULT_FAILED_PROBE_TTL_S
    monkeypatch.setenv("NOUGEN_OLLAMA_FAILED_PROBE_TTL", "-5")
    assert ollama_host.failed_probe_ttl() == ollama_host.DEFAULT_FAILED_PROBE_TTL_S
    monkeypatch.setenv("NOUGEN_OLLAMA_FAILED_PROBE_TTL", "0")
    assert ollama_host.failed_probe_ttl() == 0.0


def test_failed_probe_ttl_zero_disables_memory(monkeypatch, dead_url_env):
    """TTL 0 restores the old behaviour: every call re-dials (incl. discovery)."""
    dead = dead_url_env
    spy = _CountingUrlopen()
    monkeypatch.setattr("urllib.request.urlopen", spy)
    monkeypatch.setenv("NOUGEN_OLLAMA_FAILED_PROBE_TTL", "0")
    assert ollama_host.live_url(dead, timeout=1) == dead
    assert len(spy.calls) == 2  # live_url probe + discovery re-probe
    assert ollama_host.live_url(dead, timeout=1) == dead
    assert len(spy.calls) == 4


def test_ensure_wait_loop_redials_after_a_boot_miss(monkeypatch):
    """A daemon still booting on the first post-spawn poll must be seen on the
    next poll, not masked by the failed-probe memory for a whole TTL."""
    url = "http://127.0.0.1:11436"
    calls = {"n": 0}

    class _Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(*a, **k):
        calls["n"] += 1
        if calls["n"] < 3:  # pre-spawn probe + first poll: still cold
            raise urllib.error.URLError("refused")
        return _Resp()

    ollama_host.forget_failed_probes()
    monkeypatch.setenv("NOUGEN_OLLAMA_FAILED_PROBE_TTL", "30")
    monkeypatch.setattr(ollama_host.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(ollama_host, "discover_ollama_url",
                        lambda **kw: url if ollama_host.probe_url(url) else None)
    monkeypatch.setattr(ollama_host.subprocess, "Popen", lambda *a, **k: None)
    monkeypatch.setattr(ollama_host.time, "sleep", lambda s: None)
    assert ensure_ollama_url(wait_s=10) == url
    ollama_host.forget_failed_probes()
