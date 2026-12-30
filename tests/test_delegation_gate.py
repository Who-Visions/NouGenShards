import pytest

from nougen_shards import delegation_gate as dg


@pytest.fixture(autouse=True)
def clean(tmp_path, monkeypatch):
    for name in dg._FALLBACKS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NOUGEN_DELEGATE_LOG", str(tmp_path / "m" / "d.jsonl"))


def test_big_separate_parts_get_helpers():
    p = dg.plan([600, 600, 600], part_tokens=20_000, shared_tokens=2_000)
    assert (p.choice, p.helpers) == (dg.HELPERS, 3) and p.helpers_s < p.solo_s and "guess" in p.why


def test_small_dependent_or_single_work_stays_solo():
    assert dg.plan([10, 10, 10]).choice == dg.SOLO
    assert "depend" in dg.plan([600, 600], independent=False).why
    assert dg.plan([600]).choice == dg.SOLO


def test_one_long_part_hides_behind_nothing():
    assert dg.plan([1000, 5, 5]).choice == dg.SOLO


def test_heavy_shared_background_stays_solo(monkeypatch):
    monkeypatch.setenv("NOUGEN_DELEGATE_MAX_TOKEN_GROWTH", "1.5")
    p = dg.plan([600, 600, 600], part_tokens=1_000, shared_tokens=100_000)
    assert p.choice == dg.SOLO and "tokens" in p.why


def test_a_width_over_the_token_limit_does_not_hide_one_within_it():
    p = dg.plan([600, 600, 600], part_tokens=1_000, shared_tokens=3_000)
    assert (p.choice, p.helpers) == (dg.HELPERS, 2) and p.helpers_tokens <= 2 * p.solo_tokens


def test_cap_is_respected(monkeypatch):
    assert dg.plan([600] * 20).helpers <= 6
    monkeypatch.setenv("NOUGEN_DELEGATE_MAX_HELPERS", "1")
    assert dg.plan([600] * 20).choice == dg.SOLO


def test_past_runs_correct_the_guess():
    work = [600, 600, 600]
    for _ in range(5):
        p = dg.plan(work)
        dg.remember(p)
        assert dg.record(p.id, dg.HELPERS, p.raw_helpers_s * 3, True)
    later = dg.plan(work)
    assert later.choice == dg.SOLO and later.runs_behind_it == 5
    assert later.helpers_s == pytest.approx(later.raw_helpers_s * 3)


def test_failed_repeated_and_unknown_runs_do_not_teach():
    p = dg.plan([600, 600])
    dg.remember(p)
    assert dg.record(p.id, dg.HELPERS, 9e9, False) and not dg.record(p.id, dg.HELPERS, 1, True)
    assert not dg.record("nope", dg.HELPERS, 1, True)
    assert dg.correction() == (1.0, 0)


def test_cli(capsys):
    assert dg.main(["plan", "600", "600"]) == 0
    pid = capsys.readouterr().out.split()[-1]
    assert dg.main(["record", pid, "helpers", "650"]) == 0
    assert dg.main(["record", pid, "helpers", "650"]) == 2


def test_a_torn_last_line_does_not_swallow_the_next_event():
    dg._log().parent.mkdir(parents=True)
    dg._log().write_bytes(b'{"ev": "plan", "id": "cut')  # a write that never finished
    p = dg.plan([600, 600])
    dg.remember(p)
    assert dg.record(p.id, dg.HELPERS, 650, True)
