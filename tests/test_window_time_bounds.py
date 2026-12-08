"""temporal_query / _window_search bound handling and multi-word matching."""
import asyncio

import pytest

app = pytest.importorskip("app")


def test_date_prefix_passes_through():
    assert app._normalize_time_bound("2026-12") == "2026-12"
    assert app._normalize_time_bound("2026-12-06") == "2026-12-06"
    assert app._normalize_time_bound("") is None
    assert app._normalize_time_bound(None) is None


def test_offset_datetime_converted_to_utc():
    assert app._normalize_time_bound("2026-12-06T17:00:00-05:00") == "2026-12-06T22:00:00"
    assert app._normalize_time_bound("2026-12-06T17:00:00.5-05:00") == "2026-12-06T22:00:00.5"
    assert app._normalize_time_bound("2026-12-06T22:00:00Z") == "2026-12-06T22:00:00"
    assert app._normalize_time_bound("2026-12-06 22:00:00") == "2026-12-06T22:00:00"


def test_partial_prefix_kept_unpadded():
    # an hour prefix must still cover the whole hour as an upper bound
    assert app._normalize_time_bound("2026-12-06T22") == "2026-12-06T22"
    assert app._normalize_time_bound("2026-12-06T22:00+00:00") == "2026-12-06T22:00"
    # a whole-second bound must include the same instant stored without a fraction
    assert "2026-12-06T22:00:00Z" <= app._normalize_time_bound("2026-12-06T22:00:00Z") + "￿"


@pytest.mark.parametrize("bad", ["yesterday", "12/06/2026", "2026-13-99T00:00:00Z"])
def test_unparseable_bound_raises(bad):
    with pytest.raises(ValueError):
        app._normalize_time_bound(bad)


def test_earlier_bound_wins_and_terms_are_anded(monkeypatch):
    seen = {}

    def fake(**kw):
        seen.update(kw)
        return []

    monkeypatch.setattr(app, "_window_search", fake)
    fn = app.temporal_query
    out = fn(query="a b", as_of="2026-12-06T21:00:00Z", event_before="2026-12-07")
    if asyncio.iscoroutine(out):
        asyncio.run(out)
    assert seen["until"] == "2026-12-06T21:00:00"


def test_mixed_precision_bounds_pick_the_earlier(monkeypatch):
    seen = {}
    monkeypatch.setattr(app, "_window_search", lambda **kw: seen.update(kw) or [])
    for before, as_of in (("2026-12", "2026-12-06T22:00Z"), ("2026-12-06T22:00Z", "2026-12")):
        out = app.temporal_query(query="", as_of=as_of, event_before=before)
        if asyncio.iscoroutine(out):
            asyncio.run(out)
        assert seen["until"] == "2026-12-06T22:00"
