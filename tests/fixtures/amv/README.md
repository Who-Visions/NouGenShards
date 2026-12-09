# AMV test fixtures — provenance

`gundam-wing-draft-v1.timeline.json` and `gundam-wing-draft-v1-filtergraph.txt`
are the real session artifacts of the Gundam Wing x "Ecstasy of Gold" AMV
draft v1 (rendered 2025-10-09), pulled from the operator's Mac mini on
2026-12-09.

- Source machine: Mac mini, `/Users/kushboygroup/.nougen/amv/gundam-wing/`
  (timeline + filtergraph lived beside the rendered draft in `rendered/`;
  the draft's render log was 0 bytes).
- The timeline is schema `nougenamv.timeline.v1`: 34 edits, 31 hashed source
  episodes, output 1440x1072 @ 24000/1001, 5681 frames (~3:57).
- The source episodes and the song referenced by the timeline are NOT in
  this repo and are not on this machine; only the timeline and its saved
  filtergraph were pulled. A full re-render proof therefore still has to
  happen where the media lives.
- The timeline carries no rights statement for its sources. The converter
  (`nougen_shards.amv_timeline_import`) therefore imports them as
  rights-unverified, and the imported manifest fails the contract rights
  gate until a rights ruling is recorded. That is the intended behavior,
  not a fixture defect.
