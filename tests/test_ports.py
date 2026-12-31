import importlib.util
import sys
from pathlib import Path

import pytest

from nougen_shards import live, ports

KEYS = ["NOUGEN_AGY_MSG_PORT", "NOUGEN_MSG_PORT", "NOUGEN_MESH_PORT",
        "NOUGEN_NODE_ALPHA_PORT", "NOUGEN_NODE_BETA_PORT"]


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for key in KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(ports, "_this_node", lambda: "alpha")


def test_fallbacks():
    assert (ports.msg_port(), ports.peer_msg_port("beta"), ports.mesh_port()) == (8766, 8766, 8765)


def test_own_node_setting_moves_only_this_machine(monkeypatch):
    monkeypatch.setenv("NOUGEN_NODE_ALPHA_PORT", "29463")
    assert ports.msg_port() == 29463
    assert ports.peer_msg_port("beta") == 8766


def test_listener_setting_does_not_leak_to_peers(monkeypatch):
    monkeypatch.setenv("NOUGEN_AGY_MSG_PORT", "29463")
    assert ports.msg_port() == 29463
    assert ports.peer_msg_port("beta") == 8766


def test_local_probe_list_swaps_moved_ports(monkeypatch):
    monkeypatch.setenv("NOUGEN_AGY_MSG_PORT", "29463")
    monkeypatch.setenv("NOUGEN_MESH_PORT", "29473")
    assert live._local_ports([22, 8765, 8766]) == [22, 29473, 29463]


@pytest.mark.parametrize("bad", ["65536", "0", "\u00b2", "abc"])
def test_invalid_settings_fall_back(monkeypatch, bad):
    monkeypatch.setenv("NOUGEN_AGY_MSG_PORT", bad)
    monkeypatch.setenv("NOUGEN_MESH_PORT", bad)
    assert (ports.msg_port(), ports.mesh_port()) == (8766, 8765)


def test_one_node_setting_moves_listener_and_client(monkeypatch):
    monkeypatch.setenv("NOUGEN_NODE_ALPHA_PORT", "29463")
    assert ports.configured_msg_port() == ports.msg_port() == 29463


def test_remote_host_keeps_standard_ports(monkeypatch):
    monkeypatch.setenv("NOUGEN_AGY_MSG_PORT", "29463")
    assert live._default_ports("10.0.0.9") == live.STANDARD_PORTS
    assert 29463 in live._default_ports("127.0.0.1")


def test_listener_starts_without_the_package(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "tools" / "nougenmsg_node.py"
    spec = importlib.util.spec_from_file_location("node_under_test", path)
    node = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(node)
    monkeypatch.setitem(sys.modules, "nougen_shards.ports", None)  # import raises
    monkeypatch.setenv("NOUGEN_AGY_MSG_PORT", "29999")
    assert node.resolve_port() == (29999, "env")


def test_shared_setting_moves_every_machine_and_a_node_setting_wins(monkeypatch):
    monkeypatch.setenv("NOUGEN_MSG_PORT", "29463")
    assert (ports.msg_port(), ports.peer_msg_port("beta")) == (29463, 29463)
    monkeypatch.setenv("NOUGEN_NODE_BETA_PORT", "29473")
    assert (ports.msg_port(), ports.peer_msg_port("beta")) == (29463, 29473)
