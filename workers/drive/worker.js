// nougen-drive: a NouGen memory node for people with no computer of their own.
//
// The shards gateway (shards.nougenai.com/mcp) forwards a tenant's calls to the
// node_url in its TENANTS record, as MCP JSON-RPC on <node_url>/mcp/ with the
// tenant token in x-ngs-token. This worker answers that same contract, so the
// gateway needs no change: join.nougenai.com provisions a tenant here and
// writes node_url = https://<this host>/t/<tenant_id>.
//
// Where the memory lives:
// - The person's own Google Drive, in the hidden appDataFolder (scope
//   drive.appdata: this app sees only the files it made, nothing else in their
//   Drive). One encrypted file per shard. That copy is the one they own:
//   restore_from_drive rebuilds everything from it.
// - D1, as a fast index: ciphertext titles/tags/bodies plus a blind index of
//   HMAC'd words for search. D1 never holds readable memory text.
//
// Keys: one AES-GCM key and one HMAC key per tenant, derived (HKDF) from the
// DRIVE_MASTER_KEY secret and the tenant id. The operator holds that secret,
// which the privacy page states plainly.
//
// Drive API usage follows the patterns in felores/gdrive-mcp-server (MIT):
// files.list with a q filter and files.get?alt=media; reversed here from a
// read-only view of the whole Drive into a write path scoped to the app folder.

const enc = new TextEncoder();
const dec = new TextDecoder();
const DRIVE = "https://www.googleapis.com/drive/v3";
const DRIVE_UPLOAD = "https://www.googleapis.com/upload/drive/v3";
const TOKEN_URL = "https://oauth2.googleapis.com/token";
export const DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.appdata";
const PROTOCOL = "2025-06-18";
const ID_RE = /^[a-z0-9][a-z0-9-]{2,62}$/;

// ------------------------------------------------------------------ crypto
// Chunked: spreading a whole large ciphertext into one call overflows the stack.
const B64_CHUNK = 0x8000;
const b64 = (u8) => {
  let bin = "";
  for (let i = 0; i < u8.length; i += B64_CHUNK) bin += String.fromCharCode(...u8.subarray(i, i + B64_CHUNK));
  return btoa(bin);
};
const unb64 = (s) => Uint8Array.from(atob(s), (c) => c.charCodeAt(0));
const hex = (buf) => [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
export const sha256Hex = async (s) => hex(await crypto.subtle.digest("SHA-256", enc.encode(s)));
const rand = (n) => hex(crypto.getRandomValues(new Uint8Array(n)));

async function hkdf(master, salt, info, usage) {
  if (!master) throw new Error("DRIVE_MASTER_KEY is not set");
  const base = await crypto.subtle.importKey("raw", enc.encode(master), "HKDF", false, ["deriveKey"]);
  const algo = { name: "HKDF", hash: "SHA-256", salt: enc.encode(salt), info: enc.encode(info) };
  return usage === "aes"
    ? crypto.subtle.deriveKey(algo, base, { name: "AES-GCM", length: 256 }, false, ["encrypt", "decrypt"])
    : crypto.subtle.deriveKey(algo, base, { name: "HMAC", hash: "SHA-256", length: 256 }, false, ["sign"]);
}

export async function tenantKeys(env, tenantId) {
  return {
    aes: await hkdf(env.DRIVE_MASTER_KEY, "tenant:" + tenantId, "ngs-drive-data-v1", "aes"),
    mac: await hkdf(env.DRIVE_MASTER_KEY, "tenant:" + tenantId, "ngs-drive-terms-v1", "mac"),
  };
}
// A separate key for refresh tokens, not tied to any tenant's data key.
const vaultKey = (env) => hkdf(env.DRIVE_MASTER_KEY, "operator", "ngs-drive-refresh-v1", "aes");

export async function seal(key, text) {
  const iv = crypto.getRandomValues(new Uint8Array(12));
  const ct = new Uint8Array(await crypto.subtle.encrypt({ name: "AES-GCM", iv }, key, enc.encode(String(text))));
  const out = new Uint8Array(12 + ct.length);
  out.set(iv); out.set(ct, 12);
  return b64(out);
}
export async function open(key, sealed) {
  const raw = unb64(sealed);
  return dec.decode(await crypto.subtle.decrypt({ name: "AES-GCM", iv: raw.slice(0, 12) }, key, raw.slice(12)));
}

// Words for the blind index: lowercased, 2+ chars, deduplicated.
export function words(text) {
  return [...new Set(String(text || "").toLowerCase().match(/[\p{L}\p{N}]{2,}/gu) || [])].slice(0, 2000);
}
async function termHashes(mac, text) {
  const out = [];
  for (const w of words(text)) out.push(hex(await crypto.subtle.sign("HMAC", mac, enc.encode(w))).slice(0, 32));
  return out;
}

// ------------------------------------------------------------------ Google Drive
async function accessToken(env, tenant) {
  const refresh = await open(await vaultKey(env), tenant.refresh_enc);
  const r = await fetch(TOKEN_URL, { method: "POST", headers: { "content-type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ client_id: env.GOOGLE_CLIENT_ID, client_secret: env.GOOGLE_CLIENT_SECRET,
      refresh_token: refresh, grant_type: "refresh_token" }) });
  const j = await r.json().catch(() => ({}));
  if (!j.access_token) throw new Error("Google Drive access was revoked or expired; sign in again at join.nougenai.com");
  return j.access_token;
}

async function driveUpload(token, name, content) {
  const boundary = "ngs" + rand(8);
  const body = `--${boundary}\r\ncontent-type: application/json; charset=UTF-8\r\n\r\n` +
    JSON.stringify({ name, parents: ["appDataFolder"], mimeType: "application/json" }) +
    `\r\n--${boundary}\r\ncontent-type: application/json\r\n\r\n${content}\r\n--${boundary}--`;
  const r = await fetch(`${DRIVE_UPLOAD}/files?uploadType=multipart&fields=id`, { method: "POST",
    headers: { authorization: "Bearer " + token, "content-type": "multipart/related; boundary=" + boundary }, body });
  if (!r.ok) throw new Error("Drive upload " + r.status);
  return (await r.json()).id;
}

async function driveList(token) {
  const files = [];
  let pageToken = "";
  do {
    const q = new URLSearchParams({ spaces: "appDataFolder", q: "name contains 'shard-' and trashed = false",
      fields: "nextPageToken, files(id, name)", pageSize: "1000", ...(pageToken ? { pageToken } : {}) });
    const r = await fetch(`${DRIVE}/files?${q}`, { headers: { authorization: "Bearer " + token } });
    if (!r.ok) throw new Error("Drive list " + r.status);
    const j = await r.json();
    files.push(...(j.files || []));
    pageToken = j.nextPageToken || "";
  } while (pageToken);
  return files;
}

async function driveGet(token, id) {
  const r = await fetch(`${DRIVE}/files/${encodeURIComponent(id)}?alt=media`, { headers: { authorization: "Bearer " + token } });
  if (!r.ok) throw new Error("Drive read " + r.status);
  return r.text();
}

async function driveUpdate(token, id, content) {
  const r = await fetch(`${DRIVE_UPLOAD}/files/${encodeURIComponent(id)}?uploadType=media`, { method: "PATCH",
    headers: { authorization: "Bearer " + token, "content-type": "application/json" }, body: content });
  if (!r.ok) throw new Error("Drive update " + r.status);
}

async function driveDelete(token, id) {
  const r = await fetch(`${DRIVE}/files/${encodeURIComponent(id)}`, { method: "DELETE", headers: { authorization: "Bearer " + token } });
  if (!r.ok && r.status !== 404) throw new Error("Drive delete " + r.status);
}

// ------------------------------------------------------------------ tenants
export async function provisionTenant(env, email, refreshToken) {
  email = String(email || "").trim().toLowerCase();
  if (!/^[^@\s]+@[^@\s]+$/.test(email) || !refreshToken) throw new Error("email and refresh_token are required");
  const existing = await env.DB.prepare("SELECT id FROM tenants WHERE email = ?").bind(email).first();
  const id = existing ? existing.id
    : (email.split("@")[0].toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 40) || "u") + "-" + rand(4);
  const token = rand(32);
  const refreshEnc = await seal(await vaultKey(env), refreshToken);
  if (existing) {
    await env.DB.prepare("UPDATE tenants SET token_hash = ?, refresh_enc = ? WHERE id = ?")
      .bind(await sha256Hex(token), refreshEnc, id).run();
  } else {
    await env.DB.prepare("INSERT INTO tenants (id, email, token_hash, refresh_enc, created_at) VALUES (?, ?, ?, ?, ?)")
      .bind(id, email, await sha256Hex(token), refreshEnc, new Date().toISOString()).run();
  }
  return { tenant_id: id, token };
}

async function tenantFor(env, id, token) {
  if (!ID_RE.test(id) || !token) return null;
  const t = await env.DB.prepare("SELECT * FROM tenants WHERE id = ?").bind(id).first();
  if (!t) return null;
  const [a, b] = [await sha256Hex(token), t.token_hash];
  let diff = a.length ^ b.length;
  for (let i = 0; i < Math.min(a.length, b.length); i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0 ? t : null;
}

// ------------------------------------------------------------------ memory ops
// Rows per terms INSERT: D1 allows 100 bound parameters, three per row.
const TERM_ROWS = 33;

// Inserts the shard and returns its id. With s.id unset, the id is allocated
// inside the INSERT itself (one statement, so overlapping captures, including
// a JSON-RPC batch, cannot both take the same MAX(id) + 1).
async function store(env, tenant, keys, s) {
  const vals = [s.event_type, await seal(keys.aes, s.title), await seal(keys.aes, JSON.stringify(s.tags || [])),
    await seal(keys.aes, s.content), s.created_at, s.utility || 0, s.drive_id || null];
  const row = s.id == null
    ? await env.DB.prepare(`INSERT INTO shards (tenant_id, id, event_type, title_enc, tags_enc, body_enc, created_at, utility, drive_id)
        SELECT ?1, MAX(COALESCE((SELECT MAX(id) FROM shards WHERE tenant_id = ?1), 0),
          COALESCE((SELECT MAX(id) FROM forgotten WHERE tenant_id = ?1), 0)) + 1, ?2, ?3, ?4, ?5, ?6, ?7, ?8 RETURNING id`)
        .bind(tenant.id, ...vals).first()
    : await env.DB.prepare(`INSERT INTO shards (tenant_id, id, event_type, title_enc, tags_enc, body_enc, created_at, utility, drive_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id`).bind(tenant.id, s.id, ...vals).first();
  s.id = Number(row.id);
  await reindex(env, tenant, keys, s);
}

async function reindex(env, tenant, keys, s) {
  const hs = await termHashes(keys.mac, `${s.title} ${(s.tags || []).join(" ")} ${s.content}`);
  // This id may have held another shard before: its words must not carry over.
  await env.DB.prepare("DELETE FROM terms WHERE tenant_id = ? AND shard_id = ?").bind(tenant.id, s.id).run();
  for (let i = 0; i < hs.length; i += TERM_ROWS) {
    const part = hs.slice(i, i + TERM_ROWS);
    await env.DB.prepare("INSERT INTO terms (tenant_id, shard_id, h) VALUES " + part.map(() => "(?, ?, ?)").join(", "))
      .bind(...part.flatMap((h) => [tenant.id, s.id, h])).run();
  }
}

export async function capture(env, tenant, args, deps = {}) {
  const title = String(args.title || "").trim(), content = String(args.content || "").trim();
  if (!title || !content) return "Shard NOT captured: title and content are required";
  const keys = await tenantKeys(env, tenant.id);
  const s = { id: null, event_type: String(args.event_type || "NOTE").slice(0, 64), title, content,
    tags: Array.isArray(args.tags) ? args.tags.map(String).slice(0, 32) : [], created_at: new Date().toISOString() };
  await store(env, tenant, keys, s);
  // The Drive copy is the one the person owns. If Drive is down the shard is
  // still searchable here, and sync_drive pushes it later.
  try {
    const token = await (deps.accessToken || accessToken)(env, tenant);
    if (await pushNew(env, tenant, keys, token, s.id) === "busy")
      return `Shard captured successfully (id ${s.id}). Drive copy pending: it kept changing`;
    return `Shard captured successfully (id ${s.id}, saved to your Google Drive).`;
  } catch (e) {
    return `Shard captured successfully (id ${s.id}). Drive copy pending: ${e.message}`;
  }
}

async function decode(keys, row) {
  return { id: row.id, event_type: row.event_type, created_at: row.created_at, utility: row.utility,
    title: await open(keys.aes, row.title_enc), tags: JSON.parse(await open(keys.aes, row.tags_enc)),
    content: await open(keys.aes, row.body_enc), in_drive: !!row.drive_id };
}

export async function search(env, tenant, query, limit = 5) {
  const keys = await tenantKeys(env, tenant.id);
  const hs = await termHashes(keys.mac, query);
  if (!hs.length) return [];
  const marks = hs.map(() => "?").join(",");
  const { results } = await env.DB.prepare(`SELECT s.*, COUNT(*) AS hits FROM terms t
    JOIN shards s ON s.tenant_id = t.tenant_id AND s.id = t.shard_id
    WHERE t.tenant_id = ? AND t.h IN (${marks})
    GROUP BY s.id ORDER BY hits DESC, s.utility DESC, s.created_at DESC LIMIT ?`)
    .bind(tenant.id, ...hs, Math.max(1, Math.min(50, Number(limit) || 5))).all();
  return Promise.all(results.map((r) => decode(keys, r)));
}

async function recent(env, tenant, limit = 20) {
  const keys = await tenantKeys(env, tenant.id);
  const { results } = await env.DB.prepare("SELECT * FROM shards WHERE tenant_id = ? ORDER BY created_at DESC LIMIT ?")
    .bind(tenant.id, Math.max(1, Math.min(100, Number(limit) || 20))).all();
  return Promise.all(results.map((r) => decode(keys, r)));
}

const driveDoc = async (keys, s) => JSON.stringify({ v: 1, id: s.id, sealed: await seal(keys.aes, JSON.stringify(s)) });

// First copy of a shard to Drive. The file is recorded only if the row is still
// the one that was uploaded: after a forget or an edit made while the upload was
// in flight, the stale file is deleted and the current text is sent instead.
async function pushNew(env, tenant, keys, token, shardId) {
  for (let attempt = 0; attempt < 5; attempt++) {
    const row = await shardRow(env, tenant, shardId);
    if (!row) return "gone";
    if (row.drive_id) return "saved";
    const s = await decode(keys, row);
    const fileId = await driveUpload(token, `shard-${String(s.id).padStart(8, "0")}.json`,
      await driveDoc(keys, { ...s, in_drive: undefined }));
    const r = await env.DB.prepare(`UPDATE shards SET drive_id = ?
      WHERE tenant_id = ? AND id = ? AND body_enc = ? AND drive_id IS NULL`)
      .bind(fileId, tenant.id, s.id, row.body_enc).run();
    if (r.meta.changes) return "saved";
    await driveDelete(token, fileId);
  }
  return "busy";
}

// ------------------------------------------------------------------ one shard
// A tenant has one index, so an id names one shard; db_index is not needed.
// Edits keep the Drive file and the index the same: if Drive refuses, nothing
// changes, so restore_from_drive can never bring an old version back.
async function shardRow(env, tenant, shardId) {
  return env.DB.prepare("SELECT * FROM shards WHERE tenant_id = ? AND id = ?").bind(tenant.id, Number(shardId)).first();
}

const notFound = (shardId) => ({ found: false, shard_id: Number(shardId) });

// confirm_title guards against editing the wrong id. content_hash is the
// computer node's proof format; it is refused here rather than ignored.
function checkTarget(s, args) {
  if (args.content_hash) throw new Error("content_hash is not available on a Drive node; pass confirm_title instead");
  if (args.confirm_title && args.confirm_title !== s.title)
    throw new Error(`Title mismatch for shard ${s.id}: it is "${s.title}". Nothing was changed.`);
}

async function getShard(env, tenant, args) {
  const row = await shardRow(env, tenant, args.shard_id);
  return row ? decode(await tenantKeys(env, tenant.id), row) : notFound(args.shard_id);
}

// change(s) returns the edited shard, or null when there is nothing to do.
async function editShard(env, tenant, args, change, deps) {
  const keys = await tenantKeys(env, tenant.id);
  for (let attempt = 0; attempt < 5; attempt++) {
    const row = await shardRow(env, tenant, args.shard_id);
    if (!row) return notFound(args.shard_id);
    const s = await decode(keys, row);
    checkTarget(s, args);
    const next = change(s);
    if (!next) return { shard_id: s.id, title: s.title, already: true };
    const sealed = [await seal(keys.aes, next.title), await seal(keys.aes, JSON.stringify(next.tags)),
      await seal(keys.aes, next.content), next.utility];
    // Only writes over the body that was just read, so two edits cannot drop one.
    // drive_id comes from the write itself: an upload may have just recorded it.
    const wrote = await env.DB.prepare(`UPDATE shards SET title_enc = ?, tags_enc = ?, body_enc = ?, utility = ?
      WHERE tenant_id = ? AND id = ? AND body_enc = ? RETURNING drive_id`)
      .bind(...sealed, tenant.id, s.id, row.body_enc).first();
    if (!wrote) continue;
    if (wrote.drive_id) {
      let token;
      try {
        token = await (deps.accessToken || accessToken)(env, tenant);
        await driveUpdate(token, wrote.drive_id, await driveDoc(keys, { ...next, drive_id: undefined }));
      } catch (e) {
        await env.DB.prepare(`UPDATE shards SET title_enc = ?, tags_enc = ?, body_enc = ?, utility = ?
          WHERE tenant_id = ? AND id = ? AND body_enc = ?`)
          .bind(row.title_enc, row.tags_enc, row.body_enc, row.utility, tenant.id, s.id, sealed[2]).run();
        throw new Error(`Shard ${s.id} was NOT changed: ${e.message}`);
      }
      // An overlapping edit's write can land before this one: send the newest
      // text again until the row stops moving.
      for (let sent = sealed[2], i = 0; i < 5; i++) {
        const now = await shardRow(env, tenant, s.id);
        if (!now || now.body_enc === sent) break;
        await driveUpdate(token, wrote.drive_id, await driveDoc(keys, { ...await decode(keys, now), in_drive: undefined }));
        sent = now.body_enc;
      }
    }
    await reindex(env, tenant, keys, next);
    return { shard_id: s.id, title: next.title };
  }
  throw new Error(`Shard ${args.shard_id} is being edited right now; nothing was changed, try again.`);
}

const today = () => new Date().toISOString().slice(0, 10);

async function amendShard(env, tenant, args, deps) {
  const note = String(args.note || "").trim();
  if (!note) throw new Error("note is required");
  const out = await editShard(env, tenant, args,
    (s) => ({ ...s, content: `${s.content}\n\n--- UPDATE ${today()} ---\n${note}` }), deps);
  return out.found === false ? out : { amended: out.shard_id, title: out.title, added_chars: note.length };
}

async function retractShard(env, tenant, args, deps) {
  const reason = String(args.reason || "").trim();
  if (!reason) throw new Error("reason is required");
  const out = await editShard(env, tenant, args, (s) => s.title.startsWith("[RETRACTED]") ? null : {
    ...s, title: `[RETRACTED] ${s.title}`, content: `${s.content}\n\n--- RETRACTED ${today()} ---\n${reason}`,
    tags: s.tags.includes("retracted") ? s.tags : [...s.tags, "retracted"], utility: -1 }, deps);
  return out.found === false ? out : { retracted: out.shard_id, title: out.title, ...(out.already ? { already: true } : {}) };
}

// Permanent. The Drive file goes first (skipping the Drive trash), because a
// file left there would come back on the next restore.
async function forgetShard(env, tenant, args, deps) {
  if (!args.confirm_title && !args.content_hash) throw new Error("shard_forget requires confirm_title");
  const row = await shardRow(env, tenant, args.shard_id);
  if (!row) return notFound(args.shard_id);
  const s = await decode(await tenantKeys(env, tenant.id), row);
  checkTarget(s, args);
  if (row.drive_id) {
    try {
      await driveDelete(await (deps.accessToken || accessToken)(env, tenant), row.drive_id);
    } catch (e) {
      throw new Error(`Shard ${s.id} was NOT forgotten: ${e.message}`);
    }
  }
  await env.DB.prepare("INSERT OR IGNORE INTO forgotten (tenant_id, id, created_at) VALUES (?, ?, ?)")
    .bind(tenant.id, s.id, s.created_at).run();
  await env.DB.prepare("DELETE FROM terms WHERE tenant_id = ? AND shard_id = ?").bind(tenant.id, s.id).run();
  const gone = await env.DB.prepare("DELETE FROM shards WHERE tenant_id = ? AND id = ? RETURNING drive_id")
    .bind(tenant.id, s.id).first();
  // An upload finished while this ran. If this delete fails, restore skips and removes the file.
  if (gone && gone.drive_id && !row.drive_id) {
    try { await driveDelete(await (deps.accessToken || accessToken)(env, tenant), gone.drive_id); } catch {}
  }
  return { forgotten: s.id, title: s.title };
}

const fmt = (rows, empty) => rows.length
  ? rows.map((s) => `[${s.created_at}] #${s.id} ${s.title}${s.tags.length ? " (" + s.tags.join(", ") + ")" : ""}\n${s.content}`).join("\n\n")
  : empty;

export async function syncDrive(env, tenant, deps = {}) {
  const keys = await tenantKeys(env, tenant.id);
  const { results } = await env.DB.prepare("SELECT * FROM shards WHERE tenant_id = ? AND drive_id IS NULL").bind(tenant.id).all();
  if (!results.length) return "Everything is already in your Google Drive.";
  const token = await (deps.accessToken || accessToken)(env, tenant);
  let copied = 0;
  for (const row of results) if (await pushNew(env, tenant, keys, token, row.id) === "saved") copied++;
  return `Copied ${copied} shard(s) to your Google Drive.`;
}

// Rebuild this tenant's index from the files in their Drive (new device, wiped
// index, or proof that the Drive copy is complete). Existing rows are replaced.
export async function restoreFromDrive(env, tenant, deps = {}) {
  const keys = await tenantKeys(env, tenant.id);
  const token = await (deps.accessToken || accessToken)(env, tenant);
  const files = await driveList(token);
  let restored = 0, unreadable = 0;
  const rows = [];
  const dead = new Set((await env.DB.prepare("SELECT id, created_at FROM forgotten WHERE tenant_id = ?")
    .bind(tenant.id).all()).results.map((r) => `${r.id} ${r.created_at}`));
  for (const f of files) {
    let s;
    try {
      const env1 = JSON.parse(await driveGet(token, f.id));
      s = JSON.parse(await open(keys.aes, env1.sealed));
    } catch { unreadable++; continue; }
    // A leftover file of a forgotten shard is removed, never restored.
    if (dead.has(`${s.id} ${s.created_at}`)) await driveDelete(token, f.id).catch(() => {});
    else rows.push({ ...s, drive_id: f.id });
  }
  // Only rows whose Drive copy was just read back are replaced. Kept as-is:
  // memories not yet in Drive (drive_id IS NULL: their only copy is here) and
  // rows whose Drive file could not be read this time.
  const { results: existing } = await env.DB.prepare("SELECT id, drive_id FROM shards WHERE tenant_id = ?").bind(tenant.id).all();
  const readBack = new Set(rows.map((r) => r.drive_id));
  for (const e of existing) {
    if (e.drive_id && readBack.has(e.drive_id)) {
      await env.DB.prepare("DELETE FROM terms WHERE tenant_id = ? AND shard_id = ?").bind(tenant.id, e.id).run();
      await env.DB.prepare("DELETE FROM shards WHERE tenant_id = ? AND id = ?").bind(tenant.id, e.id).run();
    }
  }
  const kept = new Set((await env.DB.prepare("SELECT id FROM shards WHERE tenant_id = ?").bind(tenant.id).all()).results.map((r) => r.id));
  // An id can already be held by a kept local memory, or claimed by two Drive
  // files. Those get a new id, and only after every other row has its own, so a
  // new id can never take one that a later file still needs.
  const moved = [];
  for (const s of rows) {
    if (kept.has(s.id)) moved.push(s);
    else kept.add(s.id);
  }
  const placed = rows.filter((s) => !moved.includes(s));
  for (const s of moved) s.id = null;
  for (const s of [...placed, ...moved]) {
    await store(env, tenant, keys, s);
    restored++;
  }
  return `Restored ${restored} shard(s) from your Google Drive${unreadable ? `; ${unreadable} file(s) could not be read and were left as they were` : ""}.`;
}

// ------------------------------------------------------------------ relay legs
// The tenant's own handoff board, same four tools as app.py. Leg text is sealed
// with the tenant key. Legs live in D1 only: restore_from_drive does not bring
// them back.
async function legRow(env, tenant, legId) {
  return env.DB.prepare("SELECT * FROM relay_legs WHERE tenant_id = ? AND leg_id = ?").bind(tenant.id, String(legId || "")).first();
}

async function relayCreate(env, tenant, args) {
  const goal = String(args.goal || "").trim();
  if (!goal) throw new Error("goal is required");
  const keys = await tenantKeys(env, tenant.id);
  const now = new Date().toISOString();
  const legId = `${now.replace(/[-:]|\.\d+/g, "")}__drive__${rand(4)}`;
  const doc = { goal, target: String(args.target || "@all"), body: String(args.body || ""),
    branch: String(args.branch || "main"), stack: String(args.stack || "python") };
  await env.DB.prepare("INSERT INTO relay_legs (tenant_id, leg_id, doc_enc, created_at) VALUES (?, ?, ?, ?)")
    .bind(tenant.id, legId, await seal(keys.aes, JSON.stringify(doc)), now).run();
  return { leg_id: legId, status: "created" };
}

async function relayOpen(env, tenant, args) {
  const keys = await tenantKeys(env, tenant.id);
  const { results } = await env.DB.prepare(`SELECT * FROM relay_legs WHERE tenant_id = ? AND closed_at IS NULL
    ORDER BY created_at DESC LIMIT ?`).bind(tenant.id, Math.max(1, Math.min(100, Number(args.limit) || 15))).all();
  return Promise.all(results.map(async (r) => ({ leg_id: r.leg_id, ...JSON.parse(await open(keys.aes, r.doc_enc)),
    claimed_by: r.claim_enc ? await open(keys.aes, r.claim_enc) : null })));
}

// One UPDATE with the condition in it, so two overlapping claims cannot both win.
async function relayClaim(env, tenant, args) {
  const keys = await tenantKeys(env, tenant.id);
  const by = String(args.claimed_by || "unnamed");
  const r = await env.DB.prepare(`UPDATE relay_legs SET claim_enc = ?
    WHERE tenant_id = ? AND leg_id = ? AND claim_enc IS NULL AND closed_at IS NULL`)
    .bind(await seal(keys.aes, by), tenant.id, String(args.leg_id || "")).run();
  if (r.meta && r.meta.changes) return { status: "claimed", leg_id: args.leg_id, claimed_by: by };
  const row = await legRow(env, tenant, args.leg_id);
  if (!row) return { status: "not_found", leg_id: args.leg_id };
  if (row.closed_at) return { status: "closed", leg_id: args.leg_id };
  return { status: "already_claimed", leg_id: args.leg_id, claimed_by: await open(keys.aes, row.claim_enc) };
}

async function relayAck(env, tenant, args) {
  const proof = { code_artifact: String(args.code_artifact || "").trim(), test_result: String(args.test_result || "").trim(),
    observer_node: String(args.observer_node || "unnamed") };
  if (!proof.code_artifact || !proof.test_result) throw new Error("code_artifact and test_result are required");
  const keys = await tenantKeys(env, tenant.id);
  const r = await env.DB.prepare("UPDATE relay_legs SET ack_enc = ?, closed_at = ? WHERE tenant_id = ? AND leg_id = ? AND closed_at IS NULL")
    .bind(await seal(keys.aes, JSON.stringify(proof)), new Date().toISOString(), tenant.id, String(args.leg_id || "")).run();
  if (r.meta && r.meta.changes) return { status: "closed", leg_id: args.leg_id, proof };
  return { status: (await legRow(env, tenant, args.leg_id)) ? "already_closed" : "not_found", leg_id: args.leg_id };
}

// ------------------------------------------------------------------ MCP
const str = (description) => ({ type: "string", description });
const int = (description) => ({ type: "integer", description });
export const TOOLS = [
  { name: "capture_experience", description: "Save a memory (shard). Stored encrypted in your Google Drive.",
    inputSchema: { type: "object", required: ["title", "content"], properties: { event_type: str("Kind of memory, e.g. NOTE, DECISION"),
      title: str("Short title"), content: str("The memory itself"), tags: { type: "array", items: { type: "string" } } } } },
  { name: "recall_memory", description: "Find memories matching a query.",
    inputSchema: { type: "object", required: ["query"], properties: { query: str("What to look for"), limit: int("Max results (default 3)") } } },
  { name: "search_context", description: "Search memories by words in them.",
    inputSchema: { type: "object", required: ["query"], properties: { query: str("Words to search for"), limit: int("Max results (default 5)") } } },
  { name: "search", description: "Search memories. Same as recall_memory, for clients that expect this name.",
    inputSchema: { type: "object", required: ["query"], properties: { query: str("What to look for"), limit: int("Max results (default 5)") } } },
  { name: "get_shard", description: "Read one memory in full by its id.",
    inputSchema: { type: "object", required: ["shard_id"], properties: { shard_id: int("Shard id") } } },
  { name: "shard_amend", description: "Add a dated note to a memory. Nothing already there is rewritten.",
    inputSchema: { type: "object", required: ["shard_id", "note"], properties: { shard_id: int("Shard id"), note: str("What to add"),
      confirm_title: str("Current title, to be sure of the target") } } },
  { name: "shard_retract", description: "Mark a memory as no longer true, keeping it with the reason.",
    inputSchema: { type: "object", required: ["shard_id", "reason"], properties: { shard_id: int("Shard id"), reason: str("Why"),
      confirm_title: str("Current title, to be sure of the target") } } },
  { name: "shard_forget", description: "Permanently delete a memory, including its Google Drive file. Cannot be undone.",
    inputSchema: { type: "object", required: ["shard_id", "confirm_title"], properties: { shard_id: int("Shard id"),
      confirm_title: str("The memory's exact current title") } } },
  { name: "recall_window", description: "Most recent memories, newest first; optionally filtered by a query.",
    inputSchema: { type: "object", properties: { query: str("Optional filter"), limit: int("Max results (default 20)") } } },
  { name: "mark_utility", description: "Mark whether a memory was useful, so it ranks higher or lower.",
    inputSchema: { type: "object", required: ["shard_id", "worked"], properties: { shard_id: int("Shard id"), worked: { type: "boolean" } } } },
  { name: "get_memory_stats", description: "How many memories you have and how many are in your Google Drive.",
    inputSchema: { type: "object", properties: {} } },
  { name: "sync_drive", description: "Copy any memories not yet in your Google Drive into it.",
    inputSchema: { type: "object", properties: {} } },
  { name: "restore_from_drive", description: "Rebuild the search index from the memory files in your Google Drive.",
    inputSchema: { type: "object", properties: {} } },
  { name: "relay_create_leg", description: "Create a handoff leg on your own relay board.",
    inputSchema: { type: "object", required: ["goal"], properties: { goal: str("One-line goal"), target: str("Who it is for (default @all)"),
      body: str("Details"), branch: str("Branch (default main)"), stack: str("Stack (default python)") } } },
  { name: "relay_open_legs", description: "List your open handoff legs, newest first.",
    inputSchema: { type: "object", properties: { limit: int("Max results (default 15)") } } },
  { name: "relay_claim_leg", description: "Claim an open leg so two agents do not do the same work.",
    inputSchema: { type: "object", required: ["leg_id"], properties: { leg_id: str("Leg id"), claimed_by: str("Who is claiming it") } } },
  { name: "relay_ack_leg", description: "Close a leg with proof of the work.",
    inputSchema: { type: "object", required: ["leg_id", "code_artifact", "test_result"], properties: { leg_id: str("Leg id"),
      code_artifact: str("What was changed"), test_result: str("How it was verified"), observer_node: str("Who verified it") } } },
];

export async function callTool(env, tenant, name, args = {}, deps = {}) {
  switch (name) {
    case "capture_experience": return capture(env, tenant, args, deps);
    case "get_shard": return JSON.stringify(await getShard(env, tenant, args));
    case "shard_amend": return JSON.stringify(await amendShard(env, tenant, args, deps));
    case "shard_retract": return JSON.stringify(await retractShard(env, tenant, args, deps));
    case "shard_forget": return JSON.stringify(await forgetShard(env, tenant, args, deps));
    case "search": return fmt(await search(env, tenant, args.query, args.limit || 5), "No matching memories.");
    case "recall_memory": return fmt(await search(env, tenant, args.query, args.limit || 3), "No matching memories.");
    case "search_context": {
      const rows = await search(env, tenant, args.query, args.limit || 5);
      return rows.length ? "--- CONTEXT SEARCH RESULTS ---\n" + fmt(rows, "") : "No context events found.";
    }
    case "recall_window": {
      const rows = args.query ? await search(env, tenant, args.query, args.limit || 20) : await recent(env, tenant, args.limit);
      return fmt(rows, "No memories yet.");
    }
    case "mark_utility": {
      const r = await env.DB.prepare("UPDATE shards SET utility = utility + ? WHERE tenant_id = ? AND id = ?")
        .bind(args.worked ? 1 : -1, tenant.id, Number(args.shard_id)).run();
      return r.meta && r.meta.changes === 0 ? `No shard ${args.shard_id}.` : `Marked shard ${args.shard_id} as ${args.worked ? "useful" : "not useful"}.`;
    }
    case "get_memory_stats": {
      const r = await env.DB.prepare("SELECT COUNT(*) AS n, SUM(drive_id IS NOT NULL) AS d FROM shards WHERE tenant_id = ?").bind(tenant.id).first();
      return `NouGen memory (Google Drive)\n - Shards: ${r.n || 0}\n - In your Drive: ${r.d || 0}`;
    }
    case "sync_drive": return syncDrive(env, tenant, deps);
    case "restore_from_drive": return restoreFromDrive(env, tenant, deps);
    case "relay_create_leg": return JSON.stringify(await relayCreate(env, tenant, args));
    case "relay_open_legs": return JSON.stringify(await relayOpen(env, tenant, args));
    case "relay_claim_leg": return JSON.stringify(await relayClaim(env, tenant, args));
    case "relay_ack_leg": return JSON.stringify(await relayAck(env, tenant, args));
    default: throw Object.assign(new Error("Unknown tool: " + name), { code: -32602 });
  }
}

async function rpc(env, tenant, msg, deps) {
  const { id, method, params = {} } = msg || {};
  const ok = (result) => ({ jsonrpc: "2.0", id, result });
  if (method === "initialize") return ok({ protocolVersion: params.protocolVersion || PROTOCOL, capabilities: { tools: {} },
    serverInfo: { name: "nougen-drive", version: "1" }, tenant_id: tenant.id });
  if (method === "tools/list") return ok({ tools: TOOLS });
  if (method === "ping") return ok({});
  if (method === "tools/call") {
    try {
      return ok({ content: [{ type: "text", text: await callTool(env, tenant, params.name, params.arguments || {}, deps) }] });
    } catch (e) {
      if (e.code) return { jsonrpc: "2.0", id, error: { code: e.code, message: e.message } };
      return ok({ content: [{ type: "text", text: "Error: " + e.message }], isError: true });
    }
  }
  if (id === undefined) return null; // notification
  return { jsonrpc: "2.0", id, error: { code: -32601, message: "Method not found: " + method } };
}

const json = (obj, status = 200) => new Response(JSON.stringify(obj), { status, headers: { "content-type": "application/json" } });

async function secretMatches(given, want) {
  if (!given || !want) return false;
  return (await sha256Hex(given)) === (await sha256Hex(want));
}

export default {
  async fetch(req, env, ctx, deps = {}) {
    const url = new URL(req.url);
    if (url.pathname === "/health") return new Response("ok");
    // Called only by join.nougenai.com, with the shared provisioning secret.
    if (url.pathname === "/provision" && req.method === "POST") {
      if (!(await secretMatches(req.headers.get("x-provision-secret"), env.DRIVE_PROVISION_SECRET))) return json({ error: "forbidden" }, 403);
      const b = await req.json().catch(() => ({}));
      try {
        const t = await provisionTenant(env, b.email, b.refresh_token);
        return json({ ...t, node_url: `${url.origin}/t/${t.tenant_id}` });
      } catch (e) { return json({ error: e.message }, 400); }
    }
    const m = url.pathname.match(/^\/t\/([^/]+)\/mcp\/?$/);
    if (!m) return new Response("Not found", { status: 404 });
    if (req.method !== "POST") return new Response("Method not allowed", { status: 405 });
    const auth = req.headers.get("x-ngs-token") || (req.headers.get("authorization") || "").replace(/^Bearer\s+/i, "");
    const tenant = await tenantFor(env, m[1], auth);
    if (!tenant) return json({ error: "unauthorized" }, 401);
    const body = await req.json().catch(() => null);
    if (!body) return json({ jsonrpc: "2.0", id: null, error: { code: -32700, message: "Parse error" } }, 400);
    if (Array.isArray(body)) {
      const out = (await Promise.all(body.map((b) => rpc(env, tenant, b, deps)))).filter(Boolean);
      return out.length ? json(out) : new Response(null, { status: 202 });
    }
    const out = await rpc(env, tenant, body, deps);
    return out ? json(out) : new Response(null, { status: 202 });
  },
};
