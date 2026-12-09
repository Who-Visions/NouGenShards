from datetime import datetime, timedelta, timezone

import pytest

from nougen_shards import core, destiny, subconscious as sc

T0 = datetime(2026, 12, 9, 6, 0, tzinfo=timezone.utc)


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("NOUGEN_SUBCONSCIOUS_DB", str(tmp_path / "sub.db"))
    monkeypatch.setenv("NOUGEN_DESTINY_DB", str(tmp_path / "dest.db"))
    captured = []
    monkeypatch.setattr(core, "capture", lambda **kw: captured.append(kw) or True)
    return captured


def test_insight_carries_a_dated_24h_falsifier_in_the_shard(ledger):
    out = sc.write_insight("dream", "phoebus/claude-app", "X holds", "body", "false if Y", now=T0)
    assert out["due_at"] == "2026-12-10T06:00:00Z"
    body = ledger[0]["content"]
    assert "FALSIFIER (by " in body and "false if Y" in body
    assert sc.INSIGHT_TAG in ledger[0]["tags"] and "subconscious:dream" in ledger[0]["tags"]


def test_insight_without_falsifier_is_refused(ledger):
    with pytest.raises(ValueError):
        sc.write_insight("evolve", "w", "t", "c", "  ", now=T0)
    assert ledger == []


def test_next_pass_must_check_due_falsifiers_before_writing(ledger):
    first = sc.write_insight("evolve", "w", "a", "c", "f", now=T0)
    # Inside 24 h nothing is due yet: a second write goes through.
    sc.write_insight("evolve", "w", "b", "c", "f", now=T0 + timedelta(hours=1))
    later = T0 + timedelta(hours=24, minutes=30)
    with pytest.raises(sc.FalsifiersDue) as e:
        sc.write_insight("evolve", "w", "c", "c", "f", now=later)
    assert [d["id"] for d in e.value.due] == [first["id"]]
    # Another writer is not blocked by w's backlog.
    sc.write_insight("shards", "other", "d", "c", "f", now=later)
    sc.check(first["id"], "held", "observed Y did not happen", now=later)
    sc.write_insight("evolve", "w", "c", "c", "f", now=later)
    assert len(ledger) == 4


def test_check_needs_evidence_and_a_known_verdict(ledger):
    i = sc.write_insight("dream", "w", "t", "c", "f", now=T0)["id"]
    with pytest.raises(ValueError):
        sc.check(i, "held", "")
    with pytest.raises(ValueError):
        sc.check(i, "maybe", "e")
    sc.check(i, "falsified", "Y happened")
    with pytest.raises(KeyError):
        sc.check(i, "held", "again")


def test_own_insight_ranks_below_outside_shard_at_equal_score(ledger):
    results = [
        {"title": "mine", "score": 0.9, "tags": [sc.INSIGHT_TAG]},
        {"title": "outside", "score": 0.9, "tags": ["relay"]},
    ]
    ranked = sc.rerank(results)
    assert [r["title"] for r in ranked] == ["outside", "mine"]
    assert ranked[1]["own_insight"] is True and ranked[1]["score"] == pytest.approx(0.45)
    assert "own_insight" not in ranked[0]


def test_falsified_insight_drops_out_of_recall(ledger):
    i = sc.write_insight("dream", "w", "stale idea", "c", "f", now=T0)["id"]
    sc.check(i, "falsified", "it was wrong")
    ranked = sc.rerank([{"title": "stale idea", "score": 1.0, "tags": f"x,{sc.INSIGHT_TAG}"},
                        {"title": "fact", "score": 0.1, "tags": []}])
    assert [r["title"] for r in ranked] == ["fact"]


def test_destiny_gets_the_insight_linked(ledger):
    d = destiny.create_destiny("goal", "reach the goal")
    out = sc.write_insight("destiny", "w", "t", "c", "f", destiny_id=d["id"], now=T0)
    links = destiny.get_destiny(d["id"])["links"]
    assert any(lnk["ref"] == out["shard_ref"] for lnk in links)


def test_core_recall_prior_down_ranks_own_insights(monkeypatch):
    monkeypatch.delenv("NOUGEN_RECALL_TAG_WEIGHTS", raising=False)
    monkeypatch.delenv("NOUGEN_RECALL_PRIORS", raising=False)
    own = core.recall_prior_multiplier({"event_type": "KNOWLEDGE", "tags": [sc.INSIGHT_TAG], "title": "x"})
    outside = core.recall_prior_multiplier({"event_type": "KNOWLEDGE", "tags": ["relay"], "title": "x"})
    assert own == pytest.approx(outside * sc.OWN_INSIGHT_WEIGHT)
