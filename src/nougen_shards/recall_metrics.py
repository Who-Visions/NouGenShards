"""Recall hit rate: NouGen's one number.

A recall *hits* when at least one shard it returned is later marked worked
(``nougen mark <id> --db <n> --worked``) within ``HIT_WINDOW_S``. Everything is an
append-only JSONL event log, best-effort: a metrics failure never breaks a
recall or a mark.

Events (one JSON object per line in ``$NOUGEN_METRICS_DIR/recall.jsonl``,
default ``~/.nougen/metrics``):
  {"t": epoch, "ev": "recall", "tier": str, "partial": bool, "ms": int,
   "shards": [[id, db], ...]}
  {"t": epoch, "ev": "mark", "id": int, "db": int, "worked": bool}

The query text is never stored, only its length, so the log carries no prompt
content.
"""
from __future__ import annotations

import json
import os
import time
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Any, Dict, Iterable, List, Optional

HIT_WINDOW_S = 24 * 3600


def _path() -> str:
    base = os.environ.get("NOUGEN_METRICS_DIR") or os.path.join(os.path.expanduser("~"), ".nougen", "metrics")
    return os.path.join(base, "recall.jsonl")


def _append(event: Dict[str, Any]) -> None:
    try:
        p = _path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, separators=(",", ":")) + "\n")
    except Exception:  # metrics are best-effort, never break the caller
        pass


def _shard_key(s: Dict[str, Any]) -> Optional[List[int]]:
    sid = s.get("id", s.get("shard_id"))
    db = s.get("db", s.get("db_index"))
    try:
        return [int(sid), int(db)]
    except (TypeError, ValueError):
        return None


def record_recall(result: Dict[str, Any], *, now: Optional[float] = None) -> None:
    """Log one recall from a ``recall_hook`` result dict."""
    if not isinstance(result, dict) or result.get("reason") == "message too short":
        return
    if not (result.get("query") or "").strip():  # empty prompts are not recalls
        return
    keys = [k for k in (_shard_key(s) for s in result.get("shards") or [] if isinstance(s, dict)) if k]
    _append({"t": round(now if now is not None else time.time(), 3), "ev": "recall",
             "tier": result.get("tier"), "partial": bool(result.get("partial")),
             "ms": int(result.get("elapsed_ms") or 0), "qlen": len(result.get("query") or ""),
             "shards": keys})


def record_mark(shard_id: int, db_index: Optional[int], worked: bool, *, now: Optional[float] = None) -> None:
    """Log one outcome mark."""
    try:
        _append({"t": round(now if now is not None else time.time(), 3), "ev": "mark",
                 "id": int(shard_id), "db": None if db_index is None else int(db_index),
                 "worked": bool(worked)})
    except (TypeError, ValueError):
        pass


def _events(path: Optional[str] = None) -> Iterable[Dict[str, Any]]:
    try:
        with open(path or _path(), encoding="utf-8") as fh:
            for line in fh:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue
    except FileNotFoundError:
        return


def report(days: int = 7, *, now: Optional[float] = None, path: Optional[str] = None,
           tz: str = "America/New_York") -> Dict[str, Any]:
    """Per-day recall hit rate for the last ``days`` days (day boundaries in ``tz``, Eastern by default,
    daylight saving applied).

    hit_rate  = recalls with a returned shard marked worked within 24 h / recalls
    found_rate = recalls that returned >= 1 shard / recalls (a cheaper leading signal)
    """
    now = now if now is not None else time.time()
    zone = ZoneInfo(tz)
    evs = list(_events(path))
    worked = defaultdict(list)  # (id, db) -> [t, ...]
    for e in evs:
        if e.get("ev") == "mark" and e.get("worked"):
            worked[(e.get("id"), e.get("db"))].append(e.get("t", 0))
    start = now - days * 86400
    per_day: Dict[str, Dict[str, int]] = defaultdict(lambda: {"recalls": 0, "found": 0, "hits": 0, "degraded": 0})
    for e in evs:
        t = e.get("t", 0)
        if e.get("ev") != "recall" or t < start:
            continue
        day = datetime.fromtimestamp(t, zone).strftime("%Y-%m-%d")
        d = per_day[day]
        d["recalls"] += 1
        shards = [tuple(k) for k in e.get("shards") or []]
        if shards:
            d["found"] += 1
        if e.get("partial") or e.get("tier") in (None, "none", "keyword"):
            d["degraded"] += 1
        if any(t <= m <= t + HIT_WINDOW_S for k in shards for m in worked.get(k, [])):
            d["hits"] += 1
    out = []
    tot = {"recalls": 0, "found": 0, "hits": 0, "degraded": 0}
    for day in sorted(per_day):
        d = per_day[day]
        for k in tot:
            tot[k] += d[k]
        out.append({"day": day, **d, "hit_rate": _rate(d["hits"], d["recalls"]),
                    "found_rate": _rate(d["found"], d["recalls"])})
    return {"days": out, "total": {**tot, "hit_rate": _rate(tot["hits"], tot["recalls"]),
                                   "found_rate": _rate(tot["found"], tot["recalls"])},
            "window_days": days, "hit_window_h": HIT_WINDOW_S // 3600}


def _rate(n: int, d: int) -> Optional[float]:
    return round(n / d, 4) if d else None


def format_report(r: Dict[str, Any]) -> str:
    lines = [f"Recall hit rate, last {r['window_days']} days (hit = a returned shard marked worked within "
             f"{r['hit_window_h']} h)"]
    for d in r["days"]:
        hr = "n/a" if d["hit_rate"] is None else f"{d['hit_rate'] * 100:.1f}%"
        fr = "n/a" if d["found_rate"] is None else f"{d['found_rate'] * 100:.1f}%"
        lines.append(f"  {d['day']}  recalls {d['recalls']:>5}  found {fr:>6}  hit {hr:>6}  degraded {d['degraded']}")
    t = r["total"]
    hr = "n/a" if t["hit_rate"] is None else f"{t['hit_rate'] * 100:.1f}%"
    lines.append(f"  TOTAL       recalls {t['recalls']:>5}  hit {hr}  ({t['hits']} hits, {t['degraded']} degraded)")
    return "\n".join(lines)
