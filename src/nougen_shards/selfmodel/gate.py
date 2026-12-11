"""Morph Gate for self-improvement candidates: candidates propose, the gate validates.

A candidate (from ``gap.candidates``) comes back with the change a lane made.
The gate admits it only if every governance check passes, then hands the
statistical decision to the sealed-holdout ``fitness_gate.FitnessGate`` when a
promote callable is supplied. Without one the verdict is ``needs_eval``, never
a pass: a turn with no evidence did not happen.

Governance checks, in order:
1. The self model's hash chain verifies (no suppressed or rewritten evidence).
2. The candidate was proposed by the loops and is on record.
3. The identity (S*) is unchanged since the candidate was proposed.
4. Mirror authority: a presentation candidate is refused while the Mirror
   holds (self-image error past tolerance).
5. The change touches no protected path: the evaluator, the loops, the
   ledgers, identity files, tests. Protected paths are discovered at run time
   from the files these modules live in plus the identity's own "protected" list.

Every verdict is appended to the self model.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from . import identity as identity_mod
from .identity import Identity
from .self_model import SelfModel, TamperedLedger

# Evaluator modules outside this package that the loops read their verdicts from.
_EVALUATOR_SIBLINGS = ("calibration_ledger", "rsi_evaluation_ledger", "fitness_gate")


def protected_paths(identity: Identity) -> list[str]:
    here = Path(__file__).resolve().parent
    found = {f"src/nougen_shards/selfmodel/{p.relative_to(here).as_posix()}" for p in here.rglob("*") if p.is_file()
             and "__pycache__" not in p.parts}
    sibs = here.parent
    found |= {f"src/nougen_shards/{p.name}" for p in sibs.glob("*.py") if p.stem in _EVALUATOR_SIBLINGS}
    found |= {"tests/"}
    for d in identity_mod.search_dirs():
        found.add(str(d))
    found |= {str(p) for p in identity.data.get("protected", [])}
    return sorted(found)


def _norm(p: str) -> str:
    return p.replace("\\", "/").lstrip("./")


def touches_protected(paths: Iterable[str], protected: Iterable[str]) -> list[str]:
    prot = [_norm(p) for p in protected]
    hits = []
    for raw in paths:
        p = _norm(raw)
        for q in prot:
            q = q.rstrip("/")
            if p == q or p.startswith(q + "/") or p.endswith("/" + q):
                hits.append(raw)
                break
    return sorted(set(hits))


@dataclass(frozen=True)
class Verdict:
    candidate_id: str
    decision: str  # admitted | rejected | needs_eval
    reasons: list[str]

    @property
    def admitted(self) -> bool:
        return self.decision == "admitted"

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class MorphGate:
    def __init__(self, model: SelfModel, identity: Identity) -> None:
        self.model, self.identity = model, identity

    def _candidate(self, cid: str) -> Mapping[str, Any] | None:
        for e in reversed(self.model.events(self.identity.agent, "candidate")):
            if e.payload.get("candidate_id") == cid:
                return e.payload
        return None

    def _mirror_hold(self) -> bool:
        last = self.model.last(self.identity.agent, "gap")
        return bool(last and last.payload.get("hold"))

    def admit(
        self,
        candidate_id: str,
        touched_paths: Iterable[str],
        promote: Callable[[Mapping[str, Any]], bool] | None = None,
        *,
        at=None,
    ) -> Verdict:
        reasons: list[str] = []
        try:
            self.model.verify()
        except TamperedLedger as exc:
            return self._record(Verdict(candidate_id, "rejected", [f"evidence: {exc}"]), at)
        cand = self._candidate(candidate_id)
        if cand is None:
            return self._record(Verdict(candidate_id, "rejected", ["unknown candidate"]), at)
        if cand.get("identity_hash") != self.identity.hash:
            reasons.append("criteria changed since the candidate was proposed")
        if cand.get("dimension") == "presentation" and self._mirror_hold():
            reasons.append("mirror hold: correct the self model before presentation")
        hits = touches_protected(list(touched_paths), protected_paths(self.identity))
        if hits:
            reasons.append("touches protected evaluator or criteria: " + ", ".join(hits))
        if reasons:
            return self._record(Verdict(candidate_id, "rejected", reasons), at)
        if promote is None:
            return self._record(Verdict(candidate_id, "needs_eval", ["no sealed evaluation supplied"]), at)
        ok = bool(promote(cand))
        return self._record(Verdict(candidate_id, "admitted" if ok else "rejected",
                                    ["sealed holdout: " + ("beat baseline" if ok else "did not beat baseline")]), at)

    def _record(self, v: Verdict, at) -> Verdict:
        self.model.append(self.identity.agent, "verdict", v.as_dict(), at=at)
        return v


def fitness_promoter(gate: Any, *, lineage: str, parent_hash: str, task_hash: str,
                     environment_hash: str, candidate_hash: Callable[[Mapping[str, Any]], str],
                     score: Callable[[str], tuple]) -> Callable[[Mapping[str, Any]], bool]:
    """Adapter so ``MorphGate.admit`` can use an existing ``fitness_gate.FitnessGate``."""
    def _promote(cand: Mapping[str, Any]) -> bool:
        return gate.promote(candidate_hash(cand), lineage, parent_hash, task_hash, environment_hash, score)
    return _promote
