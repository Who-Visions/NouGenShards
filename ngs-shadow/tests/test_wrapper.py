import json, sys, time, uuid
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wrapper import Shadow

class FakeCLI:
    returncode = 0; stdout = "sharded fake"; stderr = ""

def make(tmp):
    s = Shadow(shadow_dir=Path(__file__).resolve().parents[1],
               log_path=tmp / "log.jsonl")
    s._cli = lambda args, stdin=None, timeout=180: FakeCLI()
    return s

def test_dual_write_findable_and_cycles(tmp_path):
    s = make(tmp_path)
    for i in range(3):
        term = f"shadowtest{uuid.uuid4().hex[:12]}"
        r = s.remember(f"Shadow dual-write probe {term} cycle {i}", tags=["ngs-shadow-test"])
        assert r["sql_ok"] and r["ngs_ok"], r
        assert r["vec_dim"] > 0
        v = s._open_ngs()
        t0 = time.perf_counter()
        res = v.recall(text=term, k=3)
        ms = (time.perf_counter()-t0)*1000
        s.close()
        assert res["hits"] and term in res["hits"][0]["body"], res["hits"][:1]
        assert ms < 1000, ms  # kw.idx warm after close, no cold trap
    lines = [json.loads(l) for l in open(tmp_path/"log.jsonl")]
    assert sum(1 for l in lines if l["op"]=="remember" and l["ngs_ok"]) == 3

def test_ngs_down_fallback(tmp_path):
    s = make(tmp_path)
    s.lib = "/nonexistent/lib.so"
    r = s.remember("Shadow fallback probe, SQL must survive", tags=["ngs-shadow-test"])
    assert r["sql_ok"] and not r["ngs_ok"] and "ngs_err" in r

def test_recall_compare_returns_sql(tmp_path):
    s = Shadow(log_path=tmp_path/"log.jsonl")  # real SQL search, read-only
    out = s.recall("Rixa open questions learning rounds", k=5)
    assert out["source"] == "sql-primary"
    assert out["compare"]["ngs_ok"], out["compare"]
    assert "title_overlap" in out["compare"] and out["compare"]["ngs_ms"] > 0
    lines = [json.loads(l) for l in open(tmp_path/"log.jsonl")]
    assert lines[-1]["op"] == "recall"

if __name__ == "__main__":
    import tempfile
    for fn in [test_dual_write_findable_and_cycles, test_ngs_down_fallback,
               test_recall_compare_returns_sql]:
        with tempfile.TemporaryDirectory() as d:
            fn(Path(d)); print(fn.__name__, "PASS")
