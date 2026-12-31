"""Deploy the universal nougen-join worker to join.<zone>.

    python workers/join/deploy.py

Reads from the keymaker (never printed): the join service's scoped Cloudflare token
(newest CLOUDFLARE_JOIN_TOKEN_*; the live one is kept if none), NOUGEN_JOIN_GOOGLE_CLIENT_ID/_SECRET, and the
operator's full token only to upload the script and bind the custom domain.
"""
import json
import os
import pathlib
import re
import sqlite3
import sys
import urllib.error
import urllib.request
import uuid

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
from nougen_shards import keymaker  # noqa: E402
from nougen_shards import tenant_onboard as t  # noqa: E402

HERE = pathlib.Path(__file__).resolve().parent
SCRIPT = "nougen-join"
ZONE = os.environ.get("NOUGEN_JOIN_ZONE", "nougenai.com")


DEFAULT_JOIN_TOKEN_NAME = "CLOUDFLARE_JOIN_TOKEN_20261111_1657"


def newest(prefix, fallback=DEFAULT_JOIN_TOKEN_NAME):
    names = {k for k in os.environ if k.startswith(prefix) and os.environ.get(k)}
    try:
        names |= {str(k) for k in keymaker.list_providers() if str(k).startswith(prefix)}
    except Exception:
        pass
    store_paths = [keymaker.db_path()]
    try:
        res = keymaker.resolve_secrets_store()
        store_paths.append(res.get("active"))
        store_paths.extend(item["path"] for item in res.get("live", ()))
    except Exception:
        pass
    seen = set()
    for p in store_paths:
        if not p or str(p) in seen:
            continue
        seen.add(str(p))
        con = None
        try:
            con = sqlite3.connect(str(p))
            for (tbl,) in con.execute("select name from sqlite_master where type='table'"):
                cols = [c[1] for c in con.execute(f"pragma table_info({tbl})")]
                col = next((c for c in cols if c in ("secret_key", "key", "name", "title")), None)
                if col:
                    names |= {n for (n,) in con.execute(f"select {col} from {tbl}") if str(n).startswith(prefix)}
        except sqlite3.Error:
            pass
        finally:
            if con is not None:
                con.close()
    for candidate in sorted(names, reverse=True):
        val = keymaker.get_secret(candidate)
        if val:
            return val
    if fallback:
        val = keymaker.get_secret(fallback)
        if val:
            return val
    raise SystemExit(f"no keymaker secret starting {prefix}; run tools/join_mint_token.py")


def client():
    import inspect
    cls = [k for _, k in inspect.getmembers(t, inspect.isclass)
           if "__init__" in k.__dict__ and "account_id" in inspect.signature(k.__init__).parameters][0]
    return cls(token=t._resolve_cf_token())


RELAY_URL_RE = re.compile(r"^(wss|https)://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?$")
KV_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def relay_bindings(env) -> list:
    """Bindings that let the join worker provision accounts on the relay.

    Off unless the person deploying sets BOTH NOUGEN_JOIN_RELAY_URL (the
    relay's wss:// or https:// address) and NOUGEN_JOIN_RELAY_AUTH_KV_ID (the
    id of the relay's RELAY_AUTH namespace). Setting only one, or a value that
    is not well formed, stops the deploy: a half-configured relay would hand
    out an address the relay then refuses.
    """
    url = (env.get("NOUGEN_JOIN_RELAY_URL") or "").strip()
    kv_id = (env.get("NOUGEN_JOIN_RELAY_AUTH_KV_ID") or "").strip()
    if not url and not kv_id:
        return []
    if not url or not kv_id:
        raise SystemExit("relay: set both NOUGEN_JOIN_RELAY_URL and NOUGEN_JOIN_RELAY_AUTH_KV_ID, or neither; nothing deployed")
    if not RELAY_URL_RE.match(url):
        raise SystemExit("relay: NOUGEN_JOIN_RELAY_URL must be a plain wss:// or https:// address; nothing deployed")
    if not KV_ID_RE.match(kv_id):
        raise SystemExit("relay: NOUGEN_JOIN_RELAY_AUTH_KV_ID is not a KV namespace id; nothing deployed")
    return [
        {"type": "kv_namespace", "name": "RELAY_AUTH", "namespace_id": kv_id},
        {"type": "plain_text", "name": "RELAY_URL", "text": url},
    ]


def live_bindings(c, acct) -> set:
    """Names bound on the running worker; empty only when the script does not exist yet.
    This upload's "inherit" can only copy from the LATEST uploaded version (Cloudflare rejects a
    version id here), so it is refused unless that is the deployed one. Asked only when the
    keymaker is missing something, so a failed or unclear read stops the deploy."""
    base = f"/accounts/{acct}/workers/scripts"
    try:
        if not any(s.get("id") == SCRIPT for s in c.call("GET", base) or []):
            return set()
        deployed = c.call("GET", f"{base}/{SCRIPT}/deployments")["deployments"][0]["versions"]
        uploaded = c.call("GET", f"{base}/{SCRIPT}/versions")["items"]
        latest = max(uploaded, key=lambda v: v["number"])["id"]
        if [v["version_id"] for v in deployed] != [latest]:
            raise ValueError("the latest upload is not the only deployed version")
        bound = c.call("GET", f"{base}/{SCRIPT}/versions/{latest}")["resources"]["bindings"]
        return {b["name"] for b in bound}
    except Exception as e:  # noqa: BLE001 - unknown must not read as "nothing bound"
        raise SystemExit(f"cannot keep the live worker's bindings ({e}); nothing deployed")


def provisioning_token(live) -> dict:
    """CF_API_TOKEN: the named or newest join token, else keep the one already live."""
    name = os.environ.get("NOUGEN_JOIN_CF_TOKEN_NAME", "").strip()
    try:
        value = keymaker.get_secret(name) if name else newest("CLOUDFLARE_JOIN_TOKEN_")
    except SystemExit:
        if "CF_API_TOKEN" not in live():
            raise
        print("no CLOUDFLARE_JOIN_TOKEN_* in keymaker: inheriting the live worker's")
        return {"type": "inherit", "name": "CF_API_TOKEN"}
    return {"type": "secret_text", "name": "CF_API_TOKEN", "text": value}


def billing_bindings(env, live=lambda: set()) -> list:
    """Bindings that turn on paid checkout through the nougen-billing worker.

    On when the keymaker holds NOUGEN_JOIN_BILLING_SITE_TOKEN, the token the
    billing worker's "join" site expects, or when the running worker already has
    it (kept as is). NOUGEN_JOIN_BILLING=off turns it off. A service binding is used
    because a worker cannot fetch another worker's workers.dev address.
    """
    if (env.get("NOUGEN_JOIN_BILLING") or "").strip().lower() == "off":
        return []
    token = keymaker.get_secret("NOUGEN_JOIN_BILLING_SITE_TOKEN")
    if not token:
        if {"BILLING", "BILLING_SITE_TOKEN"} <= live():
            print("NOUGEN_JOIN_BILLING_SITE_TOKEN not in keymaker: keeping the live checkout bindings")
            return [{"type": "inherit", "name": "BILLING"}, {"type": "inherit", "name": "BILLING_SITE_TOKEN"}]
        print("NOUGEN_JOIN_BILLING_SITE_TOKEN not in keymaker: paid checkout stays off")
        return []
    service = (env.get("NOUGEN_JOIN_BILLING_SERVICE") or "nougen-billing").strip()
    return [
        {"type": "service", "name": "BILLING", "service": service, "environment": "production"},
        {"type": "secret_text", "name": "BILLING_SITE_TOKEN", "text": token},
    ]


def _google_pair() -> list:
    """Google sign-in client for join, resolved as a PAIR. Both in the keymaker: send both.
    Neither: keep the live worker's pair (Cloudflare "inherit"; needs an existing worker, so a
    first-ever deploy fails loudly at the API). Only one: refuse, since a new id with an old
    secret (or the reverse) breaks sign-in."""
    cid = keymaker.get_secret("NOUGEN_JOIN_GOOGLE_CLIENT_ID")
    sec = keymaker.get_secret("NOUGEN_JOIN_GOOGLE_CLIENT_SECRET")
    if cid and sec:
        return [{"type": "secret_text", "name": "GOOGLE_CLIENT_SECRET", "text": sec},
                {"type": "plain_text", "name": "GOOGLE_CLIENT_ID", "text": cid}]
    if not cid and not sec:
        print("NOUGEN_JOIN_GOOGLE_CLIENT_ID/SECRET not in keymaker: inheriting the live worker's pair")
        return [{"type": "inherit", "name": "GOOGLE_CLIENT_SECRET"},
                {"type": "inherit", "name": "GOOGLE_CLIENT_ID"}]
    raise SystemExit("only one of NOUGEN_JOIN_GOOGLE_CLIENT_ID/SECRET is in the keymaker; "
                     "store both or neither; nothing deployed")


def main():
    c = client()
    acct = c.account_id
    zone = t._zone_for(c, "join." + ZONE)
    def live():
        return live_bindings(c, acct)

    bindings = [
        {"type": "ratelimit", "name": "JOIN_RL", "namespace_id": "1001", "simple": {"limit": 3, "period": 60}},
        {"type": "durable_object_namespace", "name": "COORD", "class_name": "JoinCoordinator"},
        {"type": "kv_namespace", "name": "TENANTS", "namespace_id": t._find_namespace(c)},
        provisioning_token(live),
        *_google_pair(),
        {"type": "plain_text", "name": "CF_ACCOUNT_ID", "text": acct},
        {"type": "plain_text", "name": "CF_ZONE_ID", "text": zone},
        {"type": "plain_text", "name": "ZONE_NAME", "text": ZONE},
        {"type": "plain_text", "name": "NODE_PORT", "text": "4444"},
        {"type": "plain_text", "name": "JOIN_MAX_PER_IP_DAY", "text": "5"},
        {"type": "plain_text", "name": "LINK_TTL_DAYS", "text": "14"},
    ]
    bindings += relay_bindings(os.environ)
    bindings += billing_bindings(os.environ, live)
    if any(b.get("text") in (None, "") for b in bindings if b["type"] in ("secret_text", "plain_text")):
        raise SystemExit("a keymaker value is missing; nothing deployed")
    meta = {"main_module": "worker.js", "compatibility_date": "2026-11-11", "bindings": bindings,
            "observability": {"enabled": True}}
    # First deploy with the coordinator creates its SQLite-backed class (migration v1);
    # later deploys must not repeat the migration.
    # The settings endpoint does not reliably report the applied migration tag, so the
    # script LIST is the source of truth; a 412 (migration already applied) is retried
    # once without the migration.
    try:
        listed = c.call("GET", f"/accounts/{acct}/workers/scripts") or []
        tag = next((s.get("migration_tag") for s in listed if s.get("id") == SCRIPT), None)
    except Exception:  # noqa: BLE001 - first deploy of the script
        tag = None
    if tag != "v1":
        meta["migrations"] = {"new_tag": "v1", "new_sqlite_classes": ["JoinCoordinator"]}

    def upload(m):
        # strict: an "inherit" that resolves to nothing fails the upload instead of being dropped.
        b = uuid.uuid4().hex
        body = b""
        for name, ctype, data in (("metadata", "application/json", json.dumps(m).encode()),
                                  ("worker.js", "application/javascript+module", (HERE / "worker.js").read_bytes())):
            fn = f'; filename="{name}"' if name != "metadata" else ""
            body += f'--{b}\r\nContent-Disposition: form-data; name="{name}"{fn}\r\nContent-Type: {ctype}\r\n\r\n'.encode() + data + b"\r\n"
        body += f"--{b}--\r\n".encode()
        req = urllib.request.Request(f"{t.CF_API}/accounts/{acct}/workers/scripts/{SCRIPT}?bindings_inherit=strict", data=body, method="PUT",
                                     headers={"Authorization": "Bearer " + t._resolve_cf_token(),
                                              "Content-Type": f"multipart/form-data; boundary={b}"})
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())["success"]

    try:
        ok = upload(meta)
    except urllib.error.HTTPError as e:
        if e.code != 412 or "migrations" not in meta:
            raise
        meta.pop("migrations")  # already applied on a previous deploy
        ok = upload(meta)
    print("script uploaded:", ok)
    c.call("PUT", f"/accounts/{acct}/workers/domains",
           body={"hostname": "join." + ZONE, "service": SCRIPT, "zone_id": zone, "environment": "production"})
    print("live at https://join." + ZONE)


if __name__ == "__main__":
    main()
