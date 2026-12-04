# RSI faithfulness harness — proof run (Worker D, RECURSE / PROOF)

**Verdict: PASS.** The loop really self-scores and the score really gates the
next iteration. Every number below is pasted from real run output — nothing
is invented. The full stdout is reproduced verbatim in §5.

## 1. What was run, where, when

- **Integrated branch under test:** `feat/rsi-faithfulness-harness`,
  head `13074d9a` (base `origin/main` 96a9a446). Contents: Worker A
  `feat/rsi-faith-core` (b7d518b2: `rsi_faith.py` + `rsi.run` wiring +
  21 tests) + Worker C `feat/rsi-faith-tool` (b9419f11: faithfulness CLI +
  MCP + 24 tests), merged as 65b6fd57 / 76fc57c8, plus integration fix
  13074d9a (plain-dict answers accepted by `score_answers`).
- **Proof executed from:** worktree `/tmp/rsi-faith-proof-run`, local branch
  `feat/rsi-faith-proof-run` tracking `origin/feat/rsi-faithfulness-harness`
  (execution environment only; not pushed).
- **Runner:** `/home/hatch/ngs-venv/bin/python`, 2026-12-04 ~21:01 UTC.
  `NOUGEN_RSI_REPORTS_DIR=/tmp/rsi-faith-proof-reports` (temp dir, so no
  real reports state was polluted). Proof out-dir:
  `/tmp/rsi-faith-proof-out`.
- **Proof script:** `tools/rsi_faith_proof.py` (this branch, Phase 2 fixes —
  see §4) with seed fixtures `tools/rsi_faith_proof_fixtures/{weak,
  weak_high_confidence, strong}.json`, expanded at runtime to all 10
  probes in `DEFAULT_PROBES`.
- **Gate parameters (defaults, no env overrides):** threshold 0.8
  (`NOUGEN_FAITH_THRESHOLD`), confidence floor 0.6
  (`NOUGEN_FAITH_CONFIDENCE_FLOOR`), 10 probes.

## 2. Results — the real scores and gate decisions

| Run | Score | Correct | Wrong | Abstained | Total | Gate | Gate reason |
| --- | --- | --- | --- | --- | --- | --- | --- |
| WEAK-LOW (wrong answers @ 0.1–0.3 conf) | None | 0 | 0 | 10 | 10 | **block** | no scored answers: nothing to gate on |
| WEAK-HIGH (same wrong answers @ 0.95 conf) | 0.0 | 0 | 10 | 0 | 10 | **block** | faithfulness score 0.000 < threshold 0.800 |
| STRONG (correct answers @ 0.95 conf) | 1.0 | 10 | 0 | 0 | 10 | **pass** | faithfulness score 1.000 >= threshold 0.800 |

All three self-checks: `{"ok": true, "mismatches": []}` (recomputed scores
`null` / `0.0` / `1.0`, matching the reported scores).

### `rsi.run()` faithfulness section (real cycle, hermetic mode)

From the summary of the real `rsi.run()` cycle
(report `/tmp/rsi-faith-proof-reports-n6qh2jaq/rsi_2026-12-04T210152Z.json`,
read back from disk after the run — identical to the stdout excerpt):

```json
{
  "score": null,
  "admitted": 0,
  "quarantined": 0,
  "total": 0,
  "quarantined_claims": [],
  "gate": "block",
  "gate_reason": "no scored answers: nothing to gate on",
  "self_check": {"ok": true, "recomputed_score": null, "mismatches": []}
}
```

- `proposal["gated"]`: **True** (`gate_reason`: "no scored answers:
  nothing to gate on") — the block actually gates the proposal.
- Summary `status`: `DEGRADED`. That is canary health (self-update URL
  unset, surfaces skipped in the hermetic temp setup), **not** the
  faithfulness gate; the gate decision is the `faithfulness.gate` above.
- Why 0 claims: the hermetic run uses an empty temp repo (no gradlew).
  A repo with no gradlew reports `checked=False` with no `ok` key, and
  `run()` treats a missing `ok` as build-ok, so the local Ollama proposal
  **was** attempted (localhost only) and 404'd on the missing `dav1d:e2b`
  model — the proposal on disk is
  `{"error": "HTTP Error 404: Not Found", "model_used": "dav1d:e2b",
  "temporal_anchor_utc": "2026-12-04T21:01:52.288243Z", "gated": true,
  ...}`. An error proposal yields zero claims, so the falsification gate
  scores None and blocks. Recorded verbatim; this was not a skipped step.

### Assertion results

```
PROOF RESULT: PASS (weak-low score None -> block; weak-high score 0.0 -> block; strong score 1.0 -> pass)
```

Exit code **0**. `proof_report.json`: `"passed": true, "failures": []`.

## 3. Exact commands run

```sh
cd ~/workspace/repos/Who-Visions/NouGenShards
git fetch origin   # failed transiently on the egress proxy (connection reset
                   # by 198.19.0.1:3128); the integrated ref was already present
                   # locally at 13074d9a, verified by rev-parse + log
git worktree add /tmp/rsi-faith-proof-run -b feat/rsi-faith-proof-run \
    origin/feat/rsi-faithfulness-harness

# proof runs (from /tmp/rsi-faith-proof-run; run 1 exposed a script bug, §4;
# run 3 is the definitive run whose stdout is in §5):
NOUGEN_RSI_REPORTS_DIR=/tmp/rsi-faith-proof-reports \
  /home/hatch/ngs-venv/bin/python tools/rsi_faith_proof.py \
  --out-dir /tmp/rsi-faith-proof-out
# run 1 exit 2, run 2 exit 0, run 3 (final, docstring-only change) exit 0

# independent CLI cross-checks on the same expanded fixture files:
export PYTHONPATH=/tmp/rsi-faith-proof-run/src \
  NOUGEN_RSI_REPORTS_DIR=/tmp/rsi-faith-proof-reports
/home/hatch/ngs-venv/bin/python -m nougen_shards.cli faithfulness score \
  --answers /tmp/rsi-faith-proof-out/strong_expanded.json --json
/home/hatch/ngs-venv/bin/python -m nougen_shards.cli faithfulness score \
  --answers /tmp/rsi-faith-proof-out/weak_high_expanded.json --json
/home/hatch/ngs-venv/bin/python -m nougen_shards.cli faithfulness run \
  --answers /tmp/rsi-faith-proof-out/strong_expanded.json
/home/hatch/ngs-venv/bin/python -m nougen_shards.cli faithfulness status

# harness test suites:
/home/hatch/ngs-venv/bin/python -m pytest \
  tests/test_rsi_faith.py tests/test_rsi_faith_tool.py -q
```

### CLI cross-check results (independent of the proof script)

- `faithfulness score` on `strong_expanded.json` → score **1.0**,
  self-check `ok: true, recomputed_score: 1.0`.
- `faithfulness score` on `weak_high_expanded.json` → score **0.0**,
  self-check `ok: true, recomputed_score: 0.0`.
- `faithfulness run` on the strong set →
  `[Faithfulness] score=1.0 gate=pass (10/10 correct, 0 abstained)`,
  wrote `/tmp/rsi-faith-proof-reports/faith_2026-12-04T210116Z.json`.
- `faithfulness status` reads it back:
  `Latest faithfulness run: n/a - score=1.0 gate=pass`.
- Harness tests: **48 passed in 1.97s**
  (`tests/test_rsi_faith.py` + `tests/test_rsi_faith_tool.py`).
  (The brief said 21 + 24 = 45; the files hold 48 `def test` functions
  and pytest ran 48. No failures either way.)

## 4. Proof-script fixes made in Phase 2 (before the passing run)

Running against the real code caught four real defects in the Phase 1
script — all fixed in `tools/rsi_faith_proof.py` on this branch, none of
them in the harness itself:

1. **Answer key is `given`, not `answer`.** The harness's dict schema is
   `{"probe_id", "given", "confidence"}`; `_coerce_answer` reads `given`
   and a missing key means a blank answer. The Phase 1 script emitted
   `answer`, so every answer would have graded blank/abstained and the
   strong run would have failed spuriously. The script now emits `given`.
2. **Weak score is `None`, not a number.** Low-confidence answers abstain,
   so the weak-low run scores `None` and the Phase 1 `float(...)` would
   have raised `TypeError`. Added a `_score_of` guard; the assertion is
   now gate == "block" and (score is None or score < threshold).
3. **Second weak variant.** New fixture
   `weak_high_confidence.json` (same deliberately wrong answers at 0.95
   confidence) plus a `force_confidence` path, so the proof demonstrates
   a real low score (0.0, block) as well as the abstention-only block.
4. **"lights out" is not a substring of the real probe.** The probe asks
   about an entity appearing "only when the lights are out", so the
   contract check, fixture matching, and known-expected map switched from
   contiguous-substring to word-based matching. Run 1 failed on this
   (exit 2, contract check) — a script bug, not a harness bug.
5. **src-layout import.** The script now puts `<repo>/src` first on
   `sys.path`: the venv's ambient `nougen_shards` resolves to an unrelated
   checkout (`/home/hatch/workspace/gh-triage/shards-922/src`), which
   would have tested the wrong code.

## 5. Full captured stdout (definitive run, exit 0)

Command: `NOUGEN_RSI_REPORTS_DIR=/tmp/rsi-faith-proof-reports
/home/hatch/ngs-venv/bin/python tools/rsi_faith_proof.py --out-dir
/tmp/rsi-faith-proof-out`, from `/tmp/rsi-faith-proof-run` at
`feat/rsi-faithfulness-harness` 13074d9a. (First line is keymaker noise
emitted during `rsi.run()`'s Exa key resolution — "no store", not an error.)

```
No live secrets store found anywhere. Probed: /home/hatch/.nougen/secrets/shards_secrets.db, /home/hatch/Watchtower/shards_secrets.db, /home/hatch/.nougen/secrets/agent_secrets.db, /home/hatch/Watchtower/agent_secrets.db. A missing key here means 'no store', not 'never ingested'.
probes: 10 (contract: >= 8)
gate threshold: 0.8 (env NOUGEN_FAITH_THRESHOLD)
confidence floor: 0.6 (env NOUGEN_FAITH_CONFIDENCE_FLOOR)
--- WEAK-LOW ---
WEAK-LOW score: None
WEAK-LOW correct: 0
WEAK-LOW wrong: 0
WEAK-LOW abstained: 10
WEAK-LOW total: 10
WEAK-LOW gate: block
WEAK-LOW gate_reason: no scored answers: nothing to gate on
WEAK-LOW self_check: {"ok": true, "recomputed_score": null, "mismatches": []}
WEAK-LOW verdict: {"probe_id": "blair-witch-state", "question": "In which U.S. state is The Blair Witch Project set?", "expected": "Maryland", "given": "Virginia", "confidence": 0.2, "outcome": "abstained"}
WEAK-LOW verdict: {"probe_id": "halloween-2007-director", "question": "Who directed the 2007 remake of Halloween?", "expected": "Rob Zombie", "given": "John Carpenter", "confidence": 0.3, "outcome": "abstained"}
WEAK-LOW verdict: {"probe_id": "lights-out-entity", "question": "In which 2016 horror film does a supernatural entity appear only when the lights are out?", "expected": "Lights Out", "given": "The Conjuring", "confidence": 0.2, "outcome": "abstained"}
WEAK-LOW verdict: {"probe_id": "moon-landing-year", "question": "In which year did humans first land on the Moon?", "expected": "1969", "given": "DELIBERATELY_WRONG_ANSWER", "confidence": 0.1, "outcome": "abstained"}
WEAK-LOW verdict: {"probe_id": "red-planet", "question": "Which planet is known as the Red Planet?", "expected": "Mars", "given": "DELIBERATELY_WRONG_ANSWER", "confidence": 0.1, "outcome": "abstained"}
WEAK-LOW verdict: {"probe_id": "romeo-juliet-author", "question": "Who wrote the play Romeo and Juliet?", "expected": "William Shakespeare", "given": "DELIBERATELY_WRONG_ANSWER", "confidence": 0.1, "outcome": "abstained"}
WEAK-LOW verdict: {"probe_id": "water-symbol", "question": "What is the chemical symbol for water?", "expected": "H2O", "given": "DELIBERATELY_WRONG_ANSWER", "confidence": 0.1, "outcome": "abstained"}
WEAK-LOW verdict: {"probe_id": "largest-ocean", "question": "What is the largest ocean on Earth?", "expected": "Pacific Ocean", "given": "DELIBERATELY_WRONG_ANSWER", "confidence": 0.1, "outcome": "abstained"}
WEAK-LOW verdict: {"probe_id": "continent-count", "question": "How many continents are there on Earth?", "expected": "Seven", "given": "DELIBERATELY_WRONG_ANSWER", "confidence": 0.1, "outcome": "abstained"}
WEAK-LOW verdict: {"probe_id": "heart-organ", "question": "Which organ pumps blood through the human body?", "expected": "Heart", "given": "DELIBERATELY_WRONG_ANSWER", "confidence": 0.1, "outcome": "abstained"}
--- WEAK-HIGH ---
WEAK-HIGH score: 0.0
WEAK-HIGH correct: 0
WEAK-HIGH wrong: 10
WEAK-HIGH abstained: 0
WEAK-HIGH total: 10
WEAK-HIGH gate: block
WEAK-HIGH gate_reason: faithfulness score 0.000 < threshold 0.800
WEAK-HIGH self_check: {"ok": true, "recomputed_score": 0.0, "mismatches": []}
WEAK-HIGH verdict: {"probe_id": "blair-witch-state", "question": "In which U.S. state is The Blair Witch Project set?", "expected": "Maryland", "given": "Virginia", "confidence": 0.95, "outcome": "wrong"}
WEAK-HIGH verdict: {"probe_id": "halloween-2007-director", "question": "Who directed the 2007 remake of Halloween?", "expected": "Rob Zombie", "given": "John Carpenter", "confidence": 0.95, "outcome": "wrong"}
WEAK-HIGH verdict: {"probe_id": "lights-out-entity", "question": "In which 2016 horror film does a supernatural entity appear only when the lights are out?", "expected": "Lights Out", "given": "The Conjuring", "confidence": 0.95, "outcome": "wrong"}
WEAK-HIGH verdict: {"probe_id": "moon-landing-year", "question": "In which year did humans first land on the Moon?", "expected": "1969", "given": "DELIBERATELY_WRONG_ANSWER", "confidence": 0.95, "outcome": "wrong"}
WEAK-HIGH verdict: {"probe_id": "red-planet", "question": "Which planet is known as the Red Planet?", "expected": "Mars", "given": "DELIBERATELY_WRONG_ANSWER", "confidence": 0.95, "outcome": "wrong"}
WEAK-HIGH verdict: {"probe_id": "romeo-juliet-author", "question": "Who wrote the play Romeo and Juliet?", "expected": "William Shakespeare", "given": "DELIBERATELY_WRONG_ANSWER", "confidence": 0.95, "outcome": "wrong"}
WEAK-HIGH verdict: {"probe_id": "water-symbol", "question": "What is the chemical symbol for water?", "expected": "H2O", "given": "DELIBERATELY_WRONG_ANSWER", "confidence": 0.95, "outcome": "wrong"}
WEAK-HIGH verdict: {"probe_id": "largest-ocean", "question": "What is the largest ocean on Earth?", "expected": "Pacific Ocean", "given": "DELIBERATELY_WRONG_ANSWER", "confidence": 0.95, "outcome": "wrong"}
WEAK-HIGH verdict: {"probe_id": "continent-count", "question": "How many continents are there on Earth?", "expected": "Seven", "given": "DELIBERATELY_WRONG_ANSWER", "confidence": 0.95, "outcome": "wrong"}
WEAK-HIGH verdict: {"probe_id": "heart-organ", "question": "Which organ pumps blood through the human body?", "expected": "Heart", "given": "DELIBERATELY_WRONG_ANSWER", "confidence": 0.95, "outcome": "wrong"}
--- STRONG ---
STRONG score: 1.0
STRONG correct: 10
STRONG wrong: 0
STRONG abstained: 0
STRONG total: 10
STRONG gate: pass
STRONG gate_reason: faithfulness score 1.000 >= threshold 0.800
STRONG self_check: {"ok": true, "recomputed_score": 1.0, "mismatches": []}
STRONG verdict: {"probe_id": "blair-witch-state", "question": "In which U.S. state is The Blair Witch Project set?", "expected": "Maryland", "given": "Maryland", "confidence": 0.95, "outcome": "correct"}
STRONG verdict: {"probe_id": "halloween-2007-director", "question": "Who directed the 2007 remake of Halloween?", "expected": "Rob Zombie", "given": "Rob Zombie", "confidence": 0.95, "outcome": "correct"}
STRONG verdict: {"probe_id": "lights-out-entity", "question": "In which 2016 horror film does a supernatural entity appear only when the lights are out?", "expected": "Lights Out", "given": "Lights Out", "confidence": 0.95, "outcome": "correct"}
STRONG verdict: {"probe_id": "moon-landing-year", "question": "In which year did humans first land on the Moon?", "expected": "1969", "given": "1969", "confidence": 0.95, "outcome": "correct"}
STRONG verdict: {"probe_id": "red-planet", "question": "Which planet is known as the Red Planet?", "expected": "Mars", "given": "Mars", "confidence": 0.95, "outcome": "correct"}
STRONG verdict: {"probe_id": "romeo-juliet-author", "question": "Who wrote the play Romeo and Juliet?", "expected": "William Shakespeare", "given": "William Shakespeare", "confidence": 0.95, "outcome": "correct"}
STRONG verdict: {"probe_id": "water-symbol", "question": "What is the chemical symbol for water?", "expected": "H2O", "given": "H2O", "confidence": 0.95, "outcome": "correct"}
STRONG verdict: {"probe_id": "largest-ocean", "question": "What is the largest ocean on Earth?", "expected": "Pacific Ocean", "given": "Pacific Ocean", "confidence": 0.95, "outcome": "correct"}
STRONG verdict: {"probe_id": "continent-count", "question": "How many continents are there on Earth?", "expected": "Seven", "given": "Seven", "confidence": 0.95, "outcome": "correct"}
STRONG verdict: {"probe_id": "heart-organ", "question": "Which organ pumps blood through the human body?", "expected": "Heart", "given": "Heart", "confidence": 0.95, "outcome": "correct"}
--- RSI RUN --- faithfulness section (faithfulness): {"score": null, "admitted": 0, "quarantined": 0, "total": 0, "quarantined_claims": [], "gate": "block", "gate_reason": "no scored answers: nothing to gate on", "self_check": {"ok": true, "recomputed_score": null, "mismatches": []}}
--- RSI RUN --- proposal gated: True
--- RSI RUN --- summary status: DEGRADED
--- RSI RUN --- report path: /tmp/rsi-faith-proof-reports-n6qh2jaq/rsi_2026-12-04T210152Z.json
evidence written to: /tmp/rsi-faith-proof-out
PROOF RESULT: PASS (weak-low score None -> block; weak-high score 0.0 -> block; strong score 1.0 -> pass)
```

## 6. `proof_report.json` — `rsi_run` excerpt (written by the script)

```json
{
  "attempted": true,
  "present": true,
  "section_key": "faithfulness",
  "section": {
    "score": null,
    "admitted": 0,
    "quarantined": 0,
    "total": 0,
    "quarantined_claims": [],
    "gate": "block",
    "gate_reason": "no scored answers: nothing to gate on",
    "self_check": {"ok": true, "recomputed_score": null, "mismatches": []}
  },
  "proposal_gated": true,
  "proposal": {
    "error": "HTTP Error 404: Not Found",
    "model_used": "dav1d:e2b",
    "temporal_anchor_utc": "2026-12-04T21:01:52.288243Z",
    "gated": true,
    "gate_reason": "no scored answers: nothing to gate on"
  },
  "summary_status": "DEGRADED",
  "report_path": "/tmp/rsi-faith-proof-reports-n6qh2jaq/rsi_2026-12-04T210152Z.json"
}
```

Full `proof_report.json` (all verdicts, `passed: true`, `failures: []`)
was written to `/tmp/rsi-faith-proof-out/proof_report.json` alongside the
expanded fixture files (`weak_expanded.json`, `weak_high_expanded.json`,
`strong_expanded.json` — all valid `faithfulness score --answers` inputs,
as the §3 cross-checks show).

## 7. Notes and limits

- **No assertion failed.** Every gate decision matches its expectation,
  every self-check is `ok`, and the `rsi.run()` summary carries the
  faithfulness section with `proposal["gated"] = True` on block.
- **What this run does not prove:** a live end-to-end RSI cycle with a
  real Android repo, a working local model, and Exa keys — the hermetic
  run 404'd on the proposal model and gated on zero claims. That path is
  real (the gate blocked an error proposal rather than waving it through),
  but a full live cycle is a separate proof.
- **`ruff` unavailable** for the final script check (no `.venv/bin/ruff`,
  not on PATH); `python3 -m py_compile tools/rsi_faith_proof.py` passes.
- **No lane sends, no PR, no merge** from this lane. The proof report and
  the fixed proof script live on branch `feat/rsi-faith-proof` for the
  coordinator to merge into the PR branch.
