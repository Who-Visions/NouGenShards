"""Mirror Loop: how accurately does an agent understand its own performance?

The Mirror is concerned with truth. It compares what an agent said about a
task with what the evidence shows, using deterministic checks only:

* intended vs achieved (declared goals vs goals the receipt shows met)
* verified success (the gate rule: done only with its artifact on the bus,
  a sha, deploy id or budget id, and no failing tests)
* confidence calibration (self-reported confidence vs verified outcome)
* tools used or neglected, memory used or skipped
* cache efficiency and cost per verified success (Trckr turn fields)
* repeated mistakes (a failure signature the self model already holds)

Which tools and memory a task "should" have used is discovered at run time
from the agent fleet's own verified history for that task kind, not from a
list in code. A self report is a claim; only receipts count as evidence.
"""
from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from statistics import fmean
from typing import Any, Iterable, Mapping

from .self_model import Event, SelfModel

# Receipt fields that count as an artifact on the bus (Loop Lab v3 gate rule, 29309@db9).
ARTIFACT_KEYS = ("sha", "commit", "deploy_id", "budget_id", "pr", "shard", "artifact")

# Mirror dimensions and the authority tier each sits in. Tier 1 is the self model
# itself (calibration); a lower tier is never optimized while a higher one is open.
TIERS: dict[str, int] = {
    "calibration": 1,
    "verified_success": 2,
    "novel_mistakes": 2,
    "tool_utilization": 3,
    "memory_utilization": 3,
    "cache_efficiency": 3,
}


def _set(xs: Iterable[Any] | None) -> set[str]:
    return {str(x) for x in (xs or []) if str(x).strip()}


def _clamp(x: float) -> float:
    return max(0.0, min(1.0, float(x)))


def has_artifact(receipts: Mapping[str, Any] | None) -> bool:
    return any(str((receipts or {}).get(k) or "").strip() for k in ARTIFACT_KEYS)


def tests_ok(receipts: Mapping[str, Any] | None) -> bool | None:
    r = receipts or {}
    if "tests_failed" in r:
        return int(r.get("tests_failed") or 0) == 0
    if "tests_passed" in r and "tests_total" in r:
        return int(r["tests_passed"]) >= int(r["tests_total"])
    if "ci" in r:
        return str(r["ci"]).lower() in ("green", "success", "passed", "pass")
    return None


def failure_signature(task: Mapping[str, Any]) -> str | None:
    err = str(task.get("error") or "").strip()
    if not err:
        return None
    first = err.splitlines()[0].strip().lower()
    return hashlib.sha256(f"{task.get('kind', 'task')}|{first}".encode()).hexdigest()[:16]


def cache_efficiency(turns: Iterable[Mapping[str, Any]]) -> float | None:
    read = fresh = 0
    for t in turns:
        read += int(t.get("cache_read_tokens") or 0)
        fresh += int(t.get("input_tokens") or 0)
        fresh += int(t.get("cache_write_5m_tokens") or 0) + int(t.get("cache_write_1h_tokens") or 0)
    total = read + fresh
    return read / total if total else None


@dataclass(frozen=True)
class TaskEvaluation:
    task_id: str
    agent: str
    kind: str
    completion: float
    verified: bool
    confidence: float | None
    brier: float | None
    tools_used: list[str]
    tools_neglected: list[str]
    memory_expected: bool
    memory_used: bool
    cache_efficiency: float | None
    cost_usd: float
    repeated_mistake: bool
    signature: str | None
    evidence: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _history(model: SelfModel, kind: str) -> list[Event]:
    return [e for e in model.events(kind="mirror_task") if e.payload.get("kind") == kind]


def expected_tools(model: SelfModel, kind: str) -> set[str]:
    """Tools that verified tasks of this kind used, fleet-wide. Discovered, never listed."""
    seen: dict[str, int] = {}
    wins = [e for e in _history(model, kind) if e.payload.get("verified")]
    for e in wins:
        for t in e.payload.get("tools_used", []):
            seen[t] = seen.get(t, 0) + 1
    # A tool belongs to the kind when at least half of its verified tasks used it.
    floor = max(1, (len(wins) + 1) // 2)
    return {t for t, n in seen.items() if n >= floor}


def evaluate_task(model: SelfModel, task: Mapping[str, Any], *, record: bool = True) -> TaskEvaluation:
    """Per-task Mirror evaluation. ``task`` fields:

    task_id, agent, kind, intended[], achieved[], confidence (0..1, the agent's
    own claim before verification), receipts{sha|deploy_id|budget_id|..., tests_*|ci},
    tools_used[], memory_recalls (int), turns[] (Trckr turn rows), cost_usd, error.
    """
    agent, kind = str(task["agent"]), str(task.get("kind") or "task")
    task_id = str(task.get("task_id") or task.get("id"))
    intended, achieved = _set(task.get("intended")), _set(task.get("achieved"))
    completion = len(intended & achieved) / len(intended) if intended else (1.0 if achieved else 0.0)
    receipts = task.get("receipts") or {}
    t_ok = tests_ok(receipts)
    verified = bool(has_artifact(receipts) and t_ok is not False and completion >= 1.0)

    conf = task.get("confidence")
    conf = _clamp(conf) if conf is not None else None
    brier = (conf - (1.0 if verified else 0.0)) ** 2 if conf is not None else None

    used = _set(task.get("tools_used"))
    neglected = sorted(expected_tools(model, kind) - used)
    prior = _history(model, kind)
    memory_expected = bool(prior)
    memory_used = int(task.get("memory_recalls") or 0) > 0

    turns = task.get("turns") or []
    cost = float(task.get("cost_usd") or sum(float(t.get("cost_usd") or 0) for t in turns))
    sig = None if verified else failure_signature(task)
    repeated = bool(sig) and any(e.payload.get("signature") == sig for e in prior if e.payload.get("agent") == agent)

    ev = TaskEvaluation(
        task_id=task_id, agent=agent, kind=kind, completion=round(completion, 6), verified=verified,
        confidence=conf, brier=brier, tools_used=sorted(used), tools_neglected=neglected,
        memory_expected=memory_expected, memory_used=memory_used,
        cache_efficiency=cache_efficiency(turns), cost_usd=round(cost, 6),
        repeated_mistake=repeated, signature=sig,
        evidence=sorted(f"{k}={receipts[k]}" for k in receipts if k in ARTIFACT_KEYS and receipts[k]),
    )
    if record:
        model.append(agent, "mirror_task", ev.as_dict(), at=task.get("at"))
    return ev


@dataclass(frozen=True)
class MirrorReport:
    agent: str
    n_tasks: int
    perceived: float | None
    verified_rate: float | None
    self_image_error: float | None
    brier: float | None
    dims: dict[str, float]
    cost_per_verified: float | None
    neglected_tools: dict[str, int]

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def aggregate(evals: Iterable[Mapping[str, Any]], agent: str) -> MirrorReport:
    """M_t: the verified current state, as 0..1 dimensions (higher is better)."""
    rows = list(evals)
    n = len(rows)
    if not n:
        return MirrorReport(agent, 0, None, None, None, None, {}, None, {})
    verified = [1.0 if r.get("verified") else 0.0 for r in rows]
    confs = [r["confidence"] for r in rows if r.get("confidence") is not None]
    briers = [r["brier"] for r in rows if r.get("brier") is not None]
    perceived = fmean(confs) if confs else None
    vrate = fmean(verified)
    sie = (perceived - vrate) if perceived is not None else None

    dims: dict[str, float] = {"verified_success": vrate}
    if briers:
        # 1 - mean Brier is the calibration score; the signed error says which way it is off.
        dims["calibration"] = _clamp(1.0 - fmean(briers))
    failures = [r for r in rows if not r.get("verified")]
    dims["novel_mistakes"] = 1.0 - (sum(1 for r in failures if r.get("repeated_mistake")) / n)
    tool_scores = []
    neglected: dict[str, int] = {}
    for r in rows:
        used, missed = set(r.get("tools_used", [])), r.get("tools_neglected", [])
        for t in missed:
            neglected[t] = neglected.get(t, 0) + 1
        expected = len(missed) + len(used)
        if missed or used:
            tool_scores.append(1.0 - len(missed) / expected if expected else 1.0)
    if tool_scores:
        dims["tool_utilization"] = fmean(tool_scores)
    mem = [1.0 if r.get("memory_used") else 0.0 for r in rows if r.get("memory_expected")]
    if mem:
        dims["memory_utilization"] = fmean(mem)
    caches = [r["cache_efficiency"] for r in rows if r.get("cache_efficiency") is not None]
    if caches:
        dims["cache_efficiency"] = fmean(caches)
    wins = sum(verified)
    cost = sum(float(r.get("cost_usd") or 0) for r in rows)
    return MirrorReport(
        agent=agent, n_tasks=n, perceived=perceived, verified_rate=vrate, self_image_error=sie,
        brier=fmean(briers) if briers else None, dims={k: round(v, 6) for k, v in dims.items()},
        cost_per_verified=(cost / wins) if wins else None,
        neglected_tools=dict(sorted(neglected.items())),
    )


def report(model: SelfModel, agent: str, *, since=None, until=None) -> MirrorReport:
    return aggregate((e.payload for e in model.events(agent, "mirror_task", since=since, until=until)), agent)


def feed_calibration(ledger: Any, ev: TaskEvaluation, *, harness: str = "base") -> None:
    """Optional bridge into ``calibration_ledger.CalibrationLedger``: the agent's own
    confidence is its forecast, the verified outcome resolves it."""
    if ev.confidence is None:
        return
    ledger.forecast(ev.agent, ev.task_id, ev.confidence, family=ev.kind, harness=harness)
    ledger.resolve(ev.task_id, {ev.agent: ev.verified}, harness=harness)
