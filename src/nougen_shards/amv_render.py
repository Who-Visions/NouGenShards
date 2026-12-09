"""Deterministic FFmpeg renderer for NouGenMorph AMV manifests.

This is the FFmpeg adapter for :mod:`nougen_shards.amv_contract`. The contract
manifest (schema ``nougenmorph-amv/0.1``) is the only timeline truth: this
module never chooses sources, shots, or timings. It verifies that the media on
disk hashes to the manifest, compiles the edits into one deterministic
filtergraph (hard cuts only, matching the contract's 1x playback model), runs
FFmpeg, and probes the result against the manifest before calling it done.

Why this exists: the Gundam Wing "Ecstasy of Gold" draft (Oct 9) was rendered
by an unsaved one-off FFmpeg session driven straight from a filtergraph file.
Its timeline JSON and filtergraph survived, but no build script did. A manifest
plus this renderer is the repeatable replacement: any AMV whose edit decisions
are frozen into a contract manifest can be re-rendered mechanically, and the
filtergraph the renderer used is emitted alongside the output as a receipt.

Adapter constraints beyond the contract validator:

- Edits must not overlap on the output timeline (the contract orders edits by
  start frame but permits overlap; a hard-cut concat cannot represent it, so
  this adapter fails closed instead of guessing).
- Gaps between edits (and before the first / after the last) render as black.
- Every source file and the audio file must hash to the manifest's recorded
  SHA-256 before FFmpeg runs; a mismatch aborts the render.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .amv_contract import (
    AMVManifest,
    EditDecision,
    SourceAsset,
    round_ratio_ties_even,
    source_duration_to_output_frames,
)

SUPPORTED_SCHEMA_VERSION = "nougenmorph-amv/0.1"

_ASSET_FIELDS = {
    "asset_id", "sha256", "project_uri", "fps_num", "fps_den",
    "duration_frames", "rights_status", "rights_evidence_ref",
}
_EDIT_FIELDS = {
    "asset_id", "source_sha256", "shot_id", "source_in_frame",
    "source_out_frame", "output_start_frame", "output_end_frame",
    "rationale_evidence_refs", "anchor_sample_index", "impact_source_frame",
}
_MANIFEST_FIELDS = {
    "project_id", "audio_sha256", "audio_project_uri", "audio_sample_rate_hz",
    "output_fps_num", "output_fps_den", "output_width", "output_height",
    "duration_frames", "config_sha256", "assets", "edits", "schema_version",
    "renderer", "renderer_config", "render_scope",
}


def _reject_unknown(data: dict, allowed: set[str], label: str) -> None:
    unknown = set(data) - allowed
    if unknown:
        raise ValueError(f"{label} has unsupported fields: {sorted(unknown)}")


def manifest_from_dict(data: dict) -> AMVManifest:
    """Rebuild a validated :class:`AMVManifest` from its canonical JSON shape."""
    if not isinstance(data, dict):
        raise ValueError("manifest must be a JSON object")
    _reject_unknown(data, _MANIFEST_FIELDS, "manifest")
    if data.get("schema_version", SUPPORTED_SCHEMA_VERSION) != SUPPORTED_SCHEMA_VERSION:
        raise ValueError(f"unsupported schema_version: {data.get('schema_version')!r}")
    assets = []
    for raw in data["assets"]:
        _reject_unknown(raw, _ASSET_FIELDS, "asset")
        assets.append(SourceAsset(**raw))
    edits = []
    for raw in data["edits"]:
        _reject_unknown(raw, _EDIT_FIELDS, "edit")
        fields = dict(raw)
        fields["rationale_evidence_refs"] = tuple(fields.get("rationale_evidence_refs") or ())
        fields.setdefault("anchor_sample_index", None)
        fields.setdefault("impact_source_frame", None)
        edits.append(EditDecision(**fields))
    fields = {key: data[key] for key in _MANIFEST_FIELDS - {"assets", "edits"} if key in data}
    return AMVManifest(assets=tuple(assets), edits=tuple(edits), **fields)


def load_manifest(path: str | Path) -> AMVManifest:
    """Load and validate a contract manifest from a JSON file."""
    return manifest_from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _resolve(project_root: Path, project_uri: str) -> Path:
    resolved = (project_root / project_uri).resolve()
    if project_root.resolve() not in resolved.parents and resolved != project_root.resolve():
        raise ValueError(f"project_uri escapes the project root: {project_uri}")
    return resolved


def verify_media(manifest: AMVManifest, project_root: str | Path) -> dict[str, Path]:
    """Hash every manifest media file under ``project_root``; fail on mismatch.

    Returns a mapping of asset_id (plus ``\"audio\"``) to resolved paths. The
    contract validator has already enforced the rights gate for the
    manifest's render scope (authorized only for "air"; "review" assets also
    permitted under "internal-review"); this step enforces content identity.
    """
    root = Path(project_root)
    paths: dict[str, Path] = {}
    for asset in manifest.assets:
        path = _resolve(root, asset.project_uri)
        if not path.is_file():
            raise ValueError(f"asset file missing: {asset.project_uri}")
        actual = _sha256_file(path)
        if actual != asset.sha256:
            raise ValueError(
                f"asset sha256 mismatch for {asset.asset_id}: manifest {asset.sha256}, file {actual}"
            )
        paths[asset.asset_id] = path
    audio_path = _resolve(root, manifest.audio_project_uri)
    if not audio_path.is_file():
        raise ValueError(f"audio file missing: {manifest.audio_project_uri}")
    actual_audio = _sha256_file(audio_path)
    if actual_audio != manifest.audio_sha256:
        raise ValueError(
            f"audio sha256 mismatch: manifest {manifest.audio_sha256}, file {actual_audio}"
        )
    paths["audio"] = audio_path
    return paths


def _segments(manifest: AMVManifest) -> list[tuple[str, Any, int]]:
    """Flatten edits plus black gap fills into an ordered segment list.

    Each entry is ``(kind, edit_or_None, frame_count)`` where kind is ``"edit"``
    or ``"gap"``. Overlapping edits are rejected: a hard-cut timeline cannot
    represent them and the contract does not ask this adapter to layer.
    """
    segments: list[tuple[str, Any, int]] = []
    cursor = 0
    for edit in manifest.edits:
        if edit.output_start_frame < cursor:
            raise ValueError(
                f"edit {edit.shot_id} overlaps the previous edit on the output timeline"
            )
        if edit.output_start_frame > cursor:
            segments.append(("gap", None, edit.output_start_frame - cursor))
        segments.append(("edit", edit, edit.output_end_frame - edit.output_start_frame))
        cursor = edit.output_end_frame
    if cursor < manifest.duration_frames:
        segments.append(("gap", None, manifest.duration_frames - cursor))
    elif cursor > manifest.duration_frames:
        raise ValueError("edits exceed the manifest duration")
    return segments


def audio_sample_count(manifest: AMVManifest) -> int:
    """Exact audio length in samples for the manifest duration (ties-to-even)."""
    return round_ratio_ties_even(
        manifest.duration_frames * manifest.audio_sample_rate_hz * manifest.output_fps_den,
        manifest.output_fps_num,
    )


def build_filtergraph(manifest: AMVManifest) -> str:
    """Compile the manifest into one deterministic FFmpeg filtergraph string.

    Input layout (see :func:`ffmpeg_command`): video assets in manifest order,
    then a black ``color`` lavfi input, then the audio file. Per edit the chain
    is exact source-frame trim, rational FPS conversion, scale to the output
    raster, and an exact output-frame trim, so segment lengths match the
    contract's integer frame arithmetic rather than float seconds.
    """
    assets = {asset.asset_id: asset for asset in manifest.assets}
    asset_index = {asset.asset_id: i for i, asset in enumerate(manifest.assets)}
    black_index = len(manifest.assets)
    audio_index = black_index + 1
    out_fps = f"{manifest.output_fps_num}/{manifest.output_fps_den}"
    chains: list[str] = []
    labels: list[str] = []
    for position, (kind, edit, frame_count) in enumerate(_segments(manifest)):
        label = f"v{position}"
        labels.append(f"[{label}]")
        if kind == "gap":
            chains.append(
                f"[{black_index}:v]trim=end_frame={frame_count},"
                f"setpts=PTS-STARTPTS,format=yuv420p[{label}]"
            )
        else:
            asset = assets[edit.asset_id]
            chains.append(
                f"[{asset_index[edit.asset_id]}:v]"
                f"trim=start_frame={edit.source_in_frame}:end_frame={edit.source_out_frame},"
                f"setpts=PTS-STARTPTS,"
                f"fps={out_fps},"
                f"scale={manifest.output_width}:{manifest.output_height}:flags=lanczos,"
                f"setsar=1,format=yuv420p,"
                f"trim=end_frame={frame_count},setpts=PTS-STARTPTS[{label}]"
            )
    chains.append(
        "".join(labels) + f"concat=n={len(labels)}:v=1:a=0[vout]"
    )
    chains.append(
        f"[{audio_index}:a]apad,atrim=end_sample={audio_sample_count(manifest)},"
        f"asetpts=PTS-STARTPTS[aout]"
    )
    return ";".join(chains)


def ffmpeg_command(
    manifest: AMVManifest,
    media_paths: dict[str, Path],
    output_path: str | Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    """Build the full FFmpeg argv for a verified manifest and media set."""
    config = manifest.renderer_config
    preset = str(config.get("x264_preset", "medium"))
    crf = str(config.get("x264_crf", "18"))
    command = [ffmpeg_bin, "-y", "-v", "error"]
    for asset in manifest.assets:
        command += ["-i", str(media_paths[asset.asset_id])]
    command += [
        "-f", "lavfi", "-i",
        f"color=c=black:s={manifest.output_width}x{manifest.output_height}"
        f":r={manifest.output_fps_num}/{manifest.output_fps_den}",
        "-i", str(media_paths["audio"]),
        "-filter_complex", build_filtergraph(manifest),
        "-map", "[vout]", "-map", "[aout]",
        "-c:v", "libx264", "-preset", preset, "-crf", crf,
        "-c:a", "aac",
        str(output_path),
    ]
    return command


@dataclass(frozen=True)
class CheckReceipt:
    """Result of a validate-only preflight: no render was attempted."""

    project_id: str
    manifest_sha256: str
    ok: bool
    checks: tuple[dict, ...]

    def to_dict(self) -> dict:
        return {
            "project_id": self.project_id,
            "manifest_sha256": self.manifest_sha256,
            "ok": self.ok,
            "checks": list(self.checks),
        }


def check_manifest(manifest: AMVManifest, project_root: str | Path) -> CheckReceipt:
    """Validate a manifest against the on-disk project WITHOUT rendering.

    The cheap gate a lane runs before burning a render: every media file's
    SHA-256 against the manifest, each asset's frame rate and the contract's
    1x frame math re-derived per edit, output-timeline layout (overlaps are
    a hard-cut impossibility), and the rights gate restated per asset. The
    manifest's own constructor has already enforced the structural rules;
    this checks the parts only the disk can answer. Failures are recorded
    in the receipt, never raised.
    """
    checks: list[dict] = []

    def record(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": ok, "detail": detail})

    assets = {asset.asset_id: asset for asset in manifest.assets}
    edited = {edit.asset_id for edit in manifest.edits}
    for asset_id in sorted(edited):
        asset = assets[asset_id]
        record(
            f"rights:{asset_id}",
            asset.rights_status == "authorized"
            or (manifest.render_scope == "internal-review" and asset.rights_status == "review"),
            f"rights_status={asset.rights_status}, render_scope={manifest.render_scope}",
        )
    for asset in manifest.assets:
        record(
            f"fps:{asset.asset_id}",
            asset.fps_num > 0 and asset.fps_den > 0,
            f"{asset.fps_num}/{asset.fps_den}",
        )
    math_ok, math_detail = True, f"{len(manifest.edits)} edits re-derived"
    for edit in manifest.edits:
        asset = assets[edit.asset_id]
        expected = source_duration_to_output_frames(
            edit.source_out_frame - edit.source_in_frame,
            asset.fps_num, asset.fps_den,
            manifest.output_fps_num, manifest.output_fps_den,
        )
        if expected != edit.output_end_frame - edit.output_start_frame:
            math_ok = False
            math_detail = (
                f"edit {edit.shot_id}: output span"
                f" {edit.output_end_frame - edit.output_start_frame} != {expected}"
            )
            break
    record("frame-math", math_ok, math_detail)
    try:
        _segments(manifest)
        record("timeline-layout", True, "no overlaps; gaps render black")
    except ValueError as exc:
        record("timeline-layout", False, str(exc))
    record(
        "audio-samples",
        audio_sample_count(manifest) > 0,
        f"{audio_sample_count(manifest)} samples at {manifest.audio_sample_rate_hz} Hz",
    )
    try:
        paths = verify_media(manifest, project_root)
        record("media-hashes", True, f"{len(paths)} files match the manifest")
    except ValueError as exc:
        record("media-hashes", False, str(exc))
    return CheckReceipt(
        project_id=manifest.project_id,
        manifest_sha256=manifest.manifest_sha256(),
        ok=all(check["ok"] for check in checks),
        checks=tuple(checks),
    )


@dataclass(frozen=True)
class RenderReceipt:
    """Machine-readable proof that a render matches its manifest."""

    project_id: str
    manifest_sha256: str
    output_path: str
    output_sha256: str
    output_width: int
    output_height: int
    output_frames: int
    duration_seconds: float
    edit_count: int
    ffmpeg_version: str
    render_scope: str = "air"

    def to_dict(self) -> dict:
        return {
            "project_id": self.project_id,
            "manifest_sha256": self.manifest_sha256,
            "output_path": self.output_path,
            "output_sha256": self.output_sha256,
            "output_width": self.output_width,
            "output_height": self.output_height,
            "output_frames": self.output_frames,
            "duration_seconds": self.duration_seconds,
            "edit_count": self.edit_count,
            "ffmpeg_version": self.ffmpeg_version,
            "render_scope": self.render_scope,
            "not_for_air": self.render_scope == "internal-review",
        }


def _probe_output(path: Path, *, ffprobe_bin: str) -> dict:
    result = subprocess.run(
        [
            ffprobe_bin, "-v", "error", "-count_frames", "-select_streams", "v:0",
            "-show_entries", "stream=width,height,nb_read_frames",
            "-show_entries", "format=duration", "-of", "json", str(path),
        ],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise ValueError(f"ffprobe failed on rendered output: {result.stderr.strip()}")
    return json.loads(result.stdout)


def _ffmpeg_version(ffmpeg_bin: str) -> str:
    result = subprocess.run(
        [ffmpeg_bin, "-version"], capture_output=True, text=True,
    )
    first = (result.stdout or "").splitlines()
    return first[0].strip() if first else "unknown"


def render_manifest(
    manifest: AMVManifest,
    project_root: str | Path,
    output_path: str | Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
    usage_ledger: str | Path | None = None,
    job_id: str | None = None,
) -> RenderReceipt:
    """Verify, render, and probe-check one manifest. Raises on any mismatch.

    When ``usage_ledger`` and ``job_id`` are given, one ``render`` stage event
    is appended to the NouGenAMV workload ledger (see amv_usage.py) with the
    measured wall time, output/manifest hashes, and verification outcome.
    """
    started = time.monotonic()
    status = "failed"
    receipt: RenderReceipt | None = None
    try:
        media_paths = verify_media(manifest, project_root)
        output = Path(output_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        command = ffmpeg_command(manifest, media_paths, output, ffmpeg_bin=ffmpeg_bin)
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode != 0:
            raise ValueError(f"ffmpeg render failed: {result.stderr.strip()[-2000:]}")
        probe = _probe_output(output, ffprobe_bin=ffprobe_bin)
        stream = probe["streams"][0]
        frames = int(stream["nb_read_frames"])
        width, height = int(stream["width"]), int(stream["height"])
        duration = float(probe["format"]["duration"])
        expected_seconds = manifest.duration_frames * manifest.output_fps_den / manifest.output_fps_num
        if (width, height) != (manifest.output_width, manifest.output_height):
            raise ValueError(
                f"output raster {width}x{height} != manifest "
                f"{manifest.output_width}x{manifest.output_height}"
            )
        if frames != manifest.duration_frames:
            raise ValueError(
                f"output frames {frames} != manifest duration_frames {manifest.duration_frames}"
            )
        if abs(duration - expected_seconds) > 0.1:
            raise ValueError(
                f"output duration {duration:.3f}s != manifest {expected_seconds:.3f}s"
            )
        receipt = RenderReceipt(
            project_id=manifest.project_id,
            manifest_sha256=manifest.manifest_sha256(),
            output_path=str(output),
            output_sha256=_sha256_file(output),
            output_width=width,
            output_height=height,
            output_frames=frames,
            duration_seconds=duration,
            edit_count=len(manifest.edits),
            ffmpeg_version=_ffmpeg_version(ffmpeg_bin),
            render_scope=manifest.render_scope,
        )
        status = "completed"
        return receipt
    finally:
        if usage_ledger is not None and job_id is not None:
            from .amv_usage import AMVUsageEvent, append_usage_event

            append_usage_event(
                AMVUsageEvent(
                    event_id=f"{job_id}:render:1",
                    job_id=job_id,
                    stage="render",
                    provider="ffmpeg",
                    pricing_basis="free_local",
                    token_measurement="unavailable",
                    status=status,
                    execution_location="local",
                    model="local/ffmpeg",
                    duration_ms=(time.monotonic() - started) * 1000.0,
                    output_frames=manifest.duration_frames if receipt else None,
                    asset_count=len(manifest.assets),
                    manifest_sha256=manifest.manifest_sha256(),
                    output_sha256=receipt.output_sha256 if receipt else None,
                    verification_status="passed" if receipt else "failed",
                ),
                usage_ledger,
            )


def main(argv: list[str] | None = None) -> int:
    """CLI: render one manifest JSON against a project root of media files."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="amv_render",
        description="Render a NouGenMorph AMV contract manifest with FFmpeg.",
    )
    parser.add_argument("manifest", help="Path to the manifest JSON (schema nougenmorph-amv/0.1)")
    parser.add_argument("--project-root", required=True, help="Directory the manifest project_uris resolve against")
    parser.add_argument("--output", help="Output video path (required unless --check)")
    parser.add_argument("--check", action="store_true",
                        help="Validate only: check the manifest against the on-disk project and print a receipt; no render")
    parser.add_argument("--filtergraph-out", help="Also write the compiled filtergraph to this path")
    parser.add_argument("--receipt-out", help="Also write the render receipt JSON to this path")
    parser.add_argument("--ledger", help="Append a render usage event to this ledger JSONL")
    parser.add_argument("--job-id", help="Job id for the usage event (requires --ledger)")
    args = parser.parse_args(argv)

    manifest = load_manifest(args.manifest)
    if args.check:
        receipt = check_manifest(manifest, args.project_root)
        payload = json.dumps(receipt.to_dict(), indent=2, sort_keys=True)
        if args.receipt_out:
            Path(args.receipt_out).write_text(payload + "\n", encoding="utf-8")
        print(payload)
        return 0 if receipt.ok else 1
    if not args.output:
        parser.error("--output is required unless --check is given")
    if args.filtergraph_out:
        Path(args.filtergraph_out).write_text(build_filtergraph(manifest) + "\n", encoding="utf-8")
    receipt = render_manifest(
        manifest,
        args.project_root,
        args.output,
        usage_ledger=args.ledger,
        job_id=args.job_id,
    )
    payload = json.dumps(receipt.to_dict(), indent=2, sort_keys=True)
    if args.receipt_out:
        Path(args.receipt_out).write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
