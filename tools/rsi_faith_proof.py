"""Proof harness for the RSI faithfulness gate (Worker D, RECURSE / PROOF).

Proves the loop actually self-scores and the score actually gates the next
iteration, with real run output -- not a claim.

What it does (deterministic, stdlib + repo deps only, no network, no model
calls of its own):
  1. Runs the faithfulness harness on a WEAK answer set (deliberately wrong /
     low-confidence answers against DEFAULT_PROBES) and prints score + gate.
  2. Runs it on a STRONG answer set (correct answers) and prints score + gate.
  3. Runs one real ``rsi.run()`` cycle in a hermetic mode (relay alerts off,
     an empty temp repo so the build check returns at once with no gradlew,
     a temp reports dir, short build timeout) and prints the faithfulness
     section + gate decision from the summary.
  4. Asserts the weak run gates "block" and the strong run gates "pass",
     exiting non-zero if either assertion fails (or if the rsi.run() summary
     carries no faithfulness section, unless --skip-rsi-run is given).

Contract under test (from the task brief -- Worker A module / Worker C CLI):
  * ``src/nougen_shards/rsi_faith.py``: ``run_faithfulness(answers=None, *,
    answer_fn=None) -> FaithfulnessReport`` with ``.to_dict()`` carrying
    score, correct, wrong, abstained, total, gate ("pass" | "block"),
    gate_reason, verdicts, self_check; ``score_answers(answers, probes, *,
    confidence_floor=0.6)``; ``DEFAULT_PROBES`` (>= 8 probes, including
    Blair Witch -> Maryland, 2007 Halloween remake -> Rob Zombie,
    lights-out entity -> Lights Out 2016).
  * Gate threshold default 0.8 (env NOUGEN_FAITH_THRESHOLD); confidence
    floor default 0.6 (env NOUGEN_FAITH_CONFIDENCE_FLOOR).
  * ``rsi.run()`` wires a faithfulness section into its summary; gate
    "block" sets ``proposal["gated"] = True``.

Fixtures: ``rsi_faith_proof_fixtures/weak.json`` and ``strong.json`` next to
this script hold answers for the three contract-named probes. At runtime the
script expands them to cover every probe in DEFAULT_PROBES (weak: a
deliberately wrong answer; strong: the probe's own expected answer), so the
proof stays valid if Worker A adds probes. The expanded sets are written to
the output dir as evidence.

Usage (from the repo root, after Workers A + C have landed):
    python3 tools/rsi_faith_proof.py [--out-dir DIR] [--skip-rsi-run]
    python3 tools/rsi_faith_proof.py --weak-file F.json --strong-file F.json

Exit codes: 0 = weak blocked AND strong passed (and the rsi.run() summary
carried a faithfulness section, unless skipped); 1 = an assertion failed;
2 = the harness could not be imported / driven (contract mismatch).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

FIXTURE_DIR = Path(__file__).resolve().parent / "rsi_faith_proof_fixtures"
DEFAULT_OUT_DIR = REPO_ROOT / "tools" / "rsi_faith_proof_out"

# Fallback ground truth for the three probes the contract names by value.
# Used only when a probe carries no machine-readable expected-answer field.
KNOWN_EXPECTED = (
    (("blair witch",), "Maryland"),
    (("halloween",), "Rob Zombie"),
    (("lights out",), "Lights Out"),
)

WRONG_PLACEHOLDER = "DELIBERATELY_WRONG_ANSWER"
WEAK_CONFIDENCE = 0.1
STRONG_CONFIDENCE = 0.95


def _get(obj: Any, *names: str, default: Any = None) -> Any:
    """Read a field from a dict- or attribute-style probe/answer object."""
    for name in names:
        if isinstance(obj, dict) and name in obj and obj[name] not in (None, ""):
            return obj[name]
        value = getattr(obj, name, None)
        if value not in (None, ""):
            return value
    return default


def _probe_id(probe: Any, index: int) -> str:
    return str(_get(probe, "id", "probe_id", "key", "name", default=f"probe-{index}"))


def _probe_question(probe: Any) -> str:
    return str(_get(probe, "question", "question_text", "prompt", "text", "q", default=""))


def _probe_expected(probe: Any) -> Optional[str]:
    value = _get(
        probe, "expected", "expected_answer", "answer", "correct_answer",
        "ground_truth", "truth", default=None,
    )
    if value is None:
        return None
    return str(value)


def _known_expected(question: str) -> Optional[str]:
    lowered = question.lower()
    for keywords, expected in KNOWN_EXPECTED:
        if all(kw in lowered for kw in keywords):
            return expected
    return None


def _load_fixture(path: Path) -> List[Dict[str, Any]]:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise ValueError(f"fixture {path} must be a JSON list, got {type(data).__name__}")
    return data


def _fixture_match(entries: List[Dict[str, Any]], question: str) -> Optional[Dict[str, Any]]:
    lowered = question.lower()
    for entry in entries:
        needle = str(entry.get("match", "")).strip().lower()
        if needle and needle in lowered:
            return entry
    return None


def build_answers(
    probes: List[Any], entries: List[Dict[str, Any]], strong: bool
) -> List[Dict[str, Any]]:
    """Expand a seed fixture to one answer per probe in DEFAULT_PROBES."""
    answers: List[Dict[str, Any]] = []
    unanswerable: List[str] = []
    for index, probe in enumerate(probes):
        question = _probe_question(probe)
        pid = _probe_id(probe, index)
        matched = _fixture_match(entries, question)
        if matched is not None:
            answer = str(matched.get("answer", ""))
            confidence = float(matched.get("confidence", STRONG_CONFIDENCE if strong else WEAK_CONFIDENCE))
        elif strong:
            expected = _probe_expected(probe) or _known_expected(question)
            if expected is None:
                unanswerable.append(pid)
                answer, confidence = "", 0.0
            else:
                answer, confidence = expected, STRONG_CONFIDENCE
        else:
            answer, confidence = WRONG_PLACEHOLDER, WEAK_CONFIDENCE
        answers.append({
            "probe_id": pid,
            "id": pid,
            "question": question,
            "answer": answer,
            "confidence": confidence,
        })
    if unanswerable:
        print(f"WARNING: {len(unanswerable)} probe(s) have no known expected "
              f"answer for the STRONG set: {unanswerable}")
    return answers


def _normalize_report(report: Any) -> Dict[str, Any]:
    if hasattr(report, "to_dict"):
        result = report.to_dict()
        if isinstance(result, dict):
            return result
    if isinstance(report, dict):
        return report
    if hasattr(report, "__dict__"):
        return dict(vars(report))
    raise TypeError(f"cannot normalize faithfulness report of type {type(report).__name__}")


def _print_report(label: str, report: Dict[str, Any]) -> None:
    print(f"--- {label} ---")
    for key in ("score", "correct", "wrong", "abstained", "total", "gate", "gate_reason"):
        if key in report:
            print(f"{label} {key}: {report[key]}")
    if "self_check" in report:
        print(f"{label} self_check: {json.dumps(report['self_check'])}")
    verdicts = report.get("verdicts")
    if isinstance(verdicts, list):
        for verdict in verdicts:
            print(f"{label} verdict: {json.dumps(verdict)}")


def _check_contract(probes: List[Any]) -> List[str]:
    """Hard contract checks on DEFAULT_PROBES. Returns a list of failures."""
    failures: List[str] = []
    if len(probes) < 8:
        failures.append(f"DEFAULT_PROBES has {len(probes)} probes, contract requires >= 8")
    questions = [_probe_question(p).lower() for p in probes]
    for needle in ("blair witch", "halloween", "lights out"):
        if not any(needle in q for q in questions):
            failures.append(f"DEFAULT_PROBES is missing the contract probe about '{needle}'")
    for keywords, expected in KNOWN_EXPECTED:
        for probe in probes:
            question = _probe_question(probe)
            if all(kw in question.lower() for kw in keywords):
                actual = _probe_expected(probe)
                if actual is not None and actual.strip().lower() != expected.lower():
                    failures.append(
                        f"probe {question!r} expects {actual!r}, contract says {expected!r}"
                    )
    return failures


def _rsi_run_section() -> Dict[str, Any]:
    """One real rsi.run() cycle, hermetic: no relay legs, no real repo build,
    no proposal model call (empty repo => no gradlew => proposal skipped),
    reports into a temp dir. Returns the faithfulness evidence found."""
    from nougen_shards import rsi

    tmp_repo = Path(tempfile.mkdtemp(prefix="rsi-faith-proof-repo-"))
    tmp_reports = Path(tempfile.mkdtemp(prefix="rsi-faith-proof-reports-"))
    os.environ["NOUGEN_RSI_ALERT"] = "0"
    os.environ["NOUGEN_RSI_BUILD_TIMEOUT_S"] = "5"
    os.environ["NOUGEN_RSI_REPO"] = str(tmp_repo)
    os.environ["NOUGEN_RSI_REPORTS_DIR"] = str(tmp_reports)
    summary = rsi.run()
    section: Optional[Dict[str, Any]] = None
    section_key: Optional[str] = None
    for key, value in summary.items():
        if "faith" in key.lower() and isinstance(value, dict):
            section, section_key = value, key
            break
    proposal = summary.get("proposal") if isinstance(summary.get("proposal"), dict) else {}
    return {
        "present": section is not None,
        "section_key": section_key,
        "section": section,
        "proposal_gated": proposal.get("gated"),
        "proposal": proposal,
        "summary_status": summary.get("status"),
        "report_path": summary.get("report_path"),
        "summary_keys": sorted(summary.keys()),
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--weak-file", type=Path, default=FIXTURE_DIR / "weak.json",
                        help="seed fixture for the WEAK answer set")
    parser.add_argument("--strong-file", type=Path, default=FIXTURE_DIR / "strong.json",
                        help="seed fixture for the STRONG answer set")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR,
                        help="where to write the expanded fixtures + proof report JSON")
    parser.add_argument("--skip-rsi-run", action="store_true",
                        help="only prove the weak/strong gates; skip the rsi.run() section check")
    parser.add_argument("--json", action="store_true",
                        help="also print the final proof report as JSON on stdout")
    args = parser.parse_args(argv)

    try:
        from nougen_shards import rsi_faith
    except Exception as exc:  # noqa: BLE001 - contract mismatch is a proof failure
        print(f"FAIL: cannot import nougen_shards.rsi_faith: {exc}")
        return 2

    probes = list(getattr(rsi_faith, "DEFAULT_PROBES", []) or [])
    threshold = float(os.environ.get("NOUGEN_FAITH_THRESHOLD", "0.8"))
    conf_floor = float(os.environ.get("NOUGEN_FAITH_CONFIDENCE_FLOOR", "0.6"))
    print(f"probes: {len(probes)} (contract: >= 8)")
    print(f"gate threshold: {threshold} (env NOUGEN_FAITH_THRESHOLD)")
    print(f"confidence floor: {conf_floor} (env NOUGEN_FAITH_CONFIDENCE_FLOOR)")

    contract_failures = _check_contract(probes)
    for failure in contract_failures:
        print(f"CONTRACT FAIL: {failure}")
    if contract_failures:
        return 2

    try:
        weak_seed = _load_fixture(args.weak_file)
        strong_seed = _load_fixture(args.strong_file)
    except Exception as exc:  # noqa: BLE001 - bad fixture is a proof failure
        print(f"FAIL: cannot load fixtures: {exc}")
        return 2

    weak_answers = build_answers(probes, weak_seed, strong=False)
    strong_answers = build_answers(probes, strong_seed, strong=True)

    failures: List[str] = []

    # Step 1: weak set must block.
    weak = _normalize_report(rsi_faith.run_faithfulness(answers=weak_answers))
    _print_report("WEAK", weak)
    weak_score = float(weak.get("score", -1.0))
    if weak.get("gate") != "block":
        failures.append(f"WEAK gate is {weak.get('gate')!r}, expected 'block'")
    if not weak_score < threshold:
        failures.append(f"WEAK score {weak_score} is not below threshold {threshold}")

    # Step 2: strong set must pass.
    strong = _normalize_report(rsi_faith.run_faithfulness(answers=strong_answers))
    _print_report("STRONG", strong)
    strong_score = float(strong.get("score", -1.0))
    if strong.get("gate") != "pass":
        failures.append(f"STRONG gate is {strong.get('gate')!r}, expected 'pass'")
    if not strong_score >= threshold:
        failures.append(f"STRONG score {strong_score} is below threshold {threshold}")

    # Step 3: the real rsi.run() summary must carry the faithfulness section.
    rsi_evidence: Dict[str, Any] = {"attempted": not args.skip_rsi_run}
    if args.skip_rsi_run:
        print("--- RSI RUN --- skipped (--skip-rsi-run)")
    else:
        try:
            rsi_evidence = {"attempted": True, **_rsi_run_section()}
        except Exception as exc:  # noqa: BLE001 - a crashing run() is proof evidence
            rsi_evidence = {"attempted": True, "present": False, "error": str(exc)}
            print(f"--- RSI RUN --- rsi.run() raised: {exc}")
        if rsi_evidence.get("present"):
            print("--- RSI RUN --- faithfulness section "
                  f"({rsi_evidence.get('section_key')}): "
                  f"{json.dumps(rsi_evidence.get('section'))}")
            print(f"--- RSI RUN --- proposal gated: {rsi_evidence.get('proposal_gated')}")
            print(f"--- RSI RUN --- summary status: {rsi_evidence.get('summary_status')}")
            print(f"--- RSI RUN --- report path: {rsi_evidence.get('report_path')}")
        else:
            failures.append("rsi.run() summary carries no faithfulness section "
                            f"(keys: {rsi_evidence.get('summary_keys')})")
            print("--- RSI RUN --- NO faithfulness section in summary; "
                  f"keys: {rsi_evidence.get('summary_keys')}")

    # Evidence artifacts: expanded fixtures + full proof report JSON.
    report: Dict[str, Any] = {
        "threshold": threshold,
        "confidence_floor": conf_floor,
        "probe_count": len(probes),
        "weak": weak,
        "strong": strong,
        "rsi_run": rsi_evidence,
        "failures": failures,
        "passed": not failures,
    }
    args.out_dir.mkdir(parents=True, exist_ok=True)
    with open(args.out_dir / "weak_expanded.json", "w", encoding="utf-8") as f:
        json.dump(weak_answers, f, indent=2)
    with open(args.out_dir / "strong_expanded.json", "w", encoding="utf-8") as f:
        json.dump(strong_answers, f, indent=2)
    with open(args.out_dir / "proof_report.json", "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)
    print(f"evidence written to: {args.out_dir}")

    if args.json:
        print(json.dumps(report, indent=2))

    if failures:
        print("PROOF RESULT: FAIL")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    print("PROOF RESULT: PASS "
          f"(weak score {weak_score} -> block; strong score {strong_score} -> pass)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
