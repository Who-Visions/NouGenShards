import json, sys, time, uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wrapper import Shadow


class FakeCLI:
    returncode = 0
    stdout = '{"captured": true, "shard_id": 7, "db_index": 2}'
    stderr = ""


def make(tmp):
    s = Shadow(
        shadow_dir=Path(__file__).resolve().parents[1], log_path=tmp / "log.jsonl"
    )
    s._cli = lambda args, stdin=None, timeout=180: FakeCLI()
    return s


def test_dual_write_findable_and_cycles(tmp_path):
    s = make(tmp_path)
    for i in range(3):
        term = f"shadowtest{uuid.uuid4().hex[:12]}"
        r = s.remember(
            f"Shadow dual-write probe {term} cycle {i}", tags=["ngs-shadow-test"]
        )
        assert r["sql_ok"] and r["ngs_ok"], r
        assert r["vec_dim"] > 0
        v = s._open_ngs()
        t0 = time.perf_counter()
        res = v.recall(text=term, k=3)
        ms = (time.perf_counter() - t0) * 1000
        s.close()
        assert res["hits"] and term in res["hits"][0]["body"], res["hits"][:1]
        assert ms < 1000, ms  # kw.idx warm after close, no cold trap
    lines = [json.loads(line) for line in open(tmp_path / "log.jsonl")]
    assert sum(1 for line in lines if line["op"] == "remember" and line["ngs_ok"]) == 3


def test_ngs_down_fallback(tmp_path):
    s = make(tmp_path)
    s.lib = "/nonexistent/lib.so"
    r = s.remember("Shadow fallback probe, SQL must survive", tags=["ngs-shadow-test"])
    assert r["sql_ok"] and not r["ngs_ok"] and "ngs_err" in r


def test_recall_compare_returns_sql(tmp_path):
    s = Shadow(log_path=tmp_path / "log.jsonl")  # real SQL search, read-only
    out = s.recall("Rixa open questions learning rounds", k=5)
    assert out["source"] == "sql-primary"
    assert out["compare"]["ngs_ok"], out["compare"]
    assert "title_overlap" in out["compare"] and out["compare"]["ngs_ms"] > 0
    lines = [json.loads(line) for line in open(tmp_path / "log.jsonl")]
    assert lines[-1]["op"] == "recall"


def test_capture_failure_stops_shadow(tmp_path):
    import pytest

    s = make(tmp_path)
    s._cli = lambda *args, **kwargs: type(
        "Result",
        (),
        {
            "returncode": 0,
            "stdout": '{"captured": false, "reason": "error"}',
            "stderr": "",
        },
    )()
    s._embed = lambda text: pytest.fail("shadow write attempted")
    with pytest.raises(RuntimeError, match="SQL primary write failed"):
        s.remember("failed capture")
    assert not (tmp_path / "log.jsonl").exists()


def test_empty_text_rejected(tmp_path):
    import pytest

    with pytest.raises(ValueError, match="empty"):
        make(tmp_path).remember("   ")


def test_dual_write_uses_sql_title_and_logs_ids(tmp_path):
    s = make(tmp_path)
    written = []

    class Vault:
        def remember_many(self, facts, **kwargs):
            written.extend(facts)
            return ["ngs-8"]

    s._embed = lambda text: [1.0]
    s._open_ngs = lambda: Vault()
    result = s.remember(
        "a long body with a title over thirty characters", title="caller title"
    )
    assert written[0]["title"] == "a long body with a title over thirty characters"[:30]
    assert result["sql_id"] == 7 and result["sql_db"] == 2
    assert result["ngs_id"] == "ngs-8"
    line = json.loads((tmp_path / "log.jsonl").read_text())
    assert line["sql_id"] == 7 and line["ngs_id"] == "ngs-8"


def test_recall_plain_text_and_body_correlation(tmp_path):
    s = make(tmp_path)
    query = "march"
    body = "long body that has a title unlike its SQL counterpart"
    calls = []

    def cli(args, **kwargs):
        calls.append(args)
        return type(
            "Result",
            (),
            {
                "returncode": 0,
                "stdout": json.dumps(
                    [{"id": 7, "title": "SQL title", "content": body}]
                ),
                "stderr": "",
            },
        )()

    class Vault:
        def recall(self, **kwargs):
            return {
                "hits": [{"title": "NGS title", "body": body, "score": 0.5}],
                "arms_complete": 1,
                "abstained": False,
                "timed_out": False,
            }

    s._cli = cli
    s._embed = lambda text: [1.0]
    s._open_ngs = lambda: Vault()
    out = s.recall(query)
    assert "--no-window" in calls[0]
    assert out["compare"]["body_overlap"] == 1
    assert out["hits"][0]["title"] == "SQL title"


if __name__ == "__main__":
    import tempfile

    for fn in [
        test_dual_write_findable_and_cycles,
        test_ngs_down_fallback,
        test_recall_compare_returns_sql,
    ]:
        with tempfile.TemporaryDirectory() as d:
            fn(Path(d))
            print(fn.__name__, "PASS")
