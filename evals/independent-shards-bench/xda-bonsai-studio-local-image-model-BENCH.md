# Bench: XDA Bonsai Studio — "I replaced Firefly, ChatGPT, and Midjourney with an image model that runs on my phone, and it never hits a limit"
Article: https://www.xda-developers.com/replaced-firefly-chatgpt-midjourney-with-local-image-model-on-phone/ (Nolen, Nov 30, 2026). Full article, no paywall cut-off — the whole piece was benched.
Run: 2026-12-02 ~13:52–13:53 EST. Protocol: Shards (NGS) FIRST, raw SECOND, same 5 questions, 2 rounds each. Model: claude-haiku-5-5, --effort low, --cache-prompt. Cap: $3 total.

## Ground truth
- Doc: ~/workspace/research-lab/bench/xda-bonsai-studio-local-image-model.md (full article text, verbatim; doc file 6,113 chars, 4 sections: Intro, Meet Bonsai Studio, How Bonsai Studio holds up against the flagships, Unlimited generation changes how they use it — the closing "Free and offline" passage sits inside the last section, as in the article).
- Questions + answers: xda-bonsai-studio-local-image-model-questions.md (kept OUT of the bench doc so neither arm sees the answer key)
- Isolation: fresh local NGS store per run (ngs-store/xda-bonsai-studio-local-image-model, wiped + re-ingested every question); NOUGEN_ROOT/NOUGEN_VAULT_DIR pointed at an isolated home that stayed empty — nothing via the nougen CLI path, NOTHING sharded to the live fleet store or the live NGS store.
- Order logged as shards-first in all five JSONs (--shards-first passed; NGS arm runs first, raw second).

## Results (correctness vs ground truth)

| Q | NGS R1 | NGS R2 | Raw R1 | Raw R2 |
|---|--------|--------|--------|--------|
| 1. Bonsai Studio identity (PrismML; Bonsai Image 4B, compressed FLUX.2 Klein 4B; local/offline) | ✓ | ✓ | ✓ | ✓ |
| 2. Ternary compression (weights -1/0/+1; 7.75GB → 1.21GB; 1-bit version exists) | ✓ | ✓ | ✓ | ✓ |
| 3. "OPEN LATE" test (Firefly flips reflection; ChatGPT right way up; Niji mangles all four; Bonsai 4 steps "OPDPEIN LATE", 6 steps text right, no correct reflection; 20 steps "taking too long") | ✓ | ✓ | ✓ | ✓ |
| 4. 1-bit version size (NOT stated — trap) + recommendation (iPhone 15 Pro or newer, 8GB+) | ✓ | ✓ | ✓ | ✓ |
| 5. Uses + unlimited generation (sketchbook: tattoo concept, hero image feel, mood frames; no paid tier, no sign-in, no cap, storage only limit; private on-device; over a minute per image; 6-step ceiling) | ✓ | ✓ | ✓ | ✓ |

**20/20 correct, 0 partial, 0 wrong — NGS 10/10, raw 10/10.** Dead tie. Q4 is the trap question — the model must not invent a size for the 1-bit version, which the article never states — and all four attempts passed it, naming only the ternary 1.21GB figure as the stated size and refusing the rest. Q2 carries the same temptation in the other direction (the article gives no mechanics beyond the three weight values, and no 1-bit size) and all four attempts resisted that too, stating the limit plainly. One honest wrinkle worth noting, not a scoring issue: NGS R2 on Q5 spotted a surface tension in the article itself — "storage is the only limitation" vs "the 6-Step ceiling was really their only limitation" — and flagged it rather than smoothing it over. Both lines are in the article (different senses of limitation: usage cap vs performance ceiling).

## Cost (Haiku list prices: in $1, out $5, cache read $0.10, cache write $2 / MTok)

| Arm | Q1 | Q2 | Q3 | Q4 | Q5 | Total |
|-----|----|----|----|----|----|-------|
| NGS (Claude+Shards) | $0.0043 | $0.0049 | $0.0039 | $0.0035 | $0.0074 | **$0.0240** |
| Raw Claude | $0.0067 | $0.0062 | $0.0077 | $0.0064 | $0.0072 | **$0.0343** |

**Grand total $0.0583** (cap $3 — 1.9% of cap). Ratio raw/NGS 1.43x; NGS cost 30% less. The driver is the cache write on round 1: the raw arm caches the whole 6,113-char doc every question (~2,040 tokens written), while the NGS arm caches only the recalled section(s) (577–1,154 tokens written). Q5 is the exception — NGS $0.0074 vs raw $0.0072 — because the NGS outputs ran long (582/658 tokens vs raw's 284/293). Contrast with the Medium bench (1,847-char doc), where NGS cost 1% MORE than raw: at this doc size the recalled context is small enough relative to the full doc that the NGS arm's cache savings outweigh its extra step. That is a cost win from recall, not a correctness one.

## Recall note
NGS recalled 1–2 hits per question, 0 abstentions, tokens_used 428–860/4000, arms_complete 14, 4 sections ingested every run. Recall SELECTED instead of dumping the whole doc: Q1/Q4 got exactly the "Meet Bonsai Studio" section (1,661 chars of the 6,113-char doc), Q3 got exactly the flagships section (1,652 chars), Q5 got exactly the unlimited-generation section (1,677 chars), Q2 got the Meet section plus the flagships section (3,320 chars — the second hit is harmless extra context; the answer stayed on-target). The selection was correct on all five questions — every recalled section set contains the answer, and Q4's recalled chunk is the section holding both the 1-bit mention (no size) and the iPhone 15 Pro recommendation, which is exactly what the model needed to refuse the hallucination. No recall failure anywhere in the run.

## Verdict
**Exact tie on correctness (10/10 vs 10/10), NGS cheaper on cost ($0.0240 vs $0.0343).** This run exercised recall selection on a longer doc than the Medium bench — the engine picked the right section(s) out of four on every question — and selection was flawless, including the 1-bit trap. The bench still does not discriminate between the arms on correctness at this doc size: the answer section is always the top-ranked hit, so the NGS arm answers from the same sentences the raw arm does, just fewer of them. The one thing that did discriminate this time is cost: with a 6.1k-char doc, the raw arm pays a full-doc cache write per question while the NGS arm pays for the recalled slice only. Discrimination on correctness still needs a longer doc where the answer section has to compete with distractor sections for the recall budget.
