import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from nougen_shards import core, destiny, subconscious as sc

T0 = datetime(2026, 12, 9, 6, 0, tzinfo=timezone.utc)


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("NOUGEN_SUBCONSCIOUS_DB", str(tmp_path / "sub.db"))
    monkeypatch.setenv("NOUGEN_DESTINY_DB", str(tmp_path / "dest.db"))
    captured = []
    def fake_capture(**kw):
        captured.append(kw)
        return core.CaptureResult(captured=True, reason="written", shard_id=100 + len(captured), db_index=6)
    monkeypatch.setattr(core, "capture", fake_capture)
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


def test_every_ledger_connection_is_closed(ledger, monkeypatch):
    # sqlite3's `with conn:` only commits; an unclosed handle keeps the db file
    # locked on Windows and raises ResourceWarning on Python 3.13+.
    opened = []
    real = sc._connect
    def tracking():
        conn = real()
        opened.append(conn)
        return conn
    monkeypatch.setattr(sc, "_connect", tracking)
    i = sc.write_insight("dream", "w", "t", "c", "f", now=T0)["id"]
    sc.due_unchecked("w", now=T0 + timedelta(days=2))
    sc.check(i, "falsified", "Y happened")
    sc._FALSIFIED_CACHE.update(key=None)
    assert sc.is_falsified({"title": "t", "tags": [sc.INSIGHT_TAG]})
    with pytest.raises(KeyError):
        sc.check(i, "held", "again")
    assert opened
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")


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


def test_rerank_reads_json_string_tags_like_the_shard_rows(ledger):
    # Shard rows carry tags as JSON text; core.recall_prior_multiplier parses them,
    # so rerank must too or a stored insight escapes the down-rank and the drop.
    i = sc.write_insight("dream", "w", "dead idea", "c", "f", now=T0)["id"]
    sc.check(i, "falsified", "it was wrong")
    rows = [
        {"title": "dead idea", "score": 1.0, "tags": json.dumps(["subconscious:dream", sc.INSIGHT_TAG])},
        {"title": "live idea", "score": 0.9, "tags": json.dumps([sc.INSIGHT_TAG])},
        {"title": "outside", "score": 0.9, "tags": json.dumps(["relay"])},
        {"title": "upper", "score": 0.9, "tags": "Subconscious:Insight"},
    ]
    ranked = sc.rerank(rows)
    assert [r["title"] for r in ranked] == ["outside", "live idea", "upper"]
    assert ranked[1]["own_insight"] is True and ranked[1]["score"] == pytest.approx(0.45)
    assert sc.is_falsified(rows[0]) is True
    assert sc.is_falsified({"title": "dead idea", "tags": "Subconscious:Insight"}) is True


def test_destiny_gets_the_insight_linked(ledger):
    d = destiny.create_destiny("goal", "reach the goal")
    out = sc.write_insight("destiny", "w", "t", "c", "f", destiny_id=d["id"], now=T0)
    links = destiny.get_destiny(d["id"])["links"]
    assert out["shard_ref"] == "6:101"
    assert any(lnk["ref"] == "6:101" for lnk in links)


def test_duplicate_capture_still_records_the_insight(ledger, monkeypatch):
    monkeypatch.setattr(core, "capture", lambda **kw: core.CaptureResult(
        captured=False, reason="duplicate", shard_id=7, db_index=2))
    assert sc.write_insight("dream", "w", "t", "c", "f", now=T0)["shard_ref"] == "2:7"


def test_failed_capture_writes_no_ledger_row(ledger, monkeypatch):
    monkeypatch.setattr(core, "capture", lambda **kw: core.CaptureResult(captured=False, reason="error"))
    with pytest.raises(RuntimeError):
        sc.write_insight("dream", "w", "t", "c", "f", now=T0)
    assert sc.due_unchecked("w", now=T0 + timedelta(days=2)) == []


def test_core_recall_prior_down_ranks_own_insights(monkeypatch):
    monkeypatch.delenv("NOUGEN_RECALL_TAG_WEIGHTS", raising=False)
    monkeypatch.delenv("NOUGEN_RECALL_PRIORS", raising=False)
    own = core.recall_prior_multiplier({"event_type": "KNOWLEDGE", "tags": [sc.INSIGHT_TAG], "title": "x"})
    outside = core.recall_prior_multiplier({"event_type": "KNOWLEDGE", "tags": ["relay"], "title": "x"})
    assert own == pytest.approx(outside * sc.OWN_INSIGHT_WEIGHT)


def test_core_recall_scores_a_falsified_insight_zero(ledger, monkeypatch):
    monkeypatch.delenv("NOUGEN_RECALL_PRIORS", raising=False)
    i = sc.write_insight("dream", "w", "wrong idea", "c", "f", now=T0)["id"]
    item = {"event_type": "KNOWLEDGE", "tags": '["subconscious:insight"]', "title": "wrong idea"}
    assert core.recall_prior_multiplier(item) > 0
    sc.check(i, "falsified", "disproved")
    assert core.recall_prior_multiplier(item) == 0.0
    assert core.recall_prior_multiplier(dict(item, tags="[]")) > 0


# --- time limit and weight come from env at call time, bounded -----------------------

def test_ttl_env_is_read_on_every_write(ledger, monkeypatch):
    monkeypatch.setenv("NOUGEN_SUBCONSCIOUS_TTL_HOURS", "6")
    assert sc.write_insight("dream", "w", "a", "c", "f", now=T0)["due_at"] == "2026-12-09T12:00:00Z"
    monkeypatch.setenv("NOUGEN_SUBCONSCIOUS_TTL_HOURS", "48")
    assert sc.write_insight("dream", "w2", "b", "c", "f", now=T0)["due_at"] == "2026-12-11T06:00:00Z"


@pytest.mark.parametrize("bad", ["0", "-5", "nan", "inf", "-inf", "abc", "100000", "0.01"])
def test_bad_ttl_falls_back_to_24h(ledger, monkeypatch, bad):
    monkeypatch.setenv("NOUGEN_SUBCONSCIOUS_TTL_HOURS", bad)
    assert sc.falsifier_ttl() == timedelta(hours=24)
    assert sc.write_insight("evolve", "w", "t", "c", "f", now=T0)["due_at"] == "2026-12-10T06:00:00Z"


def test_short_ttl_blocks_the_next_write_once_due(ledger, monkeypatch):
    monkeypatch.setenv("NOUGEN_SUBCONSCIOUS_TTL_HOURS", "1")
    sc.write_insight("dream", "w", "a", "c", "f", now=T0)
    with pytest.raises(sc.FalsifiersDue):
        sc.write_insight("dream", "w", "b", "c", "f", now=T0 + timedelta(hours=1))


@pytest.mark.parametrize("bad", ["0", "-1", "2", "nan", "x"])
def test_bad_weight_falls_back(monkeypatch, bad):
    monkeypatch.setenv("NOUGEN_SUBCONSCIOUS_WEIGHT", bad)
    assert sc.own_insight_weight() == 0.5


def test_weight_env_moves_core_prior_and_rerank_together(ledger, monkeypatch):
    monkeypatch.delenv("NOUGEN_RECALL_TAG_WEIGHTS", raising=False)
    monkeypatch.delenv("NOUGEN_RECALL_PRIORS", raising=False)
    monkeypatch.setenv("NOUGEN_SUBCONSCIOUS_WEIGHT", "0.25")
    own = core.recall_prior_multiplier({"event_type": "KNOWLEDGE", "tags": [sc.INSIGHT_TAG], "title": "x"})
    outside = core.recall_prior_multiplier({"event_type": "KNOWLEDGE", "tags": ["relay"], "title": "x"})
    assert own == pytest.approx(outside * 0.25)
    ranked = sc.rerank([{"title": "mine", "score": 1.0, "tags": [sc.INSIGHT_TAG]}])
    assert ranked[0]["score"] == pytest.approx(0.25)


def test_explicit_tag_weight_map_still_wins(monkeypatch):
    monkeypatch.delenv("NOUGEN_RECALL_PRIORS", raising=False)
    monkeypatch.setenv("NOUGEN_SUBCONSCIOUS_WEIGHT", "0.25")
    monkeypatch.setenv("NOUGEN_RECALL_TAG_WEIGHTS", "subconscious:insight:0.9")
    own = core.recall_prior_multiplier({"event_type": "KNOWLEDGE", "tags": [sc.INSIGHT_TAG], "title": "x"})
    outside = core.recall_prior_multiplier({"event_type": "KNOWLEDGE", "tags": ["relay"], "title": "x"})
    assert own == pytest.approx(outside * 0.9)
