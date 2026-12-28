# nougen chain: start cheap, climb only when needed

| Rank | Model family | Job |
|---|---|---|
| scout | Haiku | goes first on everything: triage, bulk work, first drafts |
| mentor | Sonnet | reviews the scout, corrects it, carries medium work |
| master | Opus | hard judgement, audits, architecture; the chain ends here |
| dragon | Fable | locked; not a step of the chain |

The newest model of each family and its price come from the Trckr board when the command runs. Its address is
`TRCKR_URL`, or `trckr_url` in `~/.nougen/endpoints.json`.

```
nougen chain ranks
nougen chain run "List the runtime dependencies as JSON" --context pyproject.toml --kind bulk --check json
nougen chain run - --kind audit --context src/lease.py --check cites:. < ask.md
nougen chain run "Write slugify(s)" --kind medium --check "cmd:python test_slug.py {draft}"
```

The answer goes to stdout and the receipt to stderr. Exit 0 is accepted, 3 is dragon required, 1 is
stopped, 2 is a setup error or a locked request.

## When a job moves up

1. The scout drafts. The mentor always reviews.
2. A draft that fails a `--check` never passes, whatever a model says about it.
3. An unsure or shapeless review moves up one rank.
4. A usage limit moves up one rank. At the master it stops the job; it does not ask for the dragon.
5. `judgement`, `audit` and `architecture` jobs always end with the master.
6. A credits error, any other error, or a check that cannot run stops the job.

Each rank is called once. The next rank gets the ask, the context, the latest draft, what failed and
the last reviewer's one-line note, not the transcripts below it. A scout prompt that would cross the
model's cheaper price line is split so that each part stays under it.

## The dragon

A job the master cannot settle ends as `dragon required` and prints the words that unlock it:

```
nougen chain unleash <job> --word "unleash the dragon on <job>" --ref <where the operator said it>
```

The words name one job and buy one call. The unlock is spent before the call, so a failed call needs
new words. The words and the reference are kept with the job.

What the lock does: `guard()` allows only the three chain families, every call goes through
`Caller.call`, and the models the provider reports serving are checked too. What it cannot do: code
cannot tell who typed the words. A lane must quote the operator, never write them itself.

## Records

Each call goes to Trckr as one row per served model: lane `<box>-chain-<rank>`, session
`chain-<job>`. The path, the reason for each step and the cost go to one shard tagged `model-ladder`,
without the ask or the answer. Job files are in `~/.nougen/chain/jobs`. A record that does not land is
reported on stderr.

## Bench

```
PYTHONPATH=src python evals/chain_bench/run.py --out chain-bench.json
```

Eight jobs through the chain and through the master alone. The grades are computed by code and held
back from the router, so an answer that the chain passed and should not have shows up as a low grade.
