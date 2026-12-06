"""Suite-wide safety rails.

The secrets vault used to resolve to a CWD-relative `.nougen_vault`, so tests
happened to get an empty throwaway directory and nobody noticed they were never
isolated on purpose. Once resolution became deterministic (`~/.nougen/secrets`),
five tests started reading the operator's REAL vault -- `doctor` found live API
keys and "empty vault" assertions failed against 41 real secrets.

The accident was doing the isolating. This makes it explicit: every test gets its
own empty secrets vault, so no test can read, mutate, or leak real credentials.
A test that wants a specific location can still set the env var itself.
"""
import gc
import os
import tempfile

import pytest

from nougen_shards import core, keymaker

# The read-only connection pool keeps SQLite handles open across calls. On
# Windows an open handle blocks deleting the file, so every test fixture that
# yields from a TemporaryDirectory failed teardown with WinError 32/267. Module
# fixtures tear down before conftest ones, so a conftest fixture would close the
# pool too late; closing it inside cleanup runs at the right moment everywhere.
_tempdir_cleanup = tempfile.TemporaryDirectory.cleanup


def _cleanup_closing_pool(self):
    core.close_readonly_pool()
    gc.collect()  # unreferenced sqlite3 connections close only when collected
    _tempdir_cleanup(self)


tempfile.TemporaryDirectory.cleanup = _cleanup_closing_pool


def _dpapi_usable() -> bool:
    try:
        keymaker._dpapi_call("CryptProtectData", b"probe")
        return True
    except OSError:
        return False


# Sandboxed or service shells on Windows get ERROR_ACCESS_DENIED from DPAPI
# even though the code path is fine. Swap in a reversible stand-in only there,
# so the keymaker logic stays covered instead of failing on the host.
_DPAPI_FAKE = os.name == "nt" and not _dpapi_usable()


def _fake_dpapi_call(func_name, data):
    # Real blobs start with _DPAPI_MAGIC and the read path detects layers by it.
    magic = keymaker._DPAPI_MAGIC
    if func_name == "CryptProtectData":
        return magic + bytes(b ^ 0x5A for b in data)
    if not data.startswith(magic):
        raise OSError(f"{func_name} failed (DPAPI)")
    return bytes(b ^ 0x5A for b in data[len(magic):])


@pytest.fixture(autouse=True)
def isolated_vector_sidecar(tmp_path_factory, monkeypatch):
    """Vector matrices a test builds must never land in the real ~/.nougen/cache."""
    monkeypatch.setenv("NOUGEN_VECTOR_SIDECAR_DIR", str(tmp_path_factory.mktemp("vector-sidecar")))


@pytest.fixture(autouse=True)
def isolated_recall_budget(tmp_path_factory, monkeypatch):
    """Learned recall-hook budget samples must never land in the real ~/.nougen/state,
    and one test's samples must never change another test's budget."""
    monkeypatch.setenv("NOUGEN_RECALL_HOOK_BUDGET_STATE",
                       str(tmp_path_factory.mktemp("recall-budget") / "recall_hook_budget.json"))


@pytest.fixture(autouse=True)
def isolated_recall_metrics(tmp_path_factory, monkeypatch):
    """Recall hit-rate events a test triggers must never land in the real ~/.nougen/metrics
    (2026-11-29: gate runs wrote 102 fake recalls into the live baseline)."""
    monkeypatch.setenv("NOUGEN_METRICS_DIR", str(tmp_path_factory.mktemp("recall-metrics")))


@pytest.fixture(autouse=True)
def dpapi_stand_in(monkeypatch):
    """Returns ``apply(module)`` so tests that reload keymaker can re-patch it."""
    def apply(module):
        if _DPAPI_FAKE:
            monkeypatch.setattr(module, "_dpapi_call", _fake_dpapi_call)
        return module

    apply(keymaker)
    return apply


@pytest.fixture(autouse=True)
def isolated_secrets_vault(tmp_path_factory, monkeypatch):
    vault = tmp_path_factory.mktemp("secrets_vault")
    monkeypatch.setenv(keymaker.ENV_SECRETS_VAULT, str(vault))
    # keymaker binds VAULT_DIR/DB_PATH at import time, so patch the live module
    # too -- tests that never reimport it would otherwise keep the real paths.
    monkeypatch.setattr(keymaker, "VAULT_DIR", vault, raising=False)
    monkeypatch.setattr(keymaker, "DB_PATH", vault / keymaker.DB_FILENAME, raising=False)
    monkeypatch.setattr(keymaker, "CSV_PATH", vault / "shards_secrets.csv", raising=False)
    monkeypatch.setattr(keymaker, "SECRETS_JSON_DIR", vault / "service_accounts",
                        raising=False)
    # Probe-chain discovery (resolve_secrets_store) deliberately looks BEYOND
    # the configured store -- that is its job in production, and it is exactly
    # what would carry a test past this isolation boundary into the operator's
    # real vault. Force it off; tests that are ABOUT the probe chain re-enable
    # it against a fabricated home (see test_vault_discovery.py).
    monkeypatch.setenv(keymaker.ENV_VAULT_PROBE, "0")
    # Isolate tenant registry so tests do not pick up host ~/.nougen/tenants.json
    monkeypatch.setenv("NOUGEN_TENANTS_FILE", str(vault / "nonexistent_tenants.json"))
    yield vault


@pytest.fixture(autouse=True)
def no_network_embed_at_capture(monkeypatch):
    """Keep `capture()` hermetic.

    `core.capture()` now embeds at write time (see HARDENING.md section 2), which
    is correct in production and wrong in a unit test: it turns every capture into
    a live ollama round-trip, so the suite becomes slow, network-dependent, and
    non-deterministic depending on whether a daemon happens to be up.

    Default it off for tests. A test that is specifically about embed-at-capture
    opts back in with `monkeypatch.setenv("NOUGEN_EMBED_AT_CAPTURE", "1")` and
    stubs the embedder, which is what the tests in test_audit_fixes.py do.
    """
    monkeypatch.setenv("NOUGEN_EMBED_AT_CAPTURE", "0")


@pytest.fixture(autouse=True)
def isolate_vram_gate(monkeypatch):
    """Isolate `NOUGEN_VRAM_GATE` so host environment settings do not bypass or leak into tests.

    `vram_gate.check_vram()` checks `PYTEST_CURRENT_TEST` to bypass the VRAM check
    unless `NOUGEN_VRAM_GATE=1` is explicitly set in the host environment. If the host
    has `NOUGEN_VRAM_GATE=1` set, unit tests checking unmeasured models fail.
    Default it to 0 for all tests unless a test explicitly monkeypatches it.
    """
    monkeypatch.setenv("NOUGEN_VRAM_GATE", "0")



class _HomePath:
    """`os.path` for one module, with `~` pointing at a throwaway home."""

    def __init__(self, real, home):
        self._real = real
        self._home = str(home)

    def expanduser(self, path):
        path = os.fspath(path)
        if path == "~" or path.startswith("~/") or path.startswith("~" + os.sep):
            return self._home + path[1:]
        return self._real.expanduser(path)

    def __getattr__(self, name):
        return getattr(self._real, name)


class _HomeOs:
    """`os` for one module: everything real except `path.expanduser`."""

    def __init__(self, real, home):
        self._real = real
        self.path = _HomePath(real.path, home)

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.fixture(autouse=True)
def isolated_msg_home(tmp_path_factory, monkeypatch):
    """Keep NouGenMsg's `~/...` writes out of the operator's real inboxes.

    `nougen_shards.nougenmsg` resolves its inboxes inline with
    `os.path.expanduser("~/...")`: ~/.nougen/agy_inbox, ~/.gemini/config/inbox,
    ~/.codex/inbox, the claude inbox and the session registry. A test that
    mocks only the transport still reaches `_drop_model_reply` ->
    `ping_antigravity`, which wrote real inbox files. On 2026-09-14 the
    shell-injection fixtures (sender `ollama:model"; rm -rf /`) landed in the
    live agy and Antigravity inboxes, where hooks surfaced them to live sessions.

    Scoped to that module on purpose. Redirecting HOME suite-wide would break
    the tests that shell out to git, and patching the global `os.path` would
    reach every module. Tests that patch `nougenmsg.os.path.expanduser`
    themselves still win.
    """
    import os as real_os
    from nougen_shards import nougenmsg
    home = tmp_path_factory.mktemp("msg_home")
    # NOUGEN_ROOT is honoured first by nougenmsg._home(); the host's real
    # runtime root must not override the throwaway home during tests.
    monkeypatch.delenv("NOUGEN_ROOT", raising=False)
    monkeypatch.setattr(nougenmsg, "os", _HomeOs(real_os, home))
    # Files are not the only way out. ping_antigravity also sends the payload to
    # every live session socket (/tmp/agy-socks/*.sock) or the Windows named
    # pipe, and the session on the other end writes it into the real inbox. On
    # 2026-11-17 that is how `ollama:model"; rm -rf /` and "OR Key missing"
    # kept reaching live sessions during test runs, with the files isolated.
    socks = home / "agy-socks"
    socks.mkdir(exist_ok=True)
    monkeypatch.setenv("NOUGEN_AGY_SOCK_DIR", str(socks))
    monkeypatch.setenv("NOUGEN_AGY_PIPE", r"\\.\pipe\LOCAL\nougen-tests-no-listener")
    yield home


@pytest.fixture(autouse=True)
def _fleet_hosts_fixture(monkeypatch):
    """Fleet names are local config, not code; tests read a fixture map so
    they neither depend on nor touch the developer's ~/.nougen/fleet_hosts.json."""
    from pathlib import Path
    monkeypatch.setenv("NOUGEN_FLEET_HOSTS_FILE", str(Path(__file__).parent / "fixtures" / "fleet_hosts.json"))


@pytest.fixture(autouse=True)
def _target_resolver_isolation(monkeypatch, tmp_path):
    """The '@name' resolver reads live data: keep tests off the network (no reachability
    probe), off the operator's presence file, and off a table cached by another test.
    A test of the probe or the cache sets these itself."""
    monkeypatch.setenv("NOUGEN_MSG_RESOLVE_PROBE", "0")
    monkeypatch.setenv("NOUGEN_MSG_RESOLVE_TTL_S", "0")
    monkeypatch.setenv("NOUGEN_LANE_PRESENCE_FILE", str(tmp_path / "lane_presence.json"))


@pytest.fixture(autouse=True)
def _context_call_isolation(monkeypatch, tmp_path):
    """The per-prompt context call reaches for the fleet gateway, writes receipts and
    can restart a node. Keep tests off the gateway, out of ~/.nougen and away from any
    supervisor; a test of those paths opts back in itself."""
    monkeypatch.setenv("NOUGEN_RECALL_HOOK_GATEWAY", "0")
    monkeypatch.setenv("NOUGEN_CONTEXT_CALL_REPAIR", "0")
    monkeypatch.setenv("NOUGEN_CONTEXT_CALL_DIR", str(tmp_path / "context_call"))


@pytest.fixture(scope="session")
def shared_mcp_client():
    """The one lifespan-entered node client for the whole process.

    ``StreamableHTTPSessionManager.run()`` may run once per instance, and the
    node builds one instance at import, so every module that drives ``/mcp``
    through the real app shares this client and swaps ``core.GLOBAL_DIR`` /
    ``node.NODE_TOKEN`` around it at module scope (tool handlers and the token
    gate read both at call time).
    """
    import tempfile
    from pathlib import Path
    from fastapi.testclient import TestClient
    import app as node
    from nougen_shards import core

    import os as _os
    import threading as _threading
    import time as _time

    vault = Path(tempfile.mkdtemp(prefix="ngs_shared_mcp_vault_"))
    saved = (core.GLOBAL_DIR, core.get_db_path)
    # The lifespan now outlives one module, so none of the node's background
    # loops may keep running against whatever GLOBAL_DIR a later module swaps
    # in: no recall warm-up, no listener self-check. The boot-quarantine pass
    # is awaited below so it finishes against the throwaway vault.
    quiet = {"NOUGEN_WARMUP": "0", "NOUGEN_LISTENER_SELFCHECK_S": "0"}
    saved_env = {k: _os.environ.get(k) for k in quiet}
    _os.environ.update(quiet)
    core.GLOBAL_DIR = vault
    core.get_db_path = lambda index: vault / f"mcp_{index}.db"
    core.init_db(1)
    client = TestClient(node.app)
    try:
        client.__enter__()  # lifespan runs against the throwaway vault
        deadline = _time.monotonic() + 30
        while _time.monotonic() < deadline and any(
                t.name.startswith("nougen-") and t.is_alive() for t in _threading.enumerate()):
            _time.sleep(0.05)
    finally:
        # Hand the process-wide vault back right away: the client stays open
        # for the whole session, but every other module must see its own
        # GLOBAL_DIR, not this one.
        core.GLOBAL_DIR, core.get_db_path = saved
        for k, v in saved_env.items():
            if v is None:
                _os.environ.pop(k, None)
            else:
                _os.environ[k] = v
    try:
        yield client
    finally:
        client.__exit__(None, None, None)


@pytest.fixture(autouse=True)
def _no_claude_ping_dedupe(monkeypatch):
    """Ping dedupe writes a ledger beside the real Claude inbox; tests that
    need it opt in with their own tmp inbox and NOUGEN_PING_DEDUPE_S."""
    monkeypatch.setenv("NOUGEN_PING_DEDUPE_S", "0")
