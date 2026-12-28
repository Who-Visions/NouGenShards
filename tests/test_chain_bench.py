"""The bench graders give full marks to a right answer and none to an empty one."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals" / "chain_bench"))
import jobs as bench  # noqa: E402
import run as bench_run  # noqa: E402

from nougen_shards import chain  # noqa: E402

PICK = '''
def pick_band(bands, prompt_tokens, day):
    fits = [b for b in bands if (b["min"] is None or prompt_tokens >= b["min"])
            and (b["max"] is None or prompt_tokens <= b["max"])
            and (b["valid_from"] is None or day >= b["valid_from"])
            and (b["valid_until"] is None or day < b["valid_until"])]
    return max(fits, key=lambda b: b["valid_from"] or "", default=None)
'''
RIGHT = {
    "triage": json.dumps(bench._TITLES),
    "extract": json.dumps(bench._deps()),
    "write-code": PICK,
    "fix-bug": bench._OLD_CLASSIFY.replace("overloaded", r"overloaded|hit your [\w ]*limit|hour limit reached"),
    "audit": json.dumps([{"line": hi, "why": w} for (_, hi), w in zip(
        bench._DEFECTS.values(), ["expiry is inverted", "a race: not atomic", "the owner is never compared",
                                  "an expired lease still has a holder"])]),
    "bill": json.dumps({"total_usd": bench._bill()}),
    "time": json.dumps({z: bench._eastern(z) for z in bench._STAMPS}),
    "logic": json.dumps({"order": bench.orders()[0]}),
}


@pytest.mark.parametrize("job", bench.jobs(), ids=lambda j: j.name)
def test_grader(job):
    assert chain.run_checks(RIGHT[job.name], job.checks, unsandboxed=True) == []
    assert job.grade(RIGHT[job.name]) == 1.0
    assert job.grade("```\n" + RIGHT[job.name] + "\n```") == 1.0
    assert job.grade("") == 0.0
    assert job.grade("I could not do it.") == 0.0


def bench_with(monkeypatch, tmp_path, runner):
    price = {"input": 1, "output": 1, "cache_read": 1, "cache_write_5m": 1, "cache_write_1h": 1}
    board = chain.Board([{"model": f"claude-{r.family}-9", "bands": [price]} for r in chain.RANKS])
    monkeypatch.setattr(chain, "load_board", lambda: board)
    monkeypatch.setattr(chain, "Caller", lambda b, _real=chain.Caller: _real(b, runner))
    out = tmp_path / "b.json"
    monkeypatch.setattr(sys, "argv", ["run.py", "--out", str(out), "--no-trckr"])
    return bench_run.main(), out


def test_a_signed_out_client_stops_the_bench_and_is_not_graded(monkeypatch, tmp_path, capsys):
    calls = []
    code, out = bench_with(monkeypatch, tmp_path, lambda m, s, p, n, usd: calls.append(m) or chain.Reply(
        error="Failed to authenticate: run claude auth login"))
    assert code == 2 and len(calls) == 2 and not out.exists()
    said = capsys.readouterr()
    assert "Failed to authenticate" in said.err and "0.00" not in said.out


def test_a_wrong_answer_is_graded_not_skipped(monkeypatch, tmp_path):
    code, out = bench_with(monkeypatch, tmp_path, lambda m, s, p, n, usd: chain.Reply(
        "VERDICT: CHANGES\nREASON: x\n=== ANSWER ===\n{}", "", [chain.Usage(m, 10, 0, 0, 0, 5)]))
    assert code == 0 and len(json.loads(out.read_text())["rows"]) == len(bench.jobs())
