"""NouGenTube accepts YouTube search-results URLs (/results?search_query=...) as multi-video jobs."""
import importlib.util
import sys
from pathlib import Path

import pytest

import nougen_shards.tube as pkg_tube

_TOOL = Path(__file__).resolve().parents[1] / "tools" / "nougentube.py"
_spec = importlib.util.spec_from_file_location("nougentube_search_t", _TOOL)
tool_tube = importlib.util.module_from_spec(_spec)
sys.modules["nougentube_search_t"] = tool_tube
_spec.loader.exec_module(tool_tube)

MODS = [pkg_tube, tool_tube]
SEARCH = "https://www.youtube.com/results?search_query=xqc"


@pytest.mark.parametrize("m", MODS)
def test_search_url_is_multi_video_job(m):
    assert m.is_search(SEARCH)
    assert m.is_playlist(SEARCH)
    assert m.is_search("https://youtube.com/results?search_query=a+b&sp=EgIIBQ%3D%3D")
    assert m.is_search("https://m.youtube.com/results/?search_query=x")


@pytest.mark.parametrize("m", MODS)
@pytest.mark.parametrize("url", [
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://www.youtube.com/results",                       # no query
    "https://www.youtube.com/results?search_query=",         # empty query
    "https://evil.example/results?search_query=xqc",         # wrong host
    "https://notyoutube.com/results?search_query=xqc",       # suffix-trick host
    "",
])
def test_non_search_urls_rejected(m, url):
    assert not m.is_search(url)


@pytest.mark.parametrize("m", MODS)
def test_video_with_search_like_query_still_a_video(m):
    u = "https://www.youtube.com/watch?v=dQw4w9WgXcQ&search_query=x"
    assert not m.is_search(u) and not m.is_playlist(u)


@pytest.mark.parametrize("m", MODS)
def test_expand_caps_search_via_env_and_returns_video_urls(m, monkeypatch):
    seen = {}

    class FakeYDL:
        def __init__(self, opts): seen.update(opts)
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def extract_info(self, url, download=False):
            return {"entries": [{"id": "dQw4w9WgXcQ"}, {"id": "UCnotAVideoChannelId_long"}, {"id": "aaaaaaaaaaa"}]}

    fake = type(sys)("yt_dlp"); fake.YoutubeDL = FakeYDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)
    monkeypatch.setenv("NOUGEN_TUBE_SEARCH_MAX", "7")
    urls = m.expand_playlist(SEARCH)
    assert seen["playlistend"] == 7
    assert urls == ["https://www.youtube.com/watch?v=dQw4w9WgXcQ", "https://www.youtube.com/watch?v=aaaaaaaaaaa"]


@pytest.mark.parametrize("m", MODS)
def test_playlist_expansion_not_capped(m, monkeypatch):
    seen = {}

    class FakeYDL:
        def __init__(self, opts): seen.update(opts)
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def extract_info(self, url, download=False): return {"entries": []}

    fake = type(sys)("yt_dlp"); fake.YoutubeDL = FakeYDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)
    m.expand_playlist("https://www.youtube.com/playlist?list=PLxxxxxxxx")
    assert "playlistend" not in seen


@pytest.mark.parametrize("m", MODS)
def test_expand_passes_canonical_url_to_ytdlp(m, monkeypatch):
    got = {}

    class FakeYDL:
        def __init__(self, opts): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def extract_info(self, url, download=False):
            got["url"] = url
            return {"entries": []}

    fake = type(sys)("yt_dlp"); fake.YoutubeDL = FakeYDL
    monkeypatch.setitem(sys.modules, "yt_dlp", fake)
    m.expand_playlist("https://m.youtube.com/results/?search_query=xqc&sp=EgIIBQ%3D%3D&junk=1")
    assert got["url"] == "https://www.youtube.com/results?search_query=xqc&sp=EgIIBQ%3D%3D"
