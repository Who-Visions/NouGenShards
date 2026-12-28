# nougen chain: start cheap, climb only when needed

| Rank | Model family | Job |
|---|---|---|
| scout | Haiku | dispatches, condenses long context, drafts small work, tests builds that have no checks |
| mentor | Sonnet | reviews the scout and builds |
| master | Opus | plans builds, does hard judgement, audits and architecture; the chain ends here |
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

## Three routes

| Route | Kinds | Path |
|---|---|---|
| small | `triage`, `bulk`, `draft`, `medium` | scout drafts, mentor reviews |
| build | `build` | master plans once, mentor builds, the checks test it |
| judgement | `judgement`, `audit`, `architecture` | master alone |

With no `--kind` the scout reads the ask and the first 1,500 characters of context and picks the route. An unclear
pick, or a usage limit, goes to the master. Naming the kind saves that call.

A plan is written at the master's price, so `build` pays only when the answer is much longer than the plan. The
dispatcher keeps anything up to about 300 lines on the small route.

In a build the planner never reads a long context: above about 3,000 tokens (`NOUGEN_CHAIN_DIGEST_FROM`) the scout
condenses it first. The mentor always builds from the whole context. A build with no `--check` is tested by the scout
against the whole context and the plan, in parts when it is long, and every part has to pass. The scout can send it back, but its own text never becomes the answer. In
parts, no single reading sees everything, so a name that is in none of them can be missed; give a long build a `--check`.

This returns one answer. To have a model edit files in a repository, use `plan-exec` in NouGenClaude.

## When a job moves up

1. An answer that fails a `--check` never passes, whatever a model says about it. If it fails with words around its
   only code block and passes without them, the block is the answer. That never happens with `cites`, where the
   words are the answer.
2. The mentor gets one more try when its own answer fails a check, or when its build is sent back. Then the master
   takes over. The master gets one more try at its own failed check on the judgement route.
3. An unsure or shapeless review moves up.
4. A usage limit moves up. At the master it stops the job; it does not ask for the dragon.
5. A credits error, any other error, or a check that cannot run stops the job.

The master's word is taken when no check fails, because no rank above it can be asked. Give judgement work a
`--check` where one exists.

Before each call the cap has to cover the prompt at its dearest price plus the most the model may write, and that
limit and the dollars left are passed to `claude`. The prompt is counted at one token a byte, which is never too low,
so a long prompt can need a higher `--cap-usd` than it ends up spending. A job with too little left stops.

A call that comes back with no usable receipt, or from a model the price board does not list, counts as everything
the job had left. Its usage is still recorded, its answer is dropped and the job stops.

A `cmd` check may run code a model wrote, and what it prints goes to the next model. It runs in a sandbox
(bubblewrap on Linux, sandbox-exec on macOS) that starts with nothing and is given only the system's programs and
libraries, this Python, the checkout you start in and its own folder. It has no network, no host sockets, no
terminal, a short list of environment variables and write access only to `$TMPDIR`. The checkout is readable, so
keep secrets and sockets out of it. A tool installed anywhere else is not found. A machine with no sandbox, Windows
included, refuses `cmd` checks unless a person at a terminal passes `--unsandboxed-checks`; where a sandbox works,
that flag changes nothing.

The next rank gets the ask, the plan if there is one, the context, the latest draft, what failed and
the last reviewer's one-line note, not the transcripts below it. A scout prompt that would cross the
model's cheaper price line is split so that each part stays under it.

## The dragon

A job the master cannot settle ends as `dragon required`. The operator can then run
`nougen chain unleash <job>` at a terminal. It shows the job, the model and the most the call can cost, and
waits for `unleash the dragon on <job>`.

The words name one job and buy one call. The unlock is spent before the call, so a failed call cannot be
repeated on that job. There is no flag or file that gives the words, so a script, a hook or an unattended lane is
refused.

What the lock does: `guard()` allows only the three chain families, every call goes through
`Caller.call`, and the models the provider reports serving are checked too. What it cannot do: tell who is at the
terminal. A process that runs as the operator and fakes a terminal could type the words.

## Records

Each call goes to Trckr as one row per served model: lane `<box>-chain-<rank>`, session
`chain-<job>`. The key is `TRCKR_INGEST_KEY`, or this machine's own `TRCKR_INGEST_KEY_<machine>_CLAUDE_CODE`, from the
environment or the vault; another machine's key is never used. The path, the reason for each step and the cost go to one shard tagged `model-ladder`,
without the ask, the answer or anything a check printed. Job files are in `~/.nougen/chain/jobs`. A record that does not land is
reported on stderr.

## Bench

```
TRCKR_URL=<board> PYTHONPATH=src python evals/chain_bench/run.py --auto --out chain-bench.json
```

The visible checks and the graders run code the models wrote, so both use the sandbox described above, from an empty
folder. A machine without a sandbox, Windows included, refuses to run the bench before the first model call.

Nine jobs through the chain and through the master alone. The grades are computed by code and held
back from the router, so an answer that the chain passed and should not have shows up as a low grade.

Measured Dec 28, 2026 with `--auto`, one run of nine jobs, list price, no caching on either side:

| Route taken | Jobs | Chain | Master alone |
|---|---|---|---|
| small | 7 | $0.0792 | $0.1183 |
| judgement | 2 | $0.0243 | $0.0221 |
| all | 9 | $0.1035 | $0.1404 |

Both sides graded 0.99. This run and the ones before it were made on Windows before the bench required a sandbox, so
model-written code ran bare. Their 52 saved answers were graded again in the macOS sandbox and no grade changed.

This is one exploratory run, not proof of a general saving. The dispatcher's wording was corrected after an earlier run of the same nine jobs, in which it
sent short code to the build route and the chain cost $0.2005 against $0.1396. On 14 other asks the corrected
wording picked the expected route 13 times and the master once.

The build route has not been shown to save money here. In that earlier run three short jobs took it and it cost about
twice the master alone, because the plan cost more than the work. It is meant for answers much longer than the plan;
no job in the bench is that long.
