"""Run the bench jobs through the chain and through the master alone, then compare.

    TRCKR_URL=<board> PYTHONPATH=src python evals/chain_bench/run.py --out chain-bench.json

Needs a signed-in `claude` on PATH and a sandbox (Linux with bubblewrap, or macOS), because the
checks and the graders run code the models wrote. Without a sandbox it stops before the first call. The locked model is never called: both sides go
through chain.Caller, which refuses it. Costs are list price from the Trckr board.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import jobs as bench  # noqa: E402

from nougen_shards import chain  # noqa: E402

NUMBERS = ("calls", "input", "cache_read", "cache_write", "output", "cost_before_cache_usd", "cost_usd")


def alone(job: bench.BenchJob, caller: chain.Caller) -> chain.Job:
    """The same ask and context, one call, straight to the master."""
    out = chain.Job(job.ask, job.context, job.kind, job.checks)
    text, step = caller.call(chain.RANKS[-1], chain._DRAFT_SYSTEM, chain._ask_block(job.ask, job.context), out.cap_usd)
    verdict, _, answer = chain.parse_reply(text)
    out.answer = answer if verdict else text.strip("\n")
    out.steps.append(step)
    out.outcome = "accepted" if step.outcome == "draft" else "stopped"
    out.reason = step.error
    return out


def side(job: bench.BenchJob, done: chain.Job) -> dict:
    return {"outcome": done.outcome, "by": done.accepted_by, "grade": round(job.grade(done.answer), 3),
            "route": done.route, "job_id": done.id, "path": chain.climb_line(done), "reason": done.reason, "answer": done.answer,
            "totals": chain.totals(done.steps), "steps": [asdict(s) for s in done.steps]}


def no_answer(done: chain.Job) -> str:
    """The error, when a side ended because a model could not be reached. That says nothing about quality."""
    last = done.steps[-1] if done.steps else None
    return last.error if last and last.outcome in ("error", "stop", "quota", "locked") else ""


def summed(rows: list, who: str) -> dict:
    t = {k: round(sum(r[who]["totals"][k] for r in rows), 6) for k in NUMBERS}
    t["grade"] = round(sum(r[who]["grade"] for r in rows) / len(rows), 3)
    return t


def table(rows: list) -> str:
    head = ("| job | side | grade | calls | input | cache read | cache write | output | $ before cache | $ |\n"
            "|---|---|---|---|---|---|---|---|---|---|\n")

    def line(name, who, grade, t):
        return (f"| {name} | {who} | {grade:.2f} | {t['calls']} | {t['input']:,} | {t['cache_read']:,} | "
                f"{t['cache_write']:,} | {t['output']:,} | {t['cost_before_cache_usd']:.6f} | {t['cost_usd']:.6f} |\n")
    out = head
    for r in rows:
        for who in ("chain", "alone"):
            out += line(r["job"], who, r[who]["grade"], r[who]["totals"])
    for who in ("chain", "alone"):
        t = summed(rows, who)
        out += line("**all**", who, t["grade"], t)
    by_rank = {}
    for r in rows:
        for s in r["chain"]["steps"]:
            by_rank.setdefault(s["rank"], []).append(s)
    out += "\n| rank | calls | input | cache read | cache write | output | $ |\n|---|---|---|---|---|---|---|\n"
    for rank, ss in by_rank.items():
        us = [u for s in ss for u in s["usages"]]
        out += (f"| {rank} | {len(ss)} | {sum(u['input'] for u in us):,} | {sum(u['cache_read'] for u in us):,} | "
                f"{sum(u['cache_write_5m'] + u['cache_write_1h'] for u in us):,} | "
                f"{sum(u['output'] for u in us):,} | {sum(s['cost_usd'] for s in ss):.6f} |\n")
    out += "\nPaths:\n" + "".join(f"- {r['job']}: {r['chain']['path']}\n" for r in rows)
    return out


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", required=True)
    p.add_argument("--only", help="Comma-separated job names")
    p.add_argument("--repeat", type=int, default=1)
    p.add_argument("--cap-usd", type=float, default=3.0, help="Stop starting jobs past this list-price spend")
    p.add_argument("--no-trckr", action="store_true")
    p.add_argument("--auto", action="store_true", help="Let the scout pick each route instead of naming the kind")
    a = p.parse_args()
    out = Path(a.out).resolve()
    with bench.empty_folder() as d:
        if chain._sandbox(d) is None:
            print("not run: this machine has no sandbox for the code the models write", file=sys.stderr)
            return 2
        return compare(a, out)


def compare(a: argparse.Namespace, out: Path) -> int:
    board = chain.load_board()
    caller, rows, spent, code = chain.Caller(board), [], 0.0, 0
    pick = set(a.only.split(",")) if a.only else None
    for job in [j for j in bench.jobs() if not pick or j.name in pick] * a.repeat:
        if spent >= a.cap_usd:
            print(f"stopped before {job.name}: ${spent:.4f} of ${a.cap_usd:g} used", file=sys.stderr)
            break
        both = {"chain": chain.run_chain(chain.Job(job.ask, job.context, chain.AUTO if a.auto else job.kind,
                                                    job.checks), caller),
                "alone": alone(job, caller)}
        for done in both.values():
            spent += done.spent_usd
            why = "" if a.no_trckr else chain.log_trckr(done, done.steps)
            if why:
                print(f"[chain-bench] Trckr not written: {why}", file=sys.stderr)
        failed = {who: no_answer(done) for who, done in both.items() if no_answer(done)}
        if failed:
            # Leave the job out rather than grade it 0, and stop: the next call would fail the same way.
            print(f"stopped at {job.name}, not counted: " + "; ".join(f"{w}: {e}" for w, e in failed.items()),
                  file=sys.stderr)
            code = 2
            break
        rows.append({"job": job.name, "kind": job.kind, **{k: side(job, v) for k, v in both.items()}})
        # Written after every job, so a stop part way keeps what was paid for.
        out.write_text(json.dumps({"prices": board.source, "prices_fetched_at": board.fetched_at,
                                   "rows": rows}, indent=2), encoding="utf-8")
        print(f"{job.name}: chain {rows[-1]['chain']['grade']} alone {rows[-1]['alone']['grade']}", file=sys.stderr)
    if rows:
        print(table(rows))
    return code


if __name__ == "__main__":
    sys.exit(main())
