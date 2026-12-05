"""Rank-first FTS fetch must return exactly what the joined statement returns.

The keyword lane used to join ``shards`` to ``shards_fts`` and apply the domain
and ingest filters to every matching row before ``ORDER BY bm25 LIMIT``. A
broad any-term match made that the hot statement of a recall. The rank-first
form ranks inside the FTS index, then filters a short id list. These tests pin
the two forms to the same ids in the same order, including the underfill
fallback, and pin the scan deadline below the recall deadline.
"""
# pylint: disable=duplicate-code, protected-access, redefined-outer-name
import tempfile
from pathlib import Path

import pytest

import nougen_shards.core as shards

WEIGHTS = (5.0, 1.0)
INGEST_TYPE = "PAPER"


@pytest.fixture
def vault(monkeypatch):
    """Synthetic single-DB vault: mixed domains, ingest rows, bm25 ties."""
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)
        monkeypatch.setattr(shards, "GLOBAL_DIR", temp_path)
        monkeypatch.setattr(shards, "get_db_path",
                            lambda index: temp_path / f"test_shards_{index}.db")
        monkeypatch.setattr(shards, "bulk_ingest_event_types", lambda: [INGEST_TYPE])
        monkeypatch.delenv("NOUGEN_FTS_RANK_OVERFETCH", raising=False)
        shards.init_db(1)
        conn = shards.get_connection(1)
        rows = []
        n = 0

        def add(event_type, title, content, domain):
            nonlocal n
            n += 1
            rows.append((f"2026-01-01T00:00:{n % 60:02d}Z", event_type, title, content,
                         f"hash-{n}", domain))

        # Ingest rows dominate and rank best (both terms, in the title too),
        # so the head of the global ranking is mostly filtered out.
        for k in range(120):
            add(INGEST_TYPE if k % 2 else "paper", "alpha beta survey",
                f"alpha beta alpha beta corpus entry {k}", "global")
        # Identical text => identical bm25: order must fall to id ASC.
        for _ in range(30):
            add("KNOWLEDGE", "alpha note", "alpha appears once in this memory", "global")
        for _ in range(30):
            add("KNOWLEDGE", "alpha note", "alpha appears once in this memory", "project")
        # Varied strength rows across both domains.
        for k in range(40):
            add("MILESTONE", f"beta entry {k}", "beta " * (1 + k % 5) + "gamma filler text",
                "global" if k % 3 else "project")
        # Rows matching neither term.
        for k in range(20):
            add("KNOWLEDGE", f"unrelated {k}", "nothing to see in this row", "global")
        conn.executemany(
            "INSERT INTO shards (timestamp, event_type, title, content, file_hash, domain_key) "
            "VALUES (?, ?, ?, ?, ?, ?)", rows)
        conn.commit()
        conn.close()
        ro = shards.get_readonly_connection(1)
        yield ro
        ro.close()


def _ids(rows):
    return [r["id"] for r in rows]


def _both(conn, match, limit, domain, include_research=False):
    old = shards._fts_joined_fetch(conn, match, limit, domain, include_research, WEIGHTS)
    new = shards._fts_rank_first_fetch(conn, match, limit, domain, include_research, WEIGHTS)
    return old, new


def _count_joined(monkeypatch):
    calls = []
    real = shards._fts_joined_fetch

    def spy(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)
    monkeypatch.setattr(shards, "_fts_joined_fetch", spy)
    return calls, real


MATCHES = [
    ("single token", '"alpha"'),
    ("implicit AND", '"alpha" "beta"'),
    ("OR retry", '"alpha" OR "beta" OR "gamma"'),
]


@pytest.mark.parametrize("overfetch", ["1", "3", "200"])
def test_same_ids_same_order(vault, monkeypatch, overfetch):
    """Every filter, limit and cap combination returns the reference rows in order."""
    monkeypatch.setenv("NOUGEN_FTS_RANK_OVERFETCH", overfetch)
    checked = 0
    for label, match in MATCHES:
        for domain in ("global", "project", "*", None, "absent"):
            for limit in (1, 5, 20, 400):
                for include_research in (False, True):
                    old, new = _both(vault, match, limit, domain, include_research)
                    where = (label, domain, limit, include_research)
                    assert _ids(new) == _ids(old), where
                    assert [dict(r) for r in new] == [dict(r) for r in old], where
                    checked += len(old)
    assert checked > 0


def test_fixture_exercises_filters_and_ties(vault):
    """Guard the fixture: filters really drop rows and bm25 ties really occur."""
    everything = shards._fts_joined_fetch(vault, '"alpha" OR "beta"', 1000, "*", True, WEIGHTS)
    filtered = shards._fts_joined_fetch(vault, '"alpha" OR "beta"', 1000, "global", False, WEIGHTS)
    assert len(filtered) < len(everything)
    # The lowercase 'paper' rows are excluded too (case-insensitive filter).
    assert all(r["event_type"].upper() != INGEST_TYPE for r in filtered)
    scores = [r["bm25_score"] for r in filtered]
    assert len(set(scores)) < len(scores), "fixture must contain bm25 ties"
    tied = [r["id"] for r in filtered if r["bm25_score"] == scores[-1]]
    assert tied == sorted(tied)


def test_underfill_at_cap_falls_back_to_joined(vault, monkeypatch):
    """Cap hit and filters starve the prefix: the joined form answers, not a thin list."""
    monkeypatch.setenv("NOUGEN_FTS_RANK_OVERFETCH", "1")
    calls, real = _count_joined(monkeypatch)
    match = '"alpha" OR "beta"'
    new = shards._fts_rank_first_fetch(vault, match, 20, "global", False, WEIGHTS)
    assert calls, "underfilled + capped must use the joined fallback"
    old = real(vault, match, 20, "global", False, WEIGHTS)
    assert _ids(new) == _ids(old)
    assert len(new) == 20


def test_no_fallback_when_prefix_fills_or_matches_exhausted(vault, monkeypatch):
    """Rank-first answers alone when it filled the limit or saw every match."""
    calls, _ = _count_joined(monkeypatch)
    monkeypatch.setenv("NOUGEN_FTS_RANK_OVERFETCH", "200")
    filled = shards._fts_rank_first_fetch(vault, '"alpha" OR "beta"', 20, "global", False, WEIGHTS)
    assert len(filled) == 20
    # Underfilled but not capped: every match was ranked, nothing more exists.
    sparse = shards._fts_rank_first_fetch(vault, '"gamma"', 400, "project", False, WEIGHTS)
    assert 0 < len(sparse) < 400
    assert shards._fts_rank_first_fetch(vault, '"zzznomatch"', 20, "global", False, WEIGHTS) == []
    assert not calls


def test_overfetch_zero_disables_rank_first(vault, monkeypatch):
    """NOUGEN_FTS_RANK_OVERFETCH=0 is the switch back to the joined statement."""
    monkeypatch.setenv("NOUGEN_FTS_RANK_OVERFETCH", "0")
    calls, _ = _count_joined(monkeypatch)
    rows = shards._fts_rank_first_fetch(vault, '"alpha"', 5, "global", False, WEIGHTS)
    assert len(rows) == 5 and len(calls) == 1


def test_overfetch_env_resolution(monkeypatch):
    """Env first; a bad value falls back to the module constant."""
    monkeypatch.delenv("NOUGEN_FTS_RANK_OVERFETCH", raising=False)
    assert shards._fts_rank_overfetch() == shards._FTS_RANK_OVERFETCH_FALLBACK
    monkeypatch.setenv("NOUGEN_FTS_RANK_OVERFETCH", "7")
    assert shards._fts_rank_overfetch() == 7
    monkeypatch.setenv("NOUGEN_FTS_RANK_OVERFETCH", "lots")
    assert shards._fts_rank_overfetch() == shards._FTS_RANK_OVERFETCH_FALLBACK
    monkeypatch.setenv("NOUGEN_FTS_RANK_OVERFETCH", "-4")
    assert shards._fts_rank_overfetch() == 0


def test_keyword_lane_end_to_end_matches_reference(vault, monkeypatch):
    """The lane itself returns the same shard ids with rank-first on and off."""
    monkeypatch.setattr(shards, "MAX_DB_COUNT", 1)
    monkeypatch.setenv("NOUGEN_RETRIEVE_DB_WORKERS", "1")

    def run(overfetch):
        monkeypatch.setenv("NOUGEN_FTS_RANK_OVERFETCH", overfetch)
        return [(r["id"], r.get("_or_retry", False))
                for r in shards._keyword_retrieve("alpha gamma", limit=10, domain_key="global")]
    reference = run("0")
    assert reference
    assert run("200") == reference
    assert run("1") == reference


@pytest.mark.parametrize("recall,margin", [
    (None, None), ("20", "2"), ("3", None), ("3", "10"), ("0.5", None),
    ("60", "0.25"), ("20", "0"), ("20", "-5"), ("20", "junk"), ("junk", None),
    ("-1", None), ("1", "1"),
])
def test_scan_ceiling_always_below_recall_deadline(monkeypatch, recall, margin):
    """Whatever the env says, a slow scan is dropped before the lane is skipped."""
    for name, value in (("NOUGEN_RECALL_DEADLINE_S", recall),
                        ("NOUGEN_SCAN_DEADLINE_MARGIN_S", margin)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    deadline = shards.recall_deadline_s()
    ceiling = shards.scan_deadline_ceiling_s()
    assert deadline > 0
    assert 0 < ceiling < deadline
    for _ in range(50):
        assert 0 < shards._scan_deadline_s() <= ceiling


def test_scan_ceiling_tracks_recall_deadline(monkeypatch):
    """The ceiling is derived from the recall deadline, not a second constant."""
    monkeypatch.setenv("NOUGEN_SCAN_DEADLINE_MARGIN_S", "2")
    monkeypatch.setenv("NOUGEN_RECALL_DEADLINE_S", "20")
    assert shards.scan_deadline_ceiling_s() == pytest.approx(18.0)
    monkeypatch.setenv("NOUGEN_RECALL_DEADLINE_S", "40")
    assert shards.scan_deadline_ceiling_s() == pytest.approx(38.0)
    # Margin larger than the budget is clamped to half of it.
    monkeypatch.setenv("NOUGEN_RECALL_DEADLINE_S", "3")
    assert shards.scan_deadline_ceiling_s() == pytest.approx(1.5)


def test_run_db_scans_uses_derived_deadline(monkeypatch):
    """_run_db_scans waits no longer than the derived ceiling."""
    import time  # pylint: disable=import-outside-toplevel
    monkeypatch.setenv("NOUGEN_RECALL_DEADLINE_S", "0.6")
    monkeypatch.setenv("NOUGEN_SCAN_DEADLINE_MARGIN_S", "0.2")
    monkeypatch.setenv("NOUGEN_RETRIEVE_DB_WORKERS", "2")
    monkeypatch.setattr(shards, "MAX_DB_COUNT", 2)

    def scan(i):
        if i == 2:
            time.sleep(1.5)
        return ([i], False)
    started = time.monotonic()
    out = dict(shards._run_db_scans(scan, shards.EXACT_SCAN_LANE))
    elapsed = time.monotonic() - started
    assert out[1] == ([1], False)
    assert out[2] == ([], True)
    assert elapsed < 0.6 + 0.3


def test_rank_first_reads_one_snapshot_and_leaves_no_open_transaction(vault):
    """The three statements share a read transaction, and it is always closed."""
    statements = []
    vault.set_trace_callback(statements.append)
    try:
        rows = shards._fts_rank_first_fetch(vault, '"alpha"', 5, "global", False, WEIGHTS)
    finally:
        vault.set_trace_callback(None)
    assert len(rows) == 5
    assert statements[0].strip().upper() == "BEGIN"
    assert statements[-1].strip().upper() == "ROLLBACK"
    assert not vault.in_transaction
    with pytest.raises(Exception):
        shards._fts_rank_first_fetch(vault, '"unbalanced', 5, "global", False, WEIGHTS)
    assert not vault.in_transaction
