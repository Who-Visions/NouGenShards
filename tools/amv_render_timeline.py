#!/usr/bin/env python3
"""Re-render a NouGenAMV draft from its nougenamv.timeline.v1 JSON.

Rebuilds the exact ffmpeg filtergraph the Oct 9 Gundam Wing draft used
(per-edit fps -> trim -> scale -> concat, fade in/out, song as audio).

  amv_render_timeline.py TIMELINE.json [--out OUT.mp4] [--limit N]
                         [--print-graph] [--dry-run] [--check-hashes]

--limit N renders only the first N edits (quick preview).
"""

import argparse, hashlib, json, os, shlex, subprocess, sys


def build_graph(tl, edits):
    w, h = tl["output_width"], tl["output_height"]
    fps = f"{tl['output_fps_num']}/{tl['output_fps_den']}"
    parts = []
    for i, e in enumerate(edits):
        parts.append(
            f"[{i}:v:0]fps={fps},trim=end_frame={e['duration_frames']},"
            f"setpts=PTS-STARTPTS,scale={w}:{h}:flags=lanczos,setsar=1[v{i}]"
        )
    labels = "".join(f"[v{i}]" for i in range(len(edits)))
    frames = sum(e["duration_frames"] for e in edits)
    dur = frames * tl["output_fps_den"] / tl["output_fps_num"]
    cfg = tl["config"]
    fo = min(cfg["fade_out_seconds"], dur)
    parts.append(f"{labels}concat=n={len(edits)}:v=1:a=0[basev]")
    parts.append(
        f"[basev]fade=t=in:st=0:d={cfg['fade_in_seconds']:g},"
        f"fade=t=out:st={max(dur - fo, 0):.6f}:d={fo:g},format={cfg['pixel_format']}[outv]"
    )
    return ";".join(parts), dur


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("timeline")
    ap.add_argument("--out")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--print-graph", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--check-hashes", action="store_true")
    a = ap.parse_args()

    tl = json.load(open(a.timeline))
    assert tl.get("schema_version") == "nougenamv.timeline.v1", "unknown schema"
    edits = tl["edits"][: a.limit] if a.limit else tl["edits"]
    graph, dur = build_graph(tl, edits)
    if a.print_graph:
        print(graph)
        return 0

    missing = [e["source_path"] for e in edits if not os.path.exists(e["source_path"])]
    if not os.path.exists(tl["audio_path"]):
        missing.append(tl["audio_path"])
    if missing:
        print(
            "missing inputs:\n  " + "\n  ".join(sorted(set(missing))), file=sys.stderr
        )
        return 2
    if a.check_hashes:
        for p in sorted({e["source_path"] for e in edits}):
            want = tl["source_hashes"].get(p)
            got = sha256(p)
            print(("OK  " if got == want else "BAD ") + os.path.basename(p))
            if got != want:
                return 3

    cfg = tl["config"]
    fo = min(cfg["fade_out_seconds"], dur)
    cmd = ["ffmpeg", "-hide_banner", "-y"]
    for e in edits:
        cmd += ["-ss", str(e["source_in_seconds"]), "-i", e["source_path"]]
    cmd += ["-ss", str(tl.get("audio_offset_seconds", 0)), "-i", tl["audio_path"]]
    cmd += [
        "-filter_complex",
        graph,
        "-map",
        "[outv]",
        "-map",
        f"{len(edits)}:a:0",
        "-t",
        f"{dur:.6f}",
        "-c:v",
        "libx264",
        "-preset",
        cfg["preset"],
        "-crf",
        str(cfg["crf"]),
        "-pix_fmt",
        cfg["pixel_format"],
        "-c:a",
        cfg["audio_codec"],
        "-b:a",
        cfg["audio_bitrate"],
        "-af",
        f"afade=t=in:st=0:d={cfg['fade_in_seconds']:g},"
        f"afade=t=out:st={max(dur - fo, 0):.6f}:d={fo:g}",
        "-movflags",
        "+faststart",
        a.out or tl["output_path"].replace(".mp4", ".rerender.mp4"),
    ]
    if a.dry_run:
        print(shlex.join(cmd))
        return 0
    return subprocess.call(cmd)


if __name__ == "__main__":
    sys.exit(main())
