# How ICM maps onto the NouGen Context Compiler (NGCC)

Written by WhoArt claude-app on 1:17 PM EST Wed 12/9/2026, for the Phoebus-led build (msg m-0a6b619cffe092aa985e, leg 20261209T180422Z).

Source: github.com/RinDig/Interpretable-Context-Methodology (MIT, last pushed 2026-10-06), paper arXiv 2603.16021. We take the method, not the package.

## What ICM is

ICM uses the folder layout itself as the orchestrator. Each numbered folder is one pipeline stage. Each stage has a `CONTEXT.md` that acts as its contract: **Inputs** (source, file, section scope, why), **Process** (numbered steps) and **Outputs** (artifact, location, format), with optional checkpoints and audits. One agent reads files in layers and stops as soon as it has what it needs:

| ICM layer | Content | Size | Maps to in NGCC | Cache position |
|---|---|---|---|---|
| L0 `CLAUDE.md` | Who and where am I | ~800 tok | Identity and fleet rules | **Prefix, byte-identical** |
| L1 `CONTEXT.md` | Task routing | ~300 tok | Pipeline routing table | Prefix |
| L2 stage `CONTEXT.md` | Stage contract (I/P/O) | 200–500 tok | Packet `stage_contract` | Prefix, one version per stage |
| L3 references / `_config` / `shared` / `skills` | Stable rules, design system, voice | varies | SHZRDS reference shards after `rerank()` | Middle, stable across runs |
| L4 `output/` from the previous stage | This run's artifacts | varies | Live shards, MCP data, previous stage output | **Tail, last** |

ICM reports 2–8K tokens per stage, against 30–50K for a single prompt that carries everything.

## Why it fits the GM's hard requirements

1. **Cache-stable ordering.** ICM's layer order already runs from most stable to most changing (L0 to L4), so the compiler can emit layers in that order. Two rules keep the prefix cacheable: (a) never interpolate a timestamp, a nonce or a per-run id into L0–L3; (b) sort the L3 shard list by a stable, database-qualified key (`id@db`, since bare ids repeat across vault databases; see `core.CanonicalShardRef`), not by recall score. Score order changes between runs and breaks the cache. Score is used only to decide which shards are included.
2. **24-hour falsifier.** Run every L3 or L4 shard set through `nougen_shards.subconscious.rerank()` (origin/main, line 232; `is_falsified` at line 219) before assembly. ICM has nothing equivalent; this is our addition.
3. **Recall deadline fallback.** Make the L3 block content-addressed by a hash of its **rendered bytes** (or of the sorted `id@db` refs plus each shard's content hash). Bare ids are not enough: they repeat across databases, and a shard's content can change under the same id. If recall misses its deadline, reuse the last good L3 block for that stage contract version. L0–L2 never depend on recall.

## Pieces of ICM to take

- The contract shape: an Inputs table with a **Section/Scope** column. Scope by section, not by whole file; this is the main lever on token count.
- **Every output is an edit surface.** Write each stage's output to a file; the next stage reads that file, so a human edit is picked up. That matches the shard-receipt idea.
- **Configure the factory, not the product.** L3 is set once at setup through the `setup/questionnaire.md` pattern, and then stays the same for every run.
- **Checkpoints and audits** apply to creative stages only. Linear stages (extract, render) run straight through.

## Pieces of ICM to leave

- The filesystem as the only state store. Our canonical store is the shard database ("DB is the source" rule); files are a rendered view of it.
- Single-agent only. The Metamer executor can still fan out inside a stage.
- Human branching only between stages. Our verify/recover loop can branch automatically.

## Pilot note

The repo's only example workspace is `workspaces/course-deck-production/` (design-system palette and typography, a pptx skill, course-meta, producer-identity). That is almost the same shape as the **Teach decks** pilot option, so the pilot can use it as the stage-contract template and skip designing the contracts from scratch.

## Trckr metrics per stage, before and after

Record input, cache_read, cache_write and output per stage. Cache rate = cache_read / (input + cache_read). Use separate session ids for the before run and the after run, and leave `backfill-*` sessions out of the baseline. Expect cache_write to fall after the first run once L0–L3 are byte-stable; that is the cost the GM pointed at.
