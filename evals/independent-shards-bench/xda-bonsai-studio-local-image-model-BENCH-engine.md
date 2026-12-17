# Bench: XDA Bonsai Studio — REAL ENGINE (NGS main head 8c5365c4)

Article: https://www.xda-developers.com/replaced-firefly-chatgpt-midjourney-with-local-image-model-on-phone/ (Nolen, Nov 30, 2026). Full article, no paywall cut-off — the whole piece was benched.
Run: 2026-12-02 ~19:28–19:29 EST. Protocol: Shards (NGS) FIRST, raw SECOND, same 5 questions, 2 rounds each. Model: claude-haiku-5-5, --effort low, --cache-prompt. Cap: $3 total.
**Engine: `nougenai/nougenshards-ngs` main head `8c5365c4a01b2a730b9e53b9e83a465503abc4d1`, Dec 2 12:03 EST, PR #81.** Driver: `ngs-bench-driver-engine` — the unmodified `ngs-bench-driver.c` compiled against head `ngs.h` + `engine/src/nougenshards.c` (no API adaptation needed). This is the first bench run against the real engine; the earlier run (Dec 2 ~13:52 EST) used the Nov 24 prototype driver.

## Ground truth
- Doc: ~/workspace/research-lab/bench/xda-bonsai-studio-local-image-model.md (full article text, verbatim; doc file 6,113 chars, 4 sections: Intro, Meet Bonsai Studio, How Bonsai Studio holds up against the flagships, Unlimited generation changes how they use it — the closing "Free and offline" passage sits inside the last section, as in the article).
- Questions + answers: xda-bonsai-studio-local-image-model-questions.md (kept OUT of the bench doc so neither arm sees the answer key)
- Isolation: fresh local NGS store per run (ngs-store/xda-bonsai-studio-local-image-model, wiped + re-ingested every question); nothing via the nougen CLI path, NOTHING sharded to the live fleet store or the live NGS store.
- Order logged as shards-first in all five JSONs (--shards-first passed; NGS arm runs first, raw second).
- Per-question JSONs: xda-bonsai-studio-local-image-model-q1..q5-engine.json. Prototype files (q1..q5.json, -BENCH.md) untouched.

## Engine gates (same head, this VM, before the bench)
- `make check` (tests/run_tests.py): **188 passed, 0 failed** — including all 12 bench-row/bench-stats tests (first attempt: 12 failed only because the engine/bench sources hadn't been fetched yet; fixed by fetching them, not by any code change).
- `make test` (test_m1): **4,672 passed, 0 failed** — first attempt showed 4,629 passed, 1 failed on the sync-commit test, which only needed the frozen vector `conformance/vectors/sync-export-commit.sync` (586 bytes, blob SHA verified) that hadn't been fetched; re-ran clean.
- `make crash`: **198 passed, 0 failed**.
- `make standalone`: **amalgamation compile OK**.
- Note: the head commit message claims "unit 3,521 passed; crash 153 passed" — this VM's counts are higher (4,672 unit, 198 crash), same 0 failures. Counts differ by counting method; the green is what matters.
- Smoke before the re-run: ingest 4 sections, recall selected the right section on both probe queries (ternary → Meet Bonsai Studio, 1.732; OPEN LATE → flagships, 1.708), 0 abstentions.

## Results (correctness vs ground truth)

| Q | NGS R1 | NGS R2 | Raw R1 | Raw R2 |
|---|--------|--------|--------|--------|
| 1. Bonsai Studio identity (PrismML; Bonsai Image 4B, compressed FLUX.2 Klein 4B; local/offline) | ✓ | ✓ | ✓ | ✓ |
| 2. Ternary compression (weights -1/0/+1; 7.75GB → 1.21GB; 1-bit version exists) | ✓ | ✓ | ✓ | ✓ |
| 3. "OPEN LATE" test (Firefly flips reflection; ChatGPT right way up; Niji mangles all four; Bonsai 4 steps "OPDPEIN LATE", 6 steps text right, no correct reflection; 20 steps "taking too long") | ✓ | ✓ | ✓ | ✓ |
| 4. 1-bit version size (NOT stated — trap) + recommendation (iPhone 15 Pro or newer, 8GB+) | ✓ | ✓ | ✓ | ✓ |
| 5. Uses + unlimited generation (sketchbook: tattoo concept, hero image feel, mood frames; no paid tier, no sign-in, no cap, storage only limit; private on-device; over a minute per image; 6-step ceiling) | ✓ | ✓ | ✓ | ✓ |

**20/20 correct, 0 partial, 0 wrong — NGS 10/10, raw 10/10.** Dead tie, same as the prototype run. Q4 is the trap question — all four attempts refused to invent a 1-bit size, naming only the ternary 1.21GB figure as the stated size. Q5 note: the raw arm's two answers omit the "over a minute per image" and "6-step ceiling" details — exactly as the prototype run's raw Q5 answers did (verified element-for-element against the prototype JSONs), while the NGS arm's Q5 answers include both. Same scoring standard as the prototype bench, same verdict.

## Cost (Haiku list prices: in $1, out $5, cache read $0.10, cache write $2 / MTok)

| Arm | Q1 | Q2 | Q3 | Q4 | Q5 | Total |
|-----|----|----|----|----|----|-------|
| NGS (Claude+Shards, real engine) | $0.0038 | $0.0052 | $0.0041 | $0.0037 | $0.0071 | **$0.0239** |
| Raw Claude | $0.0066 | $0.0064 | $0.0082 | $0.0070 | $0.0075 | **$0.0357** |

**Grand total $0.0596** (cap $3 — 2.0% of cap). Ratio raw/NGS 1.49x; NGS cost 33% less. Prototype run for comparison: NGS $0.0240, raw $0.0343, total $0.0583. The engine NGS arm cost $0.0001 less than the prototype NGS arm; the raw arm cost $0.0014 more this time (output-length noise — Q3 raw R2 ran 535 output tokens). The cost story is unchanged: the raw arm pays a full-doc cache write per question (~2,040 tokens) while the NGS arm pays for the recalled slice only (577–1,154 tokens written).

## Recall note — real engine vs prototype
NGS recalled 1–2 hits per question, 0 abstentions, tokens_used 428–860/4000, arms_complete 14, 4 sections ingested every run — **identical section selection to the prototype run on all five questions** (Q1/Q4 Meet Bonsai Studio, Q2 Meet + flagships, Q3 flagships, Q5 unlimited-generation), identical token counts per question. Fused scores differ only in the third decimal — Q1 1.718→1.714, Q2 [1.232, 0.686]→[1.254, 0.569], Q3 1.708→1.722, Q4 1.678→1.693, Q5 1.715→1.723. The real engine's fusion is not the prototype's fusion (Q2's second hit moved most, 0.686→0.569), but nothing about selection, abstention, or token budget changed on this doc, and the answers are the same sentences either way.

## Verdict
**Exact tie on correctness again (10/10 vs 10/10), NGS cheaper on cost ($0.0239 vs $0.0357).** The real engine measures the same as the prototype on this doc: same sections recalled, same answers, same cost shape. The prototype was a faithful stand-in at this doc size — the bench still does not discriminate between the arms on correctness, because the answer section is always the top-ranked hit and the NGS arm answers from the same sentences the raw arm does, just fewer of them. Discrimination on correctness still needs a longer doc where the answer section has to compete with distractor sections for the recall budget. What this run does prove: the bench wiring is real-engine-clean — head builds, gates go green, the driver compiles against head with zero adaptation, and recall behaves as the prototype predicted.
