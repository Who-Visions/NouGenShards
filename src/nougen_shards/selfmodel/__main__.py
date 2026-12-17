"""CLI: python -m nougen_shards.selfmodel <command>

    turn|task|artifact FILE|-   record an event (JSON object or JSON lines)
    cycle --agent A [--force aggregate,recalibrate,drift]
    report --agent A            Mirror report + latest gap and candidates
    admit --agent A --candidate ID --paths p1 p2 ...
    verify                      check the hash chain
    agents                      list agents with an identity file or a record
"""
from __future__ import annotations

import argparse
import json
import sys

from . import cadence, mirror
from .gate import MorphGate
from .identity import known_agents, load
from .self_model import SelfModel, TamperedLedger


def _read(path: str) -> list[dict]:
    raw = sys.stdin.read() if path == "-" else open(path, encoding="utf-8").read()
    raw = raw.strip()
    if not raw:
        return []
    if raw.startswith("["):
        return json.loads(raw)
    try:
        return [json.loads(raw)]
    except json.JSONDecodeError:
        return [json.loads(line) for line in raw.splitlines() if line.strip()]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="nougen_shards.selfmodel")
    ap.add_argument("--db", default=None, help="self model database (default NOUGEN_SELF_MODEL_DB or ~/.nougen/state)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("turn", "task", "artifact"):
        p = sub.add_parser(name)
        p.add_argument("file")
    p = sub.add_parser("cycle")
    p.add_argument("--agent", required=True)
    p.add_argument("--force", default=None)
    p = sub.add_parser("report")
    p.add_argument("--agent", required=True)
    p = sub.add_parser("admit")
    p.add_argument("--agent", required=True)
    p.add_argument("--candidate", required=True)
    p.add_argument("--paths", nargs="*", default=[])
    sub.add_parser("verify")
    sub.add_parser("agents")
    a = ap.parse_args(argv)
    model = SelfModel(a.db)

    if a.cmd in ("turn", "task", "artifact"):
        out = []
        for row in _read(a.file):
            if a.cmd == "turn":
                out.append(cadence.on_turn(model, row["agent"], row).seq)
            elif a.cmd == "task":
                out.append(cadence.on_task(model, row).as_dict())
            else:
                out.append(cadence.on_artifact(model, load(row["agent"]), row).as_dict())
        print(json.dumps(out, indent=2, default=str))
    elif a.cmd == "cycle":
        force = [x for x in a.force.split(",") if x] if a.force else None
        print(json.dumps(cadence.run_cycle(model, load(a.agent), force=force), indent=2, default=str))
    elif a.cmd == "report":
        last_gap = model.last(a.agent, "gap")
        cands = [e.payload for e in model.events(a.agent, "candidate")][-3:]
        print(json.dumps({"mirror": mirror.report(model, a.agent).as_dict(), "self_model": model.snapshot(a.agent),
                          "gap": last_gap.payload if last_gap else None, "candidates": cands}, indent=2, default=str))
    elif a.cmd == "admit":
        v = MorphGate(model, load(a.agent)).admit(a.candidate, a.paths)
        print(json.dumps(v.as_dict(), indent=2))
        return 0 if v.decision != "rejected" else 2
    elif a.cmd == "verify":
        try:
            print(json.dumps({"ok": True, "events": model.verify(), "head": model.head()}))
        except TamperedLedger as exc:
            print(json.dumps({"ok": False, "error": str(exc)}))
            return 2
    elif a.cmd == "agents":
        print(json.dumps(sorted(set(known_agents()) | set(model.agents()))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
