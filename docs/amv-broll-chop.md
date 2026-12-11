# AMV stack for B-roll chopping — design note

Dave's order, 2026-12-09: "we want to take this code and use it for how we
chop up b roll." The code is the NouGenShards AMV stack; the target is how
Nou Gen News chops B-roll for edition videos. This note is the mapping, the
one contract extension it required, and the first proof. Status: design +
proof landed on branch `nou/amv-render` (PR #1306); nothing merged.

## The three AMV surfaces (what exists)

| Surface | Where | What it does |
|---|---|---|
| Contract | `src/nougen_shards/amv_contract.py` (main) | Typed, renderer-neutral `AMVManifest` (schema `nougenmorph-amv/0.1`): `SourceAsset` (sha256, project-relative URI, rational fps, frame duration, rights status + evidence ref) and `EditDecision` (integer source/output frame ranges, optional impact-frame→audio-anchor alignment in exact rational math). Validator enforces hash↔asset identity, the rights gate, exact 1× source→output duration conversion, edit ordering. Canonical JSON + `manifest_sha256()`. |
| Contract renderer | `src/nougen_shards/amv_render.py` (PR #1306) | FFmpeg adapter for the contract. Fails closed on any asset/audio sha256 mismatch, rejects overlapping edits, fills gaps with black, compiles one deterministic filtergraph (exact frame trims → fps conversion → scale), renders libx264/aac, ffprobe-verifies output (raster, frame count, duration) and returns a `RenderReceipt`. `--check` = validate-only preflight. |
| Timeline renderer | `tools/amv_render_timeline.py` (PR #1305, branch `feat/amv-render-timeline`) | Re-renders a draft from the ad-hoc session format `nougenamv.timeline.v1`: rebuilds the Oct 9 filtergraph byte-identically (verified), input-seek per edit, fades in/out, `--check-hashes` against the timeline's recorded source hashes. No manifest, no rights gate, no output verification. |
| Converter | `src/nougen_shards/amv_timeline_import.py` (PR #1306) | Session timeline → contract manifest. Tolerant reader, fails loudly on unmappable essentials, never upgrades unstated rights past `review`. Validated on the real Wing timeline (34/34 cuts). |

## B-roll inventory (2026-12-09, Drive: Chunks Inbox/Kaedra)

Kaedra files B-roll in dated folders. Clips (video only; each folder also
carries stills and a SOURCES doc):

- `B-roll-2026-12-09-afternoon-videos` — nano-banana-3.mp4 (6.9 MB),
  rayearth-return.mp4 (9.9 MB), noface-skiing.mp4 (4.1 MB)
- `B-roll-2026-12-09-rhea-videos` — 7 clips (sonic-4-trailer 20.8 MB,
  fortnite-ai-skins 23.0 MB, playstation-plus-december 16.6 MB,
  one-piece-reboot 10.6 MB, bioware-merch-mass-effect-teaser 7.0 MB,
  sss-class-revival-hunter 4.6 MB, bioware-merch 1.1 MB)
- `B-roll-2026-12-08-nou` — 12 clips across 7 story slugs (canada-byelections,
  pentagon-ukraine, roman-telescope, doomsday-mcfeely, rayman-anti-ai,
  cohere-transcribe, acer-atlas8)
- `B-roll-2026-12-08` — 6 clips (florence-pugh-van-herpen ×2,
  zendaya-paris-dune ×2, mariah-super-bowl ×2)
- `B-roll-2026-12-09-midnight`, `B-roll-2026-12-09-afternoon-nbc100` — stills only

Provenance today = one SOURCES doc per folder: title, channel/source, URL,
and a folder-level rights note. The afternoon-videos SOURCES doc states it
plainly: "all videos are copyrighted by their owners. Downloaded copies are
for internal B-roll cutting / editorial review only. Broadcast or commercial
use needs clearance from the rights holder." One story (operation-advent) is
link-only precisely because download/rights were unclear — the provenance
discipline already exists; it just isn't machine-readable yet.

## How B-roll is chopped today: it isn't

Searched 2026-12-09: the cover pipeline (`cover-generator/generate_covers.py`)
consumes Kaedra's B-roll **stills** as cover shells — that is the only
automated consumer of her B-roll. No code in the Remotion project, the video
prep packages, or the workspace scripts chops her **clips** into edition-video
inserts; edition videos themselves are still one-off builds (Flow Desk Open,
Veo cold-open tests). B-roll chopping for editions is unbuilt, not ad-hoc.
This lane builds it.

## The mapping: a B-roll chop is a manifest

The AMV contract already models the chop. The translation is 1:1:

| B-roll chop concept | Contract term |
|---|---|
| One filed clip | `SourceAsset` — sha256 of the downloaded file, project-relative URI, probed fps + frame count, `rights_status` + `rights_evidence_ref` carried from the folder's SOURCES doc (Drive file id + the item's source/channel/URL line) |
| The narration segment the B-roll runs under (chair chunk or Nou segment from the edition package) | The manifest **audio**: `audio_sha256`, `audio_project_uri`, `audio_sample_rate_hz`. Its duration sets `duration_frames` — the B-roll track is exactly as long as the voice it illustrates |
| One trim of a clip laid against a phrase of the narration | `EditDecision` — source frame range → output frame range at 1×, `shot_id` = story slug + sequence, `rationale_evidence_refs` = the narration chunk's script + the storyboard row |
| The chopped B-roll track | The renderer's output + `RenderReceipt` (output sha256, frames, raster, duration) — the receipt is the per-shot provenance record the prep package carries |
| Word/phrase timing for cut placement | Narration phrase boundaries (silencedetect/whisper word timings on the chunk). The contract's `anchor_sample_index` + `impact_source_frame` pair exists for landing a specific source frame on a specific narration sample when a chop needs that precision; sequential phrase-laid trims are the default |

Workflow per story: download the folder's clips → probe + hash → build the
manifest from the narration chunk and the storyboard → `amv_render --check`
(preflight: hashes, frame math, rights vs scope) → render → receipt into the
edition's video prep package. The manifest is the chop; re-cutting is editing
data, not re-rolling ffmpeg by hand.

## Where B-roll genuinely differs — and the smallest extensions

1. **Rights state is the normal case, not the exception.** AMV sources were
   the operator's own project files; desk B-roll arrives as *review* —
   provenance recorded, clearance pending (the SOURCES docs say so in
   words). Under the original gate, no B-roll manifest could render at all,
   including the internal review cuts the SOURCES docs explicitly permit.
   **Extension (implemented, this branch): `AMVManifest.render_scope`** —
   `"air"` (default) keeps the original rule exactly: only `authorized`
   assets may be edited. `"internal-review"` additionally permits `review`
   assets; `blocked` is refused under every scope. The render receipt
   stamps `render_scope` and `not_for_air`, and `--check` evaluates rights
   against the scope. The field is omitted from canonical JSON at its
   default, so pre-extension manifests (including the Wing import) hash
   identically. Clearing a clip for air stays a human act: flip the asset
   to `authorized` with the clearance as its `rights_evidence_ref`, and the
   same manifest re-renders under scope `air`.
2. **Multiple candidate clips per story.** Kaedra files 1–2 clips per slug,
   sometimes more across folders. The contract takes exactly the assets the
   edits name — candidate selection is a *planning* act that happens before
   the manifest freezes (storyboard step), not a contract concept. No
   extension: unchosen candidates simply never become assets. (If a future
   lane wants ranked alternates, that belongs in the storyboard/chop-plan
   layer above the manifest, beside Nominate → Judge → Fuse — not in the
   renderer-neutral contract.)
3. **Stills are not choppable by this stack.** Most of Kaedra's B-roll is
   photos; the contract is frame-based video only. Stills stay where they
   already work (cover shells; kenburns/stills modes in the video skill).
   No extension proposed.
4. **The clip's own audio is discarded.** Filed clips carry their own audio
   tracks; the manifest's single audio is the narration, and the renderer
   maps only that. This matches the lane rule (B-roll runs silent under the
   locked voice) with no extension — but a chop that ever wants a clip's
   natural sound has no contract representation today. Named, not built.

## Proof — one story, real files (2026-12-09)

**Pick:** story `nano-banana-3`, Afternoon Edition 2026-12-09. Freshest
B-roll folder (`B-roll-2026-12-09-afternoon-videos`, filed today), the clip
slug matches the narration segment slug exactly, and the narration is
Kaedra's own filed chunk for the same edition
(`2026-12-09_afternoon_kaedra_nano-banana-3.mp3`, 44.259 s, 24 kHz).

- Clip: `nano-banana-3.mp4`, 6,912,391 B, 1280×720, 30 fps, 2148 frames,
  sha256 `da92dbea…f9c`. Source: Google Gemini official launch video, per
  SOURCES doc (Drive `1Q5tZ7QjWsG_vaknRHcrHsM27ph6qEvqK`) — rights `review`.
- Chop: 3 trims laid on narration phrase boundaries (silencedetect −35 dB):
  frames 0–278 / 600–1072 / 1500–2078 → output 0–278 / 278–750 / 750–1328.
- Manifest sha256 `660e844e…8822`; scope `internal-review`; `--check` 6/6 green.
- Render: 1280×720, 30 fps, **1328 frames, 44.267 s** (narration 44.259 s;
  +8 ms frame-quantization pad), 16,743,954 B, output sha256 `3771473e…8f`.
  Receipt verified by independent ffprobe; review frames eyeballed — real
  clip content at all three trims, no black.
- Artifacts: `docs/amv-broll-proof-2026-12-09/` (manifest, receipt,
  storyboard) on this branch; job folder
  `~/workspace/video-cuts/amv-broll-proof-2026-12-09/`; watchable copy
  `~/workspace/your_files/amv-broll-proof-nano-banana-3.mp4`.
- The proof cut is an **internal-review render** — it demonstrates the chop
  end-to-end and must not air; the clip's clearance is still pending, which
  is exactly the state the receipt's `not_for_air: true` records.

## Gate counts

- AMV suites (render + timeline import + usage + morph atoms): **41 passed**
  (37 before this branch's scope tests; +4 render_scope tests).
- Repo tenancy gate (`test_multitenancy` + `test_mcp_oauth`): **37 passed**.
