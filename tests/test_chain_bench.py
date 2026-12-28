"""The bench graders give full marks to a right answer and none to an empty one."""
from __future__ import annotations

import json
import socket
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
WINDOWS = '''
import re


def parse(text):
    m = re.fullmatch(r"\\s*(\\d{1,2}):(\\d\\d)\\s*([AP])M\\s*-\\s*(\\d{1,2}):(\\d\\d)\\s*([AP])M\\s*", text, re.I)
    if not m:
        raise ValueError(text)

    def at(h, mm, half):
        if not (1 <= int(h) <= 12 and int(mm) < 60):
            raise ValueError(text)
        return int(h) % 12 * 60 + int(mm) + (720 if half.upper() == "P" else 0)
    start, end = at(*m.group(1, 2, 3)), at(*m.group(4, 5, 6)) or 1440
    if end <= start:
        raise ValueError(text)
    return start, end


def show(window):
    return " - ".join(f"{t // 60 % 12 or 12}:{t % 60:02d} {'PM' if t // 60 % 24 >= 12 else 'AM'}" for t in window)


def merge(windows):
    out = []
    for s, e in sorted(windows):
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(e, out[-1][1]))
        else:
            out.append((s, e))
    return out


def free(booked, day, minutes):
    at, out = day[0], []
    for s, e in [*merge(booked), (day[1], day[1])]:
        if min(s, day[1]) - at >= minutes:
            out.append((at, min(s, day[1])))
        at = max(at, e)
    return out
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
    "build": WINDOWS,
}




@pytest.fixture
def trusted(monkeypatch):
    """For code written in this file, not by a model: a machine with no sandbox may run it bare."""
    real = chain._check_cmd
    monkeypatch.setattr(chain, "_check_cmd", lambda draft, cmd, unsandboxed=False: real(draft, cmd, True))


@pytest.mark.parametrize("job", bench.jobs(), ids=lambda j: j.name)
def test_grader(job, trusted):
    assert chain.run_checks(RIGHT[job.name], job.checks, unsandboxed=True) == []
    assert job.grade(RIGHT[job.name]) == 1.0
    assert job.grade("```\n" + RIGHT[job.name] + "\n```") == 1.0
    assert job.grade("") == 0.0
    assert job.grade("I could not do it.") == 0.0


def test_model_code_is_never_run_without_a_sandbox(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(chain, "_sandbox", lambda workdir: None)
    left = tmp_path / "ran"
    with pytest.raises(chain.CheckBroken, match="no sandbox"):
        bench._python(f"open({str(left)!r}, 'w').close()", "True")
    calls = []
    code, out = bench_with(monkeypatch, tmp_path, lambda m, *a: calls.append(m))
    assert code == 2 and not calls and not out.exists() and not left.exists()
    assert "no sandbox" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32" or chain._sandbox("/tmp") is None, reason="no usable sandbox here")
def test_the_grader_cannot_read_outside_its_folder_or_use_the_network(tmp_path, monkeypatch, trusted):
    (tmp_path / "id").write_text("s3cret")
    with socket.create_server(("127.0.0.1", 0)) as srv:
        code = ("import os, socket\ndef reads(p):\n    return bool(open(p).read())\n"
                f"def dials():\n    socket.create_connection(('127.0.0.1', {srv.getsockname()[1]}), 2)\n    return True\n"
                "def writes(p):\n    open(p, 'w').close()\n    return True\n")
        tests = [f"reads({str(tmp_path / 'id')!r})", f"reads({bench.__file__!r})", "dials()",
                 f"writes({str(tmp_path / 'out')!r})"]
        assert [bench._python(code, t) for t in tests] == [0.0] * 4
        assert bench._python(code, "reads(__file__)") == 1.0  # it does run
        assert not (tmp_path / "out").exists()
        monkeypatch.setattr(chain, "_sandbox", lambda workdir: None)
        assert [bench._python(code, t) for t in tests] == [1.0] * 4  # the control: only the sandbox stops them


def bench_with(monkeypatch, tmp_path, runner):
    price = {"input": 1, "output": 1, "cache_read": 1, "cache_write_5m": 1, "cache_write_1h": 1}
    board = chain.Board([{"model": f"claude-{r.family}-9", "bands": [price]} for r in chain.RANKS])
    monkeypatch.setattr(chain, "load_board", lambda: board)
    monkeypatch.setattr(chain, "Caller", lambda b, _real=chain.Caller: _real(b, runner))
    out = tmp_path / "b.json"
    monkeypatch.setattr(sys, "argv", ["run.py", "--out", str(out), "--no-trckr"])
    return bench_run.main(), out


def test_a_signed_out_client_stops_the_bench_and_is_not_graded(monkeypatch, tmp_path, capsys, trusted):
    monkeypatch.setattr(chain, "_sandbox", lambda workdir, _real=chain._sandbox: _real(workdir) or [])
    calls = []
    code, out = bench_with(monkeypatch, tmp_path, lambda m, s, p, n, usd: calls.append(m) or chain.Reply(
        error="Failed to authenticate: run claude auth login"))
    assert code == 2 and len(calls) == 2 and not out.exists()
    said = capsys.readouterr()
    assert "Failed to authenticate" in said.err and "0.00" not in said.out


def test_a_wrong_answer_is_graded_not_skipped(monkeypatch, tmp_path):
    monkeypatch.setattr(chain, "_sandbox", lambda workdir: [])
    monkeypatch.setattr(chain, "_check_cmd", lambda draft, cmd, unsandboxed=False: "")
    code, out = bench_with(monkeypatch, tmp_path, lambda m, s, p, n, usd: chain.Reply(
        "VERDICT: CHANGES\nREASON: x\n=== ANSWER ===\n{}", "", [chain.Usage(m, 10, 0, 0, 0, 5)]))
    assert code == 0 and len(json.loads(out.read_text())["rows"]) == len(bench.jobs())
