"""The reversed-invariants probe (tools/cli_parity.py): measured against the real parser, with a control."""
import argparse
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

_spec = importlib.util.spec_from_file_location("cli_parity", ROOT / "tools" / "cli_parity.py")
cp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cp)


def _real_rows():
    from nougen_shards.cli import get_parser
    return cp.evaluate(get_parser())


def test_every_invariant_has_a_valid_status_and_a_unique_id():
    rows = _real_rows()
    ids = [r["id"] for r in rows]
    assert len(ids) == len(set(ids))
    assert all(r["status"] in cp.STATUSES for r in rows)
    assert all(r["invariant"] and r["detail"] for r in rows)


def test_known_native_strengths_are_measured_as_pass():
    """These exist today; if one flips, the CLI lost a capability or the probe broke."""
    by = {r["id"]: r["status"] for r in _real_rows()}
    for iid in ("P1", "M3", "X2", "X3", "X4", "X5", "E1"):
        assert by[iid] == "PASS", (iid, by[iid])


def test_probe_reports_gaps_on_an_empty_parser_instead_of_crashing():
    """Negative control: a parser with no subcommands must score GAP wherever a probe is needed."""
    empty = argparse.ArgumentParser(prog="empty")
    rows = {r["id"]: r["status"] for r in cp.evaluate(empty)}
    assert rows["P1"] == "GAP" and rows["X3"] == "GAP" and rows["E1"] == "GAP"
    assert rows["X5"] == "GAP"          # no --version
    assert rows["M3"] == "PASS"         # nothing risky exists, so the invariant holds
    assert cp.score(list(cp.evaluate(empty)))["coverage"] < 0.2


def test_a_flag_flips_the_measurement():
    """Adding --json-schema to chat must move P3 from GAP to PASS (the probe reads the parser, not a list)."""
    p = argparse.ArgumentParser(prog="x")
    sub = p.add_subparsers(dest="command")
    chat = sub.add_parser("chat")
    chat.add_argument("query", nargs="?")
    assert {r["id"]: r["status"] for r in cp.evaluate(p)}["P3"] == "GAP"
    chat.add_argument("--json-schema")
    assert {r["id"]: r["status"] for r in cp.evaluate(p)}["P3"] == "PASS"


def test_generated_document_is_current():
    """docs/cli-parity/agent-cli-invariants.md is generated; a stale copy means the CLI or the table moved."""
    expected = cp.render_markdown(_real_rows())
    on_disk = cp.DOC.read_text(encoding="utf-8")
    assert on_disk == expected, "run: python tools/cli_parity.py --write-doc"


def test_document_carries_provenance_and_names_its_source_without_quoting_it():
    text = cp.DOC.read_text(encoding="utf-8")
    assert "## Provenance" in text and "no text, tables or option descriptions copied" in text
    assert "Antigravity CLI" in text


def _fake_with(router_flags=(), other_flags=()):
    p = argparse.ArgumentParser(prog="x")
    sub = p.add_subparsers(dest="command")
    chat = sub.add_parser("chat")
    chat.add_argument("query", nargs="?")
    router = sub.add_parser("router")
    rj = router.add_subparsers(dest="rcmd").add_parser("json")
    for f in router_flags:
        rj.add_argument(f)
    auth = sub.add_parser("auth")
    for f in other_flags:
        auth.add_argument(f)
    return p


def test_a_schema_flag_on_a_nested_router_command_is_found_and_scored_partial():
    """The first version only looked at `chat` and missed `nougen router json --schema`."""
    rows = {r["id"]: r for r in cp.evaluate(_fake_with(router_flags=("--schema",)))}
    assert rows["P3"]["status"] == "PARTIAL"
    assert "router json" in rows["P3"]["detail"]


def test_a_flag_name_on_an_unrelated_command_does_not_count():
    """`--timeout` on `auth` is not evidence for a one-shot run time limit; matching names alone inflated the score."""
    rows = {r["id"]: r["status"] for r in cp.evaluate(_fake_with(other_flags=("--timeout", "--continue")))}
    assert rows["P4"] == "GAP" and rows["S1"] == "GAP"


def test_skill_reload_is_measured_by_behaviour_not_declared():
    row = {r["id"]: r for r in _real_rows()}["E2"]
    assert row["status"] == "PASS" and "invalidate_cache" in row["detail"]


def test_config_row_is_measured_by_a_real_round_trip_not_by_subcommand_names():
    """`nougen config set` used to print success and save nothing; names alone must not score PASS."""
    row = {r["id"]: r for r in _real_rows()}["C1"]
    assert row["status"] == "PASS" and "persists to disk" in row["detail"]
