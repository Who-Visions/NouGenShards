# Evolve loop: gated, recursive skill evolution

`nougen evolve` no longer simulates verification. `evolution.py` drafts a seed; `evolve_loop.py`
decides promotion. Every cycle reads from Shards, Dream and Destiny and writes back to all three,
so cycle k's output is cycle k+1's input. `--cycles 0` runs forever.

## The math

- Score: s(skill, task) = checks passed / checks, all checks declarative and deterministic
  (no model grading). Fleet-message checks: no em or en dashes, no UTC `Z` times, Situation /
  Ask / Done when, done-claims carry evidence or the UNVERIFIED label, every shard id / sha / PR /
  leg id survives, at least 60% of the source words survive (no gutting to pass).
- Split: task id -> HMAC(key, id) < f is SEALED (default f = 0.4). The key lives in the fitness
  epoch key file, outside the repo, so a proposer cannot compute or see the holdout.
- Gate: on SEALED, wins W and losses L (ties dropped). Promote iff
  p = sum_{k>=W} C(W+L, k) / 2^(W+L) <= alpha / B, mean gain >= 0.02, and zero broken
  contracts. Every candidate evaluated on SEALED spends one of B queries in the epoch
  (epoch = hash of the sealed id set) through `rsi_evaluation_ledger`, so the chance that any
  no-better candidate is promoted in an epoch is <= alpha by a union bound (arXiv 2609.33180).
  Defaults alpha = 0.05, B = 8, so promotion needs at least 8 clean sealed wins.
- Contracts: every task the champion passes fully must still pass (Self-Regression-Test,
  arXiv 2611.36802).
- Parent selection: GEPA Pareto illumination over SEARCH scores (arXiv 2507.19457), weighted by
  the Darwin Godel Machine novelty bonus 1/(1 + children) (arXiv 2505.22954).
- Canary + rollback: each cycle re-tests the champion against its parent on the current SEALED
  set; if the parent wins at p <= alpha the champion is rolled back (EvoUndo, arXiv 2608.28363).
  `nougen evolve rollback --skill <id>` does it by hand. Every version is kept in
  `<vault>/evolve/<id>/versions/`.

## Bidirectional wiring

| Substrate | Read | Write |
|---|---|---|
| Shards | recent shards and prior `EVOLVE_LOSS` shards become tasks | `EVOLVE_DECISION` with the numbers; `EVOLVE_LOSS` for SEARCH tasks still failing (never SEALED contents) |
| Dream | `skill:<id>` semantic invariants ground the reflective proposer | upsert `skill:<id>` semantic rule (champion, rules, sealed mean) |
| Destiny | a destiny's `verification` JSON check list joins the check set | one destiny per skill, linked to every decision shard, fulfilled at sealed mean >= 0.95, superseded by a fresh one if it regresses |

## Backends

- `--backend rules`: the skill carries a `nougen-rules` program; deterministic, no model, no network.
- `--backend ollama`: the skill is the system prompt on the local free lane (temperature 0, seed 0);
  the reflective proposer rewrites the skill from SEARCH failures. `--max-model-calls` is a hard
  per-cycle ceiling: the cycle ends as `model_call_cap`. A full cycle costs about
  2 x tasks + sealed + 1 calls.

## Local check

`scripts/evolve_local_check.sh` (set `NOUGEN_RELAY_DIR` to a NouGenRelay clone).
