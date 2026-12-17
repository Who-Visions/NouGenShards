import importlib.util
from pathlib import Path

from nougen_shards import context_call as cc

_spec = importlib.util.spec_from_file_location("ngcc_bench", Path(__file__).resolve().parents[1] / "tools" / "ngcc_bench.py")
bench = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bench)


def test_common_prefix():
    assert bench.common_prefix_chars("abcd", "abxy") == 2
    assert bench.common_prefix_chars("", "abc") == 0


def test_paired_rows_share_recall_and_label_estimates(monkeypatch, tmp_path):
    monkeypatch.setenv("NGCC_CACHE_DIR", str(tmp_path))
    shards = [{"id": 1, "_db_index": 2, "title": "t", "content": "same evidence"}]

    def fake_call(prompt, session_id=""):
        return {"id": f"cc-{session_id}", "identity": {"lane": "l", "node": "n"},
                "recall": {"tier": "node", "shards": shards}, "local": {}, "blockers": [], "repairs": []}

    monkeypatch.setattr(cc, "format_block", lambda res: f"[NouGen context call {res['id']}]\nshard 1@db2 same evidence\n")
    count, name = bench._counter("estimate")
    rows = bench.run(["one", "two"], count, call=fake_call)
    assert [r["shards"] for r in rows] == [1, 1]
    assert rows[0]["ngcc_cacheable"] == 0 and rows[1]["ngcc_cacheable"] > 0
    s = bench.summarize(rows, name)
    assert s["counter"] == "estimate" and s["provider_measured"] is False
    assert s["ngcc_cacheable_share"] > s["legacy_cacheable_share"]
