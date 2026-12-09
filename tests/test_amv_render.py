"""Mechanical proof for the FFmpeg AMV renderer (amv_render.py).

Builds a synthetic fixture (two tiny generated clips at different frame
rates plus a generated tone), freezes the edit decisions into a contract
manifest, renders, and asserts the output's frame count, raster, and
duration against the manifest. Also covers manifest JSON round-trip,
filtergraph determinism, gap filling, and the fail-closed hash check.
"""

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from nougen_shards.amv_contract import AMVManifest, EditDecision, SourceAsset
from nougen_shards.amv_render import (
    build_filtergraph,
    load_manifest,
    render_manifest,
)

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe not installed",
)

WIDTH, HEIGHT = 320, 240


def _run(*args: str) -> None:
    result = subprocess.run(args, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-1000:]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    _run(
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
        "-i", "testsrc2=size=320x240:rate=30:duration=3",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        str(tmp_path / "clip_a.mp4"),
    )
    _run(
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
        "-i", "smptebars=size=320x240:rate=25:duration=3",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        str(tmp_path / "clip_b.mp4"),
    )
    _run(
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
        "-i", "sine=frequency=440:sample_rate=48000:duration=4",
        "-c:a", "pcm_s16le",
        str(tmp_path / "song.wav"),
    )
    return tmp_path


def _asset(asset_id: str, path: Path, uri: str, fps_num: int, frames: int) -> SourceAsset:
    return SourceAsset(
        asset_id=asset_id,
        sha256=_sha256(path),
        project_uri=uri,
        fps_num=fps_num,
        fps_den=1,
        duration_frames=frames,
        rights_status="authorized",
        rights_evidence_ref="synthetic-fixture",
    )


def _manifest(project: Path, *, duration_frames: int, edits: list[EditDecision]) -> AMVManifest:
    asset_a = _asset("clip-a", project / "clip_a.mp4", "clip_a.mp4", 30, 90)
    asset_b = _asset("clip-b", project / "clip_b.mp4", "clip_b.mp4", 25, 75)
    by_id = {"clip-a": asset_a, "clip-b": asset_b}
    resolved = [
        EditDecision(
            source_sha256=by_id[edit.asset_id].sha256,
            rationale_evidence_refs=("synthetic-fixture",),
            **{k: v for k, v in vars(edit).items()
               if k not in ("source_sha256", "rationale_evidence_refs")},
        )
        for edit in edits
    ]
    return AMVManifest(
        project_id="synthetic-amv",
        audio_sha256=_sha256(project / "song.wav"),
        audio_project_uri="song.wav",
        audio_sample_rate_hz=48000,
        output_fps_num=30,
        output_fps_den=1,
        output_width=WIDTH,
        output_height=HEIGHT,
        duration_frames=duration_frames,
        config_sha256=hashlib.sha256(b"synthetic-config").hexdigest(),
        assets=(asset_a, asset_b),
        edits=tuple(resolved),
        renderer_config={"x264_preset": "ultrafast", "x264_crf": 28},
    )


def _edit(asset_id: str, shot: str, s_in: int, s_out: int, o_in: int, o_out: int) -> EditDecision:
    return EditDecision(
        asset_id=asset_id,
        source_sha256="0" * 64,  # replaced by _manifest with the real asset hash
        shot_id=shot,
        source_in_frame=s_in,
        source_out_frame=s_out,
        output_start_frame=o_in,
        output_end_frame=o_out,
        rationale_evidence_refs=("synthetic-fixture",),
    )


def _probe(path: Path) -> dict:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
         "-show_entries", "stream=width,height,nb_read_frames",
         "-show_entries", "format=duration", "-of", "json", str(path)],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_render_matches_manifest(project: Path, tmp_path: Path):
    manifest = _manifest(project, duration_frames=90, edits=[
        _edit("clip-a", "a-open", 0, 30, 0, 30),
        _edit("clip-b", "b-mid", 0, 25, 30, 60),   # 25 frames @25fps -> 30 @30fps
        _edit("clip-a", "a-close", 30, 60, 60, 90),
    ])
    out = tmp_path / "out.mp4"
    receipt = render_manifest(manifest, project, out)
    probe = _probe(out)
    stream = probe["streams"][0]
    assert (stream["width"], stream["height"]) == (WIDTH, HEIGHT)
    assert int(stream["nb_read_frames"]) == 90
    assert float(probe["format"]["duration"]) == pytest.approx(3.0, abs=0.1)
    assert receipt.edit_count == 3
    assert receipt.output_frames == 90
    assert receipt.output_sha256 == _sha256(out)
    assert receipt.manifest_sha256 == manifest.manifest_sha256()


def test_gap_renders_black_to_full_duration(project: Path, tmp_path: Path):
    manifest = _manifest(project, duration_frames=75, edits=[
        _edit("clip-a", "a-open", 0, 30, 0, 30),
        _edit("clip-a", "a-late", 30, 60, 45, 75),  # 15-frame gap before it
    ])
    out = tmp_path / "gap.mp4"
    receipt = render_manifest(manifest, project, out)
    assert receipt.output_frames == 75
    assert int(_probe(out)["streams"][0]["nb_read_frames"]) == 75


def test_manifest_json_round_trip(project: Path, tmp_path: Path):
    manifest = _manifest(project, duration_frames=90, edits=[
        _edit("clip-a", "a-open", 0, 30, 0, 30),
        _edit("clip-b", "b-mid", 0, 25, 30, 60),
        _edit("clip-a", "a-close", 30, 60, 60, 90),
    ])
    path = tmp_path / "manifest.json"
    path.write_text(manifest.to_canonical_json(), encoding="utf-8")
    loaded = load_manifest(path)
    assert loaded.manifest_sha256() == manifest.manifest_sha256()
    assert build_filtergraph(loaded) == build_filtergraph(manifest)


def test_filtergraph_is_deterministic(project: Path):
    manifest = _manifest(project, duration_frames=90, edits=[
        _edit("clip-a", "a-open", 0, 30, 0, 30),
        _edit("clip-b", "b-mid", 0, 25, 30, 60),
        _edit("clip-a", "a-close", 30, 60, 60, 90),
    ])
    assert build_filtergraph(manifest) == build_filtergraph(manifest)


def test_hash_mismatch_fails_closed(project: Path, tmp_path: Path):
    manifest = _manifest(project, duration_frames=30, edits=[
        _edit("clip-a", "a-open", 0, 30, 0, 30),
    ])
    tampered = bytearray((project / "clip_a.mp4").read_bytes())
    tampered[-1] ^= 0xFF
    (project / "clip_a.mp4").write_bytes(bytes(tampered))
    with pytest.raises(ValueError, match="sha256 mismatch"):
        render_manifest(manifest, project, tmp_path / "never.mp4")
    assert not (tmp_path / "never.mp4").exists()


def test_check_preflight_passes(project: Path, tmp_path: Path, capsys):
    from nougen_shards.amv_render import main

    manifest = _manifest(project, duration_frames=90, edits=[
        _edit("clip-a", "a-open", 0, 30, 0, 30),
        _edit("clip-b", "b-mid", 0, 25, 30, 60),
        _edit("clip-a", "a-close", 30, 60, 60, 90),
    ])
    path = tmp_path / "manifest.json"
    path.write_text(manifest.to_canonical_json(), encoding="utf-8")
    assert main(["--check", str(path), "--project-root", str(project)]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["ok"] is True
    assert receipt["manifest_sha256"] == manifest.manifest_sha256()
    by_name = {check["name"]: check["ok"] for check in receipt["checks"]}
    assert by_name["media-hashes"] is True
    assert by_name["frame-math"] is True
    assert by_name["rights:clip-a"] is True


def test_check_preflight_fails_on_tampered_hash(project: Path, tmp_path: Path, capsys):
    from nougen_shards.amv_render import main

    manifest = _manifest(project, duration_frames=30, edits=[
        _edit("clip-a", "a-open", 0, 30, 0, 30),
    ])
    path = tmp_path / "manifest.json"
    path.write_text(manifest.to_canonical_json(), encoding="utf-8")
    tampered = bytearray((project / "clip_a.mp4").read_bytes())
    tampered[-1] ^= 0xFF
    (project / "clip_a.mp4").write_bytes(bytes(tampered))
    assert main(["--check", str(path), "--project-root", str(project)]) == 1
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["ok"] is False
    by_name = {check["name"]: check["ok"] for check in receipt["checks"]}
    assert by_name["media-hashes"] is False


def test_overlapping_edits_rejected(project: Path, tmp_path: Path):
    manifest = _manifest(project, duration_frames=90, edits=[
        _edit("clip-a", "a-open", 0, 30, 0, 30),
        _edit("clip-a", "a-overlap", 30, 60, 15, 45),
    ])
    with pytest.raises(ValueError, match="overlaps"):
        render_manifest(manifest, project, tmp_path / "never.mp4")


# --- render_scope extension (B-roll chop, docs/amv-broll-chop.md) ---------


def _scoped_manifest(project: Path, *, rights_status: str, render_scope: str) -> AMVManifest:
    clip = project / "clip_a.mp4"
    asset = SourceAsset(
        asset_id="clip-a",
        sha256=_sha256(clip),
        project_uri="clip_a.mp4",
        fps_num=30,
        fps_den=1,
        duration_frames=90,
        rights_status=rights_status,  # type: ignore[arg-type]
        rights_evidence_ref="sources-doc-fixture",
    )
    edit = EditDecision(
        asset_id="clip-a",
        source_sha256=asset.sha256,
        shot_id="broll-01",
        source_in_frame=0,
        source_out_frame=30,
        output_start_frame=0,
        output_end_frame=30,
        rationale_evidence_refs=("sources-doc-fixture",),
    )
    return AMVManifest(
        project_id="synthetic-broll",
        audio_sha256=_sha256(project / "song.wav"),
        audio_project_uri="song.wav",
        audio_sample_rate_hz=48000,
        output_fps_num=30,
        output_fps_den=1,
        output_width=WIDTH,
        output_height=HEIGHT,
        duration_frames=30,
        config_sha256=hashlib.sha256(b"synthetic-config").hexdigest(),
        assets=(asset,),
        edits=(edit,),
        renderer_config={"x264_preset": "ultrafast", "x264_crf": 28},
        render_scope=render_scope,  # type: ignore[arg-type]
    )


def test_review_asset_rejected_under_air_scope(project: Path):
    with pytest.raises(ValueError, match="not authorized"):
        _scoped_manifest(project, rights_status="review", render_scope="air")


def test_blocked_asset_rejected_under_every_scope(project: Path):
    with pytest.raises(ValueError, match="blocked"):
        _scoped_manifest(project, rights_status="blocked", render_scope="internal-review")


def test_internal_review_render_stamps_scope(project: Path, tmp_path: Path):
    manifest = _scoped_manifest(project, rights_status="review", render_scope="internal-review")
    receipt = render_manifest(manifest, project, tmp_path / "review.mp4")
    assert receipt.render_scope == "internal-review"
    assert receipt.to_dict()["not_for_air"] is True
    probe = _probe(tmp_path / "review.mp4")
    assert int(probe["streams"][0]["nb_read_frames"]) == 30


def test_canonical_json_omits_default_scope(project: Path):
    air = _scoped_manifest(project, rights_status="authorized", render_scope="air")
    assert "render_scope" not in air.to_canonical_json()
    review = _scoped_manifest(project, rights_status="review", render_scope="internal-review")
    assert '"render_scope":"internal-review"' in review.to_canonical_json()
