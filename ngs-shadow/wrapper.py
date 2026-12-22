#!/usr/bin/env python3
"""NGS shadow wrapper: SQL vault is primary, NGS mirrors, recall compares.

Operator-approved 2026-12-19. Production never flips here:
- remember(): SQL via nougen CLI FIRST (source of truth), then NGS shadow
  with ONNX MiniLM embedding (same embed path as production). NGS failure
  is logged, never raised into the SQL path.
- recall(): runs both, appends comparison to shadow log, returns SQL hits.
Namespaces: SQL shards live in nougen_shards_<N>.db; migration ns is the
DB stem. New shadow writes default to the newest DB stem discovered in the
vault dir (runtime discovery, no hard-coded namespace).
"""

from __future__ import annotations
import argparse, hashlib, json, os, sqlite3, subprocess, sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HOME = Path.home()
sys.path.insert(0, str(ROOT / "vendor"))
sys.path.insert(0, str(HOME / "workspace/nougenshards/src"))


def _env(name, default):
    return os.environ.get(name, default)


class Shadow:
    def __init__(self, shadow_dir=None, sql_vault=None, log_path=None):
        self.dir = Path(shadow_dir or _env("NGS_SHADOW_DIR", ROOT))
        self.vault = self.dir / "vault"
        self.lib = str(self.dir / "vendor/libnougenshards.so")
        self.sql_vault = Path(
            sql_vault or _env("NOUGEN_VAULT_DIR", HOME / ".nougen/shards")
        )
        self.log_path = Path(log_path or self.dir / "shadow-log.jsonl")
        self.cli_cwd = HOME / "workspace/nougenshards"
        self._ngs = None

    # ---------- helpers ----------
    def _log(self, rec):
        rec["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        try:
            with open(self.log_path, "a") as f:
                f.write(json.dumps(rec) + "\n")
        except Exception:
            pass

    def namespaces(self):
        return sorted(p.stem for p in self.sql_vault.glob("nougen_shards_*.db"))

    def default_ns(self):
        ns = self.namespaces()
        return ns[-1] if ns else "default"

    def _cli(self, args, stdin=None, timeout=180):
        env = {
            **os.environ,
            "NOUGEN_VAULT_DIR": str(self.sql_vault),
            "NO_PROXY": "127.0.0.1,localhost",
        }
        r = subprocess.run(
            [str(self.cli_cwd / ".venv/bin/nougen"), *args],
            input=stdin,
            capture_output=True,
            text=True,
            cwd=self.cli_cwd,
            env=env,
            timeout=timeout,
        )
        return r

    def _embed(self, text):
        from nougen_shards.embed_providers import onnx_embed

        return onnx_embed([text])[0]

    def _open_ngs(self):
        if self._ngs is None:
            import ngs

            self._ngs = ngs.NgsVault(str(self.vault), create=False, lib_path=self.lib)
        return self._ngs

    def close(self):
        if self._ngs is not None:
            try:
                self._ngs.close()
            finally:
                self._ngs = None

    # ---------- bootstrap ----------
    def bootstrap(self, force=False):
        """Copy SQL vault (backup API, read-only source) + migrate as-merged."""
        if (self.vault / "migration_receipt.json").exists() and not force:
            return json.loads((self.vault / "migration_receipt.json").read_text())
        copy_dir = self.dir / "vault-copy"
        copy_dir.mkdir(parents=True, exist_ok=True)
        for db in sorted(self.sql_vault.glob("*.db")):
            src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            dst = sqlite3.connect(str(copy_dir / db.name))
            try:
                src.backup(dst)
            except Exception as e:
                self._log({"op": "bootstrap_copy_skip", "db": db.name, "err": str(e)})
            finally:
                dst.close()
                src.close()
        sys.path.insert(0, str(self.dir / "vendor"))
        import migrate_sqlite

        rc = migrate_sqlite.cmd_import(copy_dir, self.vault, lib_path=self.lib)
        receipt = json.loads((self.vault / "migration_receipt.json").read_text())
        receipt["import_rc"] = rc
        self._log(
            {
                "op": "bootstrap",
                "facts": receipt.get("facts_written"),
                "parity_sha": receipt.get("projection_sha256"),
                "rc": rc,
            }
        )
        return receipt

    # ---------- remember: SQL first, NGS shadow ----------
    def remember(self, text, tags=(), ns=None, title=None):
        ns = ns or self.default_ns()
        if not text.strip():
            raise ValueError("text must not be empty")
        # The SQL CLI derives its title from the first 30 characters.
        sql_title = text.strip()[:30]
        t0 = time.perf_counter()
        args = ["add", "--stdin", "--json"]
        if tags:
            args += ["--tags", ",".join(tags)]
        r = self._cli(args, stdin=text)
        sql_ms = (time.perf_counter() - t0) * 1000
        try:
            capture = json.loads(r.stdout)
        except (ValueError, TypeError):
            capture = {}
        if r.returncode != 0 or capture.get("captured") is not True:
            raise RuntimeError(
                f"SQL primary write failed rc={r.returncode}: {capture.get('reason') or capture.get('error') or 'no capture confirmation'}"
            )
        result = {
            "sql_ok": True,
            "sql_ms": round(sql_ms, 1),
            "sql_id": capture.get("shard_id"),
            "sql_db": capture.get("db_index"),
            "ns": ns,
            "ngs_ok": False,
        }
        try:
            vec = self._embed(text)
            t1 = time.perf_counter()
            v = self._open_ngs()
            ids = v.remember_many(
                [
                    {
                        "ns": ns,
                        "title": sql_title,
                        "body": text.strip(),
                        "tags": list(tags) + ["shadow:dual-write"],
                        "vecs": [(f"nougen-embed-{len(vec)}", vec)],
                        "schema": 0,
                    }
                ],
                no_sync=False,
            )
            self.close()  # close saves kw.idx (save-gate fixed #380)
            result.update(
                ngs_ok=True,
                ngs_id=ids[0],
                vec_dim=len(vec),
                ngs_ms=round((time.perf_counter() - t1) * 1000, 1),
            )
        except Exception as e:  # failure isolation: SQL already committed
            result["ngs_err"] = f"{type(e).__name__}: {e}"
            try:
                self.close()
            except Exception:
                self._ngs = None
        self._log({"op": "remember", **result})
        return result

    # ---------- recall: both, compare, return SQL ----------
    def recall(self, query, k=5, ns=""):
        t0 = time.perf_counter()
        r = self._cli(["search", "--json", "--local-only", "--no-window", query])
        sql_ms = (time.perf_counter() - t0) * 1000
        sql_hits = []
        if r.returncode == 0:
            try:
                rows = json.loads(r.stdout)
                sql_hits = [
                    {
                        "id": x.get("id"),
                        "title": (x.get("title") or "")[:120],
                        "body_hash": hashlib.sha256(
                            (x.get("content") or "").encode()
                        ).hexdigest(),
                    }
                    for x in rows[:k]
                ]
            except Exception:
                pass
        cmp_rec = {
            "op": "recall",
            "k": k,
            "sql_ms": round(sql_ms, 1),
            "sql_hit_count": len(sql_hits),
            "sql_ids": [h["id"] for h in sql_hits],
            "ngs_ok": False,
        }
        try:
            vec = self._embed(query)
            t1 = time.perf_counter()
            v = self._open_ngs()
            res = v.recall(
                text=query, k=k, ns=ns, vec=(f"nougen-embed-{len(vec)}", vec)
            )
            ngs_ms = (time.perf_counter() - t1) * 1000
            self.close()
            ngs_titles = [h["title"][:120] for h in res["hits"]]
            sql_set = {h["title"].strip().lower() for h in sql_hits}
            overlap = sum(1 for t in ngs_titles if t.strip().lower() in sql_set)
            sql_bodies = {h["body_hash"] for h in sql_hits}
            body_overlap = sum(
                1
                for h in res["hits"]
                if hashlib.sha256(h["body"].encode()).hexdigest() in sql_bodies
            )
            cmp_rec.update(
                ngs_ok=True,
                ngs_ms=round(ngs_ms, 1),
                ngs_hit_count=len(ngs_titles),
                ngs_scores=[round(h["score"], 3) for h in res["hits"]],
                arms_complete=res["arms_complete"],
                abstained=res["abstained"],
                timed_out=res["timed_out"],
                title_overlap=overlap,
                body_overlap=body_overlap,
                overlap_frac=round(overlap / max(1, min(k, len(ngs_titles) or k)), 3),
            )
        except Exception as e:
            cmp_rec["ngs_err"] = type(e).__name__
            self.close()
        self._log(cmp_rec)
        return {"hits": sql_hits, "source": "sql-primary", "compare": cmp_rec}


def main():
    p = argparse.ArgumentParser(prog="ngs-shadow")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("bootstrap")
    a = sub.add_parser("remember")
    a.add_argument("text")
    a.add_argument("--tags", default="")
    a.add_argument("--ns", default=None)
    b = sub.add_parser("recall")
    b.add_argument("query")
    b.add_argument("--k", type=int, default=5)
    sub.add_parser("status")
    args = p.parse_args()
    s = Shadow()
    if args.cmd == "bootstrap":
        print(json.dumps(s.bootstrap(), indent=2)[:2000])
    elif args.cmd == "remember":
        print(
            json.dumps(
                s.remember(
                    args.text, tags=[t for t in args.tags.split(",") if t], ns=args.ns
                ),
                indent=2,
            )
        )
    elif args.cmd == "recall":
        print(json.dumps(s.recall(args.query, k=args.k), indent=2)[:3000])
    elif args.cmd == "status":
        print(
            json.dumps(
                {
                    "shadow_vault": str(s.vault),
                    "exists": s.vault.exists(),
                    "namespaces": s.namespaces(),
                    "log_lines": sum(1 for _ in open(s.log_path))
                    if s.log_path.exists()
                    else 0,
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
