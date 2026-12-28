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
