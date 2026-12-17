# Storyboard — B-roll chop proof, Afternoon Edition 2026-12-09, story: nano-banana-3

Method: AMV stack (docs/amv-broll-chop.md in NouGenShards). Narration = Kaedra's own
filed chunk (audio anchor). Phrase boundaries from ffmpeg silencedetect on the
narration (-35 dB, ≥0.25 s); cuts land in the pauses. Manifest sha256
660e844ecf22d47233bdad5e841f7d4ae745aaf215c852954aea21a391418822. Render scope:
internal-review (clip rights = review per SOURCES doc; NOT FOR AIR).

| # | Time (in–out) | Words (narration span) | Shot | Source trim (clip frames) | Notes |
|---|---|---|---|---|---|
| 1 | 00:00.0–00:09.3 | "It slices pictures into layers… Pull any object out with a tap, a doodle, or a prompt." | B-roll, clip head: launch-video open + layers demo | 0–278 | Cut lands in the 9.26 s pause |
| 2 | 00:09.3–00:25.0 | "Recolor by hex code… the export is the bit that got the room talking… thirty-three dollars sixty per thousand images at one-K." | B-roll, mid-clip demo span | 600–1072 | Cut lands at the 25.00 s pause |
| 3 | 00:25.0–00:44.3 | "And it ships in the Gemini app, Search, and Flow… Nou, the flat picture just learned to peel." | B-roll, late-clip span incl. creator demos | 1500–2078 | Runs to narration end (44.26 s) |

Verification: ffprobe on the render — 1280×720, 30 fps, 1328 frames, 44.267 s
(narration 44.259 s; +8 ms frame-quantization pad), 16,743,954 B, output sha256
3771473ec71bb81d42cd48dd2bc771a789d3a6c2351d6d79f8b8825128fadd8f. Review frames
at output frames 30/400/900/1300 eyeballed: real clip content, no black gaps.
