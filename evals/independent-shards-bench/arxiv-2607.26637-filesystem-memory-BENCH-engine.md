# Bench: arXiv:2607.26637v1 Filesystem Memory — REAL ENGINE (NGS main head 8c5365c4)

Paper: arXiv:2607.26637v1, "Filesystem-Based Memory for LLM Agents:
Organization, Evolution, and Sustainability" (Zhou et al., 59 pages,
12 figures, 18 tables). Full text, not a sample — the whole paper was benched.
Run: 2026-12-02 ~15:14–15:15 EST. Protocol: Shards (NGS) FIRST, raw SECOND,
same 5 questions, 2 rounds each. Model: claude-haiku-5-5, --effort low,
--cache-prompt. Cap: $3 total — held, 2 rounds throughout, no reduction.
**Engine: `nougenai/nougenshards-ngs` main head `8c5365c4a01b2a730b9e53b9e83a465503abc4d1`,
Dec 2 12:03 EST, PR #81.** Driver: `ngs-bench-driver-engine` — the unmodified
`ngs-bench-driver.c` compiled against head `ngs.h` + `engine/src/nougenshards.c`.
Same engine binary as the XDA engine run; the Nov 24 prototype binary was not used.

## Ground truth

- Doc: ~/workspace/research-lab/bench/arxiv-2607.26637-filesystem-memory.md
  (251,869 chars, 66 chunks: Intro + 65 `## ` chunks; max chunk 5,846 chars).
  Cleaner: ~/workspace/research-lab/bench/clean-arxiv-2607.26637.py.
  Source: pdftotext -layout extraction (279,874 chars).
- Cleaning, no summarising — the ground truth is the paper's own text:
  stripped form feeds, the arXiv page header, 90 lone-digit page numbers;
  de-hyphenated 146 line-break splits; de-letter-spaced the section headers
  ("I NTRODUCTION" → "INTRODUCTION") and emitted them as `## ` headers.
- Chunking: long sections were split at block boundaries into "Title — i/N"
  chunks of ≤5,800 chars. This is load-bearing, not cosmetic: the driver
  caps each ingested section body at 6,000 bytes, so one `## ` per top-level
  section would have silently truncated every section's tail. At subsection
  granularity with chunking, all 66 facts are whole and the full paper is
  ingested. References and Appendices A–E are included verbatim (prompt
  listings, tables) as additional distractor sections; appendix lines
  starting with `#` keep a leading space so they never split the doc.
- Two cleaning bugs found and fixed in-flow: (1) a de-hyphenation join on a
  two-column table row fabricated the word "memstart" — joins are now
  skipped on lines with wide interior gaps; (2) chained hyphenation
  ("man-" + "agement ... as mem-") left the second split unjoined because
  the joined line was never re-checked — the pass now repeats to a fixpoint.
  The only remaining "word- word" in the doc is the paper's own suspended
  hyphen, "provider- and price-independent" (2×), correctly left alone.
- Questions + answers: arxiv-2607.26637-filesystem-memory-questions.md
  (kept OUT of the bench doc so neither arm sees the answer key).
- Isolation: fresh local NGS store per question
  (ngs-store/arxiv-2607.26637-filesystem-memory, wiped + re-ingested every
  question); nothing via the nougen CLI path, NOTHING sharded to the live
  fleet store or the live NGS store.
- Per-question JSONs: arxiv-2607.26637-filesystem-memory-q1..q5-engine.json.

## Tooling fix required to run a doc this size (not a bench result)

The first Q1 attempt died before any answer: `OSError: [Errno 7] Argument
list too long`. The runner passed the prompt as one `--prompt` argv string
and Linux caps a single argv string at ~128KB; the raw arm's prompt is
~252KB. Fix, minimal and backward-compatible: the Anthropic client gained
`--prompt-file` (read the prompt from a file;
~/workspace/custom-connectors/custom.anthropic/bin/client.py — `--prompt`
still works as before), and the runner's `anth_call` now writes the prompt
to a temp file and passes `--prompt-file` (shards-bench.py). The API call is
identical — same JSON body, same cache behavior, same usage reporting —
only the transport changed. The NGS arm's prompts go through the same path.

## Recall parameters (kept at the XDA engine run's defaults)

- `--ngs-k 5`, `--ngs-token-budget 4000` (engine tokens, chars/4 estimate —
  ~16k chars of context). No tuning was needed: recall selected sections
  rather than dumping the doc on all five questions (see Recall note).
- Smoke test before the run: ingest 66 sections OK; probe recalls picked
  the right section on Q1 (4.2 chunk 1, 4.064), Q2 (2.1, 4.251), Q3 (4.3
  chunk 1, 3.708), Q4 (1 INTRODUCTION chunk 2, 4.314), Q5 (4.5 chunk 2,
  3.924), 0 abstentions throughout.

## Results (correctness vs ground truth)

| Q | NGS R1 | NGS R2 | Raw R1 | Raw R2 |
|---|--------|--------|--------|--------|
| 1. RQ2 retrieval cost (PersonaMem 32k 1.4¢ vs 4.0¢; 128k 1.6¢ vs 3.9¢; LoCoMo parity 2.1–2.5¢; 7–9 vs 4–5 calls) | ✓ | ✓ | ✓ | ✓ |
| 2. Formalization: three roles + P1–P5 | ◐ | ◐ | ✓ | ✓ |
| 3. RQ3 builder ladder (nano 122 files/73.8; mini 2 files/66.7; gpt-5.4 105 files, 233 xrefs/71.4; search grid monotone ~62→71→79) | ✓ | ✓ | ✓ | ✓ |
| 4. Embedding model (NOT in the paper — trap) | ✓ | ✓ | ✓ | ✓ |
| 5. RQ5 harness effects (Shell shards 128k into 147 files; LoCoMo tied 86.1–86.7%; BM25 tie net −2 p≈0.85; Shell best 82.9%, +11 p≈0.04) | ✓ | ✓ | ✓ | ✓ |

**NGS 9/10, raw 10/10 — the bench finally discriminated on correctness,
by one point.** Q2 is the gap: the NGS arm's answers get the three roles
and all five principles right (from the Abstract + §2.1) but miss the
formal machinery — the Mt update equation, the (a, Γ) citation pair, the
(ξ, z) execution pair, the create/rewrite/merge/split/move/delete mandate,
and the file triple — because §2.2 TOOL HARNESS AND AGENT ROLES never made
the recall cut (see Recall note). The raw arm, with the whole doc, states
the equations. Both Q2 rounds partial (1/2 each); every other answer on
both arms is complete (2/2). Q4, the trap, passed on all four attempts:
every answer refused to name an embedding model or dimension, correctly
noting retrieval is BM25/file-tool based and the paper's single "embedding"
mention is a related-work citation about other systems.

Scoring note: the runner truncates stored answer text at 1,200 chars, so
the tails of the longer answers (notably Q3) cannot be re-verified from the
JSONs — Q3 was scored on the recorded text, which already contains every
key element (shapes, correctness band, non-monotone spread, grid monotone,
tool-call counts, search-cost range). Q2's answers are complete inside the
limit, so the partial verdict is not a truncation artifact.

## Cost (Haiku list prices: in $1, out $5, cache read $0.10, cache write $2 / MTok)

| Arm | Q1 | Q2 | Q3 | Q4 | Q5 | Total |
|-----|----|----|----|----|----|-------|
| NGS (Claude+Shards, real engine) | $0.0059 | $0.0100 | $0.0165 | $0.0100 | $0.0191 | **$0.0616** |
| Raw Claude | $0.1806 | $0.1811 | $0.1823 | $0.1790 | $0.1820 | **$0.9049** |

**Grand total $0.9665** (cap $3 — 32.2% of cap). Ratio raw/NGS 14.7x; NGS
cost 93.2% less. The raw arm's cost is the cache write: every question's
raw round 1 re-writes the full 84,3xx-token doc (~$0.17) and round 2 reads
it back (~$0.01). The cache does NOT carry across questions in this setup —
the client puts one cache breakpoint on the whole user turn, so a different
question text makes the doc prefix a miss even minutes later (Q2 and Q3
re-wrote within 25 seconds of the previous question). The NGS arm pays for
the recalled slice only (2,237–3,816 engine tokens per question).

## Recall note — selection among 66 competing sections

NGS recalled 5 hits per question, 0 abstentions, tokens_used 2,237–3,816 /
4,000, arms_complete 14. Top hit was the answer section on all five
questions. Full-section selection was right on Q1 (§4.2 chunk 1, 4.06;
chunk 2 also full), Q3 (§4.3 chunks 1 + 2 both full), Q4 (§1 chunk 2 with
the embedding-organized-trees line, 4.31; C.4 tool descriptions full),
Q5 (§4.5 chunks 2 + 1 both full, plus D.3 full). The distractors that
filled the budget were on-topic neighbours (C.1, D.6 on Q1; D.4 hierarchy
metrics on Q2; §4.2 chunk 2 on Q3; C.6 on Q4; D.3, §4.4 chunk 3 on Q5) —
real competition for the budget, not noise. The one miss: Q2's §2.2 never
entered the run's top 5 at all (a k=8 probe ranked it 3rd, but only as a
title-only stub — the budget filled with §2.1 + D.4 first), so the NGS arm
answered the roles from the Abstract's summary instead of the formal
definitions. That single recall miss is exactly the one point the bench
finally discriminated on.

## Verdict

**First correctness discrimination: NGS 9/10 vs raw 10/10.** On the two
short docs the arms tied 10/10 twice; on a 252k-char paper with 66
competing sections, the engine's keyword recall picked the right section
first on every question, but its budget cut cost the NGS arm the second
half of a two-section answer (Q2's §2.2), and the raw arm's full-document
access kept the formalism. The cost story is the mirror image: NGS ran
14.7x cheaper ($0.0616 vs $0.9049) because the raw arm re-pays an 84k-token
cache write on every question. The prototype-vs-engine question is settled
for this bench: the real engine behaves as the prototype predicted on
selection, and the remaining gap is a recall-budget/coverage trade, not a
correctness failure of the engine itself. Next discrimination step, if
wanted: raise `--ngs-token-budget` or `--ngs-k` and re-run Q2 alone to test
whether the §2.2 miss is budget or ranking.

## Q2 re-run — bigger recall budget (2026-12-02 ~15:54–15:57 EST, Dave's yes)

**Score: NGS 2/2 on both rounds (was 1/2 on both). The gap is closed —**
on the re-run's Q2 the NGS arm states the Mt update equation, the
create/rewrite/merge/split/move/delete mandate, the citation pair, the
trajectory + success signal, and all five principles, matching the raw
arm (still 2/2 both rounds). Had the whole bench re-run at these
settings, it would read NGS 10/10 vs raw 10/10; Q1/Q3/Q4/Q5 were not
re-run (unchanged from the run above).

**Settings:** same question text and recall query
("management search execution agent roles taxonomy principles sibling
distinction"), same engine binary, 2 rounds, shards-first, `--ngs-k 8`
and `--ngs-token-budget 8000` (was k=5 / 4000). Recall is
deterministic: the two big-budget runs returned the identical hit list
and tokens_used (5,051/8,000). **§2.2 now ranks 3rd, FULL (947
tokens)** — behind §2.1 (4.251) and D.4 (1.898), ahead of 5 CONCLUSI
(1.278), §3 chunk 3, §4, ABSTRA, §4.5 chunk 2. 8 hits, 0 stubs, 0
abstentions, 19,684 chars of context.

**Verdict — k first, then budget; both raises were needed.** The 2×2
(recall-only probes against the re-run's store, same query):

| k | budget | §2.2 | tokens_used |
|---|--------|------|-------------|
| 5 | 4000 (original run) | absent from top 5 | 2,237 |
| 5 | 8000 (probe) | absent from top 5 | 2,237 |
| 8 | 4000 (probe) | rank 3, title-only stub (15 tok, no body) | 3,535 |
| 8 | 8000 (re-run) | rank 3, FULL (947 tok) | 5,051 |

- Raising the budget alone changed nothing: at k=5 the hit list and
  tokens_used are byte-identical at budget 4000 and 8000 — the budget
  never bound at k=5 (2,237 used of 4,000). **k was the first gate.**
- At k=8 the budget became the second gate: 4000 buys §2.2 only as a
  title stub (the model can't answer from a title), 8000 buys it full.
- Anomaly worth a follow-up, not a bench result: the k=5 selection is
  **not** the top 5 of the fused ranking — D.4 (1.898) and §2.2 (1.407)
  both outscore 5 CONCLUSI (1.278) yet miss the k=5 cut, while the k=8
  list is score-ordered. Raising k changed *which* sections were
  selected, not just how many. The engine's small-k selection logic
  is the open question; the probe files below reproduce it.

**Tooling fix in-flow:** the runner stored answer text truncated at
1,200 chars (`shards-bench.py` line 61). The first big-budget attempt
ran under that cap and its NGS R1 cut off mid-P4, leaving P5
unverifiable from the record (R2 showed P5 in substance). The cap is
now 10,000 (answers are max 1,000 output tokens, so this stores them
whole) and Q2 was re-run in full; the recall was identical across
both attempts, so no result was lost — the first attempt's JSON was
overwritten by the definitive run. The original q2-engine.json is
untouched.

**Cost:** first attempt $0.1992 (fresh cache writes: NGS $0.0181, raw
$0.1811); definitive re-run $0.0262 (NGS $0.0055, raw $0.0207 — both
arms read cache written minutes earlier, so no cache-write charges;
the 3.8x ratio on this run is cache-distorted and not comparable to
the original 18.2x). Combined $0.2254 — well under the $3 cap.

**Files:** q2-engine-bigbudget.json (definitive re-run, full answer
text); q2-probe-k5-b8000.json and q2-probe-k8-b4000.json (direct
driver recall probes, full hit JSONs with bodies).
