"""nougen roundtable: fake lanes, fake models_cache.json, fake `agy models`."""
from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path

import pytest

from nougen_shards import roundtable as rt

HEAD = "a" * 40


def scripted(answers, calls=None, delay=0.0):
    """A runner that replays answers per model. Each answer is text or ("error", msg)."""
    def run(model, prompt, cwd):
        if calls is not None:
            calls.append(model)
        if delay:
            time.sleep(delay)
        a = answers[model]
        if isinstance(a, tuple):
            return rt.CallResult(error=a[1])
        return rt.CallResult(text=a)
    return run


def lane(name, family, ladder, answers, calls=None, provider=None, aliases=(), delay=0.0):
    return rt.Lane(name, family, provider or family, ladder, scripted(answers, calls, delay), aliases)


def ctx(tmp_path, lanes, **kw):
    return rt.Context(str(tmp_path), "o/r", tmp_path / "run", lanes, sleep=lambda s: None,
                      search=kw.pop("search", lambda: ""), add=kw.pop("add", lambda body: None), **kw)


# --- discovery -------------------------------------------------------------

def test_codex_ladder_cheapest_first_skips_hidden_and_auto_review(tmp_path):
    (tmp_path / "models_cache.json").write_text(json.dumps({"models": [
        {"slug": "top", "priority": 1, "visibility": "list"},
        {"slug": "mid", "priority": 2, "visibility": "list"},
        {"slug": "secret", "priority": 3, "visibility": "hide"},
        {"slug": "low", "priority": 4, "visibility": "list"},
        {"slug": "x-auto-review", "priority": 5, "visibility": "list"},
    ]}), encoding="utf-8")
    assert rt.codex_ladder(tmp_path) == ["low", "mid", "top"]


def test_codex_home_env_is_honored(tmp_path, monkeypatch):
    (tmp_path / "models_cache.json").write_text(json.dumps({"models": [{"slug": "only", "priority": 1}]}),
                                                encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    assert rt.codex_ladder() == ["only"]


def test_agy_models_parse_one_family_low_effort_first():
    out = ("Fetching available models...\n"
           "fam-a-high\tA (High)\nfam-a-low\tA (Low)\nfam-a-medium\tA (Medium)\n"
           "other-x-low\tOther (Low)\n")
    assert rt.parse_agy_models(out) == ["fam-a-low", "fam-a-medium", "fam-a-high"]
    assert rt.parse_agy_models(out, "other") == ["other-x-low"]


def test_open_models_parse():
    assert rt.parse_open_models("[2] openrouter: 2 models\n    - m/one:free\n    - m/two:free\n") == \
        ["m/one:free", "m/two:free"]


# --- ladder ----------------------------------------------------------------

def test_ladder_starts_cheapest_and_climbs_on_quota_then_unsure(tmp_path):
    calls = []
    ln = lane("codex", "openai", ["c0", "c1", "c2", "c3"], {
        "c0": ("error", "HTTP 429 rate limit"),
        "c1": "FINDING: a.py:3 | minor | x\nVERDICT: UNSURE",
        "c2": "VERDICT: READY",
        "c3": "VERDICT: CHANGES",
    }, calls)
    r = rt.run_ladder(ln, "p", cwd=str(tmp_path), head=HEAD, log_dir=tmp_path / "logs",
                      gate=rt.ProviderGate(), sleep=lambda s: None)
    assert calls == ["c0", "c1", "c2"]
    assert (r.verdict, r.model, r.final_rung, r.quota_hits) == ("READY", "c2", 2, 1)
    assert [a.outcome for a in r.attempts] == ["quota", "inconclusive", "verdict"]
    assert len(list((tmp_path / "logs").iterdir())) == 3  # one log per attempt


def test_missing_verdict_line_climbs(tmp_path):
    calls = []
    ln = lane("codex", "openai", ["c0", "c1"], {"c0": "looks fine to me", "c1": "VERDICT: CHANGES"}, calls)
    r = rt.run_ladder(ln, "p", cwd=str(tmp_path), head=HEAD, log_dir=tmp_path / "l",
                      gate=rt.ProviderGate(), sleep=lambda s: None)
    assert calls == ["c0", "c1"] and r.verdict == "CHANGES"


def test_no_rung_tried_twice_and_gap_between_attempts(tmp_path):
    calls, sleeps = [], []
    ln = lane("codex", "openai", ["c0", "c0", "c1"], {"c0": ("error", "quota"), "c1": ("error", "quota")}, calls)
    r = rt.run_ladder(ln, "p", cwd=str(tmp_path), head=HEAD, log_dir=tmp_path / "l",
                      gate=rt.ProviderGate(), sleep=sleeps.append)
    assert calls == ["c0", "c1"]
    assert sleeps == [rt.ATTEMPT_GAP_S]
    assert r.verdict == "UNSURE" and r.quota_hits == 2


def test_credits_error_stops_the_lane(tmp_path):
    calls = []
    ln = lane("open:x", "open:x", ["o0", "o1"], {"o0": ("error", "HTTP 402: insufficient credits"),
                                                 "o1": "VERDICT: READY"}, calls)
    r = rt.run_ladder(ln, "p", cwd=str(tmp_path), head=HEAD, log_dir=tmp_path / "l",
                      gate=rt.ProviderGate(), sleep=lambda s: None)
    assert calls == ["o0"] and r.stopped and r.verdict == "UNSURE"


def test_one_in_flight_call_per_provider(tmp_path):
    gate = rt.ProviderGate()
    a = lane("open:a", "fam-a", ["m"], {"m": "VERDICT: READY"}, provider="shared", delay=0.05)
    b = lane("open:b", "fam-b", ["m"], {"m": "VERDICT: READY"}, provider="shared", delay=0.05)
    c = lane("codex", "openai", ["m"], {"m": "VERDICT: READY"}, delay=0.05)
    ts = [threading.Thread(target=rt.run_ladder, args=(x, "p"),
                           kwargs=dict(cwd=str(tmp_path), head=HEAD, log_dir=tmp_path / x.name.replace(":", "_"),
                                       gate=gate, sleep=lambda s: None)) for x in (a, b, c)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert gate.max_seen["shared"] == 1
    assert gate.max_seen["openai"] == 1


# --- recall ----------------------------------------------------------------

def _past(final_model):
    return "ROUNDTABLE_JSON: " + json.dumps(
        {"repo": "o/r", "lanes": {"codex": {"final_model": final_model}}}) + "\n"


def test_recall_raises_start_only_when_every_past_run_climbed():
    ln = lane("codex", "openai", ["c0", "c1", "c2"], {})
    assert rt.recall_start_rungs([ln], "o/r", search=lambda: _past("c2") + _past("c1")) == {"codex": 1}
    assert rt.recall_start_rungs([ln], "o/r", search=lambda: _past("c2") + _past("c0")) == {"codex": 0}


def test_recall_timeout_falls_back_to_cheapest_rung():
    ln = lane("codex", "openai", ["c0", "c1"], {})

    def boom():
        raise subprocess.TimeoutExpired("nougen", 20)
    assert rt.recall_start_rungs([ln], "o/r", search=boom) == {"codex": 0}


# --- stages ----------------------------------------------------------------

def three_lanes(answers_by_lane):
    return [lane("codex", "openai", ["c0"], {"c0": answers_by_lane["codex"]}, aliases=("codex", "openai")),
            lane("antigravity", "gemini", ["g0"], {"g0": answers_by_lane["antigravity"]},
                 aliases=("antigravity", "agy", "gemini")),
            lane("open:openrouter", "open:openrouter", ["o0"], {"o0": answers_by_lane["open:openrouter"]},
                 aliases=("nougenopen", "openrouter"))]


def test_ready_needs_every_peer_ready_at_same_head(tmp_path):
    rep = rt.run_peers(ctx(tmp_path, three_lanes({k: "VERDICT: READY" for k in
                                                  ("codex", "antigravity", "open:openrouter")})),
                       "review", "p", HEAD)
    assert rep["overall"] == "READY"
    rep = rt.run_peers(ctx(tmp_path / "b", three_lanes({"codex": "VERDICT: READY", "antigravity": "VERDICT: READY",
                                                        "open:openrouter": "VERDICT: UNSURE"})),
                       "review", "p", HEAD)
    assert rep["overall"] == "UNSURE"
    results = [rt.LaneResult("x", "f1", "p1", HEAD, verdict="READY"),
               rt.LaneResult("y", "f2", "p2", "b" * 40, verdict="READY")]
    assert rt.merge_report("review", "o/r", HEAD, results)["overall"] != "READY"


def test_fewer_than_three_families_refuses(tmp_path):
    lanes = three_lanes({k: "VERDICT: READY" for k in ("codex", "antigravity", "open:openrouter")})[:2]
    with pytest.raises(RuntimeError, match="3 model families"):
        rt.run_peers(ctx(tmp_path, lanes), "plan", "p", HEAD)


def test_disagreements_name_each_lane(tmp_path):
    rep = rt.run_peers(ctx(tmp_path, three_lanes({
        "codex": "FINDING: src/a.py:10 | blocker | null deref\nVERDICT: CHANGES",
        "antigravity": "FINDING: src/a.py:10 | nit | style\nVERDICT: READY",
        "open:openrouter": "VERDICT: READY",
    })), "review", "p", HEAD)
    f = rep["findings"][0]
    assert (f["file"], f["line"], f["severity"]) == ("src/a.py", 10, "blocker")
    assert f["lanes"] == ["antigravity", "codex"]
    assert "codex=blocker" in f["disagreement"] and "antigravity=nit" in f["disagreement"]
    assert "not raised by: open:openrouter" in f["disagreement"]
    assert "codex=CHANGES" in rep["verdict_disagreement"]
    md = rt.render_markdown(rep)
    assert "src/a.py:10" in md and "codex" in md and "antigravity" in md


def test_author_lane_excluded_from_final(tmp_path):
    calls = []
    lanes = [lane("codex", "openai", ["c0"], {"c0": "VERDICT: READY"}, calls, aliases=("codex", "openai")),
             lane("antigravity", "gemini", ["g0"], {"g0": "VERDICT: CHANGES"}, calls,
                  aliases=("antigravity", "gemini"))]
    authors = ["codex <noreply@openai.com>", "someone <s@x.com>"]
    rep = rt.run_final(ctx(tmp_path, lanes), "o/r#1", HEAD, "diff", authors)
    assert calls == ["g0"]
    assert rep["excluded_authors"] == ["codex"]
    assert rep["lanes"][0]["lane"] == "antigravity" and rep["overall"] == "CHANGES"


def test_final_refuses_when_every_lane_authored(tmp_path):
    lanes = [lane("codex", "openai", ["c0"], {"c0": "VERDICT: READY"}, aliases=("codex",))]
    with pytest.raises(RuntimeError, match="no non-author lane"):
        rt.run_final(ctx(tmp_path, lanes), "o/r#1", HEAD, "d", ["codex <c@x>"])


def test_branch_authors_reads_trailers(tmp_path):
    repo = str(tmp_path)

    def g(*a):
        return subprocess.run(["git", "-C", repo, *a], check=True, capture_output=True)
    g("init", "-q", "-b", "main")
    g("-c", "user.name=Base", "-c", "user.email=b@x", "commit", "-q", "--allow-empty", "-m", "base")
    g("-c", "user.name=Dev", "-c", "user.email=d@x", "commit", "-q", "--allow-empty", "-m",
      "work\n\nCo-Authored-By: Antigravity <agy@example.com>")
    authors = rt.branch_authors(repo, "HEAD~1")
    assert "dev <d@x>" in authors and "antigravity <agy@example.com>" in authors
    lanes = three_lanes({k: "" for k in ("codex", "antigravity", "open:openrouter")})
    assert rt.author_lanes(lanes, authors) == ["antigravity"]


def test_stage_is_resumable(tmp_path):
    calls = []
    lanes = three_lanes({k: "VERDICT: READY" for k in ("codex", "antigravity", "open:openrouter")})
    lanes[2] = lane("open:openrouter", "open:openrouter", ["o0"], {"o0": ("error", "quota")}, calls)
    c = ctx(tmp_path, lanes)
    rt.run_peers(c, "review", "p", HEAD)
    calls.clear()
    seen = []
    lanes[0].runner = scripted({"c0": "VERDICT: READY"}, seen)
    rt.run_peers(c, "review", "p", HEAD)
    assert seen == []           # conclusive lanes are not asked again
    assert calls == ["o0"]      # the inconclusive lane is


def test_shard_captured_with_tag_fields(tmp_path):
    bodies = []
    rt.run_peers(ctx(tmp_path, three_lanes({k: "VERDICT: READY" for k in
                                            ("codex", "antigravity", "open:openrouter")}), add=bodies.append),
                 "review", "p", HEAD)
    assert len(bodies) == 1
    data = json.loads(bodies[0].split("ROUNDTABLE_JSON: ", 1)[1])
    assert data["repo"] == "o/r" and data["head"] == HEAD
    assert data["lanes"]["codex"] == {"final_model": "c0", "final_rung": 0, "verdict": "READY", "quota_hits": 0}


# --- fixes from the PR 1342 self-review ------------------------------------

def _ladder(tmp_path, answers, ladder):
    calls = []
    ln = lane("l", "f", ladder, answers, calls)
    r = rt.run_ladder(ln, "p", cwd=str(tmp_path), head=HEAD, log_dir=tmp_path / "l",
                      gate=rt.ProviderGate(), sleep=lambda s: None)
    return r, calls


def test_generic_error_stops_instead_of_climbing(tmp_path):
    r, calls = _ladder(tmp_path, {"a": ("error", "FAILED_PRECONDITION (code 400): User location is not supported"),
                                  "b": "VERDICT: READY"}, ["a", "b"])
    assert calls == ["a"] and r.stopped
    r, calls = _ladder(tmp_path / "2", {"a": ("error", "segfault in runner"), "b": "VERDICT: READY"}, ["a", "b"])
    assert calls == ["a"] and r.stopped


def test_account_wide_daily_cap_stops(tmp_path):
    r, calls = _ladder(tmp_path, {"a": ("error", "HTTP 429: Rate limit exceeded: free-models-per-day. Add 10 credits"),
                                  "b": "VERDICT: READY"}, ["a", "b"])
    assert calls == ["a"] and r.stopped and r.quota_hits == 0


def test_unusable_model_is_skipped_not_counted(tmp_path):
    r, calls = _ladder(tmp_path, {"a": ("error", "HTTP 400: requires a non-empty 'tools' array"),
                                  "b": ("error", "Empty content from x (max_tokens=4096)"),
                                  "c": "VERDICT: READY"}, ["a", "b", "c"])
    assert calls == ["a", "b", "c"] and r.verdict == "READY" and not r.stopped and r.quota_hits == 0


def test_failed_shard_capture_is_reported(tmp_path):
    def boom(body):
        raise OSError("vault locked")
    rep = rt.run_peers(ctx(tmp_path, three_lanes({k: "VERDICT: READY" for k in
                                                  ("codex", "antigravity", "open:openrouter")}), add=boom),
                       "review", "p", HEAD)
    assert rep["shard_captured"] is False and "vault locked" in rep["shard_error"]


def test_ladder_file_orders_and_filters_to_discovered():
    disc = ["g-neon-low", "g-neon-medium", "g-hydrogen-medium", "g-hydrogen-high", "g-carbon-high"]
    order = {"antigravity": ["g-hydrogen-medium", "g-hydrogen-high", "g-neon-medium", "g-gone-medium"]}
    assert rt.apply_ladder_order("antigravity", disc, order) == ["g-hydrogen-medium", "g-hydrogen-high",
                                                                 "g-neon-medium"]


def test_no_ladder_entry_drops_low_effort_rungs():
    assert rt.apply_ladder_order("x", ["a-low", "a-medium", "a-high"], {}) == ["a-medium", "a-high"]
    assert rt.apply_ladder_order("x", ["a-low"], {}) == ["a-low"]


def test_ladder_file_entries_not_offered_are_reported():
    notes = []
    got = rt.apply_ladder_order("antigravity", ["g-hydrogen-medium", "g-neon-high"],
                                {"antigravity": ["g-hydrogen-medium", "g-argon", "g-neon-high"]},
                                notes=notes)
    assert got == ["g-hydrogen-medium", "g-neon-high"]
    assert notes and "g-argon" in notes[0]


def test_review_key_changes_with_uncommitted_edits():
    assert rt.review_key(HEAD, "") == HEAD
    a, b = rt.review_key(HEAD, "diff a"), rt.review_key(HEAD, "diff b")
    assert a != HEAD and a != b and a.startswith(HEAD)
    assert rt.review_key(HEAD, "", "origin/main", 0) != rt.review_key(HEAD, "", "origin/dev", 0)
    assert rt.review_key(HEAD, "", "origin/main", 0) != rt.review_key(HEAD, "", "origin/main", 1)


def test_attempt_log_failure_prevents_ready_and_retries_missing_lane(tmp_path, monkeypatch):
    lanes = three_lanes({name: "VERDICT: READY" for name in ("codex", "antigravity", "open:openrouter")})
    context = ctx(tmp_path, lanes)
    write_text = Path.write_text

    def fail_one_log(path, *args, **kwargs):
        if path.name.startswith("antigravity-attempt") and path.suffix == ".log":
            raise OSError("fixture: cannot write attempt log")
        return write_text(path, *args, **kwargs)

    with monkeypatch.context() as local:
        local.setattr(Path, "write_text", fail_one_log)
        first = rt.run_peers(context, "review", "fixture", HEAD)
    assert first["overall"] == "UNSURE"
    assert len(first["lanes"]) == 3
    failed = next(item for item in first["lanes"] if item["lane"] == "antigravity")
    assert not failed["conclusive"]
    assert failed["stopped"] == "review lane failed (OSError)"
    original_ladder = rt.run_ladder
    retried = []

    def record_retry(lane, *args, **kwargs):
        retried.append(lane.name)
        return original_ladder(lane, *args, **kwargs)

    with monkeypatch.context() as local:
        local.setattr(rt, "run_ladder", record_retry)
        assert rt.run_peers(context, "review", "fixture", HEAD)["overall"] == "READY"
    assert retried == ["antigravity"]
