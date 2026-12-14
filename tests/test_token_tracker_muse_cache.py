"""Muse cache reports conditional estimates, never measured splits."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from token_tracker import estimate_muse_cache


def _row(agent, msg, inp, out=0, ts=0):
    return {
        "agent_id": agent,
        "message_id": msg,
        "input_tokens": inp,
        "output_tokens": out,
        "created_at": ts,
    }


def test_compaction_does_not_establish_cache_floor():
    # Main agent context grows 100k -> 120k -> 110k (compaction drops 10k).
    rows = [
        _row("main", "m1", 100_000, 1_000, 1),
        _row("main", "m2", 120_000, 1_000, 2),
        _row("main", "m3", 110_000, 1_000, 3),
    ]
    est = estimate_muse_cache(rows)
    assert est["total_input"] == 330_000
    # Repeats: min(120k, 100k) + min(110k, 120k) = 210k hypothetical overlap.
    assert est["chain_cached"] == 210_000
    # Fresh growth: 20k + 0 = 20k in-chain.
    assert est["chain_fresh"] == 20_000
    assert est["cached_low"] == 0
    assert est["cached_high"] == 330_000
    assert est["cached_point"] == 210_000
    assert est["fresh_low"] == 0 and est["fresh_high"] == 330_000
    assert est["cost_low_cache"] == est["cost_flat"]


def test_spawned_agent_first_row_is_not_assumed_cached():
    rows = [
        _row("main", "m1", 100_000, 1_000, 1),
        _row("main", "m2", 120_000, 1_000, 2),
        # Spawned agent re-reads ~115k of the parent context on its first turn.
        _row("sub", "s1", 115_000, 500, 3),
        _row("sub", "s2", 118_000, 500, 4),
    ]
    est = estimate_muse_cache(rows)
    assert est["total_input"] == 453_000
    assert est["agents"] == 2
    # Hypothesis: main overlaps 100k, sub repeats min(118k, 115k) = 115k.
    assert est["chain_cached"] == 215_000
    assert est["inherited_first_row_input"] == 115_000
    assert est["cached_point"] == 215_000
    assert est["cached_share_high"] == 1.0
    # Cost range must bracket the flat fresh price, never exceed it.
    flat = 453_000 / 1_000_000 * 1.25 + 3_000 / 1_000_000 * 4.25
    assert est["cost_low_cache"] <= flat
    assert est["cost_high_cache"] <= est["cost_low_cache"]


def test_point_estimate_excludes_all_first_observations():
    # Same rows as the spawned-agent test: total 453k, in-chain fresh
    # growth 20k (main) + 3k (sub) = 23k, root seed 100k.
    rows = [
        _row("main", "m1", 100_000, 1_000, 1),
        _row("main", "m2", 120_000, 1_000, 2),
        _row("sub", "s1", 115_000, 500, 3),
        _row("sub", "s2", 118_000, 500, 4),
    ]
    est = estimate_muse_cache(rows)
    assert est["fresh_point"] == 238_000
    assert est["cached_point"] == 215_000
    assert abs(est["cached_share_point"] - 215_000 / 453_000) < 1e-9
    # Money part: flat, cached cost, savings, savings share, components.
    flat = 453_000 / 1_000_000 * 1.25 + 3_000 / 1_000_000 * 4.25
    assert abs(est["cost_flat"] - flat) < 1e-9
    assert abs(est["savings"] - (flat - est["cost_point"])) < 1e-9
    assert abs(est["savings_share"] - est["savings"] / flat) < 1e-9
    assert abs(est["cost_fresh_component"] + est["cost_cached_component"]
               + est["cost_output_component"] - est["cost_point"]) < 1e-9


def test_single_cold_observation_is_not_counted_as_a_cache_hit():
    est = estimate_muse_cache([_row("main", "m1", 100_000)])
    assert est["cached_low"] == est["cached_point"] == 0
    assert est["fresh_point"] == 100_000
    assert est["cost_point"] == est["cost_flat"]
    assert est["measurement"] == "estimated"


def test_cost_bounds_allow_a_wholly_rewritten_prompt():
    est = estimate_muse_cache([_row("main", "a", 100_000), _row("main", "b", 110_000, ts=1)])
    assert abs(est["cost_low_cache"] - 0.2625) < 1e-9
    assert abs(est["cost_point"] - 0.1525) < 1e-9
    assert est["cost_high_cache"] <= est["cost_point"] <= est["cost_low_cache"]


def test_empty_rows_do_not_crash():
    est = estimate_muse_cache([])
    assert est["rows"] == 0
    assert est["total_input"] == 0
    assert est["cached_share_low"] == 0.0
    assert est["cost_low_cache"] == 0.0
    assert est["cached_point"] == 0
    assert est["cost_point"] == 0.0
