import test from "node:test";
import assert from "node:assert/strict";
import { handleRequest } from "../src/worker.js";

const videoId = "v1122334455";
const origin = "https://tube.example.com/mcp";
const env = {
  WHOART_ORIGIN: "https://vault.example.com",
  OAUTH_UPSTREAM: "https://fallback.example.com",
  SHARD_GATEWAY_TOKEN: "fixture-node-token",
};

function fixture() {
  const records = [];
  const writes = [];
  const faults = {
    search: undefined,
    failAt: undefined,
    failAfterCommit: false,
    noReceipt: false,
    captionsUnavailable: false,
  };
  let lookups = 0;
  let fallbackCalls = 0;
  const longCaption = Array.from({ length: 700 }, (_, i) => `Unique caption line ${i} for full ingest test.`).join(" ");
  const captionData = `<transcript><text start="0" dur="2">Hello world</text><text start="2" dur="2">Hello world ${longCaption}</text></transcript>`;
  const ok = (structuredContent) => Response.json({
    jsonrpc: "2.0", id: 1, result: { structuredContent, isError: false },
  });

  const fetchFn = async (input, init) => {
    const url = new URL(String(input));
    if (url.hostname === "www.youtube.com" && url.pathname === "/watch") {
      return new Response('"INNERTUBE_API_KEY":"testkey123"');
    }
    if (url.hostname === "www.youtube.com" && url.pathname === "/oembed") {
      return Response.json({ title: "Ingest Example", author_name: "Example" });
    }
    if (url.hostname === "www.youtube.com" && url.pathname === "/youtubei/v1/player") {
      return Response.json({
        videoDetails: { title: "Ingest Example", author: "Example", lengthSeconds: "42" },
        captions: { playerCaptionsTracklistRenderer: { captionTracks: [
          { languageCode: "en", baseUrl: "https://captions.example.com/en" },
        ] } },
      });
    }
    if (url.hostname === "captions.example.com") {
      return faults.captionsUnavailable ? new Response("unavailable", { status: 503 }) : new Response(captionData);
    }
    if (url.hostname === "fallback.example.com") {
      fallbackCalls++;
      return new Response("unexpected alternate writer", { status: 503 });
    }
    if (url.hostname === "vault.example.com" && url.pathname === "/mcp/") {
      const { name, arguments: args } = JSON.parse(init.body).params;
      if (name === "recall_memory") {
        lookups++;
        if (faults.search === "transport") return new Response("unavailable", { status: 503 });
        if (faults.search === "malformed") return ok({ hits: "not an array" });
        if (faults.search === "partial") return ok({ hits: records, complete: false });
        if (faults.search === "trailer") return ok([{ id: "federation_meta", event_type: "FEDERATION_STATUS" }]);
        if (faults.search === "blocks") return Response.json({
          jsonrpc: "2.0", id: 1, result: {
            content: records.map((row) => ({ type: "text", text: JSON.stringify(row) })), isError: false,
          },
        });
        if (faults.search === "rpc") return Response.json({
          jsonrpc: "2.0", id: 1, result: { content: [{ type: "text", text: "unavailable" }], isError: true },
        });
        return ok({ result: records.slice(0, args.limit) });
      }
      assert.equal(name, "capture_experience");
      writes.push(args);
      if (faults.noReceipt) return ok({ captured: false, reason: "rejected" });
      const duplicate = records.find((row) => row.body === args.content);
      if (duplicate) return ok({
        captured: false, reason: "duplicate", durable: true,
        existing_shard_id: duplicate.id, existing_db_index: duplicate._db_index,
      });
      const drop = writes.length === faults.failAt;
      if (!drop || faults.failAfterCommit) records.push({
        id: records.length + 1, _db_index: 3, title: args.title, tags: args.tags, body: args.content,
      });
      if (drop) throw new Error("fixture transport interrupted");
      return ok({ captured: true, shard_id: records.at(-1).id, db_index: 3 });
    }
    return new Response("not found", { status: 404 });
  };

  async function rpc(name = "tube_ingest", args = {}) {
    const req = new Request(origin, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        jsonrpc: "2.0", id: 1, method: "tools/call",
        params: { name, arguments: { url: videoId, ...args } },
      }),
    });
    return (await (await handleRequest(req, env, fetchFn)).json()).result;
  }

  return { records, writes, faults, rpc, lookups: () => lookups, fallbackCalls: () => fallbackCalls };
}

test("interrupted multipart ingest resumes only missing parts through the MCP tool", async () => {
  const f = fixture();
  f.faults.failAt = 2;
  const interrupted = await f.rpc();
  assert.equal(interrupted.isError, true);
  assert.match(interrupted.content[0].text, /stopped at part 2\/2/);
  assert.equal(f.records.length, 1);
  assert.equal(f.records[0].tags.includes(`tube:${videoId}`), false);
  assert.equal((await f.rpc("tube_dedupe_check")).structuredContent.exists, false);

  const resumed = await f.rpc();
  assert.equal(resumed.isError, false);
  assert.equal(resumed.structuredContent.parts_count, 2);
  assert.deepEqual(resumed.structuredContent.shards.map((p) => [p.part, p.status, p.shard_id, p.db_index]), [
    [1, "already_stored", 1, 3], [2, "captured", 2, 3],
  ]);
  assert.equal(f.writes.length, 3);
  assert.equal(f.records.length, 2);
  assert.ok(f.records[1].tags.includes(`tube:${videoId}`));
  assert.equal((await f.rpc("tube_dedupe_check")).structuredContent.exists, true);

  const repeated = await f.rpc();
  assert.equal(repeated.isError, false);
  assert.equal(repeated.structuredContent.skipped_duplicate, true);
  assert.equal(f.writes.length, 3);
  assert.equal(f.fallbackCalls(), 0);
});

test("lost reply after commit does not replay the write on another route", async () => {
  const f = fixture();
  f.faults.failAt = 1;
  f.faults.failAfterCommit = true;
  assert.equal((await f.rpc()).isError, true);
  assert.equal(f.records.length, 1);
  assert.equal(f.writes.length, 1);
  assert.equal(f.fallbackCalls(), 0);
  const recovered = await f.rpc();
  assert.equal(recovered.isError, false);
  assert.deepEqual(recovered.structuredContent.shards.map((p) => p.status), ["already_stored", "captured"]);
  assert.equal(f.writes.length, 2);
});

test("resumes legacy partial records by durable duplicate receipt without storing them again", async () => {
  const f = fixture();
  f.faults.failAt = 2;
  await f.rpc();
  f.records[0].tags = JSON.stringify(["nougentube", `tube:${videoId}`, "part:1/2", "lang:en"]);
  assert.equal((await f.rpc("tube_dedupe_check")).structuredContent.exists, false);
  const recovered = await f.rpc();
  assert.equal(recovered.isError, false);
  assert.equal(recovered.structuredContent.shards[0].status, "already_stored");
  assert.equal(recovered.structuredContent.shards[0].shard_id, 1);
  assert.equal(f.records.length, 2);
});

test("legacy completeness checks include parts beyond the first 20 hits", async () => {
  const f = fixture();
  for (let id = 1; id <= 21; id++) {
    f.records.push({ id, tags: [`tube:${videoId}`, `part:${id}/21`, "lang:en"] });
  }
  assert.equal((await f.rpc("tube_dedupe_check")).structuredContent.exists, true);
  f.records.pop();
  assert.equal((await f.rpc("tube_dedupe_check")).structuredContent.exists, false);
});

test("a saturated receipt search fails closed before ingest writes", async () => {
  const f = fixture();
  for (let id = 1; id <= 2560; id++) f.records.push({ id, tags: [] });
  const result = await f.rpc();
  assert.equal(result.isError, true);
  assert.match(result.content[0].text, /lookup reached its limit/);
  assert.equal(f.writes.length, 0);
});

test("a legacy final duplicate completes only after missing parts land", async () => {
  const f = fixture();
  await f.rpc();
  f.records.shift();
  f.records[0].id = 1;
  f.records[0].tags = [`tube:${videoId}`, "part:2/2", "lang:en"];
  assert.equal((await f.rpc("tube_dedupe_check")).structuredContent.exists, false);
  const resumed = await f.rpc();
  assert.deepEqual(resumed.structuredContent.shards.map(p => p.status), ["captured", "already_stored"]);
  assert.equal((await f.rpc("tube_dedupe_check")).structuredContent.exists, true);
  assert.equal(f.records.filter(row => row.body === f.records[0].body).length, 1);
});

test("a failed legacy completion write leaves dedupe false until retry", async () => {
  const f = fixture();
  await f.rpc();
  f.records[1].tags = [`tube:${videoId}`, "part:2/2", "lang:en"];
  f.faults.failAt = f.writes.length + 2;
  assert.equal((await f.rpc()).isError, true);
  assert.equal((await f.rpc("tube_dedupe_check")).structuredContent.exists, false);
  assert.equal((await f.rpc()).isError, false);
  assert.equal((await f.rpc("tube_dedupe_check")).structuredContent.exists, true);
});

test("irrelevant content mentioning the video ID is not a receipt", async () => {
  const f = fixture();
  f.records.push({ id: 1, _db_index: 3, body: `note about ${videoId}`, tags: ["other"] });
  assert.equal((await f.rpc("tube_dedupe_check")).structuredContent.exists, false);
  assert.equal((await f.rpc()).isError, false);
  assert.equal(f.writes.length, 2);
});

for (const failure of ["transport", "rpc", "malformed", "partial", "trailer"]) {
  test(`receipt lookup ${failure} stops ingest before any write`, async () => {
    const f = fixture();
    f.faults.search = failure;
    assert.equal((await f.rpc()).isError, true);
    assert.equal(f.lookups(), 1);
    assert.equal(f.writes.length, 0);
    assert.equal(f.fallbackCalls(), 0);
  });
}

test("an unconfirmed capture cannot advance to later parts", async () => {
  const f = fixture();
  f.faults.noReceipt = true;
  const result = await f.rpc();
  assert.equal(result.isError, true);
  assert.match(result.content[0].text, /stopped at part 1\/2/);
  assert.equal(f.writes.length, 1);
  assert.equal(f.records.length, 0);
});

test("a transcript outage after a partial ingest cannot publish a completion stub", async () => {
  const f = fixture();
  f.faults.failAt = 2;
  assert.equal((await f.rpc()).isError, true);
  f.faults.captionsUnavailable = true;
  // Change the requested language to bypass the in-memory transcript cache.
  const interrupted = await f.rpc("tube_ingest", { lang: "fr" });
  assert.equal(interrupted.isError, true);
  assert.match(interrupted.content[0].text, /no replacement stub/);
  const forced = await f.rpc("tube_ingest", { lang: "fr", force: true });
  assert.equal(forced.isError, true);
  assert.match(forced.content[0].text, /no replacement stub/);
  assert.equal(f.records.length, 1);
  assert.equal(f.writes.length, 2);
});

test("dry run distills parts without receipt lookup or capture", async () => {
  const f = fixture();
  f.faults.search = "transport";
  const result = await f.rpc("tube_ingest", { dry_run: true });
  assert.equal(result.isError, false);
  assert.equal(result.structuredContent.parts_count, 2);
  assert.equal(f.lookups(), 0);
  assert.equal(f.writes.length, 0);
});

test("a single receipt returned as one content block still resumes", async () => {
  const f = fixture();
  f.faults.failAt = 2;
  await f.rpc();
  assert.equal(f.records.length, 1);
  f.faults.search = "blocks";
  f.faults.failAt = undefined;
  const resumed = await f.rpc();
  assert.equal(resumed.isError, false, JSON.stringify(resumed));
  assert.equal(f.writes.length, 3);
  assert.equal(resumed.structuredContent.shards[0].status, "already_stored");
  assert.equal(f.records.length, 2);
});
