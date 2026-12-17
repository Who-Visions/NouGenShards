# Mirror and Vanity loops

Two feedback loops inside the existing RSI lane, coupled through one self model.
Code: `src/nougen_shards/selfmodel/`. Tests: `tests/test_selfmodel_loops.py`.

| Loop | Asks | Measures | Corrects |
| --- | --- | --- | --- |
| Mirror | What am I actually capable of? | verified competence vs self report | errors, calibration |
| Vanity | What standard should I embody? | output against the identity | inconsistency, drift |

The improvement target is `D_t = S* - M_t`: the identity's standard minus the
Mirror's verified state, per dimension. RSI candidates are generated from the
largest gaps and must pass the Morph Gate.

## Governance (enforced in code and tests)

1. The Mirror has authority over Vanity. When the self-image error (perceived
   minus verified) is past tolerance, the only open target is calibration and
   presentation candidates are refused. An artifact that claims more competence
   than the Mirror verified is flagged as an overclaim.
2. Nothing rewrites its own criteria. The gate rejects any candidate whose change
   touches the loops, the evaluator ledgers (`calibration_ledger`,
   `rsi_evaluation_ledger`, `fitness_gate`), identity files or tests, and any
   candidate proposed under a different identity hash. Protected paths are
   discovered at run time from where these modules live.
3. No suppressed or falsified evidence. `self_model.py` is append-only (SQLite
   triggers) and hash-chained; `verify()` catches a changed, removed or forged row,
   and the gate refuses to run on a ledger that does not verify.
4. A pass needs evidence. Without a sealed evaluation the verdict is
   `needs_eval`; with one, the decision belongs to `fitness_gate.FitnessGate`.

## Identity (S*)

Resolved hierarchically at run time: `_fleet.json` < roles in `extends` < the
agent's own file. Search order: the package `identity/` folder, then
`NOUGEN_IDENTITY_DIR`, then `~/.nougen/identity`, a later folder winning file by
file. A dimension with no standard falls back to the best value the agent has
verified before. Presentation bands not written in the identity are derived from
the agent's approved reference artifacts (median plus or minus k times MAD), the
method style-lock uses for the news desk chairs.

## Verified, per the gate rule

A task counts as verified only with its artifact on the bus (sha, commit,
deploy id, budget id, PR or shard), no failing tests, and every intended goal
achieved. The agent's own confidence is a forecast; it can also feed
`CalibrationLedger` so Brier scores stay in one place.

## Cadence

| Trigger | Operation | Cost |
| --- | --- | --- |
| Every turn | `cadence.on_turn`: Trckr telemetry row | deterministic |
| Every task | `cadence.on_task`: Mirror evaluation | deterministic |
| Every artifact | `cadence.on_artifact`: Vanity evaluation | deterministic |
| Every 30 minutes | `run_cycle`: gap and candidates | deterministic |
| Daily | `run_cycle`: calibrated self-model snapshot | deterministic |
| Weekly | `run_cycle`: identity drift | deterministic |

Intervals come from the identity's `cadence` block. `run_cycle` only does what is
due, so any existing cron or self-work loop can call it. A model is called only
through the optional `reviewer`, and only when the gap report sets
`needs_model_review`.

## CLI

```
python -m nougen_shards.selfmodel task tasks.jsonl
python -m nougen_shards.selfmodel artifact takes.jsonl
python -m nougen_shards.selfmodel cycle --agent muse
python -m nougen_shards.selfmodel report --agent muse
python -m nougen_shards.selfmodel admit --agent muse --candidate ID --paths changed/file.py
python -m nougen_shards.selfmodel verify
```

The database defaults to `~/.nougen/state/self_model.db` (`NOUGEN_SELF_MODEL_DB`
overrides). Keep it with the evaluator, outside candidate sandboxes.

These are architectural definitions for this fleet, not standard research terms
and not a claim of consciousness. Related work: Self-Refine (iterative
self-feedback) and Reflexion (experiential memory without weight updates); the
reward-hacking risk in self-feedback loops is why the Mirror outranks Vanity.
