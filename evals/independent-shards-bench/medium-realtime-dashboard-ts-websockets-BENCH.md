# Bench: Medium realtime dashboard — "Building a Real-Time Dashboard with TypeScript and WebSockets: A Step-by-Step Guide"
Article: https://medium.com/@FAANG/building-a-real-time-dashboard-with-typescript-and-websockets-a-step-by-step-guide-5ccbf3853abf (Trek, Dec 27, 2024). Visible text only — member-only past "timestamp: number…".
Run: 2026-12-02 ~03:15–03:20 EST. Protocol: Shards (NGS) FIRST, raw SECOND, same 5 questions, 2 rounds each. Model: claude-haiku-5-5, --effort low, --cache-prompt. Cap: $3 total.

## Ground truth
- Doc: ~/workspace/research-lab/bench/medium-realtime-dashboard-ts-websockets.md (everything visible signed-out, verbatim; doc file 1,847 chars, 4 sections). The article truncates mid-code-block in "Creating Our Core Types" at "timestamp: number…" and the rest sits behind "Create an account to read the full story." Only the visible third of the article was benched — anything past the paywall is not in the doc and not in the answer key.
- Questions + answers: medium-realtime-dashboard-ts-websockets-questions.md (kept OUT of the bench doc so neither arm sees the answer key)
- Isolation: fresh local NGS store per run (ngs-store/medium-realtime-dashboard-ts-websockets); NOUGEN_ROOT/NOUGEN_VAULT_DIR pointed at an isolated home that stayed empty — nothing via the nougen CLI path, NOTHING sharded to the live fleet store or the live NGS store.
- Order logged as shards-first in all five JSONs (the Dec 1 reel run's JSONs said "raw-first" despite running NGS first — a logging quirk; this run passes --shards-first so the log matches the protocol).

## Results (correctness vs ground truth)

| Q | NGS R1 | NGS R2 | Raw R1 | Raw R2 |
|---|--------|--------|--------|--------|
| 1. Five features (WebSocket connect; line/bar/gauge charts; typed updates; error handling + reconnect; multiple streams) | ✓ | ✓ | ✓ | ✓ |
| 2. Setup commands (mkdir/cd/npm init -y/install typescript @types/node --save-dev/install ws @types/ws chart.js/npx tsc --init) | ✓ | ✓ | ✓ | ✓ |
| 3. Three technologies (TypeScript, WebSockets, chart visualization) | ✓ | ✓ | ✓ | ✓ |
| 4. MetricData fields in visible text (only `timestamp: number`, cut off) | ✓ | ✓ | ✓ | ✓ |
| 5. Dev vs regular deps (dev: typescript, @types/node; regular: ws, @types/ws, chart.js) | ✓ | ✓ | ✓ | ✓ |

**20/20 correct, 0 partial, 0 wrong — NGS 10/10, raw 10/10.** Dead tie. Q4 is the trap question — the model must not invent interface fields past the paywall — and all four attempts passed it, naming only `timestamp: number` and refusing to guess the rest. Q3 and Q5 both carry the same temptation in the other direction (the article's tags include React; `@types/ws` looks like a dev dependency) and all four attempts resisted both.

## Cost (Haiku list prices: in $1, out $5, cache read $0.10, cache write $2 / MTok)

| Arm | Q1 | Q2 | Q3 | Q4 | Q5 | Total |
|-----|----|----|----|----|----|-------|
| NGS (Claude+Shards) | $0.0029 | $0.0031 | $0.0033 | $0.0015 | $0.0039 | **$0.0146** |
| Raw Claude | $0.0026 | $0.0040 | $0.0024 | $0.0025 | $0.0030 | **$0.0145** |

**Grand total $0.0291** (cap $3 — 1.0% of cap). Ratio NGS/raw 1.01x; NGS cost 1.3% more — noise, not a pattern (the per-question ratio swings 0.72x–1.65x with the round's output length and cache behaviour). Cache note: the NGS arm's prompt cached on Q3/Q5 (longer recalled context, 519–539 tokens written then read) but not on Q1/Q2/Q4 (short context, 146–178 input tokens, no cache write) — prompt caching only engaged above a length threshold.

## Recall note
NGS recalled 1–2 hits per question, 0 abstentions, tokens_used 74–365/4000, arms_complete 14, 4 sections ingested every run. Unlike the reel bench, recall here SELECTED instead of dumping the whole doc: Q1/Q2/Q4 got exactly the one section holding the answer (386 / 238 / 246 chars of the 1,847-char doc), Q3/Q5 got the answer section plus the Intro (1,364 / 1,216 chars). The selection was correct on all five questions — every recalled section set contains the answer, and Q4's recalled chunk is the truncated "Creating Our Core Types" section ending at "timestamp: number…", which is exactly what the model needed to refuse the hallucination. No recall failure anywhere in the run.

## Verdict
**Exact tie on correctness (10/10 vs 10/10) and on cost ($0.0146 vs $0.0145).** This run actually exercised recall selection — the engine picked the right section(s) out of four on every question — and selection was flawless, including the paywall trap. The bench still does not discriminate between the arms at this doc size: the answer section is always the top-ranked hit, so the NGS arm answers from the same sentences the raw arm does, just fewer of them. Discrimination needs a longer doc where the answer section has to compete with distractor sections for the recall budget.
