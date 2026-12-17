"""Vanity Loop: does an agent's output meet the standard of the institution it represents?

Vanity is concerned with expression and perception, measured against the
agent's identity. It is a functional stand-in for professional pride, built
from deterministic checks:

* bands: each presentation dimension is held to a band. A band written in the
  identity wins; otherwise it is derived at run time from the agent's approved
  reference artifacts (median +/- k * MAD), the same method style-lock uses for
  the news desk chairs (30639@db4). Too few references means "unmeasured",
  never a silent pass.
* instruments: verdicts from existing checkers (style-lock PASS/DRIFT,
  voice-recursion) are folded in as-is.
* repetition: word 3-gram overlap with the agent's recent artifacts of the same kind.
* overclaim: an artifact may not present more competence than the Mirror has
  verified. This is the Mirror's authority over Vanity in code form: Vanity can
  never raise a competence number, only flag presentation that runs ahead of it.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from statistics import median
from typing import Any, Iterable, Mapping

from .identity import Identity
from .self_model import SelfModel

PASS_WORDS = {"pass", "ok", "green", "locked", "approved"}


def _ngrams(text: str, n: int = 3) -> set[tuple[str, ...]]:
    words = re.findall(r"[a-z0-9']+", text.lower())
    return {tuple(words[i:i + n]) for i in range(max(0, len(words) - n + 1))}


def jaccard(a: str, b: str) -> float:
    x, y = _ngrams(a), _ngrams(b)
    return len(x & y) / len(x | y) if x and y else 0.0


def derive_band(values: Iterable[float], k: float) -> tuple[float, float] | None:
    vals = sorted(float(v) for v in values)
    if not vals:
        return None
    med = median(vals)
    mad = median(abs(v - med) for v in vals)
    spread = k * max(mad, abs(med) * 0.01, 1e-9)
    return (med - spread, med + spread)


@dataclass(frozen=True)
class DimResult:
    name: str
    value: float | None
    band: tuple[float, float] | None
    source: str  # identity | references | instrument | unmeasured
    passed: bool | None
    weight: float


@dataclass(frozen=True)
class ArtifactEvaluation:
    artifact_id: str
    agent: str
    kind: str
    score: float | None
    dims: list[DimResult]
    repetition: float
    repetitive: bool
    overclaim: float | None
    defects: list[str] = field(default_factory=list)
    identity_hash: str = ""

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["dims"] = [asdict(x) for x in self.dims]
        return d


def _references(model: SelfModel, agent: str, kind: str) -> list[Mapping[str, Any]]:
    return [
        e.payload for e in model.events(agent, "artifact")
        if e.payload.get("kind") == kind and e.payload.get("approved")
    ]


def evaluate_artifact(
    model: SelfModel,
    identity: Identity,
    artifact: Mapping[str, Any],
    *,
    verified_rate: float | None = None,
    record: bool = True,
) -> ArtifactEvaluation:
    """``artifact`` fields: artifact_id, agent, kind, measurements{dim: number},
    instruments{name: "PASS"|"DRIFT"|...}, text, claims{competence: 0..1}, approved (bool:
    an operator-approved reference take). ``verified_rate`` is the Mirror's M_t for the agent.
    """
    agent, kind = str(artifact["agent"]), str(artifact.get("kind") or "artifact")
    aid = str(artifact.get("artifact_id") or artifact.get("id"))
    pres = identity.presentation
    k = float(pres.get("band_k_mad", 3.0))
    min_refs = int(pres.get("min_references", 3))
    refs = _references(model, agent, kind)
    measurements = artifact.get("measurements") or {}

    # Dimensions are the union of what the identity declares and what the artifact measured.
    declared = dict(pres.get("dimensions", {}))
    names = sorted(set(declared) | set(measurements))
    dims: list[DimResult] = []
    for name in names:
        spec = declared.get(name, {}) or {}
        weight = float(spec.get("weight", 1.0))
        value = measurements.get(name)
        band, source = None, "unmeasured"
        if "band" in spec:
            band, source = (float(spec["band"][0]), float(spec["band"][1])), "identity"
        else:
            ref_vals = [r["measurements"][name] for r in refs if name in (r.get("measurements") or {})]
            if len(ref_vals) >= min_refs:
                band, source = derive_band(ref_vals, k), "references"
        passed = None if (band is None or value is None) else band[0] <= float(value) <= band[1]
        dims.append(DimResult(name, None if value is None else float(value), band, source if band else "unmeasured", passed, weight))
    for name, verdict in sorted((artifact.get("instruments") or {}).items()):
        dims.append(DimResult(f"instrument:{name}", None, None, "instrument",
                              str(verdict).strip().lower() in PASS_WORDS, 1.0))

    scored = [d for d in dims if d.passed is not None]
    total_w = sum(d.weight for d in scored)
    score = sum(d.weight for d in scored if d.passed) / total_w if total_w else None

    window = int(pres.get("repetition_window", 10))
    text = str(artifact.get("text") or "")
    recent = [e.payload for e in model.events(agent, "artifact") if e.payload.get("kind") == kind][-window:]
    repetition = max((jaccard(text, str(r.get("text") or "")) for r in recent), default=0.0) if text else 0.0
    repetitive = repetition > float(pres.get("repetition_max", 0.6))

    claimed = (artifact.get("claims") or {}).get("competence")
    overclaim = None
    if claimed is not None and verified_rate is not None:
        overclaim = float(claimed) - float(verified_rate)

    defects = sorted(
        [f"drift:{d.name}" for d in dims if d.passed is False]
        + (["repetitive"] if repetitive else [])
        + (["overclaim"] if overclaim is not None and overclaim > identity.tolerance("overclaim") else [])
        + ([f"unmeasured:{d.name}" for d in dims if d.source == "unmeasured"])
    )
    ev = ArtifactEvaluation(
        artifact_id=aid, agent=agent, kind=kind, score=None if score is None else round(score, 6),
        dims=dims, repetition=round(repetition, 6), repetitive=repetitive,
        overclaim=None if overclaim is None else round(overclaim, 6), defects=defects,
        identity_hash=identity.hash,
    )
    if record:
        # The artifact itself is recorded too, so it can become a reference or a repetition baseline.
        model.append(agent, "artifact", {
            "artifact_id": aid, "kind": kind, "measurements": measurements, "text": text,
            "approved": bool(artifact.get("approved")),
        }, at=artifact.get("at"))
        model.append(agent, "vanity_artifact", ev.as_dict(), at=artifact.get("at"))
    return ev


def presentation_rate(evals: Iterable[Mapping[str, Any]]) -> float | None:
    """M_t for presentation: the share of artifacts with no defect other than unmeasured dims,
    and no overclaim. An artifact whose dims are all unmeasured does not count either way."""
    hits = n = 0
    for e in evals:
        real = [d for d in e.get("defects", []) if not d.startswith("unmeasured:")]
        if e.get("score") is None and not real:
            continue
        n += 1
        hits += 0 if real else 1
    return hits / n if n else None
