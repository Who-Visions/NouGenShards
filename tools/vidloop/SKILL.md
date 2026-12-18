---
name: vidloop
description: Previs -> production -> post loop for AI video. Render a C++ animatic (previs), send it plus reference stills to a video model as the motion/layout guide, then fix color/text/FX in post with a C++ renderer instead of regenerating. Use when the user wants a video, ad, or short film with controllable shots, wants to preview before spending credits, or wants to tweak a generated clip (recolor, add an effect, extend, fix text) without re-rolling.
---
# vidloop (adapted from the "previs -> produce -> post" workflow)
Toolkit: `~/.nougen/bin/vidloop/` (`previs.exe`, `post.exe`, `vidloop.py`). Compiled with `zig c++ -O2` (no g++/MSVC on PATH on Blade).

## Stages
1. **Previs (free, iterate here).** `python vidloop.py previs -o pv.mp4 robot=ff7a1a secs=6 dishes=7 lasers_at=0`.
   Every creative change (color, length, camera dolly, beat timing) is a param or a source edit to `previs.cpp`; re-render costs nothing.
   For new subjects, have a fleet lane (Rule 0.8) draft a new scene function in previs.cpp, compile, `sheet`, review.
2. **Production (paid).** `vidloop.py gen pv.mp4 --ref still.png --prompt "..." -o clip.mp4`. Env-driven provider (see docstring); pay-as-you-go aggregator preferred over subscription, with a second provider as fallback. Pick the model per shot: cinematic live-action vs 2D animation. The previs is the reference so layout/camera/timing carry over.
3. **Post (free).** Targeted fixes, no regeneration:
   - recolor: `post clip.mp4 -o out.mp4 op=recolor hue_from=28 hue_tol=10 hue_to=215 sat_min=0.8 feather=6`
   - FX overlay: `post ... op=portal cx=500 cy=130 r=70 color=2a7bff t0=1 t1=3`
   - region/time limit any op with `box=x0,y0,x1,y1 t0= t1=`
   Rule: if the *motion or 3D* is wrong, go back to previs; post is for color, text, overlays, tails.

## Verify loop (mandatory, from the source video: the model checks its own work)
After EVERY render/post: `vidloop.py sheet out.mp4 -o s.png -n 8`, downscale under 50KB (`ffmpeg -vf scale=640:-1 -q:v 8`), LOOK at it. Check for mask leaks (verified failure mode: hue key at tol=18 recolored the warm ground; fixed with sat_min=0.8, tol=10 = the video's "warm window light" bug). Never claim done without a sheet.

## Amendments vs the video
- Model-agnostic: the video uses GPT "Astra" in Codex; here any coach lane drives it (Claude, Codex, Gemini). Video understanding is approximated by contact-sheet inspection; swap in a real video-understanding model for tracking if available.
- No Higgsfield: provider is env config (`VIDLOOP_GEN_*`), keys via keymaker (`keyfor.py`), never plaintext.
- Windows pitfall fixed: stdin/stdout must be `_O_BINARY` or raw frames corrupt on 0x0A.
- Post ops are mask-based (hue/sat/value + box + time window), not tracked per-frame; for moving targets give `box` keyframes (split into time segments) or extend post.cpp with a tracker.
- Cost note from source: ~$3/15s on top video models, so every previs iteration saved is a re-roll avoided.
- Provenance (Remix Doctrine): idea/workflow taken from the cited YouTube video; code here is original.

## NouGen-native wiring
- **Paths** resolve env -> default: `VIDLOOP_HOME` (toolkit), `NOUGEN_ROOT` (logs, keymaker). No hardcoded user paths (Rule 0.0.4).
- **Keys** only via keymaker: `gen` re-execs itself under `keyfor.py <slot> --exec`, so the secret lives in the child env only. Set `VIDLOOP_GEN_KEY_NAME` to the slot; never paste keys.
- **Receipts**: every stage appends `{stage,out,rc,bytes,params}` to `$NOUGEN_ROOT/logs/vidloop.jsonl` and prints OK/FAIL from the real exit code + file existence (Truth Anchor). `VIDLOOP_SHARD=1` also writes a vault shard (`nougen add --tags vidloop,video`).
- **Lane jobs**: run paid/long stages as `nougen lane run --task vidloop-gen -- python vidloop.py gen ...` so the dispatcher gets one completion wake.
- **Fleet drafting (Rule 0.8)**: new previs scenes/post ops are drafted by the free fleet (`ollama_worker.py --task "write a C++ scene fn for previs.cpp ..." --file previs.cpp`), compiled with `zig c++ -O2`, then verified with `sheet`. Coach only reviews.
- **Windows**: child processes use CREATE_NO_WINDOW (Rule 0.3); raw pipes are binary-mode.
- **Console-free review**: sheets must be downscaled <50KB before inline Read (context budget hook).

## Muse Video 2 profile (source: YT Fvzu8J3IniE, one creator's early tests; treat as hypotheses, re-verify per project)
Claims: most photoreal model he'd used; native audio (ASMR taps, speech); finger-counting 1-10 correct; only 720p; ~30 credits per 30s clip (a ~4.5 min film ~3,000 credits); consistency is weak ("baby model").
Rules distilled:
1. **References must look imperfect.** Clean/perfect stills -> plastic output. Run `vidloop.py plate clean.png -o ref.png grain=20 soft=0.6 sat=0.85` before sending (verified: command runs; effect on Muse output UNVERIFIED).
2. **Fewer references.** Reference only what must stay consistent (the character). Put location, lighting, blocking in the prompt.
3. **Short cinematic beats, not travel.** Ask for quick pieces of art; avoid "cross from this side of the room to that side" style continuity across a clip. Use previs for layout/camera only when the model accepts a video reference; else use it to author the prompt and the still.
4. **Best fit:** UGC / handheld-feel / ASMR / dialogue-light realism. Weak fit: strict multi-shot continuity (use previs + vidloop post instead).
5. **Budget first:** `vidloop.py cost secs=30 takes=3 cps=<live rate> usd_per_credit=<live>`; rates are never built in.
Prompt skeleton (fill from previs sheet): `[shot size/lens/camera move], [subject + one defining trait], [action in 1 beat], [location + practical light], [film stock/grain/imperfection cues], [audio: ambient + any line of dialogue]`.
Provider wiring: Muse access path unknown here; point `VIDLOOP_GEN_URL/STATUS_URL/KEY_NAME` at it. (A Muse MCP lane `ask_muse` exists in nougen-shards; check it before building a REST adapter.)
