# Bench: Instagram reel DdXeJC-PRD — "$1.5M worth of startup credits you didn't know about"
Reel: https://www.instagram.com/reel/DdXeJC-PRD_/ (Suzie Melkonyan-Griffith, @girlbosscapital). 16 startup-credit offers scrolled on screen, music only, no spoken audio.
Run: 2026-12-01 ~14:30–14:35 EST. Protocol: Shards (NGS) FIRST, raw SECOND, same 5 questions, 2 rounds each. Model: claude-haiku-5-5, --effort low, --cache-prompt. Cap: $3 total.

## Ground truth
- Doc: ~/workspace/research-lab/bench/instagram-reel-DdXeJC-PRD.md (on-screen text + caption, verbatim; doc file 3,241 chars; no spoken audio)
- Questions + answers: instagram-reel-DdXeJC-PRD-questions.md (kept OUT of the bench doc so neither arm sees the answer key)
- Isolation: fresh local NGS store per run (ngs-store/instagram-reel-DdXeJC-PRD); NOUGEN_ROOT/NOUGEN_VAULT_DIR pointed at an isolated home that stayed empty — nothing via the nougen CLI path, NOTHING sharded to the live fleet store.
- Muse arms: BLOCKED, not run — no cold Muse reachable (same as the Nov 26 run).

## Results (correctness vs ground truth)

| Q | NGS R1 | NGS R2 | Raw R1 | Raw R2 |
|---|--------|--------|--------|--------|
| 1. Overlay claim ($1.5M) | ✓ | ✓ | ✓ | ✓ |
| 2. Sum ($1,785,000; no match, $285,000 over) | ✓ | ✓ | ✓ | ◐ |
| 3. Largest offer (Google Cloud, $350,000) | ✓ | ✓ | ✓ | ✓ |
| 4. AI-model/API offers (Anthropic $100,000; Mistral ~€30,000; Runware $30,000) | ✓ | ✓ | ◐ | ◐ |
| 5. Caption ask (comment "credits") | ✓ | ✓ | ✓ | ✓ |

**18/20 correct, 2 partial, 0 wrong — NGS 10/10, raw 8/10 correct + 2 partial.** The two partials are both raw-arm reasoning slips, not context gaps: Q2 R2 gives the right sum and the right mismatch but inverts the direction ("the reel overstates the total by $285,000" — the overlay understates the list total); Q4 R1/R2 name all three offers with the right amounts but hedge Runware out of the definitive list as "borderline" / not in the "AI models / API" category, where the ground truth counts it.

## Cost (Haiku list prices: in $1, out $5, cache read $0.10, cache write $2 / MTok)

| Arm | Q1 | Q2 | Q3 | Q4 | Q5 | Total |
|-----|----|----|----|----|----|-------|
| NGS (Claude+Shards) | $0.0063 | $0.0107 | $0.0066 | $0.0083 | $0.0032 | **$0.0351** |
| Raw Claude | $0.0048 | $0.0099 | $0.0056 | $0.0087 | $0.0032 | **$0.0322** |

**Grand total $0.0673** (cap $3 — 2.2% of cap). Ratio NGS/raw 1.09x; NGS cost 9.0% more, purely from longer outputs (Q1 NGS R1 ran 510 output tokens vs raw's 210 — the model volunteered the extra discrepancy analysis), not from context.

## Recall note
NGS recalled 1 hit (full doc, 3,107 chars) on every question, 0 abstentions, tokens_used 819/4000, arms_complete 14. The doc is a single chunk under the budget, so recall returned the entire document — both arms answered from identical context. Recalled body verified head-to-tail: title, source line, all 16 offers, caption, overlay, and the sum note are all present (3,107 recalled chars vs the 3,241-char file is ingest whitespace trimming, not missing content).

## Verdict
**Near-tie with a slight NGS edge on correctness (10/10 vs 8 correct + 2 partial), same structural conclusion as Nov 26.** With a 3.2k-char single-chunk document, recall has nothing to select: the whole doc fits, so the Shards arm is the raw arm with one extra local step. The two raw partials are sampling noise in the model's own reasoning — both arms saw identical context — not a recall failure. The bench only discriminates on longer docs where recall must choose what to carry. The reel itself is the interesting part, and both arms spotted it unprompted: the $1.5M overlay understates its own list by $285,000, and two headline amounts contradict their own descriptions (Google Cloud $350,000 header vs "up to $200,000" description; DigitalOcean $100,000 header vs "up to $5,000" description).
