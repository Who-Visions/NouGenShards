"""cc_msg sends node-scoped lane targets (blade:codex) to that node's host, not localhost."""

import importlib.util
import pathlib

_TOOL = pathlib.Path(__file__).resolve().parent.parent / "tools" / "cc_msg.py"
NODES = {"blade": "10.0.0.2", "phoebus": "10.0.0.3"}


def _load():
    spec = importlib.util.spec_from_file_location("cc_msg_route_under_test", _TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_bare_node_resolves_to_its_host():
    assert _load().resolve_route("@blade", NODES) == ("10.0.0.2", "blade", "")


def test_node_scoped_lane_goes_to_the_node_host():
    assert _load().resolve_route("blade:codex", NODES) == ("10.0.0.2", "blade", "codex")


def test_node_scoped_model_lane_keeps_the_whole_model_suffix():
    assert _load().resolve_route("phoebus:ollama:gemma4:31b", NODES) == (
        "10.0.0.3", "phoebus", "ollama:gemma4:31b")


def test_model_lane_is_local_not_a_node():
    host, node, lane = _load().resolve_route("ollama:gemma4", NODES)
    assert (host, node, lane) == ("127.0.0.1", "", "ollama:gemma4")


def test_plain_lanes_stay_local():
    for lane in ("codex", "antigravity", "openrouter", "claude-app", "all"):
        assert _load().resolve_route(lane, NODES) == ("127.0.0.1", "", lane)


def test_unknown_node_prefix_falls_back_local():
    assert _load().resolve_route("mars:codex", NODES)[0] == "127.0.0.1"
