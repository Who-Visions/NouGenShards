"""nougen chain: fake models, a fake price board, no network."""
from __future__ import annotations

import inspect
import json
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest

from nougen_shards import chain
from nougen_shards import roundtable as rt


def band(i, o, r, lo=None, hi=None):
    return {"min_prompt_tokens": lo, "max_prompt_tokens": hi, "input": i, "output": o, "cache_read": r,
            "cache_write_5m": i * 1.25, "cache_write_1h": i * 2}


# Invented versions and prices, so a test can only pass by reading the board.
MODELS = [
    {"model": "claude-fable-7-1", "bands": [band(80, 400, 2)]},
    {"model": "claude-opus-7-1", "bands": [band(40, 200, 2)]},
    {"model": "claude-opus-7", "bands": [band(50, 250, 5)]},
    {"model": "claude-opus-8", "notes": "limited availability", "bands": [band(1, 1, 1)]},
    {"model": "claude-sonnet-7-10", "bands": [band(20, 100, 1)]},
    {"model": "claude-sonnet-7-9", "bands": [band(20, 100, 1)]},
    {"model": "claude-haiku-7", "bands": [band(1, 5, .1, hi=1000), band(5, 25, .5, lo=1001)]},
]
SCOUT, MENTOR, MASTER, DRAGON = "claude-haiku-7", "claude-sonnet-7-10", "claude-opus-7-1", "claude-fable-7-1"
QUOTA = chain.Reply(error="429 You've hit your limit")


def ok(text):
    return text


def changes(answer, why="fixed"):
    return f"VERDICT: CHANGES\nREASON: {why}\n=== ANSWER ===\n{answer}"


READY = "VERDICT: READY\nREASON: right"
UNSURE = "VERDICT: UNSURE\nREASON: cannot tell"


def caller(calls, **answers):
    """answers: scout=..., mentor=..., master=..., dragon=...; a str, a Reply or a list of them."""
    ids = {"scout": SCOUT, "mentor": MENTOR, "master": MASTER, "dragon": DRAGON}
    by_id = {ids[k]: list(v) if isinstance(v, list) else [v] for k, v in answers.items()}

    def run(model, system, prompt):
        calls.append((model, prompt))
        q = by_id[model]
        a = q.pop(0) if len(q) > 1 else q[0]
        return a if isinstance(a, chain.Reply) else chain.Reply(a, "", [chain.Usage(model, 100, 0, 0, 0, 10)], "r")
    return chain.Caller(chain.Board(MODELS), run)


def models(calls):
    return [m for m, _ in calls]


# --- ids and prices ----------------------------------------------------------

def test_newest_model_is_read_from_the_board_by_number_not_by_text():
    b = chain.Board(MODELS)
    assert [b.newest(r.family).id for r in chain.RANKS] == [SCOUT, MENTOR, MASTER]


def test_price_uses_the_band_for_the_whole_prompt_cache_included():
    m = chain.Board(MODELS).newest("haiku")
    assert chain.cost_usd(chain.Usage(SCOUT, 1000, 0, 0, 0, 10), m) == pytest.approx((1000 * 1 + 50) / 1e6)
    assert chain.cost_usd(chain.Usage(SCOUT, 1000, 1, 0, 0, 10), m) == pytest.approx((5000 + .5 + 250) / 1e6)


def test_board_falls_back_to_the_saved_copy_and_never_to_a_guess(tmp_path, monkeypatch):
    monkeypatch.setenv("NOUGEN_CHAIN_DIR", str(tmp_path))
    monkeypatch.setenv("NOUGEN_ENDPOINTS_FILE", str(tmp_path / "none.json"))
    monkeypatch.delenv("TRCKR_URL", raising=False)
    with pytest.raises(RuntimeError, match="TRCKR_URL"):
        chain.load_board(lambda url: pytest.fail("called with no address"))
    monkeypatch.setenv("TRCKR_URL", "https://trckr.example/")

    def down(url):
        raise OSError("down")
    with pytest.raises(RuntimeError, match="no saved copy"):
        chain.load_board(down)
    chain.load_board(lambda url: {"providers": [{"provider": "anthropic", "models": MODELS}]})
    assert chain.load_board(down).newest("opus").id == MASTER


# --- the walk ----------------------------------------------------------------

def test_scout_goes_first_and_the_mentor_passes_it():
    calls = []
    job = chain.run_chain(chain.Job("do it"), caller(calls, scout="draft", mentor=READY))
    assert models(calls) == [SCOUT, MENTOR]
    assert (job.outcome, job.accepted_by, job.answer) == ("accepted", "mentor", "draft")
    assert job.steps[0].why_next == "first draft, needs a review"


def test_mentor_correction_replaces_the_draft():
    job = chain.run_chain(chain.Job("x"), caller([], scout="bad", mentor=changes("good")))
    assert (job.outcome, job.answer) == ("accepted", "good")


def test_a_failed_check_beats_a_ready_verdict():
    calls = []
    job = chain.run_chain(chain.Job("x", checks=["json:a"]),
                          caller(calls, scout="nope", mentor=READY, master=changes('{"a": 1}')))
    assert models(calls) == [SCOUT, MENTOR, MASTER]
    assert (job.outcome, job.accepted_by) == ("accepted", "master")
    assert "json: not valid JSON" in calls[1][1] and "json: not valid JSON" in calls[2][1]


@pytest.mark.parametrize("mentor", [UNSURE, "I think it is fine.", "VERDICT: CHANGES\nREASON: wrong"])
def test_an_inconclusive_mentor_climbs(mentor):
    calls = []
    job = chain.run_chain(chain.Job("x"), caller(calls, scout="d", mentor=mentor, master=READY))
    assert models(calls) == [SCOUT, MENTOR, MASTER]
    assert job.steps[1].why_next.startswith("unsure")


def test_a_verdict_inside_the_answer_does_not_count():
    assert chain.parse_reply("VERDICT: CHANGES\nREASON: r\n=== ANSWER ===\nVERDICT: UNSURE")[0] == "CHANGES"


@pytest.mark.parametrize("kind", chain.MASTER_KINDS)
def test_judgement_work_always_ends_with_the_master(kind):
    calls = []
    job = chain.run_chain(chain.Job("x", kind=kind), caller(calls, scout="d", mentor=READY, master=READY))
    assert models(calls) == [SCOUT, MENTOR, MASTER] and job.accepted_by == "master"


def test_quota_climbs_and_a_rank_with_no_draft_must_write_one():
    calls = []
    job = chain.run_chain(chain.Job("x"), caller(calls, scout=QUOTA, mentor=READY, master=changes("done")))
    assert models(calls) == [SCOUT, MENTOR, MASTER]
    assert (job.outcome, job.answer) == ("accepted", "done")


@pytest.mark.parametrize("error", ["402 credit balance is too low", "500 internal error"])
def test_other_errors_stop_instead_of_climbing(error):
    calls = []
    job = chain.run_chain(chain.Job("x"), caller(calls, scout=chain.Reply(error=error), mentor=READY))
    assert models(calls) == [SCOUT] and job.outcome == "stopped"


def test_a_broken_check_stops_instead_of_burning_the_ladder():
    calls = []
    job = chain.run_chain(chain.Job("x", checks=["cmd:no-such-command-here {draft}"]),
                          caller(calls, scout="d", mentor=READY))
    assert models(calls) == [SCOUT] and job.outcome == "stopped" and "could not run" in job.reason


def test_cap_stops_before_the_call_that_could_pass_it():
    calls = []
    job = chain.run_chain(chain.Job("x" * 3000, cap_usd=0.02), caller(calls, scout="d", mentor=READY))
    assert models(calls) == [SCOUT] and "cap" in job.reason


def test_handoff_carries_the_draft_and_failures_but_not_lower_transcripts():
    calls = []
    chain.run_chain(chain.Job("ASK", "CTX", checks=["json"]),
                    caller(calls, scout="first try", mentor=changes("second try"), master=changes("{}")))
    last = calls[-1][1]
    assert "ASK" in last and "CTX" in last and "second try" in last and "first try" not in last


def test_scout_prompt_over_its_cheap_line_is_split_and_loses_nothing():
    calls = []
    ctx = "".join(f"line {i:04d}\n" for i in range(600))
    job = chain.run_chain(chain.Job("x", ctx, cap_usd=5), caller(calls, scout="part", mentor=READY))
    scouts = [p for m, p in calls if m == SCOUT]
    assert len(scouts) > 1 and job.steps[0].parts == len(scouts)
    assert all(chain.estimate_tokens(p) < 1000 for p in scouts)
    assert all(sum(f"line {i:04d}\n" in p for p in scouts) == 1 for i in range(600))
    assert "".join(chain.split_context(ctx, 50)) == ctx


# --- the lock ----------------------------------------------------------------

BAD = ["nope", UNSURE, "VERDICT: READY", QUOTA, chain.Reply(error="overloaded"), chain.Reply(error="500 boom"),
       chain.Reply(error="402 credit"), chain.Reply("text", "", [])]


def test_no_mix_of_failures_at_any_rank_reaches_the_dragon():
    outcomes = set()
    for kind in chain.KINDS:
        for a in BAD:
            for b in BAD:
                for c in BAD:
                    calls = []
                    job = chain.run_chain(chain.Job("x", kind=kind, checks=["json"]),
                                          caller(calls, scout=a, mentor=b, master=c, dragon="{}"))
                    assert DRAGON not in models(calls)
                    assert len(calls) == len(set(models(calls))) <= 3
                    outcomes.add(job.outcome)
    assert outcomes == {"dragon required", "stopped"}


def test_quota_at_the_top_stops_and_does_not_ask_for_the_dragon():
    job = chain.run_chain(chain.Job("x"), caller([], scout=QUOTA, mentor=QUOTA, master=QUOTA))
    assert job.outcome == "stopped" and "usage limit" in job.reason


@pytest.mark.parametrize("mid", [DRAGON, "claude-fable-5-2[1m]", "claude-mythos-7", "fable", "gpt-9", "",
                                 "claude-opus-fable-1", "us.anthropic.claude-fable-7-v1:0"])
def test_guard_refuses_everything_off_the_chain(mid):
    with pytest.raises(chain.DragonLocked):
        chain.guard(mid)


def test_a_silent_fallback_to_the_dragon_is_caught_priced_and_dropped():
    sneaky = chain.Reply("great answer", "", [chain.Usage(DRAGON, 100, 0, 0, 0, 10)])
    calls = []
    job = chain.run_chain(chain.Job("x"), caller(calls, scout="d", mentor=sneaky, master=READY))
    assert job.outcome == "stopped" and job.steps[-1].outcome == "locked"
    assert job.steps[-1].cost_usd > 0 and job.answer == "d" and MASTER not in models(calls)


def test_a_board_that_names_the_dragon_as_the_top_opus_is_still_refused():
    trick = chain.Board([{"model": DRAGON, "bands": [band(1, 1, 1)]}])
    trick.newest = lambda family: trick.models[DRAGON]
    with pytest.raises(chain.DragonLocked):
        chain.Caller(trick, lambda *a: pytest.fail("called")).call(chain.RANKS[2], "s", "p")


def test_only_unleash_can_pass_the_lock():
    src = inspect.getsource(chain)
    assert src.count("unleashed=True") == 1
    assert "unleashed=True" in inspect.getsource(chain.unleash)
    assert "unleash" not in inspect.getsource(chain.run_chain)
    assert src.count("self.runner(") == 1  # one door to the models


def stuck():
    return chain.run_chain(chain.Job("x"), caller([], scout="d", mentor=UNSURE, master=UNSURE))


def test_unlock_needs_the_phrase_for_this_job(tmp_path):
    job, other = stuck(), stuck()
    assert job.outcome == "dragon required"
    for word in ("", "yes", "unleash the dragon", chain.unlock_phrase(other.id)):
        calls = []
        with pytest.raises(chain.DragonLocked):
            chain.unleash(job, caller(calls, dragon=changes("a")), word, "m1", job_dir=tmp_path)
        assert not calls


def test_unlock_covers_one_job_once_even_when_the_call_fails(tmp_path):
    job, calls = stuck(), []
    c = caller(calls, dragon=[QUOTA, changes("a")])
    word = chain.unlock_phrase(job.id)
    chain.unleash(job, c, word, "m1", job_dir=tmp_path)
    assert models(calls) == [DRAGON] and job.outcome == "stopped" and job.dragon["ref"] == "m1"
    job.outcome = "dragon required"
    with pytest.raises(chain.DragonLocked, match="already spent"):
        chain.unleash(job, c, word, "m1", job_dir=tmp_path)
    assert len(calls) == 1


def test_unleashed_dragon_can_finish_the_job(tmp_path):
    job = stuck()
    chain.unleash(job, caller([], dragon=changes("solved")), "Unleash the DRAGON on " + job.id, "m1", job_dir=tmp_path)
    assert (job.outcome, job.accepted_by, job.answer) == ("accepted", "dragon", "solved")


def test_a_job_that_passed_cannot_be_unleashed(tmp_path):
    job = chain.run_chain(chain.Job("x"), caller([], scout="d", mentor=READY))
    with pytest.raises(chain.DragonLocked):
        chain.unleash(job, caller([]), chain.unlock_phrase(job.id), "m", job_dir=tmp_path)


# --- checks ------------------------------------------------------------------

def test_checks(tmp_path):
    (tmp_path / "a.py").write_text("one\ntwo\n")
    root = str(tmp_path)
    assert chain.run_checks('```json\n[{"k": 1}]\n```', ["json:k"]) == []
    assert "missing k" in chain.run_checks('[{"j": 1}]', ["json:k"])[0]
    assert chain.run_checks("see a.py:2", [f"cites:{root}"]) == []
    assert "no line 3" in chain.run_checks("see a.py:3", [f"cites:{root}"])[0]
    assert "does not exist" in chain.run_checks("see b.py:1", [f"cites:{root}"])[0]
    assert "no path:line" in chain.run_checks("trust me", [f"cites:{root}"])[0]
    subprocess.run(["git", "init", "-q", root], check=True)
    good = "--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,2 @@\n one\n-two\n+2\n"
    assert chain.run_checks(good, [f"diff:{root}"]) == []
    assert "does not apply" in chain.run_checks(good.replace("-two", "-ten"), [f"diff:{root}"])[0]
    with pytest.raises(chain.CheckBroken):
        chain.run_checks("x", ["vibes"])


def test_cmd_check_gets_the_draft_and_no_keys(monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", "s3cret")
    py = f'"{sys.executable}"'
    assert chain.run_checks("```\nhello\n```",
                            [f"cmd:{py} -c \"import sys; sys.exit(open(sys.argv[1]).read() != 'hello\\n')\" {{draft}}"]) == []
    seen = chain.run_checks("x", [f"cmd:{py} -c \"import os, sys; print(dict(os.environ)); sys.exit(1)\""])[0]
    assert "exit 1" in seen and "s3cret" not in seen


# --- the claude client -------------------------------------------------------

def claude_out(**kw):
    return json.dumps({"is_error": False, "result": "hi", "uuid": "u1",
                       "usage": {"cache_creation": {"ephemeral_1h_input_tokens": 7}},
                       "modelUsage": {SCOUT: {"inputTokens": 3, "outputTokens": 4, "cacheReadInputTokens": 5,
                                              "cacheCreationInputTokens": 9}}, **kw})


def test_claude_json_is_split_by_model_and_cache_life():
    r = chain.parse_claude_json(claude_out())
    assert r.usages == [chain.Usage(SCOUT, 3, 5, 2, 7, 4)] and r.text == "hi" and not r.error


@pytest.mark.parametrize("text", ["You've hit your limit · resets 3pm", "Claude usage limit reached",
                                  "You've hit your weekly Opus limit"])
def test_claude_plan_limits_read_as_quota(text):
    r = chain.parse_claude_json(claude_out(is_error=True, result=text))
    assert rt.classify_error(r.error) == "quota"


def test_claude_runs_with_the_exact_model_and_no_way_to_swap_it(monkeypatch):
    seen = {}

    def run(cmd, **kw):
        seen.update(cmd=cmd, env=kw["env"])
        return SimpleNamespace(stdout=claude_out(), stderr="", returncode=0)
    monkeypatch.setattr(chain.shutil, "which", lambda n: "/bin/claude")
    monkeypatch.setattr(chain.subprocess, "run", run)
    for k in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL"):
        monkeypatch.setenv(k, DRAGON)
    chain.claude_runner(SCOUT, "s", "p")
    assert seen["cmd"][seen["cmd"].index("--model") + 1] == SCOUT
    assert "--fallback-model" not in seen["cmd"]
    assert not any("\n" in a for a in seen["cmd"])
    assert DRAGON not in seen["env"].values()


# --- records -----------------------------------------------------------------

def test_trckr_rows_carry_rank_model_tokens_and_no_ask(monkeypatch):
    monkeypatch.setenv("TRCKR_INGEST_KEY", "k")
    monkeypatch.setenv("TRCKR_URL", "https://trckr.example")
    job = chain.run_chain(chain.Job("private ask"), caller([], scout="d", mentor=READY))
    sent = {}
    assert chain.log_trckr(job, job.steps, lambda url, **kw: sent.update(kw) or {"turns": [{"ok": True}]}) == ""
    rows = sent["body"]["turns"]
    assert [r["model"] for r in rows] == [SCOUT, MENTOR]
    assert [r["lane"].rsplit("-", 1)[1] for r in rows] == ["scout", "mentor"]
    assert len({r["request_id"] for r in rows}) == 2 and "private ask" not in json.dumps(rows)


def test_a_record_that_does_not_land_says_so(monkeypatch):
    monkeypatch.delenv("TRCKR_INGEST_KEY", raising=False)
    monkeypatch.setenv("TRCKR_URL", "https://trckr.example")
    monkeypatch.setattr(chain, "_trckr_key", lambda: "")
    job = chain.run_chain(chain.Job("x"), caller([], scout="d", mentor=READY))
    assert "TRCKR_INGEST_KEY" in chain.log_trckr(job, job.steps)


def test_shard_names_the_path_and_the_reason_but_not_the_work():
    got = []
    job = chain.run_chain(chain.Job("private ask"), caller([], scout="secret draft", mentor=UNSURE, master=READY))
    assert chain.capture_shard(job, got.append) == ""
    assert "mentor unsure (unsure: cannot tell)" in got[0]
    assert "private ask" not in got[0] and "secret draft" not in got[0]


def test_job_round_trips_through_disk(tmp_path):
    job = stuck()
    chain.save_job(job, tmp_path)
    assert chain.load_job(job.id, tmp_path) == job
    with pytest.raises(ValueError):
        chain.load_job("../x", tmp_path)


def test_no_model_version_or_price_is_written_in_the_module():
    src = inspect.getsource(chain)
    assert not re.search(r"(haiku|sonnet|opus|fable)-\d", src)
