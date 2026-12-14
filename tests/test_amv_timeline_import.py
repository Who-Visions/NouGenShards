"""Proof for the timeline -> contract manifest converter (amv_timeline_import).

Two fixtures: a synthetic session timeline built from the field description
in the 2026-12-09 lane report (34 cuts, one song, per-source hashes, a
beat-grid note), and the REAL Gundam Wing draft v1 timeline pulled from the
operator's Mac mini (tests/fixtures/amv/, provenance in that folder's
README). The real file is the primary test: all 34 cuts must import, and its
unstated rights must surface as rights-unverified, never as authorization.
"""

import hashlib
import re
from pathlib import Path

import pytest

from nougen_shards.amv_contract import AMVManifest
from nougen_shards.amv_render import build_filtergraph
from nougen_shards.amv_timeline_import import (
    TimelineImportError,
    import_timeline,
    load_timeline,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "amv"
WING_TIMELINE = FIXTURE_DIR / "gundam-wing-draft-v1.timeline.json"
WING_GRAPH = FIXTURE_DIR / "gundam-wing-draft-v1-filtergraph.txt"


def _sha(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


def _synthetic_timeline(*, with_rights: bool = True) -> dict:
    sources = ["sources/ep01.mkv", "sources/ep02.mkv"]
    hashes = {path: _sha(path) for path in sources}
    edits = []
    for i in range(34):
        path = sources[i % 2]
        edits.append({
            "title": f"cut {i}",
            "source_path": path,
            "source_in_frame": i * 30,
            "source_in_seconds": i,
            "duration_frames": 30,
            "output_start_frame": i * 30,
            "output_end_frame": (i + 1) * 30,
            "source_sha256": hashes[path],
        })
    timeline = {
        "schema_version": "nougenamv.timeline.v1",
        "project": "synthetic-session",
        "audio_path": "audio/song.webm",
        "audio_sha256": _sha("song"),
        "audio_sample_rate_hz": 48000,
        "source_fps_num": 30,
        "source_fps_den": 1,
        "output_fps_num": 30,
        "output_fps_den": 1,
        "output_width": 320,
        "output_height": 240,
        "total_frames": 34 * 30,
        "beat_grid_note": "171.4 BPM double-time; phase provisional.",
        "config": {"crf": 19, "preset": "veryfast", "fade_in_seconds": 1.0,
                   "fade_out_seconds": 2.0},
        "source_hashes": hashes,
        "edits": edits,
    }
    if with_rights:
        timeline["rights"] = {"status": "authorized",
                              "evidence_ref": "fixture-rights-note"}
    return timeline


def test_synthetic_import_validates_and_hash_is_stable():
    timeline = _synthetic_timeline()
    first = import_timeline(timeline)
    second = import_timeline(timeline)
    assert first.edit_count == 34
    assert first.asset_count == 2
    assert first.manifest is not None
    assert first.rights_unverified is False
    assert first.validation_error is None
    assert first.manifest_sha256 == second.manifest_sha256
    assert first.manifest.manifest_sha256() == first.manifest_sha256
    assert len(first.manifest.edits) == 34
    assert first.manifest.duration_frames == 34 * 30


def test_unstated_rights_import_as_unverified_and_fail_the_gate():
    result = import_timeline(_synthetic_timeline(with_rights=False))
    assert result.edit_count == 34
    assert result.rights_unverified is True
    assert result.manifest is None
    assert result.validation_error is not None
    assert "not authorized" in result.validation_error
    assert all(
        asset["rights_status"] == "review" for asset in result.manifest_data["assets"]
    )
    assert "FAILS the contract rights gate" in result.summary()


def test_missing_hash_fails_loudly():
    timeline = _synthetic_timeline()
    del timeline["edits"][3]["source_sha256"]
    del timeline["source_hashes"]["sources/ep02.mkv"]
    with pytest.raises(TimelineImportError, match="sha256"):
        import_timeline(timeline)


def test_missing_in_point_fails_loudly():
    timeline = _synthetic_timeline()
    del timeline["edits"][0]["source_in_frame"]
    del timeline["edits"][0]["source_in_seconds"]
    with pytest.raises(TimelineImportError, match="in-point"):
        import_timeline(timeline)


def test_missing_source_fps_fails_loudly():
    timeline = _synthetic_timeline()
    del timeline["source_fps_num"]
    del timeline["source_fps_den"]
    with pytest.raises(TimelineImportError, match="frame rate"):
        import_timeline(timeline)


def test_windows_drive_paths_are_absolute_and_take_strip_prefix():
    timeline = _synthetic_timeline()
    win = {p: "C:\\Users\\op\\amv\\" + p.replace("/", "\\")
           for p in timeline["source_hashes"]}
    timeline["source_hashes"] = {win[p]: h for p, h in timeline["source_hashes"].items()}
    for edit in timeline["edits"]:
        edit["source_path"] = win[edit["source_path"]]
    timeline["audio_path"] = "C:\\Users\\op\\amv\\audio\\song.webm"
    # No prefix: a drive path must fail loudly like a POSIX absolute path,
    # never slip through as a "relative" C:/... URI.
    with pytest.raises(TimelineImportError, match="strip-prefix"):
        import_timeline(timeline)
    result = import_timeline(timeline, strip_prefix="C:\\Users\\op\\amv\\")
    assert result.validation_error is None
    assert result.manifest_data["audio_project_uri"] == "audio/song.webm"
    assert sorted(a["project_uri"] for a in result.manifest_data["assets"]) == [
        "sources/ep01.mkv", "sources/ep02.mkv"]
    # Forward-slash prefix spelling works on a backslash timeline too.
    same = import_timeline(timeline, strip_prefix="C:/Users/op/amv/")
    assert same.manifest_sha256 == result.manifest_sha256


def test_key_variants_and_seconds_only_in_point():
    timeline = {
        "project": "variant-session",
        "song_path": "audio/song.webm",
        "audio_sha256": _sha("song"),
        "sample_rate_hz": 48000,
        "output_fps_num": 30,
        "output_fps_den": 1,
        "output_width": 320,
        "output_height": 240,
        "rights": {"status": "authorized", "evidence_ref": "fixture"},
        "cuts": [
            {"name": "opener", "source": "sources/ep01.mkv",
             "in_seconds": 2, "duration_seconds": 1,
             "sha256": _sha("sources/ep01.mkv")},
            {"name": "closer", "source": "sources/ep01.mkv",
             "in_seconds": 5, "duration_seconds": 1,
             "sha256": _sha("sources/ep01.mkv")},
        ],
        "hashes": {"sources/ep01.mkv": _sha("sources/ep01.mkv")},
    }
    result = import_timeline(timeline, source_fps=(30, 1))
    assert result.manifest is not None
    assert result.edit_count == 2
    assert result.manifest.edits[0].source_in_frame == 60
    assert result.manifest.edits[1].output_start_frame == 30


# --- the real Wing timeline -----------------------------------------------


def test_real_wing_timeline_imports_all_34_cuts():
    result = import_timeline(
        load_timeline(WING_TIMELINE),
        source_fps=(24000, 1001),
        audio_sample_rate_hz=48000,
        strip_prefix="/Users/<user>/",
    )
    assert result.edit_count == 34
    assert result.asset_count == 31
    data = result.manifest_data
    assert data["duration_frames"] == 5681
    assert (data["output_width"], data["output_height"]) == (1440, 1072)
    assert (data["output_fps_num"], data["output_fps_den"]) == (24000, 1001)
    assert data["edits"][-1]["output_end_frame"] == 5681
    assert data["audio_project_uri"] == (
        ".nougen/audio/Metallica_-_Ecstasy_Of_Gold_a41bERTFBUI.webm"
    )
    assert data["audio_sha256"] == (
        "4c55c486f7f631ea4d8915b4451494dca945bae56d3f7189ad45de3bf2645603"
    )
    # The real timeline states no rights: unverified, gate refuses, said plainly.
    assert result.rights_unverified is True
    assert result.manifest is None
    assert "not authorized" in (result.validation_error or "")
    joined_notes = " ".join(result.notes)
    assert "fade_in_seconds" in joined_notes  # named as not carried


def test_real_wing_timeline_refuses_to_guess():
    timeline = load_timeline(WING_TIMELINE)
    with pytest.raises(TimelineImportError, match="frame rate"):
        import_timeline(timeline, audio_sample_rate_hz=48000,
                        strip_prefix="/Users/<user>/")
    with pytest.raises(TimelineImportError, match="sample rate"):
        import_timeline(timeline, source_fps=(24000, 1001),
                        strip_prefix="/Users/<user>/")
    with pytest.raises(TimelineImportError, match="strip-prefix"):
        import_timeline(timeline, source_fps=(24000, 1001),
                        audio_sample_rate_hz=48000)


# --- filtergraph cross-check: contract renderer vs the Oct 9 recipe -------


def _wing_shaped_manifest() -> AMVManifest:
    timeline = load_timeline(WING_TIMELINE)
    edits_raw = timeline["edits"]
    asset_sha = _sha("wing-cross-check-source")
    deepest = max(e["source_in_frame"] + e["duration_frames"] for e in edits_raw)
    from nougen_shards.amv_contract import EditDecision, SourceAsset

    asset = SourceAsset(
        asset_id="wing-src", sha256=asset_sha, project_uri="sources/wing.mkv",
        fps_num=24000, fps_den=1001, duration_frames=deepest,
        rights_status="authorized", rights_evidence_ref="cross-check-fixture",
    )
    edits = tuple(
        EditDecision(
            asset_id="wing-src", source_sha256=asset_sha,
            shot_id=f"cut-{i}", source_in_frame=e["source_in_frame"],
            source_out_frame=e["source_in_frame"] + e["duration_frames"],
            output_start_frame=e["output_start_frame"],
            output_end_frame=e["output_end_frame"],
            rationale_evidence_refs=("cross-check-fixture",),
        )
        for i, e in enumerate(edits_raw)
    )
    return AMVManifest(
        project_id="wing-cross-check",
        audio_sha256=_sha("wing-cross-check-song"),
        audio_project_uri="audio/song.webm", audio_sample_rate_hz=48000,
        output_fps_num=24000, output_fps_den=1001,
        output_width=1440, output_height=1072, duration_frames=5681,
        config_sha256=_sha("wing-cross-check-config"),
        assets=(asset,), edits=edits,
        renderer_config={"x264_preset": "veryfast", "x264_crf": 19},
    )


def _segment_trim_ends(graph: str, segments: int) -> list[int]:
    parts = graph.split(";")[:segments]
    ends = []
    for part in parts:
        trims = re.findall(r"trim=end_frame=(\d+)", part)
        ends.append(int(trims[-1]))
    return ends


def test_filtergraph_cross_check_against_oct9_recipe():
    timeline = load_timeline(WING_TIMELINE)
    expected_ends = [e["duration_frames"] for e in timeline["edits"]]
    real_graph = WING_GRAPH.read_text(encoding="utf-8").strip()
    ours = build_filtergraph(_wing_shaped_manifest())

    # Same skeleton: 34 segments, same per-segment output frame counts,
    # same scale, same concat width.
    assert _segment_trim_ends(real_graph, 34) == expected_ends
    assert _segment_trim_ends(ours, 34) == expected_ends
    assert "concat=n=34:v=1:a=0" in real_graph
    assert "concat=n=34:v=1:a=0" in ours
    assert "scale=1440:1072:flags=lanczos" in ours

    # Named divergences (asserted, not smoothed over):
    # 1. The Oct 9 recipe fades the concatenated video; the contract
    #    renderer is hard-cuts only and has no fades.
    assert "fade=t=in" in real_graph and "fade=t=in" not in ours
    # 2. The Oct 9 recipe converts fps first and trims only the end frame
    #    (its in-point came from input seeking); the contract renderer
    #    trims the exact source frame range before conversion.
    assert "trim=start_frame=" not in real_graph
    assert "trim=start_frame=12779:end_frame=12947" in ours
    # 3. The contract renderer normalizes pixel format per segment; the
    #    Oct 9 recipe formats once, after the fades.
    assert "setsar=1,format=yuv420p" in ours
    assert "setsar=1[v0]" in real_graph
    assert "setsar=1[v0]" not in ours
