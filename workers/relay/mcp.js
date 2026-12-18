// NouGen Relay MCP: relay.nougenai.com/mcp as a real streamable-HTTP MCP server.
//
// The relay host used to be only a tunnel, so an MCP client (Meta Muse, ChatGPT,
// Claude) pointed at relay.nougenai.com/mcp got a 404 and called it "not a full MCP".
// This module answers MCP itself and serves the relay baton tools.
//
// It does not reimplement the relay registry. The relay_* tools already live in the
// fleet connector (nougen-fleet-mcp, GitHub-backed registry on Who-Visions/NouGenRelay).
// This front door:
//   - speaks MCP locally: initialize, server/discover, ping, notifications, tools/list,
//     tools/call, and empty resources/prompts lists;
//   - lists only the relay_* tools, discovered at runtime from the fleet connector's own
//     tools/list (schemas and annotations come straight from the source, no copy here);
//   - forwards each relay_* tools/call to the fleet connector over the FLEET service
//     binding (FLEET_MCP_URL as a fallback), carrying the caller's own credentials, so
//     the fleet connector decides who may read and who may write exactly as it does at
//     shards.nougenai.com/mcp. No new secret lives here.
//
// Auth a client presents here (passed through unchanged):
//   Authorization: Bearer <fleet OAuth access token>   (OAuth: discovery below points at the fleet issuer)
//   Authorization: Bearer ngk_...  or  x-api-key: ngk_... (app key from the fleet /connect/apps page)
//   Authorization: Bearer <static fleet key>            (server-side clients)
//
// Replies are plain JSON (streamable HTTP allows it), so nothing is held open and the
// tunnel's 30 s request cap and buffering never touch MCP traffic.

export const MCP_PATH = "/mcp";
export const MCP_VERSIONS = ["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];
export const SERVER_INFO = { name: "nougen-relay", title: "NouGen Relay", version: "1.0.0" };
const TOOL_RE = /^relay_[a-z0-9_]+$/;
const DEFAULT_ISSUER = "https://shards.nougenai.com";
const INSTRUCTIONS = "NouGen Relay: the fleet's handoff baton. relay_latest and relay_open show where the fleet left off and what is waiting; relay_read opens one leg; relay_ack takes a leg; relay_create hands work to the fleet; relay_claim_list shows who is working on what.";
const CORS = {
  "access-control-allow-origin": "*",
  "access-control-allow-methods": "POST, GET, OPTIONS",
  "access-control-allow-headers": "authorization, x-api-key, content-type, accept, mcp-protocol-version, mcp-session-id, last-event-id",
  "access-control-expose-headers": "www-authenticate, mcp-protocol-version",
};

export const isRelayTool = (name) => typeof name === "string" && TOOL_RE.test(name);

export function negotiateVersion(requested) {
  const latest = MCP_VERSIONS[0];
  if (typeof requested !== "string" || !requested) return latest;
  if (MCP_VERSIONS.includes(requested)) return requested;
  if (!/^\d{4}-\d{2}-\d{2}$/.test(requested)) return latest;
  const ok = MCP_VERSIONS.filter((v) => v <= requested).sort();
  return ok.length ? ok[ok.length - 1] : latest;
}

const issuer = (env) => String(env.FLEET_ISSUER || DEFAULT_ISSUER).replace(/\/+$/, "");
const timeoutMs = (env) => { const n = Number(env.RELAY_MCP_TIMEOUT_MS); return Number.isFinite(n) && n > 0 ? n : 60000; };

const send = (body, status = 200, extra = {}) => new Response(body == null ? null : JSON.stringify(body), {
  status, headers: { ...(body == null ? {} : { "content-type": "application/json" }), "cache-control": "no-store", ...CORS, ...extra },
});

export function protectedResource(origin, env) {
  return {
    resource: origin + MCP_PATH,
    authorization_servers: [issuer(env)],
    bearer_methods_supported: ["header"],
    resource_name: "NouGen Relay",
    resource_documentation: origin + "/",
  };
}

function unauthorized(origin) {
  return send({ error: "unauthorized", hint: "send Authorization: Bearer <fleet token or ngk_ app key>, or x-api-key" }, 401, {
    "www-authenticate": `Bearer realm="nougen-relay", resource_metadata="${origin}/.well-known/oauth-protected-resource${MCP_PATH}"`,
  });
}

// The caller's credentials and identity hints, passed to the fleet connector untouched.
function passHeaders(req) {
  const h = { "content-type": "application/json", accept: "application/json, text/event-stream" };
  for (const k of ["authorization", "x-api-key", "user-agent", "mcp-protocol-version"]) {
    const v = req.headers.get(k);
    if (v) h[k] = v;
  }
  h["x-nougen-front"] = "relay";
  return h;
}

// Read a JSON-RPC reply that came back as JSON or as an SSE stream.
async function readRpc(res, id) {
  const ct = res.headers.get("content-type") || "";
  const text = await res.text();
  if (ct.includes("text/event-stream")) {
    let last = null;
    for (const block of text.split(/\r?\n\r?\n/)) {
      const data = block.split(/\r?\n/).filter((l) => l.startsWith("data:")).map((l) => l.slice(5).trimStart()).join("\n");
      if (!data) continue;
      try {
        const m = JSON.parse(data);
        if (m && (m.id === id || last === null)) last = m;
      } catch {}
    }
    return last;
  }
  try { return JSON.parse(text); } catch { return null; }
}

// One JSON-RPC round trip to the fleet connector. Returns {auth:false} on 401/403.
export async function fleetRpc(env, req, msg) {
  const init = { method: "POST", headers: passHeaders(req), body: JSON.stringify(msg), signal: AbortSignal.timeout(timeoutMs(env)) };
  let res;
  try {
    if (env.FLEET && typeof env.FLEET.fetch === "function") res = await env.FLEET.fetch(new Request("https://fleet.internal" + MCP_PATH, init));
    else if (env.FLEET_MCP_URL) res = await fetch(env.FLEET_MCP_URL, init);
    else return { error: "relay MCP is not wired to the fleet connector (FLEET binding or FLEET_MCP_URL)" };
  } catch (e) {
    return { error: `fleet connector unreachable: ${e && (e.name === "TimeoutError" ? "timed out" : e.message || e)}` };
  }
  if (res.status === 401 || res.status === 403) return { auth: false, status: res.status };
  const reply = await readRpc(res, msg.id);
  if (!reply || typeof reply !== "object") return { error: `fleet connector answered ${res.status} with no JSON-RPC reply` };
  return { reply };
}

async function relayTools(env, req) {
  const r = await fleetRpc(env, req, { jsonrpc: "2.0", id: "relay-tools", method: "tools/list", params: {} });
  if (r.auth === false || r.error) return r;
  if (r.reply.error) return { error: r.reply.error.message || "tools/list failed upstream" };
  const tools = ((r.reply.result && r.reply.result.tools) || []).filter((t) => t && isRelayTool(t.name));
  return { tools };
}

class AuthFail extends Error {}

async function handleOne(msg, env, req) {
  if (!msg || typeof msg !== "object" || msg.jsonrpc !== "2.0" || typeof msg.method !== "string") {
    return { jsonrpc: "2.0", id: msg && msg.id !== undefined ? msg.id : null, error: { code: -32600, message: "invalid request" } };
  }
  const { id, method, params } = msg;
  if (id === undefined || id === null) return null; // notification: nothing to answer
  const ok = (result) => ({ jsonrpc: "2.0", id, result });
  const fail = (code, message) => ({ jsonrpc: "2.0", id, error: { code, message } });

  if (method === "initialize" || method === "server/discover") {
    // Check the credentials now, so a bad key fails at connect time, not on the first call.
    const t = await relayTools(env, req);
    if (t.auth === false) throw new AuthFail();
    const base = { capabilities: { tools: { listChanged: false } }, serverInfo: SERVER_INFO, instructions: INSTRUCTIONS };
    if (method === "initialize") return ok({ protocolVersion: negotiateVersion(params && params.protocolVersion), ...base });
    return ok({ resultType: "complete", supportedVersions: MCP_VERSIONS, ...base });
  }
  if (method === "ping") return ok({});
  if (method === "resources/list") return ok({ resources: [] });
  if (method === "resources/templates/list") return ok({ resourceTemplates: [] });
  if (method === "prompts/list") return ok({ prompts: [] });
  if (method === "tools/list") {
    const t = await relayTools(env, req);
    if (t.auth === false) throw new AuthFail();
    if (t.error) return fail(-32603, t.error);
    return ok({ tools: t.tools });
  }
  if (method === "tools/call") {
    const name = params && params.name;
    if (!isRelayTool(name)) return fail(-32602, `unknown tool: ${name} (this server serves the relay_* tools only)`);
    const r = await fleetRpc(env, req, { jsonrpc: "2.0", id, method, params });
    if (r.auth === false) throw new AuthFail();
    if (r.error) return fail(-32603, r.error);
    return { ...r.reply, jsonrpc: "2.0", id };
  }
  return fail(-32601, `method not found: ${method}`);
}

export async function handleMcp(req, env) {
  const origin = new URL(req.url).origin;
  if (req.method === "OPTIONS") return send(null, 204);
  if (req.method !== "POST") {
    return new Response("NouGen Relay speaks MCP over streamable HTTP: POST JSON-RPC to /mcp", {
      status: 405, headers: { allow: "POST, OPTIONS", "content-type": "text/plain; charset=utf-8", ...CORS },
    });
  }
  if (!/^Bearer\s+\S+/i.test(req.headers.get("authorization") || "") && !req.headers.get("x-api-key")) return unauthorized(origin);
  let body;
  try { body = await req.json(); } catch { return send({ jsonrpc: "2.0", id: null, error: { code: -32700, message: "parse error" } }, 400); }
  const batch = Array.isArray(body);
  const msgs = batch ? body : [body];
  if (!msgs.length) return send({ jsonrpc: "2.0", id: null, error: { code: -32600, message: "empty batch" } }, 400);
  let replies;
  try {
    replies = (await Promise.all(msgs.map((m) => handleOne(m, env, req)))).filter((r) => r !== null);
  } catch (e) {
    if (e instanceof AuthFail) return unauthorized(origin);
    throw e;
  }
  if (!replies.length) return send(null, 202);
  return send(batch ? replies : replies[0]);
}

// Routes this module owns on the relay host. Returns a Response, or null to fall through.
export async function mcpRoutes(req, env) {
  const url = new URL(req.url);
  const p = url.pathname.replace(/\/+$/, "") || "/";
  if (p.toLowerCase() === MCP_PATH) return handleMcp(req, env);
  if (p === "/.well-known/oauth-protected-resource" || p === "/.well-known/oauth-protected-resource" + MCP_PATH) {
    if (req.method === "OPTIONS") return send(null, 204);
    return send(protectedResource(url.origin, env));
  }
  // Older clients (MCP 2025-03-26) look for auth-server metadata on the resource host.
  if (p === "/.well-known/oauth-authorization-server" || p === "/.well-known/openid-configuration") {
    try {
      const res = await fetch(issuer(env) + "/.well-known/oauth-authorization-server", { signal: AbortSignal.timeout(10000) });
      if (res.ok) return send(await res.json());
    } catch {}
    return send({ error: "authorization server metadata unavailable", issuer: issuer(env) }, 502);
  }
  return null;
}
