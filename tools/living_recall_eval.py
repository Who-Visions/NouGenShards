"""Fixed stale-versus-current recall set: does what is true NOW come back first?

    python tools/living_recall_eval.py                     # through core.retrieve
    python tools/living_recall_eval.py --path federated    # through federated_retrieve (what /search serves)
    python tools/living_recall_eval.py --out before.json

Loads every shard in evals/living_recall_v1.jsonl into one throwaway vault, so each
case is a distractor for the others, then asks each question once. Ages are relative
to the moment of the run, so the set never goes stale itself. Keyword lanes only:
no embedding model, no network, never the operator's vault.

Case fields: ``want`` must rank first; ``below`` must not outrank it; ``present`` /
``absent`` must (not) be in the answer; ``reuse`` asks a second question about another
case's shards; ``$key`` inside tags and titles becomes the ``id@dbN`` of that shard.
Scoring math is recall_eval.score_query, the same as every other recall report.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT / "src"), str(ROOT / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import recall_eval as ev  # noqa: E402

CASES = ROOT / "evals" / "living_recall_v1.jsonl"
DOMAIN = "living-recall-eval"
_ENV = {"NOUGEN_EMBED_AT_CAPTURE": "0", "NOUGEN_QUERY_EMBED": "0", "NOUGEN_DISTILL_LANES": "0",
        "NOUGEN_RERANK": "0", "NOUGEN_CONSOLIDATE": "0", "NOUGEN_CLOUD_NODES": "", "NOUGEN_DENSITY_LLM": "0"}


def load_cases(path: Path = CASES) -> list:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


@contextmanager
def isolated_vault(core, root: Path):
    """Point core at an empty vault and put everything back afterwards."""
    env = dict(_ENV, NOUGEN_VAULT_DIR=str(root), NOUGEN_ROOT=str(root))
    saved_env = {k: os.environ.get(k) for k in env}
    saved_dir = core.GLOBAL_DIR
    os.environ.update(env)
    core.GLOBAL_DIR = root
    core.close_readonly_pool()
    try:
        yield
    finally:
        core.close_readonly_pool()
        core.GLOBAL_DIR = saved_dir
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def seed(core, cases: list, now: datetime) -> dict:
    """Capture every shard; returns {(case id, key): "id@dbN"}."""
    refs: dict = {}
    for case in cases:
        for sh in case["shards"]:
            def sub(text: str) -> str:
                for (cid, key), ref in refs.items():
                    if cid == case["id"]:
                        text = text.replace(f"${key}", ref)
                return text
            res = core.capture(sh["type"], sub(sh["title"]), sh["content"], tags=[sub(t) for t in sh["tags"]],
                               domain_key=DOMAIN, utility=sh.get("utility"),
                               original_timestamp=(now - timedelta(days=sh["age_days"])).isoformat())
            if not res.get("captured"):
                raise RuntimeError(f"{case['id']}/{sh['k']} not captured: {res}")
            if sh.get("utility"):  # usefulness is what people marked, so give it a real mark
                core.mark_shard(res["shard_id"], sh["utility"] > 1, res["db_index"])
            refs[(case["id"], sh["k"])] = f"{res['shard_id']}@db{res['db_index']}"
    return refs


def run(path: str = "core", k: int = 5, split: str = "all", cases_path: Path = CASES, repeat: int = 3) -> dict:
    from nougen_shards import core, federation
    cases = load_cases(cases_path)
    now = datetime.now(timezone.utc)
    rows, latencies = [], []
    orig_reorder = core.lost_in_the_middle_reorder
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, isolated_vault(core, Path(tmp)):
        refs = seed(core, cases, now)
        if path == "core":
            core.lost_in_the_middle_reorder = list  # measure rank, not the reader-facing interleave
        try:
            for case in cases:
                if split != "all" and case["split"] != split:
                    continue
                kw = {}
                if case.get("event_before_age") is not None:
                    kw["event_before"] = (now - timedelta(days=case["event_before_age"])).isoformat()
                if path == "federated" and kw:
                    continue  # the federated entry point takes no era bounds; app.py filters after it
                for _ in range(max(1, repeat)):
                    t0 = time.perf_counter()
                    if path == "core":
                        hits = core.retrieve(case["query"], limit=k, domain_key="*", **kw)
                    else:
                        hits = federation.federated_retrieve(case["query"], limit=k, domain_key="*")
                    latencies.append((time.perf_counter() - t0) * 1000)
                ranked = [f"{h.get('id')}@db{h.get('_db_index')}" for h in hits]
                src = case.get("reuse") or case["id"]
                score = ev.score_query(ranked, [refs[(src, case["want"])]], k)

                def pos(key):
                    ref = refs[(src, key)]
                    return ranked.index(ref) if ref in ranked else None
                want = pos(case["want"])
                order_ok = want is not None and all((p := pos(b)) is None or p > want for b in case["below"])
                present_ok = (all(pos(p) is not None for p in case["present"])
                              and all(pos(p) is None for p in case["absent"]))
                rows.append({"id": case["id"], "kind": case["kind"], "split": case["split"], "rank": score["rank"],
                             "order_ok": order_ok, "present_ok": present_ok, "score": score,
                             "passed": score["rank"] == 1 and order_ok and present_ok})
        finally:
            core.lost_in_the_middle_reorder = orig_reorder

    def agg(sel):
        out = ev.aggregate([r["score"] for r in sel])
        out["passed"] = sum(r["passed"] for r in sel)
        out["order_ok"] = sum(r["order_ok"] for r in sel)
        return out
    kinds = sorted({r["kind"] for r in rows})
    return {"path": path, "k": k, "overall": agg(rows),
            "by_split": {s: agg([r for r in rows if r["split"] == s]) for s in sorted({r["split"] for r in rows})},
            "by_kind": {kd: agg([r for r in rows if r["kind"] == kd]) for kd in kinds},
            "latency_ms": ev._latency_summary(latencies),
            "failed": [f"{r['id']} (rank {r['rank']})" for r in rows if not r["passed"]]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--path", choices=("core", "federated"), default="core")
    ap.add_argument("--split", choices=("all", "dev", "heldout"), default="all")
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--out", type=Path)
    a = ap.parse_args(argv)
    rep = run(a.path, a.k, a.split)
    if a.out:
        a.out.write_text(json.dumps(rep, indent=1), encoding="utf-8")
    line = lambda n, d: print(f"{n:18} n={d['n']:<3} first={d['recall@1']:.3f} mrr={d['mrr']:.3f} passed={d['passed']}/{d['n']}")  # noqa: E731
    line("overall", rep["overall"])
    for name, d in list(rep["by_split"].items()) + list(rep["by_kind"].items()):
        line(name, d)
    print("latency ms", rep["latency_ms"])
    print("failed:", ", ".join(rep["failed"]) or "none")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
