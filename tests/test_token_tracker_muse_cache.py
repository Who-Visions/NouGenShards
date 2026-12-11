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


def test_empty_rows_do_not_crash():
    est = estimate_muse_cache([])
    assert est["rows"] == 0
    assert est["total_input"] == 0
    assert est["cached_share_low"] == 0.0
    assert est["cost_low_cache"] == 0.0
