"""nougentube_ingest answers with a job id at once; a repeat rejoins the same job."""
import threading
import time

import app


def _wait(job_id, until=("done", "error"), timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        job = app.nougentube_job(job_id)
        if job["status"] in until:
            return job
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} stuck: {app.nougentube_job(job_id)}")


def _fn(tool):
    return getattr(tool, "fn", tool)


def test_ingest_returns_job_then_result(monkeypatch):
    monkeypatch.setattr(app, "_run_nougentube", lambda url, dry_run, limit: {"processed": 1})
    url = "https://www.youtube.com/watch?v=job0000000a"
    job = app._tube_job_submit(url, 1)
    assert job["job_id"].startswith("tube-") and job["status"] in ("queued", "running", "done")
    assert _wait(job["job_id"])["result"] == {"processed": 1}


def test_repeat_while_running_does_not_start_a_second_ingest(monkeypatch):
    gate, calls = threading.Event(), []

    def slow(url, dry_run, limit):
        calls.append(url)
        gate.wait(5)
        return {"processed": 1}

    monkeypatch.setattr(app, "_run_nougentube", slow)
    url = "https://www.youtube.com/watch?v=job0000000b"
    first = app._tube_job_submit(url, 1)
    _wait(first["job_id"], until=("running",))
    second = app._tube_job_submit(url, 1)
    assert second["job_id"] == first["job_id"] and second.get("repeat") is True
    gate.set()
    _wait(first["job_id"])
    assert len(calls) == 1


def test_errors_are_reported_not_raised(monkeypatch):
    def boom(url, dry_run, limit):
        raise RuntimeError("upstream 524")

    monkeypatch.setattr(app, "_run_nougentube", boom)
    job = app._tube_job_submit("https://www.youtube.com/watch?v=job0000000c", 1)
    done = _wait(job["job_id"])
    assert done["status"] == "error" and "524" in done["error"]


def test_unknown_job():
    assert app.nougentube_job("tube-nope")["status"] == "unknown"


def test_preview_min_views_filtering_everything_out_is_zero_results_not_error(monkeypatch):
    """App-level regression: a valid search whose rows all fall below min_views
    returns the normal preview shape with zero results; it must not raise the
    empty-playlist error (that is only for a source with no videos at all)."""
    import importlib.util
    import sys
    from pathlib import Path

    tool_path = Path(__file__).resolve().parents[1] / "tools" / "nougentube.py"
    spec = importlib.util.spec_from_file_location("nougentube_app_regression", tool_path)
    tube = importlib.util.module_from_spec(spec)
    sys.modules["nougentube_app_regression"] = tube
    spec.loader.exec_module(tube)

    entries = [
        {"id": "aaaaaaaaaaa", "title": "small", "view_count": 10},
        {"id": "bbbbbbbbbbb", "title": "also small", "view_count": 20},
    ]

    class FakeYDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=False):
            return {"entries": entries}

    fake = type(sys)("yt_dlp")
    fake.YoutubeDL = FakeYDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)
    monkeypatch.setattr(app, "_load_nougentube", lambda: tube)
    monkeypatch.setattr(
        tube, "process_video",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("nothing matched, nothing to process")),
    )

    out = app._run_nougentube(
        "https://www.youtube.com/results?search_query=xqc",
        dry_run=True, limit=5, sort="views", min_views=10**9,
    )
    assert out["results"] == [] and out["processed"] == 0
    assert out["matched"] == 0 and out["total"] == 2 and out["counts"] == {}
