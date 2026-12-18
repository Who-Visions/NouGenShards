"""NouGenTube enriched rows: metadata kept when present, noise dropped, ranking/filters deterministic."""
import importlib.util
import sys
from pathlib import Path

import pytest

import nougen_shards.tube as pkg_tube

_TOOL = Path(__file__).resolve().parents[1] / "tools" / "nougentube.py"
_spec = importlib.util.spec_from_file_location("nougentube_enrich_t", _TOOL)
tool_tube = importlib.util.module_from_spec(_spec)
sys.modules["nougentube_enrich_t"] = tool_tube
_spec.loader.exec_module(tool_tube)
MODS = [pkg_tube, tool_tube]

ENTRIES = [
    {"id": "aaaaaaaaaaa", "title": "Zeta", "channel": "xQc", "view_count": 100, "duration": 600, "live_status": "not_live"},
    {"id": "bbbbbbbbbbb", "title": "alpha", "uploader": "xQcOW", "view_count": 5000, "duration": 60, "live_status": "is_live"},
    {"id": "ccccccccccc", "title": "Mid", "view_count": None, "duration": None, "channel": ""},
    {"id": "UCnotAVideoChannelId_long", "title": "chan"},
]


def _fake_ytdlp(monkeypatch):
    class FakeYDL:
        def __init__(self, opts): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def extract_info(self, url, download=False): return {"entries": ENTRIES}

    fake = type(sys)("yt_dlp"); fake.YoutubeDL = FakeYDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)


@pytest.mark.parametrize("m", MODS)
def test_rows_carry_metadata_and_drop_empty_fields(m, monkeypatch):
    _fake_ytdlp(monkeypatch)
    rows = m.expand_entries("https://www.youtube.com/playlist?list=PLxxxxxxxx")
    assert [r["id"] for r in rows] == ["aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc"]
    assert rows[0] == {"url": "https://www.youtube.com/watch?v=aaaaaaaaaaa", "id": "aaaaaaaaaaa", "title": "Zeta",
                       "channel": "xQc", "views": 100, "duration_s": 600}
    assert rows[1]["channel"] == "xQcOW" and rows[1]["live"] is True
    assert set(rows[2]) == {"url", "id", "title"}  # None/"" dropped, not emitted


@pytest.mark.parametrize("m", MODS)
def test_expand_playlist_still_returns_urls(m, monkeypatch):
    _fake_ytdlp(monkeypatch)
    assert m.expand_playlist("https://www.youtube.com/playlist?list=PLxxxxxxxx")[0] == "https://www.youtube.com/watch?v=aaaaaaaaaaa"


@pytest.mark.parametrize("m", MODS)
def test_rank_views_duration_title_and_filter(m, monkeypatch):
    _fake_ytdlp(monkeypatch)
    rows = m.expand_entries("https://www.youtube.com/playlist?list=PLxxxxxxxx")
    assert [r["id"][0] for r in m.rank_entries(rows, "views")] == ["b", "a", "c"]       # missing-key row last
    assert [r["id"][0] for r in m.rank_entries(rows, "duration")] == ["a", "b", "c"]
    assert [r["id"][0] for r in m.rank_entries(rows, "title")] == ["b", "c", "a"]       # case-insensitive asc
    assert [r["id"][0] for r in m.rank_entries(rows, "relevance")] == ["a", "b", "c"]
    assert [r["id"][0] for r in m.rank_entries(rows, "views", min_views=1000)] == ["b"]
    with pytest.raises(ValueError):
        m.rank_entries(rows, "bogus")


@pytest.mark.parametrize("m", MODS)
def test_prepare_rows_filtered_to_zero_is_not_an_error(m, monkeypatch):
    _fake_ytdlp(monkeypatch)
    rows, total = m.prepare_rows("https://www.youtube.com/results?search_query=xqc", "views", 10**9)
    assert rows == [] and total == 3


@pytest.mark.parametrize("m", MODS)
def test_prepare_rows_empty_source_raises_and_single_video_passthrough(m, monkeypatch):
    class FakeYDL:
        def __init__(self, opts): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def extract_info(self, url, download=False): return {"entries": []}

    fake = type(sys)("yt_dlp"); fake.YoutubeDL = FakeYDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)
    with pytest.raises(ValueError):
        m.prepare_rows("https://www.youtube.com/playlist?list=PLxxxxxxxx")
    v = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert m.prepare_rows(v) == ([{"url": v}], 1)
