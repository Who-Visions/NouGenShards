"""nougen chain: fake models, a fake price board, no network."""
from __future__ import annotations

import inspect
import json
import os
import re
import subprocess
import sys
from pathlib import Path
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

    def run(model, system, prompt, max_output, budget):
        calls.append((model, prompt))
        q = by_id[model]
        a = q.pop(0) if len(q) > 1 else q[0]
        return a if isinstance(a, chain.Reply) else chain.Reply(a, "", [chain.Usage(model, 100, 0, 0, 0, 10)], "r")
    return chain.Caller(chain.Board(MODELS), run)


def job_of(ask="x", context="", **kw):
    return chain.Job(ask, context, **{"cap_usd": 50.0, "unsandboxed_checks": True, **kw})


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
    job = chain.run_chain(job_of("do it"), caller(calls, scout="draft", mentor=READY))
    assert models(calls) == [SCOUT, MENTOR]
    assert (job.outcome, job.accepted_by, job.answer) == ("accepted", "mentor", "draft")
    assert job.steps[0].why_next == "first draft, needs a review"


def test_mentor_correction_replaces_the_draft():
    job = chain.run_chain(job_of("x"), caller([], scout="bad", mentor=changes("good")))
    assert (job.outcome, job.answer) == ("accepted", "good")


def test_a_failed_check_beats_a_ready_verdict():
    calls = []
    job = chain.run_chain(job_of("x", checks=["json:a"]),
                          caller(calls, scout="nope", mentor=READY, master=changes('{"a": 1}')))
    assert models(calls) == [SCOUT, MENTOR, MASTER]
    assert (job.outcome, job.accepted_by) == ("accepted", "master")
    assert "json: not valid JSON" in calls[1][1] and "json: not valid JSON" in calls[2][1]


@pytest.mark.parametrize("mentor", [UNSURE, "I think it is fine.", "VERDICT: CHANGES\nREASON: wrong"])
def test_an_inconclusive_mentor_climbs(mentor):
    calls = []
    job = chain.run_chain(job_of("x"), caller(calls, scout="d", mentor=mentor, master=READY))
    assert models(calls) == [SCOUT, MENTOR, MASTER]
    assert job.steps[1].why_next.startswith("unsure")


def test_a_verdict_inside_the_answer_does_not_count():
    assert chain.parse_reply("VERDICT: CHANGES\nREASON: r\n=== ANSWER ===\nVERDICT: UNSURE")[0] == "CHANGES"


@pytest.mark.parametrize("kind", chain.MASTER_KINDS)
def test_judgement_work_goes_straight_to_the_master(kind):
    calls = []
    job = chain.run_chain(job_of("x", kind=kind), caller(calls, scout="d", mentor=READY, master="answer"))
    assert models(calls) == [MASTER]
    assert (job.route, job.accepted_by, job.answer) == ("judgement", "master", "answer")


def test_the_master_gets_one_try_at_a_failed_check_then_it_is_the_dragons():
    calls = []
    job = chain.run_chain(job_of("x", kind="audit", checks=["json"]), caller(calls, master=["nope", changes("[1]")]))
    assert models(calls) == [MASTER, MASTER] and (job.outcome, job.answer) == ("accepted", "[1]")
    assert "json: not valid JSON" in calls[1][1]
    calls.clear()
    job = chain.run_chain(job_of("x", kind="audit", checks=["json"]), caller(calls, master="nope"))
    assert models(calls) == [MASTER, MASTER] and job.outcome == "dragon required"


def test_the_mentor_gets_one_try_at_its_own_failed_check_before_the_master():
    calls = []
    job = chain.run_chain(job_of("x", checks=["json"]),
                          caller(calls, scout="a", mentor=[changes("b"), changes("[1]")], master=READY))
    assert models(calls) == [SCOUT, MENTOR, MENTOR] and (job.accepted_by, job.answer) == ("mentor", "[1]")
    calls.clear()
    job = chain.run_chain(job_of("x", checks=["json"]),
                          caller(calls, scout="a", mentor=changes("b"), master=changes("[2]")))
    assert models(calls) == [SCOUT, MENTOR, MENTOR, MASTER] and job.accepted_by == "master"


def test_words_around_the_only_code_block_are_dropped_when_that_is_what_failed():
    wordy = "Here it is:\n```json\n[1]\n```\nThat covers it."
    calls = []
    job = chain.run_chain(job_of("x", checks=["json"]), caller(calls, scout=wordy, mentor=READY))
    assert models(calls) == [SCOUT, MENTOR] and job.answer == "[1]\n"
    kept = chain.run_chain(job_of("x"), caller([], scout=wordy, mentor=READY))
    assert kept.answer == wordy  # no check failed, so the words may be the point
    two = "```\n[1]\n```\nor\n```\n[2]\n```"
    assert chain.only_block(two) == "" and chain.only_block("no code") == ""


@pytest.mark.parametrize("extra", [[], ["cmd:exit 0"]])
def test_a_failed_citation_is_not_hidden_by_keeping_only_a_code_block(extra, tmp_path):
    (tmp_path / "a.py").write_text("one\ntwo\n")
    bad = "Report. CRITICAL: data loss at a.py:99.\n```\nseen at a.py:1\n```\nDo not ship."
    checks = [f"cites:{tmp_path}", *extra]
    assert chain.run_checks(chain.only_block(bad), checks, unsandboxed=True) == []  # the block alone would pass
    job = chain.run_chain(job_of("x", kind="audit", checks=checks), caller([], master=bad))
    assert job.outcome == "dragon required" and job.answer == bad and "no line 99" in job.failures[0]


@pytest.mark.parametrize("family", ["haiku", "sonnet", "opus"])
def test_a_rank_the_board_lacks_is_found_before_any_paid_call(family):
    calls = []
    c = caller(calls, scout="ROUTE: JUDGEMENT", mentor="x", master="x")
    c.board = chain.Board([m for m in MODELS if family not in m["model"]])
    with pytest.raises(RuntimeError, match=f"lists no {family}"):
        chain.run_chain(job_of("x", kind=chain.AUTO), c)
    assert calls == []


# --- a build: the master plans, the mentor builds, the scout tests -----------

def test_a_build_is_planned_once_and_built_by_the_mentor():
    calls = []
    job = chain.run_chain(job_of("ASK", "CTX", kind="build", checks=["json"]),
                          caller(calls, scout="unused", mentor="[1]", master="THE PLAN"))
    assert models(calls) == [MASTER, MENTOR]
    assert "CTX" in calls[0][1] and "THE PLAN" in calls[1][1] and "CTX" in calls[1][1]
    assert (job.outcome, job.accepted_by, job.answer, job.route) == ("accepted", "mentor", "[1]", "build")
    assert [s.outcome for s in job.steps] == ["plan", "build"]


def test_a_long_context_is_condensed_for_the_planner_but_the_builder_gets_it_all(monkeypatch):
    monkeypatch.setenv("NOUGEN_CHAIN_DIGEST_FROM", "10")
    calls, ctx = [], "a line of the context\n" * 20
    job = chain.run_chain(job_of("ASK", ctx, kind="build", checks=["json"]),
                          caller(calls, scout="DIGEST", mentor="[1]", master="PLAN"))
    assert models(calls) == [SCOUT, MASTER, MENTOR] and job.outcome == "accepted"
    assert "DIGEST" in calls[1][1] and ctx not in calls[1][1] and ctx in calls[2][1]
    calls.clear()
    chain.run_chain(job_of("ASK", ctx, kind="build", checks=["json"]),
                    caller(calls, scout=QUOTA, mentor="[1]", master="PLAN"))
    assert ctx in calls[1][1]  # no digest, so the planner reads it


def test_without_checks_the_scout_tests_the_build_and_its_text_is_never_the_answer():
    calls = []
    job = chain.run_chain(job_of("x", kind="build"), caller(calls, scout=READY, mentor="built", master="PLAN"))
    assert models(calls) == [MASTER, MENTOR, SCOUT] and (job.accepted_by, job.answer) == ("mentor", "built")
    calls.clear()
    job = chain.run_chain(job_of("x", kind="build"), caller(
        calls, scout=[changes("SCOUT TEXT", "part two is missing"), READY],
        mentor=["built", changes("built better")], master="PLAN"))
    assert models(calls) == [MASTER, MENTOR, SCOUT, MENTOR, SCOUT]
    assert "part two is missing" in calls[3][1] and "SCOUT TEXT" not in calls[3][1]
    assert job.answer == "built better"


def test_the_scout_tests_a_build_against_the_context_not_just_the_plan():
    calls = []
    chain.run_chain(job_of("ASK", "retries must be 7", kind="build"),
                    caller(calls, scout=READY, mentor="built", master="PLAN"))
    model, prompt = calls[-1]
    assert model == SCOUT and all(s in prompt for s in ("ASK", "retries must be 7", "PLAN", "built"))


@pytest.mark.parametrize("bad", [None, 0, -1])
def test_a_long_context_is_tested_in_parts_and_every_part_must_pass(bad, monkeypatch):
    monkeypatch.setenv("NOUGEN_CHAIN_DIGEST_FROM", "999999")
    ctx = "".join(f"line {i:04d}\n" for i in range(400))

    def run(replies):
        calls = []
        job = chain.run_chain(job_of("x", ctx, kind="build"),
                              caller(calls, scout=replies, mentor=["built", UNSURE], master=["PLAN", UNSURE]))
        return job, [p for m, p in calls if m == SCOUT]
    job, seen = run(READY)
    n = len(seen)
    assert n > 1 and job.accepted_by == "mentor" and job.steps[-1].parts == n
    assert all("PLAN" in p and "built" in p and chain.estimate_tokens(p) < 1000 for p in seen)
    assert all(sum(f"line {i:04d}\n" in p for p in seen) == 1 for i in range(400))
    if bad is not None:
        replies = [READY] * n
        replies[bad] = changes("", "line 0003 is ignored")
        job, _ = run(replies)
        assert job.outcome == "dragon required" and "line 0003 is ignored" in job.steps[2].why_next


def test_the_mentor_cannot_overrule_a_build_that_was_sent_back():
    calls = []
    job = chain.run_chain(job_of("x", kind="build"), caller(
        calls, scout=changes("", "wrong"), mentor=["built", READY], master=["PLAN", changes("right")]))
    assert models(calls) == [MASTER, MENTOR, SCOUT, MENTOR, SCOUT, MASTER]
    assert (job.accepted_by, job.answer) == ("master", "right")


def test_a_stuck_build_goes_back_to_the_master_then_to_the_dragon():
    calls = []
    job = chain.run_chain(job_of("x", kind="build", checks=["json"]),
                          caller(calls, mentor=["b", changes("c")], master=["PLAN", changes("[1]")]))
    assert models(calls) == [MASTER, MENTOR, MENTOR, MASTER] and job.accepted_by == "master"
    assert "PLAN" in calls[-1][1]
    job = chain.run_chain(job_of("x", kind="build", checks=["json"]),
                          caller([], mentor="b", master=["PLAN", UNSURE]))
    assert job.outcome == "dragon required"


@pytest.mark.parametrize("plan", [QUOTA, "", chain.Reply(error="500 boom")])
def test_a_build_with_no_plan_stops(plan):
    calls = []
    job = chain.run_chain(job_of("x", kind="build"), caller(calls, mentor="b", master=plan))
    assert models(calls) == [MASTER] and job.outcome == "stopped"


# --- the dispatcher ----------------------------------------------------------

@pytest.mark.parametrize("said,route", [
    ("ROUTE: SMALL", "small"), ("**ROUTE:** build", "build"), ("ROUTE: JUDGEMENT", "judgement"),
    ("SMALL", "judgement"), ("", "judgement"), ("ROUTE: SMALL\nROUTE: BUILD", "judgement"),
    ("ROUTE: DRAGON", "judgement"), (QUOTA, "judgement")])
def test_the_scout_picks_the_route_and_doubt_goes_to_the_master(said, route):
    calls = []
    job = chain.run_chain(job_of("ASK", "c" * 9000, kind="auto"),
                          caller(calls, scout=[said, "d", READY], mentor=READY, master="m"))
    assert job.route == route and job.steps[0].rank == "scout"
    assert models(calls)[1] == (SCOUT if route == "small" else MASTER)
    assert "c" * (chain.DISPATCH_PEEK_CHARS + 1) not in calls[0][1] and "9,000 characters" in calls[0][1]


def test_a_kind_that_is_named_is_not_dispatched_and_an_unknown_one_is_refused():
    calls = []
    chain.run_chain(job_of("x", kind="draft"), caller(calls, scout="d", mentor=READY))
    assert calls[0][1] == chain._ask_block("x", "")
    with pytest.raises(ValueError, match="unknown kind"):
        chain.run_chain(job_of("x", kind="dragon"), caller(calls))


def test_quota_climbs_and_a_rank_with_no_draft_must_write_one():
    calls = []
    job = chain.run_chain(job_of("x"), caller(calls, scout=QUOTA, mentor=READY, master=changes("done")))
    assert models(calls) == [SCOUT, MENTOR, MASTER]
    assert (job.outcome, job.answer) == ("accepted", "done")


@pytest.mark.parametrize("error", ["402 credit balance is too low", "500 internal error"])
def test_other_errors_stop_instead_of_climbing(error):
    calls = []
    job = chain.run_chain(job_of("x"), caller(calls, scout=chain.Reply(error=error), mentor=READY))
    assert models(calls) == [SCOUT] and job.outcome == "stopped"


def test_a_broken_check_stops_instead_of_burning_the_ladder():
    calls = []
    job = chain.run_chain(job_of("x", checks=["cmd:no-such-command-here {draft}"]),
                          caller(calls, scout="d", mentor=READY))
    assert models(calls) == [SCOUT] and job.outcome == "stopped" and "could not run" in job.reason


def test_cap_covers_the_most_the_model_may_write():
    b = chain.Board(MODELS)
    seen = []
    c = chain.Caller(b, lambda m, s, p, n, usd: seen.append(n) or chain.Reply("d", "", [chain.Usage(m, 1, 0, 0, 0, 1)]))
    c.call(chain.RANKS[2], "s", "p", 1.0)
    size = len("sp") + chain.CLIENT_OVERHEAD_TOKENS
    assert seen[0] * 200 / 1e6 + size * 80 / 1e6 <= 1.0  # 200 out and 80 for a one-hour cache write
    with pytest.raises(chain.OverCap):
        c.call(chain.RANKS[2], "s", "p", 0.2)
    c.call(chain.RANKS[2], "s", "p", 1000)
    assert len(seen) == 2 and seen[1] == chain.MAX_OUTPUT_TOKENS


def test_one_large_answer_cannot_push_the_job_past_its_cap():
    calls, big = [], chain.Reply("d", "", [chain.Usage(SCOUT, 100, 0, 0, 0, 30_000)])
    job = chain.run_chain(job_of(cap_usd=0.2), caller(calls, scout=big, mentor=READY))
    assert models(calls) == [SCOUT] and job.outcome == "stopped" and "cap" in job.reason
    assert job.spent_usd <= 0.2


@pytest.mark.parametrize("text", ["hello world " * 50, "\u4f60\u597d\u4e16\u754c" * 50, "\U0001f600" * 50])
def test_size_bounds_hold_for_any_script(text):
    assert chain.most_tokens(text) == len(text.encode()) >= chain.estimate_tokens(text)
    if not text.isascii():
        assert chain.estimate_tokens(text) >= 3 * len(text)
    parts = chain.split_context(text, 40)
    assert "".join(parts) == text and max(map(chain.estimate_tokens, parts)) <= 40


def test_a_call_that_timed_out_counts_as_the_whole_budget():
    job = chain.run_chain(job_of(cap_usd=2.0), caller([], scout=chain.Reply(error="timeout", maybe_billed=True)))
    assert job.outcome == "stopped" and job.spent_usd == 2.0


def test_split_parts_share_one_cap():
    calls = []

    def writes_all_it_may(model, system, prompt, max_output, budget):
        calls.append(model)
        return chain.Reply("d", "", [chain.Usage(model, 100, 0, 0, 0, min(8_000, max_output))])
    c = chain.Caller(chain.Board(MODELS), writes_all_it_may)
    chain.run_chain(job_of("x", "line\n" * 12000), c)
    parts = calls.count(SCOUT)
    calls.clear()
    job = chain.run_chain(job_of("x", "line\n" * 12000, cap_usd=0.15), c)
    assert 1 < len(calls) < parts and job.outcome == "stopped" and "cap" in job.reason
    assert job.spent_usd <= 0.15


@pytest.mark.parametrize("usd", [0, -1, float("nan"), float("inf")])
def test_a_cap_must_be_a_real_amount(usd, tmp_path):
    with pytest.raises(ValueError):
        job_of(cap_usd=usd)
    with pytest.raises(ValueError):
        chain.unleash(stuck(), caller([]), job_dir=tmp_path, cap_usd=usd, ask=lambda *a: pytest.fail("asked"))


def test_handoff_carries_the_draft_and_failures_but_not_lower_transcripts():
    calls = []
    chain.run_chain(job_of("ASK", "CTX", checks=["json"]),
                    caller(calls, scout="first try", mentor=changes("second try"), master=changes("{}")))
    last = calls[-1][1]
    assert "ASK" in last and "CTX" in last and "second try" in last and "first try" not in last


def test_scout_prompt_over_its_cheap_line_is_split_and_loses_nothing():
    calls = []
    ctx = "".join(f"line {i:04d}\n" for i in range(600))
    job = chain.run_chain(job_of("x", ctx), caller(calls, scout="part", mentor=READY))
    scouts = [p for m, p in calls if m == SCOUT]
    assert len(scouts) > 1 and job.steps[0].parts == len(scouts)
    assert all(chain.estimate_tokens(p) < 1000 for p in scouts)
    assert all(sum(f"line {i:04d}\n" in p for p in scouts) == 1 for i in range(600))
    assert "".join(chain.split_context(ctx, 50)) == ctx


# --- the lock ----------------------------------------------------------------

BAD = ["nope", UNSURE, "VERDICT: READY", QUOTA, chain.Reply(error="overloaded"), chain.Reply(error="500 boom"),
       chain.Reply(error="402 credit"), chain.Reply("text", "", [])]


@pytest.mark.parametrize("said", ["", "ROUTE: SMALL", "ROUTE: BUILD", "ROUTE: DRAGON"])
@pytest.mark.parametrize("checks", [["json"], []])
def test_no_mix_of_failures_on_any_route_reaches_the_dragon(said, checks, monkeypatch):
    monkeypatch.setenv("NOUGEN_CHAIN_DIGEST_FROM", "0")
    outcomes = set()
    for kind in [chain.AUTO] if said else [k for k in chain.KINDS if k != chain.AUTO]:
        for a in BAD:
            for b in BAD:
                for c in BAD:
                    calls = []
                    job = chain.run_chain(job_of("x", "ctx", kind=kind, checks=checks),
                                          caller(calls, scout=[said, a] if said else a, mentor=b, master=c,
                                                 dragon="{}"))
                    asked = models(calls)
                    assert DRAGON not in asked and len(asked) <= 8
                    assert asked.count(MENTOR) <= 2 and asked.count(MASTER) <= 2
                    outcomes.add(job.outcome)
    assert {"dragon required", "stopped"} <= outcomes
    assert not checks or "accepted" not in outcomes


def test_quota_at_the_top_stops_and_does_not_ask_for_the_dragon():
    job = chain.run_chain(job_of("x"), caller([], scout=QUOTA, mentor=QUOTA, master=QUOTA))
    assert job.outcome == "stopped" and "usage limit" in job.reason


@pytest.mark.parametrize("mid", [DRAGON, "claude-fable-5-2[1m]", "claude-mythos-7", "fable", "gpt-9", "",
                                 "claude-opus-fable-1", "us.anthropic.claude-fable-7-v1:0"])
def test_guard_refuses_everything_off_the_chain(mid):
    with pytest.raises(chain.DragonLocked):
        chain.guard(mid)


def test_a_silent_fallback_to_the_dragon_is_caught_priced_and_dropped():
    sneaky = chain.Reply("great answer", "", [chain.Usage(DRAGON, 100, 0, 0, 0, 10)])
    calls = []
    job = chain.run_chain(job_of("x"), caller(calls, scout="d", mentor=sneaky, master=READY))
    assert job.outcome == "stopped" and job.steps[-1].outcome == "locked"
    assert job.steps[-1].cost_usd > 0 and job.answer == "d" and MASTER not in models(calls)


def test_a_board_that_names_the_dragon_as_the_top_opus_is_still_refused():
    trick = chain.Board([{"model": DRAGON, "bands": [band(1, 1, 1)]}])
    trick.newest = lambda family: trick.models[DRAGON]
    with pytest.raises(chain.DragonLocked):
        chain.Caller(trick, lambda *a: pytest.fail("called")).call(chain.RANKS[2], "s", "p", 1.0)


def test_only_unleash_can_pass_the_lock():
    src = inspect.getsource(chain)
    assert src.count("unleashed=True") == 1
    assert "unleashed=True" in inspect.getsource(chain.unleash)
    assert "unleash" not in inspect.getsource(chain.run_chain)
    assert src.count("self.runner(") == 1  # one door to the models


def stuck():
    return chain.run_chain(job_of("x"), caller([], scout="d", mentor=UNSURE, master=UNSURE))


def says(word):
    return lambda job, model, cap: word


def test_unlock_needs_the_phrase_for_this_job(tmp_path):
    job, other = stuck(), stuck()
    assert job.outcome == "dragon required"
    for word in ("", "yes", "unleash the dragon", chain.unlock_phrase(other.id)):
        calls = []
        with pytest.raises(chain.DragonLocked):
            chain.unleash(job, caller(calls, dragon=changes("a")), job_dir=tmp_path, ask=says(word))
        assert not calls


def test_nothing_unattended_can_unlock(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    calls = []
    with pytest.raises(chain.DragonLocked, match="terminal"):
        chain.unleash(stuck(), caller(calls, dragon=changes("a")), job_dir=tmp_path)
    assert not calls and not (tmp_path / "dragon.spent").exists()


def test_operator_sees_the_job_the_model_and_the_most_it_can_cost(monkeypatch, capsys):
    tty = SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(sys, "stdin", tty)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda _: "typed")
    job = job_of("Prove the lease is safe\x1b[2J")
    job.reason = "cannot\x1b]0;x\x07 tell"
    assert chain.ask_operator(job, chain.Board(MODELS).newest("fable"), 5) == "typed"
    shown = capsys.readouterr().err
    assert all(x in shown for x in (job.id, "Prove the lease is safe", DRAGON, "$5"))
    assert "\x1b" not in shown and "\x07" not in shown


def test_unlock_covers_one_job_once_even_when_the_call_fails(tmp_path):
    job, calls = stuck(), []
    c = caller(calls, dragon=[QUOTA, changes("a")])
    ask = says(chain.unlock_phrase(job.id))
    chain.unleash(job, c, job_dir=tmp_path, ask=ask)
    assert models(calls) == [DRAGON] and job.outcome == "stopped" and job.dragon["model"] == DRAGON
    job.outcome = "dragon required"
    with pytest.raises(chain.DragonLocked, match="already spent"):
        chain.unleash(job, c, job_dir=tmp_path, ask=ask)
    assert len(calls) == 1


def test_two_unlocks_at_once_make_one_call(tmp_path):
    job, calls = stuck(), []
    c = caller(calls, dragon=changes("a"))

    def second_gets_in_first(j, m, cap):
        (tmp_path / "dragon.spent").write_text("{}")
        return chain.unlock_phrase(j.id)
    with pytest.raises(chain.DragonLocked, match="already spent"):
        chain.unleash(job, c, job_dir=tmp_path, ask=second_gets_in_first)
    assert not calls


def test_unleashed_dragon_can_finish_the_job(tmp_path):
    job = stuck()
    chain.unleash(job, caller([], dragon=changes("solved")), job_dir=tmp_path,
                  ask=says("Unleash the DRAGON on " + job.id))
    assert (job.outcome, job.accepted_by, job.answer) == ("accepted", "dragon", "solved")


@pytest.mark.parametrize("reply", ["VERDICT: CHANGES\nREASON: wrong", "no shape at all", UNSURE])
def test_a_dragon_that_gives_no_answer_does_not_pass_the_old_draft(reply, tmp_path):
    job = stuck()
    chain.unleash(job, caller([], dragon=reply), job_dir=tmp_path, ask=says(chain.unlock_phrase(job.id)))
    assert (job.outcome, job.accepted_by) == ("stopped", "")


def test_a_job_that_passed_cannot_be_unleashed(tmp_path):
    job = chain.run_chain(job_of("x"), caller([], scout="d", mentor=READY))
    with pytest.raises(chain.DragonLocked):
        chain.unleash(job, caller([]), job_dir=tmp_path, ask=says(chain.unlock_phrase(job.id)))


# --- checks ------------------------------------------------------------------

def test_checks(tmp_path):
    (tmp_path / "a.py").write_text("one\ntwo\n")
    root = str(tmp_path)
    assert chain.run_checks('```json\n[{"k": 1}]\n```', ["json:k"]) == []
    assert "empty list" in chain.run_checks("[]", ["json:k"])[0] and chain.run_checks("[]", ["json"]) == []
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
                            [f"cmd:{py} -c \"import sys; sys.exit(open(sys.argv[1]).read() != 'hello\\n')\" {{draft}}"],
                            unsandboxed=True) == []
    seen = chain.run_checks("x", [f"cmd:{py} -c \"import os, sys; print(dict(os.environ)); sys.exit(1)\""],
                            unsandboxed=True)[0]
    assert "exit 1" in seen and "s3cret" not in seen


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX commands")
def test_cmd_check_survives_a_space_in_the_temp_path(tmp_path, monkeypatch):
    (tmp_path / "a b").mkdir()
    monkeypatch.setattr(chain.tempfile, "tempdir", str(tmp_path / "a b"))
    assert chain.run_checks("x", ["cmd:grep -q x {draft}"], unsandboxed=True) == []


def test_cmd_check_refuses_without_a_sandbox(monkeypatch):
    monkeypatch.setattr(chain.shutil, "which", lambda n: None)
    with pytest.raises(chain.CheckBroken, match="no sandbox"):
        chain.run_checks("x", ["cmd:true"])


needs_sandbox = pytest.mark.skipif(sys.platform == "win32" or chain._sandbox("/tmp") is None,
                                   reason="no usable sandbox here")


def open_and_boxed(cmd):
    """The same command without a sandbox (the control) and in it."""
    with pytest.MonkeyPatch.context() as m:
        m.setattr(chain, "_sandbox", lambda workdir: None)
        control = chain.run_checks("x", ["cmd:" + cmd], unsandboxed=True)
    # The flag is passed here too: it must not switch off a sandbox that works.
    return control, chain.run_checks("x", ["cmd:" + cmd], unsandboxed=True)


@needs_sandbox
def test_sandbox_blocks_the_network_and_writes_elsewhere(tmp_path):
    import socket
    assert chain.run_checks("x", ["cmd:echo ok > $TMPDIR/here && cat {draft}"]) == []
    assert chain.run_checks("x", [f"cmd:echo bad > {tmp_path}/out"]) and not (tmp_path / "out").exists()
    with socket.create_server(("127.0.0.1", 0)) as srv:
        go = f"import socket; socket.create_connection(('127.0.0.1', {srv.getsockname()[1]}), 2)"
        control, boxed = open_and_boxed(f'"{sys.executable}" -c "{go}"')
    assert control == [] and boxed


@needs_sandbox
@pytest.mark.parametrize("base", ["/tmp", "/var/tmp"])
def test_sandbox_reads_only_what_it_was_given(base, tmp_path, monkeypatch):
    """/var/tmp stands for any place outside home: nothing names it, so only an allowlist hides it."""
    import socket
    import tempfile
    (tmp_path / "helper.txt").write_text("needed")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent")
    assert chain.run_checks("x", ["cmd:grep -q needed helper.txt"]) == []  # the checkout stays readable
    assert chain.run_checks("x", [f'cmd:"{sys.executable}" -c "import json, ssl, sqlite3"']) == []
    with tempfile.TemporaryDirectory(dir=base) as d, socket.socket(socket.AF_UNIX) as srv:
        Path(d, "id").write_text("s3cret")
        control, boxed = open_and_boxed(f"cat {d}/id")
        assert control == [] and boxed and "s3cret" not in boxed[0]
        control, boxed = open_and_boxed(f"ls {d}")
        assert control == [] and boxed
        srv.bind(d + "/s")
        srv.listen()
        control, boxed = open_and_boxed(
            f"\"{sys.executable}\" -c \"import socket; socket.socket(socket.AF_UNIX).connect('{d}/s')\"")
        assert control == [] and boxed
    assert "SSH_AUTH_SOCK" not in chain.run_checks("x", ["cmd:env; exit 1"])[0]


@needs_sandbox
def test_sandbox_has_no_terminal():
    assert chain.run_checks("x", ["cmd:exec 3<>/dev/tty"])
    assert chain.run_checks("x", ["cmd:cat"]) == []  # stdin is empty, not the operator's


def test_the_unsandboxed_flag_needs_a_person(monkeypatch, capsys):
    monkeypatch.setattr(chain, "load_board", lambda: pytest.fail("went on without a terminal"))
    assert chain.main(["run", "x", "--unsandboxed-checks"]) == 2
    assert "at a terminal" in capsys.readouterr().err


# --- the claude client -------------------------------------------------------

def claude_out(**kw):
    return json.dumps({"is_error": False, "result": "hi", "uuid": "u1",
                       "usage": {"cache_creation": {"ephemeral_1h_input_tokens": 7}},
                       "modelUsage": {SCOUT: {"inputTokens": 3, "outputTokens": 4, "cacheReadInputTokens": 5,
                                              "cacheCreationInputTokens": 9}}, **kw})


def test_claude_json_is_split_by_model_and_cache_life():
    r = chain.parse_claude_json(claude_out())
    assert r.usages == [chain.Usage(SCOUT, 3, 5, 2, 7, 4)] and r.text == "hi" and not r.error


@pytest.mark.parametrize("text", ["context limit reached", "Maximum turns limit reached"])
def test_limits_that_are_not_the_plan_do_not_climb(text):
    assert rt.classify_error(text) == "error"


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
    chain.claude_runner(SCOUT, "s", "p", 1234, 0.5)
    assert seen["cmd"][seen["cmd"].index("--max-budget-usd") + 1] == "0.500000"
    assert seen["env"]["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "1234"
    assert seen["cmd"][seen["cmd"].index("--model") + 1] == SCOUT
    assert "--fallback-model" not in seen["cmd"]
    assert not any("\n" in a for a in seen["cmd"])
    assert DRAGON not in seen["env"].values()
    assert seen["env"]["DISABLE_PROMPT_CACHING"] == "1"


def unpriced_mentor():
    """The scout answers as usual; the mentor's call is served by a model the board does not list."""
    replies = iter([chain.Reply("draft", "", [chain.Usage(SCOUT, 100, output=10)], "r1"),
                    chain.Reply("VERDICT: READY", "", [chain.Usage("claude-sonnet-99", 700, output=30)], "r2")])
    return chain.Caller(chain.Board(MODELS), lambda *a: next(replies))


def test_a_model_with_no_price_is_recorded_counted_and_not_trusted():
    job = chain.run_chain(job_of(), unpriced_mentor())
    scout, mentor = job.steps
    assert job.outcome == "stopped" and "no price for claude-sonnet-99" in job.reason
    assert scout.cost_usd > 0 and not scout.price_unknown
    assert mentor.price_unknown and mentor.usages[0].input == 700
    assert job.spent_usd == pytest.approx(job.cap_usd)  # nothing is left to spend on a guess
    assert [r["model"] for r in chain.trckr_turns(job, job.steps)] == [SCOUT, "claude-sonnet-99"]
    assert "price unknown" in chain.render(job)
    shard = []
    chain.capture_shard(job, shard.append)
    assert '"price_unknown": true' in shard[0]


def test_an_unlisted_dragon_is_still_caught_by_the_lock():
    c = chain.Caller(chain.Board(MODELS), lambda *a: chain.Reply("hi", "", [chain.Usage("claude-fable-99", 5)], "r"))
    text, step = c.call(chain.RANKS[0], "s", "p", 5.0)
    assert (text, step.outcome, step.price_unknown) == ("", "locked", True)


@pytest.mark.parametrize("out", ["", "not json", "[]", "null", '{"result": "hi"}'])
def test_a_run_with_no_receipt_is_unknown_spend_not_zero(out, monkeypatch):
    monkeypatch.setattr(chain.shutil, "which", lambda n: "claude")
    monkeypatch.setattr(chain.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, out, ""))
    text, step = chain.Caller(chain.Board(MODELS)).call(chain.RANKS[0], "s", "p", 5.0)
    assert (text, step.outcome, step.price_unknown, step.cost_usd) == ("", "error", True, 5.0)


def test_a_refused_login_is_not_spend():
    r = chain.parse_claude_json(json.dumps({"is_error": True, "result": "Failed to authenticate", "modelUsage": {}}))
    _, step = chain.Caller(chain.Board(MODELS), lambda *a: r).call(chain.RANKS[0], "s", "p", 5.0)
    assert (step.outcome, step.price_unknown, step.cost_usd) == ("error", False, 0.0)


# --- records -----------------------------------------------------------------

def test_trckr_rows_carry_rank_model_tokens_and_no_ask(monkeypatch):
    monkeypatch.setenv("TRCKR_INGEST_KEY", "k")
    monkeypatch.setenv("TRCKR_URL", "https://trckr.example")
    job = chain.run_chain(job_of("private ask"), caller([], scout="d", mentor=READY))
    sent = {}
    assert chain.log_trckr(job, job.steps, lambda url, **kw: sent.update(kw) or {"turns": [{"ok": True}]}) == ""
    rows = sent["body"]["turns"]
    assert [r["model"] for r in rows] == [SCOUT, MENTOR]
    assert [r["lane"].rsplit("-", 1)[1] for r in rows] == ["scout", "mentor"]
    assert len({r["request_id"] for r in rows}) == 2 and "private ask" not in json.dumps(rows)


@pytest.mark.parametrize("box, ends, want", [
    ("Box-1", ["OTHER_CLAUDE_CODE", "BOX1_CLAUDE_CODE"], "BOX1_CLAUDE_CODE"),
    ("Box-1", ["BOX_1_CODEX", "BOX_1_CLAUDE_CODE"], "BOX_1_CLAUDE_CODE"),
    ("Box-1", ["BOX1_CLAUDE_CODE", "BOX1_CHAIN"], "BOX1_CHAIN"),
    ("Box-1", ["BOX1_CLAUDE_CODE", ""], ""),
    ("box1", ["BOX1"], "BOX1"),
    ("Box-1", ["BOX12_CLAUDE_CODE", "OTHER_BOX1", "BOX_1_CODEX"], None),
    # Another machine whose name starts with this one's.
    ("box", ["BOX_2_CLAUDE_CODE", "BOX_2"], None),
    ("mac", ["MAC_MINI_CLAUDE_CODE", "MAC_MINI"], None),
    ("blade", ["BLADE_1TB_CLAUDE_CODE", "BLADE1TB_CHAIN"], None),
    ("--", ["_CLAUDE_CODE"], None),
])
@pytest.mark.parametrize("where", ["env", "vault"])
def test_the_key_is_this_machines_own_and_never_another_ones(box, ends, want, where, monkeypatch):
    from nougen_shards import keymaker
    # Put together here, because a secret scan reads a written-out list of these names as keys.
    full = {end: "_".join(filter(None, [chain._KEY, end])) for end in ends}
    for name in [n for n in os.environ if n.upper().startswith(chain._KEY)]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("NOUGEN_NODE_NAME", box)
    vault = {name: "value " + end for end, name in full.items()} if where == "vault" else {}
    monkeypatch.setattr(keymaker, "list_providers", lambda: list(vault))
    monkeypatch.setattr(keymaker, "get_secret", vault.get)
    if where == "env":
        for end, name in full.items():
            monkeypatch.setenv(name, "value " + end)
    assert chain._trckr_key() == ("" if want is None else "value " + want)


def test_a_record_that_does_not_land_says_so(monkeypatch):
    monkeypatch.delenv("TRCKR_INGEST_KEY", raising=False)
    monkeypatch.setenv("TRCKR_URL", "https://trckr.example")
    monkeypatch.setattr(chain, "_trckr_key", lambda: "")
    job = chain.run_chain(job_of("x"), caller([], scout="d", mentor=READY))
    assert "TRCKR_INGEST_KEY" in chain.log_trckr(job, job.steps)


def test_shard_names_the_path_and_the_reason_but_not_the_work():
    got = []
    job = chain.run_chain(job_of("private ask"), caller([], scout="secret draft", mentor=UNSURE, master=READY))
    assert chain.capture_shard(job, got.append) == ""
    assert "mentor unsure (unsure)" in got[0] and "cannot tell" not in got[0]
    assert "private ask" not in got[0] and "secret draft" not in got[0]


def test_the_shard_is_saved_without_a_nougen_command_on_the_path(tmp_path, monkeypatch):
    src = str(Path(chain.__file__).resolve().parents[1])
    monkeypatch.setenv("PYTHONPATH", src)
    monkeypatch.setenv("NOUGEN_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    seen, real = [], subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: seen.append(cmd) or real(
        [*cmd[:4], "--help"], **kw))  # the same program, without writing to a vault
    assert chain.capture_shard(chain.run_chain(job_of(), caller([], scout="a", mentor=READY))) == ""
    assert seen[0][0] == sys.executable and seen[0][4:6] == ["add", "--stdin"]


def test_shard_never_holds_what_a_check_printed():
    got = []
    show = f'"{sys.executable}" -c "import sys; print(open(sys.argv[1]).read()); sys.exit(1)" {{draft}}'
    job = chain.run_chain(job_of(checks=["cmd:" + show]),
                          caller([], scout="secret draft", mentor=READY, master=UNSURE))
    chain.capture_shard(job, got.append)
    assert "secret draft" in job.steps[0].why_next  # kept in the private job file
    assert "secret draft" not in got[0] and "failed cmd" in got[0]


def test_job_round_trips_through_disk(tmp_path):
    job = stuck()
    chain.save_job(job, tmp_path)
    assert chain.load_job(job.id, tmp_path) == job
    if sys.platform != "win32":
        assert (tmp_path / job.id / "job.json").stat().st_mode & 0o077 == 0
    with pytest.raises(ValueError):
        chain.load_job("../x", tmp_path)


def test_no_model_version_or_price_is_written_in_the_module():
    src = inspect.getsource(chain)
    assert not re.search(r"(haiku|sonnet|opus|fable)-\d", src)


@pytest.mark.parametrize("elsewhere", [True, False])
def test_the_trckr_key_does_not_follow_a_redirect_to_another_address(elsewhere):
    import http.server
    import threading
    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{(other if elsewhere else first).server_port}/next")
            self.end_headers()

        def log_message(self, *a):
            pass

    first, other = (http.server.HTTPServer(("127.0.0.1", 0), H) for _ in range(2))
    for srv in (first, other):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert chain._http_json(f"http://127.0.0.1:{first.server_port}/ingest", body={}, key="fake-key") == {}
    finally:
        for srv in (first, other):
            srv.shutdown()
            srv.server_close()
    assert seen == [None if elsewhere else "Bearer fake-key"]
