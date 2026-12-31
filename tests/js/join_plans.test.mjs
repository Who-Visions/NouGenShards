// Paid plans beside the free signup: Plus, Pro and Max through nougen-billing.
// Run: node --test tests/js/join_plans.test.mjs
import test from "node:test";
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import worker, { PLANS, emailTenantId } from "../../workers/join/worker.js";

const SITE_TOKEN = "fake-site-token";
const EMAIL = "pat@example.com";

// Stands in for the nougen-billing service binding.
function fakeBilling({ active = false, fail = "" } = {}) {
  const calls = [];
  return {
    calls,
    fetch: async (url, init = {}) => {
      const u = new URL(url);
      const body = init.body ? JSON.parse(init.body) : null;
      calls.push({ path: u.pathname, search: u.searchParams, body, auth: init.headers.authorization });
      const res = (o, status = 200) => new Response(JSON.stringify(o), { status });
      if (u.pathname === fail) return res({ error: "secret detail" }, 500);
      if (u.pathname === "/entitlement") return res({ active });
      if (u.pathname === "/checkout") return res({ url: "https://checkout.stripe.test/s/1" });
      return res({ url: "https://billing.stripe.test/p/1" });
    },
  };
}
const kv = () => {
  const m = new Map();
  return { m, get: async (k) => m.get(k) ?? null, put: async (k, v) => { m.set(k, String(v)); } };
};
const envWith = (billing) => ({ GOOGLE_CLIENT_ID: "cid", GOOGLE_CLIENT_SECRET: "test-client-secret", TENANTS: kv(),
  ...(billing ? { BILLING: billing, BILLING_SITE_TOKEN: SITE_TOKEN } : {}) });
const get = (env, path, headers) => worker.fetch(new Request("https://join.example" + path, { headers }), env);
const b64url = (s) => Buffer.from(s).toString("base64url");

async function signIn(env, path) {
  const start = await get(env, path);
  assert.equal(start.status, 302);
  const state = start.headers.get("set-cookie").match(/__Host-nj_state=([^;]+)/)[1];
  const idToken = "h." + b64url(JSON.stringify({ iss: "https://accounts.google.com", aud: "cid", email: EMAIL, email_verified: true })) + ".s";
  const real = globalThis.fetch;
  globalThis.fetch = async () => new Response(JSON.stringify({ id_token: idToken }));
  try {
    return await get(env, `/google/callback?state=${encodeURIComponent(state)}&code=x`, { cookie: `__Host-nj_state=${state}` });
  } finally { globalThis.fetch = real; }
}

test("the plans are monthly Plus $20, Pro $100 and Max $200", () => {
  assert.deepEqual(Object.values(PLANS).map((p) => [p.name, p.price, p.lookup_key]), [
    ["Plus", 20, "nougen_plus_month"], ["Pro", 100, "nougen_pro_month"], ["Max", 200, "nougen_max_month"],
  ]);
});

test("the landing page shows the prices beside the free signup", async () => {
  const html = await (await get(envWith(fakeBilling()), "/")).text();
  assert.match(html, /href="\/google\/start"/);
  for (const [id, p] of Object.entries(PLANS)) {
    assert.ok(html.includes(`href="/google/start?plan=${id}">Get ${p.name}</a>`));
    assert.ok(html.includes(`<p class="join-price">$${p.price}<small>a month</small></p>`));
  }
  assert.match(html, /renews every month until you cancel/);
  assert.match(html, /href="\/billing"/);
  assert.doesNotMatch(html, /\$99|a year|yearly|\u2014/i);
});

test("without billing bound the prices show and nothing can be bought", async () => {
  const env = envWith(null);
  const html = await (await get(env, "/")).text();
  assert.match(html, /\$100<small>a month<\/small>/);
  assert.match(html, /Paid checkout is not open yet/);
  assert.doesNotMatch(html, /plan=/);
  for (const path of ["/google/start?plan=pro", "/billing"]) {
    const res = await get(env, path);
    assert.equal(res.status, 200);
    assert.match(await res.text(), /Nothing was charged/);
  }
});

test("the founders offer page does not sell a list price", async () => {
  const html = await (await get(envWith(fakeBilling()), "/?offer=founders")).text();
  assert.match(html, /Founders offer/);
  assert.doesNotMatch(html, /a month/);
});

test("choosing a plan signs in and goes to Stripe checkout, signed for this person", async () => {
  const billing = fakeBilling();
  const env = envWith(billing);
  const res = await signIn(env, "/google/start?plan=pro");
  assert.equal(res.status, 302);
  assert.equal(res.headers.get("location"), "https://checkout.stripe.test/s/1");
  assert.deepEqual(billing.calls.map((c) => c.path), ["/entitlement", "/checkout"]);
  assert.ok(billing.calls.every((c) => c.auth === "Bearer " + SITE_TOKEN));
  const { body } = billing.calls[1];
  const userId = await emailTenantId(EMAIL);
  assert.equal(body.site, "join");
  assert.equal(body.user_id, userId);
  assert.equal(body.lookup_key, "nougen_pro_month");
  assert.equal(body.email, EMAIL);
  assert.equal(body.success_url, "https://join.example/plan/done");
  assert.equal(body.cancel_url, "https://join.example/");
  const [exp, sig] = body.user_sig.split(".");
  assert.ok(Number(exp) - Date.now() / 1000 <= 121);
  assert.equal(sig, createHmac("sha256", SITE_TOKEN).update(`nougen-billing-uid-v1:join:${userId}:${exp}`).digest("hex"));
  assert.equal(env.TENANTS.m.size, 0, "nothing is provisioned before paying");
});

test("someone who already pays is sent to the portal, not sold a second plan", async () => {
  const billing = fakeBilling({ active: true });
  const res = await signIn(envWith(billing), "/google/start?plan=max");
  assert.equal(res.headers.get("location"), "https://billing.stripe.test/p/1");
  assert.deepEqual(billing.calls.map((c) => c.path), ["/entitlement", "/portal"]);
});

test("the billing link signs in and opens the portal", async () => {
  const billing = fakeBilling();
  const res = await signIn(envWith(billing), "/billing");
  assert.equal(res.headers.get("location"), "https://billing.stripe.test/p/1");
  assert.equal(billing.calls[0].body.return_url, "https://join.example/");
});

test("a billing failure sells nothing and shows no detail", async () => {
  for (const fail of ["/entitlement", "/checkout"]) {
    const billing = fakeBilling({ fail });
    const html = await (await signIn(envWith(billing), "/google/start?plan=plus")).text();
    assert.match(html, /Nothing was charged/);
    assert.doesNotMatch(html, /secret detail/);
    if (fail === "/entitlement") assert.equal(billing.calls.length, 1);
  }
});

test("an unknown plan is an ordinary free signup", async () => {
  const res = await get(envWith(fakeBilling()), "/google/start?plan=team");
  assert.doesNotMatch(res.headers.get("set-cookie"), /plan-/);
});

test("the checkout return page claims no payment", async () => {
  const html = await (await get(envWith(fakeBilling()), "/plan/done")).text();
  assert.match(html, /Set up on my computer/);
  assert.doesNotMatch(html, /payment received|you paid|thank you for your purchase/i);
});

test("the header links only to what the page really has", async () => {
  const closed = await (await get({}, "/")).text();
  assert.doesNotMatch(closed, /href="\/billing"/);
  const founders = await (await get(envWith(fakeBilling()), "/?offer=founders")).text();
  assert.doesNotMatch(founders, /href="#pricing"/);
  assert.doesNotMatch(founders, /href="\/billing"/);
});
