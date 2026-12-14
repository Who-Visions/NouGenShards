"""Import an ad-hoc AMV session timeline into a contract AMVManifest.

VALIDATION STATUS: this converter was built against the field description in
the 2026-12-09 fleet lane report on the Gundam Wing "Ecstasy of Gold" draft,
and is validated against that draft's real ``timeline.json`` (kept as a test
fixture at ``tests/fixtures/amv/gundam-wing-draft-v1.timeline.json``): all 34
cuts import. It has not been validated against any other session's timeline.

The session format (schema ``nougenamv.timeline.v1`` and kin) is a working
document an editing session writes for itself: each cut with its source file,
in-point, duration, output placement, and SHA-256, plus the song file and
beat-grid notes. The contract manifest (``nougenmorph-amv/0.1``, see
:mod:`nougen_shards.amv_contract`) is the frozen, renderer-neutral form. This
module is the bridge between them, and it is deliberately conservative:

- Tolerant reader: reasonable key-name variants for cuts, in/out points,
  hashes, and the song are accepted (see the ``_*_KEYS`` tables).
- Fail loudly: any essential that cannot be mapped — a cut point, a hash, the
  source frame rate, the audio sample rate, a project-relative path — raises
  :class:`TimelineImportError` naming the edit and the missing essential. The
  converter never guesses a cut point or a hash, and never derives the source
  frame rate from rounded second values (the caller asserts it, or the
  timeline states it; the recorded frame numbers are then cross-checked
  against the recorded seconds as a sanity warning only).
- Rights: a timeline that does not state a rights status for a source gets
  ``rights_status="review"`` (unverified), never ``"authorized"``. The
  contract's rights gate then refuses to validate a manifest that edits such
  an asset; the import result says so plainly (``rights_unverified`` and
  ``validation_error``) instead of hiding it. The manifest *data* is still
  returned, with a stable ``manifest_sha256``, so the import is inspectable
  and becomes renderable the moment a rights ruling is recorded.

Known non-mappings (named in every result's ``notes`` when present): audio
fades and an audio offset have no contract representation (the contract
renderer is hard-cuts only); a source asset's ``duration_frames`` is recorded
as the deepest frame any edit reaches — a lower bound, since the true source
length is only knowable from the media itself.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path, PureWindowsPath
from typing import Any

from .amv_contract import AMVManifest, round_ratio_ties_even, source_duration_to_output_frames
from .amv_render import manifest_from_dict


class TimelineImportError(ValueError):
    """A timeline essential could not be mapped; the message names it."""


# --- tolerant key tables -------------------------------------------------

_CUTS_KEYS = ("edits", "cuts", "segments", "shots")
_PATH_KEYS = ("source_path", "source", "file", "path", "source_file")
_IN_FRAME_KEYS = ("source_in_frame", "in_frame", "start_frame", "source_start_frame")
_IN_SECONDS_KEYS = ("source_in_seconds", "in_seconds", "start_seconds", "source_start_seconds")
_DURATION_FRAMES_KEYS = ("duration_frames", "frames", "length_frames")
_DURATION_SECONDS_KEYS = ("duration_seconds", "duration_seconds_nominal", "length_seconds")
_OUT_START_KEYS = ("output_start_frame", "out_start_frame", "timeline_start_frame")
_OUT_END_KEYS = ("output_end_frame", "out_end_frame", "timeline_end_frame")
_SHA_KEYS = ("source_sha256", "sha256", "hash")
_TITLE_KEYS = ("title", "name", "shot", "shot_id")
_AUDIO_PATH_KEYS = ("audio_path", "audio", "song_path", "music_path")
_AUDIO_SHA_KEYS = ("audio_sha256", "song_sha256", "audio_hash")
_SAMPLE_RATE_KEYS = ("audio_sample_rate_hz", "sample_rate_hz", "audio_sample_rate")
_SOURCE_HASHES_KEYS = ("source_hashes", "hashes", "sources")
_TOTAL_FRAMES_KEYS = ("total_frames", "duration_frames", "output_frames")
_CONFIG_KEYS = ("config", "renderer_config")
_RIGHTS_KEYS = ("rights", "rights_status")
_FPS_NUM_KEYS = ("source_fps_num", "fps_num")
_FPS_DEN_KEYS = ("source_fps_den", "fps_den")


def _pick(mapping: dict, keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _slug(value: str, fallback: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or fallback


def _canonical_sha256(data: dict) -> str:
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _fps_pair(container: dict, *, where: str) -> tuple[int, int] | None:
    num = _pick(container, _FPS_NUM_KEYS)
    den = _pick(container, _FPS_DEN_KEYS)
    if num is not None and den is not None:
        return int(num), int(den)
    return None


@dataclass(frozen=True)
class TimelineImportResult:
    """Outcome of one timeline import.

    ``manifest`` is a validated :class:`AMVManifest` when every edited asset
    is rights-authorized and the frame math checks out; otherwise it is
    ``None`` and ``validation_error`` says why. ``manifest_data`` is the
    canonical manifest shape either way, and ``manifest_sha256`` is stable
    across imports of the same timeline.
    """

    project_id: str
    manifest: AMVManifest | None
    manifest_data: dict
    manifest_sha256: str
    edit_count: int
    asset_count: int
    rights_unverified: bool
    validation_error: str | None
    notes: tuple[str, ...]

    def summary(self) -> str:
        """One plain-language paragraph, safe to paste into a report."""
        base = (
            f"Imported {self.edit_count} edits over {self.asset_count} assets "
            f"for project {self.project_id!r}; manifest sha256 {self.manifest_sha256}."
        )
        if self.rights_unverified:
            base += (
                " RIGHTS UNVERIFIED: the timeline states no rights for its"
                " sources, so they import as rights_status='review' and the"
                " manifest FAILS the contract rights gate (it cannot be"
                " rendered) until a rights ruling is recorded."
            )
        elif self.manifest is None:
            base += f" The manifest does not validate: {self.validation_error}"
        else:
            base += " The manifest validates against the contract."
        return base


def import_timeline(
    timeline: dict,
    *,
    source_fps: tuple[int, int] | None = None,
    audio_sample_rate_hz: int | None = None,
    strip_prefix: str | None = None,
) -> TimelineImportResult:
    """Convert one session timeline dict into contract manifest data.

    ``source_fps`` and ``audio_sample_rate_hz`` are operator-asserted values
    used only when the timeline itself does not state them; if neither source
    states one, the import fails loudly naming it. ``strip_prefix`` turns the
    timeline's absolute paths into project-relative URIs by removing that
    prefix; an absolute path with no matching prefix fails loudly.
    """
    if not isinstance(timeline, dict):
        raise TimelineImportError("timeline must be a JSON object")
    notes: list[str] = []

    project_id = str(
        _pick(timeline, ("project_id", "project", "title")) or "imported-amv"
    )

    # --- audio ------------------------------------------------------------
    audio_path_raw = _pick(timeline, _AUDIO_PATH_KEYS)
    audio_sha = _pick(timeline, _AUDIO_SHA_KEYS)
    if not audio_path_raw:
        raise TimelineImportError("timeline states no audio/song file path")
    if not audio_sha:
        raise TimelineImportError("timeline states no audio/song sha256")
    sample_rate = audio_sample_rate_hz or _pick(timeline, _SAMPLE_RATE_KEYS)
    if not sample_rate:
        raise TimelineImportError(
            "audio sample rate is stated neither by the timeline nor by the"
            " caller (--audio-sample-rate); the contract requires it and it"
            " is never guessed"
        )
    if _pick(timeline, ("audio_offset_seconds", "audio_offset")) not in (None, 0):
        raise TimelineImportError(
            "timeline carries a non-zero audio_offset_seconds; the contract"
            " has no audio offset and the import will not silently drop it"
        )

    # --- output geometry ---------------------------------------------------
    out_fps_num = _pick(timeline, ("output_fps_num",))
    out_fps_den = _pick(timeline, ("output_fps_den",))
    if out_fps_num is None or out_fps_den is None:
        raise TimelineImportError("timeline states no output_fps_num/output_fps_den")
    width = _pick(timeline, ("output_width", "width"))
    height = _pick(timeline, ("output_height", "height"))
    if width is None or height is None:
        raise TimelineImportError("timeline states no output width/height")

    # --- source frame rate --------------------------------------------------
    src_fps = source_fps or _fps_pair(timeline, where="timeline")
    if src_fps is None:
        raise TimelineImportError(
            "source frame rate is stated neither by the timeline nor by the"
            " caller (--source-fps); frame math cannot be derived from the"
            " rounded second values a session timeline records"
        )
    src_fps_num, src_fps_den = int(src_fps[0]), int(src_fps[1])
    fps_origin = "caller-asserted" if source_fps else "timeline-stated"
    notes.append(f"source fps {src_fps_num}/{src_fps_den} ({fps_origin})")

    # --- cuts ----------------------------------------------------------------
    cuts = _pick(timeline, _CUTS_KEYS)
    if not cuts:
        raise TimelineImportError("timeline has no cuts list (edits/cuts/segments/shots)")
    hash_table = _pick(timeline, _SOURCE_HASHES_KEYS) or {}

    def project_uri(raw_path: str, *, label: str) -> str:
        # A Windows drive ("C:\...", "C:...") or UNC share is absolute too;
        # without this a Windows timeline skipped --strip-prefix entirely.
        if not raw_path.startswith(("/", "\\")) and not PureWindowsPath(raw_path).drive:
            return raw_path.replace("\\", "/")
        posix_path = raw_path.replace("\\", "/")
        posix_prefix = (strip_prefix or "").replace("\\", "/")
        if posix_prefix and posix_path.startswith(posix_prefix):
            return posix_path[len(posix_prefix):]
        raise TimelineImportError(
            f"{label}: path {raw_path!r} is absolute and no matching"
            " --strip-prefix was given; the contract requires"
            " project-relative URIs and the import will not invent one"
        )

    assets: dict[str, dict] = {}
    edits: list[dict] = []
    used_shot_ids: set[str] = set()
    cursor = 0
    seconds_cross_check_max = 0.0

    def asset_for(raw_path: str, sha: str, label: str) -> str:
        if raw_path in assets:
            if assets[raw_path]["sha256"] != sha:
                raise TimelineImportError(
                    f"{label}: conflicting sha256 for {raw_path!r} across edits"
                )
            return assets[raw_path]["asset_id"]
        stem = Path(raw_path).stem
        episode = re.search(r"(\d+)\s*(?:\[|$)", stem)
        base = f"ep{episode.group(1)}" if episode else _slug(stem, "asset")
        asset_id = base
        suffix = 2
        taken = {a["asset_id"] for a in assets.values()}
        while asset_id in taken:
            asset_id = f"{base}-{suffix}"
            suffix += 1
        rights = _rights_for(timeline, raw_path)
        assets[raw_path] = {
            "asset_id": asset_id,
            "sha256": sha,
            "project_uri": project_uri(raw_path, label=label),
            "fps_num": src_fps_num,
            "fps_den": src_fps_den,
            "duration_frames": 0,  # lower bound, raised below
            "rights_status": rights[0],
            "rights_evidence_ref": rights[1],
        }
        return asset_id

    for index, cut in enumerate(cuts):
        label = f"edit {index}"
        raw_path = _pick(cut, _PATH_KEYS)
        if not raw_path:
            raise TimelineImportError(f"{label}: no source file path under any known key")
        title = str(_pick(cut, _TITLE_KEYS) or f"edit-{index}")
        label = f"edit {index} ({title!r})"

        in_frame = _pick(cut, _IN_FRAME_KEYS)
        in_seconds = _pick(cut, _IN_SECONDS_KEYS)
        if in_frame is None:
            if in_seconds is None:
                raise TimelineImportError(
                    f"{label}: no source in-point (frame or seconds); cut"
                    " points are never guessed"
                )
            exact = Fraction(str(in_seconds)) * src_fps_num / src_fps_den
            in_frame = round_ratio_ties_even(exact.numerator, exact.denominator)
            notes.append(f"{label}: in-point derived from seconds at the stated fps")
        in_frame = int(in_frame)
        if in_seconds is not None:
            drift = abs(in_frame - float(in_seconds) * src_fps_num / src_fps_den)
            seconds_cross_check_max = max(seconds_cross_check_max, drift)

        duration = _pick(cut, _DURATION_FRAMES_KEYS)
        out_start = _pick(cut, _OUT_START_KEYS)
        out_end = _pick(cut, _OUT_END_KEYS)
        if out_start is None:
            out_start = cursor
        out_start = int(out_start)
        if out_end is not None:
            out_end = int(out_end)
            span = out_end - out_start
            if duration is not None and int(duration) != span:
                raise TimelineImportError(
                    f"{label}: duration_frames {duration} disagrees with the"
                    f" output span {span}; refusing to guess which is right"
                )
            duration = span
        elif duration is not None:
            duration = int(duration)
            out_end = out_start + duration
        else:
            seconds = _pick(cut, _DURATION_SECONDS_KEYS)
            if seconds is None:
                raise TimelineImportError(
                    f"{label}: no duration (frames, output span, or seconds);"
                    " cut lengths are never guessed"
                )
            exact = Fraction(str(seconds)) * int(out_fps_num) / int(out_fps_den)
            duration = round_ratio_ties_even(exact.numerator, exact.denominator)
            out_end = out_start + duration
        duration = int(duration)

        expected_span = source_duration_to_output_frames(
            duration, src_fps_num, src_fps_den, int(out_fps_num), int(out_fps_den)
        )
        if expected_span != out_end - out_start:
            raise TimelineImportError(
                f"{label}: output span {out_end - out_start} != the contract's"
                f" 1x conversion of {duration} source frames ({expected_span});"
                " the timeline's frame math does not map onto the contract"
            )

        sha = _pick(cut, _SHA_KEYS) or hash_table.get(raw_path)
        table_sha = hash_table.get(raw_path)
        if _pick(cut, _SHA_KEYS) and table_sha and _pick(cut, _SHA_KEYS) != table_sha:
            raise TimelineImportError(
                f"{label}: the edit's sha256 disagrees with the timeline's"
                " source_hashes table; hashes are never guessed or merged"
            )
        if not sha:
            raise TimelineImportError(
                f"{label}: no sha256 for {raw_path!r} on the edit or in the"
                " source_hashes table; hashes are never guessed"
            )

        asset_id = asset_for(str(raw_path), str(sha), label)
        asset = assets[str(raw_path)]
        asset["duration_frames"] = max(asset["duration_frames"], in_frame + duration)

        shot_id = _slug(title, f"edit-{index}")
        if shot_id in used_shot_ids:
            shot_id = f"{shot_id}-{index}"
        used_shot_ids.add(shot_id)
        edits.append({
            "asset_id": asset_id,
            "source_sha256": str(sha),
            "shot_id": shot_id,
            "source_in_frame": in_frame,
            "source_out_frame": in_frame + duration,
            "output_start_frame": out_start,
            "output_end_frame": out_end,
            "rationale_evidence_refs": [f"timeline-import:{project_id}"],
            "anchor_sample_index": None,
            "impact_source_frame": None,
        })
        cursor = max(cursor, out_end)

    if seconds_cross_check_max > 1.0:
        notes.append(
            f"warning: recorded seconds drift up to {seconds_cross_check_max:.2f}"
            " frames from the recorded frame numbers; the frames govern"
        )

    total_frames = _pick(timeline, _TOTAL_FRAMES_KEYS)
    duration_frames = int(total_frames) if total_frames else cursor
    if edits and edits[-1]["output_end_frame"] > duration_frames:
        raise TimelineImportError("edits extend past the timeline's total_frames")

    # --- config / renderer ---------------------------------------------------
    config = _pick(timeline, _CONFIG_KEYS) or {}
    config_sha = _canonical_sha256(config if isinstance(config, dict) else {"raw": config})
    renderer_config: dict[str, Any] = {}
    if isinstance(config, dict):
        if "crf" in config:
            renderer_config["x264_crf"] = int(config["crf"])
        if "preset" in config:
            renderer_config["x264_preset"] = str(config["preset"])
        unmapped = sorted(set(config) - {"crf", "preset"})
        if unmapped:
            notes.append(
                "config keys with no contract representation (not carried): "
                + ", ".join(unmapped)
            )
    if _pick(timeline, ("beat_grid_note", "beat_grid", "beats")):
        notes.append("beat-grid note carried in the import record, not the manifest")
    notes.append(
        "asset duration_frames values are lower bounds (deepest frame any"
        " edit reaches); true source lengths require the media"
    )

    manifest_data = {
        "project_id": project_id,
        "audio_sha256": str(audio_sha),
        "audio_project_uri": project_uri(str(audio_path_raw), label="audio"),
        "audio_sample_rate_hz": int(sample_rate),
        "output_fps_num": int(out_fps_num),
        "output_fps_den": int(out_fps_den),
        "output_width": int(width),
        "output_height": int(height),
        "duration_frames": duration_frames,
        "config_sha256": config_sha,
        "assets": [assets[path] for path in assets],
        "edits": edits,
        "schema_version": "nougenmorph-amv/0.1",
        "renderer": "renderer-neutral",
        "renderer_config": renderer_config,
    }

    rights_unverified = any(
        asset["rights_status"] != "authorized" for asset in manifest_data["assets"]
    )
    manifest: AMVManifest | None = None
    validation_error: str | None = None
    try:
        manifest = manifest_from_dict(manifest_data)
    except ValueError as exc:
        validation_error = str(exc)
    digest = manifest.manifest_sha256() if manifest is not None else _canonical_sha256(manifest_data)
    return TimelineImportResult(
        project_id=project_id,
        manifest=manifest,
        manifest_data=manifest_data,
        manifest_sha256=digest,
        edit_count=len(edits),
        asset_count=len(manifest_data["assets"]),
        rights_unverified=rights_unverified,
        validation_error=validation_error,
        notes=tuple(notes),
    )


def _rights_for(timeline: dict, raw_path: str) -> tuple[str, str | None]:
    """Rights for one source: stated, or unverified ('review'). Never invented."""
    rights = _pick(timeline, _RIGHTS_KEYS)
    stated: Any = None
    if isinstance(rights, dict):
        per_source = rights.get(raw_path) or rights.get(Path(raw_path).name)
        stated = per_source if per_source is not None else rights.get("status")
        if isinstance(stated, dict):
            status = stated.get("status")
            evidence = stated.get("evidence_ref") or stated.get("evidence")
            if status == "authorized" and evidence:
                return "authorized", str(evidence)
            if status in ("review", "blocked"):
                return status, evidence and str(evidence) or None
            return "review", None
        if stated == "authorized":
            evidence = rights.get("evidence_ref") or rights.get("evidence")
            if evidence:
                return "authorized", str(evidence)
            return "review", None
        if stated in ("review", "blocked"):
            return stated, None
        if stated is not None:
            raise TimelineImportError(f"unrecognized rights status in timeline: {stated!r}")
    elif isinstance(rights, str):
        if rights in ("review", "blocked"):
            return rights, None
        if rights == "authorized":
            return "review", None  # a bare claim without evidence is not authorization
    return "review", None


def load_timeline(path: str | Path) -> dict:
    """Load a session timeline JSON file."""
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    """CLI: import one session timeline JSON into a contract manifest JSON."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="amv_timeline_import",
        description="Import an ad-hoc AMV session timeline into a contract manifest.",
    )
    parser.add_argument("timeline", help="Path to the session timeline JSON")
    parser.add_argument("--out", help="Write the manifest JSON here")
    parser.add_argument("--source-fps", help="Asserted source frame rate, NUM/DEN (if the timeline does not state it)")
    parser.add_argument("--audio-sample-rate", type=int, help="Asserted audio sample rate in Hz (if the timeline does not state it)")
    parser.add_argument("--strip-prefix", help="Prefix removed from absolute paths to form project-relative URIs")
    args = parser.parse_args(argv)

    source_fps = None
    if args.source_fps:
        num, _, den = args.source_fps.partition("/")
        source_fps = (int(num), int(den or "1"))
    result = import_timeline(
        load_timeline(args.timeline),
        source_fps=source_fps,
        audio_sample_rate_hz=args.audio_sample_rate,
        strip_prefix=args.strip_prefix,
    )
    if args.out:
        Path(args.out).write_text(
            json.dumps(result.manifest_data, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    print(result.summary())
    for note in result.notes:
        print(f"note: {note}")
    if result.validation_error:
        print(f"validation: {result.validation_error}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
