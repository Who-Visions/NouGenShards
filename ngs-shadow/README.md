# NGS shadow wrapper (operator-approved 2026-12-19)

SQL vault `~/.nougen/shards` is primary and source of truth. NGS shadow at
`vault/` dual-writes and recall-compares. Production never flips here.

## Invoke (venv python required for onnxruntime)
```
~/workspace/nougenshards/.venv/bin/python ~/workspace/ngs-shadow/wrapper.py status
~/workspace/nougenshards/.venv/bin/python ~/workspace/ngs-shadow/wrapper.py remember "text" --tags a,b
~/workspace/nougenshards/.venv/bin/python ~/workspace/ngs-shadow/wrapper.py recall "query" --k 5
~/workspace/nougenshards/.venv/bin/python ~/workspace/ngs-shadow/tests/test_wrapper.py
```
Python: `from wrapper import Shadow; Shadow().remember(text, tags); Shadow().recall(query)`

## Architecture
- remember: SQL CLI `add --stdin --json` first; only a confirmed capture
  proceeds. The log pairs SQL shard/database IDs with the NGS ID. Then ONNX MiniLM
  384 embedding via production `onnx_embed`, NGS `remember_many` synced,
  close saves kw.idx (#380 save-gate). NGS errors logged, never break SQL.
- recall: SQL `search --json --local-only --no-window` + NGS text+vec z-score; comparison
  (hit counts, SQL IDs, scores, arms, latency, title and body overlap) appended to
  `shadow-log.jsonl`; query text, hit titles, and exception messages are excluded
  from comparison telemetry. SQL hits always returned.
- Namespaces: migration ns = DB stem (`nougen_shards_<N>`); new writes use
  newest stem discovered at runtime.
- Bootstrap: backup-API copy to `vault-copy/`, migrate as-merged
  (vendor/migrate_sqlite.py from #380 tree), receipt in vault/.
- Vendor: ngs.py + migrate_sqlite.py copied from nougenai/nougenshards-ngs; libnougenshards.so NOT in repo (binary) — build from that repo (make) and place at vendor/libnougenshards.so. Originally copied from
  ngs-380-test (main 139e2f24) for durability; refresh on retest.

## Receipts 2026-12-19
Bootstrap 5,252 facts, verify true, index_rebuilt true, SHA 58aa8e01.
Tests 3/3: dual-write findable both + 3 kw.idx cycles, NGS-down fallback,
recall compare returns SQL. Live dual-write ngs_id 15eedc9b, vec 384.
Sample compare "Aphrodite Sireva clone": SQL 4,830ms top retest shards;
NGS 470ms (incl. embed) top Vol.1 Syndicate + Capture 28 Aphrodite —
NGS arguably better; overlap 2/5.

## Proposed flip criteria (operator decides)
1. Shadow log over real traffic: NGS top-1 on-topic >= SQL on sampled
   queries, overlap trend stable, zero generic-top-3 cold traps.
2. Dual-write failure rate ~0 over weeks; kw.idx survives VM replacements.
3. Export embeddings round-trip or accepted loss; stats honesty fixed.
4. Rollback path: SQL stays authoritative until flip; flip = wrapper
   returns NGS, SQL becomes shadow, reversible by flag.
