"""Gate for nougen_news_video_compiler — the Shang Tsung video-donor morph.

Fourteen tests mirroring the donor record's UDCT gate list (2026-12-09):
rational frame math, WCAG AAA contrast invariants, closed-form spring
physics, caption pagination, ASS karaoke + \\move ticker + LIVE badge,
the four DataVizMode renderers, sidechaincompress filtergraph compilation,
and publish_youtube_video dry-run + boundary checks.
"""

import math
from fractions import Fraction

import pytest

from nougen_shards import nougen_news_video_compiler as vc


# 1 — rational frame math -------------------------------------------------
def test_rational_frame_math():
    assert vc.seconds_to_frame(Fraction(1, 60), 30, 1) == 1  # exact half rounds up
    assert vc.seconds_to_frame(Fraction(1, 2), 30000, 1001) == 15
    assert vc.frame_to_seconds(15, 30000, 1001) == Fraction(1001, 2000)
    for f in (0, 1, 24, 100, 1000):
        assert vc.seconds_to_frame(vc.frame_to_seconds(f, 24, 1), 24, 1) == f
    assert vc.frames_in_duration(Fraction(75, 1), 30, 1) == 2250
    with pytest.raises(ValueError):
        vc.seconds_to_frame(Fraction(-1, 2), 30, 1)


# 2 — WCAG AAA contrast invariants ----------------------------------------
def test_wcag_aaa_contrast_invariants():
    assert vc.contrast_ratio("#000000", "#ffffff") == pytest.approx(21.0)
    assert vc.contrast_ratio("#123456", "#123456") == pytest.approx(1.0)
    for fg, bg in (("#777777", "#0b1220"), ("#dddddd", "#ffffff"), ("#22d3ee", "#0b1220")):
        fixed = vc.ensure_aaa(fg, bg)
        assert vc.contrast_ratio(fixed, bg) >= 7.0 or fixed in ("#000000", "#ffffff")
    svg = vc.thumbnail_card_svg("Rate Decision", "FED FUNDS", "5.25%", accent="#155e63", bg="#0b1220")
    assert vc.contrast_ratio("#f8fafc", "#0b1220") >= 7.0
    assert "5.25%" in svg and "Rate Decision" in svg


# 3 — closed-form spring physics ------------------------------------------
def test_closed_form_spring_physics():
    # critically damped defaults: k=100, c=20, m=1 -> x(t) = 1 - e^{-10t}(1+10t)
    for t in (0.1, 0.5, 1.0):
        expected = 1 - math.exp(-10 * t) * (1 + 10 * t)
        assert vc.spring_value(t) == pytest.approx(expected, abs=1e-9)
    # overdamped: roots -2, -8 -> x(t) = 1 - (4/3)e^{-2t} + (1/3)e^{-8t}
    assert vc.spring_value(0.5, stiffness=16, damping=10) == pytest.approx(
        1 - (4 / 3) * math.exp(-1) + (1 / 3) * math.exp(-4), abs=1e-9
    )
    assert vc.spring_value(0.0) == 0.0
    assert vc.spring_value(5.0) == pytest.approx(1.0, abs=1e-6)
    # undamped overshoot is physical and unclamped
    assert vc.spring_progress(math.pi / 10, stiffness=100, damping=0) == pytest.approx(2.0, abs=1e-9)


# 4 — caption pagination ----------------------------------------------------
def test_caption_pagination():
    words = [(w, i * 0.4, i * 0.4 + 0.35) for i, w in enumerate(
        ("the desk reads the wire and the wire reads back a longer sentence today "
         "then the desk reads the numbers and the numbers answer back again tonight").split())]
    pages = vc.paginate_captions(words, max_chars_per_line=42, max_lines=2)
    assert len(pages) >= 2
    for page in pages:
        lines = page["text"].split("\n")
        assert len(lines) <= 2
        assert all(len(line) <= 42 for line in lines)
        assert page["words"][0][1] == page["start_s"]
    flat = [w for p in pages for w in p["words"]]
    assert flat == words
    assert vc.page_at_time(pages, pages[0]["start_s"]) == 0


# 5 — ASS karaoke sweep ------------------------------------------------------
def test_ass_karaoke_sweep():
    line = vc.karaoke_dialogue([("Hello", 0.5), ("world", 0.25)], 1.0)
    assert line.startswith("Dialogue:")
    assert "{\\k50}Hello" in line and "{\\k25}world" in line
    assert "0:00:01.00" in line and "0:00:01.75" in line
    header = vc.ass_header()
    assert "&H00FFE500" in header  # illuminated cyan, ASS BBGGRR
    assert "&H00EEE5AC" in header  # ice blue


# 6 — scrolling \move wire ticker ---------------------------------------------
def test_ass_scrolling_ticker_move():
    line = vc.ticker_dialogue("WIRE: markets open higher", 2.0, 12.0, play_res_x=1280)
    assert "\\move(" in line
    x1 = int(line.split("\\move(")[1].split(",")[0])
    x2 = int(line.split("\\move(")[1].split(",")[2])
    assert x1 > 1280 and x2 < 0  # fully off-screen at both ends


# 7 — LIVE badge ----------------------------------------------------------------
def test_ass_live_badge():
    line = vc.live_badge_dialogue(0.0, 75.0)
    assert "● LIVE BRIEFING" in line and "LiveBadge" in line
    doc = vc.build_ass_document([line])
    assert "[Events]" in doc and doc.count("Dialogue:") == 1


# 8–11 — DataVizMode renderers ---------------------------------------------------
def test_dataviz_hbars():
    svg = vc.dataviz_svg("hbars", [("A", 3), ("B", 6)])
    assert svg.startswith("<svg") and svg.count("<rect") >= 3 and ">A<" in svg


def test_dataviz_line_graph():
    svg = vc.dataviz_svg("line_graph", [1, 4, 2, 8, 5])
    assert "<polyline" in svg and "points=" in svg


def test_dataviz_split_compare():
    svg = vc.dataviz_svg("split_compare", ("Then", 10, "Now", 25))
    assert "Then" in svg and "Now" in svg and "+15" in svg


def test_dataviz_stat_dashboard():
    svg = vc.dataviz_svg("stat_dashboard", [("Viewers", "1.2M"), ("Shares", "34K")])
    assert "Viewers" in svg and "1.2M" in svg
    with pytest.raises(ValueError):
        vc.dataviz_svg("pie", [])


# 12 — sidechaincompress filtergraph compilation ----------------------------------
def test_sidechaincompress_filtergraph_compilation():
    graph = vc.ducking_filtergraph()
    assert "sidechaincompress" in graph and "asplit" in graph and graph.endswith("[aout]")
    assert graph.count("[") == graph.count("]")
    plain = vc.audio_mix_filtergraph()
    assert "loudnorm" not in plain
    normed = vc.audio_mix_filtergraph(normalize=True)
    assert "loudnorm" in normed and normed.endswith("[aout]")
    grade = vc.grade_filter()
    assert "eq=" in grade and "vignette" in grade


def test_filtergraph_expressions_cannot_break_out():
    # Defaults still build, and a plain expression passes through unchanged.
    plane = vc.ken_burns_plane_filter("0:v", "kb0", 1280, 720, 5, 30, x_expr="iw/3")
    assert ":x='iw/3':" in plane and plane.endswith("[kb0]")
    assert vc.grade_filter(vignette_angle="PI/4").endswith("vignette=angle=PI/4")
    # A quote ends zoompan's quoted value and appends filters to the graph;
    # a backslash escapes the closing quote.
    for bad in ("0';[1:v]null[o];[o]null='", "ih/2\\", "iw\n/2"):
        with pytest.raises(ValueError):
            vc.ken_burns_plane_filter("0:v", "kb0", 1280, 720, 5, 30, x_expr=bad)
        with pytest.raises(ValueError):
            vc.ken_burns_plane_filter("0:v", "kb0", 1280, 720, 5, 30, y_expr=bad)
    # The vignette angle is unquoted: ':' adds options, a quote opens quoting.
    for bad in ("PI/5:mode=backward", "PI'/5", "PI/5,null", ""):
        with pytest.raises(ValueError):
            vc.grade_filter(vignette_angle=bad)


# 13 — publish dry-run --------------------------------------------------------------
def test_publish_youtube_video_dry_run(tmp_path):
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"\x00" * 16)
    plan = vc.publish_youtube_video(str(clip), "Midday proof")
    assert plan == {"status": "dry-run", "file": str(clip), "title": "Midday proof",
                    "privacy": "unlisted", "resumable": True, "thumbnail_set": False}


# 14 — publish boundaries --------------------------------------------------------------
def test_publish_youtube_video_boundaries(tmp_path):
    with pytest.raises(ValueError):
        vc.publish_youtube_video(str(tmp_path / "missing.mp4"), "x")
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"\x00")
    with pytest.raises(ValueError):
        vc.publish_youtube_video(str(clip), "t" * 101)
    with pytest.raises(RuntimeError, match="OAuth"):
        vc.publish_youtube_video(str(clip), "ok", dry_run=False, credentials=None)
