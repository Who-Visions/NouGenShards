# Changelog

All notable changes to NouGenShards will be documented in this file.

## [Unreleased]
### Changed
- **Recall counts only real usefulness marks** (`history.mark_scores`, `living_rank.usefulness`): the stored `utility_score` mixed "worked" marks with bulk-import defaults and nightly decay, and on a live vault it only ever moved the wanted shard down. Ranking now reads the marks from history, ignores a mark made before the shard now at that id existed, and still keeps forgotten and retracted shards down. No stored score is rewritten. `NOUGEN_LIVING_RANK` without `utility` restores the old reading.

### Fixed
- **Three ways a labelled credential survived redaction** (`brain_scan/redaction.py` and its TypeScript half): a credential named by a quoted key (`{"password": "..."}`, a Python dict, or JSON stored inside a JSON string) was saved whole; a value with a symbol in it (`PASSWORD=abc!def`) kept everything after the symbol, or all of it when the first piece was short; a GitLab token longer than 20 characters kept its tail. The value now goes and the name stays, and JSON still parses. Text already saved is not rewritten. Found with property tests.
- **A forgotten correction no longer outranks the shard it corrected** (`living_rank`): `forget` keeps the title, and a "Correction to <id>@db<N>" title still counted as a live replacement.
- **Mesh health checks skip `http_proxy` on this box** (`mesh._service_state`): a proxy's error page read as "already up", so `nougen mesh up` never started the service.
- **The Trckr key stays on the Trckr address** (`chain._http_json`): a redirect to another scheme, host or port no longer carries it.
- **A box's own node task owns its node** (`src/nougen_shards/node_task.py`): on Windows, when a `NouGen NGS Node (<node name>)` task exists, recall repair (`node_down` / `node_slow`) runs it instead of the installer's `NouGen NGS Node`, and the grid watcher (`tools/start_grid.py`) runs it instead of starting its own tree. The watcher still supervises the tunnel. A box whose named task runs `ngs_node_boot.cmd` is unchanged. `NOUGEN_NODE_TASK` still wins.

### Added
- **`nougen review-context`** (`src/nougen_shards/review_context.py`): prints the whole changed functions and the code that calls them for a diff, inside a character budget, so a reviewer does not start from the diff alone. Files that may hold secrets are named, not read, and anything cut is listed. Idea from arXiv 2612.45092.
- **Lasting approval record** (`src/nougen_shards/approval_ledger.py`, used by `browser_toolset.ToolsetRunner`): set `NOUGEN_APPROVAL_LEDGER` to a file and each approval is a row that runs one exact call once, in the browser session that asked, and can say afterwards, even after a restart, whether the action ran. A new session has to ask again. Off unless set. Idea from arXiv 2612.44732.
- **`nougen source pin|show`** (`src/nougen_shards/source_spans.py`): ties a shard to an exact passage of a file, page text or shard, and reports it as exact, moved, lost or missing when opened. Only fingerprints are stored, in `source_spans.db` beside the grid. Idea from arXiv 2612.44278.
- **`nougen delegate plan|record`** (`src/nougen_shards/delegation_gate.py`): says whether splitting work across helpers saves enough time for its extra tokens, and corrects itself from recorded runs. Advisory only. Idea from arXiv 2612.41716.
- **Living cheat sheet ranking** (`src/nougen_shards/living_rank.py`, wired into `core.retrieve` and `federation.py`): recall puts what is true now first and keeps what was true. A shard tagged `supersedes:<id>@db<N>@<node>` takes the old shard's place in the answer once the link checks out: the new one is newer by event time, still valid, about the same subject, and of at least equal authority. A link with no node name, or a correction named in the title (`Correction to shard <id>@db<N>`), can only rank above the old shard, and must first look more like it than the rows stored next to it do, because every node numbers its own rows. A claim against a higher authority stays a `supersede_conflict`. Nothing is deleted or rewritten, and history, as-of, exact-title and exact-id questions still return the old shard. Fade now depends on the kind of fact (point-in-time readings fastest, then plain facts at the same 30 days as before, rulings, locks slowest), helpfulness is read inside 0.5 to 1.5, a ruling is never scored below typical density, and relevance counts how much of the question's distinctive wording a shard holds. The federated merge no longer reorders the grid's own ranking. Measured with `tools/living_recall_eval.py` on `evals/living_recall_v1.jsonl` (58 questions, keyword lanes): right shard first 22 to 45 through `retrieve`, 17 to 43 of 56 through the served path. `tools/living_recall_vault_check.py` compares both orders on a real vault, read-only (`--live`) or on a copy, and says HOLD if anything people can find today is lost. New partial index `shards_replacing`, built by the node's warm-up on existing databases. Write-time consolidation (still opt-in) stamps its links with this node's name. Switches: `NOUGEN_LIVING_RANK=0` restores the old order or takes a comma list of parts; `NOUGEN_RECALL_HALF_LIFE_DAYS`, `NOUGEN_RECALL_HALF_LIFE_RATIO`, `NOUGEN_RECALL_FADE_FLOOR`.
- **`nougen chain` routes** (`src/nougen_shards/chain.py`): the scout now dispatches each job down one of three routes. Small work is drafted by the scout and reviewed by the mentor; a build is planned once by the master and built by the mentor; judgement goes straight to the master. The mentor gets one try at its own failed check before the master is called, and one-turn calls no longer pay to write a cache. Measured on nine jobs: same grade as the master alone, 26% cheaper.
- **`nougen chain`** (`src/nougen_shards/chain.py`, `docs/chain.md`): a router that starts every job on the cheapest Claude rank (scout), has the next one review it (mentor), and keeps the third (master) for hard judgement or for work that failed a check. Checks that code runs decide before any model's verdict. The fourth rank (dragon) is locked in code: the chain ends in `dragon required`, and one call on one job needs the operator's words. Models and prices are read from the Trckr board. `evals/chain_bench` compares the chain with the master alone.
- **Jensen Huang agent** (`src/nougen_shards/jensen_huang.py`, `tests/test_jensen_huang.py`): fans tasks out to up to 50 parallel NVIDIA NIM lanes via `NvidiaNimClient` (one client per lane, model fallthrough reused from `VERIFIED_CHAT_MODELS`). Per-task results carry id, model, content, status, error, and latency; one failing lane never kills the batch, and a missing key records clean per-task errors instead of raising. CLI: `python -m nougen_shards.jensen_huang --tasks <jsonl> --lanes 50 --out <json>` plus a `--probe` mode that reports which models answer (keyless boxes report the missing key and exit 0). The key resolves from the Keymaker at runtime and is never logged, printed, or persisted. Live NIM verification needs a machine where the key resolves (Phoebus probed it green 2026-11-16); this box has no local secrets store, so only the key-missing path was exercised here.
- **RSI faithfulness harness** (`src/nougen_shards/rsi_faith.py`, wired into `src/nougen_shards/rsi.py`): sealed-holdout falsification gate, scored probe eval, gated evolution, confidence floor + abstention, and a self-check that recomputes the score from the raw verdicts. `score_answers` grades `Answer`s against `DEFAULT_PROBES` (10 probes, including the three horror probes: Blair Witch Project -> Maryland, 2007 Halloween remake -> Rob Zombie, lights-out entity -> Lights Out); low-confidence answers abstain and leave the score denominator; score is None when nothing was scored. `evaluate_claims` admits only claims whose source is in the sealed holdout and quarantines the rest. `gate_for` resolves `NOUGEN_FAITH_THRESHOLD` (default 0.8) and `NOUGEN_FAITH_CONFIDENCE_FLOOR` (default 0.6) from env with a logged fallback; a failed self-check always blocks. `run()` self-probes each proposal's title/description claims and records `summary["faithfulness"]` (score, admitted/quarantined, `quarantined_claims`, self-check, gate); a blocking gate sets `proposal["gated"] = True`, and a harness failure is recorded as `{"error": ...}` without failing the run. Stdlib only, no network, no model calls.
- **NouGen context call on every prompt** (`src/nougen_shards/context_call.py`, GM order 2026-11-22): the UserPromptSubmit hook now runs shards recall, new relay legs and new NouGenMsg inbox pings under one hard wall (`NOUGEN_CONTEXT_CALL_BUDGET_MS`, default 2500 ms). A timeout is a blocker, not a skip: `diagnose` names it (node_down, node_slow, node/gateway token missing or rejected, gateway down/slow, no warm lane) and `repair` restarts a refused node at once and a slow one after `NOUGEN_CONTEXT_CALL_SLOW_STRIKES` misses (default 3) through the box's own supervisor (launchd, scheduled task, or `NOUGEN_NODE_REPAIR_CMD`), detached, behind a cooldown; the next prompt verifies the restart. Blockers a hook cannot fix reach the agent with the fix. Receipts land in `~/.nougen/context_call/receipts.jsonl`. Identity (lane, node) resolves at run time. `recall_hook` gains a `gateway` lane (`endpoints.fleet_gateway_url()`, `X-NGS-Token`, non-default UA) so a box with no local node still recalls the fleet, and an empty in-process answer no longer ends the wait for a warm remote lane. The prompt hook now installs on the fast path (`agent_hooks` entry, no CLI import). Kill switch: `NOUGEN_CONTEXT_CALL=0`.
- **NouGenTube Chrome extension** (`extensions/nougentube-chrome`, 0.16.1): YouTube side panel with transcript, summary, chat, highlights and a Morph tab. Morph cross-references the NouGenShards vault and the live web (Google via SerpAPI, Exa, Tavily, Context.dev, keyless DuckDuckGo last) and writes a plan with the Valerion 21-step pass, then checks every shard, web and timestamp citation in code. Routes: local Ollama, the NouGenOpen free fleet, or any provider key the user adds. Also: toolbar progress and a close guard for long jobs, long jobs keep the computer awake (power permission, setting to turn off), panel stays visible in narrow windows and high zoom, native controls follow the theme, external links send no referrer, Auto theme that follows YouTube then the system live, high-contrast and forced-colors support, extension icons, transcription of videos with no captions (local faster-whisper through the bridge), a Batch tab for up to 20 videos or a playlist, transcript translation, chat across the saved library, and Obsidian, HTML, CSV and JSON exports (feature comparison in `extensions/nougentube-chrome/docs/feature-matrix.md`). Search keys stay on the NouGenOpen bridge. Spec: `extensions/nougentube-chrome/docs/morph-spec.md`.
- **P1 FTS5 benchmark** (`tools/fts_bench.py`, `tools/fts_seed_corpus.json`): per-lane timings (raw FTS MATCH vs keyword vs vector vs hybrid), index-size tracking via `dbstat`, trigram-vs-plain comparison on one fixed corpus (60 shards, seed 20261116), and an `EXPLAIN QUERY PLAN` audit. Measured on this Linux VM: unicode61 is −52% FTS bytes, faster, and ranks better on whole-word queries than trigram — but the default stays trigram because the corpus has no substring/typo tier (trigram's purpose); see `docs/native-memory-p1-fts.md`. BM25 weight experiments (1.0/1.0, 10.0/1.0, 5.0/2.0) showed no variant beating the 5.0/1.0 default on both tiers, so weights are unchanged.
- **FTS env knobs** (`NOUGEN_FTS_TOKENIZER`, `NOUGEN_FTS_BM25_TITLE_WEIGHT`, `NOUGEN_FTS_BM25_BODY_WEIGHT`): tokenizer and BM25 weights are now env-selectable in `core.py`, defaults unchanged (trigram, 5.0/1.0); tokenizer is a vault-creation-time choice and a mismatch with an existing vault is logged, never silently rebuilt.
- **Native Memory Engine P0 — preservation (directive shard 31235@db6)**: `core.lane_health()` sensor (HARDENING §4, atlas 201/511) — read-only, never raising, reports per-DB health, embedding coverage %, durability contract, embedding provider status, and vector-cache freshness, with a `NOUGEN_MIN_COVERAGE_PCT` degraded threshold (default 50); regression suites `tests/test_lane_health.py` and `tests/test_p0_preservation.py` lock the schema, WAL + explicit `synchronous=FULL` durability contract, FTS5 sync triggers, tenant fail-closed boundaries, RRF fusion, and embed-at-ingest degradation to keyword-only. Durability contract documented in `docs/native-memory-durability.md`. No behaviour change: `lane_health` is additive and does not touch the recall path.
- **MCP Events wake transport** (#620): `FutureMCPNativeWakeTransport` sends a signed minimal wake envelope (Standard Webhooks v1, one event per request, stable event id, bounded retry, no retry on 410/413, 2xx = receipt only) to each active subscription and stays `unconfigured` when none exists. Plan eligibility is reported as `plan_eligible=None` (docs conflict); fallback transports remain the default notify order.
- **`voice_persona`** (#612): character briefs bound to `persona.py`.
- **Elevation Atlas** (`docs/elevation-atlas.md`): a 1000-step, repository-grounded elevation roadmap in ten zones (memory physics, capture, retrieval, graph, temporal/Griot, federation, truth/canon, security, scale, autonomous memory). Every step carries a status: ✅ only when a file and function implement it, 🟡 for partial with the gap named, ⬜ for missing with a landing spot. Steps cross-reference #551 and #550. It includes a ground-truth table that corrects the draft plan against main @ ae40d10, and the first five verified moves.

### Fixed
- **Node recall was slow and hooks missed it** (`app.py`): a `fast` `/search` no longer queues for the full-recall slot (on a node with one slot it waited behind the full search of the same prompt: median 0.34 s alone, 2.20 s beside one), and `/search` and the `recall_memory` tool search the whole brain once instead of twice (the server's working directory was read as a domain and boosted). Ranking no longer favours shards whose domain matches the folder the node runs from. Fuzzy table scans from fast callers are capped at `NOUGEN_SEARCH_CONCURRENCY`; past it they get the keyword answer without fuzzy.
- **The npm `nougen` command reads relative paths from your folder** (`bin/nougenshards.js`): it used to move to the package folder first, so `--context notes.txt` or `-M note.md` was not found. It takes Python from PATH only and never imports from the folder you are in. `nougen chain` also finds a Trckr key stored under this machine's name, so its cost reaches the ledger, and saves its shard on Windows.
- **Claude plan limits read as a quota** (`roundtable.classify_error`): "You've hit your limit" and "limit reached" stopped a lane as an unknown error; they now climb like any other limit.
- **Site audit reads robots rules the way Google does** (`skills/nougen-site-audit/scripts/site_audit.py`): the indexable check now adds up repeated `X-Robots-Tag` headers, skips a header addressed to another crawler (`otherbot: noindex`), treats `none` as noindex in the header and in a comma list, and fails a page whose `unavailable_after` date has passed. Before, a page could be reported as indexable while Google kept it out, or as blocked by a rule meant for another crawler.
- **False "no handoff" warning after compaction** (`tools/handoff_guard.py`): compacting or resuming a session no longer resets its recorded start time, so a handoff written earlier in that session still counts.
- **Tenant isolation in the NouGenMsg target resolver (#1100 follow-up)**: `build_target_table` put every other node in a tenant's table with `reachable=None`, which the resolver's None-means-reachable contract reads as reachable, so a tenant could resolve `@<other-node>`, `@all`/`@fleet`, and `@<lane-on-other-node>`; groups were built from the unscoped registry. The registry view is now tenant-scoped (`_registry_node_names()` returns only this node for a tenant, so no other node is in the table at all), groups expand from the scoped registry, and presence claims are validated against the full registry — a tenant can only plant presence on its own node, and no fleet node's name, alias, group, or self-alias can be smuggled in as a lane. Owner tables keep the None-means-reachable contract unchanged.
- **Destiny task reconciler durability gaps (#1096)**: publish/DONE crash window now re-publishes with a stable per-task `idempotency_key` (sinks dedupe on it) instead of double-publishing; a lease heartbeat renews the claim while `execute` runs so a long run is not re-queued mid-flight; `all_routes_down` burns an attempt and fails at `max_attempts` instead of re-queueing forever; destiny-less intents are skipped (`skipped_no_destiny`) instead of queued; `create_destiny` supersede runs under `BEGIN IMMEDIATE` and a refused `_transition` now rolls the new row back instead of leaving a dangling `superseded_by`.
- **`vault_put` on headless Linux (leg 20261116T165939Z)**: `keymaker._protect()` failed closed with `RuntimeError` whenever the `keyring` package was absent (or its backend unusable) and the plaintext escape hatch was unset, so every `vault_put` on the HF Space errored with "Error executing tool vault_put" while `vault_list` and shard writes kept working. The write path now falls back to machine-local AES-256-GCM (`enc1:` rows, 32-byte key in a 0600 file in the vault dir itself, tenant-scoped), so the secret still lands encrypted and round-trips through `get_secret`/`vault_list`. Plaintext is still only stored with explicit `NOUGEN_ALLOW_PLAINTEXT_VAULT=1`.
- **Codex P2 follow-ups on the `enc1:` fallback (same leg)**: (1) `_read_secret_row()` now decrypts under the key file beside the store the row was read from, so an `enc1:` row adopted from a diverged store no longer fails authentication against the active vault's key; (2) the local key is published atomically (temp file + hard link, never overwriting a competing writer's key) and a not-yet-populated key file is retried briefly, so concurrent first writes can no longer fail `vault_put` with `RuntimeError`.

## [1.3.1] - 2026-08-20
### Added
- **Dynamic Reasoning & Live Token Stream**: `OllamaClient` and `OpenAIClient` stream reasoning/thinking tokens live in dimmed ANSI styling with unbuffered real-time stdout delivery.
- **Predictive Relay Foresight in Chat**: Integrated active fleet handoffs directly into the chat prompt context, enabling proactive next-step anticipation.
- **Parallel Multi-Lane Federation**: `federated_retrieve` queries local shard databases, external SQL DBs, remote cloud nodes, and sibling SQLite vaults concurrently using thread pools.

### Fixed
- **Multi-Tenant Thread Isolation**: Fixed `ContextVar` loss in `federation.py` by propagating `copy_context().run` to worker threads, preventing tenant cross-talk.
- **FTS5 Multi-Keyword Title Boosting**: Corrected `_build_fts_query` in `local_vault.py` to evaluate and sum title hits across all query keywords.
- **Float32 Vector Deserialization in Cloud Sync**: Fixed Unicode decoding error in `nougen node push` by routing embeddings through `_embedding_for_json`.
- **Sub-Second Embed Timeout Truncation**: Fixed float-to-int truncation in `_embed_for_capture` and `embedding_backfill.py`.
- **SQLite Connection Leaks in `init_db()`**: Added `try/finally` protection around all table, trigger, and index creation logic.
- **Version Resolution Fallback**: `__init__.py` falls back gracefully to `pyproject.toml` when package is run directly from development checkout.
- **Skills Import Export**: Added missing `resolve_skills` and `format_instructions` helper wrappers in `skills.py`.
- **Google Gemini API Key Header Auth**: Migrated `GeminiClient.list_models` from query param auth to `x-goog-api-key` header auth.

## [1.3.0]
### Added
- **Private Vault** (`nougen_shards.private_vault`): encryption at rest for personal-scope
  content. AES-256-GCM per value under one 32-byte vault data key, the key itself DPAPI-wrapped
  through the Keymaker. Wire format `ngenc1:<b64(nonce||ct||tag)>`, with the format version bound
  as AEAD associated data so ciphertext cannot be replayed across future formats.
- **Sensitivity classification** (schema v2): `shards.sensitivity` (`normal` | `private` |
  `secret`) and `shards.enc`. `capture()` takes `sensitivity=`; `private`/`secret` bodies are
  encrypted immediately before INSERT, which is also what keeps the plaintext out of the
  `shards_fts` external-content index (its AFTER INSERT trigger reads `new.content`). Private
  shards are therefore discoverable by title and tag, not by body text -- a deliberate tradeoff,
  recorded here so it is not mistaken for a bug.
- **File lane**: `private_vault encrypt-file` / `decrypt-file`. An original is removed only after
  its ciphertext is decrypted back in memory and byte-compared to the source.
- **Key custody**: generating a data key always writes a one-time `RECOVERY_KEY.txt` and fails
  closed if it cannot -- DPAPI is user-bound, so a key with no recovery path is a data-loss bug
  for irreplaceable records. `load_key` sweeps known vault directories before minting so a
  config change cannot silently create a second key and orphan existing ciphertext.
- Env knobs: `NOUGEN_PRIVATE_KEY` (base64, for CI and non-Windows lanes),
  `NOUGEN_PRIVATE_KEY_FILE`, `NOUGEN_KEY_SEARCH_PATH`, `NOUGEN_SCHEMA_DB_GLOBS`,
  `NOUGEN_SECRETS_VAULT_DIR`.
- `tests/conftest.py` gives every test its own empty secrets vault. The tests were never isolated
  from the real vault -- the old CWD-relative default was doing it by accident, and making
  resolution deterministic exposed five tests that then read live credentials.
- 32 tests across `tests/test_private_vault.py` and `tests/test_keymaker_vault_resolution.py`.

### Fixed
- **The Keymaker secrets vault resolved to more than one place.** `VAULT_DIR` was
  `Path(os.getenv("NOUGEN_VAULT_DIR", ".nougen_vault"))`: `.nougen_vault` is CWD-relative, so the
  store moved with the working directory, and `NOUGEN_VAULT_DIR` is the *memory* vault, so
  honouring it aimed the secrets DB at a directory of 40+ shard databases and made
  `init_vault()`'s `icacls` call time out at 30s. Measured on a live deployment: 44 secrets across
  four stores, with `get_secret()` returning `None` in a way that reads as "never ingested"
  rather than "wrong file". Resolution is now `NOUGEN_SECRETS_VAULT_DIR`, else
  `~/.nougen/secrets`, and never `NOUGEN_VAULT_DIR`. Walking up from CWD to find a nearby
  `.nougen_vault` was implemented and rejected -- same CWD-sensitivity in longer form.
  `keymaker.find_legacy_stores()` reports fragmentation instead of silently following it.
- **Migration coverage**: `schema._vault_dbs()` discovers shard-bearing DBs by shape (does it have
  a `shards` table?) across `nougen_shards_*.db` *and* brain_scan's per-domain `*_vault.db`
  files. The old filename-only glob left domain vaults a schema version behind -- invisible until
  a write carrying a newer column hit one and failed.
- **Heterogeneous-schema tolerance**: index creation skips indexes whose columns a given DB lacks
  (domain vaults have no `utility_score`) instead of aborting that DB's whole migration. Skips are
  collected in `schema.SKIPPED_INDEXES` and printed by the CLI, never silently swallowed.
- The TypeScript port carried the identical CWD-relative and memory-vault-collision defect and
  now mirrors the Python resolution.

### Changed
- `core.hydrate()` decrypts encrypted bodies at every row-to-dict boundary. A shard whose key is
  unavailable returns a placeholder body instead of raising, so one unreadable row cannot take
  down an entire recall.
- `schema.TARGET_SCHEMA_VERSION` 1 -> 2. The migration is a pure widening: existing rows default
  to `normal`/unencrypted and nothing already stored changes meaning.
- `tools/ingest_provider_keys.py` no longer advertises `NOUGEN_VAULT_DIR` for secrets.

#### Previously unreleased
- **Node**: Remote MCP endpoint (streamable HTTP) at `/mcp` on the Space node,
  so the Claude mobile/web app can attach the node as a custom connector and
  any MCP client can use the memory over the network. Exposes only the memory
  surface (`recall_memory`, `capture_experience`, `mark_utility`,
  `node_status`); code execution and brain scan remain stdio-local. Gated by
  `NGS_NODE_TOKEN` (header or `?token=` query param for connector
  compatibility), deny-by-default like the REST API.
- **Recall**: Fuzzy retrieval lane grounded in `docs/theory/n-gram-topologies.md`
  (§8.2): fastText-style character trigrams with boundary markers, gated by the
  Szymkiewicz–Simpson overlap coefficient. Bridges typos and morphological
  variants ("automaton" → "automation") that exact-token FTS, substring LIKE,
  and trigram-FTS all miss. Fires only when the exact lanes return nothing, and
  exact hits always outrank fuzzy hits via explicit lane tiering.

### Fixed
- **Packaging**: Declared the previously-missing `numpy` dependency in `pyproject.toml`.
  `numpy` is imported in `src/nougen_shards/core.py` but was never declared, so a clean
  `pip install .` produced an installable package that crashed on first import of `core`.
  CI had been masking this by installing `numpy` manually. (Reproducibility / correctness.)

### Changed
- **Dependencies**: Added conservative lower-bound version pins to all runtime
  dependencies (e.g. `pydantic>=2.0`, `sqlalchemy>=2.0`, `openai>=1.0`). The codebase
  targets these majors; the floors prevent `pip` from resolving API-incompatible older
  majors while still allowing minor/patch upgrades. No behavior change (264 tests pass).

### Removed
- **Dependencies**: Dropped the unused, deprecated `google-generativeai` package from
  `pyproject.toml`. It was never imported anywhere in the repository (Gemini access uses
  raw HTTP in `models_client.py`), so it was pure install-size and supply-chain overhead.

## [1.1.0] - 2026-06-15
### Added
- **Security**: DavOs Gatekeeper middleware to enforce Mutation Gates on destructive actions, schema modifications, and deployment changes.
- **Optimization**: Reversed Compaction Hooks implementing Pointer Compaction for message history virtualization.
- **Analytics**: Kronos Temporal Engine for dynamic utility decay, access velocity momentum, and bi-temporal profile tracking.
- **Handoff**: Automated cross-agent session handoff registry and indexing database.
- **Tauri HUD**: Standalone Python sidecar compilation and bundling pipeline.

### Fixed
- UI crash on Tauri Cortex HUD startup when database status is null or connecting.
- JSONL parsing crash when processing complex list/dict payloads in conversation logs.
- Missing `nougen brain` subparser registration in CLI argument parser.

## [1.0.0] - 2026-06-10
### Added
- **Core**: Advanced Memory Substrate with SQLite, FTS5, and weighted relevance reranking.
- **Federation**: Universal Connector Fabric for SQL and remote Cloud Nodes.
- **Models**: Unified clients for OpenAI, Anthropic, Gemini, HF, OpenRouter, and local providers.
- **Resilience**: OpenRouter production routing with fallback, caching, and response healing.
- **Hardening**: `nougen doctor` for system diagnostics.
- **Node**: Production-ready Hugging Face Space node with persistent storage and write-auth.
- **History**: Time-series analytics with windowed horizons and ASCII sparklines.
- **Windows**: Self-healing `nougen.bat` bootstrap launcher.

### Changed
- Refactored CLI into a unified binary surface.
- Hardened SQL connector against identifier injection.

### Fixed
- UTF-8 console rendering for Windows environments.
- 1GB hard constraint for SQLite shard databases.

---
*Powered by Who Visions LLC.*
