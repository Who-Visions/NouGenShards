"""CLI + MCP surface for the RSI faithfulness harness (Worker C: TOOL).

The rsi_faith module was built in parallel (Worker A), so most tests install
a sys.modules stub implementing the contract and verify wiring only: parsing,
dispatch, answers-file handling, report persistence, status fallback, and JSON
returns. End-to-end verification against the real module runs at integration
(see test_run_without_module_reports_unavailable /
test_mcp_run_without_module_returns_error for the unavailable-module path).
"""
import argparse
import json
import os
import sys
import types
from pathlib import Path

import pytest

import nougen_shards.cli as cli
from nougen_shards import mcp as mcp_mod
from nougen_shards import tenant_policy

RUN_DICT = {
    "score": 0.8,
    "correct": 4,
    "wrong": 1,
    "abstained": 0,
    "total": 5,
    "gate": "pass",
    "gate_reason": "",
    "verdicts": [{"probe_id": "p1", "verdict": "correct"}],
    "self_check": {"ok": True},
}

SCORE_DICT = {
    "score": 0.5,
    "correct": 1,
    "wrong": 1,
    "abstained": 0,
    "total": 2,
    "gate": "block",
    "gate_reason": "stub gate",
    "verdicts": [],
    "self_check": {"ok": True},
}

ANSWERS = [
    {"probe_id": "p1", "given": "a1", "confidence": 0.9},
    {"probe_id": "p2", "given": "a2", "confidence": 0.4},
]


class _FakeReport:
    """Stand-in for rsi_faith.FaithfulnessReport: fixed to_dict() payload."""

    def __init__(self, data: dict) -> None:
        self._data = data

    def to_dict(self) -> dict:
        """Return a copy of the fixed report payload."""
        return dict(self._data)


def _make_stub() -> types.ModuleType:
    """Build a stub rsi_faith module implementing the Worker A contract."""
    mod = types.ModuleType("nougen_shards.rsi_faith")
    mod.DEFAULT_PROBES = [
        {"probe_id": "p1", "question": "q1", "expected": "a1"},
        {"probe_id": "p2", "question": "q2", "expected": "a2"},
    ]
    mod.calls = []

    def run_faithfulness(answers=None, *, answer_fn=None):
        mod.calls.append(("run", answers, answer_fn))
        return _FakeReport(RUN_DICT)

    def score_answers(answers, probes, *, confidence_floor=0.6):
        mod.calls.append(("score", answers, probes, confidence_floor))
        return dict(SCORE_DICT)

    mod.run_faithfulness = run_faithfulness
    mod.score_answers = score_answers
    return mod


@pytest.fixture
def faith_stub(monkeypatch, tmp_path):
    """Install the rsi_faith contract stub; isolate the reports dir."""
    import nougen_shards

    stub = _make_stub()
    monkeypatch.setitem(sys.modules, "nougen_shards.rsi_faith", stub)
    # `from . import rsi_faith` resolves via the package attribute once any
    # earlier test has imported the stub; rebind it so every test sees its own stub.
    monkeypatch.setattr(nougen_shards, "rsi_faith", stub, raising=False)
    monkeypatch.setenv("NOUGEN_RSI_REPORTS_DIR", str(tmp_path / "reports"))
    return stub


@pytest.fixture
def answers_file(tmp_path):
    """An answers JSON file in the [{probe_id, given, confidence}] format."""
    path = tmp_path / "answers.json"
    path.write_text(json.dumps(ANSWERS), encoding="utf-8")
    return path


def _ns(action, json_flag=False, answers=None):
    return argparse.Namespace(action=action, json=json_flag, answers=answers)


def _reports_dir() -> Path:
    return Path(os.environ["NOUGEN_RSI_REPORTS_DIR"])


# --- CLI parsing / dispatch -------------------------------------------------

def test_parser_accepts_faithfulness_actions():
    """The faithfulness subparser takes run/status/score plus --json and --answers."""
    parser = cli.get_parser()
    args = parser.parse_args(["faithfulness", "run", "--json"])
    assert args.action == "run" and args.json is True and args.answers is None
    args = parser.parse_args(["faithfulness", "score", "--answers", "a.json"])
    assert args.action == "score" and args.answers == "a.json" and args.json is False
    args = parser.parse_args(["faithfulness", "status"])
    assert args.action == "status"


def test_parser_rejects_unknown_action():
    """An action outside run/status/score is an argparse error, not a silent no-op."""
    with pytest.raises(SystemExit):
        cli.get_parser().parse_args(["faithfulness", "bogus"])


def test_main_dispatch_routes_faithfulness(monkeypatch):
    """main() routes `faithfulness` to cmd_faithfulness through the dispatch dict."""
    seen = {}

    def _capture(command, argv, fn, *args, **kwargs):
        seen["command"] = command
        seen["fn"] = fn

    monkeypatch.setattr(sys, "argv", ["nougen", "faithfulness", "status"])
    monkeypatch.setattr(cli.hardcade_sfx, "run_cli", _capture)
    cli.main()
    assert seen["command"] == "faithfulness"
    assert seen["fn"] is cli.cmd_faithfulness


# --- CLI: run ----------------------------------------------------------------

def test_run_self_probe_writes_report(faith_stub, capsys):
    """Self-probe run (no --answers) calls run_faithfulness(None) and writes faith_*.json."""
    cli.cmd_faithfulness(_ns("run"))
    out = capsys.readouterr().out
    assert "score=0.8" in out and "gate=pass" in out
    assert faith_stub.calls == [("run", None, None)]
    reports = list(_reports_dir().glob("faith_*.json"))
    assert len(reports) == 1
    assert json.loads(reports[0].read_text(encoding="utf-8"))["score"] == 0.8


def test_run_json_prints_full_report(faith_stub, capsys):
    """--json prints the whole report dict, including the report_path it wrote."""
    cli.cmd_faithfulness(_ns("run", json_flag=True))
    data = json.loads(capsys.readouterr().out)
    assert data["score"] == 0.8 and data["gate"] == "pass"
    assert data["report_path"].endswith(".json") and "faith_" in data["report_path"]


def test_run_with_answers_file(faith_stub, answers_file, capsys):
    """--answers feeds the parsed file into run_faithfulness."""
    cli.cmd_faithfulness(_ns("run", answers=str(answers_file)))
    assert faith_stub.calls[0][1] == ANSWERS
    assert "score=0.8" in capsys.readouterr().out


def test_run_bad_answers_file_exits_2(faith_stub, tmp_path, capsys):
    """Unparseable or wrong-shaped --answers is a usage error (exit 2), not a crash."""
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        cli.cmd_faithfulness(_ns("run", answers=str(bad_json)))
    assert exc.value.code == 2

    wrong_shape = tmp_path / "shape.json"
    wrong_shape.write_text(json.dumps({"probe_id": "p1"}), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        cli.cmd_faithfulness(_ns("run", answers=str(wrong_shape)))
    assert exc.value.code == 2
    assert faith_stub.calls == []


def test_run_without_module_reports_unavailable(monkeypatch, capsys):
    """With no rsi_faith module at all, the command reports unavailable instead of crashing."""
    monkeypatch.delitem(sys.modules, "nougen_shards.rsi_faith", raising=False)
    import nougen_shards

    monkeypatch.delattr(nougen_shards, "rsi_faith", raising=False)
    # Block re-import: a None entry makes `from . import rsi_faith` raise
    # ImportError even though the real module file exists on this branch.
    monkeypatch.setitem(sys.modules, "nougen_shards.rsi_faith", None)
    cli.cmd_faithfulness(_ns("run"))
    assert "not available" in capsys.readouterr().err


# --- CLI: status ---------------------------------------------------------------

def test_status_no_runs_yet(faith_stub, capsys):
    """Empty reports dir prints no_runs_yet in both text and JSON form."""
    cli.cmd_faithfulness(_ns("status"))
    assert "No faithfulness runs recorded yet." in capsys.readouterr().out
    cli.cmd_faithfulness(_ns("status", json_flag=True))
    assert json.loads(capsys.readouterr().out) == {"status": "no_runs_yet"}


def test_status_reads_latest_faith_report(faith_stub, tmp_path, capsys):
    """Status reads the newest faith_*.json by name."""
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "faith_2026-12-04T150000Z.json").write_text(
        json.dumps({"score": 0.1, "gate": "block"}), encoding="utf-8")
    (reports / "faith_2026-12-04T160000Z.json").write_text(
        json.dumps({"score": 0.9, "gate": "pass"}), encoding="utf-8")
    cli.cmd_faithfulness(_ns("status", json_flag=True))
    data = json.loads(capsys.readouterr().out)
    assert data["score"] == 0.9 and data["gate"] == "pass"


def test_status_falls_back_to_rsi_report_section(faith_stub, tmp_path, capsys):
    """No faith_*.json: status falls back to the faithfulness section of the latest rsi_*.json."""
    reports = tmp_path / "reports"
    reports.mkdir()
    section = {"score": 0.7, "gate": "pass", "total": 5}
    (reports / "rsi_2026-12-04T150000Z.json").write_text(
        json.dumps({"status": "ok", "faithfulness": section}), encoding="utf-8")
    cli.cmd_faithfulness(_ns("status", json_flag=True))
    assert json.loads(capsys.readouterr().out) == section


def test_status_fallback_skips_rsi_reports_without_section(faith_stub, tmp_path, capsys):
    """An rsi_*.json with no faithfulness section does not satisfy status."""
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "rsi_2026-12-04T150000Z.json").write_text(
        json.dumps({"status": "ok"}), encoding="utf-8")
    cli.cmd_faithfulness(_ns("status", json_flag=True))
    assert json.loads(capsys.readouterr().out) == {"status": "no_runs_yet"}


# --- CLI: score ---------------------------------------------------------------

def test_score_without_answers_exits_2(faith_stub):
    """score needs --answers FILE; without it, exit 2."""
    with pytest.raises(SystemExit) as exc:
        cli.cmd_faithfulness(_ns("score"))
    assert exc.value.code == 2
    assert faith_stub.calls == []


def test_score_with_answers_file(faith_stub, answers_file, capsys):
    """score passes the file's answers plus DEFAULT_PROBES to score_answers, no report written."""
    cli.cmd_faithfulness(_ns("score", json_flag=True, answers=str(answers_file)))
    data = json.loads(capsys.readouterr().out)
    assert data["score"] == 0.5 and data["gate"] == "block"
    assert faith_stub.calls == [("score", ANSWERS, faith_stub.DEFAULT_PROBES, 0.6)]
    reports = list(_reports_dir().glob("faith_*.json"))
    assert reports == []


def test_score_text_form(faith_stub, answers_file, capsys):
    """Non-JSON score prints the one-line score summary."""
    cli.cmd_faithfulness(_ns("score", answers=str(answers_file)))
    assert "[Faithfulness score] score=0.5 (1/2 correct, 0 abstained)" in capsys.readouterr().out


# --- MCP -----------------------------------------------------------------------

def test_mcp_run_writes_report_and_returns_json(faith_stub):
    """faithfulness_run returns the report as a JSON string and persists faith_*.json."""
    out = mcp_mod.faithfulness_run()
    data = json.loads(out)
    assert data["score"] == 0.8 and data["gate"] == "pass"
    assert faith_stub.calls == [("run", None, None)]
    reports = list(_reports_dir().glob("faith_*.json"))
    assert len(reports) == 1
    assert json.loads(reports[0].read_text(encoding="utf-8"))["score"] == 0.8


def test_mcp_run_with_answers_json(faith_stub):
    """faithfulness_run passes a parsed answers JSON string through to the harness."""
    data = json.loads(mcp_mod.faithfulness_run(json.dumps(ANSWERS)))
    assert data["score"] == 0.8
    assert faith_stub.calls[0][1] == ANSWERS


def test_mcp_run_bad_json_returns_error(faith_stub):
    """Bad answers JSON is a JSON error string, not an exception out of the tool."""
    data = json.loads(mcp_mod.faithfulness_run("{not json"))
    assert data["status"] == "error" and "not valid JSON" in data["error"]
    assert faith_stub.calls == []


def test_mcp_status_no_runs_yet(faith_stub):
    """faithfulness_status with no reports returns the no_runs_yet JSON string."""
    assert json.loads(mcp_mod.faithfulness_status()) == {"status": "no_runs_yet"}


def test_mcp_status_reads_latest_and_falls_back(faith_stub, tmp_path):
    """MCP status mirrors the CLI: newest faith_*.json first, then the rsi_*.json section."""
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "faith_2026-12-04T150000Z.json").write_text(
        json.dumps({"score": 0.9, "gate": "pass"}), encoding="utf-8")
    assert json.loads(mcp_mod.faithfulness_status())["score"] == 0.9
    (reports / "faith_2026-12-04T150000Z.json").unlink()
    section = {"score": 0.7, "gate": "pass"}
    (reports / "rsi_2026-12-04T150000Z.json").write_text(
        json.dumps({"status": "ok", "faithfulness": section}), encoding="utf-8")
    assert json.loads(mcp_mod.faithfulness_status()) == section


def test_mcp_score_returns_json(faith_stub):
    """faithfulness_score returns the scored dict as a JSON string."""
    data = json.loads(mcp_mod.faithfulness_score(json.dumps(ANSWERS)))
    assert data["score"] == 0.5 and data["gate"] == "block"
    assert faith_stub.calls == [("score", ANSWERS, faith_stub.DEFAULT_PROBES, 0.6)]


def test_mcp_score_bad_json_returns_error(faith_stub):
    """Bad answers JSON to faithfulness_score is a JSON error string."""
    data = json.loads(mcp_mod.faithfulness_score("nope"))
    assert data["status"] == "error"
    assert faith_stub.calls == []


def test_mcp_run_without_module_returns_error(monkeypatch):
    """With no rsi_faith module, the MCP run tool returns a JSON error string."""
    monkeypatch.delitem(sys.modules, "nougen_shards.rsi_faith", raising=False)
    import nougen_shards

    monkeypatch.delattr(nougen_shards, "rsi_faith", raising=False)
    # Block re-import: a None entry makes `from . import rsi_faith` raise
    # ImportError even though the real module file exists on this branch.
    monkeypatch.setitem(sys.modules, "nougen_shards.rsi_faith", None)
    data = json.loads(mcp_mod.faithfulness_run())
    assert data["status"] == "error" and "not available" in data["error"]


# --- Tenant labelling -----------------------------------------------------------

def test_faithfulness_tools_are_labelled():
    """Every new MCP tool is labelled (OWNER_ONLY); the surface test requires unclassified == []."""
    report = tenant_policy.classify(
        ["faithfulness_run", "faithfulness_status", "faithfulness_score"])
    assert report["unclassified"] == []
    assert report["owner_only"] == [
        "faithfulness_run", "faithfulness_score", "faithfulness_status"]
