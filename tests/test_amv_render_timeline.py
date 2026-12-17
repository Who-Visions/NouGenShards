import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "amv_render_timeline",
    Path(__file__).resolve().parents[1] / "tools" / "amv_render_timeline.py",
)
amv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(amv)

TL = {
    "output_width": 1440,
    "output_height": 1072,
    "output_fps_num": 24000,
    "output_fps_den": 1001,
    "config": {
        "fade_in_seconds": 1.0,
        "fade_out_seconds": 2.0,
        "pixel_format": "yuv420p",
    },
}


def test_graph_matches_draft_shape():
    edits = [{"duration_frames": 168}, {"duration_frames": 96}]
    graph, dur = amv.build_graph(TL, edits)
    assert graph.startswith(
        "[0:v:0]fps=24000/1001,trim=end_frame=168,setpts=PTS-STARTPTS,"
        "scale=1440:1072:flags=lanczos,setsar=1[v0];"
    )
    assert "[v0][v1]concat=n=2:v=1:a=0[basev]" in graph
    assert abs(dur - 264 * 1001 / 24000) < 1e-9
    assert graph.endswith(f"fade=t=out:st={dur - 2:.6f}:d=2,format=yuv420p[outv]")


def test_short_preview_clamps_fade():
    graph, dur = amv.build_graph(TL, [{"duration_frames": 24}])
    assert "st=-" not in graph
    assert graph.endswith(f"fade=t=out:st=0.000000:d={dur:g},format=yuv420p[outv]")
