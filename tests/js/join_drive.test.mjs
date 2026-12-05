// join.nougenai.com "Keep it in your Google Drive" option: people with no computer.
import test from "node:test";
import assert from "node:assert/strict";
import worker, { driveJoin, DRIVE_SCOPE } from "../../workers/join/worker.js";
import { fakeCoord } from "./fake_coord.mjs";

function kvStore(init = {}) {
  const m = new Map(Object.entries(init));
  return { m,
    get: async (k, type) => { const v = m.get(k) ?? null; return type === "json" && v ? JSON.parse(v) : v; },
    put: async (k, v) => { m.set(k, String(v)); }, delete: async (k) => { m.delete(k); },
    list: async () => ({ keys: [], list_complete: true }) };
}
const env = (init) => ({ TENANTS: kvStore(init), COORD: fakeCoord(), GOOGLE_CLIENT_ID: "cid", GOOGLE_CLIENT_SECRET: "sec",
  DRIVE_URL: "https://drive.example", DRIVE_PROVISION_SECRET: "prov" });
const req = new Request("https://join.example/google/callback", { headers: { "cf-connecting-ip": "1.2.3.4" } });
const grant = { refresh_token: "rt", scopes: ["openid", "email", DRIVE_SCOPE] };

test("landing page offers the Drive option", async () => {
  const html = await (await worker.fetch(new Request("https://join.example/"), env())).text();
  assert.match(html, /href="\/google\/drive"/);
  assert.match(html, /Google Drive/);
});

test("/google/drive asks for drive.appdata only, offline, with consent", async () => {
  const res = await worker.fetch(new Request("https://join.example/google/drive"), env());
  const loc = new URL(res.headers.get("location"));
  assert.equal(loc.searchParams.get("scope"), "openid email " + DRIVE_SCOPE);
  assert.equal(loc.searchParams.get("access_type"), "offline");
  assert.match(loc.searchParams.get("prompt"), /consent/);
  assert.ok(loc.searchParams.get("state").startsWith("drive."));
  assert.ok(!/auth\/drive(\.readonly)?(\s|$)/.test(loc.searchParams.get("scope")), "never the whole Drive");
});

test("the normal join flow is unchanged: no Drive scope", async () => {
  const res = await worker.fetch(new Request("https://join.example/google/start"), env());
  const loc = new URL(res.headers.get("location"));
  assert.equal(loc.searchParams.get("scope"), "openid email");
  assert.ok(!loc.searchParams.get("state").startsWith("drive."));
});

test("driveJoin provisions and writes a gateway-shaped tenant record", async () => {
  const e = env();
  let sent;
  const pf = async (url, init) => { sent = { url, init }; return Response.json({ tenant_id: "pat-ab12", token: "t".repeat(64), node_url: "https://drive.example/t/pat-ab12" }); };
  const res = await driveJoin(e, req, "pat@example.com", grant, pf);
  assert.match(await res.text(), /shards\.nougenai\.com\/mcp/);
  assert.equal(sent.url, "https://drive.example/provision");
  assert.equal(sent.init.headers["x-provision-secret"], "prov");
  const rec = JSON.parse(e.TENANTS.m.get("tenant:pat@example.com"));
  assert.deepEqual(rec, { tenant_id: "pat-ab12", token: "t".repeat(64), node_url: "https://drive.example/t/pat-ab12", kind: "drive" });
  assert.equal(e.TENANTS.m.get("allow:pat@example.com"), "1", "the gateway admits the Google sign-in (Codex P1)");
});

test("driveJoin refuses when Drive access was not granted", async () => {
  const e = env();
  const res = await driveJoin(e, req, "pat@example.com", { refresh_token: "", scopes: ["openid", "email"] }, async () => { throw new Error("must not call"); });
  assert.match(await res.text(), /Drive access was not granted/);
  assert.equal(e.TENANTS.m.size, 0);
});

test("driveJoin never overwrites an existing computer node", async () => {
  const e = env({ "tenant:pat@example.com": JSON.stringify({ token: "x", node_url: "https://pat-1.nougenai.com" }) });
  const res = await driveJoin(e, req, "pat@example.com", grant, async () => { throw new Error("must not call"); });
  assert.match(await res.text(), /already has a NouGen node/);
  assert.equal(JSON.parse(e.TENANTS.m.get("tenant:pat@example.com")).node_url, "https://pat-1.nougenai.com");
});

test("driveJoin rejects a provision answer without an https node_url", async () => {
  const e = env();
  const pf = async () => Response.json({ tenant_id: "x", token: "t", node_url: "http://evil" });
  await assert.rejects(driveJoin(e, req, "pat@example.com", grant, pf), /could not set up/);
  assert.equal(e.TENANTS.m.size, 0);
});
