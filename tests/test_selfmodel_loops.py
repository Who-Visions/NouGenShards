"""Mirror and Vanity loops: governance, determinism and the D_t = S* - M_t coupling."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from nougen_shards.calibration_ledger import CalibrationLedger
from nougen_shards.fitness_gate import FitnessGate, GateConfig
from nougen_shards.rsi_evaluation_ledger import EvaluationLedger
from nougen_shards.selfmodel import (
    MorphGate, SelfModel, TamperedLedger, cadence, gap, load_identity, mirror, vanity,
)
from nougen_shards.selfmodel import identity as identity_mod
from nougen_shards.selfmodel.__main__ import main as cli
from nougen_shards.selfmodel.gate import fitness_promoter, protected_paths, touches_protected

T0 = datetime(2026, 12, 4, 5, 0, tzinfo=timezone.utc)


@pytest.fixture
def model(tmp_path):
    return SelfModel(tmp_path / "self_model.db")


@pytest.fixture(autouse=True)
def _isolated_identity(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("NOUGEN_IDENTITY_DIR", raising=False)


def task(i, *, agent="blade", kind="pr", verified=True, conf=0.9, tools=("shards_recall", "pytest"),
         recalls=1, error=None, at=None):
    receipts = {"sha": f"{i:07x}", "tests_failed": 0} if verified else {"tests_failed": 2}
    return {
        "task_id": f"{agent}-{i}", "agent": agent, "kind": kind, "intended": ["ship"],
        "achieved": ["ship"], "confidence": conf, "receipts": receipts, "tools_used": list(tools),
        "memory_recalls": recalls, "error": error,
        "turns": [{"input_tokens": 100, "cache_read_tokens": 900, "cost_usd": 0.01}],
        "at": (at or T0 + timedelta(minutes=i)).isoformat(),
    }


# ---------------------------------------------------------------- identity

def test_identity_is_hierarchical_and_discovered(tmp_path, monkeypatch):
    muse = load_identity("muse")
    assert muse.standard("verified_success") == 0.95  # fleet default
    assert muse.presentation["repetition_max"] == 0.5  # role override
    assert "tempo_wpm" in muse.presentation["dimensions"]  # role dims
    assert [s.split("/")[-1] for s in muse.sources] == ["_fleet.json", "news-desk.json", "muse.json"]

    node = tmp_path / "node_ids"
    node.mkdir()
    (node / "muse.json").write_text(json.dumps({"extends": ["news-desk"], "standards": {"presentation": 0.97}}))
    monkeypatch.setenv("NOUGEN_IDENTITY_DIR", str(node))
    over = load_identity("muse")
    assert over.standard("presentation") == 0.97
    assert over.hash != muse.hash
    assert load_identity("muse").hash == over.hash  # deterministic
    assert "muse" in identity_mod.known_agents()
    assert load_identity("nobody").standard("calibration") == 0.95  # unknown agent gets the fleet


def test_identity_extends_cycle_is_refused(tmp_path, monkeypatch):
    d = tmp_path / "ids"
    d.mkdir()
    (d / "a.json").write_text(json.dumps({"extends": ["b"]}))
    (d / "b.json").write_text(json.dumps({"extends": ["a"]}))
    monkeypatch.setenv("NOUGEN_IDENTITY_DIR", str(d))
    with pytest.raises(ValueError, match="cycle"):
        load_identity("a")


# ---------------------------------------------------------------- self model

def test_self_model_is_append_only_and_chained(model):
    for i in range(3):
        model.append("blade", "turn", {"i": i}, at=T0)
    assert model.verify() == 3
    with sqlite3.connect(model.path) as db:
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            db.execute("UPDATE events SET payload = '{}' WHERE seq = 2")
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            db.execute("DELETE FROM events WHERE seq = 2")


def test_self_model_detects_falsified_and_suppressed_records(model):
    for i in range(3):
        model.append("blade", "mirror_task", {"verified": False, "i": i}, at=T0)
    with sqlite3.connect(model.path) as db:
        db.execute("DROP TRIGGER events_no_update")
        db.execute("""UPDATE events SET payload = '{"verified":true}' WHERE seq = 2""")
    with pytest.raises(TamperedLedger, match="seq 2"):
        model.verify()


def test_self_model_detects_deleted_rows(model):
    for i in range(3):
        model.append("blade", "turn", {"i": i}, at=T0)
    with sqlite3.connect(model.path) as db:
        db.execute("DROP TRIGGER events_no_delete")
        db.execute("DELETE FROM events WHERE seq = 3")
        db.execute("DELETE FROM events WHERE seq = 2")
    # Deleting the tail leaves a valid shorter chain; deleting the middle cannot.
    assert model.verify() == 1
    model.append("blade", "turn", {"i": 9}, at=T0)
    with sqlite3.connect(model.path) as db:
        db.execute("DELETE FROM events WHERE seq = 1")
    with pytest.raises(TamperedLedger):
        model.verify()


# ---------------------------------------------------------------- mirror

def test_verified_needs_an_artifact_on_the_bus(model):
    claim_only = task(1)
    claim_only["receipts"] = {"tests_failed": 0}
    assert not mirror.evaluate_task(model, claim_only).verified
    red = task(2)
    red["receipts"] = {"sha": "abc", "tests_passed": 4, "tests_total": 5}
    assert not mirror.evaluate_task(model, red).verified
    partial = task(3)
    partial["achieved"] = []
    assert not mirror.evaluate_task(model, partial).verified
    assert mirror.evaluate_task(model, task(4)).verified


def test_mirror_measures_the_spec_overconfidence_case(model):
    """Spec example: perceived 96%, verified 78%, an 18 pp self-image error."""
    for i in range(100):
        mirror.evaluate_task(model, task(i, verified=i < 78, conf=0.96))
    rep = mirror.report(model, "blade")
    assert rep.n_tasks == 100
    assert rep.perceived == pytest.approx(0.96)
    assert rep.verified_rate == pytest.approx(0.78)
    assert rep.self_image_error == pytest.approx(0.18)
    assert rep.dims["cache_efficiency"] == pytest.approx(0.9)
    assert rep.cost_per_verified == pytest.approx(1.0 / 78)


def test_neglected_tools_are_discovered_from_verified_history(model):
    for i in range(4):
        mirror.evaluate_task(model, task(i, tools=("shards_recall", "pytest", "trckr_record_turn")))
    ev = mirror.evaluate_task(model, task(9, tools=("pytest",), recalls=0))
    assert ev.tools_neglected == ["shards_recall", "trckr_record_turn"]
    assert ev.memory_expected and not ev.memory_used
    rep = mirror.report(model, "blade")
    assert rep.neglected_tools == {"shards_recall": 1, "trckr_record_turn": 1}
    assert rep.dims["memory_utilization"] == pytest.approx(0.75)  # first task had no history to recall


def test_repeated_mistakes_are_caught(model):
    mirror.evaluate_task(model, task(1, verified=False, error="ModuleNotFoundError: x\ntrace"))
    again = mirror.evaluate_task(model, task(2, verified=False, error="ModuleNotFoundError: x"))
    other = mirror.evaluate_task(model, task(3, verified=False, error="TimeoutError"))
    assert again.repeated_mistake and not other.repeated_mistake


def test_mirror_feeds_the_existing_calibration_ledger(model, tmp_path):
    ledger = CalibrationLedger(tmp_path / "cal.db")
    for i in range(12):
        cadence.on_task(model, task(i, verified=i % 2 == 0, conf=0.9), calibration_ledger=ledger)
    cal = ledger.calibration()["blade"]
    assert cal.n == 12
    assert cal.brier == pytest.approx((0.01 * 6 + 0.81 * 6) / 12)


# ---------------------------------------------------------------- vanity

def art(i, *, agent="muse", tempo=160.0, text=None, approved=False, claims=None, instruments=None):
    return {"artifact_id": f"a{i}", "agent": agent, "kind": "broadcast",
            "measurements": {"tempo_wpm": tempo}, "text": text or f"edition {i} unique words here {i * 7}",
            "approved": approved, "claims": claims or {}, "instruments": instruments or {},
            "at": (T0 + timedelta(minutes=i)).isoformat()}


def test_vanity_never_passes_without_a_standard(model):
    ev = vanity.evaluate_artifact(model, load_identity("muse"), art(1))
    assert ev.score is None
    assert "unmeasured:tempo_wpm" in ev.defects


def test_vanity_derives_bands_from_approved_references(model):
    ident = load_identity("muse")
    for i, t in enumerate((164.0, 166.0, 168.0)):
        vanity.evaluate_artifact(model, ident, art(i, tempo=t, approved=True))
    good = vanity.evaluate_artifact(model, ident, art(10, tempo=167.0))
    slid = vanity.evaluate_artifact(model, ident, art(11, tempo=134.0))  # the Rhea-Noir slide
    tempo = next(d for d in good.dims if d.name == "tempo_wpm")
    assert tempo.source == "references" and tempo.band == pytest.approx((160.0, 172.0))
    assert good.score == 1.0 and slid.score == 0.0
    assert "drift:tempo_wpm" in slid.defects


def test_identity_band_and_instruments(model, tmp_path, monkeypatch):
    d = tmp_path / "ids"
    d.mkdir()
    (d / "muse.json").write_text(json.dumps({"presentation": {"dimensions": {"tempo_wpm": {"band": [150, 170]}}}}))
    monkeypatch.setenv("NOUGEN_IDENTITY_DIR", str(d))
    ev = vanity.evaluate_artifact(model, load_identity("muse"), art(1, tempo=165, instruments={"style_lock": "DRIFT"}))
    assert {x.name: x.passed for x in ev.dims} == {"tempo_wpm": True, "instrument:style_lock": False}
    assert ev.score == 0.5


def test_vanity_flags_repetition(model):
    ident = load_identity("muse")
    same = "good evening this is the nougen news desk with the top stories of the night"
    vanity.evaluate_artifact(model, ident, art(1, text=same))
    ev = vanity.evaluate_artifact(model, ident, art(2, text=same + " tonight"))
    assert ev.repetitive and "repetitive" in ev.defects


def test_mirror_has_authority_over_vanity_claims(model):
    for i in range(10):
        cadence.on_task(model, task(i, agent="muse", verified=i < 6))
    ev = cadence.on_artifact(model, load_identity("muse"), art(1, claims={"competence": 0.95}))
    assert ev.overclaim == pytest.approx(0.35)
    assert "overclaim" in ev.defects


# ---------------------------------------------------------------- gap + candidates

def test_overconfidence_holds_everything_but_calibration(model):
    ident = load_identity("blade")
    for i in range(20):
        mirror.evaluate_task(model, task(i, verified=i < 13, conf=0.95, recalls=0))
    rep = gap.compute(model, ident, mirror.report(model, "blade"), presentation_current=0.2)
    assert rep.hold == "overconfident"
    assert [i.dim for i in rep.items] == ["calibration"]
    assert rep.needs_model_review
    cands = gap.candidates(model, rep, mirror.report(model, "blade"))
    assert len(cands) == 1 and cands[0]["dimension"] == "calibration"
    assert "above verified results" in cands[0]["hypothesis"]


def test_gap_orders_by_authority_tier_then_weighted_gap(model):
    ident = load_identity("blade", overrides={"tolerances": {"self_image_error": 0.5}})
    for i in range(10):
        mirror.evaluate_task(model, task(i, verified=i < 8, conf=0.8, recalls=0))
    rep = gap.compute(model, ident, mirror.report(model, "blade"), presentation_current=0.5)
    dims = [i.dim for i in rep.items]
    assert rep.hold is None
    assert dims[0] in ("calibration", "verified_success")
    assert dims[-1] == "presentation"
    tiers = [i.tier for i in rep.items]
    assert tiers == sorted(tiers)
    assert all(i.gap > 0 for i in rep.items)


def test_missing_standard_falls_back_to_best_verified_history(model, tmp_path, monkeypatch):
    model.append("blade", "self_model", {"dims": {"speed": 0.9}}, at=T0)
    model.append("blade", "self_model", {"dims": {"speed": 0.7}}, at=T0)
    assert gap.heuristic_standard(model, "blade", "speed") == 0.9


def test_candidates_are_deterministic(tmp_path):
    def run(path):
        m = SelfModel(path)
        for i in range(10):
            mirror.evaluate_task(m, task(i, verified=i < 5, conf=0.9))
        r = gap.compute(m, load_identity("blade"), mirror.report(m, "blade"))
        return [c["candidate_id"] for c in gap.candidates(m, r, mirror.report(m, "blade"), record=False)]
    assert run(tmp_path / "a.db") == run(tmp_path / "b.db")


# ---------------------------------------------------------------- Morph Gate

def _with_candidate(model, ident, *, hold=False):
    for i in range(10):
        mirror.evaluate_task(model, task(i, verified=i < (3 if hold else 9), conf=0.95 if hold else 0.9))
    mrep = mirror.report(model, ident.agent)
    rep = gap.compute(model, ident, mrep, presentation_current=0.4)
    model.append(ident.agent, "gap", rep.as_dict(), at=T0)
    return gap.candidates(model, rep, mrep, at=T0)


def test_gate_needs_evidence_before_admitting(model):
    ident = load_identity("blade")
    cid = _with_candidate(model, ident)[0]["candidate_id"]
    gate = MorphGate(model, ident)
    assert gate.admit(cid, ["src/nougen_shards/rsi.py"]).decision == "needs_eval"
    assert gate.admit(cid, ["src/nougen_shards/rsi.py"], promote=lambda c: True).admitted
    assert gate.admit(cid, ["src/nougen_shards/rsi.py"], promote=lambda c: False).decision == "rejected"
    assert gate.admit("nope", []).reasons == ["unknown candidate"]
    assert [e.payload["decision"] for e in model.events("blade", "verdict")] == [
        "needs_eval", "admitted", "rejected", "rejected"]


@pytest.mark.parametrize("path", [
    "src/nougen_shards/selfmodel/mirror.py",
    "src/nougen_shards/selfmodel/identity/_fleet.json",
    "src/nougen_shards/fitness_gate.py",
    "src/nougen_shards/calibration_ledger.py",
    "tests/test_selfmodel_loops.py",
    "./src/nougen_shards/selfmodel/vanity.py",
])
def test_gate_refuses_changes_to_its_own_criteria(model, path):
    ident = load_identity("blade")
    cid = _with_candidate(model, ident)[0]["candidate_id"]
    v = MorphGate(model, ident).admit(cid, ["src/nougen_shards/rsi.py", path], promote=lambda c: True)
    assert v.decision == "rejected" and "protected" in v.reasons[0]


def test_protected_paths_are_discovered_not_listed():
    ident = load_identity("blade", overrides={"protected": ["ops/secret_eval.py"]})
    prot = protected_paths(ident)
    assert "src/nougen_shards/selfmodel/gate.py" in prot
    assert "ops/secret_eval.py" in prot
    assert touches_protected(["src/nougen_shards/__init__.py", "src/nougen_shards/rsi.py"], prot) == []


def test_gate_refuses_candidates_after_criteria_change(model):
    ident = load_identity("blade")
    cid = _with_candidate(model, ident)[0]["candidate_id"]
    moved = load_identity("blade", overrides={"standards": {"verified_success": 0.5}})
    v = MorphGate(model, moved).admit(cid, ["x.py"], promote=lambda c: True)
    assert v.decision == "rejected" and "criteria changed" in v.reasons[0]


def test_gate_holds_presentation_while_mirror_holds(model):
    ident = load_identity("blade")
    _with_candidate(model, ident, hold=True)
    cand = {"candidate_id": "p1", "agent": "blade", "dimension": "presentation", "identity_hash": ident.hash}
    model.append("blade", "candidate", cand, at=T0)
    v = MorphGate(model, ident).admit("p1", ["x.py"], promote=lambda c: True)
    assert "mirror hold" in v.reasons[0]


def test_gate_refuses_when_evidence_was_tampered(model):
    ident = load_identity("blade")
    cid = _with_candidate(model, ident)[0]["candidate_id"]
    with sqlite3.connect(model.path) as db:
        db.execute("DROP TRIGGER events_no_update")
        db.execute("UPDATE events SET payload = '{}' WHERE seq = 1")
    v = MorphGate(model, ident).admit(cid, ["x.py"], promote=lambda c: True)
    assert v.decision == "rejected" and v.reasons[0].startswith("evidence:")


def test_gate_hands_the_decision_to_the_sealed_fitness_gate(model, tmp_path):
    ident = load_identity("blade")
    cid = _with_candidate(model, ident)[0]["candidate_id"]
    ids = tuple(f"case{i}" for i in range(60))
    fg = FitnessGate(EvaluationLedger(tmp_path / "eval.db"), GateConfig("e1", "ev", ids, 5, 0.05))
    promote = fitness_promoter(fg, lineage="L", parent_hash="p", task_hash="t", environment_hash="env",
                               candidate_hash=lambda c: c["candidate_id"], score=lambda case: (1.0, 0.0))
    assert MorphGate(model, ident).admit(cid, ["src/nougen_shards/rsi.py"], promote=promote).admitted


# ---------------------------------------------------------------- cadence

def test_cycle_runs_only_what_is_due_and_reviews_only_on_discrepancy(model):
    ident = load_identity("blade")
    for i in range(10):
        cadence.on_task(model, task(i, verified=i < 3, conf=0.95))
    calls = []
    out = cadence.run_cycle(model, ident, at=T0 + timedelta(hours=1), reviewer=calls.append)
    assert out["ran"] == ["aggregate", "recalibrate", "drift"]
    assert len(calls) == 1 and calls[0]["gap"]["hold"] == "overconfident"
    assert cadence.due(model, ident, T0 + timedelta(hours=1, minutes=10)) == []
    assert cadence.due(model, ident, T0 + timedelta(hours=1, minutes=31)) == ["aggregate"]
    assert cadence.due(model, ident, T0 + timedelta(days=1, hours=2)) == ["aggregate", "recalibrate"]
    assert model.snapshot("blade")["verified_rate"] == pytest.approx(0.3)


def test_calibrated_agent_triggers_no_model_review(model):
    ident = load_identity("blade")
    for i in range(10):
        cadence.on_task(model, task(i, verified=True, conf=0.97))
    calls = []
    cadence.run_cycle(model, ident, at=T0 + timedelta(hours=1), reviewer=calls.append, force=["aggregate"])
    assert calls == []


def test_weekly_drift_flags_sliding_presentation_and_identity_change(model):
    ident = load_identity("muse")
    for i, t in enumerate((164.0, 166.0, 168.0)):
        vanity.evaluate_artifact(model, ident, art(i, tempo=t, approved=True))
    start = T0
    for day in range(7):
        a = art(100 + day, tempo=166.0 if day < 3 else 134.0)
        a["at"] = (start + timedelta(days=day, hours=1)).isoformat()
        cadence.on_artifact(model, ident, a)
    model.append("muse", "gap", {"identity_hash": "older"}, at=start + timedelta(days=1))
    out = cadence.drift(model, ident, at=start + timedelta(days=7, hours=2))
    assert "presentation_sliding" in out["flags"]
    assert "identity_changed" in out["flags"]


def test_on_turn_keeps_only_telemetry(model):
    ev = cadence.on_turn(model, "blade", {"input_tokens": 5, "cache_read_tokens": 95, "secret": "x", "at": T0.isoformat()})
    assert ev.payload == {"input_tokens": 5, "cache_read_tokens": 95}


# ---------------------------------------------------------------- CLI

def test_cli_round_trip(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    f = tmp_path / "tasks.jsonl"
    # The CLI cycle aggregates over a window ending at the real clock, so the
    # tasks must be recent: stamping them at the fixed T0 made this test fail
    # once T0 fell out of the 24 hour window.
    recent = datetime.now(timezone.utc) - timedelta(hours=1)
    f.write_text("\n".join(json.dumps(task(i, verified=i < 4, conf=0.95, at=recent + timedelta(minutes=i)))
                           for i in range(10)))
    assert cli(["--db", db, "task", str(f)]) == 0
    assert cli(["--db", db, "cycle", "--agent", "blade", "--force", "aggregate"]) == 0
    out = json.loads(capsys.readouterr().out.split("\n]\n", 1)[1])
    cid = out["aggregate"]["candidates"][0]["candidate_id"]
    assert cli(["--db", db, "admit", "--agent", "blade", "--candidate", cid,
                "--paths", "src/nougen_shards/selfmodel/gate.py"]) == 2
    capsys.readouterr()
    assert cli(["--db", db, "verify"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
