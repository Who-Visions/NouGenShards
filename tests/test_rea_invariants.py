"""Invariant tests for the native rea rebuild (morluto/rea v7.0.0).

Phase 0 of ``designs/rea-native-rebuild.md``: the invariants as tests.
Each test names the invariant it pins (I1–I9 in the design doc), checks it
against the native module ``nougen_shards.rea_native`` AND, where a live
cross-check exists, against the installed rea binary
(``~/workspace/tools/rea/node_modules/.bin/rea``, 7.0.0).

Live tests are skipped, never faked, when the rea binary is absent.
Every live test uses authorized subjects only: /bin/true (system binary,
behaviour-only static inspection) and an owned ELF compiled here from
``~/workspace/shang-tsung/rea-proof/subject.c``. Nothing is executed.

Run:  PYTHONPATH=src pytest tests/test_rea_invariants.py -v
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from nougen_shards import rea_native as rn

REA_BIN = Path.home() / "workspace/tools/rea/node_modules/.bin/rea"
REA_PROOF = Path.home() / "workspace/shang-tsung/rea-proof"
SUBJECT_C = REA_PROOF / "subject.c"

# Deterministic evidence id for /bin/true hardening, reproduced by two
# independent runs (the Drive digestion doc and the live install run).
BIN_TRUE_HARDENING_EV = (
    "ev_6130598091e41c0516365c18bc2b63e0bb02290d934838d502fa1cff2914c510"
)
CATALOG_DIGEST = (
    "982808a2c693f75dcd9dcad9bd78a1384c4320648272550e85226f6f6309fa75"
)


def rea_available() -> bool:
    return REA_BIN.exists() and REA_BIN.is_file()


requires_rea = pytest.mark.skipif(not rea_available(), reason="rea 7.0.0 not installed")


def run_rea(*args: str, timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(REA_BIN), *args],
        capture_output=True, text=True, timeout=timeout,
    )


#: Stand-in for the donor proof's subject.c, so the compile tests run on any
#: Linux box (CI included) instead of only where the proof folder exists.
_OWNED_SOURCE = "int main(void) { return 0; }\n"

requires_proof = pytest.mark.skipif(
    not (REA_PROOF / "rea-hardening-owned.json").exists(),
    reason="donor rea proof records are not on this machine",
)


def compile_owned(tmp_path: Path, stripped: bool) -> Path:
    """Build the owned subject; skip where no compiler emits ELF (macOS, Windows)."""
    if shutil.which("cc") is None:
        pytest.skip("no C compiler on PATH")
    source = SUBJECT_C
    if not source.exists():
        source = tmp_path / "subject.c"
        source.write_text(_OWNED_SOURCE)
    out = tmp_path / ("subject-stripped" if stripped else "subject")
    cmd = ["cc", "-O0", "-o", str(out), str(source)]
    if stripped:
        cmd.append("-s")
    subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=120)
    if out.read_bytes()[:4] != b"\x7fELF":
        pytest.skip("this platform's compiler does not emit ELF")
    return out


def load_rea_record(name: str) -> dict:
    return json.loads((REA_PROOF / name).read_text())


def synthetic_record() -> dict:
    """A self-consistent evidence record built here, with every required field."""
    fields = {
        "evidence_format": rn.EVIDENCE_FORMAT_REVISION,
        "subject": {
            "identity": {
                "kind": "file", "sha256": "d" * 64, "selection": None,
                "format": "elf", "architecture": "x86_64",
            },
            "name": "subject", "local_path": "/tmp/subject",
        },
        "provider": {"id": "native", "version": "0"},
        "analysis_profile": None,
        "predicate_type": rn.ANALYSIS_EVIDENCE_PREDICATE,
        "operation": "inspect_binary_hardening",
        "parameters": {},
        "raw_result": {},
        "normalized_result": {"images": []},
        "confidence": "observed",
        "authority": "shipped-artifact",
        "environment": {},
        "limitations": [],
        "relationship_coverage": [],
        "locations": [],
        "evidence_links": [],
        "caller_input_path": "/tmp/subject",
    }
    fields["evidence_id"] = rn.evidence_id_for(fields)
    return fields


def base_record() -> dict:
    """The donor's own record where the proof folder exists, else the synthetic one."""
    proof = REA_PROOF / "rea-hardening-owned.json"
    return json.loads(proof.read_text()) if proof.exists() else synthetic_record()


# ---------------------------------------------------------------------------
# I1 — Canonical digest
# ---------------------------------------------------------------------------


def test_i1_canonical_digest_is_key_order_independent():
    a = {"b": 1, "a": {"d": [1, 2], "c": "x"}}
    b = {"a": {"c": "x", "d": [1, 2]}, "b": 1}
    assert rn.digest_canonical_value(a) == rn.digest_canonical_value(b)
    assert rn.canonical_json(a) == '{"a":{"c":"x","d":[1,2]},"b":1}'


def test_i1_canonical_digest_refuses_nan_and_infinity():
    with pytest.raises(ValueError):
        rn.digest_canonical_value(float("nan"))
    with pytest.raises(ValueError):
        rn.digest_canonical_value(float("inf"))


def test_i1_numbers_are_written_the_way_ecmascript_writes_them():
    cases = {
        1.0: "1", -1.0: "-1", 0.0: "0", 1.5: "1.5", 100.0: "100", 0.1: "0.1",
        1e21: "1e+21", 1e20: "100000000000000000000", 1e-6: "0.000001", 1e-7: "1e-7",
        123456789.125: "123456789.125", 5e-324: "5e-324", 1.7976931348623157e308: "1.7976931348623157e+308",
        float(2 ** 68): "295147905179352830000", 333333333.3333333: "333333333.3333333",
        1.2e-9: "1.2e-9", -2.5e25: "-2.5e+25",
    }
    for number, text in cases.items():
        assert rn.canonical_json(number) == text, number
    assert rn.canonical_json(-0.0) == "0"
    assert rn.canonical_json({"n": 1.0, "m": [2.0, 0.5]}) == '{"m":[2,0.5],"n":1}'
    assert rn.digest_canonical_value({"n": 1.0}) == rn.digest_canonical_value({"n": 1})


def test_i1_nan_and_infinity_are_refused_at_any_depth():
    for bad in (float("nan"), float("inf"), float("-inf")):
        for wrapped in (bad, [bad], {"x": bad}, {"a": [{"b": (1, bad)}]}):
            with pytest.raises(ValueError):
                rn.canonical_json(wrapped)
    with pytest.raises(ValueError):
        rn.canonical_json({1: "non-string key"})
    with pytest.raises(ValueError):
        rn.canonical_json({"x": object()})


def test_i1_without_floats_the_bytes_match_the_plain_sorted_dump():
    """The rewrite must not move any id that never held a float."""
    import random

    rng = random.Random(8785)
    alphabet = ["a", "Z", "é", "\n", '"', "\\", " ", "key", "ß", "\u2028", "\x01", "日本"]

    def make(depth):
        kind = rng.randrange(7 if depth < 4 else 4)
        if kind == 0:
            return rng.choice([None, True, False])
        if kind == 1:
            return rng.randrange(-10 ** 12, 10 ** 12)
        if kind in (2, 3):
            return "".join(rng.choice(alphabet) for _ in range(rng.randrange(4)))
        if kind == 4:
            return [make(depth + 1) for _ in range(rng.randrange(4))]
        return {"".join(rng.choice(alphabet) for _ in range(rng.randrange(1, 4))): make(depth + 1)
                for _ in range(rng.randrange(4))}

    for _ in range(400):
        value = make(0)
        assert rn.canonical_json(value) == json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def test_i1_keys_sort_by_utf16_code_units():
    # U+FF5E sorts after U+1F600 by code unit (the astral char starts with 0xD83D), not by code point.
    assert rn.canonical_json({"\uff5e": 1, "\U0001f600": 2}) == '{"\U0001f600":2,"\uff5e":1}'


def test_i1_canonical_digest_is_sha256_hex():
    assert len(rn.digest_canonical_value({"x": 1})) == 64


# ---------------------------------------------------------------------------
# I2 — Evidence record identity
# ---------------------------------------------------------------------------


@requires_proof
def test_i2_native_ev_id_reproduces_rea_exactly():
    """The sharpest cross-check: our canonical digest reproduces rea's own
    evidence ids byte-for-byte over rea's own records."""
    for name in (
        "rea-hardening-owned.json",
        "rea-hardening-owned-stripped.json",
        "rea-hardening-bin-true.json",
    ):
        record = load_rea_record(name)
        assert rn.evidence_id_for(record) == record["evidence_id"]


def test_i2_ev_id_is_deterministic_for_same_semantic_content():
    record = base_record()
    again = dict(record)
    assert rn.evidence_id_for(again) == record["evidence_id"]
    # Local/display metadata (name, local_path) must NOT change the id.
    changed = dict(record)
    changed["subject"] = dict(record["subject"], name="renamed", local_path="/elsewhere/x")
    assert rn.evidence_id_for(changed) == record["evidence_id"]


def test_i2_ev_id_changes_when_semantic_content_changes():
    record = base_record()
    changed = dict(record)
    changed["operation"] = "inspect_binary_layout"
    assert rn.evidence_id_for(changed) != record["evidence_id"]


def test_i2_evidence_record_is_strict():
    record = base_record()
    assert rn.EvidenceRecord(record).evidence_id == record["evidence_id"]
    with pytest.raises(ValueError, match="unknown fields"):
        rn.EvidenceRecord({**record, "surprise": 1})
    with pytest.raises(ValueError, match="missing fields"):
        rn.EvidenceRecord({k: v for k, v in record.items() if k != "operation"})
    with pytest.raises(ValueError, match="unsupported evidence_format"):
        rn.EvidenceRecord({**record, "evidence_format": 99})
    with pytest.raises(ValueError, match="does not match its semantic content"):
        rn.EvidenceRecord({**record, "evidence_id": "ev_" + "0" * 64})


@requires_rea
def test_i2_live_hardening_ev_id_is_deterministic():
    """Two independent runs (Drive doc + live install) produced the same
    /bin/true hardening id; a third live run must reproduce it too."""
    proc = run_rea("inspect-binary-hardening", "/bin/true", "--json")
    assert proc.returncode == 0, proc.stderr
    record = json.loads(proc.stdout)
    assert record["evidence_id"] == BIN_TRUE_HARDENING_EV
    assert record["subject"]["identity"]["sha256"] == (
        hashlib.sha256(Path("/bin/true").read_bytes()).hexdigest()
    )


# ---------------------------------------------------------------------------
# I3 — Evidence bundle
# ---------------------------------------------------------------------------


def _record_with_id(evidence_id: str, sha256: str) -> rn.EvidenceRecord:
    base = base_record()
    fields = dict(base)
    fields["subject"] = {
        "identity": {
            "kind": "file", "sha256": sha256, "selection": None,
            "format": "elf", "architecture": "x86_64",
        },
        "name": "x", "local_path": "/tmp/x",
    }
    fields["evidence_id"] = evidence_id
    # Recompute a self-consistent id instead of forging rea's: build the
    # record, then set its id to what the content hashes to.
    fields["evidence_id"] = rn.evidence_id_for(fields)
    return rn.EvidenceRecord(fields)


def test_i3_bundle_rejects_duplicate_record_ids():
    record = _record_with_id("ev_" + "0" * 64, "a" * 64)
    with pytest.raises(ValueError, match="duplicate record IDs"):
        rn.EvidenceBundle(records=[record, record])


def test_i3_bundle_sorts_records_and_reports_format_revision_2():
    r1 = _record_with_id("ev_" + "0" * 64, "a" * 64)
    r2 = _record_with_id("ev_" + "1" * 64, "b" * 64)
    bundle = rn.EvidenceBundle(records=[r2, r1])
    doc = bundle.to_dict()
    assert doc["evidence_format"] == 2
    assert [r["evidence_id"] for r in doc["records"]] == sorted(
        [r1.evidence_id, r2.evidence_id]
    )
    assert bundle.records_for_subject("a" * 64) == [r1]
    assert bundle.records_for_subject("c" * 64) == []


def test_i3_bundle_artifact_manifest_is_keyed_by_subject_sha256():
    record = _record_with_id("ev_" + "0" * 64, "a" * 64)
    doc = rn.EvidenceBundle(records=[record]).to_dict()
    assert doc["artifacts"][0]["digest"]["sha256"] == "a" * 64
    assert doc["artifacts"][0]["format"] == "elf"


# ---------------------------------------------------------------------------
# I4 — Residual unknowns
# ---------------------------------------------------------------------------


def _unknown(**overrides) -> rn.ResidualUnknown:
    question = overrides.pop("question", "Does the clamp hide a constant?")
    domain = overrides.pop("domain", "native")
    scope = overrides.pop("scope_digest", "a" * 64)
    base = {
        "unknown_id": rn.unknown_id_for(question, domain, scope),
        "revision": 1,
        "previous_revision_digest": None,
        "revision_digest": "b" * 64,
        "scope_digest": scope,
        "question": question,
        "status": "open",
        "severity": "medium",
        "domain": domain,
        "mutation_evidence_ids": ("ev_" + "c" * 64,),
    }
    base.update(overrides)
    return rn.ResidualUnknown(**base)


def test_i4_unknown_id_is_stable_and_whitespace_normalized():
    q1 = "Does  the   clamp\nhide a constant?"
    q2 = "Does the clamp hide a constant?"
    assert rn.unknown_id_for(q1, "native", "a" * 64) == rn.unknown_id_for(q2, "native", "a" * 64)
    assert rn.unknown_id_for(q2, "native", "a" * 64) != rn.unknown_id_for(
        "A different question?", "native", "a" * 64
    )
    assert rn.unknown_id_for(q2, "other-domain", "a" * 64) != rn.unknown_id_for(
        q2, "native", "a" * 64
    )


def test_i4_unknown_revision_chain_rules():
    assert _unknown().revision == 1
    # Revision 1 must have no predecessor; revision 2 must have one.
    with pytest.raises(ValueError, match="no predecessor"):
        _unknown(previous_revision_digest="b" * 64)
    with pytest.raises(ValueError, match="no predecessor"):
        _unknown(revision=2, previous_revision_digest=None)
    _unknown(revision=2, previous_revision_digest="b" * 64)  # ok
    # Resolved iff a resolution is present.
    with pytest.raises(ValueError, match="resolved unknowns carry a resolution"):
        _unknown(status="resolved", resolution=None)
    with pytest.raises(ValueError, match="resolved unknowns carry a resolution"):
        _unknown(status="open", resolution={"disposition": "verified", "rationale": "x",
                                            "evidence_ids": ["ev_" + "c" * 64]})
    # Contradicted needs contradicting evidence.
    with pytest.raises(ValueError, match="contradicted status requires"):
        _unknown(status="contradicted")
    # No self-relationship; evidence-id lists unique; mutation ids required.
    with pytest.raises(ValueError, match="cannot relate to itself"):
        _unknown(relationships=({"type": "related-to",
                                  "unknown_id": rn.unknown_id_for(
                                      "Does the clamp hide a constant?", "native", "a" * 64)},))
    with pytest.raises(ValueError, match="unique"):
        _unknown(supporting_evidence_ids=("ev_" + "c" * 64, "ev_" + "c" * 64))
    with pytest.raises(ValueError, match="at least one record"):
        _unknown(mutation_evidence_ids=())
    # Id must match the immutable identity.
    with pytest.raises(ValueError, match="does not match its immutable identity"):
        _unknown(unknown_id="unk_" + "0" * 64)


# ---------------------------------------------------------------------------
# I5 — Authorized-subject gate
# ---------------------------------------------------------------------------


def test_i5_gate_requires_entitlement_and_lawful_purpose():
    assert rn.gate_subject(rn.Entitlement.OWNED, "security-research").passed
    assert rn.gate_subject(rn.Entitlement.OPEN, "education").passed
    assert rn.gate_subject(rn.Entitlement.BEHAVIOUR_ONLY, "ctf").passed
    assert not rn.gate_subject(None, "security-research").passed
    assert not rn.gate_subject(rn.Entitlement.OWNED, "curiosity").passed
    assert not rn.gate_subject(
        rn.Entitlement.OWNED, "security-research",
        refusals=(rn.Refusal.DRM,),
    ).passed


def test_i5_inspection_never_authorizes_execution():
    verdict = rn.gate_subject(rn.Entitlement.OWNED, "security-research", execute=True)
    assert not verdict.passed
    assert "does not authorize execution" in verdict.reason


# ---------------------------------------------------------------------------
# I6 — Provider abstraction
# ---------------------------------------------------------------------------


def test_i6_provider_ids_and_auto_selection():
    registry = rn.ProviderRegistry()
    with pytest.raises(ValueError, match="invalid provider id"):
        registry.register("auto", ready=True)
    with pytest.raises(ValueError, match="invalid provider id"):
        registry.register("Ghidra", ready=True)
    registry.register("ghidra", ready=False, reason="runtime_missing")
    registry.register("hopper", ready=True)
    registry.register("cutter", ready=True)
    assert registry.select("auto") == "cutter"  # first ready, deterministic
    assert registry.select("hopper") == "hopper"
    with pytest.raises(rn.ProviderUnavailable) as exc:
        registry.select("ghidra")
    assert exc.value.code == "runtime_missing"
    with pytest.raises(rn.ProviderUnavailable) as exc:
        registry.select("ida")
    assert exc.value.code == "not_configured"


def test_i6_provider_unavailable_is_first_class_not_a_crash():
    err = rn.ProviderUnavailable("ghidra", "not_configured")
    assert "provider_unavailable" in str(err)
    with pytest.raises(ValueError, match="unknown provider rejection code"):
        rn.ProviderUnavailable("ghidra", "mysteriously-absent")


@requires_rea
def test_i6_live_deep_analyze_reports_provider_unavailable():
    """Live rea: analyze/decompile on the owned ELF exit 1 with the stable
    provider_unavailable code — the refusal is the behaviour, not a failure."""
    proc = run_rea("analyze", "/tmp/rea-proof-subject", "--json")
    assert proc.returncode == 1
    assert "provider_unavailable" in proc.stdout + proc.stderr


# ---------------------------------------------------------------------------
# I7 — ELF hardening semantics
# ---------------------------------------------------------------------------


@requires_proof
def test_i7_native_hardening_matches_rea_row_for_row():
    """Native parser must agree with rea on state AND confidence for every
    row, on the owned ELF, its stripped rebuild, and /bin/true."""
    cases = [
        ("/tmp/rea-proof-subject", "rea-hardening-owned.json"),
        ("/tmp/rea-proof-subject-stripped", "rea-hardening-owned-stripped.json"),
        ("/bin/true", "rea-hardening-bin-true.json"),
    ]
    for path, fixture in cases:
        if not Path(path).exists():
            pytest.skip(f"{path} missing")
        mine = {r.property: (r.state, r.confidence) for r in rn.inspect_elf_hardening(path)}
        record = load_rea_record(fixture)
        theirs = {
            row["property"]: (row["state"], row["confidence"])
            for row in record["normalized_result"]["images"][0]["rows"]
        }
        assert mine == theirs, f"{path}: {mine} != {theirs}"


def test_i7_stripped_flag_flips_on_the_same_source(tmp_path):
    unstripped = compile_owned(tmp_path, stripped=False)
    stripped = compile_owned(tmp_path, stripped=True)
    assert unstripped.read_bytes() != stripped.read_bytes()
    rows_u = {r.property: r.state for r in rn.inspect_elf_hardening(unstripped)}
    rows_s = {r.property: r.state for r in rn.inspect_elf_hardening(stripped)}
    assert rows_u["stripped"] == "disabled"
    assert rows_s["stripped"] == "enabled"
    # Everything else about the same source must stay put.
    for prop in ("pie", "nx", "relro", "cet_ibt_shstk"):
        assert rows_u[prop] == rows_s[prop], prop


def test_i7_missing_symbol_is_unknown_never_disabled(tmp_path):
    """The key rea semantic: absence of __stack_chk_fail / fortify symbols
    is 'unknown', never proof the protection is absent."""
    subject = compile_owned(tmp_path, stripped=False)
    rows = {r.property: r for r in rn.inspect_elf_hardening(subject)}
    assert rows["stack_protector"].state == "unknown"
    assert rows["fortify"].state == "unknown"
    assert "does not establish" in rows["stack_protector"].basis or "omit" in rows["stack_protector"].basis


def test_i7_non_elf_is_refused():
    with pytest.raises(ValueError, match="not an ELF image"):
        rn.inspect_elf_hardening(__file__)


@requires_rea
def test_i7_live_rea_hardening_agrees_with_native(tmp_path):
    """Live rea and the native parser on a freshly compiled owned ELF."""
    subject = compile_owned(tmp_path, stripped=False)
    proc = run_rea("inspect-binary-hardening", str(subject), "--json")
    assert proc.returncode == 0, proc.stderr
    record = json.loads(proc.stdout)
    theirs = {
        row["property"]: (row["state"], row["confidence"])
        for row in record["normalized_result"]["images"][0]["rows"]
    }
    mine = {r.property: (r.state, r.confidence) for r in rn.inspect_elf_hardening(subject)}
    assert mine == theirs
    # And the live record's id must verify under the native digest.
    assert rn.evidence_id_for(record) == record["evidence_id"]


# ---------------------------------------------------------------------------
# I8 — Loop order; I9 — admission vs delivery budgets
# ---------------------------------------------------------------------------


def test_i8_loop_steps_are_ordered_and_complete():
    assert rn.LOOP_STEPS == (
        "gate_subject",
        "route_from_target",
        "observe_passively",
        "summarize_first",
        "split_observation_inference_unknown",
        "ledger_findings",
        "export_bundle_close",
    )
    assert rn.LOOP_STEPS[0] == "gate_subject"  # gate first, always
    assert rn.LOOP_STEPS[-1] == "export_bundle_close"  # bundle closes the run


def test_i9_admission_refuses_with_a_named_constraint_delivery_never_does():
    assert "never refuses" in rn.ADMISSION_VS_DELIVERY["delivery"]
    assert "real constraint" in rn.ADMISSION_VS_DELIVERY["admission"]


@requires_rea
def test_i9_live_mcp_doctor_inventory_is_274():
    """Live tool count, settled twice: mcp doctor and tools/list agree."""
    proc = run_rea("mcp", "doctor", "--json")
    assert proc.returncode == 0, proc.stderr
    doctor = json.loads(proc.stdout)
    assert doctor["healthy"] is True
    assert doctor["inventory"]["tools"] == {
        "expected": 274, "observed": 274,
        "missing": [], "unexpected": [], "duplicates": [],
    }
    assert doctor["identity"]["observed_catalog_digest"] == CATALOG_DIGEST
    assert doctor["identity"]["observed_package_version"] == "7.0.0"


def test_cli_rea_hardening_reads_an_elf_and_refuses_a_non_elf(tmp_path, capsys):
    """The module is reachable from the product: `nougen rea-hardening <file>`."""
    import types

    from nougen_shards import cli

    bad = tmp_path / "not-elf.bin"
    bad.write_bytes(b"MZ" + b"\0" * 64)
    with pytest.raises(SystemExit) as stop:
        cli.cmd_rea_hardening(types.SimpleNamespace(path=str(bad), json=True))
    assert stop.value.code == 2
    assert json.loads(capsys.readouterr().out)["error"]

    missing = tmp_path / "nope"
    with pytest.raises(SystemExit) as stop:
        cli.cmd_rea_hardening(types.SimpleNamespace(path=str(missing), json=True))
    assert stop.value.code == 2
    capsys.readouterr()

    # A cut-off ELF header is a bad input, not a crash.
    cut = tmp_path / "cut.elf"
    cut.write_bytes(b"\x7fELF\x02\x01\x01")
    with pytest.raises(SystemExit) as stop:
        cli.cmd_rea_hardening(types.SimpleNamespace(path=str(cut), json=False))
    assert stop.value.code == 2
    assert capsys.readouterr().out.startswith("rea-hardening: ")


def test_cli_rea_hardening_reports_rows_for_a_real_elf(tmp_path, capsys):
    import types

    from nougen_shards import cli

    subject = compile_owned(tmp_path, stripped=False)
    cli.cmd_rea_hardening(types.SimpleNamespace(path=str(subject), json=True))
    report = json.loads(capsys.readouterr().out)
    assert {row["property"] for row in report["hardening"]} >= {"pie", "nx", "relro", "stripped"}
