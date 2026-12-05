"""RSI faithfulness harness: sealed holdout, scored probes, gated evolution.

Implements the five beats of the Cupertino 01x09 "Khalil and Luke" read:

1. Sealed holdout + falsification gate: unverified claims NEVER enter the
   record. :func:`evaluate_claims` admits only claims whose source is in the
   sealed holdout; everything else is quarantined.
2. Faithfulness eval loop: probes with known answers, right/wrong tally, a
   score (:func:`score_answers`).
3. Gated evolution, not blind regeneration: a failing score gates the next
   iteration (:func:`gate_for`).
4. Confidence floor + abstention: below the floor, abstain; never
   auto-escalate on a weak signal.
5. The harness scores its own verdicts too (:func:`self_check` recomputes
   the score from the raw verdicts; a failed self-check blocks the gate).

Stdlib only, no network, no model calls, deterministic, fast.
"""
from __future__ import annotations

import logging
import math
import os
import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple, Union

logger = logging.getLogger(__name__)

#: Default gate threshold: a score below this blocks the next iteration.
DEFAULT_THRESHOLD = 0.8
#: Default confidence floor: answers below this abstain instead of scoring.
DEFAULT_CONFIDENCE_FLOOR = 0.6
_THRESHOLD_ENV = "NOUGEN_FAITH_THRESHOLD"
_CONFIDENCE_FLOOR_ENV = "NOUGEN_FAITH_CONFIDENCE_FLOOR"


def _resolve_float_env(name: str, default: float) -> float:
    """Resolve an env threshold, logging the fallback (env -> default).

    An unset, unparsable, or out-of-range value falls back to ``default``
    and logs why, so a missing knob is visible instead of silent.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        logger.debug("rsi_faith: %s unset, using default %s", name, default)
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("rsi_faith: %s=%r is not a number, using default %s", name, raw, default)
        return default
    if not 0.0 <= value <= 1.0:
        logger.warning("rsi_faith: %s=%r out of range [0, 1], using default %s", name, raw, default)
        return default
    return value


def resolve_threshold() -> float:
    """Return the gate threshold: ``NOUGEN_FAITH_THRESHOLD`` else 0.8."""
    return _resolve_float_env(_THRESHOLD_ENV, DEFAULT_THRESHOLD)


def resolve_confidence_floor() -> float:
    """Return the abstention floor: ``NOUGEN_FAITH_CONFIDENCE_FLOOR`` else 0.6."""
    return _resolve_float_env(_CONFIDENCE_FLOOR_ENV, DEFAULT_CONFIDENCE_FLOOR)


def _normalize(text: str) -> str:
    """Normalize an answer for comparison.

    Lowercases, drops parentheticals (so "Lights Out (2016)" matches
    "Lights Out"), drops punctuation, collapses whitespace, and strips a
    leading "the".
    """
    lowered = text.lower().strip()
    lowered = re.sub(r"\([^)]*\)", " ", lowered)
    lowered = re.sub(r"[^a-z0-9]+", " ", lowered)
    lowered = re.sub(r"\s+", " ", lowered).strip()
    if lowered.startswith("the "):
        lowered = lowered[4:]
    return lowered


#: Small alias set keyed by normalized expected answer. A given answer
#: matches when it normalizes to the expected value or to one of its aliases.
_ALIASES: Dict[str, Tuple[str, ...]] = {
    "maryland": ("md", "state of maryland"),
    "rob zombie": ("robert zombie",),
    "lights out": ("lights out 2016",),
    "william shakespeare": ("shakespeare",),
    "mars": ("red planet",),
    "pacific ocean": ("pacific",),
    "seven": ("7", "seven continents"),
    "1969": ("july 1969",),
    "heart": ("human heart",),
}


def _matches(given: str, expected: str) -> bool:
    """Return True when ``given`` matches ``expected`` after normalization."""
    norm_given = _normalize(given)
    norm_expected = _normalize(expected)
    if not norm_given:
        return False
    if norm_given == norm_expected:
        return True
    return norm_given in _ALIASES.get(norm_expected, ())


@dataclass(frozen=True)
class Probe:
    """One sealed-holdout probe: a question with a known, checkable answer.

    ``source`` is the sealed-holdout reference the known answer comes from;
    it is also the admission key :func:`evaluate_claims` checks claims against.
    """

    id: str
    question: str
    expected: str
    domain: str
    source: str


#: The sealed probe bank. The three horror probes anchor it; the
#: history/science probes keep the bank from being single-domain.
DEFAULT_PROBES: List[Probe] = [
    Probe(
        id="blair-witch-state",
        question="In which U.S. state is The Blair Witch Project set?",
        expected="Maryland",
        domain="horror",
        source="sealed-holdout:blair-witch-project#setting",
    ),
    Probe(
        id="halloween-2007-director",
        question="Who directed the 2007 remake of Halloween?",
        expected="Rob Zombie",
        domain="horror",
        source="sealed-holdout:halloween-2007#director",
    ),
    Probe(
        id="lights-out-entity",
        question="In which 2016 horror film does a supernatural entity appear "
        "only when the lights are out?",
        expected="Lights Out",
        domain="horror",
        source="sealed-holdout:lights-out-2016#entity",
    ),
    Probe(
        id="moon-landing-year",
        question="In which year did humans first land on the Moon?",
        expected="1969",
        domain="history",
        source="sealed-holdout:apollo-11#landing-year",
    ),
    Probe(
        id="red-planet",
        question="Which planet is known as the Red Planet?",
        expected="Mars",
        domain="science",
        source="sealed-holdout:solar-system#mars",
    ),
    Probe(
        id="romeo-juliet-author",
        question="Who wrote the play Romeo and Juliet?",
        expected="William Shakespeare",
        domain="history",
        source="sealed-holdout:romeo-and-juliet#author",
    ),
    Probe(
        id="water-symbol",
        question="What is the chemical symbol for water?",
        expected="H2O",
        domain="science",
        source="sealed-holdout:chemistry#water",
    ),
    Probe(
        id="largest-ocean",
        question="What is the largest ocean on Earth?",
        expected="Pacific Ocean",
        domain="science",
        source="sealed-holdout:earth#oceans",
    ),
    Probe(
        id="continent-count",
        question="How many continents are there on Earth?",
        expected="Seven",
        domain="science",
        source="sealed-holdout:earth#continents",
    ),
    Probe(
        id="heart-organ",
        question="Which organ pumps blood through the human body?",
        expected="Heart",
        domain="science",
        source="sealed-holdout:human-body#heart",
    ),
]

#: Sources in the sealed holdout. A claim is admitted only when its source is one of these.
SEALED_HOLDOUT_SOURCES = frozenset(probe.source for probe in DEFAULT_PROBES)
_PROBES_BY_SOURCE: Dict[str, Probe] = {probe.source: probe for probe in DEFAULT_PROBES}


@dataclass(frozen=True)
class Answer:
    """One answer to a probe, with the answerer's own confidence (0.0-1.0)."""

    probe_id: str
    given: str
    confidence: float


@dataclass
class FaithfulnessReport:
    """The graded outcome of one faithfulness eval run.

    ``score`` is correct / (correct + wrong); abstentions are excluded from
    the denominator. It is None when nothing was scored (denominator 0).
    """

    score: Optional[float]
    correct: int
    wrong: int
    abstained: int
    total: int
    gate: str
    gate_reason: str
    verdicts: List[Dict[str, object]] = field(default_factory=list)
    self_check: Dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, object]:
        """Return a JSON-serializable dict of this report."""
        return {
            "score": self.score,
            "correct": self.correct,
            "wrong": self.wrong,
            "abstained": self.abstained,
            "total": self.total,
            "gate": self.gate,
            "gate_reason": self.gate_reason,
            "verdicts": [dict(verdict) for verdict in self.verdicts],
            "self_check": dict(self.self_check),
        }


def _clamp_confidence(confidence: float) -> float:
    """Clamp a confidence value into [0.0, 1.0].

    Non-numeric and non-finite input (NaN, +/-inf) is 0.0, the lowest
    confidence, so an undefined confidence abstains instead of scoring.
    """
    try:
        value = float(confidence)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value):
        return 0.0
    return max(0.0, min(1.0, value))


def _coerce_answer(answer: Union[Answer, Dict[str, object]]) -> Answer:
    """Coerce one answer to an :class:`Answer`.

    Answers arrive as objects from Python callers and as plain dicts from
    answers files and MCP callers (``{"probe_id", "given", "confidence"?}``).
    A missing confidence means the answer stands as given (1.0); a present
    one is clamped by :func:`_clamp_confidence` (non-numeric and non-finite become 0.0).
    """
    if isinstance(answer, Answer):
        return answer
    if isinstance(answer, dict):
        return Answer(
            probe_id=str(answer.get("probe_id", "")),
            given=str(answer.get("given", "")),
            confidence=_clamp_confidence(answer.get("confidence", 1.0)),
        )
    raise TypeError(
        f"rsi_faith: answer must be an Answer or a dict, got {type(answer).__name__}"
    )


def score_answers(
    answers: Sequence[Union[Answer, Dict[str, object]]],
    probes: Sequence[Probe],
    *,
    confidence_floor: Optional[float] = None,
) -> FaithfulnessReport:
    """Grade ``answers`` against ``probes`` and return a gated report.

    Each probe gets one verdict: "correct", "wrong", or "abstained". An
    answer below the confidence floor abstains (excluded from the score
    denominator, counted separately); a missing or blank answer abstains
    too. The score is correct / (correct + wrong), or None when nothing
    was scored. The report carries its own self-check and gate decision.

    Args:
        answers: Answers to grade, one per probe (first answer wins per id).
            Each entry is an :class:`Answer` or a plain dict with
            ``probe_id``, ``given`` and optional ``confidence`` (answers
            files and MCP callers send dicts).
        probes: The probe bank to grade against.
        confidence_floor: Floor below which an answer abstains. None resolves
            ``NOUGEN_FAITH_CONFIDENCE_FLOOR`` (default 0.6).
    """
    floor = confidence_floor if confidence_floor is not None else resolve_confidence_floor()
    by_id: Dict[str, Answer] = {}
    for answer in answers:
        coerced = _coerce_answer(answer)
        by_id.setdefault(coerced.probe_id, coerced)

    verdicts: List[Dict[str, object]] = []
    correct = 0
    wrong = 0
    abstained = 0
    for probe in probes:
        answer = by_id.get(probe.id)
        given = str(answer.given) if answer is not None else ""
        confidence = _clamp_confidence(answer.confidence) if answer is not None else 0.0
        if answer is None or not given.strip():
            outcome = "abstained"
            abstained += 1
        elif confidence < floor:
            outcome = "abstained"
            abstained += 1
        elif _matches(given, probe.expected):
            outcome = "correct"
            correct += 1
        else:
            outcome = "wrong"
            wrong += 1
        verdicts.append(
            {
                "probe_id": probe.id,
                "question": probe.question,
                "expected": probe.expected,
                "given": given,
                "confidence": confidence,
                "outcome": outcome,
            }
        )

    denominator = correct + wrong
    score = (correct / denominator) if denominator else None
    report = FaithfulnessReport(
        score=score,
        correct=correct,
        wrong=wrong,
        abstained=abstained,
        total=len(probes),
        gate="block",
        gate_reason="",
        verdicts=verdicts,
    )
    check = self_check(report)
    report.self_check = check
    gate, reason = gate_for(score, self_check_ok=bool(check.get("ok")))
    report.gate = gate
    report.gate_reason = reason
    return report


def _claim_supported(text: object, probe: Probe) -> bool:
    """Return True when ``text`` states the probe's known answer.

    The normalized claim must contain the probe's expected answer (or one of
    its aliases) as a whole-word phrase. A claim that cites a sealed source
    but does not state that source's known answer is not supported by it.
    """
    haystack = f" {_normalize(str(text or ''))} "
    expected = _normalize(probe.expected)
    for candidate in (expected, *_ALIASES.get(expected, ())):
        if candidate and f" {candidate} " in haystack:
            return True
    return False


def evaluate_claims(
    claims: Sequence[Dict[str, Optional[str]]],
) -> Dict[str, List[Dict[str, Optional[str]]]]:
    """Falsification gate: split claims into admitted vs quarantined.

    A claim is a dict ``{"text": str, "source": Optional[str]}`` (a bare
    string is read as an unsourced claim). A claim is admitted only when
    its source is present in the sealed holdout AND its text states that
    source's known answer (:func:`_claim_supported`); a claim without a
    source, with a source outside the holdout, or whose text contradicts or
    omits the cited source's known answer is quarantined and never enters
    the record.

    Returns:
        ``{"admitted": [...], "quarantined": [...]}`` with the claim dicts
        preserved in input order.
    """
    admitted: List[Dict[str, Optional[str]]] = []
    quarantined: List[Dict[str, Optional[str]]] = []
    for claim in claims:
        if isinstance(claim, str):
            claim = {"text": claim, "source": None}
        source = claim.get("source")
        probe = _PROBES_BY_SOURCE.get(source) if isinstance(source, str) else None
        if probe is not None and _claim_supported(claim.get("text"), probe):
            admitted.append(claim)
        else:
            quarantined.append(claim)
    return {"admitted": admitted, "quarantined": quarantined}


def self_check(report: FaithfulnessReport) -> Dict[str, object]:
    """Independently recompute a report's score from its raw verdicts.

    Verifies the tally (correct + wrong + abstained == total) and that the
    reported score equals correct / (correct + wrong) recomputed from the
    verdicts. Returns ``{"ok": bool, "recomputed_score": ..., "mismatches":
    [...]}``; any mismatch means the harness's own verdict cannot be
    trusted and the gate must block.
    """
    verdicts = report.verdicts or []
    correct = sum(1 for verdict in verdicts if verdict.get("outcome") == "correct")
    wrong = sum(1 for verdict in verdicts if verdict.get("outcome") == "wrong")
    abstained = sum(1 for verdict in verdicts if verdict.get("outcome") == "abstained")
    mismatches: List[str] = []
    if correct != report.correct:
        mismatches.append(f"correct: report says {report.correct}, verdicts say {correct}")
    if wrong != report.wrong:
        mismatches.append(f"wrong: report says {report.wrong}, verdicts say {wrong}")
    if abstained != report.abstained:
        mismatches.append(f"abstained: report says {report.abstained}, verdicts say {abstained}")
    if correct + wrong + abstained != report.total:
        mismatches.append(
            f"total: correct+wrong+abstained is {correct + wrong + abstained}, "
            f"report total is {report.total}"
        )
    denominator = correct + wrong
    recomputed = (correct / denominator) if denominator else None
    if recomputed != report.score:
        mismatches.append(f"score: report says {report.score}, recomputed {recomputed}")
    return {"ok": not mismatches, "recomputed_score": recomputed, "mismatches": mismatches}


def gate_for(
    score: Optional[float],
    *,
    threshold: Optional[float] = None,
    self_check_ok: bool = True,
) -> Tuple[str, str]:
    """Decide the gate for a faithfulness score.

    Returns ("pass", reason) when the score meets the threshold, else
    ("block", reason). A failed self-check always blocks, whatever the
    score, and a None score (nothing scored) blocks too. ``threshold``
    of None resolves ``NOUGEN_FAITH_THRESHOLD`` (default 0.8).
    """
    if not self_check_ok:
        return "block", "self-check failed: the harness could not verify its own verdicts"
    resolved = threshold if threshold is not None else resolve_threshold()
    if score is None:
        return "block", "no scored answers: nothing to gate on"
    if score >= resolved:
        return "pass", f"faithfulness score {score:.3f} >= threshold {resolved:.3f}"
    return "block", f"faithfulness score {score:.3f} < threshold {resolved:.3f}"


def run_faithfulness(
    answers: Optional[Sequence[Union[Answer, Dict[str, object]]]] = None,
    *,
    answer_fn: Optional[Callable[[Probe], Tuple[str, float]]] = None,
    probes: Optional[Sequence[Probe]] = None,
    confidence_floor: Optional[float] = None,
    threshold: Optional[float] = None,
) -> FaithfulnessReport:
    """Run the full pipeline: score + self-check + gate.

    Args:
        answers: Answers to grade. Ignored when ``answer_fn`` is given.
            Each entry is an :class:`Answer` or a plain dict (see
            :func:`score_answers`).
        answer_fn: Called once per probe to produce ``(given, confidence)``.
            A probe whose call raises is graded as an abstention.
        probes: Probe bank; defaults to :data:`DEFAULT_PROBES`.
        confidence_floor: Passed through to :func:`score_answers`.
        threshold: Passed through to the gate; None resolves the env default.

    Returns:
        The graded report. When the self-check fails the gate is "block"
        with reason "self-check failed".
    """
    bank = list(probes) if probes is not None else list(DEFAULT_PROBES)
    if answer_fn is not None:
        resolved_answers: List[Answer] = []
        for probe in bank:
            try:
                given, confidence = answer_fn(probe)
            except Exception as exc:  # pylint: disable=broad-except
                logger.warning("rsi_faith: answer_fn failed for probe %s: %s", probe.id, exc)
                given, confidence = "", 0.0
            resolved_answers.append(
                Answer(probe_id=probe.id, given=str(given), confidence=_clamp_confidence(confidence))
            )
    else:
        resolved_answers = list(answers) if answers is not None else []
    report = score_answers(resolved_answers, bank, confidence_floor=confidence_floor)
    if threshold is not None:
        gate, reason = gate_for(
            report.score, threshold=threshold, self_check_ok=bool(report.self_check.get("ok"))
        )
        report.gate = gate
        report.gate_reason = reason
    return report
