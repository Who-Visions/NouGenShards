"""Offset-less ISO stamps are UTC, not host-local time.

lifecycle_watchdog._parse_iso called .astimezone() on a naive datetime and
auto_discovery.EvidenceEntry.is_expired called .timestamp() on one: both read the
stamp in the host's zone. On a UTC-5 host (mondy) an offset-less stamp landed 5 h
late, so an unclaimed message's grace window and an evidence entry's TTL ran 5 h
long (early on UTC+ hosts). Every writer stamps UTC, so naive values mean UTC.

To make the failure deterministic on any host (Windows has no time.tzset), the
module's ``datetime`` is swapped for a subclass whose naive .timestamp() and
.astimezone() behave as if the host were UTC-5 (L95).
"""
from datetime import datetime, timedelta, timezone

import pytest

from nougen_shards import auto_discovery, lifecycle_watchdog as wd

LOCAL_OFFSET = timedelta(hours=-5)


class _Utc5Datetime(datetime):
    def timestamp(self):
        if self.tzinfo is None:
            return datetime.timestamp(self.replace(tzinfo=timezone(LOCAL_OFFSET)))
        return datetime.timestamp(self)

    def astimezone(self, tz=None):
        if self.tzinfo is None:
            return datetime.astimezone(self.replace(tzinfo=timezone(LOCAL_OFFSET)), tz)
        return datetime.astimezone(self, tz)


def _with_utc5(module, fn):
    original = module.datetime
    module.datetime = _Utc5Datetime
    try:
        return fn()
    finally:
        module.datetime = original


AWARE = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc).timestamp()


@pytest.mark.parametrize("stamp", [
    "2026-12-01T12:00:00",
    "2026-12-01T12:00:00.123456",
    "2026-12-01 12:00:00",
])
def test_parse_iso_reads_naive_stamp_as_utc(stamp):
    got = _with_utc5(wd, lambda: wd._parse_iso(stamp))
    assert got == pytest.approx(AWARE, abs=1)


@pytest.mark.parametrize("stamp", ["2026-12-01T12:00:00+00:00", "2026-12-01T12:00:00Z",
                                   "2026-12-01T07:00:00-05:00"])
def test_parse_iso_aware_stamps_unchanged(stamp):
    assert _with_utc5(wd, lambda: wd._parse_iso(stamp)) == pytest.approx(AWARE)


@pytest.mark.parametrize("value", [None, "", "not a time", 12])
def test_parse_iso_garbage_still_none(value):
    assert wd._parse_iso(value) is None


def test_unclaimed_since_naive_history_is_utc():
    record = {"history": [{"state": "ACKED", "at": "2026-12-01T12:00:00"}]}
    got = _with_utc5(wd, lambda: wd._unclaimed_since(record))
    assert got == pytest.approx(AWARE)


def _entry(stamp, ttl=3600):
    return auto_discovery.EvidenceEntry(
        entry_id="e1", domain=next(iter(auto_discovery.CapabilityDomain)), key="k", value=1,
        confidence=1.0, fingerprint="f", source="test", discovered_utc=stamp, ttl_seconds=ttl)


def test_is_expired_naive_stamp_is_utc():
    # 2 h after a naive-UTC discovery with a 1 h TTL: expired. Read as UTC-5 local it
    # looks 3 h in the future and never expires within the window.
    now = AWARE + 2 * 3600
    assert _with_utc5(auto_discovery, lambda: _entry("2026-12-01T12:00:00").is_expired(now)) is True


def test_is_expired_naive_stamp_not_early():
    now = AWARE + 30 * 60
    assert _with_utc5(auto_discovery, lambda: _entry("2026-12-01T12:00:00").is_expired(now)) is False


def test_is_expired_aware_stamp_unchanged():
    now = AWARE + 2 * 3600
    assert _with_utc5(auto_discovery, lambda: _entry("2026-12-01T12:00:00+00:00").is_expired(now)) is True
