import time

from nougen_shards import subconscious
from nougen_shards.ngcc import StageContract, StageInput, compile_stage


def _contract(version="v1"):
    return StageContract(
        stage="02-outline", version=version,
        inputs=[StageInput("deck voice rules", "tone section", "keep voice")],
        process=["read inputs", "draft outline"], outputs=["output/outline.md"],
        permissions=["read:shards"], token_budget=4000,
    )


def _shards():
    return [
        {"id": 9, "db": 1, "title": "b", "content": "beta", "score": 0.9, "tags": []},
        {"id": 3, "db": 1, "title": "a", "content": "alpha", "score": 0.1, "tags": []},
    ]


def _no_falsified(monkeypatch):
    monkeypatch.setattr(subconscious, "_falsified_titles", lambda: frozenset())


def test_prefix_is_byte_stable_and_id_ordered(tmp_path, monkeypatch):
    _no_falsified(monkeypatch)
    kw = dict(identity="I am phoebus", routing="decks -> 02", cache_dir=tmp_path)
    a = compile_stage(_contract(), recall=lambda q: _shards(), live="run 1", **kw)
    b = compile_stage(_contract(), recall=lambda q: list(reversed(_shards())), live="run 2", **kw)
    assert a.prefix_hash == b.prefix_hash          # score/recall order does not move the prefix
    assert a.tail != b.tail                        # live data only in the tail
    assert a.prefix.index("[3@db1]") < a.prefix.index("[9@db1]")
    assert a.shard_refs == ["3@db1", "9@db1"]
    assert a.permissions == ["read:shards"] and a.l3_source == "recall"


def test_falsified_shards_are_dropped(tmp_path, monkeypatch):
    monkeypatch.setattr(subconscious, "_falsified_titles", lambda: frozenset({"b"}))
    shards = _shards()
    shards[0]["tags"] = [subconscious.INSIGHT_TAG]
    p = compile_stage(_contract(), identity="i", routing="r", recall=lambda q: shards, cache_dir=tmp_path)
    assert p.shard_refs == ["3@db1"] and p.dropped_falsified == 1


def test_deadline_serves_last_good_packet(tmp_path, monkeypatch):
    _no_falsified(monkeypatch)
    good = compile_stage(_contract(), identity="i", routing="r", recall=lambda q: _shards(), cache_dir=tmp_path)

    def slow(q):
        time.sleep(1.0)
        return []

    p = compile_stage(_contract(), identity="i", routing="r", recall=slow, deadline_s=0.05, cache_dir=tmp_path)
    assert p.l3_source == "fallback" and p.prefix_hash == good.prefix_hash


def test_no_cache_and_failing_recall_is_empty_not_crash(tmp_path, monkeypatch):
    _no_falsified(monkeypatch)

    def boom(q):
        raise RuntimeError("lane down")

    p = compile_stage(_contract("v2"), identity="i", routing="r", recall=boom, cache_dir=tmp_path)
    assert p.l3_source == "empty" and p.shard_refs == []


def test_over_budget_flag(tmp_path, monkeypatch):
    _no_falsified(monkeypatch)
    c = StageContract(stage="s", version="v", inputs=[], process=[], outputs=[], token_budget=10)
    p = compile_stage(c, identity="x" * 400, routing="r", recall=lambda q: [], cache_dir=tmp_path)
    assert p.over_budget
