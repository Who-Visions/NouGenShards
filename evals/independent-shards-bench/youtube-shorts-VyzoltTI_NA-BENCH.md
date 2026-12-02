# Bench: YouTube Short VyzoltTI_NA — "AI Just Made Itself Smarter By Changing Its Own Weights!"
Video: https://youtube.com/shorts/VyzoltTI_NA (Better Stack). Paper covered: "Language Models Can Rewrite Their Own Weights" (Qwen 3.5 D 27B self-rewriting).
Run: 2026-11-26 ~01:52–02:00 EST. Protocol: Shards (NGS) FIRST, raw SECOND, same 5 questions, 2 rounds each. Model: claude-haiku-5-5, --effort low, --cache-prompt. Cap: $3 total.

## Ground truth
- Doc: ~/workspace/research-lab/bench/youtube-shorts-VyzoltTI_NA.md (transcript 3,837 chars via tube_transcript_full, first try; 99 deduped cues; doc file 4,166 chars with source header)
- Questions + answers: youtube-shorts-VyzoltTI_NA-questions.md (kept OUT of the bench doc so neither arm sees the answer key)
- Isolation: fresh local NGS store per run (ngs-store/youtube-shorts-VyzoltTI_NA); NOTHING sharded to the live fleet store.
- Muse arms: BLOCKED, not run — no cold Muse reachable.

## Results (correctness vs ground truth)

| Q | NGS R1 | NGS R2 | Raw R1 | Raw R2 |
|---|--------|--------|--------|--------|
| 1. Model + sandbox (Qwen 3.5 D 27B; Python sandbox; gradients/optimizers/internet off) | ✓ | ✓ | ✓ | ✓ |
| 2. Accuracy (22.4%→29.6% practice; +6.6 pts on 490 unseen) | ✓ | ✓ | ✓ | ✓ |
| 3. Broken-copy repair (1,400x weight; clip extremes; 7%→70%, ~83% of healthy) | ✓ | ✓ | ✓ | ✓ |
| 4. Scale caveat (only 27B; line between 9B and 27B) | ✓ | ✓ | ✓ | ✓ |
| 5. Reproducibility limit (no code published yet) | ✓ | ✓ | ✓ | ✓ |

**20/20 correct — NGS 10/10, raw 10/10.** No wrong or partial answer anywhere.

## Cost (Haiku list prices: in $1, out $5, cache read $0.10, cache write $2 / MTok)

| Arm | Q1 | Q2 | Q3 | Q4 | Q5 | Total |
|-----|----|----|----|----|----|-------|
| NGS (Claude+Shards) | $0.0042 | $0.0036 | $0.0049 | $0.0043 | $0.0051 | **$0.0220** |
| Raw Claude | $0.0040 | $0.0036 | $0.0046 | $0.0043 | $0.0049 | **$0.0214** |

**Grand total $0.0434** (cap $3 — 1.4% of cap). Ratio NGS/raw 1.03x; NGS cost 2.8% more, purely from slightly longer outputs, not from context.

## Recall note
NGS recalled 1 hit (full doc, 4,166 chars) on every question, 0 abstentions, tokens_used ~1,051/4,000. The doc is a single chunk under the budget, so recall returned the entire document verbatim — both arms answered from identical context.

## Verdict
**Tie — Shards neither helped nor hurt on this doc.** With a 3.8k-char single-chunk document, recall has nothing to select: the whole doc fits, so the Shards arm is the raw arm with one extra local step. The bench only discriminates on longer docs where recall must choose what to carry. The paper itself is the interesting part, not the bench: self-rewriting works at 27B, the 1,400x-weight clip repair is the sharpest result, and none of it is reproducible yet (no code published).
