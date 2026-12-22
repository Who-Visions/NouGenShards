"""Functional tests for the remote MCP endpoint mounted at /mcp (app.py).

Drives real JSON-RPC over streamable HTTP through the token gate: auth
denials (header and query-param forms), initialize, tools/list, and a
capture -> recall round trip through the MCP tool surface. Skipped when the
node's web stack isn't installed - CI installs the full package so it runs
there.
"""
import os
import tempfile

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("gradio")
pytest.importorskip("mcp")

TEST_TOKEN = "test-mcp-token"

# app.py reads NGS_NODE_TOKEN and the vault location at import time, so the
# environment must be prepared before the module is first imported.
_tmp = tempfile.mkdtemp(prefix="ngs_mcp_endpoint_")
os.environ["NGS_NODE_TOKEN"] = TEST_TOKEN
os.environ["NOUGEN_HOME"] = _tmp
os.environ["NOUGEN_VAULT_DIR"] = os.path.join(_tmp, ".vault")

import app as node  # noqa: E402
import nougen_shards.core as core  # noqa: E402

MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}
AUTH = {"X-NGS-Token": TEST_TOKEN, **MCP_HEADERS}


def _rpc(method, params=None, id_=1):
    body = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        body["params"] = params
    return body


# The streamable-HTTP session manager's run() is once-per-process, so all
# tests share one lifespan-entered client (module scope) instead of the
# per-test clients the REST suite uses.
@pytest.fixture(scope="module")
def client(shared_mcp_client):
    from pathlib import Path
    vault = Path(tempfile.mkdtemp(prefix="ngs_mcp_vault_"))
    saved = (core.GLOBAL_DIR, core.get_db_path, node.NODE_TOKEN)
    core.GLOBAL_DIR = vault
    core.get_db_path = lambda index: vault / f"mcp_{index}.db"
    node.NODE_TOKEN = TEST_TOKEN
    core.init_db(1)
    try:
        yield shared_mcp_client  # lifespan entered once per process (conftest)
    finally:
        core.GLOBAL_DIR, core.get_db_path, node.NODE_TOKEN = saved


# --- auth gate ---------------------------------------------------------------

def test_mcp_denies_without_token(client):
    r = client.post("/mcp/", json=_rpc("tools/list"), headers=MCP_HEADERS)
    assert r.status_code == 401

    r = client.post("/mcp/", json=_rpc("tools/list"),
                    headers={**MCP_HEADERS, "X-NGS-Token": "wrong"})
    assert r.status_code == 401


def test_mcp_denies_when_unconfigured(client):
    saved = node.NODE_TOKEN
    node.NODE_TOKEN = None
    try:
        r = client.post("/mcp/", json=_rpc("tools/list"), headers=AUTH)
        assert r.status_code == 503
    finally:
        node.NODE_TOKEN = saved


def test_mcp_accepts_query_param_token(client):
    # The Claude app's connectors cannot set custom headers - the ?token=
    # query form is the mobile path and must be equivalent to the header.
    r = client.post(f"/mcp/?token={TEST_TOKEN}",
                    json=_rpc("tools/list"), headers=MCP_HEADERS)
    assert r.status_code == 200
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert "recall_memory" in names

    r = client.post("/mcp/?token=wrong", json=_rpc("tools/list"),
                    headers=MCP_HEADERS)
    assert r.status_code == 401


def test_http_registry_has_discovery_tools(client):
    """The mounted HTTP server, not the stdio registry, owns discovery."""
    import asyncio
    names = {tool.name for tool in asyncio.run(node.node_mcp.list_tools())}
    assert {"tool_search", "tool_describe", "tool_call"} <= names
    response = client.post("/mcp/", json=_rpc("tools/list"), headers=AUTH)
    assert response.status_code == 200
    listed = {tool["name"] for tool in response.json()["result"]["tools"]}
    assert {"tool_search", "tool_describe", "tool_call"} <= listed


def test_tenant_discovery_hides_owner_only_schemas(client, monkeypatch, tmp_path):
    from types import SimpleNamespace
    monkeypatch.setattr(node, "_resolve_tenant_credential", lambda token: SimpleNamespace(
        tenant_id="tenant-test" if token == "tenant-test-token" else "owner", vault_dir=tmp_path))
    tenant_headers = {**MCP_HEADERS, "X-NGS-Token": "tenant-test-token"}
    search = client.post("/mcp/", json=_rpc("tools/call", {
        "name": "tool_search", "arguments": {"query": "dav1d_exec"}}), headers=tenant_headers)
    assert search.status_code == 200
    assert "dav1d_exec" not in str(search.json())
    describe = client.post("/mcp/", json=_rpc("tools/call", {
        "name": "tool_describe", "arguments": {"name": "dav1d_exec"}}), headers=tenant_headers)
    assert describe.status_code == 200
    assert "inputSchema" not in str(describe.json())
    owner = client.post("/mcp/", json=_rpc("tools/call", {
        "name": "tool_describe", "arguments": {"name": "dav1d_exec"}}), headers=AUTH)
    assert owner.status_code == 200
    assert "inputSchema" in str(owner.json())


def test_mcp_accepts_dedicated_fleet_peer_token(client):
    peer_token = "dedicated-mcp-peer-token"
    saved = node.FLEET_PEER_TOKEN
    node.FLEET_PEER_TOKEN = peer_token
    try:
        r = client.post("/mcp/", json=_rpc("tools/list"),
                        headers={**MCP_HEADERS, "X-NGS-Token": peer_token})
        assert r.status_code == 200
    finally:
        node.FLEET_PEER_TOKEN = saved


# --- protocol ----------------------------------------------------------------

def test_mcp_initialize(client):
    r = client.post("/mcp/", headers=AUTH, json=_rpc("initialize", {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "0"},
    }))
    assert r.status_code == 200
    result = r.json()["result"]
    assert result["serverInfo"]["name"] == "NouGenShards"


def test_mcp_tool_surface_excludes_code_execution(client):
    """The invariant is what must NOT be on the wire, not the exact roster.

    An exact-set assertion here rotted twice in one day as legitimate memory
    tools landed (substrate_coverage, recall_window, shard_amend/retract/
    forget, vault_*). The security property is one-directional: the memory
    core must be present, and the stdio-only tools - remote code execution
    and container-filesystem recon - must never leak onto the network
    surface, no matter what else is added.
    """
    r = client.post("/mcp/", json=_rpc("tools/list"), headers=AUTH)
    assert r.status_code == 200
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert {"recall_memory", "capture_experience",
            "mark_utility", "node_status"} <= names
    forbidden = {"execute_sandboxed_code", "run_brain_scan", "run_brain_import"}
    leaked = forbidden & names
    assert not leaked, f"stdio-only tools leaked onto the network surface: {leaked}"
    assert "run_brain_scan" not in names


# --- tools -------------------------------------------------------------------

def _call_tool(client, name, arguments, id_=9):
    r = client.post("/mcp/", headers=AUTH, json=_rpc(
        "tools/call", {"name": name, "arguments": arguments}, id_=id_))
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    assert not result.get("isError"), result
    return result


def test_mcp_capture_then_recall_roundtrip(client):
    _call_tool(client, "capture_experience", {
        "title": "Remote MCP shard",
        "content": "Captured over the streamable HTTP connector end to end.",
    })
    result = _call_tool(client, "recall_memory",
                        {"query": "streamable connector", "limit": 5})
    text = "".join(c.get("text", "") for c in result["content"])
    assert "Remote MCP shard" in text


def test_mcp_node_status(client):
    result = _call_tool(client, "node_status", {})
    text = "".join(c.get("text", "") for c in result["content"])
    assert "ignited" in text


def test_mcp_search_and_alias_tools_return_no_coroutines(client):
    """Verify that offloaded tools and alias delegations never return unawaited coroutines."""
    import inspect
    # Test search alias directly via sync contract
    res_search = node.search_tool.fn("streamable connector", limit=1)
    assert not inspect.iscoroutine(res_search), "search_tool.fn returned a coroutine"
    assert isinstance(res_search, list)

    # Test via HTTP MCP endpoint
    result = _call_tool(client, "search", {"query": "streamable connector", "limit": 1})
    text = "".join(c.get("text", "") for c in result["content"])
    assert "<coroutine object" not in text
    assert not result.get("isError")


# --- newly advertised handlers (registered call paths) ------------------------

def test_mcp_control_plane_context_select_registered_call_path(client):
    result = _call_tool(client, "control_plane_context_select", {"query": "test query"})
    text = "".join(c.get("text", "") for c in result["content"])
    assert "graph-context-v1" in text
    assert "replay_hash" in text


def test_mcp_control_plane_pareto_route_registered_call_path(client):
    import json
    routes = [{
        "id": "r1", "quality": 0.9, "truth": 0.9, "latency_ms": 5,
        "cost_usd": 0.01, "robustness": 0.9, "memory_fidelity": 0.9, "safety_score": 0.99
    }]
    weights = {k: 1.0 for k in [
        "quality", "truth", "latency_ms", "cost_usd",
        "robustness", "memory_fidelity", "safety_score"
    ]}
    result = _call_tool(client, "control_plane_pareto_route", {
        "routes_json": json.dumps(routes),
        "policy_weights_json": json.dumps(weights),
    })
    text = "".join(c.get("text", "") for c in result["content"])
    assert json.loads(text)["chosen"] == "r1"


def test_mcp_control_plane_adherence_evaluate_registered_call_path(client):
    import json
    result = _call_tool(client, "control_plane_adherence_evaluate", {
        "declared_edges_json": json.dumps([["a", "b"]]),
        "observed_events_json": json.dumps([["a", "b"]]),
    })
    text = "".join(c.get("text", "") for c in result["content"])
    assert json.loads(text)["coverage"] == 1.0


def test_mcp_formal_verification_suite_registered_call_path(client):
    result = _call_tool(client, "formal_verification_suite", {})
    text = "".join(c.get("text", "") for c in result["content"])
    assert "information_dynamics_bounded_models_v1" in text


def test_mcp_arxiv_paper_empty_ref_validation_call_path(client):
    result = _call_tool(client, "arxiv_paper", {"ref": ""})
    text = "".join(c.get("text", "") for c in result["content"])
    assert "ref is required and cannot be empty" in text


def test_mcp_recall_window_start_end_aliases_and_phrases(client):
    """Connectors advertise start/end; the node only knew since/until, so the
    bounds were dropped and the newest shards came back with no era filter."""
    _call_tool(client, "capture_experience", {
        "title": "March era witness", "content": "lived in march",
        "original_timestamp": "2026-03-19T14:05:00Z",
    })
    _call_tool(client, "capture_experience", {
        "title": "November era witness", "content": "lived in november",
        "original_timestamp": "2026-11-02T10:00:00Z",
    })
    def titles(args):
        res = _call_tool(client, "recall_window", args)
        return "".join(c.get("text", "") for c in res["content"])
    # Phrase bounds resolve in `tz`; pinned to UTC here because the operator
    # shell may carry NOUGEN_TZ=America/New_York (March 1 would start 05:00Z).
    # Edge of the era, with the microseconds core.capture() really stamps:
    # a phrase-derived lower bound must not drop the first second of March.
    _call_tool(client, "capture_experience", {
        "title": "First-second witness", "content": "stamped at the stroke of march",
        "original_timestamp": "2026-03-01T00:00:00.123456Z",
    })
    march_only = titles({"start": "2026-03-01", "end": "2026-03-31", "limit": 10})
    assert "March era witness" in march_only and "November era witness" not in march_only
    assert "March era witness" in titles({"since": "2026-03", "until": "2026-03"})
    when = titles({"when": "march 2026", "tz": "UTC"})
    assert "March era witness" in when and "First-second witness" in when
    phrase = titles({"since": "march 2026", "until": "march 2026", "tz": "UTC"})
    assert "March era witness" in phrase and "First-second witness" in phrase
    assert "November era witness" not in phrase
    # A returned shard timestamp (fractional) is reusable as a bound.
    # (Bounds compare lexicographically, so pair fractional bounds with the
    # fractional-stamped shard; a bare "...00Z" stamp sorts after "...00.9Z".)
    frac = titles({"since": "2026-03-01T00:00:00.000000Z", "until": "2026-03-01T00:00:00.999999Z"})
    assert "First-second witness" in frac and "March era witness" not in frac
    # pure helpers
    assert node._era_bound("2026-03", None, start=True) == "2026-03"
    assert node._era_bound("2026-03-19T14:05:00.123456Z", None, start=True) == "2026-03-19T14:05:00.123456Z"
    assert node._era_bound("march 2026", "UTC", start=True) == "2026-03-01T00:00:00"
    assert node._era_bound("march 2026", "UTC", start=False) == "2026-03-31T23:59:59"
    assert node._exclusive_to_inclusive("2026-04-01T00:00:00Z") == "2026-03-31T23:59:59"
    assert node._inclusive_lower("2026-03-01T00:00:00Z") < "2026-03-01T00:00:00.000001Z"
