// nougen-join: universal, self-serve NouGen node onboarding at join.<zone>.
//
//   GET  /                 landing: "Continue with Google"
//   GET  /google/start     -> Google consent (openid email), state cookie
//   GET  /google/callback  verified email -> provision (idempotent) -> /j/<code>
//   GET  /j/<code>         one-button page (OS detected)
//   GET  /j/<code>/setup   Windows "Set up NouGen.cmd"
//   GET  /j/<code>/setup.sh  macOS / Linux one-file setup
//   GET  /google/start?plan=plus|pro|max  sign in, then Stripe Checkout
//   GET  /billing               sign in, then the Stripe billing portal
//   GET  /plan/done             where Checkout returns to
//   GET  /privacy, /terms, /health
//
// Provisioning mirrors nougen_shards.tenant_onboard: a collision-resistant tunnel
// identity derived from the full normalized email, a proxied CNAME <id>-<hex>.<zone>,
// ingress -> 127.0.0.1:<port>, and KV records allow:/tenant:/tunnel:<email>.
//
// Abuse limits: verified Google email required; at most JOIN_MAX_PER_IP_DAY new
// tenants per client IP per day; links expire (LINK_TTL_DAYS).
//
// Bindings: TENANTS (KV), BILLING (service: nougen-billing, optional).
// Secrets: CF_API_TOKEN, GOOGLE_CLIENT_SECRET, BILLING_SITE_TOKEN (optional).
// Paid checkout is off unless both BILLING and BILLING_SITE_TOKEN are bound.
// Vars: CF_ACCOUNT_ID, CF_ZONE_ID, ZONE_NAME, GOOGLE_CLIENT_ID, NODE_PORT,
//       JOIN_MAX_PER_IP_DAY, LINK_TTL_DAYS.

const CF = "https://api.cloudflare.com/client/v4";
export const DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.appdata";
const enc = new TextEncoder();

const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
// The supervisor keeps every account on a computer online (tools/nougen-supervisor).
// Each file is pinned by SHA-256: setup refuses a download that does not match.
export const SUPERVISOR = {
  version: "1.4.0",
  base: "https://github.com/Who-Visions/NouGenShards/releases/download/supervisor-v1.4.0/",
  sha256: {
    "windows-amd64.exe": "e17168fcaf0c691fe008588c1789a7e2f1d0d8e6dbed2c113f9bbc82945e54ca",
    "windows-arm64.exe": "4e23fa2d94833648fda35938d4c02887f857ecdc6605095814b015d0662a3b3f",
    "darwin-arm64": "81caa546f747c1861392365ba93ffca91e5099e7d0ff6f7ffc8cd8a29264a941",
    "darwin-amd64": "9e6869cfb7640d05786895774116f2e3e4d8d7b96cbc69ff61d9a69fd23b62ad",
    "linux-amd64": "035bd1c4cac10e9550e4746de07061c9e37612fc86bdb4ee252b9c6a674966c7",
    "linux-arm64": "52902388f5d0dfc530a7736d666ac9fa2818431ac019476c80dc5414a12610cd",
  },
};
// What the supervisor reads for one account. One line of JSON, so it can sit
// inside a literal here-string or heredoc without any escaping rules applying.
export const nodeJson = (t) => JSON.stringify({ id: String(t.id), port: Number(t.port), token: String(t.token), tunnel: String(t.tunnel || ""), url: String(t.url || ""),
  // Present only when this account was provisioned on the relay (see relayProvision).
  ...(t.relay_url ? { relay_url: String(t.relay_url) } : {}) });

// The id the relay routes on: the first label of the node's public hostname,
// else the tenant id. Same rule as relay_id() in src/nougen_shards/relay_client.py,
// so the record written here is the one the node's client is looked up by.
export function relayId(t) {
  try {
    const host = new URL(String(t.url || "")).hostname;
    if (host.includes(".")) return host.split(".")[0].toLowerCase();
  } catch { /* no usable url: fall through to the id */ }
  return String(t.id).toLowerCase();
}

// What the relay expects for this account: key "relay:<id>", value sha256(token).
// Same shape as relayAuthRecord() in workers/relay/worker.js (a test compares them).
// The token itself is never written.
export async function relayAuthRecordFor(t) {
  return { key: "relay:" + relayId(t), value: await sha256Hex(t.token) };
}

// relayProvision makes the relay usable for an account and returns the address
// to put in its node.json, or "" when the relay is not available.
//
// It does nothing unless this deployment is given both the relay's address
// (RELAY_URL) and its auth store (RELAY_AUTH). The address must be TLS: the
// node sends its token to it. If the record cannot be written, no address is
// returned, so setup never points a node at a relay that would refuse it.
export async function relayProvision(env, t) {
  const url = String(env.RELAY_URL || "").trim();
  if (!url || !env.RELAY_AUTH) return "";
  if (!SAFE_RELAY_URL.test(url)) return "";
  try {
    const rec = await relayAuthRecordFor(t);
    if ((await env.RELAY_AUTH.get(rec.key)) !== rec.value) await env.RELAY_AUTH.put(rec.key, rec.value);
    return url;
  } catch {
    return "";
  }
}
const psq = (s) => String(s).replace(/'/g, "''");
const shq = (s) => String(s).replace(/'/g, "'\\''");
const rand = (n) => { const b = crypto.getRandomValues(new Uint8Array(n)); return btoa(String.fromCharCode(...b)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, ""); };
const hex = (n) => [...crypto.getRandomValues(new Uint8Array(n))].map((b) => b.toString(16).padStart(2, "0")).join("");
const slug = (s) => (String(s).toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 20) || "node");

async function sha256Hex(s) {
  const buf = await crypto.subtle.digest("SHA-256", enc.encode(String(s)));
  return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export async function emailTenantId(email) {
  const norm = String(email || "").trim().toLowerCase();
  const [local] = norm.split("@");
  const digest = (await sha256Hex(norm)).slice(0, 10);
  return `${slug(local).slice(0, 21)}-${digest}`;
}

export function tunnelIdFromToken(tok) {
  try {
    const b64 = String(tok || "").replace(/-/g, "+").replace(/_/g, "/");
    return JSON.parse(atob(b64)).t || null;
  } catch {
    return null;
  }
}

// ------------------------------------------------------------------ pages
// BEGIN GENERATED NOUGEN-CORE CSS
const JOIN_CSS = ":root {\n  --accent: #e8b86d;\n  --accent-2: #e8b86d;\n  --accent-green: #a9c79b;\n  --accent-purple: #c8bfad;\n  --accent-rgb: 232, 184, 109;\n  --bg: #141414;\n  --bg-gradient: var(--bg);\n  --cluster-gap: 1.25rem;\n  --control-ink: #141414;\n  --danger: #ffb4ab;\n  --fleet-card-min: 23rem;\n  --focus: #e8b86d;\n  --font-main: system-ui, sans-serif;\n  --font-mono: Consolas, monospace;\n  --line: #777777;\n  --line-body: 1.65;\n  --line-glow: #777777;\n  --motion-ease: ease-out;\n  --motion-fast: 120ms;\n  --muted: #bdb8ad;\n  --panel: #202020;\n  --panel-2: #282828;\n  --panel-hover: #333333;\n  --panel-solid: #202020;\n  --radius-lg: 4px;\n  --radius-md: 3px;\n  --radius-sm: 2px;\n  --reading-measure: 65ch;\n  --space-1: 0.25rem;\n  --space-2: 0.5rem;\n  --space-3: 0.75rem;\n  --space-4: 1rem;\n  --space-5: 1.5rem;\n  --space-6: 2rem;\n  --status-conflict-bg: rgba(255, 180, 171, 0.12);\n  --status-conflict-border: #ffb4ab;\n  --status-conflict-text: #ffb4ab;\n  --status-offline-bg: rgba(189, 184, 173, 0.10);\n  --status-offline-border: #777777;\n  --status-offline-text: #bdb8ad;\n  --status-pending-bg: rgba(232, 184, 109, 0.12);\n  --status-pending-border: #e8b86d;\n  --status-pending-text: #e8b86d;\n  --status-sim-bg: rgba(189, 184, 173, 0.10);\n  --status-sim-border: #777777;\n  --status-sim-text: #bdb8ad;\n  --status-verified-bg: rgba(169, 199, 155, 0.12);\n  --status-verified-border: #a9c79b;\n  --status-verified-text: #a9c79b;\n  --target-min: 1.5rem;\n  --target-touch: 2.75rem;\n  --text: #f2eee6;\n  --type-body: 1rem;\n  --type-meta: 0.8125rem;\n  --warn: #e8b86d;\n  --workbench-width: 87.5rem;\n}\n:root[data-theme=\"dark\"] {\n\n}\n:root[data-theme=\"light\"] {\n  --accent: #765013;\n  --accent-2: #765013;\n  --bg: #f5f1e8;\n  --control-ink: #ffffff;\n  --danger: #a62520;\n  --focus: #765013;\n  --line: #76716a;\n  --muted: #555047;\n  --panel: #ffffff;\n  --panel-2: #eee9df;\n  --panel-hover: #e1dbce;\n  --panel-solid: #ffffff;\n  --status-conflict-bg: rgba(166, 37, 32, 0.10);\n  --status-conflict-border: #a62520;\n  --status-conflict-text: #a62520;\n  --status-offline-bg: rgba(85, 80, 71, 0.08);\n  --status-offline-border: #76716a;\n  --status-offline-text: #555047;\n  --status-pending-bg: rgba(118, 80, 19, 0.10);\n  --status-pending-border: #765013;\n  --status-pending-text: #765013;\n  --status-sim-bg: rgba(85, 80, 71, 0.08);\n  --status-sim-border: #76716a;\n  --status-sim-text: #555047;\n  --status-verified-bg: rgba(20, 90, 50, 0.10);\n  --status-verified-border: #145a32;\n  --status-verified-text: #145a32;\n  --text: #202020;\n}\n\n:where(a, button, input, select, textarea, [tabindex]):focus-visible {\n  outline: 2px solid var(--focus);\n  outline-offset: 3px;\n}\n@media (prefers-reduced-motion: reduce) {\n  *, *::before, *::after { animation: none !important; transition: none !important; scroll-behavior: auto !important; }\n}\n\n/* Warm join theme: matches the nougenai.com contact page (gold-to-coral action,\n   amber eyebrow pill, emerald accent dot, nested dark cards). */\n:root:not([data-theme=\"light\"]) {\n  --bg: #0d0d0d;\n  --bg-gradient: var(--bg);\n  --panel: #141414;\n  --panel-2: #1b1b1b;\n  --panel-hover: #222222;\n  --panel-solid: #141414;\n  --line: #262626;\n  --line-glow: #262626;\n  --muted: #9a9a9a;\n  --join-amber: #d9a75a;\n  --join-amber-bg: #231c12;\n  --join-amber-border: #3d311e;\n  --join-emerald: #34d399;\n  --join-emerald-bg: #132720;\n  --join-emerald-border: #1f4236;\n  --join-cta-bg: #e2b86b;\n  --join-cta-hover: #d9a75a;\n  --join-cta-ink: #111111;\n}\n\n/* Light theme: same roles, darker inks so the warm accents keep contrast on a pale background. */\n:root[data-theme=\"light\"] {\n  --join-amber: #765013;\n  --join-amber-bg: #f3e6cf;\n  --join-amber-border: #d8bf91;\n  --join-emerald: #145a32;\n  --join-emerald-bg: #dcefe3;\n  --join-emerald-border: #9cc9ad;\n  --join-cta-bg: #765013;\n  --join-cta-ink: #ffffff;\n  --join-cta-hover: #5e400f;\n}\n\n* {\n  box-sizing: border-box;\n}\n\nbody {\n  min-height: 100vh;\n  margin: 0;\n  display: flex;\n  flex-direction: column;\n  justify-content: space-between;\n  gap: var(--space-5);\n  padding: var(--space-5) var(--space-4);\n  font-family: var(--font-main);\n  font-size: var(--type-body);\n  line-height: var(--line-body);\n  color: var(--text);\n  background: var(--bg);\n  -webkit-font-smoothing: antialiased;\n}\n\n.join-bar {\n  width: 100%;\n  max-width: 61.25rem;\n  margin: 0 auto;\n  display: flex;\n  align-items: center;\n  justify-content: space-between;\n  gap: var(--space-3);\n  font-size: var(--type-meta);\n  color: var(--muted);\n}\n\n.join-wordmark {\n  color: var(--text);\n  font-weight: 800;\n  font-size: 1.25rem;\n  letter-spacing: -0.02em;\n  text-decoration: none;\n}\n\n.join-dot {\n  color: var(--join-emerald, #34d399);\n  margin-left: 2px;\n}\n\n.join-pill {\n  display: inline-flex;\n  align-items: center;\n  gap: var(--space-2);\n  padding: 0.375rem var(--space-3);\n  border: 1px solid var(--line);\n  border-radius: 8px;\n  background: var(--panel);\n  font-family: var(--font-mono);\n  font-size: 0.6875rem;\n  letter-spacing: 0.04em;\n  text-transform: uppercase;\n  color: var(--muted);\n}\n\n.join-pill::before {\n  content: \"\";\n  width: 7px;\n  height: 7px;\n  border-radius: 2px;\n  background: var(--join-emerald, #34d399);\n}\n\n.join-card {\n  width: 100%;\n  max-width: 33.75rem;\n  margin: auto;\n  text-align: center;\n}\n\n.join-eyebrow {\n  display: inline-flex;\n  align-items: center;\n  gap: 0.375rem;\n  margin: 0 0 1.125rem;\n  padding: 0.375rem 0.875rem;\n  background: var(--join-amber-bg, var(--panel-2));\n  border: 1px solid var(--join-amber-border, var(--line));\n  border-radius: 8px;\n  color: var(--join-amber, var(--accent));\n  font-size: 0.6875rem;\n  font-weight: 600;\n  letter-spacing: 0.08em;\n  text-transform: uppercase;\n}\n\nh1 {\n  font-size: clamp(2.25rem, 7vw, 2.875rem);\n  font-weight: 800;\n  letter-spacing: -0.03em;\n  line-height: 1.1;\n  margin: 0 0 0.875rem;\n}\n\n.join-lead {\n  max-width: 28.75rem;\n  margin: 0 auto 1.75rem;\n  font-size: 0.9375rem;\n  color: var(--muted);\n}\n\n.join-panel {\n  background: var(--panel);\n  border: 1px solid var(--line);\n  border-radius: 18px;\n  padding: var(--space-5);\n  text-align: left;\n  box-shadow: 0 24px 60px rgba(0, 0, 0, 0.55);\n}\n\n.join-plans {\n  margin-top: var(--space-5);\n}\n\n.join-panel a:not(.join-action) {\n  color: var(--join-amber, var(--accent));\n  text-decoration: underline;\n  text-underline-offset: 2px;\n}\n\n.join-panel a:not(.join-action):hover {\n  color: var(--text);\n}\n\n.join-action {\n  width: 100%;\n  display: inline-flex;\n  align-items: center;\n  justify-content: center;\n  gap: var(--space-3);\n  min-height: var(--target-touch);\n  padding: 0.9375rem 1.375rem;\n  background: var(--join-cta-bg, var(--text));\n  color: var(--join-cta-ink, var(--bg));\n  border: none;\n  border-radius: 12px;\n  text-decoration: none;\n  font-weight: 700;\n  font-size: 0.9375rem;\n  transition: background-color var(--motion-fast) var(--motion-ease), transform 80ms ease;\n}\n\n.join-action:hover {\n  background: var(--join-cta-hover, var(--muted));\n}\n\n.join-action:active {\n  transform: translateY(1px);\n}\n\n.join-host {\n  display: inline-block;\n  margin: 0 0 var(--space-4);\n  padding: var(--space-1) var(--space-3);\n  border: 1px solid var(--line);\n  border-radius: 8px;\n  background: var(--panel-2);\n  font-family: var(--font-mono);\n  font-size: var(--type-meta);\n  overflow-wrap: anywhere;\n}\n\n.join-steps {\n  margin: 1.125rem 0 0;\n  padding: 1.125rem 0 0;\n  border-top: 1px solid var(--line);\n  list-style: none;\n  display: grid;\n  gap: 0.625rem;\n}\n\n.join-step {\n  display: grid;\n  grid-template-columns: 2.5rem 1fr;\n  gap: 0.875rem;\n  align-items: center;\n  background: var(--panel-2);\n  border: 1px solid var(--line);\n  border-radius: 12px;\n  padding: 0.875rem var(--space-4);\n  font-size: var(--type-meta);\n  line-height: 1.45;\n  color: var(--muted);\n  text-align: left;\n}\n\n.join-step-num {\n  width: 2.5rem;\n  height: 2.5rem;\n  display: inline-flex;\n  align-items: center;\n  justify-content: center;\n  border-radius: 10px;\n  background: var(--join-amber-bg, var(--panel));\n  border: 1px solid var(--join-amber-border, var(--line));\n  color: var(--join-amber, var(--text));\n  font-weight: 700;\n  font-size: 0.9375rem;\n}\n\n.join-step:last-child .join-step-num {\n  background: var(--join-emerald-bg, var(--panel));\n  border-color: var(--join-emerald-border, var(--line));\n  color: var(--join-emerald, var(--text));\n}\n\n.join-step strong {\n  color: var(--text);\n  font-weight: 600;\n}\n\n.join-meta,\nsmall {\n  color: var(--muted);\n  font-size: var(--type-meta);\n}\n\n.join-meta a {\n  color: var(--muted);\n  text-decoration: none;\n}\n\n.join-meta a:hover {\n  color: var(--text);\n}\n\n.join-hint {\n  margin: var(--space-3) 0 0;\n  color: var(--muted);\n  font-size: var(--type-meta);\n  text-align: center;\n}\n\ncode {\n  font-family: var(--font-mono);\n  font-size: var(--type-meta);\n  background: var(--panel-2);\n  border: 1px solid var(--line);\n  border-radius: 6px;\n  padding: 0.125rem var(--space-1);\n  overflow-wrap: anywhere;\n}\n\n/* Join landing: wide hero, step cards, price cards and closing band. */\n:root:not([data-theme=\"light\"]) { --join-hot: #ff7a4f; }\n:root[data-theme=\"light\"] { --join-hot: #9a3412; }\n.join-landing .join-bar, .join-wide { width: 100%; max-width: 72rem; margin-inline: auto; }\n.join-wide { display: flex; flex-direction: column; gap: clamp(3.5rem, 8vw, 6.5rem); padding-block: clamp(1.5rem, 5vw, 4rem); }\n.join-nav { display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-4); }\n.join-hero { display: grid; grid-template-columns: minmax(0, 7fr) minmax(0, 5fr); gap: clamp(2rem, 5vw, 3.5rem); align-items: center; }\n.join-hero > div { display: flex; flex-direction: column; align-items: flex-start; gap: var(--space-4); }\n.join-wide h1 { margin: 0; font-size: clamp(2.5rem, 5.2vw, 4.75rem); line-height: 1.02; letter-spacing: -0.045em; font-weight: 900; text-align: left; }\n.join-hot { display: block; width: fit-content; padding-bottom: 0.06em; color: var(--join-hot); }\n.join-wide h2 { margin: 0; font-size: clamp(1.9rem, 4.2vw, 3rem); line-height: 1.08; letter-spacing: -0.03em; font-weight: 900; }\n.join-wide .join-lead { max-width: 36rem; text-align: left; }\n.join-hero .join-panel { display: flex; flex-direction: column; align-items: flex-start; gap: var(--space-3); padding: 0; border: 0; background: none; box-shadow: none; }\n.join-wide .join-action { width: auto; min-height: 3.5rem; padding: 0 2rem; border: 0; border-radius: 1rem; background: var(--join-cta-bg); color: var(--join-cta-ink); font-size: 1.125rem; font-weight: 800; }\n.join-wide .join-action:hover { background: var(--join-cta-hover); }\n.join-demo { display: flex; flex-direction: column; gap: var(--space-3); padding: var(--space-5); border: 1px solid var(--line); border-radius: 1.75rem; background: var(--panel); box-shadow: 0 2.5rem 5rem -1.5rem rgba(0, 0, 0, 0.45); }\n.join-demo p { margin: 0; }\n.join-demo-tag { color: var(--muted); font-size: 0.75rem; font-weight: 700; letter-spacing: 0.14em; text-transform: uppercase; }\n.join-bubble { padding: var(--space-3) var(--space-4); border: 1px solid var(--line); border-radius: 1.125rem; background: var(--panel-2); }\n.join-bubble b { display: block; color: var(--muted); font-size: 0.75rem; text-transform: uppercase; }\n.join-you { border-color: var(--join-amber-border); background: var(--join-amber-bg); }\n.join-you b { color: var(--join-amber); }\n.join-demo .join-kept { color: var(--join-emerald); font-size: 0.875rem; font-weight: 600; }\n.join-how { display: flex; flex-direction: column; gap: var(--space-5); }\n.join-how .join-steps { display: grid; border: 0; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: var(--space-4); margin: 0; padding: 0; list-style: none; counter-reset: none; }\n.join-how .join-step { display: flex; flex-direction: column; align-items: flex-start; gap: var(--space-3); margin: 0; padding: var(--space-5); border: 1px solid var(--line); border-radius: 1.5rem; background: var(--panel); text-align: left; }\n.join-how .join-step-num { width: auto; height: auto; border: 0; background: none; padding: 0; color: var(--join-amber); font-size: 3.5rem; line-height: 1; font-weight: 900; letter-spacing: -0.04em; }\n.join-how .join-step strong { display: block; margin-bottom: var(--space-2); font-size: 1.375rem; }\n.join-how .join-step span span, .join-how .join-step > span:last-child { overflow-wrap: anywhere; }\n.join-wide .join-plans { display: flex; flex-direction: column; gap: var(--space-3); margin: 0; padding: 0; border: 0; background: none; box-shadow: none; }\n.join-wide .join-plans p { margin: 0; }\n.join-tiers { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: var(--space-4); margin-block: var(--space-4); }\n.join-tier { display: flex; flex-direction: column; align-items: stretch; gap: var(--space-3); padding: var(--space-5) var(--space-4); border: 1px solid var(--line); border-radius: 1.5rem; background: var(--panel); }\n.join-tier h3 { margin: 0; font-size: 1.375rem; }\n.join-price { font-size: 3.25rem; line-height: 1; font-weight: 900; letter-spacing: -0.04em; }\n.join-price small { margin-left: 0.4rem; color: var(--muted); font-size: 0.875rem; font-weight: 500; letter-spacing: 0; }\n.join-tier ul { flex: 1; margin: 0; padding: 0; list-style: none; }\n.join-tier li { padding-left: 1.4rem; text-indent: -1.4rem; }\n.join-tier li::before { content: \"\\2713\"; display: inline-block; width: 1.4rem; text-indent: 0; color: var(--join-emerald); font-weight: 800; }\n.join-tier-hot { border: 2px solid var(--join-amber); background: var(--join-amber-bg); }\n.join-tier-hot .join-price { color: var(--join-amber); }\n.join-wide .join-tier .join-action { min-height: 3rem; padding: 0 var(--space-3); border-radius: 0.875rem; font-size: 0.95rem; justify-content: center; box-shadow: none; }\n.join-wide .join-tier:not(.join-tier-hot) .join-action, .join-wide .join-tier:not(.join-tier-hot) .join-action:hover { background: none; border: 1px solid var(--join-amber-border); color: var(--text); }\n.join-closer { display: flex; flex-direction: column; align-items: center; gap: var(--space-5); padding: clamp(2.5rem, 7vw, 5rem) var(--space-4); border-radius: 2rem; background: var(--join-cta-bg); color: var(--join-cta-ink); text-align: center; }\n.join-wide .join-closer .join-action, .join-wide .join-closer .join-action:hover { background: var(--bg); color: var(--text); box-shadow: none; }\nbody.join-landing { justify-content: flex-start; }\n.join-landing footer { margin-top: auto; }\n.join-nav a { color: var(--muted); font-weight: 500; text-decoration: none; }\n.join-nav a:hover { color: var(--text); }\n.join-wide .join-lead, .join-wide .join-hint, .join-wide .join-eyebrow { margin-inline: 0; text-align: left; }\n.join-wide h2 { border: 0; padding: 0; }\n.join-wide .join-tier .join-hint { text-align: left; }\n.join-how .join-step .join-step-num, .join-how .join-step:last-child .join-step-num { background: none; color: var(--join-amber); box-shadow: none; }\n@media (max-width: 62rem) { .join-tiers { grid-template-columns: repeat(2, minmax(0, 1fr)); } }\n@media (max-width: 52rem) { .join-hero, .join-how .join-steps { grid-template-columns: minmax(0, 1fr); } .join-nav a { display: none; } }\n@media (max-width: 34rem) { .join-tiers { grid-template-columns: minmax(0, 1fr); } .join-wide .join-hero .join-action { width: 100%; justify-content: center; } }";
// END GENERATED NOUGEN-CORE CSS

export const shell = (title, body, wide = false) => new Response(`<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>${esc(title)}</title>
<style>${JOIN_CSS}</style></head><body${wide ? ' class="join-landing"' : ""}>
<header class="join-bar"><a class="join-wordmark" href="https://nougenai.com">NouGenAi<span class="join-dot" aria-hidden="true">•</span></a><span class="join-nav">${wide ? '<a href="#how">How it works</a>' : ""}${wide && body.includes('id="pricing"') ? '<a href="#pricing">Pricing</a>' : ""}${wide && body.includes('href="/billing"') ? '<a href="/billing">Manage plan</a>' : ""}<span class="join-pill" id="os-pill">Windows · Mac · Linux</span></span></header>
<main class="${wide ? "join-wide" : "join-card"}">${body}</main>
<footer class="join-bar join-meta"><span>Your memory stays on your computer</span><span><a href="/privacy">Privacy</a> · <a href="/terms">Terms</a></span></footer>
<script>(function(){var u=navigator.userAgent||"",o=/Windows/i.test(u)?"Windows":/Mac/i.test(u)?"macOS":/Linux/i.test(u)?"Linux":"";var e=document.getElementById("os-pill");if(o&&e)e.textContent=o+" ready";})();</script>
</body></html>`,
  { headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-store" } });

// Official multi-color Google "G" (Google sign-in branding guidelines).
const GOOGLE_G = `<svg width="18" height="18" viewBox="0 0 18 18" aria-hidden="true"><path fill="#4285F4" d="M17.64 9.2c0-.637-.057-1.251-.164-1.84H9v3.481h4.844c-.209 1.125-.843 2.078-1.796 2.717v2.258h2.908c1.702-1.567 2.684-3.874 2.684-6.615z"/><path fill="#34A853" d="M9 18c2.43 0 4.467-.806 5.956-2.18l-2.908-2.259c-.806.54-1.837.86-3.048.86-2.344 0-4.328-1.584-5.036-3.711H.957v2.332A8.997 8.997 0 0 0 9 18z"/><path fill="#FBBC05" d="M3.964 10.71A5.41 5.41 0 0 1 3.682 9c0-.593.102-1.17.282-1.71V4.958H.957A8.996 8.996 0 0 0 0 9c0 1.452.348 2.827.957 4.042l3.007-2.332z"/><path fill="#EA4335" d="M9 3.58c1.321 0 2.508.454 3.44 1.345l2.582-2.58C13.463.891 11.426 0 9 0A8.997 8.997 0 0 0 .957 4.958L3.964 7.29C4.672 5.163 6.656 3.58 9 3.58z"/></svg>`;

const step = (n, title, text) => `<li class="join-step"><span class="join-step-num">${n}</span><span><strong>${title}:</strong> ${text}</span></li>`;

// Offers a visitor can arrive from (nougenai.com/shards links /?offer=<name>).
// The name rides inside the signed Google state, so it is recorded on the
// tenant only when it came through this page; unknown names are ignored.
export const OFFERS = {
  founders: { eyebrow: "Founders offer", note: "Welcome, founder. Sign in the same way as everyone else, and we mark your account so your locked price is kept for you." },
};
export const offerOf = (name) => (Object.prototype.hasOwnProperty.call(OFFERS, name) ? name : "");
// Monthly paid plans beside the free signup. The Stripe prices live in the
// nougen-billing catalog and are found by lookup key; no price id is kept here.
export const PLANS = {
  plus: { name: "Plus", price: 20, lookup_key: "nougen_plus_month", blurb: "For individuals" },
  pro: { name: "Pro", price: 100, lookup_key: "nougen_pro_month", blurb: "For freelancers and solo businesses" },
  max: { name: "Max", price: 200, lookup_key: "nougen_max_month", blurb: "Our highest tier" },
};
export const planOf = (name) => (Object.prototype.hasOwnProperty.call(PLANS, name) ? name : "");
const planInPurpose = (purpose) => (String(purpose).startsWith("plan-") ? planOf(String(purpose).slice(5)) : "");
export const billingReady = (env) => Boolean(env.BILLING && env.BILLING_SITE_TOKEN);

const tier = (name, price, per, line, points, action, hot = false) => `<article class="join-tier${hot ? " join-tier-hot" : ""}">
<h3>${name}</h3>
<p class="join-hint">${line}</p>
<p class="join-price">$${price}${per ? "<small>a month</small>" : ""}</p>
<ul>${points.map((t) => `<li>${t}</li>`).join("")}</ul>
${action}
</article>`;
const POINTS = {
  plus: ["Everything in Free", "Paid personal license", "Cancel any time"],
  pro: ["Everything in Free", "Commercial use license", "Use it on client and company work"],
  max: ["Everything in Pro", "Commercial use license", "Cancel any time"],
};
const planTier = ([id, p], open) => tier(p.name, p.price, true, p.blurb, POINTS[id], open
  ? `<a class="join-action" href="/google/start?plan=${id}">Get ${p.name}</a>`
  : `<p class="join-host">${p.name}: not open yet</p>`, id === "pro");
const plansPanel = (open) => `<section class="join-panel join-plans" id="pricing" aria-label="Plans">
<h2>Simple pricing</h2>
<p class="join-lead">Start free. Upgrade when you use it for business.</p>
<div class="join-tiers">
${tier("Free", 0, false, "For trying it out", ["AI memory on your own computer", "Works with Claude, ChatGPT and Gemini", "Personal, non-commercial use"], '<a class="join-action" href="#top">Get started free</a>')}
${Object.entries(PLANS).map((entry) => planTier(entry, open)).join("\n")}
</div>
<p class="join-hint">Each plan covers one person. Prices in US dollars, billed monthly. Cancel any time. <a href="/terms">Terms</a></p>
<p class="join-hint">${open
  ? `A paid plan renews every month until you cancel. <a href="/billing">Manage or cancel your plan</a>.`
  : "Paid checkout is not open yet."}</p>
</section>`;
const CLOSER = `<section class="join-closer"><h2>Your AI has memory. Ours got shards.</h2>
<a class="join-action" href="/google/start">${GOOGLE_G}<span>Continue with Google</span></a></section>`;

// A visitor from an offer was told their locked price is kept, so that page
// does not sell them a list price.
const landing = (offer = "", open = false) => [LANDING, offer ? "" : plansPanel(open), CLOSER].join("\n")
  .replace('<p class="join-eyebrow">For people who use AI every day</p>', `<p class="join-eyebrow">${offer ? OFFERS[offer].eyebrow : "For people who use AI every day"}</p>`)
  .replaceAll('href="/google/start"', `href="/google/start${offer ? "?offer=" + offer : ""}"`)
  .replace('<section class="join-panel">', `${offer ? `<p class="join-hint join-offer">${esc(OFFERS[offer].note)}</p>\n` : ""}<section class="join-panel">`);
const LANDING = `<div class="join-hero" id="top">
<div>
<p class="join-eyebrow">For people who use AI every day</p>
<h1>Your AI got notes. <span class="join-hot">Ours got memory.</span></h1>
<p class="join-lead">Your brand colors. The client who hates blue. The fix that took you all night. NouGen saves each one as a shard, so Claude, ChatGPT and Gemini pick up where you left off instead of asking again.</p>
<section class="join-panel">
<a class="join-action" href="/google/start">${GOOGLE_G}<span>Continue with Google</span></a>
<p class="join-hint">Free for your own use. Only have your phone? <a href="/google/drive">Save to your Google Drive instead</a>, with nothing to install.</p>
</section>
</div>
<aside class="join-demo" aria-label="Example">
<p class="join-demo-tag">Example</p>
<p class="join-bubble join-you"><b>You, Monday</b>Remember, this client hates blue.</p>
<p class="join-bubble join-you"><b>You, three weeks later</b>Make me a flyer for that client.</p>
<p class="join-bubble"><b>Your AI, with NouGen</b>Done. I left out blue, since you told me they hate it.</p>
<p class="join-kept">Saved on your own computer</p>
</aside>
</div>
<section class="join-how" id="how">
<h2>Memory is the Discount.</h2>
<ol class="join-steps" aria-label="What happens next">
<li class="join-step"><span class="join-step-num">1</span><span><strong>Sign in with Google</strong>No new password. All we ask Google for is your email address.</span></li>
<li class="join-step"><span class="join-step-num">2</span><span><strong>Open one file</strong>Download it and open it. It does the setup for you, then shows you your page.</span></li>
<li class="join-step"><span class="join-step-num">3</span><span><strong>Connect your AI</strong>Add https://shards.nougenai.com/mcp to Claude, ChatGPT or Gemini, sign in with the same Google account, and start talking.</span></li>
</ol>
</section>`;

const PRIVACY = `<h1>Privacy</h1><section class="join-panel"><p>We use your Google sign-in only to read your email address, which names your node and lets you sign in again. We store your email, your node's address and its connection keys. We do not read your mail, contacts or files, and we do not sell or share your information.</p><p><strong>If you choose Google Drive</strong> (for people with no computer), Google also lets NouGen use one hidden folder in your Drive that only NouGen can see; we cannot see anything else in your Drive. Your memories are encrypted before they are saved there and in our search index. NouGen holds the keys so it can search for you, which means the operator could technically read them; remove access any time in your Google Account under Security, Third-party connections.</p><p>To remove your node and its records, sign in again and use the delete option, or write to <a href="mailto:privacy@nougenai.com">privacy@nougenai.com</a>.</p></section>`;
const TERMS = `<h1>Terms</h1><section class="join-panel"><p>Effective December 31, 2026. NouGen nodes, free or paid, are provided as is. Nodes used for anything unlawful or abusive are removed.</p>
<h2>1. Who this is between</h2><p>These terms are between you and Who Visions LLC ("NouGen", "we"). They cover paid NouGen plans and your use of NouGenShards while your plan is active. If you sign up for a company, you confirm you can agree for it. You must be 18 or older to buy a plan.</p>
<h2>2. What each plan lets you do</h2><p>Free, $0: one person, personal, learning and non-commercial use. Plus, $20 a month: one person, personal use. Pro, $100 a month: one person, business use. Max, $200 a month: one person, business use. Team, $25, $125 or $250 per seat a month: 2 seats minimum, one person per seat, business use at the $125 and $250 seats. Business use means using NouGenShards to earn money or to run a business. That includes internal company work and paid work for clients.</p>
<h2>3. Your business license</h2><p>While you pay for Pro, Max or a Team seat with business use, we give you a non-exclusive, non-transferable license to: install and run NouGenShards on computers and cloud servers you control; use it for your company's own work and for paid work you do for clients; change it for your own internal use; let a contractor use a seat while they work for you; keep backup copies. Each plan or seat is for one named person. You can move a seat to someone else when a person leaves or changes roles.</p>
<h2>4. What you make is yours</h2><p>Your data, your memories and the work you produce with NouGen belong to you. You can sell that work, and it stays yours after you cancel. NouGenShards itself still belongs to Who Visions LLC.</p>
<h2>5. What still needs a separate deal</h2><p>A plan does not let you: sell, rent or give away NouGenShards or changed copies of it; offer it to others as a hosted service, or build it into a product you sell; remove our name, trademarks or copyright notices; use our code to train or build an AI model, or paste our code into someone else's AI service, without our written permission. Connecting NouGen to the AI apps you use, and sending your own memories to them, is allowed. That is what NouGen is for. For anything else on this list, write to <a href="mailto:contact@whovisions.com">contact@whovisions.com</a>.</p>
<h2>6. Billing and renewal</h2><p>Your plan renews every month, or every year if you chose yearly, until you cancel. We show the price, how often you pay and how to cancel before you pay. We email you the same details after. If a price goes up, we email you at least 14 days before it applies to you. You can cancel first. For yearly plans, we email a reminder 30 to 45 days before renewal. Taxes may be added where the law requires them.</p>
<h2>7. Cancel any time</h2><p>Cancel online from your <a href="/billing">billing page</a>, or email <a href="mailto:contact@whovisions.com">contact@whovisions.com</a>. No call and no fee. Your plan stays active until the end of the time you paid for, then stops renewing. When a business plan ends, stop using NouGenShards for business. You can keep using it for personal use under the free license. Canceling does not delete memories stored on your own computer.</p>
<h2>8. Refunds</h2><p>Not happy with your first payment? Ask within 30 days and we refund it in full, once per customer. We always refund double charges and charges made by mistake. Other payments are not refunded unless the law requires it.</p>
<h2>9. Free use and older versions</h2><p>The Who Visions Source-Available License covers free use. If it conflicts with these terms, these terms win for paying customers while the plan is active. Third-party parts keep their own licenses. These terms do not take back rights you already had to an older copy.</p>
<h2>10. If something goes wrong</h2><p>If you break these terms, we email you and give you 30 days to fix it. We can suspend access right away for illegal use, abuse, a security risk or nonpayment. NouGen is provided as is. We do not promise it will be free of errors or always available. Keep your own backups. Neither side owes the other for lost profits, lost data or indirect losses. Neither side's total liability is more than what you paid us in the 12 months before the claim. These limits do not apply to fraud, to misuse of our code, to payments you owe, or where the law does not allow them.</p>
<h2>11. Changes, law and contact</h2><p>If we change these terms in a way that matters, we email you at least 14 days before. The change starts at your next renewal. New York law applies, along with any consumer rights where you live. Questions go to <a href="mailto:contact@whovisions.com">contact@whovisions.com</a>.</p></section>`;

// ------------------------------------------------------------------ billing
// join is one "site" of nougen-billing. It vouches for the signed-in person
// with a short signature over a user id derived from the Google email, the
// same id their tenant gets, so paying needs no node to exist yet.
const BILLING_SITE = "join";

export async function billingUserSig(token, userId, now = Date.now()) {
  const exp = Math.floor(now / 1000) + 120;
  const key = await crypto.subtle.importKey("raw", enc.encode(token), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const sig = new Uint8Array(await crypto.subtle.sign("HMAC", key, enc.encode(`nougen-billing-uid-v1:${BILLING_SITE}:${userId}:${exp}`)));
  return `${exp}.${[...sig].map((b) => b.toString(16).padStart(2, "0")).join("")}`;
}

// Over the service binding, so the host name is only a placeholder.
async function billing(env, path, body) {
  const headers = { authorization: "Bearer " + env.BILLING_SITE_TOKEN };
  if (body) headers["content-type"] = "application/json";
  const r = await env.BILLING.fetch("https://nougen-billing" + path,
    body ? { method: "POST", headers, body: JSON.stringify(body) } : { method: "GET", headers });
  return { ok: r.ok, status: r.status, body: await r.json().catch(() => ({})) };
}

const notOpen = () => shell("Not open yet", `<h1>Paid checkout is not open yet</h1><p>Nothing was charged.</p><p><a class="join-action" href="/">Join free</a></p>`);
const billingDown = () => shell("Billing unavailable", `<h1>Billing is unavailable</h1><p>Nothing was charged. Try again in a few minutes.</p><p><a class="join-action" href="/">Back</a></p>`);
const toStripe = (location) => new Response(null, { status: 302, headers: { location, "cache-control": "no-store", "referrer-policy": "no-referrer" } });
const isHttps = (u) => typeof u === "string" && u.startsWith("https://");

async function portalRedirect(env, origin, userId) {
  const r = await billing(env, "/portal", { site: BILLING_SITE, user_id: userId,
    user_sig: await billingUserSig(env.BILLING_SITE_TOKEN, userId), return_url: origin + "/" });
  if (r.status === 404) return shell("No paid plan", `<h1>No paid plan on this account</h1><p><a class="join-action" href="/">See plans</a></p>`);
  return r.ok && isHttps(r.body.url) ? toStripe(r.body.url) : billingDown();
}

// Someone who already pays is sent to the portal, never sold a second plan.
// If we cannot tell whether they pay, nothing is sold.
export async function billingSignedIn(env, origin, email, plan = "") {
  if (!billingReady(env)) return notOpen();
  try {
    const userId = await emailTenantId(email);
    if (!plan) return await portalRedirect(env, origin, userId);
    const have = await billing(env, `/entitlement?site=${BILLING_SITE}&user_id=${encodeURIComponent(userId)}`);
    if (!have.ok) return billingDown();
    if (have.body.active) return await portalRedirect(env, origin, userId);
    const r = await billing(env, "/checkout", { site: BILLING_SITE, user_id: userId,
      user_sig: await billingUserSig(env.BILLING_SITE_TOKEN, userId), lookup_key: PLANS[plan].lookup_key,
      email, success_url: origin + "/plan/done", cancel_url: origin + "/" });
    return r.ok && isHttps(r.body.url) ? toStripe(r.body.url) : billingDown();
  } catch {
    return billingDown();
  }
}

// Anyone can open this address, so it claims nothing about a payment.
const PLAN_DONE = `<p class="join-eyebrow">Back from checkout</p>
<h1>Now set up your memory</h1>
<p class="join-lead">Stripe emails your receipt. Sign in with the same Google account to set up.</p>
<section class="join-panel">
<a class="join-action" href="/google/start">Set up on my computer</a>
<p class="join-hint">No computer? <a href="/google/drive">Use your Google Drive</a>. <a href="/billing">Manage or cancel your plan</a>.</p>
</section>`;

const linkPage = (name, code, host) => shell("NouGen setup", `<p class="join-eyebrow">Step 2 of 3</p>
<h1>Hi ${esc(name)}</h1>
${host ? `<p class="join-host">${esc(host)}</p>` : ""}
<p class="join-lead">Press the button, then open the file it saves. It sets everything up by itself and opens your page when it's done.</p>
<section class="join-panel">
<a class="join-action" id="go" href="/j/${code}/setup">Download and run setup</a>
<p class="join-hint" id="hint">If Windows says it protected your PC, click <b>More info</b>, then <b>Run anyway</b>.</p>
<ol class="join-steps" aria-label="What happens next">
${step(1, "Signed in", "your private address is ready.")}
${step(2, "Run the file", "it takes a few minutes the first time and starts by itself after that.")}
${step(3, "Use it", "connect your AI to https://shards.nougenai.com/mcp with this Google account.")}
</ol>
</section>
<p class="join-hint" id="state" role="status" aria-live="polite"></p>
<script>(function(){var el=document.getElementById('state'),ey=document.querySelector('.join-eyebrow');
function tick(){fetch('/j/${code}/state',{cache:'no-store'}).then(function(r){return r.json()}).then(function(j){
if(j.message)el.textContent=j.message;if(j.state==='ok'){ey.textContent='Step 3 of 3';return}setTimeout(tick,5000)}).catch(function(){setTimeout(tick,15000)})}tick()})();</script>
<script>if(!/Windows/i.test(navigator.userAgent)){var g=document.getElementById('go');g.href='/j/${code}/setup.sh';g.download='setup-nougen.sh';
document.getElementById('hint').innerHTML='On Mac or Linux: open Terminal and run <code>sh ~/Downloads/setup-nougen.sh</code>';}</script>`);

// ------------------------------------------------------------------ setup files
// Everything below becomes script text on someone's computer. Values are only
// ever placed inside single-quoted literals, and the two that also name a
// folder or a port are checked first, so nothing here can turn into code.
const SAFE_ID = /^[a-z0-9][a-z0-9-]{0,62}$/;
export const SAFE_RELAY_URL = /^(wss|https):\/\/[A-Za-z0-9.-]+(:[0-9]{1,5})?(\/[A-Za-z0-9._~\/-]*)?$/;
export function setupArgs(t) {
  const id = String((t && t.id) || "");
  const port = Number(t && t.port);
  if (!SAFE_ID.test(id)) throw new Error("setup: the account id is not a safe folder name");
  if (!Number.isInteger(port) || port < 1024 || port > 65535) throw new Error("setup: the port is not usable");
  // Where setup reports progress back to the Join page. Optional: a script
  // without them just does not report.
  const code = /^[A-Za-z0-9_-]{24,}$/.test(String((t && t.code) || "")) ? String(t.code) : "";
  const origin = /^https:\/\/[a-z0-9.-]+(:[0-9]{1,5})?$/.test(String((t && t.origin) || "")) ? String(t.origin) : "";
  // The relay address is written into node.json inside the script. Only a
  // plain TLS address made of URL-safe characters is let through.
  const relay_url = SAFE_RELAY_URL.test(String((t && t.relay_url) || "")) ? String(t.relay_url) : "";
  // What setup opens when it is done: the Join page's /open, which signs the
  // tenant into the node with the Google account they joined with. Without it,
  // the node's own address (its sign-in page offers the same Google button).
  const open_url = /^https:\/\/[a-z0-9.-]+(:[0-9]{1,5})?\/open$/.test(String((t && t.open_url) || "")) ? String(t.open_url) : "";
  return { ...t, id, port, code: origin ? code : "", origin: code ? origin : "", relay_url, open_url };
}
// Where a running supervisor answers. A build that reports "holds" leaves an
// account alone while its folder carries an "updating" file, so setup can
// replace one account without stopping supervision of the others.
const SUP_STATUS = "http://127.0.0.1:47411/status";

// Order matters in both scripts: (1) download and verify everything into
// staging while the old install keeps running, (2) only then stop this
// account and swap. A failed download or a fingerprint mismatch changes nothing.
export function setupCmd(raw) {
  const t = setupArgs(raw);
  return ["@echo off", `rem NouGen setup for ${t.id}. Private: contains this computer's keys.`,
    // The file path reaches PowerShell through an env var, never as source text: a
    // folder like O'Connor (or a crafted name) must not be able to break out.
    `set "NG_SELF=%~f0"`,
    // No -ExecutionPolicy Bypass: that flag is the single most common reason a security
    // product calls a setup file a dropper, and it does nothing here. The execution policy
    // only governs script FILES; -Command text is never subject to it (checked on Windows
    // with the policy forced to Restricted: the payload still runs).
    `powershell -NoProfile -Command "$s=(Get-Content -Raw -LiteralPath $env:NG_SELF) -split '(?m)^::PS\\s*$',2; iex $s[1]"`,
    "exit /b", "::PS",
    "$ErrorActionPreference = 'Stop'", "$ProgressPreference = 'SilentlyContinue'",
    "[Net.ServicePointManager]::SecurityProtocol = 'Tls12'",
    "$home_ = Join-Path $env:LOCALAPPDATA 'NouGen'",
    `$td = Join-Path $home_ '${psq(t.id)}'`, "New-Item -ItemType Directory -Force $td | Out-Null",
    "Write-Host 'Setting up NouGen on this computer. This takes a few minutes and needs nothing from you.'",
    "function Get-File($url, $out) { if (-not (Test-Path $out)) { Invoke-WebRequest -UseBasicParsing $url -OutFile \"$out.part\"; Move-Item -Force \"$out.part\" $out } }",

    // ---- 1. Download and verify. Nothing that is running is touched yet.
    "$arch = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64' -or $env:PROCESSOR_ARCHITEW6432 -eq 'ARM64') { 'arm64' } else { 'amd64' }",
    `$want = if ($arch -eq 'arm64') { '${SUPERVISOR.sha256["windows-arm64.exe"]}' } else { '${SUPERVISOR.sha256["windows-amd64.exe"]}' }`,
    "$sup = Join-Path $home_ 'nougen-supervisor.exe'", "$supNew = $null",
    "if (-not ((Test-Path $sup) -and ((Get-FileHash -Algorithm SHA256 $sup).Hash -eq $want))) {",
    "  $supNew = \"$sup.download\"",
    `  Invoke-WebRequest -UseBasicParsing ('${SUPERVISOR.base}nougen-supervisor-windows-' + $arch + '.exe') -OutFile $supNew`,
    "  if ((Get-FileHash -Algorithm SHA256 $supNew).Hash -ne $want) { Remove-Item -Force $supNew; throw 'The NouGen download did not match its fingerprint. Nothing was changed. Try the link again.' }",
    "}",
    "$uv = Join-Path $home_ 'uv.exe'",
    "if (-not (Test-Path $uv)) { $z = Join-Path $home_ 'uv.zip'; Get-File 'https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip' $z; Expand-Archive -Force $z $home_; Remove-Item $z }",
    "Get-File 'https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe' (Join-Path $td 'cloudflared.exe')",
    "$src = Join-Path $td 'NouGenShards'; $z = Join-Path $td 'src.zip'; $stage = Join-Path $td 'incoming'",
    "if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }",
    "Invoke-WebRequest -UseBasicParsing 'https://github.com/Who-Visions/NouGenShards/archive/refs/heads/main.zip' -OutFile $z",
    "Expand-Archive -Force $z $stage; Remove-Item $z",
    "$fresh = Join-Path $stage 'NouGenShards-main'",
    "if (-not (Test-Path (Join-Path $fresh 'app.py'))) { Remove-Item -Recurse -Force $stage; throw 'The NouGen download was incomplete. Nothing was changed. Try the link again.' }",

    // ---- 2. Switch this account over. Other accounts keep running and stay watched.
    "$hold = Join-Path $td 'updating'",
    "try {",
    "  Set-Content -Path $hold -Value ''",
    "  $holds = $false",
    `  try { $holds = [bool](Invoke-RestMethod -Uri '${SUP_STATUS}' -TimeoutSec 3).holds } catch { }`,
    // A build from before "updating" existed would restart the node mid-swap; only that one is stopped.
    "  if (-not $holds) { Get-Process nougen-supervisor -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue }",
    "  $escTd = [regex]::Escape($td + '\\')",
    "  $procs = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { ($_.ExecutablePath -and $_.ExecutablePath -match $escTd) -or ($_.CommandLine -and $_.CommandLine -match $escTd) })",
    "  $targetPids = @($procs | Select-Object -ExpandProperty ProcessId)",
    "  if ($targetPids.Count -gt 0) { $kids = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { $targetPids -contains $_.ParentProcessId } | Select-Object -ExpandProperty ProcessId); foreach ($procId in ($kids + $targetPids | Select-Object -Unique)) { Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue }; Start-Sleep -Milliseconds 500 }",
    "  if (Test-Path $src) { Remove-Item -Recurse -Force $src }",
    "  Move-Item $fresh $src; Remove-Item -Recurse -Force $stage",
    // The account is described by node.json; the supervisor starts and watches it.
    "  $nj = Join-Path $td 'node.json'", "@'", nodeJson(t), "'@ | Set-Content -Encoding UTF8 $nj",
    "  Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $td 'run.ps1')",
    // A running .exe cannot be overwritten but can be renamed, so the old build keeps working until install replaces it.
    "  if ($supNew) {",
    "    Get-ChildItem $home_ -Filter 'nougen-supervisor.exe.old-*' -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue",
    "    if (Test-Path $sup) { Rename-Item $sup ('nougen-supervisor.exe.old-' + [DateTime]::UtcNow.Ticks) }",
    "    Move-Item -Force $supNew $sup",
    "  }",
    "} finally { Remove-Item -Force -ErrorAction SilentlyContinue $hold }",
    "& $sup install | Out-Null",
    "if ($LASTEXITCODE -ne 0) { throw 'NouGen could not start its background helper.' }",
    "Write-Host 'Starting... (first start downloads Python once)'",
    "$ok = $false",
    `for ($i = 0; $i -lt 90; $i++) { try { Invoke-WebRequest -UseBasicParsing 'http://127.0.0.1:${t.port}/health' -TimeoutSec 3 | Out-Null; $ok = $true; break } catch { Start-Sleep 5 } }`,
    `if ($ok) { Start-Process '${psq(t.open_url || t.url)}'; Write-Host 'Done. NouGen is on and will start by itself whenever this computer starts.' }`,
    "else { Write-Host 'NouGen did not start yet. Restart the computer once; it starts by itself. If it still does not, send a photo of this window to the person who sent you the link.' -ForegroundColor Yellow }",
    "Start-Sleep 15", ""].join("\r\n");
}

// What the Join page shows for each state setup.sh reports. Setup can only
// send one of these names; the words shown are always ours.
export const SETUP_STATES = {
  started: "Setup is running on your computer.",
  node_ok: "Your node is running. Connecting it to the internet...",
  ok: "Done. Your node is online.",
  no_tunnel_egress: "This box can't host a public node: no direct egress for the tunnel.",
  uv_failed: "Setup could not download its Python tools. Check the proxy settings and run it again.",
  download_failed: "Setup could not download NouGen. Check the internet or proxy settings and run it again.",
  node_failed: "Your node did not start. The setup window shows the last lines of its log.",
  failed: "Setup stopped. The setup window shows what went wrong and where the log is.",
};

// The shell script is POSIX sh so it runs on macOS, Debian, Ubuntu, Alpine and
// sandboxes alike. It never installs system packages (no apt-get, no sudo):
// anything missing is worked around or reported.
//   - Every line of output goes to ~/.nougen-node/setup.log; on failure the
//     last 30 lines are printed with the log path.
//   - Downloads go through curl, which honors HTTPS_PROXY / HTTP_PROXY, use a
//     custom CA bundle when one is set, and retry with backoff.
//   - Steps already done are skipped, so running it again is safe and fast.
//   - In a container or sandbox (no systemd, no cron) it runs NouGen without
//     autostart and prints the exact command to run it again.
//   - Checks against this computer (127.0.0.1) never go through a proxy.
//   - It ends with a health check on the node's port, read from node.json,
//     and one PASS / FAIL line.
export function setupSh(raw) {
  const t = setupArgs(raw);
  return `#!/bin/sh
# NouGen setup for ${t.id} (macOS / Linux). Private: contains this computer's keys.
# Safe to run again: steps that are already done are skipped.
umask 077
B="$HOME/.nougen-node"; H="$B"/'${shq(t.id)}'
mkdir -p "$H" || { echo "NouGen setup: cannot create $H"; exit 1; }
cd "$H" || exit 1
LOG="$B/setup.log"; [ -f "$LOG" ] && mv -f "$LOG" "$LOG.1"; : > "$LOG"
JOIN='${shq(t.origin)}'; CODE='${shq(t.code)}'
note() { echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*" >> "$LOG"; }
say() { echo "$*"; note "$*"; }
report() { [ -n "$JOIN" ] && [ -n "$CODE" ] || return 0; note "report: $1"; curl -fsS -m 10 -X POST -H 'content-type: application/json' --data '{"state":"'"$1"'"}' "$JOIN/j/$CODE/report" >> "$LOG" 2>&1 || true; }
fail() {
  st=$2; [ -n "$st" ] || st=failed
  note "FAIL: $1"; echo; echo "NouGen setup stopped: $1"
  echo "---- last 30 lines of $LOG ----"; tail -n 30 "$LOG"; echo "----"
  echo "Full log: $LOG"; echo "NOUGEN SETUP: FAIL ($st)"
  report "$st"; rm -f "$H/updating"; exit 1
}
say "Setting up NouGen on this computer. This takes a few minutes and needs nothing from you."
OS=$(uname -s); ARCH=$(uname -m); note "system: $OS $ARCH"
report started

# ---- 0. Network and machine. Proxies are read by curl and uv from the environment.
CA=""
for c in "$NOUGEN_CA_BUNDLE" "$CURL_CA_BUNDLE" "$SSL_CERT_FILE" "$REQUESTS_CA_BUNDLE"; do
  if [ -n "$c" ] && [ -f "$c" ]; then CA=$c; break; fi
done
if [ -n "$CA" ]; then export SSL_CERT_FILE="$CA" CURL_CA_BUNDLE="$CA" REQUESTS_CA_BUNDLE="$CA"; note "CA bundle: $CA"; fi
[ -n "$HTTPS_PROXY$https_proxy$HTTP_PROXY$http_proxy" ] && note "a proxy is set; downloads go through it"
TRIES=\${NOUGEN_DL_TRIES:-4}
dl() {
  n=0
  while :; do
    if curl -LfsS --connect-timeout 20 -o "$2" "$1" >> "$LOG" 2>&1; then return 0; fi
    n=$((n+1)); [ $n -ge "$TRIES" ] && { note "download failed after $n tries: $1"; return 1; }
    note "download failed (try $n of $TRIES): $1; retrying in $((n*n*3))s"; sleep $((n*n*3))
  done
}
MODE=\${NOUGEN_MODE:-auto}; why="NOUGEN_MODE=$MODE"
if [ "$MODE" = auto ]; then
  MODE=service
  if [ "$OS" = Linux ]; then
    if [ -f /.dockerenv ] || [ -f /run/.containerenv ] || grep -qsE 'docker|containerd|kubepods|lxc|podman' /proc/1/cgroup; then
      MODE=foreground; why="this is a container"
    elif ! { command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; } && ! command -v crontab >/dev/null 2>&1; then
      MODE=foreground; why="no systemd user session and no cron"
    fi
    case "$HOME" in /tmp/*|/run/*|/dev/shm/*) MODE=foreground; why="the home folder is temporary";; esac
  fi
fi
note "mode: $MODE $why"
if [ "$MODE" = foreground ]; then
  export NOUGEN_AUTOSTART=none
  say "This looks like a sandbox ($why), so NouGen will run without starting by itself after a restart."
fi

# ---- 1. Download and verify. Nothing that is running is touched yet.
case "$OS-$ARCH" in
  Darwin-arm64) A=darwin-arm64; W='${SUPERVISOR.sha256["darwin-arm64"]}';; Darwin-*) A=darwin-amd64; W='${SUPERVISOR.sha256["darwin-amd64"]}';;
  Linux-aarch64|Linux-arm64) A=linux-arm64; W='${SUPERVISOR.sha256["linux-arm64"]}';; *) A=linux-amd64; W='${SUPERVISOR.sha256["linux-amd64"]}';;
esac
sum() { if command -v sha256sum >/dev/null; then sha256sum "$1" | cut -d' ' -f1; else shasum -a 256 "$1" | cut -d' ' -f1; fi; }
S="$B/nougen-supervisor"; SN=""
if [ -x "$S" ] && [ "$(sum "$S")" = "$W" ]; then note "supervisor: already current"; else
  dl '${SUPERVISOR.base}'"nougen-supervisor-$A" "$S.download" || fail "could not download the NouGen helper. Check the internet or proxy settings." download_failed
  if [ "$(sum "$S.download")" != "$W" ]; then rm -f "$S.download"; fail "The NouGen download did not match its fingerprint. Nothing was changed. Try the link again."; fi
  chmod 700 "$S.download"; SN="$S.download"
fi
if [ -x "$B/uv" ]; then note "uv: already installed"
elif command -v uv >/dev/null 2>&1; then ln -sf "$(command -v uv)" "$B/uv"; say "Using the uv already on this computer."
else
  say "Downloading uv (it manages Python for NouGen)..."
  if dl https://astral.sh/uv/install.sh "$B/uv-install.sh" && env UV_INSTALL_DIR="$B" UV_NO_MODIFY_PATH=1 sh "$B/uv-install.sh" >> "$LOG" 2>&1 && [ -x "$B/uv" ]; then note "uv: installed"
  else
    note "uv installer did not work; trying pip"
    for py in python3 python; do
      command -v "$py" >/dev/null 2>&1 || continue
      if "$py" -m pip install --quiet --target "$B/uv-pip" uv >> "$LOG" 2>&1 && [ -x "$B/uv-pip/bin/uv" ]; then ln -sf "$B/uv-pip/bin/uv" "$B/uv"; note "uv: installed with $py -m pip"; break; fi
    done
  fi
  rm -f "$B/uv-install.sh"
  [ -x "$B/uv" ] || fail "could not install uv. Check the proxy settings (HTTPS_PROXY), or install uv yourself and run this again." uv_failed
fi
if [ -x "$H/cloudflared" ]; then note "cloudflared: already installed"; else
  case "$OS-$ARCH" in
    Darwin-arm64) U=cloudflared-darwin-arm64.tgz;; Darwin-*) U=cloudflared-darwin-amd64.tgz;;
    Linux-aarch64|Linux-arm64) U=cloudflared-linux-arm64;; *) U=cloudflared-linux-amd64;;
  esac
  rm -rf cf.tmp; mkdir cf.tmp
  dl "https://github.com/cloudflare/cloudflared/releases/latest/download/$U" cf.tmp/cf.dl || fail "could not download cloudflared. Check the internet or proxy settings." download_failed
  case "$U" in *.tgz) tar -xzf cf.tmp/cf.dl -C cf.tmp;; *) mv cf.tmp/cf.dl cf.tmp/cloudflared;; esac
  chmod +x cf.tmp/cloudflared; mv -f cf.tmp/cloudflared cloudflared; rm -rf cf.tmp
fi
SHA=$(curl -fsS -m 15 -H 'accept: application/vnd.github.sha' https://api.github.com/repos/Who-Visions/NouGenShards/commits/main 2>> "$LOG") || SHA=""
FRESH=0
if [ -f NouGenShards/app.py ] && { [ -z "$SHA" ] || [ "$SHA" = "$(cat .src-sha 2>/dev/null)" ]; }; then note "source: already current"; else
  say "Downloading NouGen..."
  rm -rf incoming src.zip
  dl https://github.com/Who-Visions/NouGenShards/archive/refs/heads/main.zip src.zip || fail "could not download NouGen. Check the internet or proxy settings." download_failed
  mkdir incoming
  if ! "$B/uv" run --python 3.11 python -c "import sys,zipfile;zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" src.zip incoming >> "$LOG" 2>&1; then
    command -v unzip >/dev/null 2>&1 && unzip -q src.zip -d incoming >> "$LOG" 2>&1
  fi
  rm -f src.zip
  if [ ! -f incoming/NouGenShards-main/app.py ]; then rm -rf incoming; fail "The NouGen download was incomplete. Nothing was changed. Try the link again." download_failed; fi
  FRESH=1
fi

# ---- 2. Switch this account over. Other accounts keep running and stay watched.
: > updating; trap 'rm -f "$H/updating"' EXIT
if [ -n "$SN" ]; then
  if curl --noproxy '*' -fs -m 3 '${SUP_STATUS}' 2>/dev/null | grep -q '"holds":true'; then :; else
    # A build from before "updating" existed would restart the node mid-swap; only that one
    # is stopped. Matched on its full path: the kernel cuts process names to 15 characters.
    pkill -f "$B/nougen-supervisor" 2>/dev/null || true
    i=0; while pgrep -f "$B/nougen-supervisor" >/dev/null 2>&1 && [ $i -lt 5 ]; do sleep 1; i=$((i+1)); done
  fi
fi
if [ $FRESH = 1 ]; then
  pkill -f "$H/NouGenShards" 2>/dev/null || true
  pkill -f "$H/cloudflared" 2>/dev/null || true
  pkill -f "nougen_shards.relay_client run --node-json $H/node.json" 2>/dev/null || true
  rm -rf NouGenShards; mv incoming/NouGenShards-main NouGenShards; rm -rf incoming
  [ -n "$SHA" ] && echo "$SHA" > .src-sha
fi
cat > node.json.new <<'NODE'
${nodeJson(t)}
NODE
chmod 600 node.json.new; mv -f node.json.new node.json; rm -f run.sh
if [ -n "$SN" ]; then mv -f "$SN" "$S"; fi
rm -f updating; trap - EXIT

start_sup() {
  if [ "$MODE" = foreground ]; then
    if curl --noproxy '*' -fs -m 3 '${SUP_STATUS}' >/dev/null 2>&1; then note "supervisor: already running"; return 0; fi
    nohup "$S" run >> "$B/supervisor.out" 2>&1 &
    note "supervisor: started without autostart (pid $!)"
  elif "$S" install >> "$LOG" 2>&1; then note "supervisor: installed with autostart"
  else
    say "WARN: this computer has no way to start NouGen by itself (no systemd, no cron). Running it now without autostart."
    MODE=foreground; export NOUGEN_AUTOSTART=none; start_sup
  fi
}
# restart_sup: stop the helper and this account's tunnel, wait until the helper
# has really exited, then start it again. start_sup returns at once while a
# helper still answers, so starting after a fixed pause could leave the old
# helper, with its old settings, as the one that keeps running.
restart_sup() {
  pkill -f "$B/nougen-supervisor" 2>/dev/null || true
  pkill -f "$H/cloudflared" 2>/dev/null || true
  # This account's relay client too: stopping the helper does not stop it, and
  # a client left over from an earlier run would keep holding the relay
  # session (or keep an old address) beside the one the new helper starts.
  pkill -f "nougen_shards.relay_client run --node-json $H/node.json" 2>/dev/null || true
  i=0; while pgrep -f "$B/nougen-supervisor" >/dev/null 2>&1 && [ $i -lt \${NOUGEN_SUP_EXIT_WAIT:-5} ]; do sleep 1; i=$((i+1)); done
  start_sup
}
start_sup

# ---- 3. Check it. The port is the one node.json gives the supervisor.
P=\${NOUGEN_NODE_PORT:-$(grep -o '"port": *[0-9]*' node.json | grep -o '[0-9]*$')}
say "Starting... (first start downloads Python once)"
ok=0; i=0; n=\${NOUGEN_HEALTH_TRIES:-90}
while [ $i -lt "$n" ]; do curl --noproxy '*' -fs -m 3 "http://127.0.0.1:$P/health" >/dev/null 2>&1 && { ok=1; break; }; sleep 5; i=$((i+1)); done
if [ $ok != 1 ]; then
  tail -n 30 "$H/node.log" >> "$LOG" 2>/dev/null
  fail "NouGen did not start on port $P. Its log is $H/node.log." node_failed
fi
report node_ok
MA="127.0.0.1:$((20000 + P % 40000))"
tunnel_up() {
  w=\${NOUGEN_TUNNEL_WAIT:-60}; j=0
  while [ $j -lt "$w" ]; do curl --noproxy '*' -fs -m 3 "http://$MA/ready" >/dev/null 2>&1 && return 0; sleep 3; j=$((j+3)); done
  return 1
}
TR=connected
# relay_live: this account has a relay address and the relay accepts its token.
relay_live() {
  if [ -z "\${NOUGEN_RELAY_URL:-}" ] && ! grep -q '"relay_url"' node.json 2>/dev/null; then
    note "relay: no relay address for this account, not tried"; return 1
  fi
  # The node sends its token to this address, so it must be TLS. The client
  # refuses anything else as well; saying so here keeps the reason in the log.
  case "\${NOUGEN_RELAY_URL:-}" in
    ""|wss://*|https://*) ;;
    *) note "relay: NOUGEN_RELAY_URL is not wss:// or https://, not used"; return 1 ;;
  esac
  ( cd "$H/NouGenShards" && PYTHONPATH="$H/NouGenShards/src" "$B/uv" run --python 3.11 python -m nougen_shards.relay_client probe --node-json "$H/node.json" ) >> "$LOG" 2>&1 || { note "relay: probe failed"; return 1; }
  note "relay: probe live"
}
# relay_running: the helper really started the relay client. An older helper
# does not know the relay; it would leave this computer with no public address
# while setup said PASS, so that case is checked and reported as a failure.
relay_running() {
  # Match this account's client by its own node.json path: on a computer with
  # several accounts, another account's relay client must not count.
  w=\${NOUGEN_TUNNEL_WAIT:-60}; j=0
  while [ $j -lt "$w" ]; do pgrep -f "nougen_shards.relay_client run --node-json $H/node.json" >/dev/null 2>&1 && return 0; sleep 3; j=$((j+3)); done
  note "relay: the helper did not start the relay client (helper too old?)"; return 1
}
# An account already on the relay has no tunnel to wait for: its helper runs
# the relay client, not cloudflared. Check that first, so a second run of setup
# does not spend two tunnel waits before reaching the same answer.
if [ "$(cat transport 2>/dev/null)" = relay ]; then
  if relay_running; then
    TR=relay; note "transport: relay (already set up)"
  else
    # Marked as relay but nothing is serving it. While that mark stands the
    # helper never starts cloudflared, so the tunnel could not pass the checks
    # below either. Clear it and start over from the tunnel.
    note "transport: relay was set but its client is not running; checking the tunnel again"
    rm -f transport relay_url; restart_sup
  fi
fi
if [ "$TR" != relay ] && ! tunnel_up; then
  # QUIC (UDP) is often blocked where TCP still gets out. http2 runs over TCP;
  # it is the only supported switch here (TUNNEL_EDGE works only inside Cloudflare).
  say "The tunnel did not connect. Trying again over http2..."
  tail -n 20 tunnel.log >> "$LOG" 2>/dev/null
  echo "TUNNEL_TRANSPORT_PROTOCOL=http2" > tunnel.env; note "tunnel fallback: http2"
  # Newer supervisors read tunnel.env; older ones pass on what they inherit from here.
  export TUNNEL_TRANSPORT_PROTOCOL=http2
  restart_sup
  if ! tunnel_up; then
    tail -n 20 tunnel.log >> "$LOG" 2>/dev/null
    # Third and last way out (docs/nougen-relay.md): the relay, one outbound
    # connection on port 443. It needs no SRV lookup and no port 7844, so it
    # works on networks that refuse both. Used only when this account has a
    # relay address and the relay answers for it.
    if relay_live; then
      say "The tunnel is blocked on this network. Switching to the NouGen relay (port 443)..."
      # Autostart does not carry this shell's environment over a restart, so an
      # address that came from NOUGEN_RELAY_URL is saved for the helper to pass on.
      rm -f relay_url
      if [ -n "\${NOUGEN_RELAY_URL:-}" ]; then printf '%s\\n' "$NOUGEN_RELAY_URL" > relay_url; chmod 600 relay_url; fi
      echo relay > transport; note "transport: relay"
      restart_sup
      # A relay that did not start leaves no trace: the next run, or a newer
      # helper, must find a plain tunnel account, not one stuck on a dead relay.
      if relay_running; then TR=relay; else rm -f transport relay_url; fi
    fi
    if [ "$TR" != relay ]; then
      echo; echo "this box can't host a public node: no direct egress for the tunnel"
      echo "NouGen itself is running here at http://127.0.0.1:$P (log: $LOG)"
      echo "NOUGEN SETUP: FAIL (no_tunnel_egress) node=127.0.0.1:$P"
      report no_tunnel_egress; exit 3
    fi
  fi
fi
report ok
# NOUGEN_NO_BROWSER=1 skips opening the node page (headless boxes, test runs).
[ -n "\${NOUGEN_NO_BROWSER:-}" ] || (command -v open >/dev/null && open '${shq(t.open_url || t.url)}') || (command -v xdg-open >/dev/null && xdg-open '${shq(t.open_url || t.url)}' >/dev/null 2>&1) || true
if [ "$MODE" = foreground ]; then
  echo "NouGen is on. It will not start by itself after a restart here; to start it again run:"
  echo "  $S run"
else
  echo "Done. NouGen is on and will start by itself whenever this computer starts."
fi
echo "NOUGEN SETUP: PASS node=127.0.0.1:$P tunnel=$TR mode=$MODE"
`;
}

// ------------------------------------------------------------------ Cloudflare
async function cf(env, method, path, body) {
  const r = await fetch(CF + path, { method, headers: { Authorization: "Bearer " + env.CF_API_TOKEN, "content-type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body) });
  const j = await r.json().catch(() => ({}));
  if (!j.success) throw new Error(`cloudflare ${method} ${path.split("?")[0]}: ${JSON.stringify(j.errors || r.status)}`);
  return j.result;
}

export async function provision(env, email) {
  email = String(email || "").trim().toLowerCase();
  const kv = env.TENANTS;
  const tenant = await kv.get("tenant:" + email, "json");
  const tun = await kv.get("tunnel:" + email, "json");
  if (tenant && tenant.token && tun && tun.tunnel_token) return { tenant, tun, created: false };

  const acct = env.CF_ACCOUNT_ID, zone = env.CF_ZONE_ID;
  const port = (tenant && tenant.port) || await portFor(env, email);
  const id = (tenant && tenant.tenant_id) || await emailTenantId(email);
  const host = (tun && tun.hostname) || `${id}-${hex(2)}.${env.ZONE_NAME}`;
  const name = "tenant-" + id;
  let t = null;
  const knownId = tunnelIdFromToken(tun && tun.tunnel_token);
  if (knownId) {
    try {
      const got = await cf(env, "GET", `/accounts/${acct}/cfd_tunnel/${encodeURIComponent(knownId)}`);
      if (got && !got.deleted_at) t = got;
    } catch {
      t = null;
    }
  }
  // Recover a tunnel created by an earlier attempt that failed before the tenant
  // records were written. Its id goes to the coordinator (strongly consistent,
  // transactional) the moment it exists; never looked up by name.
  const pendingId = !t ? await coord(env, { op: "tunnel-get", email }) : null;
  if (pendingId) {
    try {
      const got = await cf(env, "GET", `/accounts/${acct}/cfd_tunnel/${encodeURIComponent(pendingId)}`);
      if (got && !got.deleted_at) t = got;
    } catch {
      t = null;
    }
  }
  // A creation that succeeded but whose id never reached the coordinator: the
  // coordinator holds a begin-marker (name + time) written BEFORE the POST, so the
  // lookup is by that exact name AND created after that moment, never by name alone.
  if (!t) {
    const begun = await coord(env, { op: "tunnel-begun", email });
    if (begun && begun.name === name) {
      const list = (await cf(env, "GET", `/accounts/${acct}/cfd_tunnel?name=${encodeURIComponent(name)}&is_deleted=false`)) || [];
      t = list.find((x) => x.name === name && Date.parse(x.created_at || 0) >= begun.at - 60000) || null;
      if (t) await coord(env, { op: "tunnel-set", email, id: t.id });
    }
  }
  if (!t) {
    await coord(env, { op: "tunnel-begin", email, name, at: Date.now() });
    t = await cf(env, "POST", `/accounts/${acct}/cfd_tunnel`, { name, config_src: "cloudflare", tunnel_secret: btoa(rand(32)) });
    await coord(env, { op: "tunnel-set", email, id: t.id });
  }
  await cf(env, "PUT", `/accounts/${acct}/cfd_tunnel/${t.id}/configurations`,
    { config: { ingress: [{ hostname: host, service: `http://127.0.0.1:${port}` }, { service: "http_status:404" }] } });
  const tunnelToken = String(await cf(env, "GET", `/accounts/${acct}/cfd_tunnel/${t.id}/token`)).replace(/"/g, "").trim();
  const target = `${t.id}.cfargotunnel.com`;
  const existing = await cf(env, "GET", `/zones/${zone}/dns_records?name=${encodeURIComponent(host)}`);
  const rec = { type: "CNAME", name: host, content: target, proxied: true };
  if (existing[0]) { if (existing[0].content !== target) await cf(env, "PUT", `/zones/${zone}/dns_records/${existing[0].id}`, rec); }
  else await cf(env, "POST", `/zones/${zone}/dns_records`, rec);

  const nt = { ...(tenant || {}), tenant_id: id, token: (tenant && tenant.token) || rand(32), node_url: "https://" + host, port,
    source: (tenant && tenant.source) || "join", joined: (tenant && tenant.joined) || new Date().toISOString() };
  const ntun = { tunnel_token: tunnelToken, hostname: host };
  await kv.put("allow:" + email, "1");
  await kv.put("tenant:" + email, JSON.stringify(nt));
  await kv.put("tunnel:" + email, JSON.stringify(ntun));
  return { tenant: nt, tun: ntun, created: true };
}

// ------------------------------------------------------------------ coordinator
// Everything that must be atomic (signup quota, port reservation, tunnel-id record)
// goes through ONE Durable Object instance: its storage is strongly consistent and
// transactional, and it serializes every operation through its own lock as well, so
// two concurrent sign-ups can never both pass a quota check or claim one port.
// KV stays for the tenant records the connector reads.
export class JoinCoordinator {
  constructor(state) {
    this.storage = state.storage;
    this.chain = Promise.resolve();
  }
  run(fn) {
    const next = this.chain.then(fn, fn);
    this.chain = next.catch(() => {});
    return next;
  }
  async fetch(req) {
    const body = await req.json();
    const out = await this.run(() => this.handle(body));
    return new Response(JSON.stringify(out), { headers: { "content-type": "application/json" } });
  }
  async handle(b) {
    const s = this.storage;
    if (b.op === "rate") {
      const key = `rate:${b.day}:${b.ip}`;
      const n = (await s.get(key)) || 0;
      if (n >= b.limit) return { ok: false, n };
      await s.put(key, n + 1);
      return { ok: true, n: n + 1 };
    }
    if (b.op === "port") {
      const mine = await s.get("portof:" + b.email);
      if (mine) return { port: mine };
      for (let i = 0; i < 64; i++) {
        const p = 4445 + ((b.base + i) % 20000);
        const owner = await s.get("port:" + p);
        if (!owner) {
          await s.put({ ["port:" + p]: b.email, ["portof:" + b.email]: p });
          return { port: p };
        }
      }
      return { error: "no free local port" };
    }
    if (b.op === "reserve-port") { // seed existing tenants' ports (operator migration)
      const owner = await s.get("port:" + b.port);
      if (owner && owner !== b.email) return { error: `port ${b.port} already owned` };
      await s.put({ ["port:" + b.port]: b.email, ["portof:" + b.email]: b.port });
      return { port: b.port };
    }
    if (b.op === "seeded") return { seeded: Boolean(await s.get("seeded")) };
    if (b.op === "mark-seeded") { await s.put("seeded", true); return { seeded: true }; }
    if (b.op === "tunnel-get") return { id: (await s.get("tunnel:" + b.email)) || null };
    if (b.op === "tunnel-set") {
      await s.put("tunnel:" + b.email, b.id);
      await s.delete("tbegin:" + b.email);
      return { id: b.id };
    }
    if (b.op === "tunnel-begin") { await s.put("tbegin:" + b.email, { name: b.name, at: b.at }); return { id: null }; }
    if (b.op === "tunnel-begun") return { begun: (await s.get("tbegin:" + b.email)) || null };
    return { error: "unknown op" };
  }
}

async function coord(env, body) {
  if (!env.COORD) throw new Error("join coordinator not bound");
  const stub = env.COORD.get(env.COORD.idFromName("global"));
  const r = await stub.fetch("https://coord/op", { method: "POST", body: JSON.stringify(body) });
  const j = await r.json();
  if (j.error) throw new Error(j.error);
  if (body.op === "tunnel-begun") return j.begun;
  return body.op.startsWith("tunnel") ? j.id : j;
}

// Every tenant gets its own local port so several accounts can run on one computer.
// The email picks a starting point (spreads tenants out); the coordinator reserves
// atomically and probes on collision.
async function portFor(env, email) {
  const d = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(email)));
  const base = ((d[0] << 16) | (d[1] << 8) | d[2]) % 20000;
  // One-time import of ports reserved before the coordinator existed (KV port:<n>),
  // so a newcomer can never be handed a port an existing tenant already listens on.
  if (!(await coord(env, { op: "seeded" })).seeded && typeof env.TENANTS.list === "function") {
    let cursor;
    do {
      const page = await env.TENANTS.list({ prefix: "port:", cursor });
      for (const k of page.keys) {
        const owner = await env.TENANTS.get(k.name);
        if (owner) await coord(env, { op: "reserve-port", email: owner, port: Number(k.name.slice(5)) });
      }
      cursor = page.list_complete ? null : page.cursor;
    } while (cursor);
    await coord(env, { op: "mark-seeded" });
  }
  return (await coord(env, { op: "port", email, base })).port;
}

async function mintLink(env, email) {
  const code = rand(24);
  await env.TENANTS.put("enroll:" + code, email, { expirationTtl: 86400 * parseInt(env.LINK_TTL_DAYS || "14", 10) });
  return code;
}

async function underIpLimit(env, ip) {
  // Burst gate (Rate Limiting binding) in front of the atomic daily cap (coordinator).
  if (env.JOIN_RL && typeof env.JOIN_RL.limit === "function") {
    const { success } = await env.JOIN_RL.limit({ key: "join:" + ip });
    if (!success) return false;
  }
  const day = new Date().toISOString().slice(0, 10);
  const r = await coord(env, { op: "rate", ip, day, limit: parseInt(env.JOIN_MAX_PER_IP_DAY || "5", 10) });
  return r.ok;
}

// ------------------------------------------------------------------ Google
// OAuth state is SIGNED, not stored: KV is eventually consistent, so a state written
// at /google/start might not be readable yet at /google/callback in another location,
// failing real sign-ins. state = nonce.issuedAt.hmac(secret, nonce.issuedAt); valid
// 10 minutes and only together with the matching __Host- cookie (which no tenant
// subdomain can set), so a forged or replayed state from elsewhere fails.
async function hmacB64(secret, msg) {
  const key = await crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const sig = new Uint8Array(await crypto.subtle.sign("HMAC", key, enc.encode(msg)));
  return btoa(String.fromCharCode(...sig)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
// A join sign-in's state is nonce.issued.sig (signed over "join-state:");
// an /open sign-in's is "open." + the same, signed over "open-state:", so one
// can never be passed off as the other.
async function makeState(env, purpose = "join") {
  const body = `${rand(16)}.${Date.now()}`;
  const sig = await hmacB64(env.GOOGLE_CLIENT_SECRET || "", `${purpose}-state:` + body);
  return `${purpose === "join" ? "" : purpose + "."}${body}.${sig}`;
}
// The purpose of a valid state ("join", "open", or a join that came from a named
// offer), or "" for an invalid one. The purpose is inside the signature.
async function stateValid(env, state) {
  let parts = String(state || "").split("."), purpose = "join";
  if (parts.length === 4 && (parts[0] === "open" || parts[0] === "drive" || parts[0] === "billing" || planInPurpose(parts[0]) || offerOf(parts[0]))) { purpose = parts[0]; parts = parts.slice(1); }
  if (parts.length !== 3 || !env.GOOGLE_CLIENT_SECRET) return "";
  const [nonce, issued, sig] = parts;
  const age = Date.now() - Number(issued);
  if (!(age >= 0 && age < 600000)) return "";
  const want = await hmacB64(env.GOOGLE_CLIENT_SECRET, `${purpose}-state:${nonce}.${issued}`);
  const [a, b] = await Promise.all([crypto.subtle.digest("SHA-256", enc.encode(sig)), crypto.subtle.digest("SHA-256", enc.encode(want))]);
  const same = crypto.subtle.timingSafeEqual ? crypto.subtle.timingSafeEqual(a, b)
    : new Uint8Array(a).every((x, i) => x === new Uint8Array(b)[i]);
  return same ? purpose : "";
}

// purpose "open" signs a tenant into the node they already have. No account
// picker: a person signed in to one Google account goes straight through.
// Record, once, which offer a tenant joined from. The first offer wins, so a
// later click on another offer page cannot move a founder off their price.
// offer:<name>:<email> lets the owner count signups per offer with a KV list.
export async function markOffer(env, email, offer) {
  const kv = env.TENANTS, t = await kv.get("tenant:" + email, "json");
  if (!t || t.offer) return;
  const at = new Date().toISOString();
  await kv.put("tenant:" + email, JSON.stringify({ ...t, offer, offer_at: at }));
  await kv.put(`offer:${offer}:${email}`, at);
}

async function googleStart(env, url, purpose = "join") {
  if (purpose === "join") {
    const plan = billingReady(env) ? planOf(url.searchParams.get("plan") || "") : "";
    purpose = plan ? "plan-" + plan : offerOf(url.searchParams.get("offer") || "") || "join";
  }
  const state = await makeState(env, purpose);
  const q = new URLSearchParams({ client_id: env.GOOGLE_CLIENT_ID, redirect_uri: `${url.origin}/google/callback`,
    response_type: "code", state,
    // "drive" also asks for the hidden app folder in the person's own Drive
    // (drive.appdata: only files this app made) and a refresh token to use it.
    ...(purpose === "drive" ? { scope: "openid email " + DRIVE_SCOPE, access_type: "offline", prompt: "consent select_account" }
      : { scope: "openid email", ...(purpose === "open" ? {} : { prompt: "select_account" }) }) });
  return new Response(null, { status: 302, headers: { location: "https://accounts.google.com/o/oauth2/v2/auth?" + q,
    "set-cookie": `__Host-nj_state=${state}; Path=/; Max-Age=600; HttpOnly; Secure; SameSite=Lax` } });
}

async function googleEmail(env, url, req) {
  const state = url.searchParams.get("state"), code = url.searchParams.get("code");
  // __Host- cookies cannot be set by any subdomain (tenants control *.nougenai.com hosts),
  // and the state must carry our own signature and be under 10 minutes old.
  const cookie = (req.headers.get("cookie") || "").match(/(?:^|;\s*)__Host-nj_state=([^;]+)/);
  if (!code || !state || !cookie || cookie[1] !== state) throw new Error("sign-in expired; start again");
  const purpose = await stateValid(env, state);
  if (!purpose) throw new Error("sign-in expired; start again");
  const r = await fetch("https://oauth2.googleapis.com/token", { method: "POST", headers: { "content-type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ code, client_id: env.GOOGLE_CLIENT_ID, client_secret: env.GOOGLE_CLIENT_SECRET,
      redirect_uri: `${url.origin}/google/callback`, grant_type: "authorization_code" }) });
  const j = await r.json();
  if (!j.id_token) throw new Error("Google did not confirm the sign-in");
  // Received directly from Google's token endpoint over TLS, so the payload is trusted (OIDC 3.1.3.7).
  const p = JSON.parse(atob(j.id_token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/")));
  const validIss = p.iss === "accounts.google.com" || p.iss === "https://accounts.google.com";
  if (!validIss || p.aud !== env.GOOGLE_CLIENT_ID || !p.email || p.email_verified !== true) throw new Error("that Google account has no verified email");
  return { email: String(p.email).toLowerCase(), purpose, refresh_token: j.refresh_token || "",
    scopes: String(j.scope || "").split(" ") };
}

// ------------------------------------------------------------------ node sign-in
// The node's HUD trusts the email Google just verified here: a one-time ticket,
// valid two minutes, HMAC-signed with the tenant's node token (only this worker
// and that node hold it). Format and checks: src/nougen_shards/hud_login.py.
export const TICKET_TTL_S = 120;
export async function hudTicket(t, now = Date.now()) {
  const claims = { exp: Math.floor(now / 1000) + TICKET_TTL_S, n: rand(12), sub: String(t.id) };
  const body = btoa(JSON.stringify(claims)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  return `${body}.${await hmacB64(String(t.token), "hud-ticket:" + body)}`;
}
async function openNode(env, email) {
  const tenant = await env.TENANTS.get("tenant:" + email, "json");
  const tun = await env.TENANTS.get("tunnel:" + email, "json");
  if (!tenant || !tenant.token || !(tenant.node_url || (tun && tun.hostname)))
    return shell("No node yet", `<h1>No node for this account yet</h1><p>That Google account has not joined NouGen.</p><p><a class="join-action" href="/">Join NouGen</a></p>`);
  // Same account id lookup() puts in node.json, which the node reads as NGS_HUD_USER.
  const id = tenant.tenant_id || email.split("@")[0];
  const base = String(tenant.node_url || "https://" + tun.hostname).replace(/\/+$/, "");
  if (!/^https:\/\/[A-Za-z0-9.-]+$/.test(base)) throw new Error("this node's address is not usable");
  const ticket = await hudTicket({ id, token: tenant.token });
  return new Response(null, { status: 302, headers: { location: `${base}/hud/ticket?t=${encodeURIComponent(ticket)}`,
    "cache-control": "no-store", "referrer-policy": "no-referrer" } });
}

// ------------------------------------------------------------------ links
// setup.sh reports how far it got, so the Join page can say "online" or say
// exactly why not, instead of sitting on Step 2. Only the names in
// SETUP_STATES are accepted; the page shows our words, never the script's.
async function setupState(env, req, code, op) {
  const json = (o, status = 200) => new Response(JSON.stringify(o), { status, headers: { "content-type": "application/json", "cache-control": "no-store" } });
  if (!(await env.TENANTS.get("enroll:" + code))) return json({ error: "unknown link" }, 404);
  if (op === "state") {
    if (req.method !== "GET") return json({ error: "use GET" }, 405);
    const s = await env.TENANTS.get("setup:" + code, "json");
    return json(s ? { state: s.state, message: SETUP_STATES[s.state] || "", at: s.at } : { state: "waiting", message: "" });
  }
  if (req.method !== "POST") return json({ error: "use POST" }, 405);
  const body = (await req.text()).slice(0, 256);
  let state = "";
  try { state = String(JSON.parse(body).state || ""); } catch { /* not JSON */ }
  if (!Object.prototype.hasOwnProperty.call(SETUP_STATES, state)) return json({ error: "unknown state" }, 400);
  await env.TENANTS.put("setup:" + code, JSON.stringify({ state, at: new Date().toISOString() }), { expirationTtl: 86400 * 14 });
  return json({ ok: true });
}
async function lookup(env, code) {
  if (!/^[A-Za-z0-9_-]{24,}$/.test(code)) return null;
  const email = await env.TENANTS.get("enroll:" + code);
  if (!email) return null;
  const tenant = await env.TENANTS.get("tenant:" + email, "json");
  const tun = await env.TENANTS.get("tunnel:" + email, "json");
  if (!tenant || !tun || !tenant.token || !tun.tunnel_token) return null;
  return { id: tenant.tenant_id || email.split("@")[0], token: tenant.token, tunnel: tun.tunnel_token,
    port: tenant.port || 4444, url: tenant.node_url || "https://" + tun.hostname, name: (tenant.name || tenant.tenant_id || email).split(/[ .@-]/)[0] };
}

// ------------------------------------------------------------------ Drive option
// For people with no computer: their memory lives in their own Google Drive
// (the hidden app folder), served by the nougen-drive worker. The TENANTS
// record has the same shape as a computer node's, so the shards gateway routes
// to it unchanged.
const DRIVE_DONE = (email) => `<p class="join-eyebrow">Ready</p>
<h1>You're set up</h1>
<p class="join-lead">Your memory now lives in your own Google Drive, encrypted, in a hidden folder only NouGen can see. Nothing to install.</p>
<section class="join-panel"><ol class="join-steps" aria-label="Connect your AI">
${step(1, "Open Claude, ChatGPT or Gemini", "in a browser, add a custom connector. Gemini calls it a custom app.")}
${step(2, "Paste this address", "https://shards.nougenai.com/mcp")}
${step(3, "Sign in", `with the same Google account (${esc(email)}).`)}
</ol></section>`;

export async function driveJoin(env, req, email, g, provisionFetch = fetch) {
  if (!g.refresh_token || !g.scopes.includes(DRIVE_SCOPE))
    return shell("Drive access needed", `<h1>Google Drive access was not granted</h1><p>NouGen needs its own hidden folder in your Drive to keep your memory. <a class="join-action" href="/google/drive">Try again</a></p>`);
  const known = await env.TENANTS.get("tenant:" + email, "json");
  if (known && known.kind !== "drive")
    return shell("Already joined", `<h1>This account already has a NouGen node</h1><p>It runs on your computer. <a class="join-action" href="/open">Open it</a></p>`);
  if (!known && !(await underIpLimit(env, req.headers.get("cf-connecting-ip") || "?")))
    return shell("Try later", "<h1>Too many sign-ups</h1><p>This network has created several accounts today. Try again tomorrow.</p>");
  if (!env.DRIVE_URL || !env.DRIVE_PROVISION_SECRET) throw new Error("the Google Drive option is not configured yet");
  const r = await provisionFetch(String(env.DRIVE_URL).replace(/\/+$/, "") + "/provision", { method: "POST",
    headers: { "content-type": "application/json", "x-provision-secret": env.DRIVE_PROVISION_SECRET },
    body: JSON.stringify({ email, refresh_token: g.refresh_token }) });
  const j = await r.json().catch(() => ({}));
  if (!r.ok || !j.token || !/^https:\/\//.test(j.node_url || "")) throw new Error("could not set up your Drive memory; try again");
  await env.TENANTS.put("tenant:" + email, JSON.stringify({ tenant_id: j.tenant_id, token: j.token, node_url: j.node_url, kind: "drive" }));
  // The gateway admits a Google sign-in only with an allow:<email> entry
  // (same value fleet-mcp's own enrollment writes).
  await env.TENANTS.put("allow:" + email, "1");
  return shell("You're set up", DRIVE_DONE(email));
}

export default {
  async fetch(req, env) {
    const url = new URL(req.url), path = url.pathname;
    try {
      if (path === "/health") return new Response("ok");
      if (path === "/") return shell("Join NouGen", landing(offerOf(url.searchParams.get("offer") || ""), billingReady(env)), true);
      if (path === "/plan/done") return shell("Back from checkout", PLAN_DONE);
      if (path === "/billing") return billingReady(env) ? googleStart(env, url, "billing") : notOpen();
      if (path === "/privacy") return shell("Privacy", PRIVACY);
      if (path === "/terms") return shell("Terms", TERMS);
      if (path === "/google/start") return url.searchParams.has("plan") && !billingReady(env) ? notOpen() : googleStart(env, url);
      if (path === "/open") return googleStart(env, url, "open");
      if (path === "/google/drive") return googleStart(env, url, "drive");
      if (path === "/google/callback") {
        const g = await googleEmail(env, url, req);
        const { email, purpose } = g;
        if (purpose === "open") return openNode(env, email);
        if (purpose === "billing") return billingSignedIn(env, url.origin, email);
        if (planInPurpose(purpose)) return billingSignedIn(env, url.origin, email, planInPurpose(purpose));
        if (purpose === "drive") return driveJoin(env, req, email, g);
        const known = await env.TENANTS.get("tenant:" + email);
        if (!known && !(await underIpLimit(env, req.headers.get("cf-connecting-ip") || "?")))
          return shell("Try later", "<h1>Too many sign-ups</h1><p>This network has created several nodes today. Try again tomorrow.</p>");
        await provision(env, email);
        if (offerOf(purpose)) await markOffer(env, email, purpose);
        return Response.redirect(`${url.origin}/j/${await mintLink(env, email)}`, 302);
      }
      const r = path.match(/^\/j\/([A-Za-z0-9_-]{24,})\/(report|state)$/);
      if (r) return setupState(env, req, r[1], r[2]);
      const m = path.match(/^\/j\/([^/]+)(\/setup(\.sh)?)?\/?$/);
      if (m) {
        const t = await lookup(env, m[1]);
        if (!t) return shell("Link expired", `<h1>This link has expired</h1><p><a class="join-action" href="/">Start again</a></p>`);
        if (!m[2]) return linkPage(t.name, m[1], String(t.url || "").replace(/^https:\/\//, ""));
        const sh = !!m[3];
        // Linux and macOS setup can fall back to the relay; the Windows setup
        // has no relay step, so it is not given an address it would not use.
        if (sh) t.relay_url = await relayProvision(env, t);
        const open_url = url.origin + "/open";
        return new Response(sh ? setupSh({ ...t, code: m[1], origin: url.origin, open_url }) : setupCmd({ ...t, open_url }), { headers: { "content-type": "application/octet-stream", "cache-control": "no-store",
          "content-disposition": `attachment; filename="${sh ? "setup-nougen.sh" : "Set up NouGen.cmd"}"` } });
      }
      return new Response("Not found", { status: 404 });
    } catch (e) {
      return shell("Something went wrong", `<h1>Something went wrong</h1><p>${esc(e.message || e)}</p><p><a class="join-action" href="/">Try again</a></p>`);
    }
  },
};
