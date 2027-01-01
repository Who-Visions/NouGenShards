// nougen-drive worker: the Drive-backed memory node for people with no computer.
// Runs against a real SQLite (node:sqlite) behind a D1-shaped wrapper, and a
// fake Google Drive, so isolation and encryption are proven on actual rows.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import worker, { provisionTenant, words, DRIVE_SCOPE, TOOLS } from "../../workers/drive/worker.js";

const SCHEMA = readFileSync(new URL("../../workers/drive/schema.sql", import.meta.url), "utf8");

function d1() {
  const db = new DatabaseSync(":memory:");
  db.exec(SCHEMA);
  const stmt = (sql, args = []) => ({
    bind: (...a) => stmt(sql, a),
    first: async () => db.prepare(sql).get(...args) ?? null,
    all: async () => ({ results: db.prepare(sql).all(...args) }),
    run: async () => { const r = db.prepare(sql).run(...args); return { meta: { changes: Number(r.changes) } }; },
  });
  return { raw: db, prepare: (sql) => stmt(sql) };
}

// Fake Google: token endpoint + Drive appDataFolder, per refresh token.
function fakeGoogle() {
  const drives = new Map(); // access token -> Map(fileId -> content)
  let seq = 0, down = false;
  const real = globalThis.fetch;
  globalThis.fetch = async (input, init = {}) => {
    const url = new URL(typeof input === "string" ? input : input.url);
    const auth = (init.headers && (init.headers.authorization || init.headers.Authorization)) || "";
    const tok = auth.replace("Bearer ", "");
    if (url.href.startsWith("https://oauth2.googleapis.com/token")) {
      const rt = new URLSearchParams(init.body).get("refresh_token");
      return Response.json({ access_token: "at-" + rt });
    }
    if (down) return new Response("unavailable", { status: 503 });
    if (!drives.has(tok)) drives.set(tok, new Map());
    const files = drives.get(tok);
    const edit = url.pathname.match(/^\/(?:upload\/)?drive\/v3\/files\/(.+)$/);
    if (edit && (init.method === "PATCH" || init.method === "DELETE")) {
      if (!files.has(edit[1])) return new Response("nf", { status: 404 });
      if (init.method === "DELETE") { files.delete(edit[1]); return new Response(null, { status: 204 }); }
      files.set(edit[1], String(init.body));
      return Response.json({ id: edit[1] });
    }
    if (url.pathname.startsWith("/upload/drive/v3/files")) {
      const body = String(init.body);
      const parts = body.split(/--ngs[0-9a-f]+/);
      const content = parts[2].split("\r\n\r\n").slice(1).join("\r\n\r\n").replace(/\r\n$/, "");
      const id = "f" + ++seq;
      files.set(id, content);
      return Response.json({ id });
    }
    if (url.pathname === "/drive/v3/files") return Response.json({ files: [...files.keys()].map((id) => ({ id, name: "shard-" + id })) });
    const m = url.pathname.match(/^\/drive\/v3\/files\/(.+)$/);
    if (m) return files.has(m[1]) ? new Response(files.get(m[1])) : new Response("nf", { status: 404 });
    return real(input, init);
  };
  return { drives, setDown: (v) => { down = v; }, restore: () => { globalThis.fetch = real; } };
}

const baseEnv = () => ({ DB: d1(), DRIVE_MASTER_KEY: "master-test-key", DRIVE_PROVISION_SECRET: "prov-secret",
  GOOGLE_CLIENT_ID: "cid", GOOGLE_CLIENT_SECRET: "csec" });

async function mcp(env, tenantId, token, method, params = {}) {
  const r = await worker.fetch(new Request(`https://drive.example/t/${tenantId}/mcp/`, { method: "POST",
    headers: { "content-type": "application/json", "x-ngs-token": token },
    body: JSON.stringify({ jsonrpc: "2.0", id: 1, method, params }) }), env);
  return { status: r.status, body: r.status === 200 ? await r.json() : await r.text() };
}
const call = async (env, t, name, args) => (await mcp(env, t.tenant_id, t.token, "tools/call", { name, arguments: args })).body.result.content[0].text;

test("scope is drive.appdata only (no access to the rest of the person's Drive)", () => {
  assert.equal(DRIVE_SCOPE, "https://www.googleapis.com/auth/drive.appdata");
});

test("provision requires the shared secret and returns a node_url the gateway can route to", async () => {
  const env = baseEnv();
  const bad = await worker.fetch(new Request("https://drive.example/provision", { method: "POST",
    headers: { "x-provision-secret": "nope" }, body: JSON.stringify({ email: "a@x.com", refresh_token: "r" }) }), env);
  assert.equal(bad.status, 403);
  const ok = await worker.fetch(new Request("https://drive.example/provision", { method: "POST",
    headers: { "x-provision-secret": "prov-secret" }, body: JSON.stringify({ email: "A@X.com", refresh_token: "r" }) }), env);
  const j = await ok.json();
  assert.match(j.node_url, new RegExp(`^https://drive.example/t/${j.tenant_id}$`));
  assert.equal(j.token.length, 64);
});

test("initialize and tools/list answer the gateway's probe; bad token is 401", async () => {
  const env = baseEnv();
  const t = await provisionTenant(env, "a@x.com", "rt-a");
  const init = await mcp(env, t.tenant_id, t.token, "initialize", { protocolVersion: "2025-06-18" });
  assert.equal(init.status, 200);
  assert.equal(init.body.result.serverInfo.name, "nougen-drive");
  const list = await mcp(env, t.tenant_id, t.token, "tools/list");
  assert.ok(list.body.result.tools.some((x) => x.name === "capture_experience"));
  assert.equal((await mcp(env, t.tenant_id, "wrong", "tools/list")).status, 401);
});

test("capture saves to Drive and D1 holds no readable text", async () => {
  const g = fakeGoogle();
  try {
    const env = baseEnv();
    const t = await provisionTenant(env, "a@x.com", "rt-a");
    const out = await call(env, t, "capture_experience", { title: "Grandma's lasagna", content: "Use ricotta and fresh basil", tags: ["recipe"] });
    assert.match(out, /saved to your Google Drive/);
    const dump = JSON.stringify(env.DB.raw.prepare("SELECT * FROM shards").all()) + JSON.stringify(env.DB.raw.prepare("SELECT * FROM terms").all())
      + JSON.stringify(env.DB.raw.prepare("SELECT * FROM tenants").all());
    for (const w of ["lasagna", "ricotta", "basil", "recipe", "rt-a"]) assert.ok(!dump.toLowerCase().includes(w), `${w} leaked into D1`);
    const driveFile = [...g.drives.get("at-rt-a").values()][0];
    assert.ok(!driveFile.includes("ricotta"), "the Drive copy is encrypted too");
    assert.match(await call(env, t, "recall_memory", { query: "ricotta" }), /lasagna/);
  } finally { g.restore(); }
});

test("one tenant can never read another tenant's memory", async () => {
  const g = fakeGoogle();
  try {
    const env = baseEnv();
    const a = await provisionTenant(env, "a@x.com", "rt-a");
    const b = await provisionTenant(env, "b@y.com", "rt-b");
    await call(env, a, "capture_experience", { title: "secret plan", content: "alpha bravo charlie" });
    assert.equal(await call(env, b, "recall_memory", { query: "alpha bravo" }), "No matching memories.");
    assert.equal(await call(env, b, "recall_window", {}), "No memories yet.");
    assert.match(await call(env, b, "mark_utility", { shard_id: 1, worked: true }), /No shard 1/);
    // A's token cannot open B's path, and B's token cannot open A's.
    assert.equal((await mcp(env, b.tenant_id, a.token, "tools/list")).status, 401);
    assert.equal((await mcp(env, a.tenant_id, b.token, "tools/list")).status, 401);
    // Same words hash differently per tenant, so the blind index cannot be correlated across people.
    await call(env, b, "capture_experience", { title: "other", content: "alpha bravo charlie" });
    const rows = env.DB.raw.prepare("SELECT tenant_id, h FROM terms").all();
    const ha = new Set(rows.filter((r) => r.tenant_id === a.tenant_id).map((r) => r.h));
    assert.ok(rows.filter((r) => r.tenant_id === b.tenant_id).every((r) => !ha.has(r.h)));
  } finally { g.restore(); }
});

test("Drive down: shard still saved and searchable; sync_drive copies it later", async () => {
  const g = fakeGoogle();
  try {
    const env = baseEnv();
    const t = await provisionTenant(env, "a@x.com", "rt-a");
    g.setDown(true);
    assert.match(await call(env, t, "capture_experience", { title: "offline note", content: "delta echo" }), /Drive copy pending/);
    assert.match(await call(env, t, "recall_memory", { query: "echo" }), /offline note/);
    g.setDown(false);
    assert.match(await call(env, t, "sync_drive", {}), /Copied 1 shard/);
    assert.match(await call(env, t, "get_memory_stats", {}), /In your Drive: 1/);
  } finally { g.restore(); }
});

test("restore_from_drive rebuilds a wiped index from the person's Drive", async () => {
  const g = fakeGoogle();
  try {
    const env = baseEnv();
    const t = await provisionTenant(env, "a@x.com", "rt-a");
    await call(env, t, "capture_experience", { title: "one", content: "first memory foxtrot" });
    await call(env, t, "capture_experience", { title: "two", content: "second memory golf" });
    env.DB.raw.exec("DELETE FROM shards; DELETE FROM terms;");
    assert.equal(await call(env, t, "recall_window", {}), "No memories yet.");
    assert.match(await call(env, t, "restore_from_drive", {}), /Restored 2 shard/);
    assert.match(await call(env, t, "recall_memory", { query: "golf" }), /two/);
  } finally { g.restore(); }
});

test("restore_from_drive keeps memories that never reached Drive (Codex P1)", async () => {
  const g = fakeGoogle();
  try {
    const env = baseEnv();
    const t = await provisionTenant(env, "a@x.com", "rt-a");
    await call(env, t, "capture_experience", { title: "synced", content: "hotel india" });
    g.setDown(true);
    await call(env, t, "capture_experience", { title: "pending", content: "juliet kilo" });
    g.setDown(false);
    assert.match(await call(env, t, "restore_from_drive", {}), /Restored 1 shard/);
    assert.match(await call(env, t, "recall_memory", { query: "juliet" }), /pending/, "the only copy must survive");
    assert.match(await call(env, t, "recall_memory", { query: "hotel" }), /synced/);
    assert.match(await call(env, t, "get_memory_stats", {}), /Shards: 2/);
  } finally { g.restore(); }
});

test("overlapping captures in one JSON-RPC batch all get saved with distinct ids (Codex P2)", async () => {
  const g = fakeGoogle();
  try {
    const env = baseEnv();
    const t = await provisionTenant(env, "a@x.com", "rt-a");
    const batch = Array.from({ length: 6 }, (_, i) => ({ jsonrpc: "2.0", id: i, method: "tools/call",
      params: { name: "capture_experience", arguments: { title: "n" + i, content: "batch item " + i } } }));
    const r = await worker.fetch(new Request(`https://drive.example/t/${t.tenant_id}/mcp/`, { method: "POST",
      headers: { "content-type": "application/json", "x-ngs-token": t.token }, body: JSON.stringify(batch) }), env);
    const out = await r.json();
    assert.ok(out.every((m) => /captured successfully/.test(m.result.content[0].text)), JSON.stringify(out));
    const ids = env.DB.raw.prepare("SELECT id FROM shards").all().map((x) => x.id);
    assert.equal(new Set(ids).size, 6);
  } finally { g.restore(); }
});

test("re-provisioning the same email keeps the tenant and rotates the token", async () => {
  const env = baseEnv();
  const t1 = await provisionTenant(env, "a@x.com", "rt-a");
  const t2 = await provisionTenant(env, "a@x.com", "rt-a2");
  assert.equal(t1.tenant_id, t2.tenant_id);
  assert.equal((await mcp(env, t1.tenant_id, t1.token, "tools/list")).status, 401);
  assert.equal((await mcp(env, t2.tenant_id, t2.token, "tools/list")).status, 200);
});

test("words() lowercases and dedupes", () => {
  assert.deepEqual(words("Hello hello WORLD a"), ["hello", "world"]);
});

test("capture and restore handle a memory too large to spread into one call", async () => {
  const env = baseEnv(), g = fakeGoogle();
  try {
    const t = await provisionTenant(env, "a@x.com", "rt-a");
    const big = "orchid ".repeat(40000); // ~280 KB
    assert.match(await call(env, t, "capture_experience", { title: "big", content: big }), /saved to your Google Drive/);
    assert.match(await call(env, t, "restore_from_drive", {}), /Restored 1 shard/);
    assert.ok((await call(env, t, "search_context", { query: "orchid" })).includes(big.trim()));
  } finally { g.restore(); }
});

test("restore_from_drive survives id collisions and leaves no stray search terms", async () => {
  const env = baseEnv(), g = fakeGoogle();
  try {
    const t = await provisionTenant(env, "a@x.com", "rt-a");
    await call(env, t, "capture_experience", { title: "one", content: "alpha" });
    await call(env, t, "capture_experience", { title: "two", content: "bravo" });
    env.DB.raw.exec("DELETE FROM terms; DELETE FROM shards");
    g.setDown(true);
    await call(env, t, "capture_experience", { title: "local", content: "charlie" }); // takes id 1, never reached Drive
    g.setDown(false);
    // The Drive copy of id 1 must move aside without stealing id 2 from the next file.
    assert.match(await call(env, t, "restore_from_drive", {}), /Restored 2 shard/);
    await call(env, t, "sync_drive", {});
    // A second restore sees two Drive files that both say id 1.
    assert.match(await call(env, t, "restore_from_drive", {}), /Restored 3 shard/);
    for (const [word, title] of [["alpha", "one"], ["bravo", "two"], ["charlie", "local"]]) {
      const out = await call(env, t, "search_context", { query: word });
      assert.deepEqual([...out.matchAll(/#\d+ (\w+)/g)].map((m) => m[1]), [title]);
    }
  } finally { g.restore(); }
});

test("relay legs: sealed, per tenant, claimed once, closed only with proof", async () => {
  const env = baseEnv();
  const a = await provisionTenant(env, "a@x.com", "ra");
  const b = await provisionTenant(env, "b@x.com", "rb");
  const run = async (t, name, args) => JSON.parse(await call(env, t, name, args));
  const { leg_id } = await run(a, "relay_create_leg", { goal: "ship the kettle", body: "secret plan" });

  const stored = JSON.stringify(env.DB.raw.prepare("SELECT * FROM relay_legs").all());
  assert.ok(!stored.includes("kettle") && !stored.includes("secret plan"));
  assert.deepEqual(await run(b, "relay_open_legs", {}), []);
  assert.equal((await run(b, "relay_claim_leg", { leg_id })).status, "not_found");
  assert.equal((await run(b, "relay_ack_leg", { leg_id, code_artifact: "x", test_result: "y" })).status, "not_found");

  assert.equal((await run(a, "relay_claim_leg", { leg_id, claimed_by: "one" })).status, "claimed");
  const second = await run(a, "relay_claim_leg", { leg_id, claimed_by: "two" });
  assert.deepEqual([second.status, second.claimed_by], ["already_claimed", "one"]);
  const [openLeg] = await run(a, "relay_open_legs", {});
  assert.deepEqual([openLeg.goal, openLeg.claimed_by], ["ship the kettle", "one"]);

  assert.match(await call(env, a, "relay_ack_leg", { leg_id }), /are required/);
  assert.equal((await run(a, "relay_ack_leg", { leg_id, code_artifact: "abc123", test_result: "pass" })).status, "closed");
  assert.equal((await run(a, "relay_ack_leg", { leg_id, code_artifact: "z", test_result: "z" })).status, "already_closed");
  assert.deepEqual(await run(a, "relay_open_legs", {}), []);
});

test("shard tools: get, search, amend, retract and forget keep Drive and the index the same", async () => {
  const g = fakeGoogle();
  try {
    const env = baseEnv();
    const a = await provisionTenant(env, "a@x.com", "ra");
    const b = await provisionTenant(env, "b@x.com", "rb");
    const run = async (t, name, args) => JSON.parse(await call(env, t, name, args));
    await call(env, a, "capture_experience", { title: "kettle", content: "it is blue" });
    const files = () => g.drives.get("at-ra");

    assert.equal((await run(a, "get_shard", { shard_id: 1 })).content, "it is blue");
    assert.match(await call(env, a, "search", { query: "kettle" }), /it is blue/);
    for (const [name, args] of [["get_shard", {}], ["shard_amend", { note: "x" }], ["shard_retract", { reason: "x" }],
      ["shard_forget", { confirm_title: "kettle" }]])
      assert.deepEqual(await run(b, name, { shard_id: 1, ...args }), { found: false, shard_id: 1 });

    assert.match(await call(env, a, "shard_amend", { shard_id: 1, note: "x", confirm_title: "toaster" }), /Title mismatch/);
    g.setDown(true);
    assert.match(await call(env, a, "shard_amend", { shard_id: 1, note: "descaled" }), /NOT changed/);
    assert.match(await call(env, a, "shard_forget", { shard_id: 1, confirm_title: "kettle" }), /NOT forgotten/);
    g.setDown(false);
    assert.equal((await run(a, "get_shard", { shard_id: 1 })).content, "it is blue");

    await Promise.all([run(a, "shard_amend", { shard_id: 1, note: "descaled" }), run(a, "shard_amend", { shard_id: 1, note: "rewired" })]);
    assert.equal((await run(a, "shard_retract", { shard_id: 1, reason: "sold it" })).title, "[RETRACTED] kettle");
    assert.equal((await run(a, "shard_retract", { shard_id: 1, reason: "again" })).already, true);
    assert.equal(files().size, 1);

    env.DB.raw.exec("DELETE FROM shards; DELETE FROM terms");
    await call(env, a, "restore_from_drive", {});
    const back = await run(a, "get_shard", { shard_id: 1 });
    assert.equal(back.title, "[RETRACTED] kettle");
    for (const word of ["descaled", "rewired", "sold it"]) assert.ok(back.content.includes(word), word);
    assert.match(await call(env, a, "search", { query: "descaled" }), /RETRACTED/);

    assert.match(await call(env, a, "shard_forget", { shard_id: 1 }), /requires confirm_title/);
    assert.equal((await run(a, "shard_forget", { shard_id: 1, confirm_title: back.title })).forgotten, 1);
    assert.equal(files().size, 0);
    assert.equal(env.DB.raw.prepare("SELECT COUNT(*) AS n FROM terms").get().n, 0);
  } finally { g.restore(); }
});

// Ratchet for the full tenant surface (AGENTS.md, tenant nodes). Remove a name
// from PENDING when the Drive node starts serving it.
// Runs `during` while the first matching Drive request is still on the wire.
function whileInFlight(method, during) {
  const next = globalThis.fetch;
  let fired = false;
  globalThis.fetch = async (input, init = {}) => {
    const url = String(typeof input === "string" ? input : input.url);
    if (!fired && url.includes("/upload/drive/") && init.method === method) { fired = true; await during(); }
    return next(input, init);
  };
}

async function racer() {
  const env = baseEnv();
  const t = await provisionTenant(env, "race@x.com", "rt-race");
  const run = async (name, args) => call(env, t, name, args);
  const files = (g) => [...g.drives.get("at-rt-race").values()];
  return { env, t, run, files };
}

test("a shard forgotten while its upload is in flight does not come back from Drive", async () => {
  const g = fakeGoogle();
  try {
    const { run, files } = await racer();
    whileInFlight("POST", () => run("shard_forget", { shard_id: 1, confirm_title: "secret" }));
    await run("capture_experience", { title: "secret", content: "the spare key" });
    assert.equal(files(g).length, 0);
    await run("restore_from_drive", {});
    assert.equal(JSON.parse(await run("get_shard", { shard_id: 1 })).found, false);
  } finally { g.restore(); }
});

test("a shard amended while its upload is in flight reaches Drive with the amendment", async () => {
  const g = fakeGoogle();
  try {
    const { env, run, files } = await racer();
    whileInFlight("POST", () => run("shard_amend", { shard_id: 1, note: "moved to the shed" }));
    await run("capture_experience", { title: "key", content: "under the mat" });
    assert.equal(files(g).length, 1);
    env.DB.raw.exec("DELETE FROM shards; DELETE FROM terms");
    await run("restore_from_drive", {});
    assert.match(JSON.parse(await run("get_shard", { shard_id: 1 })).content, /moved to the shed/);
  } finally { g.restore(); }
});

test("when two edits overlap, Drive ends on the newest text", async () => {
  const g = fakeGoogle();
  try {
    const { env, run } = await racer();
    await run("capture_experience", { title: "list", content: "milk" });
    whileInFlight("PATCH", () => run("shard_amend", { shard_id: 1, note: "eggs" }));
    await run("shard_amend", { shard_id: 1, note: "bread" });
    env.DB.raw.exec("DELETE FROM shards; DELETE FROM terms");
    await run("restore_from_drive", {});
    const back = JSON.parse(await run("get_shard", { shard_id: 1 })).content;
    assert.match(back, /bread/);
    assert.match(back, /eggs/);
  } finally { g.restore(); }
});

test("a forgotten id is never reused, and a leftover file for it is not restored", async () => {
  const g = fakeGoogle();
  try {
    const { run, files } = await racer();
    await run("capture_experience", { title: "old", content: "gone soon" });
    const [leftover] = files(g);
    await run("shard_forget", { shard_id: 1, confirm_title: "old" });
    g.drives.get("at-rt-race").set("orphan", leftover);
    assert.match(await run("capture_experience", { title: "new", content: "kept" }), /id 2/);
    await run("restore_from_drive", {});
    assert.equal(JSON.parse(await run("get_shard", { shard_id: 1 })).found, false);
    assert.equal(files(g).length, 1);
  } finally { g.restore(); }
});

const PENDING = [
  "apply_skills", "create_destiny", "evaluate_evidence_template", "evaluate_quota", "evidence_assure",
  "get_destiny", "link_destiny", "link_shards", "list_skills", "load_skill", "mark_skill",
  "morph_atom_catalog", "morph_gate", "morph_holistic_gate", "node_status", "nougen_skill_get",
  "nougen_skill_search", "nougen_time_format", "nougen_time_now", "nougen_translate_response",
  "nougen_verse_analyze", "nougen_verse_plan", "nougen_verse_repair", "nougen_verse_score", "nougenmsg",
  "nougenmsg_inbox", "nougenmsg_latest", "nougenmsg_read", "nougenmsg_search", "recall_graph",
  "recall_layered", "recall_related", "search_destinies", "substrate_coverage", "temporal_query", "tool_call", "tool_describe", "tool_search", "unfinished_destinies", "update_destiny",
  "vault_list", "vault_put",
];
test("tenant tool surface: every tenant-scoped tool is served or listed as pending", () => {
  const policy = readFileSync(new URL("../../src/nougen_shards/tenant_policy.py", import.meta.url), "utf8").replace(/#.*$/gm, "");
  const block = policy.match(/^TENANT_SCOPED\b[^{]*\{([^}]*)\}/m)[1];
  const scoped = [...block.matchAll(/"([a-z0-9_]+)"/g)].map((m) => m[1]);
  assert.ok(scoped.length > 40);
  const served = new Set(TOOLS.map((t) => t.name));
  assert.deepEqual(scoped.filter((n) => !served.has(n)).sort(), [...PENDING].sort());
});
