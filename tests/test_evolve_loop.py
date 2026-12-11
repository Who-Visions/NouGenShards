"""The evolve loop: deterministic checks, sealed sign-test gate, contracts, rollback, write-back."""
import io
import json
import random

import pytest

from nougen_shards import cli
from nougen_shards import evolve_loop as ev
from nougen_shards.rsi_evaluation_ledger import EvaluationLedger

BAD = [
    "Situation — PR 1281 merged at 06:38:41Z, sha e4360ab1, 48 OAuth tests pass.\nAsk: none.",
    "**Situation:** trckr deployed 0bb81345 at 04:45Z — probe 200.\n**Done when:** msgs lists ids.",
    "Merged #134 eaec901 at 2026-12-07T04:25:00Z — phoebus owns deploy.",
    "## Situation\nfleet-mcp #134 live – shard 33557@db7. Done.",
]


def _texts(n=60):
    rng = random.Random(7)
    out = []
    for i in range(n):
        base = rng.choice(BAD)
        out.append((base + f" leg m-{i:08x}ab", f"test:{i}"))
    return out


class Sinks:
    def __init__(self):
        self.shards, self.dream, self.destiny, self.loss_inputs = [], [], [], []

    def bridges(self, destiny_checks=()):
        def capture(event_type, title, content, tags, utility):
            self.shards.append((event_type, title, content))
            if event_type == "EVOLVE_LOSS":
                self.loss_inputs.append(json.loads(content)["input"])
            return f"shard:{len(self.shards)}"
        return ev.Bridges(
            capture=capture,
            shard_tasks=lambda sid, lim: [(t, "shard:loss") for t in self.loss_inputs],
            dream_rules=lambda sid: [f"skill:{sid}: {p}" for p in self.dream],
            dream_write=lambda sid, pred: self.dream.append(pred) or f"dream:{len(self.dream)}",
            destiny_checks=lambda sid: list(destiny_checks),
            destiny_write=lambda sid, rec, ref: self.destiny.append((rec["outcome"], ref)) or "destiny:1",
        )


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(ev.core, "GLOBAL_DIR", tmp_path)
    return tmp_path


def test_checks_are_deterministic_and_catch_the_gms_rules():
    t = ev.Task.make(BAD[0], ev.FLEET_MESSAGE_CHECKS)
    s, failed = ev.score(t.input, t)
    assert s < 1 and "no em or en dashes" in failed and "times in 12-hour Eastern, not Z" in failed
    fixed = ev.RuleExecutor()(ev.with_rules(ev.SEED_SKILL, [
        "dashes_to_commas", "utc_to_eastern", "normalize_sections", "add_missing_sections",
        "label_unverified_claims"]), t)
    assert ev.score(fixed, t) == (1.0, [])
    assert "1:38 AM EST" in fixed and "e4360ab1" in fixed


def test_gutting_the_message_cannot_pass():
    t = ev.Task.make(BAD[2], ev.FLEET_MESSAGE_CHECKS)
    s, failed = ev.score("Situation: ok\nAsk: none\nDone when: x", t)
    assert "every shard id, sha, PR and leg id survives" in failed
    assert "no gutting the message to pass checks" in failed


def test_gate_needs_significance_gain_and_no_broken_contract():
    ids = [f"t{i}" for i in range(10)]
    inc = {i: 0.5 for i in ids}
    win = {i: 1.0 for i in ids}
    g = ev.gate(win, inc, ids, [], win, 0.05, 8, 0.02)
    assert g.promote and g.wins == 10 and g.p_value == pytest.approx(0.5 ** 10)
    few = ids[:5]  # 0.5**5 = 0.031 > 0.05/8: five straight wins are still noise
    assert not ev.gate(win, inc, few, [], win, 0.05, 8, 0.02).promote
    broken = dict(win, t0=0.9)
    g = ev.gate(broken, inc, ids[1:], ["t0"], broken, 0.05, 8, 0.02)
    assert not g.promote and g.broken_contracts == 1


def test_loop_promotes_rejects_and_feeds_itself(home):
    sinks = Sinks()
    cfg = ev.EvolveConfig(seed=3)
    rec = ev.loop(cfg, ev.RuleExecutor(), ev.RuleProposer(random.Random(3)), cycles=12,
                  bridges=sinks.bridges(), task_texts=_texts(), key=b"k" * 32,
                  ledger=EvaluationLedger(home / "l.sqlite"))
    outcomes = [r["outcome"] for r in rec]
    assert "promoted" in outcomes
    first, last = rec[0], rec[-1]
    assert last["sealed_mean_champion"] > ev.mean(  # strictly better than the seed on sealed
        [0.0]) and last["sealed_mean_champion"] >= first.get("gate", {}).get("mean_incumbent", 0)
    # write-back reached all three substrates every cycle
    assert all(r["write_back"]["shard"] and r["write_back"]["dream"] and r["write_back"]["destiny"] for r in rec)
    # ouroboros: loss shards from cycle k are harvested as tasks in cycle k+1
    assert rec[1]["harvest"]["from_shards"] > 0
    # dream rules written by earlier cycles are read back by later ones
    assert rec[-1]["harvest"]["dream_rules"] >= len(rec) - 1
    skill = (home / "skills" / "fleet-message" / "SKILL.md").read_text()
    assert "nougen-rules" in skill


def test_sealed_contents_never_written_back(home):
    sinks = Sinks()
    key = b"s" * 32
    texts = _texts()
    ev.cycle(ev.EvolveConfig(), ev.RuleExecutor(), ev.RuleProposer(random.Random(0)),
             bridges=sinks.bridges(), task_texts=texts, key=key, ledger=EvaluationLedger(home / "l.sqlite"))
    sealed_inputs = {t for t, _ in texts if ev.is_sealed(ev.Task.make(t, []).task_id, key, 0.4)}
    assert sealed_inputs
    assert not (set(sinks.loss_inputs) & sealed_inputs)


def test_rollback_restores_previous_champion(home):
    a = ev.Archive("fleet-message")
    h1 = a.add(ev.SEED_SKILL, None, "seed")
    a.deploy(h1, "seed")
    h2 = a.add(ev.with_rules(ev.SEED_SKILL, ["dashes_to_commas"]), h1, "test")
    a.deploy(h2, "test")
    assert a.rollback() == h1
    assert a.champion == h1 and a.data["versions"][h2]["status"] == "rolled_back"
    assert (home / "skills" / "fleet-message" / "SKILL.md").read_text() == ev.SEED_SKILL


def test_canary_rolls_back_a_champion_its_parent_now_beats(home):
    sinks = Sinks()
    a = ev.Archive("fleet-message")
    good = a.add(ev.with_rules(ev.SEED_SKILL, ["dashes_to_commas", "utc_to_eastern"]), None, "seed")
    a.deploy(good, "seed")
    bad = a.add(ev.with_rules(ev.SEED_SKILL, []), good, "test")
    a.deploy(bad, "forced bad promotion")
    r = ev.cycle(ev.EvolveConfig(), ev.RuleExecutor(), ev.RuleProposer(random.Random(0)),
                 bridges=sinks.bridges(), task_texts=_texts(), key=b"c" * 32,
                 ledger=EvaluationLedger(home / "l.sqlite"))
    assert r["outcome"] == "rolled_back" and r["champion"] == good


def test_destiny_checks_join_the_check_set(home):
    sinks = Sinks()
    extra = [{"kind": "max_chars", "n": 5}]
    r = ev.cycle(ev.EvolveConfig(), ev.RuleExecutor(), ev.RuleProposer(random.Random(0)),
                 bridges=sinks.bridges(destiny_checks=extra), task_texts=_texts(), key=b"d" * 32,
                 ledger=EvaluationLedger(home / "l.sqlite"))
    assert r["harvest"]["destiny_checks"] == 1


def test_unsafe_skill_id_rejected(home):
    with pytest.raises(ValueError):
        ev.Archive("../etc")


def test_every_sealed_query_spends_budget_then_epoch_closes(home):
    sinks = Sinks()
    cfg = ev.EvolveConfig(budget=2)
    led = EvaluationLedger(home / "l.sqlite")
    rec = ev.loop(cfg, ev.RuleExecutor(), ev.RuleProposer(random.Random(1)), cycles=6,
                  bridges=sinks.bridges(), task_texts=_texts(), key=b"b" * 32, ledger=led)
    spent = [r.get("sealed_queries_spent") for r in rec if r.get("sealed_queries_spent")]
    assert spent and max(spent) <= 2
    # once spent, the same corpus gets no more sealed looks; new tasks open a new epoch
    assert any(r["outcome"] == "epoch_budget_spent" for r in rec) or len({r["epoch"] for r in rec}) > 1


def test_unanchored_verifier_refuses_to_gate(home):
    always_pass = ev.EvolveConfig(checks=[{"kind": "max_chars", "n": 10**9}])
    assert ev.anchored(ev.EvolveConfig())
    r = ev.cycle(always_pass, ev.RuleExecutor(), ev.RuleProposer(random.Random(0)),
                 bridges=Sinks().bridges(), task_texts=_texts(), key=b"a" * 32,
                 ledger=EvaluationLedger(home / "l.sqlite"))
    assert r["outcome"] == "verifier_unanchored"


class SlowExecutor(ev.RuleExecutor):
    def __init__(self, slow):
        self.slow, self.calls = slow, 0

    def __call__(self, skill_text, task):
        self.calls += 1
        if self.slow(self.calls):
            raise TimeoutError("timed out")
        return super().__call__(skill_text, task)


def test_champion_timeout_ends_the_cycle_without_promoting(tmp_path):
    sinks = Sinks()
    executor = SlowExecutor(lambda n: n == 2)
    receipt = ev.cycle(ev.EvolveConfig(), executor, ev.RuleProposer(random.Random(0)),
                       bridges=sinks.bridges(), task_texts=_texts(12), key=b"k", root=tmp_path / "a",
                       ledger=EvaluationLedger(tmp_path / "l.sqlite"))
    assert receipt["outcome"] == "model_timeouts"
    assert receipt["timed_out"] == 1
    assert "sealed_queries_spent" not in receipt


def test_a_dead_slow_model_is_not_called_for_every_task():
    tasks = [ev.Task.make(text, [], src) for text, src in _texts(12)]
    executor = SlowExecutor(lambda n: True)
    scores, detail = ev._eval(executor, ev.SEED_SKILL, tasks, 3)
    assert executor.calls == 3
    assert set(scores.values()) == {0.0}
    assert all(failed == [ev.TIMED_OUT] for _, failed in detail.values())


def test_pick_model_prefers_a_served_custom_e4b(monkeypatch):
    import io
    tags = {"models": [{"name": n} for n in ("gemma4:e4b-it-qat", "dav1d:e2b", "sol-ai:e4b", "gpt-oss:120b-cloud")]}
    monkeypatch.delenv("NOUGEN_EVOLVE_MODEL", raising=False)
    monkeypatch.setattr(ev.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps(tags).encode()))
    assert ev.pick_model("http://x") == "sol-ai:e4b"


@pytest.mark.parametrize("reply", [
    "```markdown\n---\nname: \"fleet-message\"\n---\n\n# Fleet message\nNo dashes.\n```",
    "Here is the revised skill:\n---\nname: \"fleet-message\"\n---\n\n# Fleet message\nNo dashes.",
    "# Fleet message\nNo dashes.",
])
def test_reflective_reply_becomes_a_candidate_not_the_parent(reply):
    out = ev.parse_skill_reply(reply, ev.SEED_SKILL)
    assert out != ev.SEED_SKILL
    assert out.startswith("---") and "No dashes." in out and "```" not in out


def test_empty_reflective_reply_keeps_parent():
    assert ev.parse_skill_reply("   ", ev.SEED_SKILL) == ev.SEED_SKILL


def test_first_cycle_seeds_from_the_installed_skill_instead_of_wiping_it(home):
    installed = home / "skills" / "fleet-message" / "SKILL.md"
    installed.parent.mkdir(parents=True)
    installed.write_text("---\nname: fleet-message\n---\nHAND WRITTEN\n", encoding="utf-8")
    ev.cycle(ev.EvolveConfig(), ev.RuleExecutor(), ev.RuleProposer(random.Random(0)),
             bridges=Sinks().bridges(), task_texts=_texts(), key=b"k" * 32,
             ledger=EvaluationLedger(home / "l.sqlite"))
    assert "HAND WRITTEN" in installed.read_text(encoding="utf-8")


def test_changed_budget_on_the_same_sealed_set_is_reported_not_a_crash(home):
    kw = dict(bridges=Sinks().bridges(), task_texts=_texts(), key=b"k" * 32,
              ledger=EvaluationLedger(home / "l.sqlite"))

    def run(budget):
        return ev.cycle(ev.EvolveConfig(budget=budget), ev.RuleExecutor(),
                        ev.RuleProposer(random.Random(0)), **kw)

    first = run(8)
    assert first.get("sealed_queries_spent") == 1
    # a fresh sinks object keeps the harvested task set identical for the second cycle
    kw["bridges"] = Sinks().bridges()
    assert run(9)["outcome"] == "epoch_conflict"


def test_canary_and_rollback_name_the_same_version_even_when_it_is_not_the_mutation_parent(home):
    a = ev.Archive("fleet-message")
    seed = a.add("seed", None, "t")
    a.deploy(seed, "seed")
    first = a.add("first", seed, "t")
    a.deploy(first, "win")
    second = a.add("second", seed, "t")  # mutated from the seed, deployed over `first`
    a.deploy(second, "win")
    assert a.previous() == first
    assert a.rollback() == first
    assert a.previous() == seed  # never back to the version that was just rolled back


class _CountingRules(ev.RuleExecutor):
    def __init__(self):
        self.model_calls = 1000  # a long-running loop: earlier cycles already spent plenty

    def __call__(self, text, task):
        self.model_calls += 1
        return super().__call__(text, task)


@pytest.mark.parametrize("cap, capped", [(60, True), (500, False)])
def test_model_call_cap_is_per_cycle_and_leaves_room_for_the_candidate(home, cap, capped):
    rec = ev.cycle(ev.EvolveConfig(max_model_calls=cap), _CountingRules(), ev.RuleProposer(random.Random(0)),
                   bridges=Sinks().bridges(), task_texts=_texts(), key=b"k" * 32,
                   ledger=EvaluationLedger(home / "l.sqlite"))
    assert (rec["outcome"] == "model_call_cap") is capped


def test_cached_promotion_does_not_survive_a_broken_contract(home, monkeypatch):
    real = ev.gate

    def broken(*a, **kw):
        g = real(*a, **kw)
        g.promote = False
        return g

    class Cached(EvaluationLedger):
        def reserve(self, *a, **kw):
            r = super().reserve(*a, **kw)
            return type("R", (), {"cached": True, "decision": True})() if r else r

    monkeypatch.setattr(ev, "gate", broken)
    rec = ev.cycle(ev.EvolveConfig(), ev.RuleExecutor(), ev.RuleProposer(random.Random(0)),
                   bridges=Sinks().bridges(), task_texts=_texts(), key=b"k" * 32,
                   ledger=Cached(home / "l.sqlite"))
    assert rec["outcome"] == "rejected"


def test_model_call_cap_is_a_hard_ceiling(home, monkeypatch):
    class Reply(io.BytesIO):
        pass

    monkeypatch.setattr(ev.urllib.request, "urlopen",
                        lambda req, timeout: Reply(json.dumps({"message": {"content": "x"}}).encode()))
    ex = ev.OllamaExecutor(model="m", host="http://127.0.0.1:9")
    sinks = Sinks()
    rec = ev.cycle(ev.EvolveConfig(max_model_calls=5), ex, ev.ReflectiveProposer(ex),
                   bridges=sinks.bridges(), task_texts=_texts(), key=b"k" * 32,
                   ledger=EvaluationLedger(home / "l.sqlite"))
    assert rec["outcome"] == "model_call_cap" and ex.model_calls == 5
    assert sinks.destiny[-1][0] == "model_call_cap" and not sinks.loss_inputs


def test_isolated_root_never_touches_the_global_skills(home, tmp_path_factory):
    root = tmp_path_factory.mktemp("isolated")
    ev.cycle(ev.EvolveConfig(), ev.RuleExecutor(), ev.RuleProposer(random.Random(0)),
             bridges=Sinks().bridges(), task_texts=_texts(), key=b"k" * 32,
             ledger=EvaluationLedger(root / "l.sqlite"), root=root)
    assert (root / "skills" / "fleet-message" / "SKILL.md").is_file()
    assert not (home / "skills").exists()


@pytest.mark.parametrize("lang", ["markdown", "md", ""])
def test_preface_before_a_fenced_reply_leaves_no_stray_fence(lang):
    body = "---\nname: s\n---\nDo it.\n\n```nougen-rules\ndashes_to_commas\n```"
    got = ev.parse_skill_reply(f"Here is the skill:\n\n```{lang}\n{body}\n```\nHope it helps.", "p")
    assert got == body + "\n"


def test_fenced_example_inside_a_skill_is_not_mistaken_for_the_skill():
    body = "---\nname: s\n---\nExample:\n\n```markdown\nhello\n```\nDone."
    assert ev.parse_skill_reply("Sure:\n" + body, "p") == body + "\n"


@pytest.mark.parametrize("bad", ["0", "-1", "inf", "nan"])
def test_non_positive_timeout_is_rejected(bad):
    with pytest.raises(ValueError):
        ev.OllamaExecutor(model="m", host="http://127.0.0.1:9", timeout=float(bad))
    with pytest.raises(SystemExit):
        cli.get_parser().parse_args(["evolve", "loop", "--timeout", bad])


@pytest.mark.parametrize("extra, gated", [([], "drafted-skill"), (["--skill", "mine"], "mine")])
def test_evolve_run_gates_the_drafted_skill_unless_told_otherwise(home, monkeypatch, extra, gated):
    seen = []
    monkeypatch.setattr(cli.evolution, "run_autonomous_evolution",
                        lambda text, verbose: {"skill_id": "drafted-skill"})
    monkeypatch.setattr(ev, "loop", lambda cfg, *a, **kw: seen.append(cfg.skill_id) or [])
    cli.cmd_evolve(cli.get_parser().parse_args(["evolve", "run", "write a thing", "--json", *extra]))
    assert seen == [gated]


def test_task_file_with_a_bom_loads(tmp_path):
    # PowerShell 5.1 `Set-Content -Encoding utf8` writes a BOM; json.loads rejects it.
    p = tmp_path / "tasks.jsonl"
    p.write_bytes(b"\xef\xbb\xbf" + json.dumps({"input": "hello", "source": "s1"}).encode() + b"\n"
                  + json.dumps({"input": "world"}).encode() + b"\n")
    assert ev.load_task_file(p) == [("hello", "s1"), ("world", str(p))]
