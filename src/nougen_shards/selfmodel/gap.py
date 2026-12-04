"""Coupling: D_t = S* - M_t, ranked under the Mirror's authority, turned into RSI candidates.

S* comes from the identity (hierarchical: agent > role > fleet). A dimension
the identity leaves without a standard gets a heuristic one from the agent's
own record: the best value it has verified in a past window, so the target is
never below what it has already shown it can do.

Ranking is deterministic:
1. If the self-image error (perceived minus verified) is past tolerance, the
   self model is wrong and nothing else is worked until it is corrected:
   calibration is the only open target and presentation is held.
2. Otherwise targets are ordered by authority tier (self model, then
   competence, then efficiency, then presentation), then by weighted gap,
   then by name.

Candidates follow the RSI lane's gate-don't-write contract (rsi.py): each is
a one-line hypothesis with its evidence, written to the self model and a
report for a lane to implement. Nothing here edits code.
"""
from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass
from typing import Any, Mapping

from . import mirror
from .identity import Identity
from .self_model import SelfModel

PRESENTATION = "presentation"
PRESENTATION_TIER = 4

HYPOTHESES = {
    "calibration": "Recalibrate the self report: confidence runs {dir} verified results by {pp} pp; "
                   "lower stated confidence on {kind_hint} until Brier improves.",
    "verified_success": "Raise verified success: {pp} pp short of standard; land receipts (sha, deploy id, "
                        "budget id) and green tests before reporting done.",
    "novel_mistakes": "Stop repeating recorded failures: recall the failure shard before retrying a known signature.",
    "tool_utilization": "Use the tools verified runs of the same kind use; most neglected: {tools}.",
    "memory_utilization": "Recall shards before acting on task kinds that have history.",
    "cache_efficiency": "Raise cache reads: {pp} pp short of standard; batch lookups and reuse warm context.",
    PRESENTATION: "Raise presentation to standard: {pp} pp short; top defects: {defects}.",
}


@dataclass(frozen=True)
class GapItem:
    dim: str
    tier: int
    standard: float
    current: float
    gap: float
    weighted: float
    standard_source: str


@dataclass(frozen=True)
class GapReport:
    agent: str
    identity_hash: str
    hold: str | None
    self_image_error: float | None
    items: list[GapItem]
    needs_model_review: bool

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["items"] = [asdict(i) for i in self.items]
        return d


def heuristic_standard(model: SelfModel, agent: str, dim: str) -> float | None:
    best = None
    for e in model.events(agent, "self_model"):
        v = (e.payload.get("dims") or {}).get(dim)
        if v is not None:
            best = v if best is None else max(best, v)
    return best


def compute(
    model: SelfModel,
    identity: Identity,
    mreport: mirror.MirrorReport,
    presentation_current: float | None = None,
    presentation_defects: Mapping[str, int] | None = None,
) -> GapReport:
    agent = identity.agent
    sie = mreport.self_image_error
    hold = None
    if sie is not None and abs(sie) > identity.tolerance("self_image_error"):
        hold = "overconfident" if sie > 0 else "underconfident"

    currents = dict(mreport.dims)
    if presentation_current is not None:
        currents[PRESENTATION] = presentation_current
    items: list[GapItem] = []
    for dim, current in currents.items():
        std, src = identity.standard(dim), "identity"
        if std is None:
            std, src = heuristic_standard(model, agent, dim), "history"
        if std is None:
            continue
        g = std - current
        if g <= 1e-9:
            continue
        tier = mirror.TIERS.get(dim, PRESENTATION_TIER if dim == PRESENTATION else 3)
        items.append(GapItem(dim, tier, round(std, 6), round(current, 6), round(g, 6),
                             round(g * identity.weight(dim), 6), src))

    if hold:
        # Correct the self model with verified evidence before optimizing anything else.
        items = [i for i in items if i.dim == "calibration"] or [
            GapItem("calibration", 1, 1.0, round(1.0 - abs(sie), 6), round(abs(sie), 6), round(abs(sie), 6), "self_image_error")
        ]
    items.sort(key=lambda i: (i.tier, -i.weighted, i.dim))
    review_at = identity.tolerance("model_review_gap")
    needs_review = bool(review_at) and (
        (sie is not None and abs(sie) >= review_at) or any(i.gap >= review_at for i in items)
    )
    return GapReport(agent, identity.hash, hold, sie, items, needs_review)


def candidates(model: SelfModel, report: GapReport, mreport: mirror.MirrorReport,
               presentation_defects: Mapping[str, int] | None = None, *, limit: int = 3,
               record: bool = True, at=None) -> list[dict[str, Any]]:
    out = []
    for item in report.items[:limit]:
        pp = round(item.gap * 100, 1)
        hint = {
            "dir": "above" if (report.self_image_error or 0) > 0 else "below",
            "pp": pp,
            "kind_hint": "the task kinds with the widest gap",
            "tools": ", ".join(list(mreport.neglected_tools)[:3]) or "none recorded",
            "defects": ", ".join(k for k, _ in sorted((presentation_defects or {}).items(),
                                                       key=lambda kv: (-kv[1], kv[0]))[:3]) or "none recorded",
        }
        text = HYPOTHESES.get(item.dim, "Close the {pp} pp gap on " + item.dim + ".").format(**hint)
        cid = hashlib.sha256(f"{report.agent}|{item.dim}|{report.identity_hash}|{text}".encode()).hexdigest()[:16]
        cand = {
            "candidate_id": cid, "agent": report.agent, "dimension": item.dim, "tier": item.tier,
            "gap_pp": pp, "hypothesis": text, "identity_hash": report.identity_hash,
            "evidence_head": model.head(), "status": "proposed", "source": "selfmodel",
        }
        if record:
            model.append(report.agent, "candidate", cand, at=at)
        out.append(cand)
    return out
