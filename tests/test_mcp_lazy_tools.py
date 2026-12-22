import asyncio
import json

from nougen_shards.mcp_host_scope import HostScopedMCP, load_scopes
from nougen_shards.mcp_lazy_tools import LazyToolsMCP

ALL_TOOLS = ["tool_search", "tool_describe", "recall_memory", "nougenmsg", "shard_forget", "vault_put", "dav1d_exec"]


class FakeMCP:
    def __init__(self):
        self.seen = []

    async def __call__(self, scope, receive, send):
        msg = json.loads((await receive())["body"])
        self.seen.append(msg)

        def answer(m):
            if m["method"] == "tools/list":
                return {"jsonrpc": "2.0", "id": m["id"], "result": {"tools": [{"name": n} for n in ALL_TOOLS]}}
            return {"jsonrpc": "2.0", "id": m["id"], "result": {"called": m["params"]["name"],
                                                                "args": m["params"].get("arguments")}}

        out = json.dumps([answer(m) for m in msg] if isinstance(msg, list) else answer(msg)).encode()
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(out)).encode())]})
        await send({"type": "http.response.body", "body": out})


def call(app, host, payload):
    scope = {"type": "http", "method": "POST", "headers": [(b"host", host.encode())]}
    got = {}

    async def receive():
        return {"type": "http.request", "body": json.dumps(payload).encode(), "more_body": False}

    async def send(event):
        if event["type"] == "http.response.start":
            got["headers"] = dict(event["headers"])
        else:
            got["body"] = event["body"]

    asyncio.run(app(scope, receive, send))
    assert int(got["headers"][b"content-length"]) == len(got["body"])
    return json.loads(got["body"])


def make(pinned=(), scoped=False):
    inner = FakeMCP()
    scopes = load_scopes({"NOUGEN_MCP_MSG_HOSTS": "lazy.example.test"}) if scoped else {}
    return LazyToolsMCP(HostScopedMCP(inner, scopes, open_hosts=()), hosts=["lazy.example.test"], pinned=pinned), inner


def lst(i=1):
    return {"jsonrpc": "2.0", "id": i, "method": "tools/list"}


def tcall(name, arguments=None, i=2):
    p = {"name": name} if arguments is None else {"name": name, "arguments": arguments}
    return {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": p}


def test_lazy_host_lists_discovery_tools_plus_virtual_tool_call():
    app, _ = make()
    names = [t["name"] for t in call(app, "lazy.example.test", lst())["result"]["tools"]]
    assert names == ["tool_search", "tool_describe", "tool_call"]


def test_pinned_tools_stay_listed():
    app, _ = make(pinned=["recall_memory"])
    names = [t["name"] for t in call(app, "lazy.example.test", lst())["result"]["tools"]]
    assert names == ["tool_search", "tool_describe", "recall_memory", "tool_call"]


def test_other_hosts_pass_through_untouched():
    app, _ = make()
    names = [t["name"] for t in call(app, "full.example.test", lst())["result"]["tools"]]
    assert names == ALL_TOOLS


def test_tool_call_is_rewritten_into_the_plain_call():
    app, inner = make()
    res = call(app, "lazy.example.test", tcall("tool_call", {"name": "recall_memory", "arguments": {"query": "x"}}))
    assert res["result"] == {"called": "recall_memory", "args": {"query": "x"}}
    assert inner.seen[0]["params"] == {"name": "recall_memory", "arguments": {"query": "x"}}


def test_tool_call_cannot_widen_a_scoped_host():
    app, inner = make(scoped=True)
    res = call(app, "lazy.example.test", tcall("tool_call", {"name": "shard_forget", "arguments": {}}))
    assert res["error"]["code"] == -32601 and "shard_forget" in res["error"]["message"]
    assert inner.seen == []


def test_tool_call_on_scoped_host_still_allows_scoped_tool():
    app, _ = make(scoped=True)
    res = call(app, "lazy.example.test", tcall("tool_call", {"name": "nougenmsg", "arguments": {}}))
    assert res["result"]["called"] == "nougenmsg"


def test_tool_call_refuses_recursion_and_bad_input():
    app, inner = make()
    for bad in ({"name": "tool_call"}, {"name": "tool_search"}, {"name": ""}, {}, {"name": "x", "arguments": [1]}):
        res = call(app, "lazy.example.test", tcall("tool_call", bad))
        assert res["error"]["code"] == -32602, bad
    assert inner.seen == []


def test_missing_arguments_default_to_empty_object():
    app, inner = make()
    call(app, "lazy.example.test", tcall("tool_call", {"name": "recall_memory"}))
    assert inner.seen[0]["params"]["arguments"] == {}


def test_direct_calls_to_unlisted_tools_still_work():
    app, inner = make()
    res = call(app, "lazy.example.test", tcall("recall_memory", {"query": "x"}))
    assert res["result"]["called"] == "recall_memory" and len(inner.seen) == 1


def test_batch_is_rewritten_per_message():
    app, inner = make()
    res = call(app, "lazy.example.test", [lst(1), tcall("tool_call", {"name": "recall_memory"}, 2)])
    assert [t["name"] for t in res[0]["result"]["tools"]][-1] == "tool_call"
    assert res[1]["result"]["called"] == "recall_memory"


def test_no_lazy_hosts_means_full_passthrough():
    inner = FakeMCP()
    app = LazyToolsMCP(inner, hosts=[], pinned=[])
    names = [t["name"] for t in call(app, "lazy.example.test", lst())["result"]["tools"]]
    assert names == ALL_TOOLS


def test_tenant_gate_checks_rewritten_name_and_keeps_discovery(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    import app as node

    monkeypatch.setattr(node.tenants, "credentials_configured", lambda _token: True)
    monkeypatch.setattr(node, "_resolve_tenant_credential", lambda token: SimpleNamespace(
        tenant_id="tenant-test" if token == "tenant" else "owner", vault_dir=tmp_path))
    inner = FakeMCP()
    wrapped = node._TokenGatedMCP(LazyToolsMCP(inner, hosts=["lazy.example.test"]))
    client = TestClient(wrapped)
    headers = {"host": "lazy.example.test", "x-ngs-token": "tenant"}
    listed = client.post("/", json=lst(), headers=headers)
    assert listed.status_code == 200
    names = {tool["name"] for tool in listed.json()["result"]["tools"]}
    assert {"tool_search", "tool_describe", "tool_call"} <= names
    allowed = client.post("/", json=tcall("tool_call", {"name": "recall_memory"}), headers=headers)
    assert allowed.status_code == 200 and allowed.json()["result"]["called"] == "recall_memory"
    forbidden = client.post("/", json=tcall("tool_call", {"name": "dav1d_exec"}), headers=headers)
    assert forbidden.status_code == 403
    owner = client.post("/", json=tcall("tool_call", {"name": "dav1d_exec"}),
                        headers={**headers, "x-ngs-token": "owner"})
    assert owner.status_code == 200 and owner.json()["result"]["called"] == "dav1d_exec"
