"""cc_msg's default sender resolves from this node at call time, never a baked-in identity."""

import importlib.util
import pathlib


_TOOL = pathlib.Path(__file__).resolve().parent.parent / "tools" / "cc_msg.py"


def _load():
    spec = importlib.util.spec_from_file_location("cc_msg_under_test", _TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_default_sender_follows_node_env(monkeypatch):
    monkeypatch.setenv("NOUGEN_NODE", "probe-node-xyz")
    assert _load().default_sender() == "probe-node-xyz"


def test_msg_token_uses_shared_lookup_and_leaves_sys_path_alone(monkeypatch):
    import sys

    from nougen_shards import agy_msg

    mod = _load()
    monkeypatch.delenv("NOUGEN_AGY_MSG_TOKEN", raising=False)
    monkeypatch.setattr(agy_msg, "msg_token", lambda: "shared-tok")
    before = list(sys.path)
    for _ in range(3):
        assert mod._msg_token() == "shared-tok"
    assert sys.path == before


def test_default_sender_is_not_the_old_hardcoded_identity(monkeypatch):
    for var in ("NOUGEN_NODE", "NOUGEN_NODE_NAME", "NOUGEN_MACHINE"):
        monkeypatch.delenv(var, raising=False)
    assert _load().default_sender() != "Apollo-AGY"


def test_default_sender_falls_back_without_raising(monkeypatch):
    mod = _load()
    import builtins

    real_import = builtins.__import__

    def boom(name, *a, **k):
        if name == "nougen_shards.locator":
            raise ImportError("simulated")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", boom)
    assert mod.default_sender() == "unknown"
