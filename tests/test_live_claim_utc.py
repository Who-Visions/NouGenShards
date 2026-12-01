"""/live relays: claim ages are UTC, and a claim with an unusable TTL is reported, not dropped.

gorelay and nougen_relay read an offset-less created_utc as UTC. live.relays()
used naive .timestamp(), which reads it as host-local time, so on a UTC-5 host
a claim looked 5 h younger (still "active" after it expired) and on a UTC+ host
a live claim vanished early. A NaN/inf ttl_hours made the expiry compare False,
silently dropping the claim while the report still said complete.
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

from nougen_shards.live import LiveControlPlane, _utc_epoch


def _relays(tmp_path, **claim):
    claims = tmp_path / ".handoffs" / "claims"
    claims.mkdir(parents=True)
    (claims / "c1.json").write_text(json.dumps({"machine": "mondy", "agent": "codex", **claim}), encoding="utf-8")
    return LiveControlPlane(relay_root=tmp_path).relays()


def _naive_utc(hours_ago: float) -> str:
    stamp = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    return stamp.replace(tzinfo=None).isoformat(timespec="seconds")


def test_naive_stamp_past_ttl_is_expired(tmp_path):
    report = _relays(tmp_path, created_utc=_naive_utc(9), ttl_hours=8)
    assert report["active_claims"] == []
    assert report["errors"] == []


def test_naive_stamp_inside_ttl_is_active(tmp_path):
    report = _relays(tmp_path, created_utc=_naive_utc(7), ttl_hours=8)
    assert len(report["active_claims"]) == 1


@pytest.mark.parametrize("suffix", ["Z", "+00:00", ""])
def test_utc_epoch_same_instant_for_every_utc_spelling(suffix):
    assert _utc_epoch("2026-12-01T12:00:00" + suffix) == datetime(2026, 12, 1, 12, tzinfo=timezone.utc).timestamp()


def test_offset_stamp_keeps_its_offset():
    assert _utc_epoch("2026-12-01T07:00:00-05:00") == _utc_epoch("2026-12-01T12:00:00Z")


@pytest.mark.parametrize("ttl", ["nan", "inf", "-inf"])
def test_non_finite_ttl_is_an_error_not_a_silent_drop(tmp_path, ttl):
    report = _relays(tmp_path, created_utc=_naive_utc(1) + "Z", ttl_hours=ttl)
    assert report["active_claims"] == []
    assert len(report["errors"]) == 1
    assert "ttl_hours" in report["errors"][0]["error"]
    assert report["complete"] is False
