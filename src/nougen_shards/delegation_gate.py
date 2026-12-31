"""Solo or helpers: does splitting this work save enough time to be worth its extra tokens?

Helpers are not free. Each one starts up, reads the shared background again and returns
something that has to be merged. This compares the two plans with the same arithmetic and
says "helpers" only when the time saved clears a bar and the token growth stays under one.

After a split run, ``record`` stores how long it really took. Once enough runs exist, their
median actual/predicted ratio corrects the next prediction; until then the answer says it
is a guess. Advisory: ``coach_governor`` stays the hard stop on spend and fan-out.
Idea: Solo or Spawn (arXiv 2612.41716).
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import List, Optional, Sequence

SOLO, HELPERS = "solo", "helpers"
_FALLBACKS = {
    "NOUGEN_DELEGATE_MAX_HELPERS": 6.0,
    "NOUGEN_DELEGATE_STARTUP_S": 20.0,
    "NOUGEN_DELEGATE_MERGE_S": 15.0,       # per helper: read its return and join it
    "NOUGEN_DELEGATE_RETURN_TOKENS": 300.0,
    "NOUGEN_DELEGATE_MIN_SAVING": 0.25,    # share of solo time
    "NOUGEN_DELEGATE_MAX_TOKEN_GROWTH": 2.0,
    "NOUGEN_DELEGATE_MIN_RUNS": 5.0,
}


def setting(name: str) -> float:
    try:
        return max(0.0, float(os.environ.get(name, "")))
    except ValueError:
        return _FALLBACKS[name]


@dataclass
class Plan:
    id: str
    choice: str
    why: str
    helpers: int
    solo_s: float
    helpers_s: float
    solo_tokens: int
    helpers_tokens: int
    raw_helpers_s: float
    runs_behind_it: int


def _log() -> Path:
    raw = os.environ.get("NOUGEN_DELEGATE_LOG")
    return Path(raw) if raw else Path.home() / ".nougen" / "metrics" / "delegation.jsonl"


def _append(event: dict) -> None:
    path = _log()
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(event) + "\n"
    try:
        with path.open("rb") as fh:
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) != b"\n":
                line = "\n" + line  # an earlier write was cut off: keep this event on its own line
    except OSError:
        pass  # no log yet, or an empty one
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)


def _events() -> List[dict]:
    out = []
    try:
        lines = _log().read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue  # a torn last line must not stop planning
        if isinstance(event, dict):
            out.append(event)
    return out


def correction() -> tuple:
    """(median actual/predicted of split runs that worked, how many). 1.0 until there are enough."""
    ratios = [e["actual_s"] / e["raw_helpers_s"] for e in _events()
              if e.get("ev") == "run" and e.get("mode") == HELPERS and e.get("ok") and e.get("raw_helpers_s")]
    if len(ratios) < max(1, setting("NOUGEN_DELEGATE_MIN_RUNS")):
        return 1.0, 0
    return statistics.median(ratios), len(ratios)


def _longest(parts: Sequence[float], width: int) -> float:
    """Finish time when the longest parts are handed out first."""
    load = [0.0] * width
    for p in sorted(parts, reverse=True):
        load[load.index(min(load))] += p
    return max(load)


def plan(part_seconds: Sequence[float], part_tokens: int = 0, shared_tokens: int = 0,
         independent: bool = True, cpu_bound: bool = False) -> Plan:
    parts = [float(p) for p in part_seconds]
    if not parts or min(parts) < 0:
        raise ValueError("give the seconds of at least one part, none below zero")
    n = len(parts)
    solo_s, solo_tokens = sum(parts), shared_tokens + n * part_tokens
    cap = int(setting("NOUGEN_DELEGATE_MAX_HELPERS"))
    if cpu_bound:
        cap = min(cap, max(1, (os.cpu_count() or 2) // 2))
    pid = uuid.uuid4().hex[:12]
    if not independent or n < 2 or cap < 2:
        why = ("the parts depend on each other" if not independent else
               "there is only one part" if n < 2 else "this machine or its settings allow one helper at most")
        return Plan(pid, SOLO, why, 0, solo_s, solo_s, solo_tokens, solo_tokens, 0.0, 0)
    ratio, runs = correction()
    best, spare = None, None  # the fastest width within the token limit, and the fastest of all
    for width in range(2, min(cap, n) + 1):
        raw = setting("NOUGEN_DELEGATE_STARTUP_S") + _longest(parts, width) + width * setting("NOUGEN_DELEGATE_MERGE_S")
        tokens = int(width * (shared_tokens + setting("NOUGEN_DELEGATE_RETURN_TOKENS")) + n * part_tokens)
        fits = not solo_tokens or tokens <= solo_tokens * setting("NOUGEN_DELEGATE_MAX_TOKEN_GROWTH")
        if spare is None or raw < spare[1]:
            spare = (width, raw, tokens)
        if fits and (best is None or raw < best[1]):
            best = (width, raw, tokens)
    width, raw, tokens = best or spare
    helpers_s = raw * ratio
    saving = 1 - helpers_s / solo_s if solo_s else 0.0
    growth = tokens / solo_tokens if solo_tokens else 1.0
    if saving < setting("NOUGEN_DELEGATE_MIN_SAVING"):
        choice, why = SOLO, f"splitting would save {saving:.0%} of the time" if saving > 0 else "splitting would be slower"
    elif growth > setting("NOUGEN_DELEGATE_MAX_TOKEN_GROWTH"):
        choice, why = SOLO, f"splitting would use {growth:.1f} times the tokens"
    else:
        choice, why = HELPERS, f"{width} helpers save {saving:.0%} of the time for {growth:.1f} times the tokens"
    why += f" (corrected from {runs} past runs)" if runs else " (a guess: too few past runs)"
    return Plan(pid, choice, why, width, solo_s, helpers_s, solo_tokens, tokens, raw, runs)


def remember(p: Plan) -> None:
    _append(dict(asdict(p), ev="plan", t=time.time()))


def record(plan_id: str, mode: str, actual_s: float, ok: bool) -> bool:
    """Store what really happened. False when that plan is unknown or already recorded."""
    if mode not in (SOLO, HELPERS) or actual_s <= 0:
        raise ValueError("mode is solo or helpers, and seconds must be above zero")
    events = _events()
    made = next((e for e in events if e.get("ev") == "plan" and e.get("id") == plan_id), None)
    if made is None or any(e.get("ev") == "run" and e.get("id") == plan_id for e in events):
        return False
    _append({"ev": "run", "id": plan_id, "mode": mode, "actual_s": actual_s, "ok": ok,
             "raw_helpers_s": made.get("raw_helpers_s"), "t": time.time()})
    return True


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="nougen delegate", description="Solo or helpers for this work?")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan")
    p.add_argument("seconds", nargs="+", type=float, help="rough seconds for each part")
    p.add_argument("--part-tokens", type=int, default=0)
    p.add_argument("--shared-tokens", type=int, default=0, help="background every helper must read again")
    p.add_argument("--dependent", action="store_true", help="a part needs another part's result")
    p.add_argument("--cpu-bound", action="store_true")
    p.add_argument("--json", action="store_true")
    r = sub.add_parser("record")
    r.add_argument("id")
    r.add_argument("mode", choices=(SOLO, HELPERS))
    r.add_argument("seconds", type=float)
    r.add_argument("--failed", action="store_true")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "record":
            if record(a.id, a.mode, a.seconds, not a.failed):
                print("recorded")
                return 0
            print("unknown plan, or already recorded", file=sys.stderr)
            return 2
        got = plan(a.seconds, a.part_tokens, a.shared_tokens, not a.dependent, a.cpu_bound)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    remember(got)
    print(json.dumps(asdict(got)) if a.json else f"{got.choice}: {got.why}\nplan {got.id}")
    return 0
