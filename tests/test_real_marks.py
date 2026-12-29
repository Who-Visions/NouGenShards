"""Usefulness in recall comes from real marks, never from import defaults or decay."""
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from nougen_shards import core, history, living_rank as lr

Q = "parcel scanner channel"


@pytest.fixture(autouse=True)
def vault(tmp_path, monkeypatch):
    monkeypatch.setenv("NOUGEN_EMBED_AT_CAPTURE", "0")
    monkeypatch.setenv("NOUGEN_QUERY_EMBED", "0")
    monkeypatch.setenv("NOUGEN_VAULT_DIR", str(tmp_path))
    monkeypatch.setattr(core, "GLOBAL_DIR", tmp_path)
    monkeypatch.setattr(history, "get_history_db_path", lambda: tmp_path / "history.db")
    monkeypatch.delenv("NOUGEN_LIVING_RANK", raising=False)
    history._marks_cache.clear()
    core.close_readonly_pool()
    yield tmp_path
    core.close_readonly_pool()
    history._marks_cache.clear()


def put(n, utility=None):
    """Same wording and age apart from one number, so only usefulness can tell them apart."""
    r = core.capture("KNOWLEDGE", f"Parcel scanner channel {n}", f"The parcel scanner channel note number {n}.",
                     tags=["t"], utility=utility, original_timestamp=AGE)
    return r["shard_id"], r["db_index"]


AGE = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()


def score(ref):
    hits = core.retrieve(Q, limit=20, domain_key="*")
    return next(h["final_score"] for h in hits if (h["id"], h["_db_index"]) == ref)


@pytest.mark.parametrize("stored, marked, want", [
    (4.07, None, 1.0), (0.33, None, 1.0), (0.01, None, 1.0), (None, None, 1.0), ("junk", None, 1.0),
    (0.95, 2.0, 1.5), (0.95, 0.5, 0.5), (0.95, 1.5, 1.5),
    (0.0, None, 0.5), (0.0001, None, 0.5), (-1.0, None, 0.5), (0.0, 9.0, 0.5)])
def test_only_marks_and_suppression_count(stored, marked, want):
    assert lr.usefulness(stored, marked) == want


def test_import_score_does_not_move_a_shard_and_a_mark_does():
    refs = [put(1), put(2)]
    before = [score(r) for r in refs]
    for (sid, db), stored in zip(refs, (4.07, 0.33)):
        with sqlite3.connect(core.get_db_path(db)) as c:
            c.execute("UPDATE shards SET utility_score = ? WHERE id = ?", (stored, sid))
        c.close()
    assert [score(r) for r in refs] == pytest.approx(before, rel=1e-3)
    core.mark_shard(refs[1][0], True, refs[1][1])
    assert score(refs[1]) > before[1] * 1.05
    core.mark_shard(refs[0][0], False, refs[0][1])
    assert score(refs[0]) < before[0] * 0.95


def test_marks_from_before_the_shard_existed_belong_to_another_shard():
    sid, db = put(1)
    old = "2020-01-01T00:00:00Z"
    with sqlite3.connect(history.get_history_db_path()) as c:
        c.execute("INSERT INTO shard_events (shard_id, db_index, event_type, old_score, new_score, timestamp)"
                  " VALUES (?,?,'UTILITY_CHANGE',1,2,?)", (sid, db, old))
    c.close()
    history._marks_cache.clear()
    assert (db, sid) not in history.mark_scores()
    core.mark_shard(sid, True, db)
    assert history.mark_scores()[(db, sid)] == 2.0


def drop_index():
    with sqlite3.connect(history.get_history_db_path()) as c:
        c.execute(f"DROP INDEX {history.MARK_INDEX}")
    c.close()
    history._marks_cache.clear()


def test_a_large_history_waits_for_warm_up(monkeypatch):
    sid, db = put(1)
    core.mark_shard(sid, True, db)
    drop_index()
    monkeypatch.setenv("NOUGEN_MARKS_INLINE_MB", "0")
    assert history.mark_scores() == {} and score((sid, db)) > 0
    assert history.build_mark_index() and history.mark_scores() == {(db, sid): 2.0}


def test_an_old_vault_that_never_warms_up_still_gets_its_marks(monkeypatch):
    sid, db = put(1)
    core.mark_shard(sid, True, db)
    drop_index()
    assert history.mark_scores() == {(db, sid): 2.0}  # small: indexed on first read
    drop_index()
    monkeypatch.setenv("NOUGEN_MARKS_INLINE_MB", "0")
    core.mark_shard(sid, True, db)  # large: the next mark builds it
    assert history.mark_scores() == {(db, sid): 3.0}


def test_reading_marks_never_creates_a_history_file(tmp_path, monkeypatch):
    monkeypatch.setattr(history, "get_history_db_path", lambda: tmp_path / "none" / "history.db")
    assert history.mark_scores() == {} and not history.build_mark_index()
    assert not (tmp_path / "none").exists()


def test_years_of_decay_never_look_like_forgetting():
    (sid, db), (gone, gdb) = put(1), put(2)
    with sqlite3.connect(core.get_db_path(gdb)) as c:
        c.execute("UPDATE shards SET utility_score = 0.0001 WHERE id = ?", (gone,))
    c.close()
    for _ in range(30):
        core.decay_utility_scores(0.5)
    assert core.get_shard_by_id(sid, db)["utility_score"] > lr.SUPPRESSED
    assert core.get_shard_by_id(gone, gdb)["utility_score"] <= lr.SUPPRESSED


def test_part_off_reads_the_stored_score_as_before(monkeypatch):
    monkeypatch.setenv("NOUGEN_LIVING_RANK", "0")
    assert core._read_utility(4.07, 1, 1) == 4.07
