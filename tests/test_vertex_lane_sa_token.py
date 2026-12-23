import os, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import vertex_lane as v


def test_service_account_token_used_before_gcloud(monkeypatch):
    monkeypatch.setattr(v, "_sa_token", lambda: ("sa-token", time.time() + 3600))
    monkeypatch.setattr(v.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("gcloud called")))
    assert v.access_token(force=True) == "sa-token"


def test_gcloud_fallback_when_no_service_account(monkeypatch):
    class R:
        returncode, stdout, stderr = 0, "gc-token\n", ""
    monkeypatch.setattr(v, "_sa_token", lambda: None)
    monkeypatch.setattr(v.subprocess, "run", lambda *a, **k: R())
    assert v.access_token(force=True) == "gc-token"


def test_near_expiry_service_account_token_falls_back(monkeypatch):
    class R:
        returncode, stdout, stderr = 0, "gc-token\n", ""
    monkeypatch.setattr(v, "_sa_token", lambda: ("stale", time.time() + 100))
    monkeypatch.setattr(v.subprocess, "run", lambda *a, **k: R())
    assert v.access_token(force=True) == "gc-token"
