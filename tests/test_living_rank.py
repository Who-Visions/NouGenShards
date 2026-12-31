"""Living cheat sheet ranking: current facts first, history kept, rulings safe."""
import json
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from nougen_shards import core, federation, living_rank as lr

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import living_recall_eval as living_eval  # noqa: E402

NOW = datetime.now(timezone.utc)
DOMAIN = "living-rank-test"
OLD = "The parcel scanner uses channel four. The parcel scanner channel is set on the parcel scanner base."
NEW = "Scanner moved to channel nine after the interference; set it on the base unit."
Q = "which channel does the parcel scanner use"


@pytest.fixture
def vault(tmp_path):
    with living_eval.isolated_vault(core, tmp_path):
        yield tmp_path


def put(title, content, age=0.0, kind="KNOWLEDGE", tags=(), domain=DOMAIN, **kw):
    res = core.capture(kind, title, content, tags=list(tags), domain_key=domain,
                       original_timestamp=(NOW - timedelta(days=age)).isoformat(), **kw)
    assert res["captured"], res
    return f"{res['shard_id']}@db{res['db_index']}"


def pinned(ref):
    """The link consolidation stamps: it names this node, so it is exact."""
    return f"supersedes:{ref}@{core._capture_machine()}"


def ask(q=Q, limit=5, **kw):
    kw.setdefault("domain_key", DOMAIN)
    hits = core.retrieve(q, limit=limit, **kw)
    return sorted(hits, key=lambda h: h.get("_rank", 0))


def refs(hits):
    return [f"{h['id']}@db{h['_db_index']}" for h in hits]


# --- replacement ------------------------------------------------------------
def test_replacement_leads_and_the_old_shard_leaves_the_answer(vault):
    old = put("Parcel scanner channel", OLD, 20)
    new = put("Scanner change", NEW, 2, tags=[pinned(old)])
    hits = ask()
    assert refs(hits)[0] == new and old not in refs(hits)
    assert hits[0]["supersedes"] == [old]


def test_replacement_is_brought_in_when_only_the_old_wording_matched(vault):
    old = put("Parcel scanner channel", OLD, 20)
    new = put("Reader change", "Base unit set to nine after the interference, channel retired.", 2,
              tags=[pinned(old)])
    assert refs(ask("parcel scanner", limit=1)) == [new]


def test_nothing_is_deleted_or_rewritten(vault):
    old = put("Parcel scanner channel", OLD, 20)
    sid, db = (int(x) for x in old.split("@db"))
    before = {k: v for k, v in core.get_shard_by_id(sid, db).items() if k != "access_count"}
    put("Scanner change", NEW, 2, tags=[pinned(old)])
    ask()
    assert {k: v for k, v in core.get_shard_by_id(sid, db).items() if k != "access_count"} == before


def test_history_and_as_of_questions_still_return_the_old_shard(vault):
    old = put("Parcel scanner channel", OLD, 20)
    new = put("Scanner change", NEW, 2, tags=[pinned(old)])
    past = refs(ask("which channel did the parcel scanner previously use"))
    assert past[0] == old and new in past
    bounded = refs(ask(event_before=(NOW - timedelta(days=10)).isoformat()))
    assert bounded == [old]


def test_exact_title_still_finds_a_replaced_shard(vault):
    old = put("Parcel scanner channel", OLD, 20)
    put("Scanner change", NEW, 2, tags=[pinned(old)])
    assert refs(ask("Parcel scanner channel"))[0] == old


def test_title_correction_keeps_the_old_shard_just_below(vault):
    old = put("Parcel scanner channel", OLD, 5)
    new = put(f"Correction to shard {old}", NEW, 2)
    got = refs(ask())
    assert got[:2] == [new, old]


def test_chain_resolves_to_the_newest_end(vault):
    a = put("Parcel scanner channel", OLD, 30)
    b = put("Scanner change one", "The scanner base unit is on channel six for the parcel desk.", 20, tags=[pinned(a)])
    c = put("Scanner change two", NEW, 2, tags=[pinned(b)])
    got = refs(ask())
    assert got[0] == c and a not in got and b not in got


@pytest.mark.parametrize("old_kw", [{"kind": "DECISION"}, {"tags": ["canon-lock"]}, {"kind": "CANON"}])
def test_lower_authority_cannot_replace_a_ruling(vault, old_kw):
    old = put("Parcel scanner channel", OLD, 60, **old_kw)
    claim = put("Scanner change", NEW + " Which channel does the parcel scanner use: nine.", 1, tags=[pinned(old)])
    hits = ask()
    assert refs(hits)[0] == old and claim in refs(hits)
    assert hits[0]["supersede_conflict"] == [claim]


def test_a_ruling_found_only_by_the_vector_lane_keeps_its_authority(vault, monkeypatch):
    """Vector rows carry no event_type; the ruling must not read as a plain note."""
    old = put("Reader base", "Channel four on the desk base unit, set after the interference.", 60, kind="DECISION")
    claim = put("Parcel scanner note", NEW, 1, tags=[pinned(old)])
    sid, db = (int(x) for x in old.split("@db"))
    row = {k: v for k, v in core.get_shard_by_id(sid, db).items()
           if k in ("id", "timestamp", "title", "content", "utility_score", "tags", "domain_key")}
    monkeypatch.setattr(core, "_vector_retrieve", lambda *a, **k: [dict(row, _db_index=db, _vec_sim=0.9, final_score=0.9)])
    hits = ask("parcel scanner")
    assert refs(hits)[0] == old and claim in refs(hits)


def test_equal_authority_can_replace_a_ruling(vault):
    old = put("Parcel scanner channel", OLD, 60, kind="DECISION")
    new = put("Scanner ruling", NEW, 1, kind="DECISION", tags=[pinned(old)])
    assert refs(ask())[0] == new and old not in refs(ask())


@pytest.mark.parametrize("why, kw", [
    ("older than its target", {"age": 40}),
    ("no longer valid itself", {"age": 2, "valid_until": "2020-01-01"}),
    ("retracted", {"age": 2, "extra": ["retracted"]}),
    ("different subject", {"age": 2, "content": "Lunch orders close at eleven, vegetarian trays first."}),
    ("pinned to another node", {"age": 2, "suffix": "@some-other-node"}),
])
def test_a_link_that_does_not_check_out_changes_nothing(vault, why, kw):
    old = put("Parcel scanner channel", OLD, 20)
    kw = dict(kw)
    tag = f"supersedes:{old}{kw.pop('suffix')}" if "suffix" in kw else pinned(old)
    body = kw.pop("content", NEW)
    put("Lunch" if body != NEW else "Scanner change", body, kw.pop("age"), tags=[tag] + kw.pop("extra", []), **kw)
    hits = ask()
    assert old in refs(hits), why
    assert "superseded_by" not in next(h for h in hits if refs([h]) == [old])


def test_unpinned_link_ranks_above_but_never_removes(vault):
    """``id@dbN`` with no node may have been written about a peer's row."""
    old = put("Parcel scanner channel", OLD, 20)
    new = put("Scanner change", NEW, 2, tags=[f"supersedes:{old}"])
    assert refs(ask())[:2] == [new, old]


def test_replacement_already_in_the_pool_as_a_weak_vector_row_is_not_lost(vault, monkeypatch):
    """The old shard used to be dropped for a replacement the evidence floor then
    dropped too, and recall answered nothing (review of 224dec48)."""
    old = put("Parcel scanner channel", OLD, 20)
    new = put("Reader change", "Base unit set to channel nine after the interference.", 2, tags=[pinned(old)])
    sid, db = (int(x) for x in new.split("@db"))
    row = {k: v for k, v in core.get_shard_by_id(sid, db).items()
           if k in ("id", "timestamp", "title", "content", "utility_score", "tags", "domain_key")}
    monkeypatch.setattr(core, "_vector_retrieve", lambda *a, **k: [dict(row, _db_index=db, _vec_sim=0.30, final_score=0.3)])
    assert refs(ask("parcel scanner")) == [new]


FLEET = ("node blade phoebus shard restart gateway tunnel vault index backup deploy worker relay claim branch merge "
         "review commit service launch agent token ledger prune cleanup snapshot rebuild health probe route").split()


def fleet_note(rng, n=26):
    return " ".join(rng.choice(FLEET) + rng.choice(["", "", "s", "ed"]) for _ in range(n))


def test_wrong_link_in_fleet_vocabulary_does_not_hide_a_good_shard(vault):
    rng = random.Random(5)
    for i in range(60):
        put(f"Fleet note {i}", f"{fleet_note(rng)} item {i}", i % 9 + 1)
    guide = put("Restart steps for the shard node on blade",
                "Stop the gateway, restart the shard node service on blade, then probe health and reopen the tunnel.", 12)
    note = put("Phoebus snapshot cleanup", "Pruned old snapshot branches on phoebus, rebuilt the backup index, ledger commit "
               "merged after review. The node service was not touched.", 1, tags=[f"supersedes:{guide}"])
    hits = ask("restart steps for the shard node on blade please")
    assert refs(hits)[0] == guide and "superseded_by" not in hits[0] and note not in refs(hits)[:1]


def test_control_group_refuses_most_random_pairs_and_keeps_real_ones():
    rng = random.Random(11)
    rows = [lr._stems({"title": "", "content": fleet_note(rng, 40)}) for _ in range(400)]
    loose = strict = 0
    for i in range(0, 380, 2):
        controls = rows[i + 2:i + 20] or rows[:18]
        loose += lr._same_subject(rows[i], [rows[i + 1]], [])
        strict += lr._same_subject(rows[i], [rows[i + 1]], controls)
    assert loose > 150 and strict <= 20
    real = lr._stems({"title": "WAL root cause", "content": "checkpoint starvation held the journal open"})
    fix = lr._stems({"title": "Correction", "content": "journal growth came from checkpoint starvation by one reader"})
    assert lr._same_subject(fix, [real], rows[:20])


def test_added_replacement_is_json_safe(vault):
    old = put("Parcel scanner channel", OLD, 20)
    put("Reader change", "Base unit set to channel nine after the interference.", 2, tags=[pinned(old)], embedding=[0.1] * 8)
    json.dumps(ask("parcel scanner"))


def test_consolidation_link_is_pinned_to_this_node(vault, monkeypatch):
    from nougen_shards import consolidate
    old = put("Parcel scanner channel", OLD, 20)
    monkeypatch.setattr(consolidate, "consolidation_tags", lambda *a, **k: [f"supersedes:{old}", "consolidate:review"])
    new = put("Scanner change", NEW, 2, consolidate=True)
    sid, db = (int(x) for x in new.split("@db"))
    assert json.loads(core.get_shard_by_id(sid, db)["tags"]) == [pinned(old), "consolidate:review"]


def test_large_existing_db_waits_for_the_warm_up_to_build_the_index(vault, monkeypatch):
    monkeypatch.setattr(lr, "INLINE_INDEX_ROWS", -1)
    old = put("Parcel scanner channel", OLD, 20)
    new = put("Scanner change", NEW, 2, tags=[pinned(old)])
    assert old in refs(ask())
    assert core.build_link_indexes() >= 1
    assert refs(ask())[0] == new and old not in refs(ask())


def test_explicit_domain_is_never_crossed_by_a_replacement(vault):
    old = put("Parcel scanner channel", OLD, 20)
    new = put("Scanner change", NEW, 2, tags=[pinned(old)], domain="another-domain")
    got = refs(ask())
    assert old in got and new not in got


@pytest.mark.parametrize("kind, env", [("INGEST", None), ("FIELD_NOTE", "FIELD_NOTE")])
def test_held_out_research_cannot_replace_memory_unless_asked_for(vault, monkeypatch, kind, env):
    if env:
        monkeypatch.setenv("NOUGEN_RECALL_EXCLUDE_EVENT_TYPES", env)
    monkeypatch.setenv("NOUGEN_RECALL_EVENT_TYPE_WEIGHTS", "DECISION:1.3")  # so only the hold-out can refuse it
    old = put("Parcel scanner channel", OLD, 20)
    mid = put("Reader change", "Base unit set to channel nine after the interference.", 5, kind=kind, tags=[pinned(old)])
    put("Reader change again", "Base unit set to channel two after the interference.", 2, tags=[pinned(mid)])
    assert refs(ask("parcel scanner")) == [old]
    assert old not in refs(ask("parcel scanner", include_research=True))


def test_as_of_judges_a_replacement_by_the_clock_it_asks_about(vault):
    """Valid at the cut and expired today: it was the current fact then."""
    old = put("Parcel scanner channel", OLD, 40)
    new = put("Reader change", "Base unit set to channel nine after the interference.", 20, tags=[pinned(old)],
              valid_until=(NOW - timedelta(days=3)).isoformat())
    for ref, age in ((old, 40), (new, 20)):
        sid, db = (int(x) for x in ref.split("@db"))
        conn = core.get_connection(db)
        conn.execute("UPDATE shards SET learned_utc = ? WHERE id = ?", ((NOW - timedelta(days=age)).isoformat(), sid))
        conn.commit()
        conn.close()
    assert refs(ask("parcel scanner", as_of=(NOW - timedelta(days=10)).isoformat())) == [new]
    assert refs(ask("parcel scanner", as_of=(NOW - timedelta(days=30)).isoformat())) == [old]
    assert refs(ask("parcel scanner")) == [old]


def test_two_shards_naming_each_other_do_not_loop():
    items = [{"id": 1, "_db_index": 1, "timestamp": "2026-01-01T00:00:00Z", "title": "scanner channel base", "content": OLD, "final_score": 1.0},
             {"id": 2, "_db_index": 1, "timestamp": "2026-01-02T00:00:00Z", "title": "scanner channel base", "content": NEW, "final_score": 1.0}]
    links = {(1, 1): [((1, 2), True, True)], (1, 2): [((1, 1), True, True)]}
    lr.resolve(items, links, lambda k: None, lambda n, o: True, NOW)
    assert items[0]["superseded_by"] == "2@db1" and "superseded_by" not in items[1]


def test_link_lookup_uses_the_partial_index(vault):
    old = put("Parcel scanner channel", OLD, 20)
    conn = core.get_connection(int(old.split("@db")[1]))
    try:
        plan = " ".join(str(tuple(r)) for r in conn.execute(
            f"EXPLAIN QUERY PLAN SELECT id, title, tags FROM shards INDEXED BY {lr.LINK_INDEX} WHERE {lr.LINK_PREDICATE}"))
    finally:
        conn.close()
    assert lr.LINK_INDEX in plan


def test_missing_index_skips_links_and_keeps_recall(vault):
    old = put("Parcel scanner channel", OLD, 20)
    put("Scanner change", NEW, 2, tags=[pinned(old)])
    for db in range(1, core.MAX_DB_COUNT + 1):
        if core.get_db_path(db).exists():
            conn = core.get_connection(db)
            conn.execute(f"DROP INDEX IF EXISTS {lr.LINK_INDEX}")
            conn.commit()
            conn.close()
    assert old in refs(ask())


# --- fade, utility, length, match -------------------------------------------
def test_fade_is_slower_for_each_step_of_authority_and_never_flat():
    plain, ruling, lock = ({"title": "x"}, {"title": "x", "event_type": "DECISION"}, {"title": "x", "tags": ["canon-lock"]})
    reading = {"title": "Tunnel check 21:05 EST"}
    days = [lr.half_life_days(i) for i in (reading, plain, ruling, lock)]
    assert days == sorted(days) and len(set(days)) == 4
    stamp = {"timestamp": (NOW - timedelta(days=365)).isoformat()}
    newer = {"timestamp": (NOW - timedelta(days=30)).isoformat()}
    assert 0.9 < lr.fade(dict(lock, **stamp), NOW) < lr.fade(dict(lock, **newer), NOW)
    assert lr.fade(dict(plain, **stamp), NOW) == 0.1


def test_half_lives_and_authority_follow_the_environment(monkeypatch):
    monkeypatch.setenv("NOUGEN_RECALL_HALF_LIFE_DAYS", "10")
    monkeypatch.setenv("NOUGEN_RECALL_HALF_LIFE_RATIO", "3")
    monkeypatch.setenv("NOUGEN_RECALL_EVENT_TYPE_WEIGHTS", "HOUSE_RULE:1.4,RUMOR:0.5")
    assert lr.half_life_days({"event_type": "HOUSE_RULE", "title": ""}) == 30
    assert lr.authority({"event_type": "RUMOR"}) == lr.MIRROR
    assert lr.authority({"event_type": "DECISION"}) == lr.PLAIN


@pytest.mark.parametrize("raw, want", [(50, 1.5), (-4, 0.5), (0, 0.5), (1, 1.0), (None, 1.0), ("junk", 1.0)])
def test_utility_is_read_inside_the_band(raw, want):
    assert lr.bounded_utility(raw) == want


def test_marking_keeps_the_stored_counter(vault):
    ref = put("Parcel scanner channel", OLD, 1)
    sid, db = (int(x) for x in ref.split("@db"))
    for _ in range(5):
        core.mark_shard(sid, True, db)
    assert core.get_shard_by_id(sid, db)["utility_score"] == 6.0


def test_short_ruling_is_not_scored_below_typical_density():
    assert lr.length_guard({"event_type": "DECISION"}, 0.03, 0.6) == 0.6
    assert lr.length_guard({"event_type": "KNOWLEDGE"}, 0.03, 0.6) == 0.25


def test_match_strength_weighs_rare_words_and_lets_either_lane_vouch():
    pool = [{"title": "how the desk is run", "content": "how the day goes"},
            {"title": "podcast intro", "content": "the podcast intro is nine seconds"},
            {"title": "other words", "content": "no overlap", "_vec_sim": 0.85}]
    got = lr.match_strengths(pool, "how is the podcast intro", 0.55)
    assert got[1] > 2 * got[0] and got[2] == 1.0
    assert lr.match_strengths([{"title": "a"}, {"title": "b"}], "zzz", 0.55) == [1.0, 1.0]


def test_off_switch_restores_the_old_order(vault, monkeypatch):
    old = put("Parcel scanner channel", OLD, 20)
    put("Scanner change", NEW, 2, tags=[pinned(old)])
    monkeypatch.setenv("NOUGEN_LIVING_RANK", "0")
    assert old in refs(ask())
    assert not any(lr.on(p) for p in lr.PARTS)
    assert not any("_rank" in h for h in core.retrieve(Q, limit=5, domain_key=DOMAIN))  # merges downstream rank as before
    monkeypatch.setenv("NOUGEN_LIVING_RANK", "fade,utility")
    assert [p for p in lr.PARTS if lr.on(p)] == ["fade", "utility"]


# --- the served path ----------------------------------------------------------
def test_federation_does_not_reorder_what_retrieve_ranked(vault):
    put("Parcel scanner channel", OLD, 200)
    loud = put("Parcel scanner purchase", "The parcel scanner was bought used. Which channel it had is unknown.", 1, utility=60)
    for i in range(6):
        put(f"Scanner note {i}", f"Parcel desk note {i}: the scanner and its channel came up again, nothing decided.", i + 1)
    local = refs(ask(limit=5))
    served = refs(federation.federated_retrieve(Q, limit=5, domain_key=DOMAIN))
    assert served == local and loud in refs(ask(limit=8))


# --- the measured gate --------------------------------------------------------
def test_eval_set_is_well_formed():
    cases = living_eval.load_cases()
    ids = [c["id"] for c in cases]
    assert len(ids) == len(set(ids)) and {c["split"] for c in cases} == {"dev", "heldout"}
    keys = {c["id"]: {s["k"] for s in c["shards"]} for c in cases}
    for c in cases:
        assert {c["want"], *c["below"], *c["present"], *c["absent"]} <= keys[c.get("reuse") or c["id"]]


@pytest.mark.parametrize("path, floor", [("core", 0.75), ("federated", 0.74)])
def test_living_recall_gate(monkeypatch, path, floor):
    """Measured 2026-12-28: core 22/58 -> 45/58, federated 17/56 -> 43/56."""
    monkeypatch.delenv("NOUGEN_LIVING_RANK", raising=False)
    rep = living_eval.run(path, repeat=1)
    detail = json.dumps(rep["failed"])
    assert rep["overall"]["passed"] / rep["overall"]["n"] >= floor, detail
    assert rep["by_kind"]["replaced"]["passed"] >= 9, detail  # one true link is refused by the control group
    for kind in ("title_correction", "authority", "history", "exact"):
        assert rep["by_kind"][kind]["passed"] == rep["by_kind"][kind]["n"], detail


@pytest.mark.parametrize("order", [(0, 1, 2), (2, 1, 0), (1, 0, 2)])
def test_a_disputed_ruling_that_was_itself_replaced_still_outranks_the_claim(order):
    """Ruling A, a weaker newer claim B against it, and A's real replacement C."""
    a = {"_db_index": 1, "id": 1, "timestamp": "2026-01-01", "s": 1.0, "_replaced_by": (1, 3), "_replaced_whole": True}
    b = {"_db_index": 1, "id": 2, "timestamp": "2026-03-01", "s": 0.8, "_outranked_by": (1, 1)}
    c = {"_db_index": 1, "id": 3, "timestamp": "2026-02-01", "s": 0.3}
    lr.settle([[a, b, c][i] for i in order], "s")
    assert c["s"] == 0.3 and c["s"] > a["s"] > b["s"]


@pytest.mark.parametrize("claim_age", [1, 8])
def test_a_note_against_a_replaced_ruling_never_leads_through_recall(vault, claim_age):
    """The note is newer than the current ruling in one case and older in the other."""
    old = put("Parcel scanner channel", OLD, 20, kind="DECISION")
    current = put("Scanner change", NEW + " Background on the base unit, the walk and the vendor call." * 60, 4,
                  kind="DECISION", tags=[pinned(old)], utility=0.5)
    note = put("Scanner note", "The parcel scanner uses channel two. Which channel does the parcel scanner use: "
               "channel two.", claim_age, tags=[pinned(old)])
    order = refs(ask())
    assert order[0] == current and old not in order
    assert note not in order or order.index(note) > 0


def test_a_forgotten_correction_hands_the_answer_back(vault):
    old = put("Parcel scanner channel", OLD, 20)
    new = put(f"Correction to {old}: parcel scanner channel", NEW, 2)
    assert refs(ask())[0] == new
    sid, db = (int(x) for x in new.split("@db"))
    row = core.get_shard_by_id(sid, db)
    digest = core.CanonicalShardRef.compute_hash(row["domain_key"] or "", row["title"], row["content"], row["timestamp"])
    assert core.shards_forget(core.CanonicalShardRef(db_index=db, shard_id=sid, content_hash=digest))
    hits = ask()
    assert refs(hits)[0] == old and not hits[0].get("superseded_by")
