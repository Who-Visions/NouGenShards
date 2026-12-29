"""Over the concurrency cap, /search answers from the fast local lane at once (200, X-NouGen-Busy)
instead of queueing behind full recalls until every caller misses the deadline (WhoArt 2026-11-13)."""
import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("gradio")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _client(monkeypatch, seen):
    import app as node
    from fastapi.testclient import TestClient
    from nougen_shards import core
    monkeypatch.setattr(node, "NODE_TOKEN", "tok")

    def fake_fed(query, limit=3, sweep_report=None, **kw):
        seen.append(core.FAST_LOCAL.get())
        return []
    monkeypatch.setattr(node, "federated_retrieve", fake_fed)
    return node, TestClient(node.app, raise_server_exceptions=False)


def test_admitted_search_runs_full_recall(monkeypatch):
    seen = []
    node, c = _client(monkeypatch, seen)
    r = c.post("/search", json={"query": "x", "limit": 3}, headers={"X-NGS-Token": "tok"})
    assert r.status_code == 200 and "X-NouGen-Busy" not in r.headers
    assert seen == [False]


def test_saturated_search_is_served_fast_not_queued(monkeypatch):
    seen = []
    node, c = _client(monkeypatch, seen)
    monkeypatch.setenv("NOUGEN_SEARCH_QUEUE_S", "0")
    held = 0
    while node._SEARCH_SLOTS.acquire(blocking=False):
        held += 1
    try:
        r = c.post("/search", json={"query": "x", "limit": 3}, headers={"X-NGS-Token": "tok"})
    finally:
        for _ in range(held):
            node._SEARCH_SLOTS.release()
    assert r.status_code == 200 and r.headers.get("X-NouGen-Busy") == "1"
    assert seen == [True]


def test_slot_is_released_after_each_search(monkeypatch):
    seen = []
    node, c = _client(monkeypatch, seen)
    for _ in range(10):
        c.post("/search", json={"query": "x"}, headers={"X-NGS-Token": "tok"})
    assert seen == [False] * 10


def test_overflow_search_disables_fuzzy(monkeypatch):
    fuzzy_seen = []
    node, c = _client(monkeypatch, [])
    from nougen_shards import core

    def fake_fed(query, limit=3, sweep_report=None, **kw):
        fuzzy_seen.append(core.NO_FUZZY.get())
        return []
    monkeypatch.setattr(node, "federated_retrieve", fake_fed)
    monkeypatch.setenv("NOUGEN_SEARCH_QUEUE_S", "0")
    held = 0
    while node._SEARCH_SLOTS.acquire(blocking=False):
        held += 1
    try:
        c.post("/search", json={"query": "x", "fuzzy": True}, headers={"X-NGS-Token": "tok"})
    finally:
        for _ in range(held):
            node._SEARCH_SLOTS.release()
    assert fuzzy_seen == [True]


def test_slot_held_until_straggler_lane_finishes(monkeypatch):
    import concurrent.futures
    import time
    node, c = _client(monkeypatch, [])
    gate = concurrent.futures.Future()

    def fake_fed(query, limit=3, sweep_report=None, lane_futures=None, **kw):
        lane_futures.append(gate)  # a lane still running past the deadline
        return []
    monkeypatch.setattr(node, "federated_retrieve", fake_fed)
    monkeypatch.setenv("NOUGEN_SEARCH_CONCURRENCY", "1")
    # Fresh one-slot semaphore so the test is isolated from other tests' state.
    import threading
    monkeypatch.setattr(node, "_SEARCH_SLOTS", threading.BoundedSemaphore(1))
    c.post("/search", json={"query": "x"}, headers={"X-NGS-Token": "tok"})
    # Request returned, but the lane is still running: the slot must still be taken.
    assert node._SEARCH_SLOTS.acquire(blocking=False) is False
    gate.set_result([])
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if node._SEARCH_SLOTS.acquire(blocking=False):
            node._SEARCH_SLOTS.release()
            break
        time.sleep(0.02)
    else:
        raise AssertionError("slot never released after lane finished")


def test_v1_recall_local_and_federated_respect_hard_guard(monkeypatch):
    from dataclasses import dataclass
    from nougen_shards import core

    @dataclass
    class _FakeRecallResult:
        query: str
        hits: list
        federation_fanout_count: int
        scope: str

    node, c = _client(monkeypatch, [])
    monkeypatch.setenv("NOUGEN_RECALL_MEMORY_GUARD", "1")
    monkeypatch.setenv("NOUGEN_RECALL_MAX_INFLIGHT", "1")
    monkeypatch.setenv("NOUGEN_RECALL_MAX_WAITING", "0")
    monkeypatch.setenv("NOUGEN_RECALL_WAIT_S", "0")
    core.reset_search_admission()

    class _FakeSvc:
        def __init__(self, **kw):
            pass

        async def recall(self, query, limit, corr_id):
            return _FakeRecallResult(query=query, hits=[], federation_fanout_count=0, scope="federated")

    monkeypatch.setattr(node, "_federation_v1", lambda: (lambda: [], lambda **kw: None, _FakeSvc))

    gate = core.search_admission()
    try:
        gate.enter()
        try:
            r_local = c.post("/v1/recall", json={"query": "x", "limit": 3, "scope": "local"},
                             headers={"X-NGS-Token": "tok"})
            r_fed = c.post("/v1/recall", json={"query": "x", "limit": 3, "scope": "federated"},
                           headers={"X-NGS-Token": "tok"})
        finally:
            gate.leave()
        assert r_local.status_code == 503
        assert r_local.headers.get("X-NouGen-Busy") == "hard"
        assert "Retry-After" in r_local.headers
        assert r_fed.status_code == 503
        assert r_fed.headers.get("X-NouGen-Busy") == "hard"

        r_ok = c.post("/v1/recall", json={"query": "x", "limit": 3, "scope": "federated"},
                      headers={"X-NGS-Token": "tok"})
        assert r_ok.status_code == 200
        assert r_ok.json()["scope"] == "federated"
    finally:
        core.reset_search_admission()


def test_mcp_recall_tools_respect_hard_guard(monkeypatch):
    from nougen_shards import core, mcp as mcp_mod

    monkeypatch.setenv("NOUGEN_RECALL_MEMORY_GUARD", "1")
    monkeypatch.setenv("NOUGEN_RECALL_MAX_INFLIGHT", "1")
    monkeypatch.setenv("NOUGEN_RECALL_MAX_WAITING", "0")
    monkeypatch.setenv("NOUGEN_RECALL_WAIT_S", "0")
    core.reset_search_admission()

    gate = core.search_admission()
    try:
        gate.enter()
        try:
            for out in (
                mcp_mod.recall_memory("x"),
                mcp_mod.recall_window(when="today"),
                mcp_mod.recall_layered("x"),
                mcp_mod.recall_related(1),
            ):
                assert out.startswith("Recall busy:"), out
        finally:
            gate.leave()
    finally:
        core.reset_search_admission()


def test_mcp_recall_memory_holds_admission_until_straggler_lane_finishes(monkeypatch):
    import concurrent.futures
    import time
    from nougen_shards import core, mcp as mcp_mod

    monkeypatch.setenv("NOUGEN_RECALL_MEMORY_GUARD", "1")
    monkeypatch.setenv("NOUGEN_RECALL_MAX_INFLIGHT", "1")
    monkeypatch.setenv("NOUGEN_RECALL_MAX_WAITING", "0")
    monkeypatch.setenv("NOUGEN_RECALL_WAIT_S", "0")
    core.reset_search_admission()

    straggler = concurrent.futures.Future()

    def fake_fed(query, limit=3, sweep_report=None, lane_futures=None, **kw):
        if lane_futures is not None:
            lane_futures.append(straggler)
        return []

    monkeypatch.setattr(mcp_mod, "federated_retrieve", fake_fed)

    try:
        out = mcp_mod.recall_memory("x")
        assert out == "No relevant shards found in the memory substrate."
        # Straggler lane still running: admission slot must still be held.
        assert mcp_mod.recall_memory("y").startswith("Recall busy:")

        straggler.set_result([])
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if not mcp_mod.recall_memory("z").startswith("Recall busy:"):
                break
            time.sleep(0.02)
        else:
            raise AssertionError("MCP admission slot never released after straggler finished")
    finally:
        if not straggler.done():
            straggler.set_result([])
        core.reset_search_admission()


def _hold_every_slot(node):
    held = 0
    while node._SEARCH_SLOTS.acquire(blocking=False):
        held += 1
    return held


def test_fast_search_does_not_wait_for_a_full_recall_slot(monkeypatch):
    """A fast caller runs no vector lane and no remote vaults, so it must not queue for the slot a
    full recall holds: with one slot, every prompt's fast recall waited out the whole queue window."""
    import time
    fuzzy_seen, seen = [], []
    node, c = _client(monkeypatch, seen)
    from nougen_shards import core

    def fake_fed(query, limit=3, sweep_report=None, **kw):
        seen.append(core.FAST_LOCAL.get())
        fuzzy_seen.append(core.NO_FUZZY.get())
        return []
    monkeypatch.setattr(node, "federated_retrieve", fake_fed)
    monkeypatch.setenv("NOUGEN_SEARCH_QUEUE_S", "5")
    held = _hold_every_slot(node)
    try:
        started = time.monotonic()
        r = c.post("/search", json={"query": "x", "fast": True}, headers={"X-NGS-Token": "tok"})
        waited = time.monotonic() - started
    finally:
        for _ in range(held):
            node._SEARCH_SLOTS.release()
    assert r.status_code == 200 and "X-NouGen-Busy" not in r.headers
    assert waited < 4, f"fast search queued {waited:.1f}s behind a full recall"
    assert seen == [True]
    assert fuzzy_seen == [True]  # fuzzy table scans are still shed while the node is full


def test_fast_search_takes_no_slot(monkeypatch):
    import threading
    free_during = []
    node, c = _client(monkeypatch, [])
    monkeypatch.setattr(node, "_SEARCH_SLOTS", threading.BoundedSemaphore(1))

    def fake_fed(query, limit=3, sweep_report=None, **kw):
        got = node._SEARCH_SLOTS.acquire(blocking=False)
        free_during.append(got)
        if got:
            node._SEARCH_SLOTS.release()
        return []
    monkeypatch.setattr(node, "federated_retrieve", fake_fed)
    c.post("/search", json={"query": "x", "fast": True}, headers={"X-NGS-Token": "tok"})
    assert free_during == [True]


def test_node_recall_is_not_scoped_to_the_server_working_directory(monkeypatch):
    """core.retrieve reads a domain from the CWD and then searches twice (scoped and whole brain).
    A server's CWD says nothing about the caller, so node recall asks for the whole brain once."""
    domains = []
    node, c = _client(monkeypatch, [])

    def fake_fed(query, limit=3, domain_key=None, **kw):
        domains.append(domain_key)
        return []
    monkeypatch.setattr(node, "federated_retrieve", fake_fed)
    c.post("/search", json={"query": "x"}, headers={"X-NGS-Token": "tok"})
    node.recall_memory.fn("x")
    assert domains == ["*", "*"]


def test_only_so_many_fast_searches_may_fuzzy_scan(monkeypatch):
    """Fast callers never queue, so without their own cap a burst would stack one full-table fuzzy
    scan per caller. The slot is held until the lanes it started have really finished."""
    import concurrent.futures
    import threading
    import time
    node, c = _client(monkeypatch, [])
    from nougen_shards import core
    monkeypatch.setattr(node, "_FAST_FUZZY_SLOTS", threading.BoundedSemaphore(1))
    straggler = concurrent.futures.Future()
    no_fuzzy = []

    def fake_fed(query, limit=3, lane_futures=None, **kw):
        no_fuzzy.append(core.NO_FUZZY.get())
        if len(no_fuzzy) == 1:
            lane_futures.append(straggler)
        return []
    monkeypatch.setattr(node, "federated_retrieve", fake_fed)

    def ask():
        return c.post("/search", json={"query": "x", "fast": True}, headers={"X-NGS-Token": "tok"})

    try:
        assert ask().status_code == 200
        assert ask().status_code == 200
        assert no_fuzzy == [False, True]  # the first still has a lane running
    finally:
        straggler.set_result([])
    for _ in range(100):
        if node._FAST_FUZZY_SLOTS.acquire(blocking=False):
            node._FAST_FUZZY_SLOTS.release()
            break
        time.sleep(0.02)
    ask()
    assert no_fuzzy[-1] is False
