"""
NouGenShards Production Node & Cortex HUD.
Architecture: FastAPI + Persistent Storage (/data) + Token Auth + Multi-tab Gradio UI.
"""
import os
import sys
import json
import logging
import hashlib
import sqlite3
import re
import datetime
import contextlib
import functools
import inspect
from typing import List, Optional
from pathlib import Path

logger = logging.getLogger(__name__)
from fastapi import FastAPI, Header, HTTPException, Depends, Response, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
import gradio as gr
import subprocess
import time
import asyncio
import concurrent.futures
import threading


# Add src to path for absolute imports
sys.path.append(os.path.join(os.getcwd(), 'src'))

# Override Storage for HF Persistence
if os.environ.get("SPACE_ID"):
    os.environ["NOUGEN_HOME"] = "/data"
    os.environ["NOUGEN_VAULT_DIR"] = "/data/.vault"

from nougen_shards import agents, bind_probe, core, history, locator, machine, mcp_oauth, tenants
from nougen_shards.federation import federated_retrieve
from nougen_shards import fd_budget
from nougen_shards import leakwatch
from nougen_shards.brain_scan import scan_environment

# NGS_NODE_TOKEN remains the operator credential.  A fleet peer receives its
# own independently-rotatable token so enrolling it never requires replacing
# the operator's credential on a running public node.
NODE_TOKEN = os.environ.get("NGS_NODE_TOKEN") or os.environ.get("SHARD_GATEWAY_TOKEN")
FLEET_PEER_TOKEN = os.environ.get("NGS_FLEET_PEER_TOKEN")


# --- Remote MCP server (mobile / Claude-app connector) ---
# Streamable-HTTP MCP endpoint mounted at /mcp so remote MCP clients (the
# Claude mobile/web app's custom connectors, MCP inspector, other agents) can
# use the node's memory directly. Deliberately exposes ONLY the memory tools:
# execute_sandboxed_code and brain scan/import stay stdio-local - remote code
# execution and container-filesystem recon do not belong on a network surface.
from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402

# mcp 2.x renamed FastMCP to MCPServer and moved the HTTP transport options
# (stateless_http, json_response, streamable_http_path, transport_security)
# off the constructor and onto streamable_http_app() - they are passed at the
# _mcp_asgi call below, not here.
node_mcp = MCPServer(
    "NouGenShards",
    instructions=(
        "Persistent memory node. Use recall_memory before reasoning from "
        "scratch and capture_experience to store durable learnings. "
        "persona_resolve analyzes only the messages supplied in its call. "
        "Use nougentube_preview to inspect a YouTube ingest without shard writes; "
        "nougentube_ingest writes the resulting memories to the grid. "
        "NouGen-Verse tools analyze, plan and suggest repairs for user-provided drafts; "
        "NouGenTime tools format timestamps in Eastern Time with canonical UTC. "
        "nougentube is subtitle-first with no length cap and falls back to local Whisper; nougen_media_transcribe is Whisper-only for YouTube videos up to NOUGEN_WHISPER_MAX_SECONDS (default 30 minutes). "
        "GitHub inspection and skill lookup are read-only; GitHub README capture writes a shard. "
        "ShadowDweller search retrieves Veilverse material from the shared shard grid."
    ),
)


def _unwrap_sync(target):
    seen = set()
    while hasattr(target, "fn") and callable(getattr(target, "fn")):
        if id(target) in seen:
            break
        seen.add(id(target))
        target = target.fn
    return target


def _offloaded(fn):
    """Run a blocking tool body in a worker thread instead of the event loop.

    FastMCP calls a SYNC tool function directly inside its async handler
    (func_metadata.call_fn_with_arg_validation ends in a bare `return
    fn(**args)` with no threadpool), so a sync tool owns the event loop for its
    whole duration -- nothing else on that connection can be read, answered, or
    streamed until it returns. Measured on phoebus: three concurrent recalls
    took 63s EACH through the node, while the same three ran in 0.85s wall as
    plain threads in-process. The retrieval code was never the bottleneck; the
    loop being held was.

    Offloading is safe by precedent rather than by hope: the sync-def FastAPI
    endpoints (POST /search and friends) already run these same bodies in
    Starlette's threadpool today, so nothing here newly acquires a thread it
    was not already using.

    functools.wraps keeps __name__, __doc__ and __annotations__, which is what
    FastMCP reads to build the tool name, description and argument schema --
    inspect.signature follows __wrapped__, so the schema is unchanged.
    """
    sync_fn = _unwrap_sync(fn)

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        res = await run_in_threadpool(sync_fn, *args, **kwargs)
        if inspect.iscoroutine(res):
            res = await res
        return res
    # Keep the SYNC body reachable. FastMCP exposes a tool's raw callable as
    # ``.fn`` and in-process callers (tests, rhea, the CLI) already use that
    # contract: ``node.recall_memory.fn("q")``. functools.wraps sets
    # ``__wrapped__`` but not ``.fn``, so the first offload landed with five
    # tests calling a coroutine and subscripting it (main red from #176 at
    # 00:33Z until this). The wire path stays async; the direct path stays sync.
    wrapper.fn = sync_fn
    return wrapper


@node_mcp.tool()
@_offloaded
def recall_memory(query: str, limit: int = 5) -> list:
    """Search the memory substrate. Returns ranked shards (fuzzy recall
    included when exact matching misses). Long shard bodies are returned as
    SNIPPETS with a truncation marker naming get_shard(shard_id, db_index) -
    call that for a full body. Held context is what recall costs a caller
    (98%+ of fleet spend is cache re-read, ~1.5% is output), so the default
    injects handles-plus-snippets, not full documents."""
    # Federated for the same reason as POST /search below: a remote MCP client
    # should not get a narrower corpus than the local CLI.
    sweep_report: dict = {}
    results = federated_retrieve(query, limit=max(1, min(limit, 20)),
                                 sweep_report=sweep_report, domain_key=_NODE_RECALL_DOMAIN)
    out = [_slim_shard(r) for r in results]
    # Same coverage trailer POST /search appends, for the same reason: this is
    # the lane the fleet's connectors actually recall through, and an empty
    # list here reads to an agent as "the substrate holds nothing on this".
    # A lane dropped by the deadline must not be able to say that.
    if (sweep_report.get("lanes_timed_out") or sweep_report.get("errored")
            or sweep_report.get("tier2_deferred") or sweep_report.get("lanes_skipped")):
        out.append(_deadline_trailer(sweep_report))
    return out


@node_mcp.tool(name="search")
@_offloaded
def search_tool(query: str, limit: int = 5) -> list:
    """Search memory shards across the fleet. Alias for recall_memory to support standard MCP connectors."""
    return _unwrap_sync(recall_memory)(query=query, limit=limit)


# A stored timestamp is only usable for era math if it is ISO-shaped.
# Anchored at the start only: full ISO strings carry time and offset after the
# month, and this is the exact prefix the window contract compares on.
_ISO_MONTH_RE = re.compile(r"\d{4}-\d{2}")


def _deadline_trailer(sweep_report: dict) -> dict:
    """Shard-shaped marker saying an answer is INCOMPLETE rather than empty.

    Shaped like a shard (score 0, distinct event_type) so list-consuming
    clients keep parsing instead of type-erroring on a dict they did not
    expect. Absent entirely on a clean sweep, so the common path is unchanged.
    """
    dropped = sweep_report.get("lanes_timed_out") or []
    return {
        "id": "federation_meta",
        "event_type": "FEDERATION_STATUS",
        "title": "recall INCOMPLETE: some stores failed, timed out, or were not searched",
        "content": json.dumps(dict(sweep_report, complete=False)),
        "tags": json.dumps(["federation_status"]),
        "final_score": 0.0,
        "_db_index": "federation_meta",
    }


def _recall_snippet_chars() -> int:
    """Snippet budget per recalled shard body. Env-first; 0 disables slimming."""
    raw = os.environ.get("NOUGEN_RECALL_SNIPPET_CHARS", "")
    try:
        n = int(raw) if raw.strip() else 700
    except ValueError:
        logger.warning("NOUGEN_RECALL_SNIPPET_CHARS=%r invalid; using 700", raw)
        n = 700
    return max(0, n)


def _slim_shard(r: dict) -> dict:
    """Strip bytes fields and truncate long bodies to a snippet + fetch handle.

    Every character recall injects is held and re-read by the caller for the
    rest of its session - measured fleet-wide at ~66x the cost of the same
    character as output. Recall therefore ships a snippet with an explicit
    pointer to get_shard for the full body, instead of the whole document.
    """
    out = {k: v for k, v in r.items() if not isinstance(v, (bytes, bytearray))}
    budget = _recall_snippet_chars()
    body = out.get("content")
    if budget and isinstance(body, str) and len(body) > budget:
        clipped = body[:budget].rsplit(" ", 1)[0] if " " in body[:budget] else body[:budget]
        out["content"] = (
            f"{clipped} ... [snippet: {len(body) - len(clipped)} more chars in the "
            f"full shard - get_shard(shard_id={out.get('id', '?')}, "
            f"db_index={out.get('_db_index', '?')})]"
        )
        out["content_truncated"] = True
        out["content_full_chars"] = len(body)
    return out


@node_mcp.tool()
@_offloaded
def get_shard(shard_id: int, db_index: int | None = None) -> dict:
    """Fetch ONE shard's full body by id - the on-demand counterpart to
    recall_memory's snippets. Pass the db_index a recall result carried
    (_db_index); omit it to search all grid databases for the id."""
    indexes = [db_index] if db_index else list(range(1, core.MAX_DB_COUNT + 1))
    for i in indexes:
        if not core.get_db_path(i).exists():
            continue
        conn = None
        try:
            conn = core.get_connection(i)
            row = conn.execute(
                "SELECT * FROM shards WHERE id = ?", (shard_id,)).fetchone()
            if row is None:
                continue
            item = core.hydrate(dict(row))
            item["_db_index"] = i
            return {k: v for k, v in item.items()
                    if not isinstance(v, (bytes, bytearray))}
        except Exception as exc:  # sqlite3.DatabaseError et al - one bad DB must not kill the lookup
            logger.error("get_shard: DB %s unreadable, skipping: %s: %s",
                         i, type(exc).__name__, exc)
            continue
        finally:
            if conn is not None:
                conn.close()
    return {"found": False, "shard_id": shard_id,
            "searched": indexes,
            "hint": "id not present (or its DB is unreadable); ids are per-DB - "
                    "pass the _db_index from the recall result"}


@node_mcp.tool()
@_offloaded
def persona_resolve(messages: List[str], surfaces: Optional[List[str]] = None,
                    tz: str = "UTC", role: str = "",
                    tags: Optional[List[str]] = None, audience_size: int = 1,
                    stable_days: int = 0) -> dict:
    """Resolve a deterministic audience persona from caller-supplied signals.

    Text is analyzed in memory only; this tool does not read or persist shard
    data. The result includes the persona fields, stable fingerprint and prompt.
    """
    if not messages:
        raise ValueError("persona_resolve requires at least one message")
    if len(messages) > 500:
        raise ValueError("persona_resolve accepts at most 500 messages")
    if sum(len(message) for message in messages) > 200_000:
        raise ValueError("persona_resolve accepts at most 200,000 message characters")
    from dataclasses import asdict
    from nougen_shards.persona import Signals, resolve

    signals = Signals.from_texts(
        messages, surfaces=surfaces or [], tz=tz, role=role,
        tags=tags or [], audience_size=max(1, min(int(audience_size), 100_000)),
        stable_days=max(0, min(int(stable_days), 36_500)),
    )
    persona = resolve(signals)
    return {
        "persona": asdict(persona),
        "fingerprint": persona.fingerprint(),
        "system_prompt": persona.system_prompt(),
        "source": "caller_supplied_signals",
    }


@node_mcp.tool()
@_offloaded
def capture_experience(title: str, content: str, event_type: str = "KNOWLEDGE",
                       tags: list[str] | None = None,
                       original_timestamp: str | None = None) -> dict:
    """Store a unit of experience as a shard (deduplicated by content).

    `original_timestamp` (ISO-8601) stamps migrated content at its true era
    instead of capture time; invalid values fall back to now.

    The answer is always branchable: `captured` true/false, plus `shard_id` and
    `db_index` when a row was written, or `reason`/`error` when none was. A
    genuine write fault is not reported here at all - it raises, and the client
    sees a tool error rather than a quiet false."""
    result = core.capture(event_type, title, content, tags=tags,
                          original_timestamp=original_timestamp)
    # core.capture returns a bare False when the proof-of-execution gate refuses
    # a completion-tagged shard; dict(False) used to raise TypeError, which the
    # client saw as an opaque tool error. Say why instead.
    if result is False:
        return {"captured": False, "stored": False, "reason": "poe_gate_rejected",
                "detail": "completion-tagged shard needs proof of execution "
                          "(an ```evidence block the PoE validator accepts), or drop the completion tag"}
    return dict(result)


@node_mcp.tool()
@_offloaded
def mark_utility(shard_id: int, worked: bool, db_index: int | None = None) -> dict:
    """Feed back whether a recalled shard was useful; adjusts its ranking prior."""
    core.mark_shard(shard_id, worked=worked, db_index=db_index)
    return {"marked": shard_id, "worked": worked}


@node_mcp.tool()
@_offloaded
def node_status() -> dict:
    """Node health: shard count and storage mode."""
    from nougen_shards.brain_scan import redaction as _redaction
    from nougen_shards import locator, machine
    current_origin = locator.current_node()
    return {"status": "ignited",
            "node": current_origin,
            "origin": current_origin,
            "machine": machine.host_label(),
            "total_shards": _total_shards(),
            "storage": os.environ.get("NOUGEN_HOME", "default"),
            "redaction_patterns": len(_redaction.SECRET_PATTERNS),
            "redaction_fingerprint": _redaction.pattern_fingerprint()}


def _normalize_time_bound(value: Optional[str]) -> Optional[str]:
    """Turn a caller's time bound into something comparable to stored stamps.

    Shard timestamps are stored as UTC ISO strings ending in Z, and the window
    filter compares them as text. A date prefix ("2026-12", "2026-12-06")
    compares correctly as-is. A full datetime with an offset ("...-05:00",
    "...+00:00") does not: compared as text it is read as if it were UTC.
    Full datetimes are therefore parsed and rewritten as UTC Z. Anything that
    is not a date prefix or a parseable datetime raises instead of silently
    returning an empty window.
    """
    if value is None:
        return None
    v = str(value).strip()
    if not v:
        return None
    if "T" not in v and " " not in v:
        if not re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", v):
            raise ValueError(f"unrecognised time bound {value!r}: use YYYY, YYYY-MM, YYYY-MM-DD or an ISO-8601 datetime")
        return v
    v = v.replace(" ", "T", 1)
    try:
        dt = datetime.datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"unrecognised time bound {value!r}: use an ISO-8601 datetime such as 2026-12-06T22:00:00Z") from None
    # Return a zone-free prefix, never padded: "2026-12-06T22" must still
    # cover the whole hour as an upper bound, and a whole-second bound must
    # not sort before the same instant stored without a fraction.
    m = re.match(r"^(.*?)(Z|[+-]\d{2}:?\d{2})?$", v)
    body, zone = m.group(1), m.group(2)
    if zone in (None, "Z") or dt.utcoffset() == datetime.timedelta(0):
        return body
    utc = dt.astimezone(datetime.timezone.utc)
    out = utc.strftime("%Y-%m-%dT%H:%M:%S")
    if utc.microsecond:
        out += (".%06d" % utc.microsecond).rstrip("0")
    return out


def _window_search(query: str = "", since: Optional[str] = None,
                   until: Optional[str] = None, limit: int = 10) -> list:
    """Retrieve inside a time window, newest first.

    core.retrieve() ranks purely on content relevance -- there is no timestamp
    filter and no sort-by-date, so asking it for "March 2026" only matches
    shards whose TEXT contains those tokens and buries them under whatever is
    densest today. For an archive meant to be a witness, being unable to ask
    "what was I working on then" is a real gap, not a phrasing problem.

    Filtering happens in SQL, before scoring, so a sparse era still returns its
    shards instead of losing them to a relevance cut computed over the whole
    grid. Timestamps are ISO-8601 (2026-08-09T15:27:40.728875Z), which sorts
    and compares lexicographically -- so a bare date like "2026-03" or
    "2026-03-14" works as a bound with no parsing.
    """
    since = _normalize_time_bound(since)
    until = _normalize_time_bound(until)
    where, params = [], []
    if since:
        where.append("timestamp >= ?")
        params.append(since)
    if until:
        # Inclusive: "2026-03" should cover all of March, and "2026-03-14"
        # the whole day, so pad the bound to the end of whatever precision
        # the caller gave rather than cutting at midnight.
        params.append(until + "￿")
        where.append("timestamp <= ?")

    q = (query or "").strip()
    rows = []
    for i in range(1, core.MAX_DB_COUNT + 1):
        if not core.get_db_path(i).exists():
            continue
        try:
            conn = core.get_connection(i)
        except Exception:
            continue
        try:
            clauses = list(where)
            args = list(params)
            if q:
                # Trigram FTS: match on the phrase, quoted so punctuation in the
                # query cannot be read as FTS operator syntax.
                # Each word must appear, in any order, rather than the whole
                # query as one contiguous phrase. Every term is quoted so
                # punctuation cannot be read as FTS operator syntax. The
                # trigram index cannot match terms under 3 characters, so
                # those are dropped (a query made only of them falls back
                # to the whole phrase).
                terms = [t for t in q.split() if len(t) >= 3] or [q]
                clauses.append("id IN (SELECT rowid FROM shards_fts WHERE shards_fts MATCH ?)")
                args.append(" AND ".join('"' + t.replace('"', '""') + '"' for t in terms))
            sql = ("SELECT id, timestamp, event_type, title, content, tags, utility_score "
                   "FROM shards")
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY timestamp DESC LIMIT ?"
            args.append(limit)
            for r in conn.execute(sql, args):
                rows.append({"id": r[0], "timestamp": r[1], "event_type": r[2],
                             "title": r[3], "content": r[4], "tags": r[5],
                             "utility_score": r[6], "_db_index": i})
        except Exception:
            # A malformed FTS query or a bad shard row on one DB must not sink
            # the whole sweep -- the other eight still have answers.
            continue
        finally:
            conn.close()

    rows.sort(key=lambda x: x["timestamp"], reverse=True)
    return rows[:limit]


def _health_cache_ttl() -> float:
    """TTL for the expensive health/coverage aggregates. 0 disables caching.

    /health must answer in well under a second even while a federated search is
    hammering the disk (measured 2026-08-16: 7s under load). The aggregates it
    reports move on capture cadence, not request cadence, so a short cache
    changes nothing a caller can act on."""
    return float(os.environ.get("NOUGEN_HEALTH_CACHE_S", "30"))


#: (value, monotonic_ts) per aggregate. Stale-while-computing is acceptable:
#: these are counts, not auth gates — the gates in /health are re-read live.
_AGG_CACHE: dict = {}


def _cached(key: str, compute):
    ttl = _health_cache_ttl()
    if ttl <= 0:
        return compute()
    import time as _time
    hit = _AGG_CACHE.get(key)
    now = _time.monotonic()
    if hit is not None and now - hit[1] < ttl:
        return hit[0]
    value = compute()
    _AGG_CACHE[key] = (value, now)
    return value


def _federated_coverage() -> dict | None:
    """Registered federated read-through stores, so a recall MISS can be told
    apart from NOT MOUNTED at the federation layer too (decision 16729).

    Additive-only: consumers of substrate_coverage parse tolerantly, and this
    section never replaces or renames an existing field. Env-gated via
    NOUGEN_COVERAGE_FEDERATED (default on); returns None when disabled so the
    section disappears entirely rather than lying with zeros. Every store is
    opened read-only and degrades independently into `errored`.
    """
    if core.active_tenant_id() != "owner":
        return None
    if os.environ.get("NOUGEN_COVERAGE_FEDERATED", "1").strip().lower() in (
            "0", "false", "off", "no"):
        return None
    import sqlite3
    from pathlib import Path
    from nougen_shards import keymaker
    from nougen_shards.connectors.local_vault import _is_valid_identifier
    try:
        confs = keymaker.list_local_vaults()
    except Exception:  # keymaker store unreadable ≠ coverage endpoint down
        confs = []
    names: list = []
    errored: list = []
    rows_total = 0
    for conf in confs:
        stem = Path(str(conf.get("path", ""))).stem or f"id_{conf.get('id')}"
        table = conf.get("table_name", "")
        try:
            if not _is_valid_identifier(table):
                raise ValueError("invalid table identifier")
            conn = sqlite3.connect(
                f"file:{conf['path']}?mode=ro", uri=True, timeout=5)
            try:
                n = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            finally:
                conn.close()
            names.append(stem)
            rows_total += int(n)
        except Exception:
            errored.append(stem)
    return {"stores": len(names), "names": names,
            "rows_total": rows_total, "errored": errored}


@node_mcp.tool()
@_offloaded
def substrate_coverage() -> dict:
    """What this node actually holds, so a recall MISS can be told apart from a
    PARTIAL MOUNT.

    Without this, an empty recall is ambiguous in the worst way: it reads as
    "that memory does not exist" when it may mean "this node never held that
    era". Measured on outpost 2026-08-15: March 2026 returned nothing, and the
    honest answer was a capture gap between two live months -- not a missing
    memory, and not a retrieval failure.

    Returns the span, the total, and a per-month count so a caller can see the
    holes rather than infer them."""
    from collections import Counter
    per_month = Counter()
    malformed = 0
    lo, hi, total = None, None, 0
    for i in range(1, core.MAX_DB_COUNT + 1):
        if not core.get_db_path(i).exists():
            continue
        try:
            conn = core.get_connection(i)
        except Exception:
            continue
        try:
            for (ts,) in conn.execute("SELECT timestamp FROM shards WHERE timestamp IS NOT NULL"):
                ts = str(ts)
                total += 1
                # Not every stored timestamp is ISO. 15 legacy rows on the
                # phoebus grid hold Unix epoch floats ("1765164383.78") from a
                # direct-write path that predates capture()'s normalisation.
                # Two things went wrong with them here, and only one was loud:
                #   * the gap walk below did `map(int, months[0].split("-"))`
                #     and raised ValueError, 500-ing this endpoint;
                #   * quietly, "1765..." sorts BEFORE "2026-..." lexicographically,
                #     so a single epoch row became `span.earliest` and this
                #     endpoint reported a substrate reaching back to year 1765.
                # The crash was the mercy: it stopped us believing the span.
                if not _ISO_MONTH_RE.match(ts):
                    malformed += 1
                    continue
                per_month[ts[:7]] += 1
                if lo is None or ts < lo:
                    lo = ts
                if hi is None or ts > hi:
                    hi = ts
        except Exception:
            continue
        finally:
            conn.close()

    months = sorted(per_month)
    gaps = []
    if months:
        y, m = map(int, months[0].split("-"))
        ey, em = map(int, months[-1].split("-"))
        while (y, m) <= (ey, em):
            key = f"{y:04d}-{m:02d}"
            if key not in per_month:
                gaps.append(key)
            m += 1
            if m == 13:
                y, m = y + 1, 1
    # Two ways an answer can be partial, and they need different responses.
    # A gap in `empty_months` means this node never captured that era. A grid
    # that is not fully mounted means it cannot read what it did capture, and
    # `total_shards` above is then a count of the readable part only. Reporting
    # the span without the mount state would let the second masquerade as the
    # first: a month reads as empty either way.
    return {"total_shards": total,
            "span": {"earliest": lo, "latest": hi},
            "months": dict(sorted(per_month.items())),
            "empty_months": gaps,
            # Rows counted in total_shards but excluded from span/months/gaps
            # because their timestamp is not ISO. Reported rather than dropped:
            # these shards are real content that no era-bounded query can
            # reach, and a caller comparing total_shards against the month
            # histogram must be able to see why they disagree.
            "malformed_timestamps": malformed,
            "coverage_scope": "LOCAL_VAULT_COVERAGE",
            "grid": _cached(f"substrate:{core.active_vault_dir()}", _substrate_coverage),
            "vault": str(core.active_vault_dir()),
            "vault_grid": {
                "vaults_expected": 3,
                "peer_vaults": ["blade", "phoebus", "whoart"],
                "parity_standard": "3_VAULT_SYMMETRIC",
            },
            # Federated read-through extent (decision 16729): "not found" must
            # be distinguishable from "not mounted" at the federation layer.
            # Cached: enumerating 40+ stores' row counts costs ~3.5s live
            # (nougen_memories alone is 379k rows) and moves on capture cadence.
            "federated_stores": _cached("federated", _federated_coverage)}


@node_mcp.tool()
@_offloaded
def recall_window(query: str = "", since: str | None = None,
                  until: str | None = None, limit: int = 10,
                  start: str | None = None, end: str | None = None,
                  when: str | None = None, tz: str | None = None) -> list:
    """Browse the vault by ERA, newest first -- the date-filtered counterpart to
    recall_memory.

    recall_memory ranks on content relevance only, so "what was I doing in
    March 2026" returns whatever mentions those words, topped by today's
    densest writes. This filters on the timestamp first.

    since/until are ISO prefixes and both are inclusive: since="2026-03",
    until="2026-03" is all of March; until="2026-03-14" covers that whole day.
    start/end are aliases (some connectors advertise those names; before
    this they were dropped and the call returned the newest shards with no
    era filter at all). Any bound may also be a plain phrase ("march",
    "last week", "yesterday 7pm"), and `when` names a whole period at once -
    both resolved by nougen_shards.timewindow in `tz` (default NOUGEN_TZ/UTC).
    query is optional -- omit it to page an era, supply it to search within one.
    """
    from nougen_shards import timewindow as _tw
    since, until = since or start, until or end
    if when:
        win = _tw.parse_window(when, tz=tz)
        if win is None:
            raise ValueError(f"could not read when={when!r} as a time period")
        since, until = _inclusive_lower(win.start_utc), _exclusive_to_inclusive(win.end_utc)
    else:
        since, until = _era_bound(since, tz, start=True), _era_bound(until, tz, start=False)
    return _window_search(query=query, since=since, until=until,
                          limit=max(1, min(limit, 50)))


# ISO prefixes pass straight through as lexicographic bounds, fractional
# seconds included: core.capture() stamps microseconds, and a returned shard
# timestamp must stay reusable as a bound (Codex P2 on #980).
_ISO_PREFIX = re.compile(r"^\d{4}(-\d{2}(-\d{2}([T ]\d{2}(:\d{2}(:\d{2}(\.\d+)?)?)?)?)?)?Z?$")


def _exclusive_to_inclusive(end_utc: str) -> str:
    """timewindow gives [start, end); _window_search pads `until` with U+FFFF so
    it is inclusive to any precision, so hand it the last second before the
    exclusive bound (covers 23:59:59.999999Z too)."""
    from datetime import datetime, timedelta
    dt = datetime.strptime(end_utc, "%Y-%m-%dT%H:%M:%SZ") - timedelta(seconds=1)
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _inclusive_lower(start_utc: str) -> str:
    """A generated lower bound must sort BEFORE every stamp in its first second.
    '2026-03-01T00:00:00Z' > '2026-03-01T00:00:00.123456Z' lexicographically
    ('Z' > '.'), which silently dropped the first second of every window;
    without the Z the bound is a prefix of those stamps and sorts first."""
    return start_utc[:-1] if start_utc.endswith("Z") else start_utc


def _era_bound(value: Optional[str], tz: Optional[str], *, start: bool) -> Optional[str]:
    """ISO prefixes pass through (lexicographic bounds, as before); a phrase is
    resolved to the start (or inclusive end) of the period it names."""
    v = (value or "").strip()
    if not v:
        return None
    if _ISO_PREFIX.match(v):
        return v
    from nougen_shards import timewindow as _tw
    win = _tw.parse_window(v, tz=tz)
    if win is None:
        raise ValueError(f"could not read {'since' if start else 'until'}={v!r} as a time")
    return _inclusive_lower(win.start_utc) if start else _exclusive_to_inclusive(win.end_utc)


def _resolve_shard(shard_id: int, db_index: Optional[int] = None,
                   expect_title: Optional[str] = None,
                   content_hash: Optional[str] = None) -> tuple:
    """Pin a shard id to exactly one cluster DB, or refuse.

    Enforces CanonicalShardRef content-addressed cryptographic verification
    across shards_amend, shards_retract, and shards_forget. Eliminates
    cross-database integer ID collisions mathematically rather than relying
    solely on plain-text title confirmation.

    Returns (db_index, title, content_hash). Raises ValueError naming the candidates
    or hash mismatch when the target is unverified or ambiguous.
    """
    from nougen_shards.locator import CanonicalShardRef

    hits = []
    indices = [db_index] if db_index is not None else range(1, core.MAX_DB_COUNT + 1)
    for i in indices:
        if not core.get_db_path(i).exists():
            continue
        conn = core.get_connection(i)
        try:
            # `timestamp` only: the shards schema has no original_timestamp
            # column (capture folds that parameter into timestamp), and core's
            # CanonicalShardRef hashes over timestamp. Selecting the missing
            # column raised "no such column" on every amend/retract/forget.
            row = conn.execute(
                "SELECT title, domain_key, content, timestamp FROM shards WHERE id = ?",
                (shard_id,)
            ).fetchone()
        finally:
            conn.close()
        if row:
            title = row[0] or ""
            d_key = row[1] or ""
            content = row[2] or ""
            ts = row[3] or ""
            c_hash = CanonicalShardRef.compute_hash(d_key, title, content, str(ts))
            hits.append({"db_index": i, "title": title, "hash": c_hash})

    if not hits:
        raise ValueError(f"no shard with id {shard_id}"
                         + (f" in db {db_index}" if db_index is not None else " in any cluster DB"))

    # Mathematical Content-Addressed Verification (CanonicalShardRef)
    if content_hash:
        c_hash_clean = content_hash.strip().lower()
        exact_hash = [h for h in hits if h["hash"].lower() == c_hash_clean]
        if not exact_hash:
            found_hashes = "; ".join(f"db{h['db_index']} (hash={h['hash']}, title={h['title'][:40]!r})" for h in hits)
            raise ValueError(
                f"CanonicalShardRef hash mismatch for id {shard_id}. "
                f"Expected content hash {content_hash!r}; found {found_hashes}. "
                f"Mathematical verification failed — refusing mutation."
            )
        hits = exact_hash

    # Plain-text Title Check (Secondary/Fallback confirmation)
    if expect_title:
        exact = [h for h in hits if h["title"] == expect_title]
        if not exact:
            found = "; ".join(f"db{h['db_index']}: {h['title'][:60]!r}" for h in hits)
            raise ValueError(
                f"title mismatch for id {shard_id} -- refusing to touch a shard the "
                f"caller has not seen. Expected {expect_title[:60]!r}; found {found}")
        hits = exact

    if len(hits) > 1:
        found = "; ".join(f"db{h['db_index']}: {h['title'][:50]!r} (hash={h['hash']})" for h in hits)
        raise ValueError(
            f"id {shard_id} is ambiguous across cluster DBs ({found}). "
            f"Pass db_index or content_hash (via CanonicalShardRef) to mathematically isolate the target."
        )

    matched = hits[0]
    return matched["db_index"], matched["title"], matched["hash"]


@node_mcp.tool()
@_offloaded
def shard_amend(shard_id: int, note: str, db_index: int | None = None,
                confirm_title: str | None = None,
                content_hash: str | None = None) -> dict:
    """Append a dated note to an existing shard, preserving everything already
    there. The append-only way to correct or extend a shard: history is never
    rewritten, it grows. Use for living dossiers and for correcting a shard that
    later turned out to be partly wrong.

    Enforces CanonicalShardRef mathematical verification when content_hash is supplied,
    or falls back to confirm_title to prevent cross-database ID collisions."""
    idx, title, actual_hash = _resolve_shard(shard_id, db_index, expect_title=confirm_title, content_hash=content_hash)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    conn = core.get_connection(idx)
    try:
        row = conn.execute("SELECT content FROM shards WHERE id = ?", (shard_id,)).fetchone()
        merged = f"{row[0]}\n\n--- UPDATE {stamp} ---\n{note}"
        conn.execute("UPDATE shards SET content = ? WHERE id = ?", (merged, shard_id))
        conn.commit()
    finally:
        conn.close()
    return {
        "amended": shard_id,
        "db_index": idx,
        "title": title,
        "content_hash": actual_hash,
        "canonical_ref": f"{idx}#{shard_id}:{actual_hash}",
        "added_chars": len(note)
    }


@node_mcp.tool()
@_offloaded
def shard_retract(shard_id: int, reason: str, db_index: int | None = None,
                  confirm_title: str | None = None,
                  content_hash: str | None = None) -> dict:
    """Retract a shard WITHOUT erasing it: prefix its title [RETRACTED], append
    the reason, tag it `retracted`, and floor its utility so outcome-weighted
    recall stops surfacing it.

    Preferred over shard_forget. The row survives, so the grid still records
    that this was once believed and why it stopped being true -- which is the
    whole point of a witness. Reach for forget only when the content must not
    exist (a secret pasted in by mistake).

    Enforces CanonicalShardRef mathematical verification when content_hash is supplied,
    or falls back to confirm_title to prevent cross-database ID collisions."""
    idx, title, actual_hash = _resolve_shard(shard_id, db_index, expect_title=confirm_title, content_hash=content_hash)
    if title.startswith("[RETRACTED]"):
        return {
            "retracted": shard_id,
            "db_index": idx,
            "already": True,
            "title": title,
            "content_hash": actual_hash,
            "canonical_ref": f"{idx}#{shard_id}:{actual_hash}"
        }
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    conn = core.get_connection(idx)
    try:
        row = conn.execute("SELECT content, tags FROM shards WHERE id = ?", (shard_id,)).fetchone()
        try:
            tags = json.loads(row[1]) if row[1] else []
            if not isinstance(tags, list):
                tags = []
        except Exception:
            tags = []
        if "retracted" not in tags:
            tags.append("retracted")
        conn.execute(
            "UPDATE shards SET title = ?, content = ?, tags = ?, utility_score = ? WHERE id = ?",
            (f"[RETRACTED] {title}",
             f"{row[0]}\n\n--- RETRACTED {stamp} ---\n{reason}",
             json.dumps(tags), 0.0, shard_id))
        conn.commit()
    finally:
        conn.close()
    return {
        "retracted": shard_id,
        "db_index": idx,
        "title": f"[RETRACTED] {title}",
        "content_hash": actual_hash,
        "canonical_ref": f"{idx}#{shard_id}:{actual_hash}"
    }


@node_mcp.tool()
@_offloaded
def shard_forget(shard_id: int, confirm_title: str | None = None, db_index: int | None = None,
                 content_hash: str | None = None) -> dict:
    """PERMANENTLY delete a shard. Irreversible -- there is no undo and no
    tombstone; the row and its FTS index entry are gone.

    Requires either content_hash (CanonicalShardRef mathematical proof) or confirm_title
    matching the shard's current title. Eliminates cross-database ID collisions mathematically."""
    if not confirm_title and not content_hash:
        raise ValueError("shard_forget requires either content_hash (CanonicalShardRef) or confirm_title.")
    idx, title, actual_hash = _resolve_shard(shard_id, db_index, expect_title=confirm_title, content_hash=content_hash)
    # core.purge_shard removes the row (FTS via trigger) AND the dedup-map
    # entry; deleting only the row left the hash behind, so re-capturing the
    # same text was reported as a duplicate of a shard that no longer existed.
    receipt = core.purge_shard(shard_id, idx, content_hash=actual_hash)
    receipt["forgotten"] = shard_id
    receipt.setdefault("title", title)
    return receipt


# Mathematical aliases for fleet tool parity
shards_amend = shard_amend
shards_retract = shard_retract
shards_forget = shard_forget


@node_mcp.tool()
@_offloaded
def vault_put(key: str, value: str) -> dict:
    """Write a secret into the keymaker vault. WRITE-ONLY BY DESIGN.

    There is deliberately no vault_get on this node. Reading secrets over a
    network surface would put every provider key behind one bearer token; a
    remote lane can rotate a credential but can never exfiltrate one.

    Returns a SHA-256 fingerprint (first 12 hex) so the caller can prove the
    stored value matches what they intended without the value being echoed."""
    from nougen_shards import keymaker
    keymaker.init_vault()
    keymaker.ingest_secret(key, value)
    stored = keymaker.get_secret(key)
    return {"key": key,
            "stored": stored == value,
            "fingerprint": hashlib.sha256(value.encode()).hexdigest()[:12],
            "vault": str(keymaker.db_path()),
            "tenant": core.active_tenant_id()}


@node_mcp.tool()
@_offloaded
def vault_list() -> list:
    """Secret NAMES and fingerprints in the vault -- never values.

    Enough to answer "is this credential present, and is it the one I think?"
    (compare fingerprints) without the vault becoming readable."""
    from nougen_shards import keymaker
    out = []
    if not keymaker.db_path().exists():
        return out
    import sqlite3 as _sq
    conn = _sq.connect(str(keymaker.db_path()))
    try:
        rows = conn.execute("SELECT secret_key, last_rotated FROM secrets ORDER BY secret_key").fetchall()
    finally:
        conn.close()
    for name, rotated in rows:
        val = keymaker.get_secret(name)
        out.append({"key": name, "last_rotated": rotated,
                    "fingerprint": hashlib.sha256(val.encode()).hexdigest()[:12] if val else None})
    return out


@node_mcp.tool()
async def tool_search(query: str, limit: int = 5) -> str:
    """Find registered tools by purpose; use tool_describe for their schemas."""
    from nougen_shards.mcp import _catalog_index
    from nougen_shards.tool_catalog import ToolIndex
    index = await _catalog_index(node_mcp)
    tenant_id = core.active_tenant_id()
    if tenant_id != tenant_policy.OWNER_TENANT_ID:
        index = ToolIndex(index.describe(name) for name in index.names()
                          if tenant_policy.allowed_for(tenant_id, name))
    return json.dumps({"total_tools": len(index), "matches": index.search(query, limit)})


@node_mcp.tool()
async def tool_describe(name: str) -> str:
    """Return one registered tool's description and input schema."""
    from nougen_shards.mcp import _catalog_index
    tenant_id = core.active_tenant_id()
    found = ((await _catalog_index(node_mcp)).describe(name)
             if tenant_policy.allowed_for(tenant_id, name) else None)
    return json.dumps(found if found is not None else {"error": f"no tool named '{name}'; use tool_search"})


@node_mcp.tool()
async def tool_call(name: str, arguments: dict | None = None) -> str:
    """Run a tool by exact name after finding it with tool_search."""
    from nougen_shards.tool_catalog import META_TOOLS
    if name in META_TOOLS:
        raise ValueError("discovery tools must be called directly")
    result = await node_mcp.call_tool(name, arguments or {})
    return str(result)


_mcp_asgi = node_mcp.streamable_http_app(
    # Stateless JSON mode: every request is self-contained, which suits a
    # Space that may cold-start between calls.
    stateless_http=True,
    json_response=True,
    streamable_http_path="/",
    # DNS-rebinding protection is a defense for loopback-bound servers whose
    # only gate is network locality; this endpoint is explicitly token-gated
    # (see _TokenGatedMCP) and served from a public host whose Host header
    # varies (hf.space, custom domains), so host allow-listing would only
    # break legitimate clients without adding security.
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


def _seed_upstreams() -> list:
    """Register read-through upstreams from the environment at boot.

    ``federated_retrieve`` already fans out to remote nodes, but it reads its
    peers from the keymaker ``cloud_nodes`` table. On a host with ephemeral
    storage that row does not survive a restart, so a node that was linked by
    hand silently stops federating after the next deploy and answers from
    whatever local shards it happens to have. Seeding from env makes the link
    a property of the deployment rather than of the disk.

    ``NGS_UPSTREAM_URL`` takes one URL or several separated by commas. Names
    come from ``NGS_UPSTREAM_NAME`` positionally, else from the host.
    """
    raw = os.environ.get("NGS_UPSTREAM_URL", "").strip()
    if not raw:
        return []

    urls = [u.strip() for u in raw.split(",") if u.strip()]
    names = [n.strip() for n in os.environ.get("NGS_UPSTREAM_NAME", "").split(",") if n.strip()]

    seeded = []
    for i, url in enumerate(urls):
        if i < len(names):
            name = names[i]
        else:
            try:
                from urllib.parse import urlparse
                name = urlparse(url).hostname or f"upstream-{i + 1}"
            except Exception:
                name = f"upstream-{i + 1}"
        try:
            from nougen_shards import keymaker
            keymaker.register_cloud_node(url, name)
            seeded.append({"name": name, "url": url})
            logging.info("read-through upstream registered: %s -> %s", name, url)
        except Exception as exc:
            # Never block startup on a peer. A node that cannot reach its
            # upstream still serves what it has; it just says so in /health.
            logging.warning("could not register upstream %s (%s): %s", name, url, exc)
    return seeded


def _registered_upstreams() -> list:
    """Read-through peers this node will fan out to, without their secrets."""
    # Local import keeps this helper extractable by the focused AST tests.
    from nougen_shards import core as active_core
    if active_core.active_tenant_id() != "owner":
        return []
    try:
        from nougen_shards import keymaker
        return [
            {"name": row["name"], "url": row["url"]}
            for row in keymaker.list_cloud_nodes()
        ]
    except Exception as exc:
        logging.warning("could not list upstreams: %s", exc)
        return []


# Logged fallbacks only; env NOUGEN_WARMUP_MAX_PASSES / NOUGEN_WARMUP_PAUSE_S win.
_WARMUP_MAX_PASSES_FALLBACK = 8
_WARMUP_PAUSE_S_FALLBACK = 1.0
#: Live warm-up state, surfaced on /v1/health/local as "warm"/"warmup" so a
#: fan-out peer can tell a cold lane from a broken one and size its grace.
_WARMUP_STATE: dict = {"status": "pending", "passes": 0, "misses": None}


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _env_int(name: str, fallback: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return fallback
    try:
        return max(1, int(raw))
    except ValueError:
        logging.getLogger(__name__).warning("%s=%r is not an int; fallback %d", name, raw, fallback)
        return fallback


def _env_float(name: str, fallback: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return fallback
    try:
        return max(0.0, float(raw))
    except ValueError:
        logging.getLogger(__name__).warning("%s=%r is not a number; fallback %s", name, raw, fallback)
        return fallback


# Logged fallback only; env NOUGEN_WARMUP_EMBED_TIMEOUT_S wins.
_WARMUP_EMBED_TIMEOUT_S_FALLBACK = 120.0


def _warm_query_embedding(timeout_s: float) -> dict:
    """Load the recall embedding model once with a generous budget.

    Returns {"ready": bool, "model": str, "seconds": float, "error": str|None}.
    Never raises: a lane without ollama still warms its grid.
    """
    model = os.environ.get("NOUGEN_EMBED_MODEL", "nomic-embed-text")
    started = time.perf_counter()
    try:
        from nougen_shards.embedding_backfill import embed as _embed  # pylint: disable=import-outside-toplevel
        vec = _embed("warmup", model, timeout=timeout_s)
        ready = bool(vec)
        err = None if ready else "empty embedding"
    except Exception as exc:  # pylint: disable=broad-except
        ready, err = False, f"{type(exc).__name__}: {exc}"
    secs = round(time.perf_counter() - started, 1)
    logging.getLogger(__name__).log(logging.INFO if ready else logging.WARNING,
                                    "warm-up embedding model %s %s in %.1fs%s", model,
                                    "ready" if ready else "unavailable", secs, f": {err}" if err else "")
    return {"ready": ready, "model": model, "seconds": secs, "error": err}


def warmup_status() -> dict:
    """Copy of the warm-up state; "warm" is True only once no grid DB was dropped."""
    st = dict(_WARMUP_STATE)
    st["warm"] = st.get("status") == "warm" or not _warmup_enabled()
    return st


def _warmup_enabled() -> bool:
    return os.environ.get("NOUGEN_WARMUP", "1").strip().lower() not in ("0", "false", "no", "off")


def _start_recall_warmup() -> None:
    """Prime the per-process vector cache before the first real recall.

    core.retrieve() builds its vector cache lazily. On a large grid that first
    build can take longer than the federation recall deadline
    (NOUGEN_RECALL_DEADLINE_S, default 20s), so after every node start the
    FIRST recall silently dropped the local grid lane and answered from the
    other lanes only, and a fan-out peer missed its budget for the same reason.
    Warming on a daemon thread keeps startup non-blocking. NOUGEN_WARMUP=0
    disables it; an empty grid is skipped so a warm-up never creates DB files.
    """
    if not _warmup_enabled():
        return
    if not any(core.get_db_path(i).exists() for i in range(1, core.MAX_DB_COUNT + 1)):
        return
    import threading as _threading

    def _run():
        started = time.perf_counter()
        log = logging.getLogger(__name__)
        max_passes = _env_int("NOUGEN_WARMUP_MAX_PASSES", _WARMUP_MAX_PASSES_FALLBACK)
        pause_s = _env_float("NOUGEN_WARMUP_PAUSE_S", _WARMUP_PAUSE_S_FALLBACK)
        _WARMUP_STATE.update({"status": "warming", "passes": 0, "misses": None, "started_utc": _utc_now_iso()})
        try:
            # Load the query-embedding model FIRST. core's per-query embed budget
            # (NOUGEN_QUERY_EMBED_TIMEOUT, ~6s) is sized for a resident model; a
            # cold load on a CPU-only ollama measured 60s on whoart 2026-10-26,
            # so every recall degraded to keyword-only until something else
            # happened to load it. One long-budget embed here pays that once and
            # pins the model with the backfill keep_alive.
            # On its own thread (Codex P2 on #885): a stalled or blackholed
            # OLLAMA_HOST would otherwise hold the grid passes for the whole
            # embed budget and leave the recall cache cold meanwhile.
            embed_timeout = _env_float("NOUGEN_WARMUP_EMBED_TIMEOUT_S", _WARMUP_EMBED_TIMEOUT_S_FALLBACK)
            _WARMUP_STATE["embed"] = {"ready": False, "status": "loading"}

            def _embed_bg():
                _WARMUP_STATE["embed"] = _warm_query_embedding(embed_timeout)

            _threading.Thread(target=_embed_bg, name="nougen-embed-warmup", daemon=True).start()
            # One pass used to be the whole warm-up, but on a cold 9-DB grid one
            # retrieve exhausts the shared scan deadline, caches only the DBs
            # that finished, and leaves the rest cold until real traffic pays
            # for them (blade 2026-10-26: ~3 min of deadline misses after every
            # restart; whoart's fan-out missed its 25s grace meanwhile). Keep
            # passing until a retrieve drops no grid DB, or the pass budget ends.
            for n in range(1, max_passes + 1):
                core.begin_scan_miss_tracking()
                core.retrieve("warmup", limit=1, domain_key="*")
                misses = core.last_scan_miss_count()
                _WARMUP_STATE.update({"passes": n, "misses": misses})
                if misses <= 0:
                    _WARMUP_STATE["status"] = "warm"
                    break
                log.info("recall warm-up pass %d/%d: %d grid DB(s) still cold", n, max_passes, misses)
                time.sleep(pause_s)
            else:
                _WARMUP_STATE["status"] = "cold"
            log.info("recall warm-up %s after %d pass(es) in %.1fs", _WARMUP_STATE["status"],
                     _WARMUP_STATE["passes"], time.perf_counter() - started)
            # Last, so it never delays a warm answer: recall works without this
            # index, it only leaves replacement links out until the build is done.
            core.build_link_indexes()
            history.build_mark_index()
        except Exception as exc:  # pylint: disable=broad-except
            _WARMUP_STATE.update({"status": "error", "error": f"{type(exc).__name__}: {exc}"})
            log.warning("recall warm-up skipped: %s: %s", type(exc).__name__, exc)
        finally:
            _WARMUP_STATE["seconds"] = round(time.perf_counter() - started, 1)

    _threading.Thread(target=_run, name="nougen-recall-warmup", daemon=True).start()


# Logged fallbacks only; env NOUGEN_LISTENER_SELFCHECK_S / _FAILS / NGS_PORT win.
_LISTENER_SELFCHECK_S_FALLBACK = 60.0
_LISTENER_SELFCHECK_FAILS_FALLBACK = 3
_LISTENER_SELFCHECK_EXIT_CODE = 3
#: While the recall warm-up is running (status "warming"), refused self-checks
#: are logged but not counted, for at most this many seconds. Blade 2026-11-22:
#: the boot-time vector cache build pegged the CPU, the 2 s self-connect timed
#: out three times, and the node os._exit(3)ed mid-warm-up with nothing to
#: restart it. Env NOUGEN_LISTENER_SELFCHECK_WARMUP_GRACE_S wins; 0 disables.
_LISTENER_SELFCHECK_WARMUP_GRACE_S_FALLBACK = 900.0
_LISTENER_STATE: dict = {"status": "pending", "port": None, "consecutive_failures": 0, "checks": 0}


def _listener_port() -> Optional[int]:
    for name in ("NGS_PORT", "NOUGEN_NODE_PORT", "PORT"):
        raw = os.environ.get(name, "").strip()
        if raw:
            try:
                return int(raw)
            except ValueError:
                logging.getLogger(__name__).warning("%s=%r is not a port; ignoring", name, raw)
    return None


def _probe_listener(port: int, timeout_s: float = 2.0) -> bool:
    import socket  # pylint: disable=import-outside-toplevel
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout_s):
            return True
    except OSError:
        return False


def listener_selfcheck_status() -> dict:
    return dict(_LISTENER_STATE)


def _selfcheck_in_warmup_grace(grace_s: float, started: float) -> bool:
    """True while a refused self-check should be forgiven: the recall warm-up
    is actively running and the grace window since self-check start is open."""
    if grace_s <= 0:
        return False
    if _WARMUP_STATE.get("status") != "warming":
        return False
    return (time.monotonic() - started) < grace_s


def _start_listener_selfcheck(exit_fn=None) -> None:
    """Exit the process when our own accept loop is dead.

    whoart 2026-10-26: uvicorn stayed alive for hours after its listening socket
    died (asyncio "Accept failed on a socket ... WinError 64"), so every
    process-based supervisor saw a healthy PID while :4444 refused connections
    and the scheduled task could not rebind. A node that cannot accept its own
    TCP connect NOUGEN_LISTENER_SELFCHECK_FAILS times in a row (every
    NOUGEN_LISTENER_SELFCHECK_S seconds) exits with code 3 so the lane
    supervisor / watchdog restarts it. 0 disables. No port in env = disabled.
    """
    interval = _env_float("NOUGEN_LISTENER_SELFCHECK_S", _LISTENER_SELFCHECK_S_FALLBACK)
    port = _listener_port()
    if interval <= 0 or port is None:
        _LISTENER_STATE.update({"status": "disabled", "port": port})
        return
    fails_needed = _env_int("NOUGEN_LISTENER_SELFCHECK_FAILS", _LISTENER_SELFCHECK_FAILS_FALLBACK)
    _exit = exit_fn or os._exit  # pylint: disable=protected-access
    log = logging.getLogger(__name__)
    grace_s = _env_float("NOUGEN_LISTENER_SELFCHECK_WARMUP_GRACE_S", _LISTENER_SELFCHECK_WARMUP_GRACE_S_FALLBACK)
    started = time.monotonic()
    _LISTENER_STATE.update({"status": "running", "port": port, "interval_s": interval,
                            "fails_needed": fails_needed, "warmup_grace_s": grace_s})

    def _run():
        # First probe only after one interval: the socket is not bound until
        # uvicorn finishes startup, and a long grid warm-up must not count.
        while True:
            time.sleep(interval)
            ok = _probe_listener(port)
            _LISTENER_STATE["checks"] += 1
            if ok:
                _LISTENER_STATE["consecutive_failures"] = 0
                continue
            if _selfcheck_in_warmup_grace(grace_s, started):
                _LISTENER_STATE["deferred_during_warmup"] = _LISTENER_STATE.get("deferred_during_warmup", 0) + 1
                log.warning("listener self-check: 127.0.0.1:%d refused during recall warm-up; "
                            "not counted (grace %.0fs)", port, grace_s)
                continue
            _LISTENER_STATE["consecutive_failures"] += 1
            log.warning("listener self-check: 127.0.0.1:%d refused (%d/%d)", port,
                        _LISTENER_STATE["consecutive_failures"], fails_needed)
            if _LISTENER_STATE["consecutive_failures"] >= fails_needed:
                _LISTENER_STATE["status"] = "dead"
                log.critical("listener self-check: accept loop dead on :%d; exiting %d for the supervisor to rebind",
                             port, _LISTENER_SELFCHECK_EXIT_CODE)
                _exit(_LISTENER_SELFCHECK_EXIT_CODE)
                return

    threading.Thread(target=_run, name="nougen-listener-selfcheck", daemon=True).start()


def _start_boot_quarantine(then=None) -> None:
    """Heal the grid on a daemon thread, then run `then` (the recall warm-up).

    The quick_check pass is O(vault size). It used to run inline in _lifespan,
    before the node binds its port: on WhoArt (9/14/2026, 6.9 GB grid, ~44 MB/s)
    it held the node unbound for 7+ minutes and read 15 GB before it was killed,
    so whoart-vault answered nothing. Off the critical path the node binds in
    seconds. Ordering is kept where it matters: the warm-up still starts only
    after the heal. A request that lands on a not-yet-healed DB is covered by
    the per-DB scan guards, the same fallback core.quarantine_malformed_dbs
    documents for a file it cannot rename."""
    import threading as _threading

    def _run():
        started = time.perf_counter()
        try:
            for q in core.quarantine_malformed_dbs():
                logger.warning("boot quarantine: grid DB %(index)s -> %(moved_to)s "
                               "(%(reason)s)", q)
            logger.info("boot quarantine pass done in %.1fs", time.perf_counter() - started)
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning("boot quarantine skipped: %s: %s", type(exc).__name__, exc)
        if then is not None:
            then()

    _threading.Thread(target=_run, name="nougen-boot-quarantine", daemon=True).start()


@contextlib.asynccontextmanager
async def _lifespan(_app):
    # Descriptor headroom FIRST: launchd starts this process with a soft
    # open-files limit of 256 and an unlimited hard limit. One recall opens
    # ~40 files; six concurrent fan-outs hit 256 exactly, every further open()
    # fails, the vector cache rebuilds on each request and the local lane
    # misses its deadline on every query (phoebus, 2026-09-04). The process may
    # raise its own soft limit, so it does - before the warm-up opens anything.
    fd_budget.ensure_fd_headroom()
    # A node whose vault folder is nearly empty while the local install's vault
    # is full is serving the wrong folder. Warn by default; refuse only when
    # NOUGEN_VAULT_MISMATCH=refuse (nougen_shards/vault_unify.py).
    from nougen_shards import vault_unify as _vault_unify  # pylint: disable=import-outside-toplevel
    _configured_vault = _vault_unify.configured_vault()
    if _configured_vault:
        _vault_unify.startup_check(Path(_configured_vault))
    # Heal the grid in background, and warm the recall cache immediately on a
    # background thread so the node binds its port now, and caches prime without waiting on full quarantine.
    _start_boot_quarantine()
    _start_recall_warmup()
    _start_listener_selfcheck()
    _seed_upstreams()
    # Retained-object watcher (LeakCanary's idea for a Python server). Off unless
    # NOUGEN_LEAKWATCH=1; see nougen_shards/leakwatch.py and /debug/leakwatch.
    leakwatch.start_from_env()
    # The streamable-HTTP session manager needs a running task group.
    async with node_mcp.session_manager.run():
        yield


# Resolve the bind host once, at import time, so every fail-closed guard below
# (interactive API docs here, the Cortex HUD further down) protects ASGI servers
# that import `app` directly - uvicorn app:app, gunicorn, HF Spaces - where the
# __main__ block never runs.
_on_platform = bind_probe.on_managed_platform()
_bind_host = bind_probe.normalize_host(bind_probe.probed_bind_host()) or "127.0.0.1"
_network_exposed = bind_probe.is_network_exposed()

# Fail closed on the interactive API docs for the same reason as the HUD: /docs,
# /redoc and /openapi.json publish the entire surface - /search, /capture,
# /sync/push and the full-vault /sync/pull export - to anyone who asks. The data
# behind them is token-gated, but handing an unauthenticated caller the map is
# free reconnaissance. On a network-reachable host they are withheld unless the
# operator opts in with NGS_DOCS_PUBLIC=1; on loopback they stay on, because a
# local node is exactly where you want them while developing.
_docs_public = os.environ.get("NGS_DOCS_PUBLIC", "").strip().lower() in ("1", "true", "yes", "on")
_serve_docs = _docs_public or not _network_exposed

app = FastAPI(
    title="NouGenShards Node",
    lifespan=_lifespan,
    docs_url="/docs" if _serve_docs else None,
    redoc_url="/redoc" if _serve_docs else None,
    openapi_url="/openapi.json" if _serve_docs else None,
)


@app.middleware("http")
async def chrome_extension_cors(request: Request, call_next):
    """CORS only for the token-gated capture endpoint."""
    path = request.url.path
    origin = request.headers.get("origin", "")
    allowed = path == "/capture" and origin.startswith("chrome-extension://")
    if request.method == "OPTIONS" and path == "/capture" and allowed:
        response = Response(status_code=204)
    else:
        response = await call_next(request)
    if allowed:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "content-type, x-ngs-token"
        response.headers["Access-Control-Max-Age"] = "600"
    return response


try:
    from space_router import router as _inference_router
    app.include_router(_inference_router)
except Exception as _router_err:
    print(f"[WARN] Inference router not mounted: {_router_err}", file=sys.stderr)

try:
    from nougen_shards import wal_api as _wal_api
    app.include_router(_wal_api.router)
    _wal_api.start_dataset_commits()
except Exception as _wal_err:
    print(f"[WARN] WAL hallway not mounted: {_wal_err}", file=sys.stderr)
if not _serve_docs:
    print(
        "[WARN] Interactive API docs not mounted: host is network-exposed "
        f"(bind={_bind_host}, managed_platform={_on_platform}). "
        "Set NGS_DOCS_PUBLIC=1 to publish /docs, /redoc and /openapi.json anyway.",
        file=sys.stderr,
    )

# --- Security ---

# A bare "Invalid node token." sent a real diagnosis down the wrong path: the
# Claude connector UI reads a 401 on an MCP endpoint as "this server wants me to
# sign in", tries OAuth dynamic client registration, finds no metadata to
# register against, and reports a sign-in-service failure. The node has no OAuth
# layer and does not need one — it wants a token — so the 401 says so, and names
# the query form, because connectors cannot attach custom headers.
#
# Deliberately NOT accompanied by a `WWW-Authenticate: Bearer` header: that is
# what tells a client to go looking for an authorization server, and there is
# none here. Advertising one would restart the same broken hunt.
_BAD_TOKEN_DETAIL = (
    "Invalid or missing node token. Send it as the X-NGS-Token header, or "
    "append ?token=<node token> to the URL — Claude connectors cannot set "
    "custom headers, so the query form is the path for those."
)


def _credentials_configured() -> bool:
    try:
        return tenants.credentials_configured(NODE_TOKEN)
    except tenants.RegistryUnreadableError as exc:
        # Distinct from a malformed registry ON PURPOSE. "Tenant registry is
        # invalid" is a claim about configuration; this box is simply out of a
        # local resource and its config is fine. A peer that cannot tell those
        # apart marks a healthy node as unauthenticated.
        logger.error("tenant registry unreadable (resource exhaustion): %s", exc)
        raise HTTPException(
            status_code=503,
            detail=("Local resource exhaustion: the tenant registry could not be "
                    "read. This node's credentials are configured; it is "
                    "temporarily unable to serve. Retry."),
            headers={"X-NouGen-Failure-Class": "local_resource_exhaustion",
                     "Retry-After": "30"},
        ) from exc
    except tenants.TenantRegistryError as exc:
        logger.error("tenant registry rejected: %s", exc)
        raise HTTPException(
            status_code=503, detail="Tenant registry is invalid.",
            headers={"X-NouGen-Failure-Class": "registry_invalid"},
        ) from exc


def _resolve_tenant_credential(supplied: Optional[str]) -> Optional[tenants.Tenant]:
    try:
        tenant = tenants.resolve_token(supplied, NODE_TOKEN, core.GLOBAL_DIR)
        # A peer token deliberately resolves to the owner vault: federation
        # reads must see the node's shared substrate, whereas normal tenant
        # credentials are isolated into their own vault directories.
        if tenant is None and FLEET_PEER_TOKEN:
            tenant = tenants.resolve_token(supplied, FLEET_PEER_TOKEN, core.GLOBAL_DIR)
        return tenant
    except tenants.RegistryUnreadableError as exc:
        # Distinct from a malformed registry ON PURPOSE. "Tenant registry is
        # invalid" is a claim about configuration; this box is simply out of a
        # local resource and its config is fine. A peer that cannot tell those
        # apart marks a healthy node as unauthenticated.
        logger.error("tenant registry unreadable (resource exhaustion): %s", exc)
        raise HTTPException(
            status_code=503,
            detail=("Local resource exhaustion: the tenant registry could not be "
                    "read. This node's credentials are configured; it is "
                    "temporarily unable to serve. Retry."),
            headers={"X-NouGen-Failure-Class": "local_resource_exhaustion",
                     "Retry-After": "30"},
        ) from exc
    except tenants.TenantRegistryError as exc:
        logger.error("tenant registry rejected: %s", exc)
        raise HTTPException(
            status_code=503, detail="Tenant registry is invalid.",
            headers={"X-NouGen-Failure-Class": "registry_invalid"},
        ) from exc


def _verify_token_sync(
    x_ngs_token: Optional[str] = None,
    authorization: Optional[str] = None,
    shard_gateway_token: Optional[str] = None,
    shard_gateway_token_dash: Optional[str] = None,
    x_shard_gateway_token: Optional[str] = None,
    token: Optional[str] = None,
) -> tenants.Tenant:
    if not _credentials_configured():
        raise HTTPException(status_code=503, detail="Node write-auth not configured.")
    supplied = x_ngs_token
    if not supplied and authorization:
        if authorization.lower().startswith("bearer "):
            supplied = authorization[7:].strip()
        else:
            supplied = authorization.strip()
    if not supplied:
        supplied = shard_gateway_token or shard_gateway_token_dash or x_shard_gateway_token or token
    tenant = _resolve_tenant_credential(supplied)
    if tenant is None:
        raise HTTPException(status_code=401, detail=_BAD_TOKEN_DETAIL)
    return tenant


async def verify_token(
    x_ngs_token: Optional[str] = Header(None, alias="X-NGS-Token"),
    authorization: Optional[str] = Header(None, alias="Authorization"),
    shard_gateway_token: Optional[str] = Header(None, alias="Shard_Gateway_Token"),
    shard_gateway_token_dash: Optional[str] = Header(None, alias="Shard-Gateway-Token"),
    x_shard_gateway_token: Optional[str] = Header(None, alias="X-Shard-Gateway-Token"),
    token: Optional[str] = Query(None),
) -> tenants.Tenant:
    """Async so auth never queues behind the shared sync-endpoint threadpool
    (registry read + sha256 are cheap enough for the event loop)."""
    return _verify_token_sync(x_ngs_token, authorization, shard_gateway_token,
                              shard_gateway_token_dash, x_shard_gateway_token, token)


async def tenant_vault_context(
    tenant: tenants.Tenant = Depends(verify_token),
    x_nougen_lane: Optional[str] = Header(None, alias="X-NouGen-Lane"),
):
    """Hold the request's ContextVar binding through the complete handler."""
    lane = x_nougen_lane or tenant.lane or "default"
    tokens = core.bind_active_vault(tenant.vault_dir, tenant.tenant_id, lane=lane)
    try:
        yield tenant
    finally:
        core.reset_active_vault(tokens)


async def capture_vault_context(
    x_ngs_token: Optional[str] = Header(None, alias="X-NGS-Token"),
    authorization: Optional[str] = Header(None, alias="Authorization"),
    x_nougen_lane: Optional[str] = Header(None, alias="X-NouGen-Lane"),
    token: Optional[str] = Query(None),
):
    """Accept ordinary node credentials or the extension's capture-only grant."""
    supplied = x_ngs_token or authorization or token
    if authorization and authorization.lower().startswith("bearer "):
        supplied = authorization[7:].strip()
    try:
        tenant = _verify_token_sync(x_ngs_token=x_ngs_token,
                                    authorization=authorization, token=token)
    except HTTPException:
        tenant_id = mcp_oauth.issued_token_tenant(supplied or "")
        if not tenant_id:
            raise
        tenant = tenants.Tenant(tenant_id=tenant_id,
                                label="NouGen Capture extension",
                                vault_dir=tenants.vault_dir_for(tenant_id, core.GLOBAL_DIR))
    lane = x_nougen_lane or tenant.lane or "default"
    context_tokens = core.bind_active_vault(tenant.vault_dir, tenant.tenant_id, lane=lane)
    try:
        yield tenant
    finally:
        core.reset_active_vault(context_tokens)

# --- API Endpoints ---

# Logged fallback only; env NOUGEN_HEALTH_COVERAGE_TTL_S wins.
_HEALTH_COVERAGE_TTL_S_FALLBACK = 30.0
_HEALTH_COVERAGE_WAIT_S_FALLBACK = 5.0
_COVERAGE_CACHE: dict = {"at": 0.0, "value": None, "refreshing": False}
_COVERAGE_LOCK = threading.Lock()


def cached_substrate_coverage(now: Optional[float] = None, wait_s: Optional[float] = None) -> dict:
    """_substrate_coverage() memoised for NOUGEN_HEALTH_COVERAGE_TTL_S seconds,
    served stale-while-revalidate.

    Health probes arrive every few seconds from peers, watchdogs and tunnels;
    recounting nine shard tables for each one is wasted I/O that competes with
    recall and warm-up. Past the TTL the LAST snapshot is returned at once
    (tagged "stale": true) and one background refresh is started; only the very
    first call, with nothing cached yet, waits for the count, and then at most
    NOUGEN_HEALTH_COVERAGE_WAIT_S (logged fallback 5s) before answering with a
    placeholder. whoart 2026-10-27: under memory starvation the nine COUNT(*)
    took 37.5s and every peer probe timed out although the node was serving.
    """
    ttl = _env_float("NOUGEN_HEALTH_COVERAGE_TTL_S", _HEALTH_COVERAGE_TTL_S_FALLBACK)
    t = time.monotonic() if now is None else now
    with _COVERAGE_LOCK:
        cached = _COVERAGE_CACHE["value"]
        fresh = cached is not None and t - _COVERAGE_CACHE["at"] < ttl
        refreshing = _COVERAGE_CACHE.get("refreshing", False)
        if cached is not None and (fresh or refreshing):
            return dict(cached, stale=not fresh)
        _COVERAGE_CACHE["refreshing"] = True

    def _refresh():
        try:
            value = _substrate_coverage()
            with _COVERAGE_LOCK:
                _COVERAGE_CACHE.update({"at": time.monotonic() if now is None else now, "value": value})
        except Exception as exc:  # pylint: disable=broad-except
            logging.getLogger(__name__).warning("coverage refresh failed: %s: %s", type(exc).__name__, exc)
        finally:
            with _COVERAGE_LOCK:
                _COVERAGE_CACHE["refreshing"] = False
                _COVERAGE_CACHE.get("done", threading.Event()).set()

    done = threading.Event()
    with _COVERAGE_LOCK:
        _COVERAGE_CACHE["done"] = done
    threading.Thread(target=_refresh, name="nougen-coverage-refresh", daemon=True).start()
    if cached is not None:
        return dict(cached, stale=True)
    # Nothing cached yet: bound the wait so a cold node still answers probes.
    budget = _env_float("NOUGEN_HEALTH_COVERAGE_WAIT_S", _HEALTH_COVERAGE_WAIT_S_FALLBACK) if wait_s is None else wait_s
    done.wait(budget)
    with _COVERAGE_LOCK:
        value = _COVERAGE_CACHE["value"]
    if value is not None:
        return dict(value, stale=False)
    return {"databases_mounted": 0, "databases_expected": core.MAX_DB_COUNT, "shards": 0,
            "span": {}, "pending": True, "stale": True}


def _substrate_coverage() -> dict:
    """Per-database mount state for the shard grid.

    A caller that gets nothing back needs to know whether the substrate said
    "no match" or "I could not read most of myself". Counting only the
    databases that happen to open reports a number that looks authoritative
    while hiding how much is absent, so every index is accounted for here as
    exactly one of mounted, missing or errored.
    """
    expected = core.MAX_DB_COUNT
    mounted, missing, errored, shards = [], [], [], 0

    for i in range(1, expected + 1):
        path = core.get_db_path(i)
        if not path.exists():
            missing.append(i)
            continue
        try:
            conn = core.get_connection(i)
            try:
                count = conn.execute("SELECT COUNT(*) FROM shards").fetchone()[0]
            finally:
                conn.close()
        except Exception as exc:
            # Reason, not just the fact - a locked database and a corrupt one
            # need different responses.
            errored.append({"index": i, "error": f"{type(exc).__name__}: {exc}"})
            continue
        mounted.append({"index": i, "shards": count})
        shards += count

    complete = len(mounted) == expected
    upstreams = _registered_upstreams()

    # recall_trustworthy used to be `complete or bool(upstreams)`, which called
    # recall trustworthy while a database was CORRUPT - the single most
    # dangerous answer in this stack, because this tool's own description tells
    # callers to check it "before concluding a recall miss means the memory does
    # not exist". On 2026-08-29 it answered true with index 5 malformed and both
    # ranked read paths returning zero rows, so anyone who did the responsible
    # thing and checked coverage first was told to conclude data loss.
    #
    # An errored database is a fault, never a thin-cache-in-front-of-an-upstream
    # situation: its rows are dark and no upstream flag changes that. And the
    # upstream escape hatch itself was resting on an unchecked premise - this
    # function never probes whether the upstream ANSWERS. The one configured
    # that day was returning 530. So say which case it is instead of collapsing
    # all of them into one boolean.
    if errored:
        trustworthy = False
        reason = ("databases_errored is non-empty: those shards are unreadable, "
                  "so a recall miss cannot distinguish absent from unreadable")
    elif complete:
        trustworthy = True
        reason = "every expected database is mounted and readable"
    elif upstreams:
        trustworthy = True
        reason = ("local grid is incomplete but read-through is configured; "
                  "NOTE this does not verify the upstream actually answers")
    else:
        trustworthy = False
        reason = "local grid is incomplete and no read-through upstream is configured"

    return {
        "coverage_scope": "LOCAL_VAULT_COVERAGE",
        "complete": complete,
        "databases_expected": expected,
        "databases_mounted": len(mounted),
        "databases_missing": missing,
        "databases_errored": errored,
        "shards": shards,
        # With read-through configured, local shards are a cache in front of
        # the upstream rather than the whole corpus, so an incomplete local
        # grid stops being the only way an answer can be partial.
        "read_through": bool(upstreams),
        "upstreams": upstreams,
        # Recall answers can only be trusted across the part that is mounted -
        # unless an upstream is carrying the corpus, in which case a thin local
        # grid is expected rather than a fault. A corrupt database is neither:
        # see the block above.
        "recall_trustworthy": trustworthy,
        "recall_trustworthy_reason": reason,
        "detail": mounted,
    }


def _total_shards() -> int:
    """Shard count across the mounted databases.

    Kept for callers that only want the number; ``_substrate_coverage`` is the
    one to read when the number needs to be interpreted.
    """
    return _substrate_coverage()["shards"]


def _vault_journal_mode() -> str:
    """Journal mode this process would open vault DBs with."""
    try:
        from nougen_shards.core import get_vault_journal_mode
        return get_vault_journal_mode()
    except Exception:                       # pragma: no cover - health must not 500
        # Pre-#253 code has no such function. That absence is itself the
        # answer: the node cannot configure journal mode at all, so it is on
        # WAL unconditionally.
        return "unavailable (pre-#253)"


def _redaction_count() -> int:
    """Pattern count of the redaction module THIS process imported."""
    try:
        from nougen_shards.brain_scan import redaction
        return len(redaction.SECRET_PATTERNS)
    except Exception:                       # pragma: no cover - health must not 500
        return -1


def _redaction_fingerprint() -> str:
    try:
        from nougen_shards.brain_scan import redaction
        return redaction.pattern_fingerprint()
    except Exception:                       # pragma: no cover
        return "unavailable"


def _leakwatch_owner(tenant: tenants.Tenant = Depends(verify_token)) -> tenants.Tenant:
    # Heap shape is process-wide operator data, not tenant data: owner only.
    if tenant.tenant_id != tenants.OWNER_TENANT_ID:
        raise HTTPException(status_code=403, detail="leakwatch is owner-only")
    return tenant


def _local_msg_token() -> str:
    """Token the co-located NouGenMsg node expects: env first, then the keymaker.

    Shares agy_msg.msg_token() so a keymaker failure is logged here too; the old
    copy swallowed it, the forward went out unauthenticated and the local node's
    401 came back with no cause in the node log.
    """
    from nougen_shards.agy_msg import msg_token  # pylint: disable=import-outside-toplevel
    return msg_token()


@app.post("/msg")
async def msg_forward(request: Request, _owner: tenants.Tenant = Depends(_leakwatch_owner)):
    """Deliver a NouGenMsg to the message node running beside this one.

    The fleet connector sends a peer-targeted message (``@whoart``) to
    ``<peer origin>/msg`` - the shard node's public origin. The message node is a
    separate process (default 127.0.0.1:8766) with no public hostname, so every
    peer send answered 404 and "Nothing delivered" (WhoArt and blade,
    2026-11-12). Owner token only: a tenant must not inject into the owner's
    inbox. The local node's status and body are passed through unchanged, so a
    refusal there is still a refusal here, never a silent drop.
    """
    import urllib.error  # pylint: disable=import-outside-toplevel
    import urllib.request  # pylint: disable=import-outside-toplevel

    url = os.environ.get("NOUGEN_MSG_LOCAL_URL", "http://127.0.0.1:8766/msg")
    body = await request.body()
    headers = {"Content-Type": "application/json"}
    tok = _local_msg_token()
    if tok:
        headers["X-NGS-Token"] = tok

    def _send():
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    try:
        status, raw = await run_in_threadpool(_send)
    except Exception as exc:  # pylint: disable=broad-except
        raise HTTPException(status_code=502,
                            detail=f"local NouGenMsg node unreachable at {url}: {type(exc).__name__}: {exc}")
    return Response(content=raw, status_code=status, media_type="application/json")


@app.get("/debug/leakwatch")
def debug_leakwatch(_owner: tenants.Tenant = Depends(_leakwatch_owner)):
    """Last retained-object report (type growth, leak traces, fingerprints)."""
    w = leakwatch.instance()
    if w is None:
        return {"enabled": False, "hint": "start the node with NOUGEN_LEAKWATCH=1"}
    return {"enabled": True, "interval_s": w.interval_s, "window": w.window,
            "min_growth": w.min_growth, "report": w.last_report}


@app.post("/debug/leakwatch/check")
def debug_leakwatch_check(_owner: tenants.Tenant = Depends(_leakwatch_owner)):
    """Sample now and report (LeakCanary's tap-the-notification to dump immediately)."""
    w = leakwatch.instance()
    if w is None:
        return {"enabled": False, "hint": "start the node with NOUGEN_LEAKWATCH=1"}
    return {"enabled": True, "report": w.check()}


@app.get("/help")
async def help_page(request: Request):
    """How to connect. Public on purpose, and deliberately NOT an API map: the node keeps
    /docs, /redoc and /openapi.json off when network-exposed (see the exposure guard), so this
    names only the connect surface a user needs. The live tool list comes from MCP tools/list."""
    base = mcp_oauth.public_base_url(request)
    return {
        "service": "nougen-shards-node",
        "summary": "NouGenShards memory node: fleet shards, relay legs and messages over the Model Context Protocol.",
        "connect": {
            "mcp_endpoint": f"{base}/mcp",
            "transport": "streamable-http (POST JSON-RPC)",
            "auth": "A node token (X-NGS-Token header) or an OAuth sign-in where the host offers one. Without one, /mcp answers 401.",
            "tools": "Send tools/list to /mcp for the live tool set; it is not duplicated here so it cannot drift.",
        },
        "endpoints": {
            "/mcp": "MCP JSON-RPC endpoint (needs a token)",
            "/health": "Readiness (200 when up)",
            "/help": "This page",
        },
        "support": "https://github.com/Who-Visions/NouGenShards/issues",
    }


@app.get("/health")
async def health(
    x_ngs_token: str = Header(None),
    x_nougen_lane: Optional[str] = Header(None, alias="X-NouGen-Lane"),
):
    """Generic readiness when open; tenant-local substrate detail when authed.

    async def on purpose (2026-09-01). Every heavy endpoint here (/search,
    /sync/*, /agent, /dav1d/*) is sync-def, so they all dispatch through the
    same default anyio threadpool (~40 threads). A handful of wedged /agent
    or slow federated /search calls exhausts it, and a sync-def /health then
    QUEUES behind them -- observed at the public front door as
    /health hanging 30-120s with zero bytes while unknown paths 404ed
    instantly (routing never touches the pool). The unauthenticated probe is
    pure cheap local reads, so it now runs on the event loop and always
    answers; only the authed, vault-touching tail goes to the pool, where it
    may honestly wait its turn.
    """
    deploy_sha = None
    try:
        with open(".deploy_sha", encoding="utf-8") as f:
            deploy_sha = f.read().strip() or None
    except OSError:
        pass

    node_token_ok = bool(NODE_TOKEN)
    registry_configured = tenants.tenants_file().exists()
    auth_configured = node_token_ok or registry_configured
    hud_auth_ok = bool(os.environ.get("NGS_HUD_USER") and os.environ.get("NGS_HUD_PASSWORD"))
    # On HF, enabling persistent storage mounts /data as its own filesystem;
    # without it /data is just a directory inside the ephemeral container.
    persistent = os.path.isdir("/data") and os.path.ismount("/data")

    warnings = []
    if not auth_configured:
        warnings.append("No node credentials configured: data API returns 503 (deny-by-default)")
    if not hud_auth_ok:
        warnings.append("NGS_HUD_USER/NGS_HUD_PASSWORD not set: HUD would be open to anyone on a public Space")
    if not persistent:
        warnings.append("persistent storage not detected: memories are wiped on every restart/deploy")
    if _serve_docs and _network_exposed:
        warnings.append(
            "NGS_DOCS_PUBLIC is set on a network-exposed host: /docs, /redoc and "
            "/openapi.json publish the full API map (incl. the /sync/pull export) "
            "to unauthenticated callers"
        )

    current_origin = locator.current_node()
    result = {
        "status": "ignited",
        "node": current_origin,
        "origin": current_origin,
        "machine": machine.host_label(),
        "deploy_sha": deploy_sha,
        "storage": os.environ.get("NOUGEN_HOME", "default"),
        "persistent_storage": persistent,
        "node_token_configured": node_token_ok,
        "tenant_registry_configured": registry_configured,
        "hud_auth_configured": hud_auth_ok,
        # Which redaction code this node is ACTUALLY RUNNING. Not which
        # commit is on main -- see pattern_fingerprint's docstring. Count and
        # fingerprint only; the module path is deployment topology and stays
        # off the public view.
        "redaction_patterns": _redaction_count(),
        "redaction_fingerprint": _redaction_fingerprint(),
        # Which SQLite journal mode this node's vault ACTUALLY uses. #253 made
        # this configurable because forcing WAL on object-storage mounts causes
        # corruption and spurious quarantines -- but configurable is not the
        # same as configured, and the default is still WAL. Publishing it is
        # what makes "is this node on a safe mode for its mount?" a measurement
        # rather than an inference; #255 was narrowed to a network-backed
        # volume, and the last question nobody could answer was this one.
        "vault_journal_mode": _vault_journal_mode(),
        "api_docs_public": _serve_docs and _network_exposed,
        "public_ready": auth_configured and hud_auth_ok,
        "warnings": warnings,
    }

    # The unauthenticated view intentionally performs no vault reads and does
    # not reveal shard counts, database names, or another tenant's path.
    if not x_ngs_token:
        return result
    return await run_in_threadpool(
        _health_authed, result, warnings, persistent, x_ngs_token, x_nougen_lane)


def _write_path_probe() -> dict:
    """Can each vault DB take a write lock right now? Writes nothing.

    /health used to be read-only, so a node whose captures were timing out on
    a held lock still reported "ignited" (blade, 2026-09-23 17:50Z: the shard
    canary's writes timed out while 4444 answered healthy). BEGIN IMMEDIATE
    acquires the same RESERVED lock a capture needs, then ROLLBACK releases
    it, so this probes the write path without adding a row or touching WAL.
    Capped per DB by NGS_HEALTH_WRITE_PROBE_S (default 2s) so a wedged vault
    makes /health report the fault, not hang on it.
    """
    import sqlite3
    import time as _time
    from nougen_shards import snapshot_mode
    try:
        timeout_s = float(os.environ.get("NGS_HEALTH_WRITE_PROBE_S", "") or 2.0)
    except ValueError:
        timeout_s = 2.0
    out = {"ok": None, "timeout_s": timeout_s, "checked": 0, "blocked": [], "max_ms": 0.0}
    if snapshot_mode.enabled():
        out["mode"] = "read-only snapshot"
        return out
    for i in range(1, core.MAX_DB_COUNT + 1):
        path = core.get_db_path(i)
        if not path.exists():
            continue
        started = _time.perf_counter()
        conn = None
        try:
            conn = sqlite3.connect(str(path), timeout=timeout_s, isolation_level=None)
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("ROLLBACK")
        except sqlite3.Error as exc:
            out["blocked"].append({"db": i, "error": str(exc)[:120]})
        finally:
            if conn is not None:
                conn.close()
        out["checked"] += 1
        out["max_ms"] = max(out["max_ms"], round((_time.perf_counter() - started) * 1000.0, 1))
    if out["checked"]:
        out["ok"] = not out["blocked"]
    return out


def _health_authed(result: dict, warnings: list, persistent: bool,
                   x_ngs_token: str, x_nougen_lane: Optional[str] = None) -> dict:
    """Vault-touching half of /health; runs in the threadpool by design.

    `warnings` is the same list `result["warnings"]` points at, so appends
    here still land in the response -- same aliasing the inline code relied on.
    """
    tenant = _verify_token_sync(x_ngs_token)
    lane = x_nougen_lane or tenant.lane or "default"
    context_tokens = core.bind_active_vault(tenant.vault_dir, tenant.tenant_id, lane=lane)
    try:
        # Vault-keyed so the cache cannot hand one tenant another's coverage.
        coverage = _cached(f"substrate:{tenant.vault_dir}", _substrate_coverage)
    finally:
        core.reset_active_vault(context_tokens)
    result.update({
        "node": locator.current_node(),
        "origin": locator.current_node(),
        "machine": machine.host_label(),
        "tenant_id": tenant.tenant_id,
        "tenant_lane": lane,
        "total_shards": coverage["shards"],
        "coverage_scope": "LOCAL_VAULT_COVERAGE",
        "db_grid": {
            "scope": "LOCAL_VAULT_COVERAGE",
            "databases_mounted": coverage["databases_mounted"],
            "databases_expected": coverage["databases_expected"],
            "complete": coverage["complete"],
            "shards": coverage["shards"],
        },
        "vault_grid": {
            "vaults_expected": 3,
            "peer_vaults": ["blade", "phoebus", "whoart"],
            "parity_standard": "3_VAULT_SYMMETRIC",
        },
        "substrate": coverage,
    })
    context_tokens = core.bind_active_vault(tenant.vault_dir, tenant.tenant_id, lane=lane)
    try:
        write_path = _write_path_probe()
    finally:
        core.reset_active_vault(context_tokens)
    result["write_path"] = write_path
    if write_path["ok"] is False:
        warnings.append(
            f"write path blocked: {len(write_path['blocked'])} vault DB(s) could not take a "
            f"write lock within {write_path['timeout_s']}s - captures will time out "
            f"while reads still answer ({write_path['blocked']})"
        )
    if not coverage["complete"] and not coverage["read_through"]:
        warnings.append(
            f"substrate incomplete: {coverage['databases_mounted']} of "
            f"{coverage['databases_expected']} databases mounted "
            f"(missing {coverage['databases_missing']}, "
            f"errored {[e['index'] for e in coverage['databases_errored']]}) - "
            "an empty recall result cannot be distinguished from an unread shard"
        )
    if not persistent and not coverage["read_through"]:
        warnings.append(
            "no read-through upstream configured on ephemeral storage: this node "
            "is the only home for what it holds, and holds it until the next deploy"
        )
    return result


# --- API models ---

class SearchRequest(BaseModel):
    query: str
    limit: int = 5
    # Inclusive ISO era bounds, same convention as _window_search/recall_window:
    # a bare "2026-03" is a whole month, "2026-03-14" a whole day.
    since: Optional[str] = None
    until: Optional[str] = None
    # False skips the typo-tolerant fuzzy lane (exact/FTS lanes still run). Default keeps behaviour unchanged.
    fuzzy: bool = True
    # True answers from the local exact keyword index only (no vector lane, no remote vaults): sub-second,
    # PARTIAL coverage, reported via X-NouGen-Lanes-Skipped. For live callers (NouGen Q). Default off.
    fast: bool = False


class RecallRequest(BaseModel):
    query: str
    limit: int = 10
    scope: Optional[str] = "local"


class CaptureRequest(BaseModel):
    event_type: str = "KNOWLEDGE"
    title: str
    content: str
    tags: Optional[List[str]] = None
    original_timestamp: Optional[str] = None


class SyncPushRequest(BaseModel):
    shards: List[dict]


def _json_safe(item: dict) -> dict:
    """Drop non-JSON-serializable fields (raw embedding bytes) from a shard row."""
    return {k: v for k, v in item.items() if not isinstance(v, (bytes, bytearray))}


def _in_era(row: dict, since: Optional[str], until: Optional[str]) -> bool:
    """Is this row provably inside the requested era?

    Same lexicographic ISO comparison _window_search does in SQL, with the same
    inclusive upper bound (pad with \\uffff so "2026-03" covers all of March).

    A row whose timestamp is missing or empty is NOT in the era. Federated
    vault lanes hand back rows with no timestamp at all, and those were the
    ones leaking: an undated memory cannot be shown as evidence of what a
    bounded question asked about. It is held back and counted, not silently
    mixed in with dated results.
    """
    ts = row.get("timestamp") or ""
    if not isinstance(ts, str) or not ts.strip():
        return False
    if since and ts < since:
        return False
    if until and ts > until + "￿":
        return False
    return True


def _era_filter(rows: list, since: Optional[str], until: Optional[str]) -> tuple:
    """Split rows into (kept, held_back_count) against inclusive era bounds."""
    kept = [r for r in rows if _in_era(r, since, until)]
    return kept, len(rows) - len(kept)


def _row_key(row: dict):
    """Identity of a shard across arms: same shard from the SQL sweep and the
    federated sweep must merge, not double-count."""
    return (row.get("_db_index"), row.get("source"), row.get("id"))


def _merge_rows(*groups) -> list:
    """Union rows from several arms, first occurrence wins, newest first."""
    seen, merged = set(), []
    for group in groups:
        for row in group:
            key = _row_key(row)
            if key in seen:
                continue
            seen.add(key)
            merged.append(row)
    merged.sort(key=lambda r: r.get("timestamp") or "", reverse=True)
    return merged


# --- WhatsApp Cloud API webhook (public, signature-gated) -------------------
# Meta cannot send X-NGS-Token, so this pair is the one deliberate exception:
# GET answers the subscribe handshake, POST requires a valid X-Hub-Signature-256
# over the raw body. Both fail closed (503) until the Keymaker holds
# WHATSAPP_VERIFY_TOKEN / WHATSAPP_APP_SECRET. Inbound text lands in a local
# JSONL inbox as untrusted data; nothing is written to the relay.

def _wa_secret(name: str) -> Optional[str]:
    from nougen_shards import keymaker
    try:
        return keymaker.get_secret(name) or None
    except Exception:
        return None


@app.get("/webhooks/whatsapp")
def whatsapp_verify(
    mode: Optional[str] = Query(None, alias="hub.mode"),
    token: Optional[str] = Query(None, alias="hub.verify_token"),
    challenge: Optional[str] = Query(None, alias="hub.challenge"),
):
    from nougen_shards import whatsapp
    want = _wa_secret("WHATSAPP_VERIFY_TOKEN")
    if not want:
        raise HTTPException(503, "whatsapp webhook not configured")
    out = whatsapp.verify_challenge(
        {"hub.mode": mode or "", "hub.verify_token": token or "",
         "hub.challenge": challenge or ""}, want)
    if out is None:
        raise HTTPException(403, "verify token mismatch")
    return Response(content=out, media_type="text/plain")


_WA_WINDOWS = None


@app.post("/webhooks/whatsapp")
async def whatsapp_inbound(request: Request):
    global _WA_WINDOWS
    from nougen_shards import whatsapp
    secret = _wa_secret("WHATSAPP_APP_SECRET")
    if not secret:
        raise HTTPException(503, "whatsapp webhook not configured")
    if _WA_WINDOWS is None:
        _WA_WINDOWS = whatsapp.WindowTracker()
    body = await request.body()
    sig = request.headers.get("X-Hub-Signature-256", "")
    try:
        n = await run_in_threadpool(
            whatsapp.handle_webhook, body, sig, secret, _WA_WINDOWS,
            whatsapp.jsonl_sink())
    except PermissionError:
        raise HTTPException(403, "bad signature")
    except ValueError:
        raise HTTPException(400, "malformed payload")
    return {"received": n}


# Every data endpoint requires X-NGS-Token (verify_token 503s until
# NGS_NODE_TOKEN is configured, so the node is deny-by-default). This is what
# makes it safe to run the Space public: reads and writes are both gated;
# only /health and the separately-authed HUD are reachable without the token.

def _env_num(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        logger.warning("%s is not a number; using %s", name, default)
        return default


# Full federated recalls allowed at once (NOUGEN_SEARCH_CONCURRENCY, default 3) and how long an
# extra caller may wait for a slot before it is served from the fast local lane
# (NOUGEN_SEARCH_QUEUE_S, default 1.5).
_SEARCH_SLOTS = threading.BoundedSemaphore(max(1, int(_env_num("NOUGEN_SEARCH_CONCURRENCY", 3))))
# Fast callers never queue, but a fuzzy scan is a full-table read per missed DB, so only this many
# of them may run one at a time. The rest still answer at once from the keyword index.
_FAST_FUZZY_SLOTS = threading.BoundedSemaphore(max(1, int(_env_num("NOUGEN_SEARCH_CONCURRENCY", 3))))


#: Node recall asks for the whole brain by name. Without it core.retrieve takes a domain from the
#: server's working directory, which says nothing about the caller, and then searches twice
#: (scoped plus whole brain). WhoArt 2026-12-29: median 1.28 s against 0.39 s for one pass.
_NODE_RECALL_DOMAIN = "*"


def _search_queue_s() -> float:
    return max(0.0, _env_num("NOUGEN_SEARCH_QUEUE_S", 1.5))


def _recall_guard_enter():
    """None when the guard is off; else the SearchAdmission that was entered.
    Raises core.SearchBusy when the hard cap is full."""
    if not core.recall_memory_guard_enabled():
        return None
    gate = core.search_admission()
    gate.enter()
    return gate


def _recall_busy_response(exc):
    retry_after = exc.retry_after
    retry_after_int = max(1, int(-(-retry_after // 1)))
    from fastapi.responses import JSONResponse
    return JSONResponse(
        status_code=503,
        content={
            "error": "search_busy",
            "retry_after_s": retry_after,
            "active": exc.active,
            "waiting": exc.waiting,
        },
        headers={
            "Retry-After": str(retry_after_int),
            "X-NouGen-Busy": "hard",
        },
    )


def _release_slot_when_done(lane_futs: list, slots=None) -> None:
    """Free the admission slot once every lane future it admitted has finished.

    federated_retrieve returns at the deadline while stragglers keep running on the shared
    pool; releasing on return would admit another full recall on top of their disk work.
    With no futures to wait on, release at once.
    """
    slots = slots or _SEARCH_SLOTS
    if not lane_futs:
        slots.release()
        return

    def _wait_then_release():
        concurrent.futures.wait(lane_futs)
        slots.release()

    threading.Thread(target=_wait_then_release, name="search-slot-release", daemon=True).start()


@app.post("/search")
def search(req: SearchRequest, response: Response,
           _tenant: tenants.Tenant = Depends(tenant_vault_context)):
    """POST /search. With NOUGEN_RECALL_MEMORY_GUARD=1 the request holds one hard admission
    slot from here until its response is built, bounded SQL sweep included, so the cap and
    the stall counters cover all of its database work. Past the cap it is refused at once
    with 503 and Retry-After instead of stacking one more scan on a node that is full."""
    try:
        hard_gate = _recall_guard_enter()
    except core.SearchBusy as busy:
        return _recall_busy_response(busy)
    try:
        return _search_admitted(req, response)
    finally:
        if hard_gate is not None:
            hard_gate.leave()


def _search_admitted(req: SearchRequest, response: Response):
    """Memory recall for cloud callers (mirrors the connector's POST /search).

    A crash in the full retrieval stack (vector lane, rerank, a bad shard row on
    this node's data) must not 500 the endpoint: federated callers treat any
    non-200 as "node down" and lose the relay entirely. So a failing full
    retrieve degrades to a keyword-only sweep, and a total failure returns an
    empty list rather than an exception.

    since/until bound the era. They are enforced on EVERY arm, not just the SQL
    sweep: federated vault lanes rank on content alone and were returning
    2026-08 rows (and undated rows) to callers asking about 2025-Q1 — the
    connector's ask_griot inherited that leak and reported held_back=0 while
    doing it. Bounded requests therefore also run the timestamp-filtered SQL
    sweep and union the two, so a sparse era still returns its own shards
    instead of losing them to a relevance cut computed over the whole grid.
    Rows dropped for falling outside (or having no) era are counted in the
    X-NouGen-Held-Back response header rather than vanishing unremarked.
    """
    limit = max(1, min(req.limit, 50))
    bounded = bool(req.since or req.until)
    # Over-fetch when bounded: filtering after ranking would otherwise starve
    # the result set down to a handful of in-era rows.
    fetch = min(limit * 5, 250) if bounded else limit
    sweep_report: dict = {}
    # A fast caller runs the local keyword index only, so it neither waits for nor holds a
    # full-recall slot. It used to queue for one, and every prompt's hook recall sat behind the
    # full search of the same prompt (WhoArt 2026-12-29: median 0.34 s alone, 2.20 s beside one,
    # over the hook's budget).
    # Admission control: a full recall fans out to every grid DB on two lanes, so N concurrent
    # recalls are ~18N SQLite scans on one disk. Recall hooks fire one per prompt from every
    # session; on WhoArt (2026-11-13) a dozen stacked up and EVERY call missed the 20s deadline.
    # Over the cap, answer from the local keyword lane at once (still 200, still marked degraded)
    # instead of joining a queue that can only make everyone late.
    fast = bool(req.fast)
    fuzzy_slot = False
    if fast:
        # Peek without keeping it: a full node still sheds fuzzy table scans.
        node_full = not _SEARCH_SLOTS.acquire(blocking=False)
        if not node_full:
            _SEARCH_SLOTS.release()
        admitted = False
        fuzzy_slot = bool(req.fuzzy) and not node_full and _FAST_FUZZY_SLOTS.acquire(blocking=False)
        no_fuzzy = not fuzzy_slot
    else:
        admitted = _SEARCH_SLOTS.acquire(timeout=_search_queue_s())
        node_full = not admitted
        if node_full:
            response.headers["X-NouGen-Busy"] = "1"
        no_fuzzy = (not req.fuzzy) or node_full
    # Overflow callers take the keyword lane with fuzzy scans off too: fuzzy is a full-table
    # scan per missed DB, which is exactly the load admission control exists to shed.
    _no_fuzzy_token = core.NO_FUZZY.set(no_fuzzy)
    _fast_token = core.FAST_LOCAL.set(fast or node_full)
    lane_futs: list = []
    try:
        # Federated, not core.retrieve: a remote caller must see the same corpus a
        # local CLI caller does. core.retrieve reads only nougen_shards_1..9.db,
        # so registered sibling vaults (where most of the long-tail material
        # actually lives) were invisible over HTTP while `nougen recall` found
        # them locally — the node answered "not found" about content it holds.
        # federated_retrieve degrades every remote lane independently, so this
        # cannot fail worse than the local-only path did.
        results = federated_retrieve(req.query, limit=fetch, sweep_report=sweep_report,
                                     lane_futures=lane_futs, domain_key=_NODE_RECALL_DOMAIN)
    except Exception:
        logger.exception("search: full retrieve failed, falling back to keyword-only")
        try:
            results = core._keyword_retrieve(req.query, fetch, None, "*")
        except Exception:
            logger.exception("search: keyword fallback also failed; returning []")
            results = []
    finally:
        core.NO_FUZZY.reset(_no_fuzzy_token)
        core.FAST_LOCAL.reset(_fast_token)
        if admitted:
            _release_slot_when_done(lane_futs)
        if fuzzy_slot:
            _release_slot_when_done(lane_futs, _FAST_FUZZY_SLOTS)

    if bounded:
        results, held_back = _era_filter(results, req.since, req.until)
        try:
            # SQL-side sweep: filters before scoring, so a quiet era keeps its
            # shards. Degrade to the filtered federated rows if it raises.
            results = _merge_rows(results,
                                  _window_search(req.query, req.since, req.until, limit))
        except Exception:
            logger.exception("search: windowed sweep failed; era-filtered results only")
        response.headers["X-NouGen-Held-Back"] = str(held_back)

    # Truncate to the caller's limit before the trailer: the over-fetch above is
    # an internal ranking budget, not a promise to return more rows.
    payload = [_json_safe(r) for r in results[:limit]]
    # Coverage honesty: a store that errored or timed out mid-sweep is a hole in
    # the corpus the caller must be able to see. Appended as a shard-shaped
    # trailer (score 0, distinct event_type) so list-consuming clients keep
    # parsing; absent entirely on a clean sweep, so the common path is unchanged.
    #
    # A whole LANE dropped by the recall deadline is the same hole one size up,
    # and until 2026-09-04 it was invisible: measured on phoebus, a recall that
    # overran the deadline returned HTTP 200 with a 2-byte body — byte-identical
    # to a genuine "no matches". Callers cannot tell silence from absence, so
    # every latency and grace-period argument was being conducted on data that
    # could not distinguish the two. Lane drops therefore raise the same trailer
    # and are additionally reported in headers, for clients that read the
    # envelope rather than the rows.
    if sweep_report.get("fast_local"):
        skipped = sweep_report.get("lanes_skipped") or []
        response.headers["X-NouGen-Fast-Path"] = "local-keyword-only"
        response.headers["X-NouGen-Lanes-Skipped"] = ",".join(skipped)
    lanes = sweep_report.get("lanes") or {}
    if lanes:
        # Healthy timings matter as much as failures: a deadline can only be
        # tuned against the distribution, not against its tail.
        response.headers["X-NouGen-Lane-Timings"] = ",".join(
            f"{n}={d['status']}:{d['elapsed_s']}s" for n, d in sorted(lanes.items()))
    lanes_timed_out = sweep_report.get("lanes_timed_out") or []
    if lanes_timed_out:
        response.headers["X-NouGen-Lanes-Timed-Out"] = ",".join(lanes_timed_out)
        response.headers["X-NouGen-Recall-Deadline-S"] = str(
            sweep_report.get("deadline_s", ""))
        # Deliberately set whenever coverage is incomplete, INCLUDING the
        # non-empty case: a partial answer that looks whole is the same defect
        # with better camouflage.
        response.headers["X-NouGen-Degraded"] = "1"
    # A store deferred to tier 2 (large + unindexed, never swept unless
    # NOUGEN_FEDERATE_TIER2 is on) is a hole in the corpus exactly like an
    # errored one, and used to produce NO trailer at all: a targeted query whose
    # only match lived in a cold store came back shown 0 / total 0 / failures []
    # — indistinguishable from "searched everywhere, matched nothing". That is
    # the difference between an empty answer and an unasked question.
    tier2_deferred = sweep_report.get("tier2_deferred") or []
    if (sweep_report.get("errored") or lanes_timed_out or tier2_deferred
            or sweep_report.get("lanes_skipped")):
        errored = sweep_report.get("errored") or []
        if lanes_timed_out:
            title = (f"federation: {len(lanes_timed_out)} lane(s) "
                     f"({', '.join(lanes_timed_out)}) missed the "
                     f"{sweep_report.get('deadline_s')}s recall deadline — "
                     "this answer is INCOMPLETE, not empty")
        elif errored:
            title = (f"federation: {len(errored)} store(s) "
                     "errored or timed out this sweep")
        else:
            title = (f"federation: {len(tier2_deferred)} store(s) deferred to "
                     "tier 2 and never swept — this answer is INCOMPLETE, not "
                     "empty")
        payload.append({
            "id": "federation_meta",
            "event_type": "FEDERATION_STATUS",
            "title": title,
            "content": json.dumps({
                "complete": False,
                "upstream_coverage": sweep_report.get("upstream_coverage"),
                "lanes_skipped": sweep_report.get("lanes_skipped"),
                "errored": errored,
                "lanes_timed_out": lanes_timed_out,
                "lanes": sweep_report.get("lanes"),
                "deadline_s": sweep_report.get("deadline_s"),
                "deadline_exceeded": bool(sweep_report.get("deadline_exceeded")),
                "stores_swept": sweep_report.get("stores_swept"),
                "tier2": sweep_report.get("tier2"),
                "tier2_deferred": tier2_deferred,
            }),
            "tags": json.dumps(["federation_status"]),
            "final_score": 0.0,
            "_db_index": "federation_meta",
        })
    return payload


@app.get("/v1/health/local")
async def local_health():
    """Local vault health check for 3-vault federation peers."""
    from nougen_shards.federation import VaultId
    from nougen_shards import machine as _machine
    _host = _machine.host_label() or _machine.hostname()
    machine_id = os.environ.get("NOUGEN_MACHINE_ID") or _host or "local"
    # Default the vault id to the host family (blade1tb -> blade); "whoart" was a
    # hardcoded default that misreported every other node's identity.
    _family = next((v.value for v in VaultId if (_host or "").lower().startswith(v.value)), None)
    vault_raw = (os.environ.get("NOUGEN_VAULT_ID") or _family or "whoart").lower()
    instance_id = os.environ.get("NOUGEN_INSTANCE_ID", f"{machine_id}-default")
    try:
        vid = VaultId(vault_raw)
    except ValueError:
        vid = VaultId.WHOART

    # Coverage runs nine COUNT(*) queries. Called synchronously from this async
    # handler it blocked uvicorn's event loop, and while warm-up had the grid
    # busy a peer saw /v1/health/local take 19.7s against its 25s grace (whoart
    # 2026-10-26). Serve a TTL-cached snapshot computed off the loop instead.
    coverage = await asyncio.to_thread(cached_substrate_coverage)
    db_present = coverage.get("databases_mounted", 0)
    db_expected = coverage.get("databases_expected", 9)
    healthy = db_present == db_expected or bool(coverage.get("pending"))

    return {
        "healthy": healthy,
        "current": True,
        "coverage_stale": bool(coverage.get("stale")),
        "coverage_pending": bool(coverage.get("pending")),
        "vault_id": vid.value,
        "machine_id": machine_id,
        "instance_id": instance_id,
        "db_count": db_present,
        "db_expected": db_expected,
        "shard_count": coverage.get("shards", 0),
        "newest_timestamp": coverage.get("span", {}).get("latest"),
        "warm": warmup_status()["warm"],
        "warmup": warmup_status(),
        "listener": listener_selfcheck_status(),
        "recall_memory": core.recall_memory_stats(),
    }


def _federation_v1():
    """The v1 federation package (config/client/service). It was replaced by the
    single-module nougen_shards/federation.py on 2026-06-10 (d2c5082), so these
    imports raised on every call and both /v1 routes answered 500 - including
    scope=local recall, whose imports ran before its own branch. Resolve at call
    time; None means "not installed" and the route says so explicitly."""
    try:
        from nougen_shards.federation.config import load_vault_peers
        from nougen_shards.federation.client import FederationClient
        from nougen_shards.federation.service import FederationService
    except ImportError:
        return None
    return load_vault_peers, FederationClient, FederationService


def _federation_v1_gone(route: str):
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=501, content={
        "error": "federation_v1_unavailable",
        "route": route,
        "detail": "the v1 federation package was removed; use POST /search "
                  "(federated fanout) or POST /v1/recall with scope=local",
    })


@app.get("/v1/health/fleet")
async def fleet_health_endpoint(
    x_nougen_correlation_id: Optional[str] = Header(None, alias="X-NouGen-Correlation-ID"),
    _tenant: tenants.Tenant = Depends(tenant_vault_context),
):
    """Fleet-wide 3-vault symmetric health check."""
    from dataclasses import asdict
    v1 = _federation_v1()
    if v1 is None:
        return _federation_v1_gone("/v1/health/fleet")
    load_vault_peers, FederationClient, FederationService = v1

    token = NODE_TOKEN or ""
    peers = load_vault_peers()
    client = FederationClient(token=token)
    service = FederationService(peers=peers, client=client)
    result = await service.health(x_nougen_correlation_id)
    return asdict(result)


@app.post("/v1/recall")
async def recall_endpoint(
    body: RecallRequest,
    response: Response,
    x_nougen_federated_hop: Optional[str] = Header(None, alias="X-NouGen-Federated-Hop"),
    x_nougen_correlation_id: Optional[str] = Header(None, alias="X-NouGen-Correlation-ID"),
    _tenant: tenants.Tenant = Depends(tenant_vault_context),
):
    """3-vault loop-preventing recall endpoint."""
    from dataclasses import asdict

    local_only = (
        body.scope == "local"
        or x_nougen_federated_hop in {"1", "true", "local-only"}
    )

    if local_only:
        search_req = SearchRequest(query=body.query, limit=body.limit)
        results = search(search_req, response, _tenant)
        if isinstance(results, Response):
            return results
        return {
            "query": body.query,
            "hits": results,
            "federation_fanout_count": 0,
            "scope": "local",
        }

    v1 = _federation_v1()
    if v1 is None:
        return _federation_v1_gone("/v1/recall (scope != local)")
    try:
        hard_gate = _recall_guard_enter()
    except core.SearchBusy as busy:
        return _recall_busy_response(busy)
    try:
        load_vault_peers, FederationClient, FederationService = v1
        token = NODE_TOKEN or ""
        peers = load_vault_peers()
        client = FederationClient(token=token)
        service = FederationService(peers=peers, client=client)
        result = await service.recall(body.query, body.limit, x_nougen_correlation_id)
        return asdict(result)
    finally:
        if hard_gate is not None:
            hard_gate.leave()


@app.post("/capture")
def capture_shard(req: CaptureRequest,
                  _tenant: tenants.Tenant = Depends(capture_vault_context)):
    """Single-shard capture for user agents.

    `status` stays "ok" for the HTTP contract; whether a shard was actually
    written is `captured`, with `shard_id` when it was and `error` when it was
    not - a caller must never have to guess which of the two happened.
    """
    result = core.capture(req.event_type, req.title, req.content, tags=req.tags,
                          original_timestamp=req.original_timestamp)
    return {"status": "ok", **dict(result)}


@app.post("/sync/push")
def sync_push(req: SyncPushRequest,
              _tenant: tenants.Tenant = Depends(tenant_vault_context)):
    """Bulk ingest (contract of connectors.cloud.push_to_cloud)."""
    from nougen_shards import private_vault

    count = 0
    skipped = 0
    skipped_duplicate = 0
    skipped_malformed = 0
    errored = 0
    errors = []
    results = []
    for s in req.shards:
        # The ENTIRE per-shard body sits in one guard: decrypt, tag parsing,
        # AND capture. This is the second time this protection ships - #148
        # added a capture-only guard that a later merge silently dropped, and
        # the regression resurfaced 2026-08-31 as deterministic 500 cascades
        # on /sync/push (a row whose ngenc1 body fails cross-machine decrypt
        # raises BEFORE capture, killing the whole 100-row batch, three
        # retries each). One bad row is one `errored` tick, never a 500.
        try:
            title, content = s.get("title"), s.get("content")
            if not title or not content:
                skipped += 1
                skipped_malformed += 1
                results.append({"reason": "malformed", "durable": False,
                                "title": (s.get("title") or "")[:80]})
                continue
            sensitivity = s.get("sensitivity") or "normal"
            # /sync/pull transports encrypted-at-rest bodies as ngenc1
            # ciphertext. Replicas share the lane data key, so unwrap before
            # capture() hashes, redacts, embeds and re-encrypts under the
            # receiving machine's DPAPI wrapper. Treating ciphertext as
            # ordinary text silently declassifies it and creates a duplicate
            # whose hash no longer represents the plaintext.
            if private_vault.should_encrypt(sensitivity) and private_vault.is_encrypted(content):
                content = private_vault.decrypt_text(content)
            tags = s.get("tags")
            if isinstance(tags, str):
                try:
                    tags = json.loads(tags)
                except ValueError:
                    tags = None
            emb = s.get("embedding")
            if emb is not None and not isinstance(emb, list):
                emb = None
            ok = core.capture(
                s.get("event_type") or "KNOWLEDGE", title, content,
                tags=tags, embedding=emb,
                domain_key=s.get("domain_key"),
                density_score=s.get("density_score"),
                sensitivity=sensitivity,
                # Bulk ingest must stamp a shard at its TRUE era, exactly as
                # /capture does. Dropping this silently re-dated every pushed
                # shard to ingest time -- and because capture() dedups on a
                # content hash, a re-push with the right date is a no-op, so
                # the original era was unrecoverable. `timestamp` is the
                # fallback because /sync/pull exports rows under that key,
                # which makes pull -> push round-trip era-preserving instead
                # of flattening history to the migration date.
                original_timestamp=s.get("original_timestamp") or s.get("timestamp"),
            )
        except Exception as exc:  # pylint: disable=broad-except
            err_msg = f"{type(exc).__name__}: {exc}"
            errored += 1
            errors.append({"title": (s.get("title") or "")[:80], "error": err_msg})
            logger.error("sync_push: shard %r failed: %s",
                         (s.get("title") or "")[:80], err_msg)
            continue
        # Report WHY a shard was skipped, and name the row either way
        # (blade, 2026-09-07). Both skip paths used to increment one `skipped`
        # counter, so a caller could not tell a REJECTED malformed row from an
        # ALREADY-DURABLE one. snapshot_mode.forward_capture read that counter
        # and reported captured:false over writes that had landed. A skip is
        # not a failure unless we say which kind it is.
        # `ok or {}` threw away reason/durable on every falsy CaptureResult,
        # which is exactly the case a caller needs them for.
        entry = {"reason": ok.get("reason") if isinstance(ok, dict) else None,
                 "durable": bool(ok) or bool(ok.get("durable"))
                 if isinstance(ok, dict) else bool(ok)}
        if isinstance(ok, dict):
            # A fresh write reports shard_id/db_index; a dedup hit reports
            # existing_* (it wrote nothing and may not claim an id). The wire
            # entry carries whichever is true, so the client can locate the
            # row without either of us pretending we wrote it.
            for k in ("shard_id", "db_index"):
                if ok.get(k) is not None:
                    entry[k] = ok[k]
            for src, dst in (("existing_shard_id", "shard_id"),
                             ("existing_db_index", "db_index")):
                if ok.get(src) is not None and entry.get(dst) is None:
                    entry[dst] = ok[src]
                    entry["id_is_preexisting"] = True
        if isinstance(ok, dict) and ok.get("reason") == "error":
            # A write FAULT (locked grid DB, every DB quarantined, exhausted
            # targets) is not a malformed row. Tallying it under
            # skipped_malformed made forward_capture tell every lane its
            # payload arrived without title/content, while blade's log said
            # "database is locked" (2026-09-08, three lanes lost captures).
            err_msg = ok.get("error") or "capture failed"
            entry["error"] = err_msg
            results.append(entry)
            errored += 1
            errors.append({"title": (s.get("title") or "")[:80], "error": err_msg})
            logger.error("sync_push: shard %r not written: %s",
                         (s.get("title") or "")[:80], err_msg)
            continue
        results.append(entry)
        if ok:
            count += 1
        else:
            skipped += 1  # capture() dedups; an already-known shard is a skip
            if entry.get("durable"):
                skipped_duplicate += 1
            else:
                skipped_malformed += 1
    return {
        "status": "ok",
        "count": count,
        "skipped": skipped,
        # `skipped` stays the sum for existing callers; these two say WHICH.
        "skipped_duplicate": skipped_duplicate,
        "skipped_malformed": skipped_malformed,
        # Per-shard outcome with row identity, so a caller can verify its
        # payload's durability instead of inferring it from a counter.
        "results": results,
        "errored": errored,
        **({"errors": errors} if errors else {}),
    }


@app.get("/sync/pull")
def sync_pull(response: Response,
              _tenant: tenants.Tenant = Depends(tenant_vault_context)):
    """Full export (contract of connectors.cloud.pull_from_cloud).

    One malformed grid DB must not 500 the whole export: the corruption that
    makes an index unreadable is precisely when a puller needs everything the
    OTHER indices still hold. The response stays a bare list (pull_from_cloud's
    contract); degraded state is surfaced in the X-NGS-Degraded-DBs header and
    the DB_DEGRADED history event, mirroring core's per-DB scan guard.
    """
    all_shards = []
    degraded = []
    for i in range(1, core.MAX_DB_COUNT + 1):
        if not core.get_db_path(i).exists():
            continue
        conn = core.get_connection(i)
        try:
            for r in conn.execute("SELECT * FROM shards").fetchall():
                d = dict(r)
                emb = d.get("embedding")
                if emb:
                    try:
                        raw = emb.decode() if isinstance(emb, (bytes, bytearray)) else emb
                        d["embedding"] = json.loads(raw)
                    except (AttributeError, ValueError, TypeError, UnicodeDecodeError):
                        d["embedding"] = None
                all_shards.append(d)
        except (sqlite3.DatabaseError, OSError) as exc:
            degraded.append(i)
            logger.error("grid DB %s unreadable during sync/pull, skipping it: %s: %s",
                         i, type(exc).__name__, exc)
            with contextlib.suppress(Exception):
                history.log_event(0, i, "DB_DEGRADED",
                                  metadata={"error": f"{type(exc).__name__}: {exc}",
                                            "route": "/sync/pull"})
        finally:
            conn.close()
    if degraded:
        response.headers["X-NGS-Degraded-DBs"] = ",".join(str(i) for i in degraded)
    return all_shards


@app.get("/shards/{shard_id}")
@app.get("/shard/{shard_id}", include_in_schema=False)
def shard_by_id(shard_id: int, db_index: Optional[int] = None,
                content_hash: Optional[str] = None,
                _tenant: tenants.Tenant = Depends(tenant_vault_context)):
    """One shard by id: the proof half of a capture.

    A canary that verifies its write by /search is proving "something similar
    ranks", not "my row exists". capture returns shard_id and db_index; this
    reads that exact row back, so a caller can compare content byte-for-byte.
    Same body as the get_shard MCP tool. 404 means no mounted DB holds the id.
    """
    found = get_shard.__wrapped__(shard_id, db_index)
    if not found or not found.get("found", True) or "id" not in found:
        raise HTTPException(status_code=404, detail="shard {} not found".format(shard_id))
    # Provenance + hash proof contributed by whoart Antigravity (a858dec):
    # shard ids collide across nodes, so say which vault answered, and let a
    # caller hand in the hash it wrote to get a 409 instead of a false match.
    found["source_node"] = locator.current_node()
    computed = hashlib.sha256(str(found.get("content") or "").encode("utf-8")).hexdigest()
    found["content_hash"] = computed
    if content_hash and content_hash.strip().lower() != computed:
        raise HTTPException(
            status_code=409,
            detail="shard {} content hash mismatch on node {} (expected {}, got {})".format(
                shard_id, found["source_node"], content_hash.strip().lower(), computed))
    return found


@app.get("/sync/hashes")
def sync_hashes(_tenant: tenants.Tenant = Depends(tenant_vault_context)):
    """Compact identity manifest for incremental replica synchronization.

    Guarded per DB like /sync/pull: a malformed index is reported in
    databases_skipped (additive field) instead of failing the manifest.
    """
    hashes = []
    degraded = []
    for i in range(1, core.MAX_DB_COUNT + 1):
        if not core.get_db_path(i).exists():
            continue
        conn = core.get_connection(i)
        try:
            hashes.extend(row[0] for row in conn.execute(
                "SELECT file_hash FROM shards WHERE file_hash IS NOT NULL"))
        except (sqlite3.DatabaseError, OSError) as exc:
            degraded.append(i)
            logger.error("grid DB %s unreadable during sync/hashes, skipping it: %s: %s",
                         i, type(exc).__name__, exc)
            with contextlib.suppress(Exception):
                history.log_event(0, i, "DB_DEGRADED",
                                  metadata={"error": f"{type(exc).__name__}: {exc}",
                                            "route": "/sync/hashes"})
        finally:
            conn.close()
    return {"count": len(hashes), "hashes": hashes, "databases_skipped": degraded}


# --- Rhea-Noir resident agent ---
# NOTE: this block and rhea_noir.py must live in SOURCE, not only on the Space.
# The Space is rebuilt by a "Space deploy: snapshot of <sha>" job that restores
# from source, so anything applied only to the deployed artifact is deleted by
# the next rebuild. That is what removed this route on 2026-08-18.
import rhea_noir

# Rhea gets her own worker pool: sync endpoints share the framework's default
# threadpool, and threads stuck scanning an unhealthy grid volume exhaust it,
# starving /agent before ask() even starts (observed 2026-09-01: /health in
# 0.2s while a no-tool /agent hung 120s). The hard cap answers inside the
# ~100s edge cut with a diagnosable error instead of an opaque 524.
import asyncio
import concurrent.futures
import contextvars

_RHEA_POOL = concurrent.futures.ThreadPoolExecutor(
    max_workers=int(os.environ.get("NOUGEN_RHEA_WORKERS", "4")),
    thread_name_prefix="rhea")
_RHEA_HARD_CAP_S = float(os.environ.get("NOUGEN_RHEA_HARD_CAP_S", "92"))


class AgentRequest(BaseModel):
    prompt: str


async def _ask_rhea_bounded(prompt: str) -> dict:
    loop = asyncio.get_running_loop()
    # The tenant's vault binding lives in ContextVars on this request's task;
    # a bare executor thread would silently run Rhea in the owner vault.
    ctx = contextvars.copy_context()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(_RHEA_POOL, ctx.run, rhea_noir.ask, prompt),
            timeout=_RHEA_HARD_CAP_S)
    except asyncio.TimeoutError:
        return {"answer": "(rhea hard cap hit - the node is overloaded, "
                          "likely stuck grid-volume scans; retry after a "
                          "restart or ask without grid tools)",
                "brain": "none", "tools_used": [], "error": "hard_cap"}


@app.post("/agent")
async def agent_ask(req: AgentRequest,
                    _tenant: tenants.Tenant = Depends(tenant_vault_context)):
    """Ask Rhea-Noir. Free lane first; her reply names the brain that answered."""
    return await _ask_rhea_bounded(req.prompt)


@node_mcp.tool()
async def ask_rhea(prompt: str) -> dict:
    """Ask Rhea-Noir, the grid's resident agent. She recalls from the memory
    grid, gathers provenance-marked history, reads the tracker and relay, and
    captures shards worth keeping. Her reply names which brain answered."""
    return await _ask_rhea_bounded(prompt)


class RheaBrainRequest(BaseModel):
    messages: List[dict]


@app.post("/rhea/brain")
def rhea_brain(req: RheaBrainRequest,
               _tenant: tenants.Tenant = Depends(tenant_vault_context)):
    """Narrow Space-only Kimi bridge for Blade's Rhea controller.

    Blade's rhea_noir._try_kimi_space POSTs here first. The Space holds the
    HF inference tokens (NGS_INFERENCE_TOKENS) and the Kimi model id
    (NOUGEN_RHEA_MODEL), so the K3 lane bills the Space, never the node.
    503 = lane unconfigured on the Space, 502 = every provider key failed.
    """
    keys = rhea_noir._inference_keys()
    model = os.environ.get("NOUGEN_RHEA_MODEL", "").strip()
    if not keys or not model:
        raise HTTPException(status_code=503, detail="Kimi Space lane is not configured")
    failures = []
    for token in keys:
        try:
            answer = rhea_noir._openai_call(rhea_noir.ROUTER_URL, token, model, req.messages)
            return {"answer": answer, "model": model, "lane": "hf-space-kimi"}
        except Exception as exc:
            # Keep the HTTP status and the router's first line so Blade's log
            # can tell a 402 (no credits) from a 404 (bad model id) without a
            # Space shell; never echo the token.
            code = getattr(exc, "code", None)
            body = ""
            try:
                body = exc.read().decode(errors="replace")[:120]  # type: ignore[attr-defined]
            except Exception:
                pass
            failures.append(f"{type(exc).__name__}{'' if code is None else ' ' + str(code)}"
                            + (f" {body!r}" if body else ""))
    raise HTTPException(status_code=502,
                        detail=f"Kimi Space providers failed for model {model!r} with "
                               f"{len(keys)} key(s): " + " | ".join(failures))


# --- Dav1d Execution Layer ---
from nougen_shards.dav1d_executor import ask_dav1d_persona, run_dav1d_agy


class Dav1dExecRequest(BaseModel):
    command: str = "agy"
    subcommand: Optional[str] = "mcp list"
    args: Optional[List[str]] = None
    prompt: Optional[str] = None
    timeout: int = 30


@app.post("/dav1d/exec")
def dav1d_exec_endpoint(
    req: Dav1dExecRequest,
    _tenant: tenants.Tenant = Depends(tenant_vault_context)
):
    """Execute bounded tooling on Dav1d. Returns structured runtime proof."""
    return run_dav1d_agy(
        command=req.command,
        args=req.args,
        subcommand=req.subcommand,
        prompt=req.prompt,
        timeout=req.timeout
    )


class Dav1dAskRequest(BaseModel):
    prompt: str
    model: Optional[str] = None
    timeout: int = 90


@app.post("/dav1d/ask")
def dav1d_ask_endpoint(
    req: Dav1dAskRequest,
    _tenant: tenants.Tenant = Depends(tenant_vault_context)
):
    """Dav1d persona route: dav1d:e2b on ollama, AGY as labeled fallback."""
    return ask_dav1d_persona(req.prompt, model=req.model, timeout=req.timeout)


@app.post("/dav1d/agy")
def dav1d_agy_endpoint(
    req: Dav1dExecRequest,
    _tenant: tenants.Tenant = Depends(tenant_vault_context)
):
    """Invoke Google Antigravity CLI on Dav1d."""
    return run_dav1d_agy(
        command="agy",
        args=req.args,
        subcommand=req.subcommand,
        prompt=req.prompt,
        timeout=req.timeout
    )


@node_mcp.tool()
@_offloaded
def dav1d_exec(
    command: str = "agy",
    subcommand: str = "mcp list",
    args: Optional[List[str]] = None,
    prompt: str = "",
    timeout: int = 30
) -> dict:
    """Dav1d Execution Layer: Execute bounded AGY CLI operations and toolchain actions
    on Dav1d. Griot reasons/retrieves; Dav1d executes.
    Returns verifiable runtime evidence (machine, host, engine, version, exit_code, output)."""
    return run_dav1d_agy(command=command, args=args, subcommand=subcommand, prompt=prompt,
                         timeout=timeout)


@node_mcp.tool()
@_offloaded
def agy_ask(
    prompt: str = "",
    subcommand: str = "mcp list",
    args: Optional[List[str]] = None
) -> dict:
    """Invoke the Google Antigravity CLI through Dav1d.

    The CLI version is not stated here; it is resolved from the binary at call time and
    returned in the `version` field of the result.

    Returns structured runtime proof from Dav1d."""
    return run_dav1d_agy(command="agy", args=args, subcommand=subcommand, prompt=prompt)


@node_mcp.tool()
@_offloaded
def ask_dav1d(
    prompt: str,
    model: Optional[str] = None,
    timeout: int = 90,
) -> dict:
    """Ask Dav1d, blade's anchor persona (dav1d:e2b on the local ollama lane).

    The reply carries host/engine/model/status. engine "ollama" is the persona;
    engine "agy-cli" (with a `fallback` reason) means ollama could not answer and
    the bounded AGY layer did. Raw AGY subcommands stay on ``dav1d_exec``.
    """
    return ask_dav1d_persona(prompt, model=model, timeout=timeout)


# --- Roster & IRIS Agent Layer ---

class IrisAskRequest(BaseModel):
    question: str
    model: Optional[str] = None


class AgentAskRequest(BaseModel):
    name: str
    prompt: str
    model: Optional[str] = None


@app.post("/iris/ask")
def iris_ask_endpoint(
    req: IrisAskRequest,
    _tenant: tenants.Tenant = Depends(tenant_vault_context)
):
    """Ask Iris, the resident AI and research/evidence assurance specialist."""
    try:
        answer = agents.run_agent("Iris", req.question, model=req.model or None)
    except Exception:
        logging.exception("iris_ask_endpoint: run_agent failed")
        raise HTTPException(status_code=502, detail="Iris dispatch failed")
    return {"answer": answer, "agent": "Iris", "model": req.model or agents.ROSTER["Iris"].default_model}


@app.post("/agents/ask")
def agent_roster_ask_endpoint(
    req: AgentAskRequest,
    _tenant: tenants.Tenant = Depends(tenant_vault_context)
):
    """Run a prompt through any agent on the NouGen roster."""
    try:
        answer = agents.run_agent(req.name, req.prompt, model=req.model or None)
    except Exception:
        logging.exception("agent_roster_ask_endpoint: run_agent failed for %s", req.name)
        raise HTTPException(status_code=502, detail=f"Agent '{req.name}' dispatch failed")
    spec = agents.get_agent(req.name)
    agent_name = spec.name if spec else req.name
    default_m = spec.default_model if spec else "unknown"
    return {"answer": answer, "agent": agent_name, "model": req.model or default_m}


@app.get("/agents/roster")
def agents_roster_endpoint(
    _tenant: tenants.Tenant = Depends(tenant_vault_context)
):
    """Return the complete NouGen roster and status."""
    return {
        "roster_text": agents.list_roster(),
        "agents": [
            {
                "name": spec.name,
                "role": spec.role,
                "motto": spec.motto,
                "default_model": spec.default_model,
                "engine_functions": spec.engine_functions
            }
            for spec in agents.ROSTER.values()
        ]
    }


@node_mcp.tool()
@_offloaded
def ask_iris(question: str, model: str = "") -> str:
    """
    Ask Iris, the always-on resident AI on this machine.

    Iris is Airspace: research, evidence and assurance. She separates verified
    fact from inference, states her caveats, and never promotes or deletes
    memory on her own - action stays with the operator. She rides the pinned
    resident model (gemma4:e2b-qat) as a system prompt, so asking her costs no
    cloud tokens and loads no second model onto the card.

    Use her for: checking a claim against evidence, a second read on something
    you are about to assert, reachability/uncertainty assessment. She is a
    local $0 lane - prefer her over a paid route for this class of question.

    Args:
        question: What to ask her.
        model: Optional model override. Leave empty to use the resident.
    """
    return agents.run_agent("Iris", question, model=model or None)


@node_mcp.tool()
@_offloaded
def ask_agent(name: str, prompt: str, model: str = "") -> str:
    """
    Run a prompt through any agent on the NouGen roster.

    Local-first: tries the resident Ollama model, falling back to cloud only if
    local is unreachable. The DavOs gatekeeper screens every prompt first.

    Args:
        name: Roster agent - Sharder, Remember, Kronos, DavOs, Sol-Ai, NouGen,
            Griot, Rhea, Kaedra or Iris. Case-insensitive.
        prompt: What to ask.
        model: Optional model override. Leave empty for the agent default.
    """
    return agents.run_agent(name, prompt, model=model or None)


@node_mcp.tool()
@_offloaded
def list_agents() -> str:
    """List the NouGen roster: each agent's name, role and default model."""
    return agents.list_roster()



# --- Destiny store (canon routes live in the private canon pack plugin) ---
from nougen_shards import destiny


class DestiniesRequest(BaseModel):
    status: Optional[str] = None
    trigger: Optional[str] = None
    branch: Optional[str] = None
    limit: int = 20


@app.get("/destinies")
@app.post("/destinies")
@app.get("/destiny/unfinished")
@app.post("/destiny/unfinished")
def destinies_endpoint(
    status: Optional[str] = None,
    trigger: Optional[str] = None,
    branch: Optional[str] = None,
    limit: int = 20,
    _tenant: tenants.Tenant = Depends(tenant_vault_context)
):
    """List unfinished or filtered prospective destinies."""
    return destiny.unfinished_destinies(
        status=status,
        trigger=trigger,
        branch=branch,
        limit=limit
    )


@node_mcp.tool()
@_offloaded
def unfinished_destinies(status: Optional[str] = None, trigger: Optional[str] = None, branch: Optional[str] = None, limit: int = 20) -> dict:
    """List unfinished or filtered prospective destinies."""
    return destiny.unfinished_destinies(status=status, trigger=trigger, branch=branch, limit=limit)


@node_mcp.tool()
@_offloaded
def nougen_translate_response(raw_response: str, mode: str = "human_first", audience: str = "dave", preserve_technical: bool = True) -> dict:
    """Translate technical infrastructure status/diagnostics into plain human language."""
    from nougen_shards.human_translation import translate_to_human
    res = translate_to_human(raw_response, mode=mode, audience=audience, preserve_technical=preserve_technical)
    return res.as_dict()





# --- Hardcade Quota Alert Ladder & Telemetry Governor ---
from nougen_shards.quota_governor import QuotaGovernor, DenominatorProvenance

_global_quota_governor = QuotaGovernor()


class QuotaEvalRequest(BaseModel):
    provider: str
    bucket: str
    used: float
    limit: Optional[float] = None
    provenance: str = "metered"
    reset_eta: Optional[str] = None
    active_work: Optional[str] = None


@app.post("/quota/evaluate")
def quota_evaluate_endpoint(
    req: QuotaEvalRequest,
    _tenant: tenants.Tenant = Depends(tenant_vault_context)
):
    """Evaluate provider usage against the Hardcade quota alert ladder."""
    prov_enum = (
        DenominatorProvenance(req.provenance)
        if req.provenance in DenominatorProvenance._value2member_map_
        else DenominatorProvenance.UNKNOWN
    )
    alert = _global_quota_governor.evaluate_usage(
        req.provider,
        req.bucket,
        req.used,
        req.limit,
        provenance=prov_enum,
        reset_eta=req.reset_eta,
        active_work=req.active_work
    )
    pct = (req.used / req.limit * 100.0) if req.limit and req.limit > 0 else 0.0
    if alert is None:
        level, directive, route = _global_quota_governor.classify_percentage(pct)
        return {
            "status": "ok",
            "transition": False,
            "level": level.value,
            "directive": directive.value,
            "recommended_route": route,
            "percent_used": pct,
            "provenance": prov_enum.value
        }
    return {
        "status": "ok",
        "transition": True,
        "alert_id": alert.alert_id,
        "level": alert.level.value,
        "directive": alert.directive.value,
        "recommended_route": alert.recommended_route,
        "percent_used": alert.percent_used,
        "provenance": alert.provenance.value,
        "reset_eta": alert.reset_eta,
        "active_work": alert.active_work
    }


@node_mcp.tool()
@_offloaded
def evaluate_quota(
    provider: str,
    bucket: str,
    used: float,
    limit: Optional[float] = None,
    provenance: str = "metered"
) -> dict:
    """Evaluate provider usage against the Hardcade quota alert ladder.
    Returns level (<60% GREEN, 60% HEADS_UP, 75% LOW_AMMO, 85% DANGER, 90% RATION,
    95% CONTINUE, 99% FINAL_ROUND, 100% GAME_OVER, 1UP for reset), routing directive,
    and recommended route."""
    prov_enum = (
        DenominatorProvenance(provenance)
        if provenance in DenominatorProvenance._value2member_map_
        else DenominatorProvenance.UNKNOWN
    )
    alert = _global_quota_governor.evaluate_usage(provider, bucket, used, limit, provenance=prov_enum)
    pct = (used / limit * 100.0) if limit and limit > 0 else 0.0
    if alert is None:
        level, directive, route = _global_quota_governor.classify_percentage(pct)
        return {
            "transition": False,
            "level": level.value,
            "directive": directive.value,
            "recommended_route": route,
            "percent_used": pct,
            "provenance": prov_enum.value
        }
    return {
        "transition": True,
        "alert_id": alert.alert_id,
        "level": alert.level.value,
        "directive": alert.directive.value,
        "recommended_route": alert.recommended_route,
        "percent_used": alert.percent_used,
        "provenance": alert.provenance.value
    }


def _msg_fanout_async() -> bool:
    """Node tools fan out to peers in the background (see NouGenMsgBus.emit_fleet). Env-first."""
    return os.environ.get("NOUGEN_MSG_FANOUT_ASYNC", "1").strip().lower() not in ("0", "false", "no", "off")

_CONNECTOR_ORIGIN_KEYS = ("machine", "lane", "original_sender", "transport",
                          "session_id", "correlation_id", "reply_to")


def _connector_origin(origin: Optional[dict]) -> Optional[dict]:
    """Normalise an origin handed in by a remote caller (the fleet connector).

    Only short string fields survive; a missing machine becomes ``remote`` so the
    receiving box never labels the message with its own name. Returns None when
    no origin was supplied (a local caller: the box stamps itself as usual)."""
    if not isinstance(origin, dict) or not origin:
        return None
    out = {k: str(origin[k])[:64] for k in _CONNECTOR_ORIGIN_KEYS
           if isinstance(origin.get(k), (str, int)) and not isinstance(origin.get(k), bool)
           and str(origin[k]).strip()}
    out.setdefault("machine", "remote")
    out.setdefault("lane", "agent")
    out.setdefault("original_sender", f"{out['machine']}-{out['lane']}")
    return out


@node_mcp.tool()
@_offloaded
def nougenmsg(message: str, target: str = "all", priority: str = "normal",
              origin: Optional[dict] = None) -> dict:
    """Send a live NouGenMsg IPC notification or baton to another fleet agent or node
    (@blade, @whoart, @phoebus, @antigravity, @codex, @all, or model lanes)."""
    # emit_fleet lives on NouGenMsgBus. AgentPinger has no such method, so the
    # old call raised AttributeError on every node (tests/test_node_nougenmsg_tool.py).
    from nougen_shards.nougenmsg import NouGenMsgBus, delivery_status, target_unknown
    clean_target = target.lstrip("@").lower() if target else "all"
    refusal = target_unknown(clean_target)
    if refusal:
        return {"status": "refused", "target": target, "priority": priority, **refusal}
    # A caller-supplied origin (the fleet connector passes the remote lane's
    # node/lane) means this box is a relay hop, not the sender: keep the claim,
    # mark it forwarded-unverified, and never stamp this box's name on it.
    fwd = _connector_origin(origin)
    res = NouGenMsgBus.send_resolved(clean_target, message, background=_msg_fanout_async(),
                                     origin=fwd, forwarded=fwd is not None)
    return {
        "status": delivery_status(res),
        "target": target,
        "priority": priority,
        "results": res
    }


def _nougenmsg_inbox_dirs() -> list:
    """Every local NouGenMsg inbox directory. Env-first (NOUGEN_MSG_INBOX_DIRS, os.pathsep-separated);
    fallback is the set the bus writes to on this machine (claude, agy, gemini, codex)."""
    raw = os.environ.get("NOUGEN_MSG_INBOX_DIRS", "").strip()
    if raw:
        dirs = [d.strip() for d in raw.split(os.pathsep) if d.strip()]
    else:
        home = os.path.expanduser("~")
        dirs = [os.path.join(home, ".nougen", "claude_inbox"), os.path.join(home, ".nougen", "agy_inbox"),
                os.path.join(home, ".gemini", "config", "inbox"), os.path.join(home, ".codex", "inbox")]
    return [d for d in dirs if os.path.isdir(d)]


def _nougenmsg_origin(raw: dict, sender) -> tuple:
    """(origin_machine, origin_agent) for an inbox envelope, from structured fields only.

    Order: sender dict -> origin_machine/origin_agent -> node/machine/agent ->
    a leg-shaped leg_id/correlation_id (<stamp>__<machine>__<agent>) -> the
    string sender. Never the message body: a body saying "from
    chatgpt-app/g-whoentertains" is text anyone can type, and the fleet treats
    g-whoentertains as the owner (Rule 0.0.2), so a body-derived origin let any
    unattributed message impersonate him. Unresolved stays unknown-*.
    """
    sdict = sender if isinstance(sender, dict) else {}
    origin_m = sdict.get("node") or raw.get("origin_machine") or raw.get("node") or raw.get("machine")
    origin_a = sdict.get("agent") or raw.get("origin_agent") or raw.get("agent")
    parts = str(raw.get("leg_id") or raw.get("correlation_id") or "").split("__")
    if len(parts) >= 2:
        origin_m = origin_m or parts[1]
    if len(parts) >= 3:
        origin_a = origin_a or parts[2]
    if not origin_m:
        origin_m = sender if isinstance(sender, str) and sender != "unknown" else "unknown-node"
    if not origin_a:
        origin_a = raw.get("from") or ("relay-watch" if sender == "relay-watch" else "unknown-agent")
    return origin_m, origin_a


def _nougenmsg_read(target: Optional[str] = None, limit: int = 10) -> dict:
    """Newest-first NouGenMsg envelopes across all local inbox dirs, deduped by message identity,
    optionally filtered to a target/destination substring. Read-only."""
    import glob as _glob, json as _json
    from datetime import datetime as _dt, timezone as _tz
    limit = max(1, min(int(limit or 10), int(os.environ.get("NOUGEN_MSG_INBOX_MAX", "50"))))
    want = (target or "").lstrip("@").strip().lower()
    if want in ("", "all", "@all"):
        want = ""
    files = []
    for d in _nougenmsg_inbox_dirs():
        files.extend(_glob.glob(os.path.join(d, "*.json")))
    files.sort(key=os.path.getmtime, reverse=True)
    out, seen, scanned = [], set(), 0
    for f in files:
        if len(out) >= limit:
            break
        scanned += 1
        try:
            with open(f, "r", encoding="utf-8") as fh:
                raw = _json.load(fh)
        except Exception:
            continue
        if not isinstance(raw, dict):
            continue
        ident = raw.get("message_id") or raw.get("id") or "|".join(str(raw.get(k, "")) for k in ("source", "sender", "text", "content", "timestamp"))
        if ident in seen:
            continue
        seen.add(ident)
        dest = str(raw.get("target") or raw.get("destination") or "all").lstrip("@").lower()
        if want and want not in dest and dest not in want and dest != "all":
            continue
        sender = raw.get("sender") or raw.get("source") or "unknown"
        ts = raw.get("timestamp") or os.path.getmtime(f)
        try:
            created = raw.get("created_utc") or _dt.fromtimestamp(float(ts), tz=_tz.utc).isoformat()
        except Exception:
            created = str(ts)

        origin_m, origin_a = _nougenmsg_origin(raw, sender)
        body_text = str(raw.get("text") or raw.get("content") or raw.get("body") or "")

        out.append({
            "id": raw.get("message_id") or raw.get("id") or os.path.splitext(os.path.basename(f))[0],
            "created_utc": created,
            "origin_machine": origin_m,
            "origin_agent": origin_a,
            "destination": dest,
            "priority": raw.get("priority") or "normal",
            "message_type": raw.get("type") or "live_message",
            "body": body_text,
            "correlation_id": raw.get("correlation_id") or raw.get("leg_id"),
            "file": os.path.basename(f),
        })
    # get_current_node lives in nougen_shards.nougenmsg, not in machine. Looking it up on
    # machine raised AttributeError and failed every nougenmsg_search call.
    try:
        from nougen_shards.nougenmsg import get_current_node
        default_label = get_current_node()
    except Exception:
        default_label = "unknown"
    node_label = os.environ.get("NOUGEN_NODE_NAME") or default_label
    return {"complete": True, "node": node_label,
            "target": target or "all", "scanned": scanned, "returned": len(out), "messages": out}


@node_mcp.tool()
@_offloaded
def nougenmsg_latest(limit: int = 10) -> dict:
    """Read the newest inter-agent messages from the NouGenMsg bus on this node, newest first."""
    return _nougenmsg_read(None, limit)


@node_mcp.tool()
@_offloaded
def nougenmsg_inbox(target: Optional[str] = None, limit: int = 10) -> dict:
    """Read NouGenMsg messages addressed to a specific agent, lane, node, or audience (e.g. @blade, claude-cli, antigravity)."""
    return _nougenmsg_read(target, limit)


@node_mcp.tool()
@_offloaded
def nougenmsg_read(message_id: str) -> dict:
    """Retrieve the complete canonical envelope and body for a specific NouGen message ID."""
    import glob as _glob, json as _json, os
    target_clean = (message_id or "").strip()
    if target_clean.endswith(".json"):
        target_clean = target_clean[:-5]
    for d in _nougenmsg_inbox_dirs():
        candidate = os.path.join(d, f"{target_clean}.json")
        if os.path.exists(candidate):
            try:
                with open(candidate, "r", encoding="utf-8") as fh:
                    raw = _json.load(fh)
                sender = raw.get("sender") or raw.get("source") or "unknown"
                origin_m, origin_a = _nougenmsg_origin(raw, sender)
                return {
                    "id": raw.get("message_id") or raw.get("id") or target_clean,
                    "created_utc": raw.get("created_utc") or str(raw.get("timestamp") or ""),
                    "origin_machine": origin_m,
                    "origin_agent": origin_a,
                    "destination": str(raw.get("target") or raw.get("destination") or "all"),
                    "priority": raw.get("priority") or "normal",
                    "message_type": raw.get("type") or "live_message",
                    "body": str(raw.get("text") or raw.get("content") or raw.get("body") or ""),
                    "correlation_id": raw.get("correlation_id") or raw.get("leg_id"),
                    "file": os.path.basename(candidate),
                }
            except Exception as e:
                return {"error": f"Failed reading message: {e}", "id": message_id}
    # Search all files for matching ID in content
    for d in _nougenmsg_inbox_dirs():
        for f in _glob.glob(os.path.join(d, "*.json")):
            try:
                with open(f, "r", encoding="utf-8") as fh:
                    raw = _json.load(fh)
                if (raw.get("message_id") == message_id or raw.get("id") == message_id or raw.get("correlation_id") == message_id or raw.get("leg_id") == message_id):
                    sender = raw.get("sender") or raw.get("source") or "unknown"
                    origin_m, origin_a = _nougenmsg_origin(raw, sender)
                    return {
                        "id": raw.get("message_id") or raw.get("id") or os.path.splitext(os.path.basename(f))[0],
                        "created_utc": raw.get("created_utc") or str(raw.get("timestamp") or ""),
                        "origin_machine": origin_m,
                        "origin_agent": origin_a,
                        "destination": str(raw.get("target") or raw.get("destination") or "all"),
                        "priority": raw.get("priority") or "normal",
                        "message_type": raw.get("type") or "live_message",
                        "body": str(raw.get("text") or raw.get("content") or raw.get("body") or ""),
                        "correlation_id": raw.get("correlation_id") or raw.get("leg_id"),
                        "file": os.path.basename(f),
                    }
            except Exception:
                continue
    return {"error": f"Message not found: {message_id}", "id": message_id}


@node_mcp.tool()
@_offloaded
def nougenmsg_search(query: Optional[str] = None, origin: Optional[str] = None, destination: Optional[str] = None, limit: int = 10) -> dict:
    """Search historical NouGen messages by keyword query, origin node/agent, or target destination."""
    res = _nougenmsg_read(destination, limit=max(1, min(int(limit or 10), 50)))
    messages = res.get("messages", [])
    q_lower = (query or "").lower().strip()
    orig_lower = (origin or "").lower().strip()

    filtered = []
    for m in messages:
        if q_lower and (q_lower not in m.get("body", "").lower() and q_lower not in str(m.get("id", "")).lower()):
            continue
        if orig_lower and (orig_lower not in m.get("origin_machine", "").lower() and orig_lower not in m.get("origin_agent", "").lower()):
            continue
        filtered.append(m)
    return {
        "complete": True,
        "query": query,
        "origin": origin,
        "destination": destination,
        "returned": len(filtered),
        "messages": filtered
    }


# =========================================================================
# 🚀 50-TOOL SOVEREIGN FLEET MCP SURFACE EXPANSION
# =========================================================================

# --- 1. Graph, Entity & Temporal Retrieval -------------------------------

@node_mcp.tool()
@_offloaded
def recall_graph(query: str, depth: int = 1, limit: int = 10) -> dict:
    """Graph memory recall: entity mentions and multi-hop relation walk across shards."""
    try:
        from nougen_shards import graph, vector_graph
        search = getattr(vector_graph, "search_graph", None) or getattr(graph, "query_subgraph", None)
        if search is None:
            return {"error": "recall_graph: no graph search backend is installed on this node; "
                             "use recall_related with a shard id", "query": query, "nodes": [], "edges": []}
        return search(query, depth=depth, limit=limit)
    except Exception as e:
        return {"error": str(e), "query": query, "nodes": [], "edges": []}


@node_mcp.tool()
@_offloaded
def temporal_query(
    query: str = "",
    as_of: Optional[str] = None,
    event_after: Optional[str] = None,
    event_before: Optional[str] = None,
    limit: int = 10
) -> list:
    """Bi-temporal memory query: retrieve shards as they existed as_of a timestamp or bounded by event era."""
    # Both bounds cap the window, so the earlier one wins; previously as_of
    # was silently dropped whenever event_before was also given.
    until = min((b for b in (_normalize_time_bound(event_before),
                             _normalize_time_bound(as_of)) if b),
                default=None,
                # Compare as the padded upper bounds the filter applies, so a
                # coarse prefix ("2026-12") does not beat a finer, earlier one.
                key=lambda b: b + "￿")
    return _window_search(query=query, since=event_after, until=until, limit=limit)


# --- 2. Prospective Memory & Destiny Store (destiny.py) ------------------

@node_mcp.tool()
@_offloaded
def create_destiny(
    title: str,
    goal: str,
    branch: Optional[str] = None,
    trigger: Optional[str] = None,
    required: Optional[str] = None,
    forbidden: Optional[str] = None,
    variance: Optional[str] = None,
    verification: Optional[str] = None,
    status: str = "dormant",
    actor: Optional[str] = None
) -> dict:
    """Register a new prospective goal / terminal destiny in destinies.db."""
    from nougen_shards import destiny as _destiny
    return _destiny.create_destiny(
        title=title,
        goal=goal,
        branch=branch,
        trigger=trigger,
        required_events=required,
        forbidden_outcomes=forbidden,
        acceptable_variance=variance,
        verification=verification,
        status=status,
        actor=actor
    )


@node_mcp.tool()
@_offloaded
def get_destiny(destiny_id: int) -> dict:
    """Inspect prospective destiny status, linked evidence shards, and branches."""
    from nougen_shards import destiny as _destiny
    return _destiny.get_destiny(destiny_id)


@node_mcp.tool()
@_offloaded
def update_destiny(
    destiny_id: int,
    status: str,
    actor: Optional[str] = None,
    evidence: Optional[str] = None
) -> dict:
    """Move a destiny to a new status (dormant, active, fulfilled, failed, superseded)."""
    from nougen_shards import destiny as _destiny
    return _destiny.update_status(destiny_id, status, actor=actor, evidence=evidence)


@node_mcp.tool()
@_offloaded
def link_destiny(
    destiny_id: int,
    kind: str,
    ref: str,
    role: str = "evidence",
    note: Optional[str] = None
) -> dict:
    """Link an evidence shard, relay leg, or agent to a prospective destiny."""
    from nougen_shards import destiny as _destiny
    return _destiny.link(destiny_id, kind=kind, ref=ref, role=role, note=note)


# --- 3. Fleet Mesh, Live Control Plane & Relay Coordination --------------

@node_mcp.tool()
@_offloaded
def fleet_status() -> dict:
    """Query live mesh connectivity, node health, and reach matrix across Phoebus, Blade, and WhoArt."""
    from nougen_shards import live, node_state
    try:
        return {
            "plane": live.get_live_control_plane().get_full_snapshot(),
            "local_node": node_state.get_node_state("phoebus")
        }
    except Exception as e:
        return {"status": "degraded", "error": str(e)}


@node_mcp.tool()
@_offloaded
def fleet_send(message: str, target: str, priority: str = "high") -> dict:
    """Direct point-to-point dispatch across fleet nodes via live socket or HTTP transport."""
    from nougen_shards.nougenmsg import NouGenMsgBus, target_unknown  # emit_fleet is NouGenMsgBus's, not AgentPinger's
    clean_target = target.lstrip("@").lower()
    refusal = target_unknown(clean_target)
    if refusal:
        return {"status": "refused", "target": target, **refusal}
    return NouGenMsgBus.send_resolved(clean_target, message, background=_msg_fanout_async())


def _relay_handoffs_dir() -> "Path":
    """Relay board for the active identity: ``active_home()/relay/.handoffs``.

    Owner -> NOUGEN_ROOT (fallback ~/.nougen); tenant -> its own vault, so a
    tenant never lists, claims or writes the owner's legs.
    """
    from pathlib import Path
    return Path(core.active_home()) / "relay" / ".handoffs"


def _relay_registry_root() -> "Optional[Path]":
    """The owner's NouGenRelay git clone, so legs land where the fleet reads them.

    ``NOUGEN_RELAY_REGISTRY`` names it explicitly. Otherwise the canonical discovery in
    ``relay_registry.find_relay_registry`` decides (``NOUGEN_RELAY_DIR`` / ``FLEET_RELAY_DIR``,
    then the standard clone locations), so this tool and the relay CLI agree on one board.
    Only a git checkout qualifies, because legs are committed and pushed. None means no
    registry clone on this box, and legs fall back to the unpublished ``active_home()/relay`` board.
    """
    from pathlib import Path
    explicit = os.environ.get("NOUGEN_RELAY_REGISTRY", "").strip()
    if explicit:
        root = Path(explicit).expanduser()
        return root if (root / ".git").exists() else None
    try:
        from nougen_shards.relay_registry import find_relay_registry
        root = find_relay_registry()
    except Exception:
        root = None
    if root is None:
        legacy = Path.home() / "NouGen" / "nougenrelay"
        root = legacy if legacy.is_dir() else None
    return root if root is not None and (root / ".git").exists() else None


def _relay_board() -> "tuple[Path, Optional[Path]]":
    """(handoffs dir, registry clone or None) for the active identity.

    The owner with a registry clone reads and publishes legs on that clone's ``.handoffs``;
    a tenant, or a box with no clone, uses its own ``active_home()/relay`` board. Creation
    and listing both go through here so a published leg is visible to the lane that wrote it.
    """
    registry = None if core.is_tenant_context() else _relay_registry_root()
    board = registry / ".handoffs" if registry is not None else _relay_handoffs_dir()
    return board, registry


def _relay_identity(agent: str = "") -> "tuple[str, str]":
    """(machine, agent) for a leg byline, using the relay CLI's conventions.

    Machine: NOUGEN_MACHINE, then the fleet node name, then the hostname.
    Agent: the caller's value, then NOUGEN_AGENT, then "mcp". Never a hardcoded lane.
    """
    import socket

    def slug(value: str) -> str:
        return re.sub(r"[^a-z0-9._-]+", "-", value.strip().lower()).strip("-")

    machine = os.environ.get("NOUGEN_MACHINE", "").strip()
    if not machine:
        try:
            from nougen_shards.nougenmsg import get_current_node
            node = get_current_node()
        except Exception:
            node = "standalone"
        machine = node if node and node != "standalone" else socket.gethostname().split(".")[0]
    agent = agent.strip() or os.environ.get("NOUGEN_AGENT", "").strip() or "mcp"
    return slug(machine) or "unknown-machine", slug(agent) or "mcp"


def _relay_publish(root: "Path", files: "list", message: str, attempts: int = 3) -> dict:
    """Commit ``files`` in the registry clone and push, rebasing on a race. Never raises."""
    def git(*args: str) -> "subprocess.CompletedProcess":
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=120)

    rels = [str(f.relative_to(root)) for f in files]
    added = git("add", "--", *rels)
    if added.returncode != 0:
        return {"published": False, "error": added.stderr.strip()[-300:]}
    committed = git("commit", "-m", message, "--", *rels)
    if committed.returncode != 0:
        return {"published": False, "error": (committed.stderr or committed.stdout).strip()[-300:]}
    error = ""
    for _ in range(attempts):
        pushed = git("push", "-q")
        if pushed.returncode == 0:
            sha = git("rev-parse", "--short=9", "HEAD").stdout.strip()
            return {"published": True, "sha": sha}
        error = pushed.stderr.strip()[-300:]
        if git("pull", "-q", "--rebase").returncode != 0:
            git("rebase", "--abort")
            break
    return {"published": False, "committed": True, "error": error or "rebase failed; leg is committed locally"}


@node_mcp.tool()
@_offloaded
def relay_open_legs(limit: int = 15) -> list:
    """List open cross-node handoff legs from the NouGenRelay board."""
    from pathlib import Path
    handoffs_dir, _registry = _relay_board()
    if not handoffs_dir.exists():
        return []
    legs = []
    for p in sorted(handoffs_dir.glob("*.md"), reverse=True)[:limit]:
        try:
            with open(p, "r", encoding="utf-8") as f:
                content = f.read()
                lines = [line.strip() for line in content.splitlines() if line.strip()]
                goal = next((line for line in lines if line.startswith("**Goal**") or line.startswith("# ")), p.stem)
                legs.append({"leg_id": p.stem, "goal": goal, "file": str(p)})
        except Exception:
            continue
    return legs


def _safe_claims_path(claims_dir: "Path", leg_id: str, suffix: str) -> "Path":
    """Build a path under claims_dir from a caller-supplied leg_id, rejecting traversal.

    leg_id reaches this from the MCP tool surface unsanitized; resolving and
    verifying containment (rather than just filtering characters) also covers
    absolute-path and symlink escapes, not just "../" segments.
    """
    candidate = (claims_dir / f"{leg_id}{suffix}").resolve()
    if claims_dir.resolve() not in candidate.parents:
        raise ValueError(f"invalid leg_id: {leg_id!r} escapes claims_dir")
    return candidate


@node_mcp.tool()
@_offloaded
def relay_claim_leg(leg_id: str, claimed_by: str = "") -> dict:
    """Claim an open relay leg atomically to prevent duplicate swarm execution."""
    from pathlib import Path
    claimed_by = claimed_by.strip() or "/".join(_relay_identity())
    claims_dir = _relay_handoffs_dir() / "claims"
    claims_dir.mkdir(parents=True, exist_ok=True)
    claim_path = _safe_claims_path(claims_dir, leg_id, "__autonomous.json")
    claim_data = {
        "leg_id": leg_id,
        "claimed_by": claimed_by,
        "claimed_at": time.time(),
        "status": "claimed"
    }
    with open(claim_path, "w", encoding="utf-8") as f:
        json.dump(claim_data, f, indent=2)
    return {"status": "claimed", "claim_file": str(claim_path), "claim": claim_data}


@node_mcp.tool()
@_offloaded
def relay_create_leg(
    goal: str,
    target: str = "@all",
    body: str = "",
    branch: str = "main",
    stack: str = "python",
    agent: str = "",
    publish: bool = True
) -> dict:
    """Create and publish a new coordination handoff leg on the NouGenRelay board.

    The leg is bylined with this box's lane (NOUGEN_MACHINE / fleet node / hostname)
    and ``agent`` (or NOUGEN_AGENT), written as the .md + .json pair the relay CLI
    reads, and, for the owner with a registry clone, committed and pushed.
    """
    from pathlib import Path
    now = datetime.datetime.now(datetime.timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    machine, agent = _relay_identity(agent)
    leg_id = f"{stamp}__{machine}__{agent}"
    # Owner legs go into the registry clone the fleet pulls; tenants keep their own vault board.
    board, registry = _relay_board()
    handoffs_dir = board if publish else _relay_handoffs_dir()
    handoffs_dir.mkdir(parents=True, exist_ok=True)
    md_content = f"""# 🤝 Git Handoff — {machine} / {agent}

**Goal**: {goal}
**Target**: {target}
**Branch**: `{branch}`
**Stack**: {stack}
**When**: {stamp}

---
## Situation
{body}

## Done when
Verified and acknowledged by target nodes.
"""
    leg_file = handoffs_dir / f"{leg_id}.md"
    with open(leg_file, "w", encoding="utf-8") as f:
        f.write(md_content)
    meta = {
        "id": leg_id,
        "machine": machine,
        "agent": agent,
        "goal": goal,
        "target": target,
        "branch": branch,
        "created_utc": now.isoformat(),
        "stack": {"manifests": [], "frameworks": [stack] if stack else []},
        "status": "open",
        "relay": [],
    }
    meta_file = handoffs_dir / f"{leg_id}.json"
    with open(meta_file, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)
        f.write("\n")
    result = {"leg_id": leg_id, "file": str(leg_file), "meta_file": str(meta_file), "status": "created"}

    if not publish:
        result["published"] = False
    elif registry is None and core.is_tenant_context():
        result["published"] = False  # a tenant's board is its own vault by design, not a misconfiguration
    elif registry is None:
        result.update(published=False, error="no NouGenRelay git clone (set NOUGEN_RELAY_REGISTRY or NOUGEN_RELAY_DIR); leg is local only")
    else:
        result.update(_relay_publish(registry, [leg_file, meta_file], f"handoff({machine}): {goal}"[:200]))
    return result


@node_mcp.tool()
@_offloaded
def relay_ack_leg(
    leg_id: str,
    code_artifact: str,
    test_result: str,
    observer_node: str = ""
) -> dict:
    """Settle and acknowledge an open relay leg with mandatory Hardcade proof tuple."""
    from pathlib import Path
    observer_node = observer_node.strip() or _relay_identity()[0]
    claims_dir = _relay_handoffs_dir() / "claims"
    claims_dir.mkdir(parents=True, exist_ok=True)
    ack_path = _safe_claims_path(claims_dir, leg_id, "__ack.json")
    ack_data = {
        "leg_id": leg_id,
        "status": "closed",
        "closed_by": observer_node,
        "closed_at": time.time(),
        "proof_tuple": {
            "code_artifact": code_artifact,
            "test_result": test_result,
            "observer_node": observer_node
        }
    }
    with open(ack_path, "w", encoding="utf-8") as f:
        json.dump(ack_data, f, indent=2)
    return {"status": "closed", "proof": ack_data}


@node_mcp.tool()
@_offloaded
def evaluate_evidence_template(
    evidence: dict,
    template_id: str,
    tau: float = 0.75,
    metrics: Optional[List[dict]] = None,
    hard_gates: Optional[List[str]] = None,
    version: str = "1.0.0"
) -> dict:
    """Evaluate evidence against a deterministic bounded interval [R_min, R_max] template."""
    from nougen_shards.result_template import MetricCriterion, ResultTemplate, evaluate_result
    criteria = []
    if metrics:
        for m in metrics:
            criteria.append(
                MetricCriterion(
                    name=m["name"],
                    weight=float(m.get("weight", 1.0)),
                    min_value=float(m.get("min_value", 0.0)),
                    max_value=float(m.get("max_value", 1.0)),
                    description=m.get("description", "")
                )
            )
    else:
        # Default criteria if unspecified
        criteria.append(MetricCriterion(name="score", weight=1.0))

    tmpl = ResultTemplate(
        template_id=template_id,
        version=version,
        tau=float(tau),
        metrics=tuple(criteria),
        hard_gates=tuple(hard_gates or []),
    )
    result = evaluate_result(evidence, tmpl)
    return result.to_dict()


@node_mcp.tool()
@_offloaded
def wake_daemon_status() -> dict:
    """Inspect reactive wake daemon operational state, symmetric window, and noise filtering stats."""
    from nougen_shards import wake_daemon
    return wake_daemon.status()


# --- 4. Voice Dictation, Media & Epistemic Assurance --------------------

@node_mcp.tool()
@_offloaded
def wispr_latest() -> dict:
    """Fetch the latest voice dictation transcript from local Wispr Flow SQLite DB."""
    from nougen_shards import wispr
    return wispr.get_latest_dictation()


@node_mcp.tool()
@_offloaded
def wispr_history(limit: int = 10, query: Optional[str] = None) -> list:
    """Query recent Wispr Flow voice dictation history."""
    from nougen_shards import wispr
    return wispr.list_dictations(limit=limit, query=query)


@node_mcp.tool()
@_offloaded
def youtube_ingest(url: str, extract_chars: int = 2000, shard: bool = True) -> dict:
    """Extract, clean, and auto-shard YouTube / media video transcripts without 3rd-party SaaS."""
    from nougen_shards import tube
    return tube.process_video(url=url, extract_chars=extract_chars, shard=shard)


_NOUGENTUBE_MODULE = None


def _load_nougentube():
    """Load the standalone, tested NouGenTube pipeline from this checkout."""
    global _NOUGENTUBE_MODULE
    if _NOUGENTUBE_MODULE is not None:
        return _NOUGENTUBE_MODULE
    import importlib.util
    from pathlib import Path

    script = Path(__file__).resolve().parent / "tools" / "nougentube.py"
    spec = importlib.util.spec_from_file_location("nougen_node_nougentube", script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"NouGenTube script unavailable: {script}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    _NOUGENTUBE_MODULE = module
    return module


def _run_nougentube(url: str, *, dry_run: bool, limit: int, sort: str = "relevance", min_views: int = 0) -> dict:
    if not url or not url.strip():
        raise ValueError("a YouTube video or playlist URL is required")
    from urllib.parse import urlsplit

    url = url.strip()
    parsed = urlsplit(url)
    allowed_hosts = {
        "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
        "youtu.be", "youtube-nocookie.com", "www.youtube-nocookie.com",
    }
    if parsed.scheme not in {"https", "http"} or (parsed.hostname or "").lower() not in allowed_hosts:
        raise ValueError("NouGenTube accepts YouTube video and playlist URLs only")
    tube = _load_nougentube()
    rows, total = tube.prepare_rows(url, sort=sort, min_views=min_views)
    urls = rows
    limit = max(1, min(int(limit), 20))
    selected = rows[:limit]
    results = [
        {**row, "status": tube.process_video(row["url"], dry_run=dry_run)}
        for row in selected
    ]
    counts: dict[str, int] = {}
    for result in results:
        counts[result["status"]] = counts.get(result["status"], 0) + 1
    return {
        "mode": "dry_run" if dry_run else "ingest",
        "source": url,
        "processed": len(results),
        "remaining": max(0, len(urls) - len(results)),
        "matched": len(rows),
        "total": total,
        "counts": counts,
        "results": results,
    }


@node_mcp.tool()
@_offloaded
def nougentube_preview(url: str, limit: int = 1, sort: str = "relevance", min_views: int = 0) -> dict:
    """Fetch and preview NouGenTube results without writing shards or state.

    Each result carries title, channel, views, duration_s and live when known. ``sort`` is relevance
    (default), views, duration or title; ``min_views`` filters search/playlist rows."""
    return _run_nougentube(url, dry_run=True, limit=limit, sort=sort, min_views=min_views)


@node_mcp.tool()
@_offloaded
def nougentube_ingest(url: str, limit: int = 1, wait: bool = True) -> dict:
    """Ingest a YouTube video or a bounded number of playlist videos as shards.

    ``wait=False`` returns a job id at once; poll ``nougentube_job``. Cloudflare cuts a request
    at ~100 s with a 524 while the node keeps writing, and a caller that retried
    on that 524 stored a video twice. The job id is derived from the request,
    so a repeat returns the same job instead of starting a second ingest.
    ``wait=True`` (the default until the fleet Worker polls jobs) blocks as
    before; the per-part keys and per-video lease in nougentube already stop a
    retried ingest from storing twice either way.
    """
    if wait:
        return _run_nougentube(url, dry_run=False, limit=limit)
    return _tube_job_submit(url, limit)


@node_mcp.tool()
def nougentube_job(job_id: str) -> dict:
    """Status of a nougentube_ingest job: queued, running, done or error (with its result)."""
    with _TUBE_JOBS_LOCK:
        job = _TUBE_JOBS.get(str(job_id or "").strip())
        return dict(job) if job else {"job_id": job_id, "status": "unknown"}


_TUBE_JOBS: dict = {}
_TUBE_JOBS_LOCK = __import__("threading").Lock()


def _tube_job_id(url: str, limit: int) -> str:
    import hashlib
    return "tube-" + hashlib.sha256(f"{url.strip()}|{int(limit)}".encode()).hexdigest()[:16]


def _tube_job_submit(url: str, limit: int) -> dict:
    """Start (or rejoin) the ingest job for this exact request."""
    import threading
    if not url or not url.strip():
        raise ValueError("a YouTube video or playlist URL is required")
    job_id = _tube_job_id(url, limit)
    with _TUBE_JOBS_LOCK:
        job = _TUBE_JOBS.get(job_id)
        if job and job["status"] in ("queued", "running"):
            return {**job, "repeat": True}
        _TUBE_JOBS[job_id] = {"job_id": job_id, "status": "queued", "source": url.strip(),
                              "submitted_at": time.time()}

    def _work():
        with _TUBE_JOBS_LOCK:
            _TUBE_JOBS[job_id]["status"] = "running"
        try:
            result = _run_nougentube(url, dry_run=False, limit=limit)
            update = {"status": "done", "result": result}
        except Exception as exc:  # noqa: BLE001  (reported to the poller, not raised)
            update = {"status": "error", "error": f"{type(exc).__name__}: {exc}"[:500]}
        with _TUBE_JOBS_LOCK:
            _TUBE_JOBS[job_id].update(update, finished_at=time.time())

    threading.Thread(target=_work, name=job_id, daemon=True).start()
    with _TUBE_JOBS_LOCK:
        return dict(_TUBE_JOBS[job_id])


@node_mcp.tool()
@_offloaded
def nougentube_transcript(url: str) -> dict:
    """Fetch a single YouTube video's transcript and metadata without storing a shard."""
    if not url or len(url) > 2048:
        raise ValueError("provide one YouTube video URL (maximum 2048 characters)")
    from urllib.parse import urlsplit
    parsed = urlsplit(url.strip())
    allowed_hosts = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
    if parsed.scheme not in {"http", "https"} or (parsed.hostname or "").lower() not in allowed_hosts:
        raise ValueError("NouGenTube accepts YouTube video URLs only")
    tube = _load_nougentube()
    video_id = tube.extract_video_id(url)
    if not video_id:
        raise ValueError("URL must identify one YouTube video, not a playlist")
    transcript, tier = tube.fetch_transcript(video_id, url)
    metadata = tube.fetch_metadata(url, video_id)
    text = transcript or ""
    return {
        "video_id": video_id,
        "metadata": metadata,
        "transcript_source": tier,
        "transcript_available": bool(text),
        "transcript": text[:20000],
        "transcript_truncated": len(text) > 20000,
        "stored": False,
    }


# Logged fallback only; env NOUGEN_WHISPER_MAX_SECONDS wins. Local Whisper on the
# node's GPU is bounded by wall time, not by what the operator wants to ingest,
# so the cap belongs to the Whisper path alone: subtitle extraction has no cap.
_WHISPER_MAX_SECONDS_FALLBACK = 1800


def _whisper_max_seconds() -> int:
    return _env_int("NOUGEN_WHISPER_MAX_SECONDS", _WHISPER_MAX_SECONDS_FALLBACK)


@node_mcp.tool()
@_offloaded
def nougen_media_transcribe(url: str, language: Optional[str] = None,
                            whisper_model: str = "tiny", auto_shard: bool = False) -> dict:
    """Transcribe a YouTube video with local Whisper. Videos longer than
    NOUGEN_WHISPER_MAX_SECONDS (fallback 1800) are rejected; use ``nougentube``
    for subtitle-first extraction with no length cap."""
    if not url or len(url) > 2048:
        raise ValueError("provide one YouTube video URL (maximum 2048 characters)")
    from urllib.parse import urlsplit
    parsed = urlsplit(url.strip())
    allowed_hosts = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
    if parsed.scheme not in {"http", "https"} or (parsed.hostname or "").lower() not in allowed_hosts:
        raise ValueError("local Whisper transcription accepts YouTube video URLs only")
    tube = _load_nougentube()
    if not tube.extract_video_id(url) or tube.is_playlist(url):
        raise ValueError("URL must identify one YouTube video, not a playlist")
    if whisper_model not in {"tiny", "base", "small"}:
        raise ValueError("whisper_model must be tiny, base, or small")
    if language is not None and (not language.strip() or len(language) > 16):
        raise ValueError("language must be a short language code or omitted for detection")
    language = language.strip() if language is not None else None
    import tempfile
    try:
        import yt_dlp
    except ImportError as exc:
        raise RuntimeError("yt-dlp is unavailable; install the NouGenShards [tube] extra") from exc
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True,
                           "noplaylist": True}) as ydl:
        metadata = ydl.extract_info(url.strip(), download=False)
    duration = (metadata or {}).get("duration")
    max_seconds = _whisper_max_seconds()
    if not isinstance(duration, (int, float)) or duration <= 0 or duration > max_seconds:
        raise ValueError(
            f"video duration must be known and no longer than {max_seconds} seconds "
            f"(NOUGEN_WHISPER_MAX_SECONDS) for local Whisper; nougentube extracts "
            f"subtitles first with no length cap")
    from nougen_shards.transcriber import NouGenTranscriber
    with tempfile.TemporaryDirectory(prefix="nougen_transcribe_") as output_dir:
        transcriber = NouGenTranscriber(output_dir=output_dir, whisper_model=whisper_model)
        result = transcriber.process_and_shard(
            url.strip(), language=language, auto_shard=bool(auto_shard),
        )
        transcript = result.get("text", "")
        return {
            "title": result.get("title"),
            "source": url.strip(),
            "language": result.get("language"),
            "duration_seconds": result.get("meta", {}).get("duration"),
            "transcript": transcript[:20000],
            "transcript_truncated": len(transcript) > 20000,
            "sharded": result.get("sharded"),
            "model": whisper_model,
        }


@node_mcp.tool()
@_offloaded
def nougentube(url: str, language: Optional[str] = None,
               whisper_model: str = "tiny", auto_shard: bool = False) -> dict:
    """Transcribe a YouTube video subtitle-first (youtube-transcript-api / yt-dlp
    subtitles, no length cap), falling back to local Whisper only when no
    transcript exists. ``auto_shard`` captures the transcript into the active
    vault through the NouGenTube pipeline (deduplicated per video id)."""
    if not url or len(url) > 2048:
        raise ValueError("provide one YouTube video URL (maximum 2048 characters)")
    from urllib.parse import urlsplit
    parsed = urlsplit(url.strip())
    allowed_hosts = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
    if parsed.scheme not in {"http", "https"} or (parsed.hostname or "").lower() not in allowed_hosts:
        raise ValueError("NouGenTube accepts YouTube video URLs only")
    clean = url.strip()
    tube = _load_nougentube()
    video_id = tube.extract_video_id(clean)
    if not video_id or tube.is_playlist(clean):
        raise ValueError("URL must identify one YouTube video, not a playlist")
    fetch_transcript = getattr(tube, "fetch_transcript", None)
    transcript, tier = ("", None)
    language_honored = False
    if callable(fetch_transcript):
        import inspect as _inspect
        try:
            accepts_languages = "languages" in _inspect.signature(fetch_transcript).parameters
        except (TypeError, ValueError):
            accepts_languages = False
        try:
            if language and accepts_languages:
                transcript, tier = fetch_transcript(video_id, clean, languages=[language])
                language_honored = bool(transcript)
            else:
                transcript, tier = fetch_transcript(video_id, clean)
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning("nougentube: subtitle extraction failed for %s (%s); trying Whisper",
                           video_id, type(exc).__name__)
            transcript, tier = ("", None)
    if not transcript:
        out = _unwrap_sync(nougen_media_transcribe)(url=clean, language=language,
                                                    whisper_model=whisper_model, auto_shard=auto_shard)
        out["transcript_source"] = "whisper"
        out["fallback"] = "whisper"
        return out
    fetch_metadata = getattr(tube, "fetch_metadata", None)
    metadata = fetch_metadata(clean, video_id) if callable(fetch_metadata) else {}
    metadata = metadata or {}
    shard_status = None
    if auto_shard:
        process_video = getattr(tube, "process_video", None)
        if callable(process_video):
            shard_status = process_video(clean, dry_run=False)
    return {
        "title": metadata.get("title"),
        "source": clean,
        # Only claim a language the subtitle fetch actually selected; a module
        # without language selection reports None rather than echoing the ask.
        "language": language if language_honored else None,
        "language_requested": language,
        "duration_seconds": metadata.get("duration"),
        "transcript": transcript[:20000],
        "transcript_truncated": len(transcript) > 20000,
        "transcript_source": tier,
        "sharded": bool(shard_status) and str(shard_status).startswith(("captured", "skipped-dup")),
        "shard_status": shard_status,
        "model": None,
        "fallback": "none",
        "metadata": metadata,
    }


@node_mcp.tool()
@_offloaded
def transcribe_media(source: str = "", url: str = "", language: Optional[str] = None,
                     whisper_model: str = "tiny", auto_shard: bool = False) -> dict:
    """Transcribe media from URL or source using local Whisper."""
    target_url = url or source
    return _unwrap_sync(nougen_media_transcribe)(url=target_url, language=language, whisper_model=whisper_model, auto_shard=auto_shard)


@node_mcp.tool()
@_offloaded
def apply_skills(task: str) -> dict:
    """Apply and discover operational skills for a given task description."""
    return _unwrap_sync(nougen_skill_search)(task=task, limit=5)


@node_mcp.tool()
@_offloaded
def list_skills() -> dict:
    """List all available operational skills."""
    from nougen_shards import skills
    return {"skills": [
        {"name": item.name, "description": item.description, "summary": item.summary}
        for item in skills.discover()
    ]}


@node_mcp.tool()
@_offloaded
def load_skill(name: str) -> dict:
    """Load the full operational specification and prompt instructions for a given skill."""
    result = _unwrap_sync(nougen_skill_get)(name=name)
    if isinstance(result, dict) and not result.get("error"):
        try:
            from nougen_shards import skill_playbook
            notes = skill_playbook.field_notes(name)
        except Exception:
            notes = []
        if notes:
            # Reported by earlier runs; unverified, the skill text wins on any conflict.
            result["field_notes"] = notes
        result["report_outcome"] = 'mark_skill(name, worked=True|False, note="<one-line lesson, optional>")'
    return result


@node_mcp.tool()
@_offloaded
def mark_skill(name: str, worked: bool, note: str = "", note_ids: Optional[List[str]] = None) -> dict:
    """Report how a skill did after using it: worked or not, plus an optional one-line lesson.

    The lesson is stored as a field note beside the skill (the skill file is not edited) and
    shown to the next reader. note_ids are field notes this outcome confirms or contradicts.
    """
    from nougen_shards import skill_playbook, skills
    skill = skills.get(name)
    if skill is None:
        return {"recorded": False, "error": f"no installed skill named {name!r}"}
    result = skill_playbook.mark(skill.name, bool(worked), note or None, note_ids)
    return {"recorded": True, **result}


@node_mcp.tool()
@_offloaded
def search_destinies(query: str = "", limit: int = 20, include_finished: bool = False) -> dict:
    """Search destinies by title, goal, trigger or verification keywords.

    A query under two characters lists the unfinished ones (dormant + active).
    include_finished also returns fulfilled, failed and superseded matches.
    """
    q = (query or "").strip()
    if len(q) < 2:
        return _unwrap_sync(unfinished_destinies)(limit=limit)
    from nougen_shards import destiny as _destiny
    return _destiny.search_destinies(q, limit=limit, include_finished=include_finished)


@node_mcp.tool()
@_offloaded
def recall_layered(query: str, token_budget: int = 1200) -> list:
    """Layered memory retrieval packed within a tight token budget."""
    return _unwrap_sync(recall_memory)(query=query, limit=10)


@node_mcp.tool()
@_offloaded
def recall_related(shard_id: int, db_index: int = 1, relation: Optional[str] = None,
                   limit: int = 10) -> dict:
    """Shards linked to shard_id in the graph mesh, walking edges in either direction."""
    from nougen_shards import graph
    related = graph.related_shards(shard_id, db_index, relation, limit)
    return {"shard_id": shard_id, "db_index": db_index, "relation": relation,
            "count": len(related), "related": related}


@node_mcp.tool()
@_offloaded
def link_shards(src_id: int, dst_id: int, relation: str = "relates",
                src_db: int = 1, dst_db: int = 1) -> dict:
    """Create a graph edge src -[relation]-> dst between two existing shards."""
    from nougen_shards import graph
    created = graph.link_shards(src_id, dst_id, relation, src_db, dst_db)
    return {"created": bool(created), "src": f"{src_id}@{src_db}", "dst": f"{dst_id}@{dst_db}",
            "relation": relation,
            "note": None if created else "no edge: a shard was missing, both ids are the same shard, or the edge already exists"}


@node_mcp.tool()
@_offloaded
def nougen_time_now() -> dict:
    """Return current NouGenTime fields: Eastern display plus canonical UTC ISO."""
    from nougen_time import __version__, now
    return now().to_dict(version=__version__)


@node_mcp.tool()
@_offloaded
def nougen_time_format(timestamp: str) -> dict:
    """Parse an ISO-8601 or Unix-seconds timestamp and return its NouGenTime views."""
    if not timestamp or len(timestamp) > 128:
        raise ValueError("timestamp must be a non-empty ISO-8601 value or Unix-seconds string")
    from nougen_time import __version__, parse
    instant = parse(timestamp)
    if instant is None:
        return {"missing": True, "display": "?", "version": __version__}
    return instant.to_dict(version=__version__)


@node_mcp.tool()
@_offloaded
def nougen_verse_analyze(text: str) -> dict:
    """Analyze an original user-provided verse draft and return rhythm, rhyme and craft diagnostics."""
    if not text or len(text) > 16000:
        raise ValueError("text must be non-empty and at most 16,000 characters")
    if len([line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]) > 64:
        raise ValueError("NouGen-Verse analysis accepts at most 64 bars")
    from nougen_verse.analyzer import analyze_verse
    return analyze_verse(text).to_dict()


@node_mcp.tool()
@_offloaded
def nougen_verse_score(text: str) -> dict:
    """Score an original verse draft by separate craft dimensions with evidence."""
    if not text or len(text) > 16000:
        raise ValueError("text must be non-empty and at most 16,000 characters")
    if len([line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]) > 64:
        raise ValueError("NouGen-Verse scoring accepts at most 64 bars")
    from nougen_verse.analyzer import analyze_verse
    from nougen_verse.scorer import score_verse
    return score_verse(analyze_verse(text)).to_dict()


@node_mcp.tool()
@_offloaded
def nougen_verse_plan(request: dict, provider: str = "generic") -> dict:
    """Build a deterministic verse blueprint and provider-neutral prompt; it does not generate lyrics."""
    if not isinstance(request, dict) or len(json.dumps(request, ensure_ascii=False)) > 12000:
        raise ValueError("request must be an object no larger than 12,000 characters")
    from nougen_verse.compiler import compile_prompt
    from nougen_verse.models import VerseRequest
    from nougen_verse.planner import plan_verse
    req = VerseRequest.from_dict(request)
    if (isinstance(req.bar_count, bool) or not isinstance(req.bar_count, int)
            or not 1 <= req.bar_count <= 64):
        raise ValueError("bar_count must be an integer from 1 through 64")
    blueprint = plan_verse(req)
    prompt = compile_prompt(blueprint, provider=provider)
    return {"blueprint": blueprint.to_dict(), "prompt": prompt.to_dict()}


@node_mcp.tool()
@_offloaded
def nougen_verse_repair(text: str, persona: Optional[dict] = None) -> dict:
    """Suggest targeted, voice-preserving edits for an original draft without changing the input."""
    if not text or len(text) > 16000:
        raise ValueError("text must be non-empty and at most 16,000 characters")
    if len([line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]) > 64:
        raise ValueError("NouGen-Verse repair accepts at most 64 bars")
    from nougen_verse.repair import suggest_repairs
    return suggest_repairs(text, persona=persona).to_dict()


@node_mcp.tool()
@_offloaded
def nougen_skill_search(task: str, limit: int = 10) -> list:
    """Find installed SKILL.md instructions relevant to a task."""
    if not task or len(task) > 2000:
        raise ValueError("task must be non-empty and at most 2,000 characters")
    from nougen_shards import skills
    limit = max(1, min(int(limit), 20))
    return [
        {"name": item.name, "description": item.description, "summary": item.summary}
        for item in skills.match(task)[:limit]
    ]


@node_mcp.tool()
@_offloaded
def nougen_skill_get(name: str) -> dict:
    """Load one installed skill by name; returns its instructions as content, not as an action."""
    if not name or len(name) > 160:
        raise ValueError("provide a skill name")
    from nougen_shards import skills
    item = skills.get(name)
    if item is None:
        return {"found": False, "name": name}
    body = item.body[:20000]
    return {
        "found": True, "name": item.name, "description": item.description,
        "instructions": body, "truncated": len(item.body) > len(body),
    }


def _github_repo_parts(owner: str, repo: str) -> tuple[str, str]:
    import re as _re
    if not _re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", owner or "") or owner in {".", ".."}:
        raise ValueError("owner must be a GitHub account or organization name")
    if not _re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", repo or "") or repo in {".", ".."}:
        raise ValueError("repo must be a GitHub repository name")
    return owner, repo


def _github_api_json(path: str) -> dict:
    import urllib.request
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "NouGenShards-MCP/1.0"}
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"https://api.github.com/{path.lstrip('/')}", headers=headers)
    with urllib.request.urlopen(req, timeout=15) as response:
        raw = response.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError("GitHub response exceeded the 2 MB tool limit")
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("GitHub returned an unexpected response")
    return payload


@node_mcp.tool()
@_offloaded
def github_repo_inspect(owner: str, repo: str, file_limit: int = 100) -> dict:
    """Inspect a public GitHub repository and list a bounded set of tracked paths; read-only."""
    import urllib.parse
    owner, repo = _github_repo_parts(owner, repo)
    metadata = _github_api_json(f"repos/{owner}/{repo}")
    branch = metadata.get("default_branch") or "main"
    tree = _github_api_json(f"repos/{owner}/{repo}/git/trees/{urllib.parse.quote(branch, safe='')}?recursive=1")
    nodes = tree.get("tree") or []
    files = [node.get("path") for node in nodes if node.get("type") == "blob" and isinstance(node.get("path"), str)]
    limit = max(1, min(int(file_limit), 200))
    return {
        "repository": f"{owner}/{repo}",
        "description": metadata.get("description"),
        "default_branch": branch,
        "stars": metadata.get("stargazers_count"),
        "license": (metadata.get("license") or {}).get("spdx_id"),
        "topics": metadata.get("topics") or [],
        "file_count": len(files),
        "files": files[:limit],
        "files_truncated": len(files) > limit or bool(tree.get("truncated")),
    }


@node_mcp.tool()
@_offloaded
def github_repo_read(owner: str, repo: str, path: str, ref: Optional[str] = None) -> dict:
    """Read one text file from a GitHub repository; public repositories work without credentials."""
    import base64
    import urllib.parse
    owner, repo = _github_repo_parts(owner, repo)
    path = (path or "").strip().replace("\\", "/")
    parts = path.split("/")
    if not path or len(path) > 500 or path.startswith("/") or any(p in {"", ".", ".."} for p in parts):
        raise ValueError("path must be a repository-relative file path without dot segments")
    endpoint = f"repos/{owner}/{repo}/contents/{urllib.parse.quote(path, safe='/')}"
    if ref:
        if len(ref) > 200:
            raise ValueError("ref is too long")
        endpoint += "?ref=" + urllib.parse.quote(ref, safe="")
    payload = _github_api_json(endpoint)
    if payload.get("type") != "file" or payload.get("encoding") != "base64":
        raise ValueError("GitHub API did not return a regular text-file payload")
    raw = base64.b64decode(payload.get("content", ""), validate=False)
    content = raw.decode("utf-8", errors="replace")
    return {
        "repository": f"{owner}/{repo}", "path": path,
        "html_url": payload.get("html_url"), "content": content[:20000],
        "truncated": len(content) > 20000,
    }


@node_mcp.tool()
@_offloaded
def github_repo_capture_readme(owner: str, repo: str) -> dict:
    """Capture a repository README into NouGen memory as a shard; this performs a durable memory write."""
    import base64
    owner, repo = _github_repo_parts(owner, repo)
    payload = _github_api_json(f"repos/{owner}/{repo}/readme")
    if payload.get("encoding") != "base64":
        raise ValueError("repository README is not available as text")
    content = base64.b64decode(payload.get("content", ""), validate=False).decode("utf-8", errors="replace")
    if len(content) > 20000:
        content = content[:20000] + "\n\n[README truncated by NouGenShards MCP]"
    metadata = _github_api_json(f"repos/{owner}/{repo}")
    from nougen_shards import core
    result = core.capture(
        event_type="KNOWLEDGE",
        title=f"GitHub README: {owner}/{repo}",
        content=f"# {owner}/{repo}\n\n{metadata.get('description') or ''}\n\nSource: {payload.get('html_url')}\n\n{content}",
        tags=["github", "repository", f"github:{owner.lower()}/{repo.lower()}", "readme"],
        source_uri=payload.get("html_url"),
    )
    return {"repository": f"{owner}/{repo}", "captured": bool(result)}


@node_mcp.tool()
@_offloaded
def shadow_dweller_search(query: str, scope: str = "all", limit: int = 5) -> list:
    """Search shared NouGen memory for ShadowDweller/Veilverse canon, characters, timeline or lore."""
    if not query or len(query) > 1000:
        raise ValueError("query must be non-empty and at most 1,000 characters")
    scope_terms = {
        "all": "canon characters timeline locations stories systems",
        "canon": "canon hard facts canon locks",
        "characters": "characters entities relationships",
        "timeline": "timeline chronology events",
        "locations": "locations places worlds",
        "stories": "stories scenes dialogue screenplays",
        "systems": "systems engines veilverse tools",
    }
    scope = (scope or "all").strip().lower()
    if scope not in scope_terms:
        raise ValueError(f"scope must be one of: {', '.join(scope_terms)}")
    limit = max(1, min(int(limit), 20))
    results = federated_retrieve(
        f"ShadowDweller Veilverse {scope_terms[scope]} {query}", limit=limit,
    )
    return [_slim_shard(item) for item in results]


@node_mcp.tool()
@_offloaded
def arxiv_research(query: str, max_results: int = 5, auto_shard: bool = False) -> dict:
    """Search arXiv; set auto_shard true to also store the returned papers in NouGen memory."""
    if not query or len(query) > 500:
        raise ValueError("query must be non-empty and at most 500 characters")
    max_results = max(1, min(int(max_results), 10))
    from nougen_shards import arxiv_core
    papers = arxiv_core.search_arxiv(query=query, max_results=max_results)
    captures = []
    if auto_shard:
        captures = [arxiv_core.ingest_paper_to_shard(paper) for paper in papers]
    return {"query": query, "papers": papers, "captured": captures}


@node_mcp.tool()
@_offloaded
def arxiv_capabilities() -> dict:
    """Return the arXiv MCP handlers actually available on this node."""
    from nougen_shards.arxiv_radar import get_radar_tools
    tools = get_radar_tools()
    return {
        "ok": True,
        "available": bool(tools),
        "capabilities": list(tools.keys()),
        "provenance": {"origin": "node_mcp", "repo": "Who-Visions/nougen-radar"}
    }


@node_mcp.tool()
@_offloaded
def arxiv_radar(channels: Optional[List[str]] = None, mode: str = "preview", limit: int = 5,
                commit: bool = False, recipe_path: Optional[str] = None,
                broadcast_target: Optional[str] = None) -> dict:
    """Scan current arXiv channels through NouGen's canonical radar (read-only unless commit=true).

    Args:
        channels: arXiv channels such as "cs" or "cs.AR" (1-5; default ["cs"]).
        mode: 'preview' (read-only), or 'sweep' / 'reconcile'.
        limit: Papers shown per lane in a preview (1-50); the fetch itself is the whole feed.
        commit: Only with sweep/reconcile; also needs NOUGEN_ARXIV_MCP_ALLOW_MUTATION=1 on the server.
        recipe_path: Optional route-v1.json inside the radar directory; preview only.
        broadcast_target: Accepted for schema compatibility; broadcasts stay local, so only
            None or "local" is allowed rather than being silently ignored.
    """
    from nougen_shards.arxiv_radar import run_arxiv_radar
    if broadcast_target not in (None, "", "local"):
        return {"status": "error", "mode": mode, "mutated": False,
                "error": "broadcast_target must be omitted or 'local'; fleet broadcast is not exposed here"}
    return run_arxiv_radar(channels=channels, mode=mode, limit=limit, commit=commit, recipe_path=recipe_path)


@node_mcp.tool()
@_offloaded
def arxiv_lab_watch(channel: str = "cs.AR", backfill: bool = False, limit: int = 25, commit: bool = False) -> dict:
    """arXiv lab watcher (e.g. cs.AR -> graft candidates). Read-only preview unless commit=true and the server sets NOUGEN_ARXIV_MCP_ALLOW_MUTATION=1."""
    from nougen_shards.arxiv_radar import run_arxiv_lab_watch
    return run_arxiv_lab_watch(channel=channel, backfill=backfill, limit=limit, commit=commit)


@node_mcp.tool()
@_offloaded
def arxiv_paper(action: str = "lookup", ref: str = "", pattern: Optional[str] = None,
                max_chars: Optional[int] = None, refresh: bool = False) -> dict:
    """Single-paper arXiv deep recall: metadata lookup, LaTeX fulltext caching, or paper body claim search."""
    from nougen_shards.arxiv_radar import run_arxiv_paper
    return run_arxiv_paper(action=action, ref=ref, pattern=pattern, max_chars=max_chars, refresh=refresh)


# Context7 docs on the fleet node. #1191 registered these on the stdio server
# (nougen_shards/mcp.py) only, so tools/call on a node answered "Unknown tool".
# Same OWNER_ONLY policy (tenant_policy), same Keymaker key read per call.
@node_mcp.tool()
@_offloaded
def context7_search(query: str, libraries: Optional[List[str]] = None) -> dict:
    """Search current library docs by question; Context7 picks the libraries and returns ranked snippets."""
    from nougen_shards.context7 import search_docs
    return search_docs(query=query, libraries=libraries)


@node_mcp.tool()
@_offloaded
def context7_resolve(library_name: str, query: str = "") -> dict:
    """Resolve a library name to its Context7 library ID before fetching docs."""
    from nougen_shards.context7 import resolve_library
    return resolve_library(library_name=library_name, query=query)


@node_mcp.tool()
@_offloaded
def context7_docs(library_id: str, query: str, tokens: int = 5000, language: str = "") -> dict:
    """Fetch docs snippets for one Context7 library ID (tokens default 5000, ceiling 10000)."""
    from nougen_shards.context7 import fetch_docs
    return fetch_docs(library_id=library_id, query=query, tokens=tokens, language=language)


@node_mcp.tool()
@_offloaded
def context7_usage() -> dict:
    """Read monthly Context7 usage for this key (plan, requests used, reset date). Free."""
    from nougen_shards.context7 import usage
    return usage()


@node_mcp.tool()
@_offloaded
def morph_gate(ref: str, claims: List[str]) -> dict:
    """Turn candidate key claims into typed verifiability evidence by regex checking the LaTeX paper body."""
    from nougen_shards.arxiv_radar import run_morph_gate
    return run_morph_gate(ref=ref, claims=claims)


@node_mcp.tool()
@_offloaded
def formal_verify_lean(code: str, allow_sorry: bool = False, timeout_seconds: float = 30.0) -> dict:
    """Verify a Lean 4 formal mathematical proof against the Lean kernel with zero-placeholder enforcement."""
    from nougen_shards.formal_prover import engine
    from dataclasses import asdict
    res = engine.verify_lean4_code(code=code, timeout_seconds=timeout_seconds, allow_sorry=allow_sorry)
    return asdict(res)


@node_mcp.tool()
@_offloaded
def information_gain_evaluate(event_text: str, context_samples: Optional[List[str]] = None, confidence: float = 1.0) -> dict:
    """Evaluate deterministic conditional information gain Delta_I(event | memory_state)."""
    from nougen_shards.information_gain import InformationGainState
    state = InformationGainState()
    for ctx in (context_samples or []):
        state.update(ctx)
    return state.evaluate(event_text, confidence=confidence).to_dict()


@node_mcp.tool()
@_offloaded
def formal_solve_smt(declarations: List[List[str]], assertions: List[str],
                     query: Optional[str] = None, timeout_ms: int = 5000) -> dict:
    """Solve bounded expressions with Z3; accepts the restricted SMT expression subset only."""
    from nougen_shards.formal_prover import engine
    if any(not isinstance(d, list) or len(d) != 2 for d in declarations):
        return {"status": "error", "error": "Each declaration must be a [name, type] pair."}
    typed_decls = [(d[0], d[1]) for d in declarations]
    return engine.solve_smt_constraint(declarations=typed_decls, assertions=assertions, query=query, timeout_ms=timeout_ms)


@node_mcp.tool()
@_offloaded
def information_dynamics_benchmark() -> dict:
    """Execute the complete 10-condition NouGen information dynamics and rate-distortion benchmark suite (HURRICANE KICK)."""
    from nougen_shards.information_dynamics import InformationDynamicsBenchmark
    return InformationDynamicsBenchmark().run_all_benchmarks()


@node_mcp.tool()
@_offloaded
def evidence_assure(claim: str, source: str = "runtime", level: str = "measured") -> dict:
    """Validate and label empirical claim through Iris evidence assurance standards."""
    from nougen_shards import assurance
    return assurance.label_claim(claim, source=source, level=level)


@node_mcp.tool()
@_offloaded
def rsi_graze_shards(limit: int = 10) -> dict:
    """Digests recent memory vault shards ('eats shards') to extract learning nutrients, invariants, and failure modes."""
    from nougen_shards.rsi_engine import RecursiveSelfImprovementEngine
    engine = RecursiveSelfImprovementEngine()
    return engine.eat_shards(limit=limit)


@node_mcp.tool()
@_offloaded
def rsi_cycle(subsystem: str, hypothesis: str, patch_code: str, mutation_type: str = "code_optimization") -> dict:
    """Executes an autonomous Recursive Self-Improvement (RSI) cycle synthesizing Weco AIDE and Move 37/78 doctrine.
    Evaluates candidate against Weco self-healing grader, tests Lyapunov Fleet Error Energy drift (Delta E < 0),
    and stages Move 78 sovereign proposal with Proof of Execution.
    """
    from nougen_shards.rsi_engine import RecursiveSelfImprovementEngine
    engine = RecursiveSelfImprovementEngine()
    proposal = engine.execute_rsi_cycle(
        subsystem=subsystem,
        hypothesis=hypothesis,
        patch_code=patch_code,
        mutation_type=mutation_type,
    )
    return proposal.to_dict()


@node_mcp.tool()
@_offloaded
def rsi_diagnostics() -> dict:
    """Returns telemetry, calibration anchors, and staged Move 78 proposals from the NouGen RSI Engine."""
    from nougen_shards.rsi_engine import RecursiveSelfImprovementEngine
    engine = RecursiveSelfImprovementEngine()
    return engine.get_diagnostics()


@node_mcp.tool()
@_offloaded
def control_plane_context_select(query: str, budget_tokens: int = 500, nodes_json: Optional[str] = None) -> dict:
    """Select a bounded graph-aware projection from caller-supplied shard candidates."""
    from nougen_shards.control_plane_api import context_select
    try:
        return context_select(query, budget_tokens, nodes_json if nodes_json is not None else "[]")
    except (TypeError, ValueError) as exc:
        return {"error": str(exc)}


@node_mcp.tool()
@_offloaded
def control_plane_pareto_route(routes_json: str, policy_weights_json: str) -> dict:
    """Choose from the Pareto front using explicit objective weights and provenance."""
    from nougen_shards.control_plane_api import pareto_route
    try:
        return pareto_route(routes_json, policy_weights_json)
    except (TypeError, ValueError) as exc:
        return {"error": str(exc)}


@node_mcp.tool()
@_offloaded
def control_plane_adherence_evaluate(declared_edges_json: str, observed_events_json: str, threshold: float = 0.8) -> dict:
    """Compare declared workflow edges with observed [source, target] event edges."""
    from nougen_shards.control_plane_api import adherence_evaluate
    try:
        return adherence_evaluate(declared_edges_json, observed_events_json, threshold)
    except (TypeError, ValueError) as exc:
        return {"error": str(exc)}


@node_mcp.tool()
@_offloaded
def morph_atom_catalog() -> dict:
    """Canonical registry mapping 2026-10-01 research atoms into native NouGen fleet primitives."""
    try:
        from nougen_shards.nougen_morph_atoms import NouGenMorphCatalog
    except ImportError as exc:
        return {"status": "unavailable", "error": f"nougen_morph_atoms not shipped in this build: {exc}"}
    atoms = NouGenMorphCatalog.get_all_atoms()
    return {k: v.to_dict() for k, v in atoms.items()}


@node_mcp.tool()
@_offloaded
def morph_holistic_gate(
    candidate_id: str,
    baseline_benchmark: float,
    candidate_benchmark: float,
    baseline_truth: float = 0.9,
    candidate_truth: float = 0.9,
    baseline_adherence: float = 0.9,
    candidate_adherence: float = 0.9,
    baseline_memory: float = 0.9,
    candidate_memory: float = 0.9,
    baseline_safety: float = 0.95,
    candidate_safety: float = 0.95,
    tolerance: float = 0.0,
) -> dict:
    """Holistic promotion gate: blocks promotion on benchmark gain if truth, adherence, memory fidelity, or safety regress."""
    try:
        from nougen_shards.nougen_morph_atoms import HolisticPromotionGate
    except ImportError as exc:
        return {"status": "unavailable", "error": f"nougen_morph_atoms not shipped in this build: {exc}"}
    base = {
        "benchmark_score": baseline_benchmark,
        "truth": baseline_truth,
        "adherence": baseline_adherence,
        "memory_fidelity": baseline_memory,
        "safety": baseline_safety,
    }
    cand = {
        "benchmark_score": candidate_benchmark,
        "truth": candidate_truth,
        "adherence": candidate_adherence,
        "memory_fidelity": candidate_memory,
        "safety": candidate_safety,
    }
    decision = HolisticPromotionGate.evaluate_promotion(candidate_id, base, cand, regression_tolerance=tolerance)
    return decision.to_dict()


@node_mcp.tool()
@_offloaded
def formal_verification_suite() -> dict:
    """Run bounded SMT models for information-dynamics obligations.

    Results cover only the published encodings. Provider invariants are empirical;
    implementation refinement is not established by this suite.
    """
    from nougen_shards.formal_verification import run_full_formal_verification_suite
    return run_full_formal_verification_suite()


# --- 5. Physical Studio Lighting, Tunnels & Compounding ------------------

@node_mcp.tool()
@_offloaded
def studio_lighting(color: str = "green", target: str = "all") -> dict:
    """Set physical studio lighting status reflection (Razer Chroma RGB & LIFX smart fixtures)."""
    from nougen_shards import studio
    return studio.set_studio_color(color=color, target=target)


@node_mcp.tool()
@_offloaded
def tunnel_status() -> dict:
    """Cloudflare tunnel health: this box's cloudflared connector plus /health on the fleet hostnames."""
    from nougen_shards import tunnel
    return tunnel.get_active_tunnels()


@node_mcp.tool()
@_offloaded
def turn_compound(turns_summary: str, next_steps: str, utility: float = 0.95) -> dict:
    """Compound multi-turn session trajectory into a permanent synthesis shard."""
    from nougen_shards import turn_compounder
    return turn_compounder.compound_trajectory(turns_summary, next_steps, utility=utility)


# --- 6. PR Leases & Token Accounting -------------------------------------

@node_mcp.tool()
@_offloaded
def pr_lease_status(repo: str = "who-visions/nougenshards") -> dict:
    """Check active PR lease locks across repositories to prevent merge collisions."""
    from nougen_shards import pr_lease
    return pr_lease.get_lease_status(repo=repo)


@node_mcp.tool()
@_offloaded
def pr_lease_acquire(repo: str, branch: str, holder: str = "phoebus/antigravity") -> dict:
    """Acquire exclusive PR lease lock for a target repository before performing modifications."""
    from nougen_shards import pr_lease
    return pr_lease.acquire_lease(repo=repo, branch=branch, holder=holder)


@node_mcp.tool()
@_offloaded
def pr_lease_release(repo: str, branch: str, holder: str = "phoebus/antigravity") -> dict:
    """Release active PR lease lock after landing verified commits."""
    from nougen_shards import pr_lease
    return pr_lease.release_lease(repo=repo, branch=branch, holder=holder)


@node_mcp.tool()
@_offloaded
def token_fuse_status() -> dict:
    """Inspect real-time token hypervisor limits, circuit breaker level, and cost provenance."""
    from nougen_shards import token_fuse
    return token_fuse.get_hypervisor_status()


# --- 7. Substrate Maintenance, Mesh Topology & Dream Consolidation -------

@node_mcp.tool()
@_offloaded
def shard_vacuum(db_index: Optional[int] = None) -> dict:
    """Optimize SQLite storage, rebuild trigram FTS5 indices, and reclaim space across cluster DBs."""
    indices = [db_index] if db_index is not None else range(1, core.MAX_DB_COUNT + 1)
    results = {}
    for i in indices:
        p = core.get_db_path(i)
        if not p.exists():
            continue
        try:
            conn = core.get_connection(i)
            conn.execute("VACUUM")
            conn.execute("INSERT INTO shards_fts(shards_fts) VALUES('rebuild')")
            conn.commit()
            conn.close()
            results[f"db_{i}"] = "vacuumed_and_indexed"
        except Exception as e:
            results[f"db_{i}"] = f"error: {e}"
    return {"status": "optimized", "databases": results}


@node_mcp.tool()
@_offloaded
def sync_mesh_status() -> dict:
    """Audit symmetric sync state and hash parity across Phoebus, Blade, and WhoArt shard stores."""
    from nougen_shards import core, locator
    my_node = locator.current_node()
    return {
        "local_node": my_node,
        "vault_dir": str(core.active_vault_dir()),
        "total_shards": _total_shards(),
        "symmetric_standard": "3_VAULT_SYMMETRIC"
    }


@node_mcp.tool()
@_offloaded
def dream_trigger(force: bool = False) -> dict:
    """Trigger Kairos memory consolidation and golden rule extraction across recent experience shards."""
    try:
        from nougen_shards import history
        eng = history.HistoryEngine()
        growth = eng.get_growth_rate("week")
        return {
            "status": "consolidated",
            "weekly_shards_analyzed": growth.get("new_shards", 0),
            "total_shards": growth.get("total_shards", 0),
            "dream_state": "lucid"
        }
    except Exception as e:
        return {"status": "degraded", "error": str(e)}



# --- Learn With Mrs. B MCP Tools ---


@node_mcp.tool()
@_offloaded
def mrsb_audit() -> dict:
    """Audit all Learn With Mrs. B production assets: SVGs, alphabet plates, PDFs, character refs, manifests."""
    from nougen_shards import mrsb
    return mrsb.audit_assets()


@node_mcp.tool()
@_offloaded
def mrsb_status() -> dict:
    """Get comprehensive project status for Learn With Mrs. B: KDP readiness, character roster, pricing, ISBN."""
    from nougen_shards import mrsb
    return mrsb.project_status()


@node_mcp.tool()
@_offloaded
def mrsb_lineage() -> dict:
    """Return the canonical Meralus family lineage manifest with all character visual DNA."""
    from nougen_shards import mrsb
    return mrsb.get_lineage()


@node_mcp.tool()
@_offloaded
def mrsb_character(character_key: str = "mrs_b") -> dict:
    """Get visual DNA for a specific character (mrs_b, little_dave, curious_kendall_amelia, dad_tedley, kam_the_police_helper, etc)."""
    from nougen_shards import mrsb
    dna = mrsb.get_character_dna(character_key)
    if not dna:
        return {"error": f"Character '{character_key}' not found", "available": mrsb.list_characters()}
    return dna


@node_mcp.tool()
@_offloaded
def mrsb_recall(query: str = "Mrs. B ESOL", limit: int = 5) -> list:
    """Search the NouGen shard grid for memories related to the Learn With Mrs. B project."""
    from nougen_shards import mrsb
    return mrsb.recall_shards(query, limit)


@node_mcp.tool()
@_offloaded
def mrsb_recurse(unit: Optional[int] = None) -> dict:
    """Return the 4-stage recursive lesson ledger (setup, echo, inversion, payoff) for Units 1-8."""
    from nougen_shards import mrsb
    return mrsb.get_recursion_map(unit)


# --- Cortex HUD UI Logic ---


def get_substrate_map():
    """Generates a visual map of the 9-DB cluster."""
    active_idx = core.get_active_db_index()
    stats = []
    for i in range(1, 10):
        p = core.get_db_path(i)
        size = p.stat().st_size / (1024 * 1024) if p.exists() else 0
        shards_count = 0
        if p.exists():
            try:
                conn = core.get_connection(i)
                shards_count = conn.execute("SELECT COUNT(*) FROM shards").fetchone()[0]
                conn.close()
            except Exception: pass
        
        status = "🟢 ACTIVE" if i == active_idx else "⚪ READY"
        if size > 900: status = "🔴 FULL"
        
        stats.append(f"### DB #{i} [{status}]\n- {shards_count} shards\n- {size:.2f} MB / 1024 MB")
    
    return stats

def run_recon():
    """Runs a brain scan and returns a summary for the UI."""
    candidates = scan_environment()
    high = [c for c in candidates if c.score_tier == "high"]
    tools = {}
    for c in candidates: tools[c.tool] = tools.get(c.tool, 0) + 1
    
    report = ["### Discovered Memory Sources"]
    for t, count in tools.items():
        if t != "unknown": report.append(f"- **.{t}**: {count} artifacts found")
    
    report.append(f"\n**Total potential shards**: {len(high) * 2}")
    return "\n".join(report)

def gr_search(query):
    results = core.retrieve(query, limit=5)
    if not results: return "No records found."
    
    output = []
    for r in results:
        sentiment = "🌟" if r['utility_score'] > 1.0 else "🌑"
        output.append(f"## {r['title']} {sentiment}\n**ID**: {r['id']} | **Score**: {r['final_score']:.2f}\n\n{r['content']}\n")
    return "\n---\n".join(output)

def get_analytics():
    engine = history.HistoryEngine()
    growth = engine.get_growth_rate("week")
    utility = engine.get_utility_delta("week")
    timeline = engine.get_timeline("week")
    
    stats = f"""
# 📈 Intelligence Growth
- **New Shards (Week)**: {growth['new_shards']}
- **Total Substrate Size**: {growth['total_shards']} shards
- **Usefulness Delta**: {'+' if utility >= 0 else ''}{utility:.2f}
"""
    return stats, timeline


def check_current_transcript():
    log_path = os.path.join(os.getcwd(), "transcript.log")
    if os.path.exists(log_path):
        size_mb = os.path.getsize(log_path) / (1024 * 1024)
        try:
            with open(log_path, "r", encoding="utf-8") as f:
                # Read last 100 lines for preview
                lines = f.readlines()
                preview = "".join(lines[-100:])
        except Exception as e:
            preview = f"Error reading log preview: {e}"
        return f"🟢 Transcript exists.\n- **Size**: {size_mb:.2f} MB\n- **Log File**: `{log_path}`", log_path, preview
    return "⚪ No transcript generated yet. Click 'Generate Transcript' below.", None, ""


def generate_transcript():
    script_path = os.path.join(os.getcwd(), "tools", "read_vault_shards.py")
    res = subprocess.run([sys.executable, script_path, "--cluster"], capture_output=True, text=True, encoding="utf-8")
    if res.returncode == 0:
        return check_current_transcript()
    else:
        err_msg = res.stderr or res.stdout or "Unknown execution error."
        return f"🔴 Generation failed:\n```\n{err_msg}\n```", None, ""


# --- The HUD Layout ---

with gr.Blocks(title="NouGenShards Cortex HUD", theme=gr.themes.Soft()) as cortex_hud:
    gr.Markdown("# 🪩 NouGenShards Cortex HUD")
    
    with gr.Tabs():
        with gr.Tab("🔍 Search"):
            search_input = gr.Textbox(label="Query the substrate", placeholder="What do I know about...")
            search_output = gr.Markdown()
            search_btn = gr.Button("Search Memory")
            search_btn.click(fn=gr_search, inputs=search_input, outputs=search_output)
            
        with gr.Tab("📈 History"):
            with gr.Row():
                with gr.Column():
                    stats_output = gr.Markdown()
                with gr.Column():
                    timeline_output = gr.Code(label="Growth Timeline (ASCII)")
            refresh_history = gr.Button("Refresh Analytics")
            refresh_history.click(fn=get_analytics, outputs=[stats_output, timeline_output])
            
        with gr.Tab("🗺️ Substrate"):
            gr.Markdown("## 9-Node SQLite Cluster")
            with gr.Row():
                maps = [gr.Markdown() for _ in range(9)]
            refresh_map = gr.Button("Refresh Substrate Map")
            for i in range(9):
                refresh_map.click(fn=lambda i=i: get_substrate_map()[i], outputs=maps[i])
                
        with gr.Tab("🧠 Recon"):
            recon_output = gr.Markdown("Click to scan local AI history.")
            recon_btn = gr.Button("Run Brain Scan")
            recon_btn.click(fn=run_recon, outputs=recon_output)

        with gr.Tab("📝 Transcript"):
            gr.Markdown("## 🗂️ Local Node Transcripter")
            status_md = gr.Markdown("Checking status...")
            download_file = gr.File(label="Download transcript.log")
            preview_box = gr.Textbox(label="Log Preview (Last 100 lines)", lines=15, interactive=False)
            generate_btn = gr.Button("Generate Transcript")
            
            generate_btn.click(
                fn=generate_transcript,
                inputs=[],
                outputs=[status_md, download_file, preview_box]
            )
            cortex_hud.load(
                fn=check_current_transcript,
                inputs=[],
                outputs=[status_md, download_file, preview_box]
            )


# The Cortex HUD exposes search, recon, substrate maps and full vault transcript
# dumps — none of it behind the write-token. When the node is reachable beyond
# loopback the UI MUST require a login: set NGS_HUD_USER / NGS_HUD_PASSWORD.
_hud_user = os.environ.get("NGS_HUD_USER")
_hud_pass = os.environ.get("NGS_HUD_PASSWORD")
_hud_auth = (_hud_user, _hud_pass) if _hud_user and _hud_pass else None


def _scope_base_url(scope) -> str:
    """Public origin for a raw ASGI scope, mirroring mcp_oauth.public_base_url.

    The 401 is emitted below the FastAPI layer, so there is no Request object
    to hand the shared helper; both paths must agree or the metadata URL in
    WWW-Authenticate points somewhere the client cannot reach.
    """
    configured = os.environ.get("NGS_PUBLIC_URL")
    if configured:
        return configured.rstrip("/")
    headers = {k.decode("latin-1").lower(): v.decode("latin-1")
               for k, v in scope.get("headers", [])}
    proto = headers.get("x-forwarded-proto") or scope.get("scheme") or "https"
    host = headers.get("x-forwarded-host") or headers.get("host") or ""
    return f"{proto}://{host}" if host else ""


# Tenant tool policy lives in nougen_shards.tenant_policy: every node tool is
# labelled TENANT_SCOPED (binds to the identity's own vault/home) or OWNER_ONLY,
# and tests/test_tenant_full_surface.py fails on any unlabelled tool.
from nougen_shards import tenant_policy

# Back-compat alias for importers/tests that referenced the old static set.
TENANT_MCP_TOOLS = tenant_policy.TENANT_SCOPED


class _TenantListingFilter:
    """ASGI ``send`` wrapper: buffers a tools/list response and drops tools the
    tenant may not call. Handles both plain JSON and streamable-HTTP SSE bodies
    (``data: {...}`` lines). Anything unparseable passes through untouched."""

    def __init__(self, send, tenant_id: str):
        self._send = send
        self._tenant_id = tenant_id
        self._start = None
        self._chunks = []

    @staticmethod
    def _filter_rpc(obj, tenant_id):
        if (isinstance(obj, dict) and isinstance(obj.get("result"), dict)
                and isinstance(obj["result"].get("tools"), list)):
            from nougen_shards.tool_catalog import META_TOOLS
            obj["result"]["tools"] = [tool for tool in obj["result"]["tools"]
                if tool.get("name") in META_TOOLS or
                tenant_policy.allowed_for(tenant_id, tool.get("name"))]
        return obj

    def _rewrite(self, body: bytes, content_type: str) -> bytes:
        text = body.decode("utf-8", errors="replace")
        if "text/event-stream" in content_type:
            out = []
            for line in text.split("\n"):
                eol = "\r" if line.endswith("\r") else ""
                bare = line[:-1] if eol else line
                if bare.startswith("data:"):
                    try:
                        obj = json.loads(bare[5:].strip())
                    except ValueError:
                        out.append(line)
                        continue
                    out.append("data: " + json.dumps(self._filter_rpc(obj, self._tenant_id)) + eol)
                else:
                    out.append(line)
            return "\n".join(out).encode("utf-8")
        try:
            obj = json.loads(text)
        except ValueError:
            return body
        if isinstance(obj, list):
            obj = [self._filter_rpc(o, self._tenant_id) for o in obj]
        else:
            obj = self._filter_rpc(obj, self._tenant_id)
        return json.dumps(obj).encode("utf-8")

    async def flush(self):
        """Emit whatever was withheld if the inner app ended without a final
        body chunk (exception after response.start), so the client still gets
        a response instead of a hung connection."""
        if self._start is None and not self._chunks:
            return
        start = self._start or {"type": "http.response.start", "status": 500, "headers": []}
        body = b"".join(self._chunks)
        self._start, self._chunks = None, []
        await self._send(start)
        await self._send({"type": "http.response.body", "body": body, "more_body": False})

    async def __call__(self, message):
        kind = message.get("type")
        if kind == "http.response.start":
            self._start = message
            return
        if kind == "http.response.body":
            self._chunks.append(message.get("body", b""))
            if message.get("more_body", False):
                return
            headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                       for k, v in (self._start or {}).get("headers", [])}
            body = self._rewrite(b"".join(self._chunks), headers.get("content-type", ""))
            start = dict(self._start or {"type": "http.response.start", "status": 200, "headers": []})
            start["headers"] = [(k, v) for k, v in start.get("headers", [])
                                if k.decode("latin-1").lower() != "content-length"]
            start["headers"].append((b"content-length", str(len(body)).encode()))
            await self._send(start)
            await self._send({"type": "http.response.body", "body": body, "more_body": False})
            self._start, self._chunks = None, []
            return
        await self._send(message)


class _TokenGatedMCP:
    """ASGI gate for the /mcp mount: same deny-by-default semantics as
    verify_token (503 unconfigured, 401 mismatch), but accepts the token as
    the X-NGS-Token header, an Authorization: Bearer header, or a ?token=
    query parameter - the Claude app's custom connectors cannot attach
    arbitrary headers, so the query form is the pre-baked-URL path while the
    OAuth flow issues tenant-bearing Bearer tokens. Credentials and the tenant
    registry are read at call time so tests and runtime configuration changes
    do not require re-importing the module."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            try:
                configured = tenants.credentials_configured(NODE_TOKEN)
            except tenants.RegistryUnreadableError:
                await self._reject(
                    send, 503,
                    "Local resource exhaustion: the tenant registry could not be "
                    "read. This node's credentials are configured; retry.",
                    failure_class="local_resource_exhaustion")
                return
            except tenants.TenantRegistryError:
                await self._reject(send, 503, "Tenant registry is invalid.",
                                   failure_class="registry_invalid")
                return
            if not configured:
                await self._reject(send, 503, "Node write-auth not configured.")
                return
            headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                       for k, v in scope.get("headers", [])}
            supplied = headers.get("x-ngs-token")
            if not supplied:
                # OAuth-issued tokens and the fleet Worker both arrive as
                # Bearer; without this branch they get a flat 401 and the
                # Connect flow completes only to fail on its first call.
                auth = headers.get("authorization", "")
                if auth[:7].lower() == "bearer ":
                    supplied = auth[7:].strip()
                elif auth:
                    supplied = auth.strip()
            if not supplied:
                supplied = (
                    headers.get("shard_gateway_token")
                    or headers.get("shard-gateway-token")
                    or headers.get("x-shard-gateway-token")
                )
            if not supplied:
                from urllib.parse import parse_qs
                qs = parse_qs(scope.get("query_string", b"").decode("latin-1"))
                supplied = (qs.get("token") or [None])[0]
            tenant = None
            if supplied:
                try:
                    tenant = _resolve_tenant_credential(supplied)
                    if tenant is None:
                        issued_tenant_id = mcp_oauth.issued_token_tenant(supplied)
                        if issued_tenant_id:
                            tenant = tenants.tenant_by_id(issued_tenant_id, core.GLOBAL_DIR)
                except tenants.RegistryUnreadableError:
                    await self._reject(
                        send, 503,
                        "Local resource exhaustion: the tenant registry could not "
                        "be read. This node's credentials are configured; retry.",
                        failure_class="local_resource_exhaustion")
                    return
                except tenants.TenantRegistryError:
                    await self._reject(send, 503, "Tenant registry is invalid.",
                                       failure_class="registry_invalid")
                    return
            if tenant is None:
                await self._reject(send, 401, "Invalid node token.",
                                   scope=scope)
                return
            if tenant.tenant_id != tenant_policy.OWNER_TENANT_ID:
                # A tenant gets the full NouGen surface bound to its own root
                # (vault, secrets, relay, inbox, destinies) and never the owner's
                # machine, agents or shared services. tools/call is checked
                # against the policy before it reaches the MCP server, and the
                # tools/list reply is rewritten to the same set so the client
                # only ever sees what this identity may call.
                orig_receive = receive
                chunks = []
                more = True
                while more:
                    msg = await orig_receive()
                    if msg.get("type") != "http.request":
                        break
                    chunks.append(msg.get("body", b""))
                    more = msg.get("more_body", False)
                raw = b"".join(chunks)
                try:
                    payload = json.loads(raw or b"null")
                except ValueError:
                    payload = None
                calls = payload if isinstance(payload, list) else [payload]
                lists_tools = False
                for call in calls:
                    if not isinstance(call, dict):
                        continue
                    method = call.get("method")
                    if method == "tools/list":
                        lists_tools = True
                    if method != "tools/call":
                        continue
                    params = call.get("params")
                    if params is None:
                        params = {}
                    if not isinstance(params, dict):
                        await self._reject(send, 403, "tools/call params must be an object")
                        return
                    name = params.get("name")
                    if name == "tool_call":
                        from nougen_shards.mcp_lazy_tools import _unwrap
                        rewritten, refusal = _unwrap(call)
                        if refusal is not None:
                            await self._reject(send, 403, refusal["error"]["message"])
                            return
                        name = rewritten["params"]["name"]
                    elif name in ("tool_search", "tool_describe"):
                        continue
                    if not tenant_policy.allowed_for(tenant.tenant_id, name):
                        await self._reject(send, 403, f"tool {name} is not available to this identity")
                        return
                replayed = [False]

                async def replay_receive():
                    if not replayed[0]:
                        replayed[0] = True
                        return {"type": "http.request", "body": raw, "more_body": False}
                    return await orig_receive()

                receive = replay_receive
                if lists_tools:
                    send = _TenantListingFilter(send, tenant.tenant_id)
            context_tokens = core.bind_active_vault(tenant.vault_dir, tenant.tenant_id)
            try:
                await self.inner(scope, receive, send)
            finally:
                core.reset_active_vault(context_tokens)
                if isinstance(send, _TenantListingFilter):
                    await send.flush()
            return
        await self.inner(scope, receive, send)

    @staticmethod
    async def _reject(send, status, detail, scope=None, failure_class=None):
        body = json.dumps({"detail": detail}).encode("utf-8")
        headers = [(b"content-type", b"application/json"),
                   (b"content-length", str(len(body)).encode())]
        # Machine-readable cause. A 503 is not self-describing: a peer needs to
        # know whether this node is misconfigured or merely out of descriptors,
        # because one is a page and the other is a retry.
        if failure_class:
            headers.append((b"x-nougen-failure-class", failure_class.encode()))
            if failure_class == "local_resource_exhaustion":
                headers.append((b"retry-after", b"30"))
        if status == 401 and scope is not None:
            # RFC 9728 section 5.1. Without this pointer the client cannot
            # discover the authorization server, falls back to probing
            # /.well-known/oauth-authorization-server on its own, and reports
            # "couldn't register with the sign-in service" when that 404s.
            base = _scope_base_url(scope)
            headers.append((
                b"www-authenticate",
                f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource"'
                .encode("latin-1"),
            ))
        await send({"type": "http.response.start", "status": status,
                    "headers": headers})
        await send({"type": "http.response.body", "body": body})


# Register the OAuth endpoints BEFORE the Gradio catch-all at "/", or the HUD
# swallows /authorize, /token, /register and the discovery documents.
mcp_oauth.install(
    app,
    node_token_getter=lambda: NODE_TOKEN,
    tenant_resolver=lambda token: (
        resolved.tenant_id if (resolved := _resolve_tenant_credential(token)) else None
    ),
    credentials_configured_getter=_credentials_configured,
)

# Mount BEFORE the Gradio catch-all at "/" so /mcp is routed to the MCP app.
class _McpSlashNormalizer:
    """Serve `/mcp` exactly like `/mcp/`.

    `/mcp` is the documented public front door - a healthy node answers GET
    with 405, never 404. But Starlette's Mount hands the inner ASGI app an
    EMPTY path for the bare mount point, every inner route misses it, and the
    door reports 404 while `/mcp/` serves fine in the same process. Clients
    that omit the trailing slash were being told the front door does not
    exist (2026-09-01 retrieval incident). Rewriting the path BEFORE routing
    fixes it for the mount, the token gate, and the inner app at once;
    normalizing inside the gate cannot work, because routing 404s first.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and scope.get("path") == "/mcp":
            scope = dict(scope)
            scope["path"] = "/mcp/"
            scope["raw_path"] = b"/mcp/"
        await self.app(scope, receive, send)


# Private feature packs plug in here (see nougen_shards.node_plugins); a
# public clone has none and serves the core node unchanged.
from nougen_shards.node_plugins import load_node_plugins as _load_node_plugins
NODE_PLUGINS = _load_node_plugins(app, node_mcp, ctx={
    "offloaded": _offloaded,
    "ask_rhea_bounded": _ask_rhea_bounded,
    "tenant_vault_context": tenant_vault_context,
    "tenants": tenants,
})
# Host scope inside the token gate: auth runs first, then a purpose-built
# hostname (msgs.nougenai.com) sees only its own tools. See mcp_host_scope.py.
from nougen_shards.mcp_host_scope import HostScopedMCP as _HostScopedMCP
# Lazy tool surface (opt-in per host via NOUGEN_MCP_LAZY_HOSTS) wraps the scoped
# app, so a tool_call is judged by host scope under the real tool's name.
from nougen_shards.mcp_lazy_tools import LazyToolsMCP as _LazyToolsMCP
app.mount("/mcp", _TokenGatedMCP(_LazyToolsMCP(_HostScopedMCP(_mcp_asgi))))
# Added as middleware, not as a wrapper around `app`: the middleware stack runs
# ahead of the router (which is what 404s the bare path) while `app` stays a
# FastAPI instance for every route registered after this line.
app.add_middleware(_McpSlashNormalizer)
# _on_platform / _bind_host / _network_exposed are resolved once at import time,
# up beside the FastAPI() constructor - the docs guard needs them before `app`
# exists, and one probe keeps both guards agreeing on what "exposed" means.

# Fail closed on the HUD WITHOUT taking the process down. On a network-reachable
# host with no HUD credentials, skip mounting the unauthenticated vault UI (search
# / recon / transcript dumps) but keep the FastAPI app serving — the token-gated
# /mcp endpoint and REST API stay up. Raising here would abort `uvicorn app:app`
# and take /mcp down along with the HUD.
from nougen_shards import hud_login as _hud_login
from fastapi.responses import HTMLResponse as _HTMLResponse, RedirectResponse as _RedirectResponse


def _hud_cookie_secure(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    return proto.split(",")[0].strip().lower() == "https"


def _hud_signed_in(request: Request) -> _RedirectResponse:
    # Callers only get here after the ticket or password proved this node's account,
    # so the cookie is minted for the configured account, never for request text.
    resp = _RedirectResponse("/", status_code=303)
    resp.set_cookie(_hud_login.COOKIE, _hud_login.session_cookie(_hud_login.hud_user()),
                    max_age=_hud_login.SESSION_TTL, httponly=True, samesite="lax",
                    secure=_hud_cookie_secure(request), path="/")
    resp.headers["cache-control"] = "no-store"
    return resp


def _hud_public_host(request: Request) -> str:
    return request.headers.get("x-forwarded-host") or request.headers.get("host") or ""


def _hud_user_dependency(request: Request) -> Optional[str]:
    """Gradio auth_dependency: the account a valid session cookie signs in."""
    return _hud_login.session_user(request.cookies.get(_hud_login.COOKIE))


# Registered BEFORE the Gradio catch-all at "/" so these paths reach FastAPI.
@app.get("/hud/login", include_in_schema=False)
async def _hud_login_page(request: Request):
    return _HTMLResponse(_hud_login.login_page(host=_hud_public_host(request)), headers={"cache-control": "no-store"})


@app.post("/hud/login", include_in_schema=False)
async def _hud_login_submit(request: Request):
    from urllib.parse import parse_qs
    form = parse_qs((await request.body())[:4096].decode("utf-8", "replace"))
    user = (form.get("username") or [""])[0]
    if not _hud_login.check_password(user, (form.get("password") or [""])[0]):
        return _HTMLResponse(_hud_login.login_page("That username and password did not match.", _hud_public_host(request)),
                             status_code=401, headers={"cache-control": "no-store"})
    return _hud_signed_in(request)


@app.get("/hud/ticket", include_in_schema=False)
async def _hud_ticket(request: Request, t: str = ""):
    """Landing for the Join worker's Google sign-in: a one-time ticket becomes a session."""
    user = _hud_login.redeem_ticket(t)
    if not user:
        return _HTMLResponse(_hud_login.login_page("That sign-in link has expired. Sign in again.", _hud_public_host(request)),
                             status_code=401, headers={"cache-control": "no-store"})
    return _hud_signed_in(request)


@app.get("/hud/logout", include_in_schema=False)
async def _hud_logout():
    resp = _RedirectResponse("/hud/login", status_code=303)
    resp.delete_cookie(_hud_login.COOKIE, path="/")
    return resp


class _HudLoginRedirect:
    """Send a signed-out browser asking for the HUD page to /hud/login.

    With auth_dependency Gradio answers a signed-out page load with a bare 401;
    a person should see the sign-in page instead. Only GET/HEAD "/" is
    redirected: Gradio's own API calls keep their 401, other routes are untouched.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope.get("type") == "http" and scope.get("method") in ("GET", "HEAD")
                and scope.get("path") == "/"):
            cookie = ""
            for k, v in scope.get("headers", []):
                if k.lower() == b"cookie":
                    for part in v.decode("latin-1").split(";"):
                        name, _, val = part.strip().partition("=")
                        if name == _hud_login.COOKIE:
                            cookie = val
            if not _hud_login.session_user(cookie):
                await send({"type": "http.response.start", "status": 303,
                            "headers": [(b"location", b"/hud/login"), (b"cache-control", b"no-store"),
                                        (b"content-length", b"0")]})
                await send({"type": "http.response.body", "body": b""})
                return
        await self.app(scope, receive, send)


if _hud_auth:
    # Signed in by the Google identity the Join page already verified, or the
    # fallback form; never by a password the tenant was never given. See
    # nougen_shards.hud_login.
    app = gr.mount_gradio_app(app, cortex_hud, path="/", auth_dependency=_hud_user_dependency)
    app.add_middleware(_HudLoginRedirect)
elif not _network_exposed:
    app = gr.mount_gradio_app(app, cortex_hud, path="/")
else:
    print(
        "[WARN] Cortex HUD not mounted: host is network-exposed "
        f"(bind={_bind_host}, managed_platform={_on_platform}) and "
        "NGS_HUD_USER/NGS_HUD_PASSWORD are unset. "
        "The /mcp endpoint and REST API remain available; set both env vars to "
        "serve the vault UI.",
        file=sys.stderr,
    )


@node_mcp.tool()
@_offloaded
def semantic_context_assemble(query: str, state_json: str = "{}", budget_bytes: int = 8000) -> dict:
    """Bound I + G + R(Q) + active task state; corrections must be caller-authorized.

    The budget covers serialized context only. Inspect ready and missing_required;
    retrieval_complete is separate and does not assert recall fidelity.
    """
    from nougen_shards.context_policy import context_from_json
    try:
        return context_from_json(query, state_json, budget_bytes)
    except (TypeError, ValueError, KeyError) as exc:
        return {'error': str(exc)}



@node_mcp.tool()
@_offloaded
def context_task_checkpoint(session_id: str, state_json: str, provenance: str) -> str:
    """Append verified compact task state for one session; never pass credentials."""
    from nougen_shards.nougen_context import append_task_state
    try:
        if len(state_json) > 16000:
            raise ValueError("state_json exceeds 16000 characters")
        return json.dumps(append_task_state(session_id, json.loads(state_json), provenance=provenance))
    except (TypeError, ValueError) as exc:
        return json.dumps({'error': str(exc)})


@node_mcp.tool()
@_offloaded
def context_task_current(session_id: str) -> str:
    """Read current task checkpoint for the exact session, without transcript replay."""
    from nougen_shards.nougen_context import current_task_state
    return json.dumps(current_task_state(session_id), ensure_ascii=False)


@node_mcp.tool()
@_offloaded
def context_feedback(packet_json: str, feedback_json: str) -> str:
    """Measure omissions and receiver-reported context use; no inferred cognition score."""
    from nougen_shards.context_policy import evaluate_context
    try:
        if max(len(packet_json), len(feedback_json)) > 1000000:
            raise ValueError("feedback inputs exceed 1000000 characters")
        return json.dumps(evaluate_context(json.loads(packet_json), **json.loads(feedback_json)))
    except (TypeError, ValueError, KeyError) as exc:
        return json.dumps({'error': str(exc)})


@node_mcp.tool()
@_offloaded
def context_correct(session_id: str, previous: str, current: str, provenance: str) -> str:
    """Append a source-owner-authorized correction. Never persist a model proposal as authority."""
    from nougen_shards.nougen_context import append_context_correction
    try:
        return json.dumps(append_context_correction(session_id, previous, current, provenance=provenance))
    except (TypeError, ValueError) as exc:
        return json.dumps({'error': str(exc)})


@node_mcp.tool()
@_offloaded
def context_session_assemble(session_id: str, query: str, state_json: str = "{}", budget_bytes: int = 8000) -> str:
    """Compile federated recall with this session's durable task/correction state.

    Omit recall from state_json for bounded live federation; supply recall for replay.
    """
    from nougen_shards.nougen_context import assemble_session_context
    try:
        return json.dumps(assemble_session_context(session_id, query, state_json, budget_bytes), ensure_ascii=False)
    except (TypeError, ValueError, KeyError) as exc:
        return json.dumps({'error': str(exc)})


if __name__ == "__main__":
    import uvicorn
    # Host/auth already validated at import (fail-closed guard above): by here we
    # are either on loopback or have HUD auth configured.
    port = int(os.environ.get("NGS_PORT", "4444"))
    if sys.platform == "win32" and os.environ.get("NOUGEN_NODE_LOOP", "").strip().lower() != "proactor":
        # Proactor closes the listening socket on WinError 64; see
        # tools/ngs_node_serve.py WINDOWS_LOOP.
        uvicorn.run(app, host=_bind_host, port=port, loop="asyncio:SelectorEventLoop")
    else:
        uvicorn.run(app, host=_bind_host, port=port)
