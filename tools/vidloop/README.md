# vidloop

Previs -> production -> post loop for AI video. Source of record for the toolkit that runs from `~/.nougen/bin/vidloop` on Blade.

- `previs.cpp`: C++ animatic renderer (params: robot, sky, ground, dishes, dolly, lasers_at, secs).
- `post.cpp`: C++ post renderer (op=recolor with hue/sat/value mask, op=portal overlay; box and time window limits).
- `vidloop.py`: wrapper (previs, sheet, post, plate, cost). The provider-calling `gen` stage is deliberately not in this copy (unverified, network surface).
- `SKILL.md`: the Claude skill.

Build: `zig c++ -O2 -o previs previs.cpp` and `zig c++ -O2 -o post post.cpp` (Windows: pipes are set to binary mode in source). No binaries are committed.
