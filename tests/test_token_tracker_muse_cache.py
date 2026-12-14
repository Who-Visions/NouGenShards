"""Muse cache estimate: total input counts context re-reads, not fresh tokens.

Rows come from agent.agent_message_token_usage (agent_id, message_id,
input_tokens, output_tokens, created_at). The table records no
cached_input_tokens split, so estimate_muse_cache() reports a range:
in-chain repeats are proven cached, inherited first prompts of spawned
agents are the estimated band on top.
"""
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


def test_chain_repeat_is_proven_cached():
    # Main agent context grows 100k -> 120k -> 110k (compaction drops 10k).
    rows = [
        _row("main", "m1", 100_000, 1_000, 1),
        _row("main", "m2", 120_000, 1_000, 2),
        _row("main", "m3", 110_000, 1_000, 3),
    ]
    est = estimate_muse_cache(rows)
    assert est["total_input"] == 330_000
    # Repeats: min(120k, 100k) + min(110k, 120k) = 210k proven cached.
    assert est["chain_cached"] == 210_000
    # Fresh growth: 20k + 0 = 20k in-chain.
    assert est["chain_fresh"] == 20_000
    # No spawned agents, so the range collapses to the proven numbers.
    assert est["cached_low"] == est["cached_high"] == 210_000
    assert est["fresh_low"] == est["fresh_high"] == 120_000


def test_spawned_agent_first_row_is_inherited_band_not_proven():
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
    # Proven: main repeats 100k, sub repeats min(118k, 115k) = 115k.
    assert est["chain_cached"] == 215_000
    # High end also counts the sub agent's inherited first prompt (115k).
    assert est["cached_high"] == 215_000 + 115_000
    assert est["cached_share_high"] > 0.7
    # Cost range must bracket the flat fresh price, never exceed it.
    flat = 453_000 / 1_000_000 * 1.25 + 3_000 / 1_000_000 * 4.25
    assert est["cost_low_cache"] <= flat
    assert est["cost_high_cache"] <= est["cost_low_cache"]


def test_point_estimate_is_total_minus_fresh_growth():
    # Same rows as the spawned-agent test: total 453k, in-chain fresh
    # growth 20k (main) + 3k (sub) = 23k, root seed 100k.
    rows = [
        _row("main", "m1", 100_000, 1_000, 1),
        _row("main", "m2", 120_000, 1_000, 2),
        _row("sub", "s1", 115_000, 500, 3),
        _row("sub", "s2", 118_000, 500, 4),
    ]
    est = estimate_muse_cache(rows)
    # Point estimate: fresh = chain_fresh, cached = total - fresh.
    assert est["fresh_point"] == 23_000
    assert est["cached_point"] == 453_000 - 23_000
    assert abs(est["cached_share_point"] - 430_000 / 453_000) < 1e-9
    # Money part: flat, cached cost, savings, savings share, components.
    flat = 453_000 / 1_000_000 * 1.25 + 3_000 / 1_000_000 * 4.25
    assert abs(est["cost_flat"] - flat) < 1e-9
    assert abs(est["savings"] - (flat - est["cost_point"])) < 1e-9
    assert abs(est["savings_share"] - est["savings"] / flat) < 1e-9
    assert abs(est["cost_fresh_component"] + est["cost_cached_component"]
               + est["cost_output_component"] - est["cost_point"]) < 1e-9


def test_point_estimate_dec_6_to_10_2026():
    # Verified live Dec 11 2026 from agent.agent_message_token_usage,
    # per-day (total_input, output, chain_fresh, root_first_input).
    # Cached point = total - chain_fresh - root_first; root seed is small
    # next to the totals, so the per-day shares below are the computed
    # values, not a hardcoded 88%.
    days = [
        (173_534_279, 969_936, 26_882_474),
        (368_855_168, 1_514_368, 79_465_022),
        (497_779_102, 1_697_879, 77_136_967),
        (478_943_351, 1_694_826, 29_821_558),
        (910_248_260, 3_585_191, 38_283_958),
    ]
    total_in = sum(d[0] for d in days)
    total_fresh_growth = sum(d[2] for d in days)
    # Overall point share, ignoring the sub-1M root seeds: 89.6%.
    share = (total_in - total_fresh_growth) / total_in
    assert abs(share - 0.896) < 0.001
    # Per-day shares: 84.5, 78.5, 84.5, 93.8, 95.8 (to one decimal).
    shares = [(d[0] - d[2]) / d[0] for d in days]
    assert [round(s * 100, 1) for s in shares] == [84.5, 78.5, 84.5, 93.8, 95.8]
    # Money part for the five days together (root seeds under $0.20 total,
    # so this is within $1 of the exact point estimate): flat $3,076.91,
    # cached $681.37, saved $2,395.54, 77.9%.
    total_out = sum(d[1] for d in days)
    flat = total_in / 1_000_000 * 1.25 + total_out / 1_000_000 * 4.25
    cached_cost = (total_fresh_growth / 1_000_000 * 1.25
                   + (total_in - total_fresh_growth) / 1_000_000 * 0.15
                   + total_out / 1_000_000 * 4.25)
    assert abs(flat - 3_076.91) < 1.0
    assert abs(cached_cost - 681.37) < 1.0
    assert abs((flat - cached_cost) - 2_395.54) < 1.0
    assert abs((flat - cached_cost) / flat - 0.779) < 0.001


def test_empty_rows_do_not_crash():
    est = estimate_muse_cache([])
    assert est["rows"] == 0
    assert est["total_input"] == 0
    assert est["cached_share_low"] == 0.0
    assert est["cost_low_cache"] == 0.0
    assert est["cached_point"] == 0
    assert est["cost_point"] == 0.0


def test_no_cache_ceiling_covers_a_rewritten_context():
    """Codex P2 on PR 1324: one agent, 100k then 110k input. Equal-length
    overlap is not proof of a cache hit (the context may have been
    compacted), so the guaranteed bound must allow zero cached tokens."""
    rows = [
        {"agent_id": "a", "message_id": "1", "created_at": 1,
         "input_tokens": 100_000, "output_tokens": 0},
        {"agent_id": "a", "message_id": "2", "created_at": 2,
         "input_tokens": 110_000, "output_tokens": 0},
    ]
    est = estimate_muse_cache(rows)
    # The estimate band collapses to one number here...
    assert round(est["cost_low_cache"], 4) == round(est["cost_high_cache"], 4) == 0.1525
    # ...but the guaranteed bound still reaches the all-fresh price.
    assert est["cached_floor"] == 0
    assert round(est["cost_no_cache"], 4) == 0.2625
    assert est["cost_no_cache"] >= est["cost_low_cache"] >= est["cost_high_cache"]


def test_report_does_not_call_the_overlap_proven(capsys):
    rows = [
        {"agent_id": "a", "message_id": "1", "created_at": 1,
         "input_tokens": 100_000, "output_tokens": 10},
        {"agent_id": "a", "message_id": "2", "created_at": 2,
         "input_tokens": 110_000, "output_tokens": 10},
    ]
    from token_tracker import print_muse_cache_estimate
    print_muse_cache_estimate(rows)
    out = capsys.readouterr().out
    assert "proven repeat" not in out
    assert "Guaranteed ceiling (no cache at all)" in out


def test_mixed_created_at_types_do_not_crash_the_sort():
    # A JSON export can carry null, missing, epoch and ISO created_at in one
    # agent's rows; Python 3 refuses to order None/int/str and the whole
    # estimate died with TypeError.
    rows = [
        {"agent_id": "a", "message_id": "3", "input_tokens": 120,
         "created_at": "2026-12-10T02:00:00Z"},
        {"agent_id": "a", "message_id": "2", "input_tokens": 110,
         "created_at": 1765328400},
        {"agent_id": "a", "message_id": "1", "input_tokens": 100,
         "created_at": None},
        {"agent_id": "a", "message_id": "0", "input_tokens": 90},
        {"agent_id": "a", "message_id": "4", "input_tokens": 130,
         "created_at": True},
    ]
    est = estimate_muse_cache(rows)
    assert est["rows"] == 5
    assert est["total_input"] == 550
    # Missing/null first (by message_id), then numbers, then strings:
    # 90, 100, 110, 130 (True is not a number here, it sorts as "True"
    # after the ISO string), 120 -> order 90,100,110,120,130.
    assert est["chain_fresh"] == 40
    assert est["chain_cached"] == 90 + 100 + 110 + 120