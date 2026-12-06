"""Cadence: when each part of the dual loop runs, inside the existing RSI lane.

No new daemon. Event hooks are called by whatever already sees the event, and
the timed work runs from ``run_cycle``, which any existing cron, the RSI lane
or a self-work loop can call as often as it likes: it only does what is due.

    every turn        on_turn      lightweight telemetry (Trckr turn row), no model
    every task        on_task      Mirror evaluation, deterministic
    every artifact    on_artifact  Vanity evaluation, deterministic
    every 30 minutes  run_cycle    aggregate reflection: gap + RSI candidates
    daily             run_cycle    self-model recalibration (calibrated snapshot)
    weekly            run_cycle    identity drift analysis

Intervals come from the identity's "cadence" block. Model reasoning is never
called here; ``run_cycle`` takes an optional ``reviewer`` callable and calls it
only when the gap report says the discrepancy justifies it.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from statistics import fmean
from typing import Any, Callable, Mapping

from . import gap as gap_mod
from . import mirror, vanity
from .identity import Identity
from .self_model import SelfModel

TIMED = ("aggregate", "recalibrate", "drift")


def _now(at) -> datetime:
    if at is None:
        return datetime.now(timezone.utc)
    if isinstance(at, str):
        at = datetime.fromisoformat(at.replace("Z", "+00:00"))
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def intervals(identity: Identity) -> dict[str, timedelta]:
    c = identity.cadence
    return {
        "aggregate": timedelta(minutes=float(c.get("aggregate_minutes", 30))),
        "recalibrate": timedelta(hours=float(c.get("recalibrate_hours", 24))),
        "drift": timedelta(days=float(c.get("drift_days", 7))),
    }


def due(model: SelfModel, identity: Identity, at=None) -> list[str]:
    now, out = _now(at), []
    for op, every in intervals(identity).items():
        last = model.last(identity.agent, f"cycle:{op}")
        if last is None or now - last.when >= every:
            out.append(op)
    return out


def on_turn(model: SelfModel, agent: str, turn: Mapping[str, Any], *, at=None):
    keep = ("session_id", "model", "provider", "lane", "input_tokens", "output_tokens", "cache_read_tokens",
            "cache_write_5m_tokens", "cache_write_1h_tokens", "cost_usd", "tools_used", "memory_recalls")
    return model.append(agent, "turn", {k: turn[k] for k in keep if k in turn}, at=at or turn.get("at"))


def on_task(model: SelfModel, task: Mapping[str, Any], *, calibration_ledger: Any = None):
    ev = mirror.evaluate_task(model, task)
    if calibration_ledger is not None:
        mirror.feed_calibration(calibration_ledger, ev)
    return ev


def on_artifact(model: SelfModel, identity: Identity, artifact: Mapping[str, Any]):
    snap = model.snapshot(identity.agent) or {}
    rate = snap.get("verified_rate")
    if rate is None:
        rate = mirror.report(model, identity.agent).verified_rate
    return vanity.evaluate_artifact(model, identity, artifact, verified_rate=rate)


def _presentation(model: SelfModel, agent: str, since=None):
    evals = [e.payload for e in model.events(agent, "vanity_artifact", since=since)]
    defects = Counter(d for e in evals for d in e.get("defects", []) if not d.startswith("unmeasured:"))
    return vanity.presentation_rate(evals), dict(defects), evals


def aggregate(model: SelfModel, identity: Identity, *, at=None, window: timedelta | None = None) -> dict[str, Any]:
    now = _now(at)
    since = now - window if window else None
    mrep = mirror.report(model, identity.agent, since=since)
    prate, defects, _ = _presentation(model, identity.agent, since)
    rep = gap_mod.compute(model, identity, mrep, prate, defects)
    model.append(identity.agent, "gap", rep.as_dict(), at=now)
    cands = gap_mod.candidates(model, rep, mrep, defects, at=now)
    return {"mirror": mrep.as_dict(), "presentation": prate, "gap": rep.as_dict(), "candidates": cands}


def recalibrate(model: SelfModel, identity: Identity, *, at=None, window: timedelta = timedelta(days=30)) -> dict:
    now = _now(at)
    mrep = mirror.report(model, identity.agent, since=now - window)
    prate, _, _ = _presentation(model, identity.agent, now - window)
    snap = {
        "verified_rate": mrep.verified_rate, "perceived": mrep.perceived,
        "self_image_error": mrep.self_image_error, "brier": mrep.brier, "n_tasks": mrep.n_tasks,
        "dims": dict(mrep.dims, **({"presentation": prate} if prate is not None else {})),
        "identity_hash": identity.hash, "window_days": window.days,
    }
    model.append(identity.agent, "self_model", snap, at=now)
    return snap


def drift(model: SelfModel, identity: Identity, *, at=None, window: timedelta | None = None) -> dict:
    """Weekly identity drift: did the standard change, and is the agent sliding away from it?"""
    now = _now(at)
    window = window or intervals(identity)["drift"]
    start, mid = now - window, now - window / 2
    hashes = sorted({e.payload.get("identity_hash") for e in model.events(identity.agent, "gap", since=start)
                     if e.payload.get("identity_hash")})
    first = [e.payload for e in model.events(identity.agent, "vanity_artifact", since=start, until=mid)]
    second = [e.payload for e in model.events(identity.agent, "vanity_artifact", since=mid)]
    p1, p2 = vanity.presentation_rate(first), vanity.presentation_rate(second)
    rep1 = [e["repetition"] for e in first] or [0.0]
    rep2 = [e["repetition"] for e in second] or [0.0]
    m1 = mirror.report(model, identity.agent, since=start, until=mid).verified_rate
    m2 = mirror.report(model, identity.agent, since=mid).verified_rate
    flags = []
    if len(hashes) > 1 or (hashes and hashes[-1] != identity.hash):
        flags.append("identity_changed")
    if p1 is not None and p2 is not None and p2 < p1:
        flags.append("presentation_sliding")
    if fmean(rep2) > fmean(rep1):
        flags.append("repetition_rising")
    if m1 is not None and m2 is not None and m2 < m1:
        flags.append("competence_sliding")
    out = {"identity_hashes": hashes, "current_identity": identity.hash, "presentation": [p1, p2],
           "repetition": [round(fmean(rep1), 6), round(fmean(rep2), 6)], "verified": [m1, m2], "flags": flags}
    model.append(identity.agent, "drift", out, at=now)
    return out


def run_cycle(model: SelfModel, identity: Identity, *, at=None,
              reviewer: Callable[[dict], Any] | None = None, force: list[str] | None = None) -> dict[str, Any]:
    now = _now(at)
    ops = force if force is not None else due(model, identity, now)
    out: dict[str, Any] = {"agent": identity.agent, "at": now.isoformat(), "ran": ops}
    every = intervals(identity)
    for op in TIMED:
        if op not in ops:
            continue
        if op == "aggregate":
            out["aggregate"] = aggregate(model, identity, at=now, window=every["recalibrate"])
            if reviewer is not None and out["aggregate"]["gap"]["needs_model_review"]:
                out["review"] = reviewer(out["aggregate"])
        elif op == "recalibrate":
            out["recalibrate"] = recalibrate(model, identity, at=now)
        elif op == "drift":
            out["drift"] = drift(model, identity, at=now)
        model.append(identity.agent, f"cycle:{op}", {"op": op}, at=now)
    return out
