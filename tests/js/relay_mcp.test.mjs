// Run: node --test tests/js/relay_mcp.test.mjs
// relay.nougenai.com/mcp: the relay_* tools as a streamable-HTTP MCP server,
// forwarded to a faked fleet connector over the FLEET binding.
import { test } from "node:test";
import assert from "node:assert/strict";

const { default: worker } = await import("../../workers/relay/worker.js");
const { negotiateVersion, isRelayTool, MCP_VERSIONS } = await import("../../workers/relay/mcp.js");

const GOOD = "Bearer good-token";
const FLEET_TOOLS = [
  { name: "fleet_whoami", inputSchema: { type: "object" } },
  { name: "relay_latest", inputSchema: { type: "object" }, annotations: { readOnlyHint: true } },
  { name: "relay_create", inputSchema: { type: "object", required: ["goal", "message"] }, annotations: { readOnlyHint: false } },
  { name: "shards_recall", inputSchema: { type: "object" } },
  { name: "relay_ack", inputSchema: { type: "object" } },
];

// A fake fleet connector: checks the bearer it was handed, answers tools/list and tools/call.
function fakeFleet({ sse = false } = {}) {
  const calls = [];
  return {
    calls,
    async fetch(req) {
      const body = await req.json();
      calls.push({ url: req.url, auth: req.headers.get("authorization"), key: req.headers.get("x-api-key"), body });
      const okAuth = req.headers.get("authorization") === GOOD || req.headers.get("x-api-key") === "ngk_good";
      if (!okAuth) return new Response('{"error":"unauthorized"}', { status: 401 });
      let reply;
      if (body.method === "tools/list") reply = { jsonrpc: "2.0", id: body.id, result: { tools: FLEET_TOOLS } };
      else if (body.method === "tools/call") reply = { jsonrpc: "2.0", id: body.id, result: { content: [{ type: "text", text: `ran ${body.params.name}` }] } };
      else reply = { jsonrpc: "2.0", id: body.id, error: { code: -32601, message: "nope" } };
      if (sse) return new Response(`event: message\ndata: ${JSON.stringify(reply)}\n\n`, { headers: { "content-type": "text/event-stream" } });
      return new Response(JSON.stringify(reply), { headers: { "content-type": "application/json" } });
    },
  };
}

const envWith = (fleet, extra = {}) => ({ FLEET: fleet, RELAY_HOST_SUFFIX: "", RELAY: { idFromName: (n) => n, get: () => { throw new Error("tunnel must not be used for /mcp"); } }, ...extra });
const post = (body, headers = { authorization: GOOD }, url = "https://relay.nougenai.com/mcp") =>
  new Request(url, { method: "POST", headers: { "content-type": "application/json", accept: "application/json, text/event-stream", ...headers }, body: JSON.stringify(body) });

test("bare MCP GET provides a node route and relay tools pointer", async () => {
  const env = envWith(fakeFleet());
  for (const path of ["/mcp", "/MCP"]) {
    const url = `https://relay.nougenai.com${path}`;
    const response = await worker.fetch(new Request(url, { headers: { accept: "application/json" } }), env);
    assert.equal(response.status, 200);
    const body = await response.json();
    assert.equal(body.node_mcp_url, "https://relay.nougenai.com/n/<node-id>/mcp");
    assert.match(body.message, /relay_\*/);
    const html = await worker.fetch(new Request(url, { headers: { accept: "text/html" } }), env);
    assert.equal(html.status, 200);
    assert.match(html.headers.get("content-type"), /text\/html/);
  }
  assert.equal((await worker.fetch(post({ jsonrpc: "2.0", id: 1, method: "ping" }, { authorization: GOOD }, "https://relay.nougenai.com/MCP"), env)).status, 200);
  // A client probing for an SSE stream on the bare path gets 405 (POST only), not the JSON pointer.
  const sse = await worker.fetch(new Request("https://relay.nougenai.com/mcp", { headers: { accept: "text/event-stream" } }), env);
  assert.equal(sse.status, 405);
  assert.equal(sse.headers.get("allow"), "POST");
});

test("initialize negotiates a version and names the server", async () => {
  const env = envWith(fakeFleet());
  const r = await worker.fetch(post({ jsonrpc: "2.0", id: 1, method: "initialize", params: { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "t", version: "0" } } }), env);
  assert.equal(r.status, 200);
  const j = await r.json();
  assert.equal(j.result.protocolVersion, "2025-06-18");
  assert.equal(j.result.serverInfo.name, "nougen-relay");
  assert.ok(j.result.capabilities.tools);
});

test("tools/list returns only relay_* tools, discovered from the fleet connector", async () => {
  const fleet = fakeFleet();
  const r = await worker.fetch(post({ jsonrpc: "2.0", id: 2, method: "tools/list" }), envWith(fleet));
  const names = (await r.json()).result.tools.map((t) => t.name);
  assert.deepEqual(names, ["relay_latest", "relay_create", "relay_ack"]);
  assert.equal(fleet.calls[0].auth, GOOD, "caller's bearer is passed through");
  assert.equal(new URL(fleet.calls[0].url).pathname, "/mcp");
});

test("tools/call forwards relay tools and refuses everything else", async () => {
  const fleet = fakeFleet();
  const env = envWith(fleet);
  const a = await (await worker.fetch(post({ jsonrpc: "2.0", id: 3, method: "tools/call", params: { name: "relay_latest", arguments: {} } }), env)).json();
  assert.equal(a.id, 3);
  assert.equal(a.result.content[0].text, "ran relay_latest");
  const b = await (await worker.fetch(post({ jsonrpc: "2.0", id: 4, method: "tools/call", params: { name: "shards_recall", arguments: { query: "x" } } }), env)).json();
  assert.equal(b.error.code, -32602);
  assert.equal(fleet.calls.length, 1, "a non-relay tool never reaches the fleet connector");
});

test("SSE replies from upstream are unwrapped to JSON", async () => {
  const r = await worker.fetch(post({ jsonrpc: "2.0", id: "s", method: "tools/call", params: { name: "relay_ack", arguments: { id: "x".repeat(12) } } }), envWith(fakeFleet({ sse: true })));
  assert.match(r.headers.get("content-type"), /application\/json/);
  assert.equal((await r.json()).result.content[0].text, "ran relay_ack");
});

test("no credentials or rejected credentials give a 401 that points at OAuth metadata", async () => {
  const env = envWith(fakeFleet());
  const none = await worker.fetch(post({ jsonrpc: "2.0", id: 1, method: "tools/list" }, {}), env);
  assert.equal(none.status, 401);
  assert.match(none.headers.get("www-authenticate"), /resource_metadata="https:\/\/relay\.nougenai\.com\/\.well-known\/oauth-protected-resource\/mcp"/);
  const bad = await worker.fetch(post({ jsonrpc: "2.0", id: 1, method: "initialize", params: {} }, { authorization: "Bearer wrong" }), env);
  assert.equal(bad.status, 401);
  const md = await (await worker.fetch(new Request("https://relay.nougenai.com/.well-known/oauth-protected-resource/mcp"), env)).json();
  assert.equal(md.resource, "https://relay.nougenai.com/mcp");
  assert.deepEqual(md.authorization_servers, ["https://shards.nougenai.com"]);
});

test("x-api-key app keys pass through", async () => {
  const fleet = fakeFleet();
  const r = await worker.fetch(post({ jsonrpc: "2.0", id: 9, method: "tools/list" }, { "x-api-key": "ngk_good" }), envWith(fleet));
  assert.equal(r.status, 200);
  assert.equal(fleet.calls[0].key, "ngk_good");
});

test("notifications get 202, batches answer per id, ping works, GET gives help", async () => {
  const env = envWith(fakeFleet());
  const n = await worker.fetch(post({ jsonrpc: "2.0", method: "notifications/initialized" }), env);
  assert.equal(n.status, 202);
  const batch = await (await worker.fetch(post([{ jsonrpc: "2.0", id: 1, method: "ping" }, { jsonrpc: "2.0", method: "notifications/initialized" }, { jsonrpc: "2.0", id: 2, method: "bogus" }]), env)).json();
  assert.equal(batch.length, 2);
  assert.deepEqual(batch[0].result, {});
  assert.equal(batch[1].error.code, -32601);
  const g = await worker.fetch(new Request("https://relay.nougenai.com/mcp"), env);
  assert.equal(g.status, 200);
  const bad = await worker.fetch(new Request("https://relay.nougenai.com/mcp", { method: "POST", headers: { authorization: GOOD }, body: "{" }), env);
  assert.equal(bad.status, 400);
});

test("upstream down is a clean JSON-RPC error, not a crash", async () => {
  const env = envWith({ fetch: async () => { throw new Error("boom"); } });
  const j = await (await worker.fetch(post({ jsonrpc: "2.0", id: 5, method: "tools/list" }), env)).json();
  assert.equal(j.error.code, -32603);
  assert.match(j.error.message, /unreachable/);
  const none = await (await worker.fetch(post({ jsonrpc: "2.0", id: 6, method: "tools/list" }), { RELAY_HOST_SUFFIX: "" })).json();
  assert.match(none.error.message, /not wired/);
});

test("a node's own host still tunnels /mcp to that node", async () => {
  let forwarded = null;
  const env = envWith(fakeFleet(), {
    RELAY_HOST_SUFFIX: ".nougenai.com",
    RELAY: { idFromName: (n) => n, get: (id) => ({ fetch: async (req) => { forwarded = { id, path: new URL(req.url).searchParams.get("path") }; return new Response("node"); } }) },
  });
  const r = await worker.fetch(post({ jsonrpc: "2.0", id: 1, method: "tools/list" }, { authorization: GOOD }, "https://alice.nougenai.com/mcp"), env);
  assert.equal(await r.text(), "node");
  assert.deepEqual(forwarded, { id: "alice", path: "/mcp" });
  // And /n/<id>/mcp on the relay host (production: no host suffix) is still the tunnel.
  await worker.fetch(post({}, { authorization: GOOD }, "https://relay.nougenai.com/n/bob/mcp"), { ...env, RELAY_HOST_SUFFIX: "" });
  assert.deepEqual(forwarded, { id: "bob", path: "/mcp" });
});

test("version negotiation and tool filter", () => {
  assert.equal(negotiateVersion(undefined), MCP_VERSIONS[0]);
  assert.equal(negotiateVersion("2025-07-01"), "2025-06-18");
  assert.equal(negotiateVersion("junk"), MCP_VERSIONS[0]);
  assert.ok(isRelayTool("relay_open"));
  assert.ok(!isRelayTool("relayx"));
  assert.ok(!isRelayTool("shards_recall"));
});
