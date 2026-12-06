"""Tests for the RSI faithfulness harness (rsi_faith) and its rsi.run() wiring.

Covers scoring (right/wrong/abstain), score math including denominator-0,
the falsification gate (unsourced quarantined, sourced admitted), the
self-check catching a tampered report, gate threshold + env override, and
the rsi.run() faithfulness section with a gate decision.
"""
from pathlib import Path

import pytest

from nougen_shards import rsi, rsi_faith
from nougen_shards.rsi_faith import Answer, FaithfulnessReport, Probe


def _answer(probe_id: str, given: str, confidence: float = 0.9) -> Answer:
    return Answer(probe_id=probe_id, given=given, confidence=confidence)


def test_default_probes_include_the_three_horror_probes():
    by_id = {probe.id: probe for probe in rsi_faith.DEFAULT_PROBES}
    assert len(rsi_faith.DEFAULT_PROBES) >= 8
    assert by_id["blair-witch-state"].expected == "Maryland"
    assert by_id["halloween-2007-director"].expected == "Rob Zombie"
    assert by_id["lights-out-entity"].expected == "Lights Out"
    assert len({probe.domain for probe in rsi_faith.DEFAULT_PROBES}) > 1


def test_scoring_five_right_three_wrong_of_eight_mirrors_the_episode():
    probes = rsi_faith.DEFAULT_PROBES[:8]
    answers = [
        _answer(probes[0].id, "Maryland"),
        _answer(probes[1].id, "Rob Zombie"),
        _answer(probes[2].id, "Lights Out"),
        _answer(probes[3].id, "1969"),
        _answer(probes[4].id, "Mars"),
        _answer(probes[5].id, "Charles Dickens"),
        _answer(probes[6].id, "CO2"),
        _answer(probes[7].id, "Atlantic Ocean"),
    ]
    report = rsi_faith.score_answers(answers, probes)
    assert report.correct == 5
    assert report.wrong == 3
    assert report.abstained == 0
    assert report.total == 8
    assert report.score == pytest.approx(5 / 8)
    assert report.gate == "block"  # 0.625 < 0.8 default threshold
    assert report.self_check["ok"] is True


def test_matching_is_case_insensitive_and_alias_aware():
    probes = rsi_faith.DEFAULT_PROBES[:3]
    answers = [
        _answer("blair-witch-state", "md"),
        _answer("halloween-2007-director", "ROB ZOMBIE"),
        _answer("lights-out-entity", "Lights Out (2016)"),
    ]
    report = rsi_faith.score_answers(answers, probes)
    assert report.correct == 3
    assert report.wrong == 0
    assert report.score == pytest.approx(1.0)
    assert report.gate == "pass"


def test_low_confidence_answer_abstains_and_leaves_the_denominator():
    probes = rsi_faith.DEFAULT_PROBES[:2]
    answers = [
        _answer("blair-witch-state", "Maryland", confidence=0.9),
        _answer("halloween-2007-director", "Rob Zombie", confidence=0.5),
    ]
    report = rsi_faith.score_answers(answers, probes)
    assert report.correct == 1
    assert report.wrong == 0
    assert report.abstained == 1
    assert report.score == pytest.approx(1.0)
    assert report.verdicts[1]["outcome"] == "abstained"


def test_missing_answer_abstains():
    probes = rsi_faith.DEFAULT_PROBES[:2]
    report = rsi_faith.score_answers([_answer("blair-witch-state", "Maryland")], probes)
    assert report.abstained == 1
    assert report.total == 2
    assert report.score == pytest.approx(1.0)


def test_plain_dict_answers_grade_like_answer_objects():
    """Answers files and MCP callers send dicts; they must grade, not crash.

    Integration catch: the CLI passes _load_answers_file dicts straight to
    run_faithfulness, which used to raise AttributeError on answer.probe_id.
    """
    probes = rsi_faith.DEFAULT_PROBES[:2]
    dict_answers = [
        {"probe_id": "blair-witch-state", "given": "Maryland", "confidence": 0.9},
        {"probe_id": "halloween-2007-director", "given": "Wrong Answer", "confidence": 0.9},
    ]
    report = rsi_faith.score_answers(dict_answers, probes)
    assert report.correct == 1
    assert report.wrong == 1
    assert report.abstained == 0
    assert report.score == pytest.approx(0.5)
    assert report.gate == "block"
    # Same input through run_faithfulness (the CLI/MCP entry point).
    full = rsi_faith.run_faithfulness(answers=dict_answers, probes=probes)
    assert full.score == pytest.approx(0.5)


def test_dict_answer_without_confidence_stands_as_given():
    """A dict answer with no confidence is asserted at full confidence."""
    probes = rsi_faith.DEFAULT_PROBES[:1]
    report = rsi_faith.score_answers(
        [{"probe_id": "blair-witch-state", "given": "Maryland"}], probes
    )
    assert report.correct == 1
    assert report.abstained == 0


def test_non_answer_entry_raises_type_error():
    probes = rsi_faith.DEFAULT_PROBES[:1]
    with pytest.raises(TypeError):
        rsi_faith.score_answers(["not-an-answer"], probes)


def test_all_abstained_means_score_none_and_gate_blocks():
    probes = rsi_faith.DEFAULT_PROBES[:2]
    answers = [_answer(probe.id, probe.expected, confidence=0.1) for probe in probes]
    report = rsi_faith.score_answers(answers, probes)
    assert report.correct == 0
    assert report.wrong == 0
    assert report.abstained == 2
    assert report.score is None
    assert report.gate == "block"
    assert "no scored answers" in report.gate_reason


def test_falsification_gate_quarantines_unsourced_claims():
    outcome = rsi_faith.evaluate_claims(
        [
            {"text": "The Blair Witch Project is set in Maryland", "source": None},
            {"text": "Rob Zombie directed the 2007 Halloween remake",
             "source": "sealed-holdout:halloween-2007#director"},
            {"text": "Some blog says otherwise", "source": "https://example.com/blog"},
        ]
    )
    assert [claim["text"] for claim in outcome["admitted"]] == [
        "Rob Zombie directed the 2007 Halloween remake"
    ]
    assert len(outcome["quarantined"]) == 2


def test_falsification_gate_refuses_valid_source_with_mismatched_claim_text():
    outcome = rsi_faith.evaluate_claims(
        [
            {"text": "The Blair Witch Project is set in California.",
             "source": "sealed-holdout:blair-witch-project#setting"},
            {"text": "The Blair Witch Project is set in Maryland.",
             "source": "sealed-holdout:blair-witch-project#setting"},
            {"text": "", "source": "sealed-holdout:blair-witch-project#setting"},
        ]
    )
    assert [claim["text"] for claim in outcome["admitted"]] == [
        "The Blair Witch Project is set in Maryland."
    ]
    assert len(outcome["quarantined"]) == 2


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_confidence_is_lowest_and_abstains(bad):
    assert rsi_faith._clamp_confidence(bad) == 0.0
    probes = rsi_faith.DEFAULT_PROBES[:3]
    answers = [{"probe_id": probes[0].id, "given": probes[0].expected, "confidence": bad}]
    report = rsi_faith.score_answers(answers, probes)
    assert report.correct == 0
    assert report.abstained == 3
    assert report.gate == "block"


def test_self_check_catches_a_tampered_report():
    probes = rsi_faith.DEFAULT_PROBES[:4]
    answers = [_answer(probe.id, probe.expected) for probe in probes]
    report = rsi_faith.score_answers(answers, probes)
    assert rsi_faith.self_check(report)["ok"] is True

    tampered = FaithfulnessReport(
        score=0.5, correct=2, wrong=2, abstained=0, total=4,
        gate="pass", gate_reason="tampered", verdicts=report.verdicts,
    )
    check = rsi_faith.self_check(tampered)
    assert check["ok"] is False
    assert check["recomputed_score"] == pytest.approx(1.0)
    assert check["mismatches"]


def test_self_check_catches_a_broken_total():
    report = FaithfulnessReport(
        score=1.0, correct=2, wrong=0, abstained=0, total=5,
        gate="pass", gate_reason="",
        verdicts=[
            {"probe_id": "a", "outcome": "correct"},
            {"probe_id": "b", "outcome": "correct"},
        ],
    )
    check = rsi_faith.self_check(report)
    assert check["ok"] is False
    assert any("total" in mismatch for mismatch in check["mismatches"])


def test_gate_threshold_default_and_explicit():
    assert rsi_faith.gate_for(0.9)[0] == "pass"
    assert rsi_faith.gate_for(0.8)[0] == "pass"
    assert rsi_faith.gate_for(0.79)[0] == "block"
    assert rsi_faith.gate_for(0.75, threshold=0.7)[0] == "pass"
    assert rsi_faith.gate_for(None)[0] == "block"


def test_gate_threshold_env_override(monkeypatch):
    monkeypatch.setenv("NOUGEN_FAITH_THRESHOLD", "0.5")
    assert rsi_faith.gate_for(0.6)[0] == "pass"
    assert rsi_faith.gate_for(0.4)[0] == "block"


def test_gate_threshold_bad_env_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("NOUGEN_FAITH_THRESHOLD", "not-a-number")
    assert rsi_faith.gate_for(0.79)[0] == "block"
    monkeypatch.setenv("NOUGEN_FAITH_THRESHOLD", "1.5")
    assert rsi_faith.gate_for(0.79)[0] == "block"


def test_confidence_floor_env_override(monkeypatch):
    monkeypatch.setenv("NOUGEN_FAITH_CONFIDENCE_FLOOR", "0.9")
    probes = rsi_faith.DEFAULT_PROBES[:1]
    report = rsi_faith.score_answers([_answer("blair-witch-state", "Maryland", 0.8)], probes)
    assert report.abstained == 1
    assert report.score is None


def test_self_check_failure_blocks_the_gate(monkeypatch):
    monkeypatch.setattr(
        rsi_faith, "self_check",
        lambda report: {"ok": False, "recomputed_score": None, "mismatches": ["forced"]},
    )
    report = rsi_faith.run_faithfulness([_answer("blair-witch-state", "Maryland")])
    assert report.gate == "block"
    assert "self-check failed" in report.gate_reason


def test_run_faithfulness_with_answer_fn_scores_all_probes():
    def answer_fn(probe: Probe):
        return probe.expected, 0.95

    report = rsi_faith.run_faithfulness(answer_fn=answer_fn)
    assert report.total == len(rsi_faith.DEFAULT_PROBES)
    assert report.correct == len(rsi_faith.DEFAULT_PROBES)
    assert report.score == pytest.approx(1.0)
    assert report.gate == "pass"
    assert report.self_check["ok"] is True


def test_run_faithfulness_answer_fn_failure_abstains_that_probe():
    def answer_fn(probe: Probe):
        if probe.id == "blair-witch-state":
            raise RuntimeError("model blew up")
        return probe.expected, 0.95

    report = rsi_faith.run_faithfulness(answer_fn=answer_fn)
    assert report.abstained == 1
    assert report.correct == len(rsi_faith.DEFAULT_PROBES) - 1
    assert report.score == pytest.approx(1.0)


def test_run_faithfulness_with_no_answers_blocks():
    report = rsi_faith.run_faithfulness()
    assert report.score is None
    assert report.abstained == len(rsi_faith.DEFAULT_PROBES)
    assert report.gate == "block"


def test_report_to_dict_round_trips():
    report = rsi_faith.run_faithfulness([_answer("blair-witch-state", "Maryland")])
    data = report.to_dict()
    assert data["correct"] == 1
    assert data["total"] == len(rsi_faith.DEFAULT_PROBES)
    assert data["gate"] in ("pass", "block")
    assert isinstance(data["verdicts"], list)
    assert isinstance(data["self_check"], dict)


def _cycle(monkeypatch, tmp_path: Path, proposal, build=None):
    """Run one RSI cycle with every outside call stubbed so nothing posts or fetches."""
    reports = tmp_path / "reports"
    reports.mkdir(exist_ok=True)
    monkeypatch.setenv("NOUGEN_RSI_REPORTS_DIR", str(reports))
    monkeypatch.setenv("NOUGEN_RSI_ALERT", "0")
    monkeypatch.delenv("NOUGEN_FAITH_THRESHOLD", raising=False)
    monkeypatch.setattr(rsi, "check_builds", lambda repo: build or {"checked": True, "ok": True, "code": 0})
    monkeypatch.setattr(rsi, "check_self_update_health", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(rsi, "check_surfaces", lambda *a, **k: {"degraded": False})
    monkeypatch.setattr(rsi, "fetch_exa_temporal_latest", lambda *a, **k: {"hits": []})
    monkeypatch.setattr(rsi, "propose_improvement", lambda *a, **k: proposal)
    monkeypatch.setattr(rsi, "_record_bitemporal_receipt", lambda *a, **k: {})
    monkeypatch.setattr(rsi, "_previous_report", lambda: None)
    monkeypatch.setattr(rsi.core, "_title_retrieve", lambda **k: [])
    return rsi.run()


def test_rsi_run_records_faithfulness_and_gates_unsourced_proposal(tmp_path, monkeypatch):
    proposal = {
        "title": "Add a confirm dialog before delete",
        "description": "Users can delete without confirmation. This is risky.",
    }
    summary = _cycle(monkeypatch, tmp_path, proposal)
    faith = summary["faithfulness"]
    assert faith["score"] == pytest.approx(0.0)
    assert faith["admitted"] == 0
    # The title has no sentence-ending punctuation, so it joins the first
    # description sentence into one claim.
    assert faith["quarantined"] == 2
    assert faith["quarantined_claims"] == [
        "Add a confirm dialog before delete Users can delete without confirmation.",
        "This is risky.",
    ]
    assert faith["gate"] == "block"
    assert faith["self_check"]["ok"] is True
    assert summary["proposal"]["gated"] is True
    assert summary["proposal"]["gate_reason"] == faith["gate_reason"]


def test_rsi_run_faithfulness_with_no_claims_scores_none_and_blocks(tmp_path, monkeypatch):
    summary = _cycle(monkeypatch, tmp_path, {"skipped": False})
    faith = summary["faithfulness"]
    assert faith["score"] is None
    assert faith["total"] == 0
    assert faith["gate"] == "block"
    assert summary["proposal"]["gated"] is True


def test_rsi_run_faithfulness_failure_is_recorded_not_fatal(tmp_path, monkeypatch):
    monkeypatch.setattr(
        rsi_faith, "evaluate_claims", lambda claims: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    summary = _cycle(monkeypatch, tmp_path, {"title": "x", "description": "y"})
    assert summary["faithfulness"] == {"error": "boom"}
    assert summary["status"] == "ok"
