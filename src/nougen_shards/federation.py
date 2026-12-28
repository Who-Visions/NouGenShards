"""Federated Retrieval Engine. Merges local substrate, external DBs, and cloud nodes."""
import logging
import os
import threading
from . import core
from . import living_rank
from . import machine
from .connectors.cloud import query_cloud_shards
from .connectors.local_vault import (
    defer_redaction_enabled, materialize_bodies, materialize_floor_s, query_local_vaults)
from .connectors import query_external_dbs
from . import keymaker
from typing import List, Optional
from enum import Enum


class VaultId(str, Enum):
    """Canonical 3-vault federation ids (restored from federation/models.py, a826dcf0)."""
    BLADE = "blade"
    PHOEBUS = "phoebus"
    WHOART = "whoart"


logger = logging.getLogger(__name__)

#: ONE shared pool for every federated lane call, for the life of the process.
#:
#: This used to be a fresh ThreadPoolExecutor per call, closed with
#: `shutdown(wait=False)`. That does not stop running threads - it only
#: declines to block on them - so every recall whose lane overran the deadline
#: left its worker thread alive and unreferenced, with nothing bounding how
#: many accumulated. Lanes DO overrun routinely (an unreachable local vault,
#: a cloud peer returning 502), so a long-lived server bled threads on a
#: steady drip.
#:
#: Measured 2026-08-31 on a node that had been serving ~8h: 7,077 threads,
#: 28,846s CPU, and HTTP dead on every path while the OS still reported the
#: process as responding - the async loop was starved of capacity to accept,
#: which is why `netstat` showed a healthy LISTENING socket the whole time.
#: The same node wedged three times in one evening with different memory
#: profiles (1.7GB, 59GB, 4.4GB), which is what finally ruled memory out as
#: the cause: the constant across all three was thread count, not bytes.
#:
#: A shared pool makes stragglers self-limiting. They occupy a slot until they
#: finish and then free it, so the ceiling is `max_workers` rather than
#: unbounded. Sized generously because a blocked slot delays a lane rather
#: than failing it, and env-first per Rule 0.2.
_LANE_EXECUTOR = None
_LANE_EXECUTOR_LOCK = threading.Lock()


# Adaptive per-lane budget (flag NOUGEN_ADAPTIVE_LANE_TIMEOUT=1, default off).
# Each lane keeps a Beta(alpha, beta) reliability posterior from its recent
# outcomes; a lane that keeps timing out gets a smaller budget so one hung
# gateway does not hold the whole recall for the full deadline. The floor is
# env-tunable because a local lane legitimately takes ~10s on a full recall.
_LANE_RELIABILITY: dict = {}
_LANE_RELIABILITY_LOCK = threading.Lock()


def _adaptive_lane_timeout_enabled() -> bool:
    return os.environ.get("NOUGEN_ADAPTIVE_LANE_TIMEOUT", "0").strip().lower() in ("1", "true", "yes", "on")


def _lane_reliability_record(name: str, status: str) -> None:
    ok = status in ("ok", "partial")
    with _LANE_RELIABILITY_LOCK:
        a, b = _LANE_RELIABILITY.get(name, (1.0, 1.0))
        if ok:
            a += 1.0
        else:
            b += 1.0
        _LANE_RELIABILITY[name] = (a, b)


def _lane_budget_s(name: str, deadline_s: float) -> float:
    """Seconds this lane may take. Full deadline unless the adaptive flag is on."""
    if not _adaptive_lane_timeout_enabled():
        return deadline_s
    try:
        floor = float(os.environ.get("NOUGEN_LANE_MIN_DEADLINE_S", "5.0"))
    except ValueError:
        floor = 5.0
    with _LANE_RELIABILITY_LOCK:
        a, b = _LANE_RELIABILITY.get(name, (1.0, 1.0))
    expected = a / (a + b)
    # Mean-reliability budget: a lane that succeeds ~always gets the full deadline,
    # one that always times out is held to the floor.
    return max(min(floor, deadline_s), min(deadline_s, deadline_s * expected))


def _lane_pool_size() -> int:
    try:
        return max(4, int(os.environ.get("NOUGEN_FED_LANE_POOL", "16")))
    except ValueError:
        return 16


def _lane_executor():
    """The process-wide lane pool, created once."""
    global _LANE_EXECUTOR  # pylint: disable=global-statement
    if _LANE_EXECUTOR is None:
        with _LANE_EXECUTOR_LOCK:
            if _LANE_EXECUTOR is None:
                _LANE_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
                    max_workers=_lane_pool_size(),
                    thread_name_prefix="nougen-fed-lane")
    return _LANE_EXECUTOR

import concurrent.futures


class FederatedResult(list):
    """A result list that also says WHETHER IT IS COMPLETE.

    A bare list cannot distinguish "nothing matched" from "three of four lanes
    failed" -- the caller sees ``[]`` either way. That ambiguity is exactly how
    a recall goes blind: an agent told to recall before reasoning gets an empty
    list, reads it as absence, and reasons from scratch while the corpus that
    would have answered it sits behind a lane that timed out.

    Subclassing ``list`` keeps every existing caller working unchanged -- they
    iterate or slice -- while giving anyone who asks a truthful answer about
    coverage. Slicing returns a plain list (Python drops the subclass), so the
    flags are read on the object this function returns, not on a slice of it.
    """

    def __init__(self, rows=(), lane_failures=None):
        super().__init__(rows)
        self.lane_failures = list(lane_failures or [])

    @property
    def complete(self) -> bool:
        """True only when every lane reported. Never infer this from ``len()``."""
        return not self.lane_failures


LOCAL_ONLY_ENV = "NOUGEN_LOCAL_ONLY"


def _keep_local_order(combined: list) -> list:
    """The merge may add rows from other lanes, but not reorder the grid's own.

    retrieve() already weighed match, age, authority, replacement and exact titles.
    Fusion then multiplied age and kind in a second time, which put a replaced or
    merely popular shard back above the answer. Each local row is capped at the
    score of the local row ranked above it, so the spread between nodes survives."""
    if not living_rank.on("federation"):
        return combined
    ceiling = float("inf")
    for hit in sorted((h for h in combined if "_rank" in h), key=lambda h: h["_rank"]):
        ceiling = hit["final_score"] = min(ceiling, hit["final_score"])
    combined.sort(key=lambda h: (-h["final_score"], h.get("_rank", 0)))  # stable: equal rows keep their order
    return combined


def local_only() -> bool:
    """True when recall must stay inside the active vault (no sibling vaults,
    external DBs or cloud nodes)."""
    return os.environ.get(LOCAL_ONLY_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def federated_retrieve(query: str, limit: int = 3, query_embedding: Optional[List[float]] = None,
                       domain_key: Optional[str] = None,
                       sweep_report: Optional[dict] = None,
                       lane_futures: Optional[list] = None) -> list:
    """
    Module 8: Combine Compatible Systems (Parallel Multi-Lane Execution).
    Polls local Shard substrate, external DBs, sibling vaults, and remote cloud nodes concurrently.

    Returns a :class:`FederatedResult` -- a list that also reports which lanes
    failed. Lane errors and deadline misses used to reach a log line and nowhere
    else, so a degraded sweep was indistinguishable from an empty corpus.
    """
    if sweep_report is None:
        sweep_report = {}
    local_results = []
    external_results = []
    cloud_results = []
    vault_results = []

    # Filter tenant access boundaries
    if core.active_tenant_id() == "owner":
        external_configs = keymaker.list_external_dbs()
        cloud_configs = keymaker.list_cloud_nodes()
    else:
        external_configs = []
        cloud_configs = []
    # Sibling local vaults are the owner's stores. A tenant reads only its own
    # bound vault (core.retrieve below), never the owner's registered vaults.
    if core.active_tenant_id() == "owner":
        vault_configs = keymaker.list_local_vaults()
    else:
        vault_configs = []

    # Local-only: the registries above are machine-wide, so pointing
    # NOUGEN_VAULT_DIR at another vault does not stop the owner's sibling
    # vaults, external DBs and cloud nodes from answering. NOUGEN_LOCAL_ONLY
    # keeps a recall inside the active vault (a demo, a tenant's own box).
    if local_only():
        external_configs, cloud_configs, vault_configs = [], [], []
        sweep_report["local_only"] = True

    # Coverage honesty. A lane that errors or misses the deadline is a HOLE IN
    # THE CORPUS, and a hole that reaches only a log line is invisible to the
    # caller -- who then reads the short result as "nothing matched". Every
    # failure below is recorded in the same ``sweep_report["errored"]`` contract
    # local_vault already uses, so the /search trailer surfaces it with no
    # endpoint change, AND mirrored onto the returned list for library callers
    # (CLI, rhea, plugin agents) that pass no sweep_report and would otherwise
    # still be blind.
    lane_failures: list = []

    def _note_lane(
        name: str, error: str, failure_class: Optional[str] = None
    ) -> None:
        entry = {"store": f"lane:{name}", "error": error}
        if failure_class:
            entry["failure_class"] = failure_class
        lane_failures.append(entry)
        if sweep_report is not None:
            sweep_report.setdefault("errored", []).append(entry)

    def _fetch_local():
        failures = []
        token = core.RETRIEVAL_FAILURES.set(failures)
        try:
            return core.retrieve(query, limit=limit, query_embedding=query_embedding, domain_key=domain_key)
        except Exception as exc:
            logger.warning("local retrieve skipped: %s: %s", type(exc).__name__, exc)
            _note_lane("local", f"{type(exc).__name__}: {exc}")
            return []
        finally:
            core.RETRIEVAL_FAILURES.reset(token)
            if failures:
                sweep_report.setdefault("errored", []).extend(failures)

    def _fetch_external():
        if not external_configs:
            return []
        try:
            return query_external_dbs(query, external_configs, limit=limit)
        except Exception as exc:
            logger.warning("external DBs skipped: %s: %s", type(exc).__name__, exc)
            _note_lane("external", f"{type(exc).__name__}: {exc}")
            return []

    def _fetch_cloud():
        if not cloud_configs:
            return []
        try:
            return query_cloud_shards(
                query, cloud_configs, limit=limit, sweep_report=sweep_report)
        except Exception as exc:
            logger.warning("cloud nodes skipped: %s: %s", type(exc).__name__, exc)
            _note_lane("cloud", f"{type(exc).__name__}: {exc}")
            return []

    def _fetch_vaults():
        if not vault_configs:
            return []
        try:
            # Bodies come back deferred and are redacted below, after the cut:
            # the merge reads file_hash, rank and score, never the body, and
            # side lanes are weighted so most of these rows are discarded.
            return query_local_vaults(query, vault_configs, limit=limit, sweep_report=sweep_report,
                                      defer_bodies=defer_redaction_enabled())
        except Exception as exc:
            logger.warning("local vaults skipped: %s: %s", type(exc).__name__, exc)
            _note_lane("vaults", f"{type(exc).__name__}: {exc}")
            return []

    # Parallel lane execution across threads (preserve ContextVar tenant isolation)
    from contextvars import copy_context
    import os as _os

    # Shared wall-clock deadline: a recall must return SOMETHING before the
    # caller's transport gives up (MCP connectors were timing out while lanes
    # dawdled). Lanes that miss the deadline are skipped with a log line and
    # the partial answer ships. Env-first (Rule 0.2), logged fallback.
    deadline_s = core.recall_deadline_s()

    import time as _time
    started = _time.monotonic()

    _lane_started: dict = {}

    def _timed(name, fn):
        """Wrap a lane so it times ITSELF.

        First cut of this measured elapsed at COLLECTION time, from the shared
        start. Because lanes are collected in a fixed order and `local` is
        collected first, every lane then reported the same number — the moment
        the slowest one resolved. Measured 2026-09-04: all four lanes read
        "20.19s" when only `local` was slow and the other three had finished
        long before. Reporting collection order as duration is the same error
        this instrumentation exists to expose, one level down.
        """
        def _run():
            _lane_started[name] = _time.monotonic()
            try:
                return fn()
            finally:
                _lane_started[name + ":done"] = _time.monotonic()
        return _run

    def _record_lane(name, status, rows):
        """Per-lane elapsed and row count, for tuning the deadline on evidence.

        The deadline was argued about for a day on end-to-end latency alone,
        which cannot say WHICH lane was slow or whether it returned anything.
        """
        t0 = _lane_started.get(name)
        t1 = _lane_started.get(name + ":done")
        # A lane that never got a worker slot tells us nothing about the lane itself
        # (the pool was saturated), so it does not count against its reliability.
        if t0 is not None:
            _lane_reliability_record(name, status)
        if sweep_report is None:
            return
        if t0 is None:
            elapsed = None            # never got a worker slot
        elif t1 is None:
            elapsed = round(_time.monotonic() - t0, 3)   # still running
        else:
            elapsed = round(t1 - t0, 3)
        sweep_report.setdefault("lanes", {})[name] = {
            "status": status,
            "elapsed_s": elapsed,
            "rows": rows,
        }

    def _lane_result(future, name, default):
        budget = _lane_budget_s(name, deadline_s)
        remaining = min(deadline_s, budget) - (_time.monotonic() - started)
        try:
            out = future.result(timeout=max(0.1, remaining))
        except concurrent.futures.TimeoutError:
            logger.warning("federated lane %r missed the %.1fs recall deadline; skipped",
                           name, deadline_s)
            _note_lane(
                name,
                f"missed the {deadline_s:.1f}s recall deadline",
                "transport_timeout",
            )
            future.cancel()
            # A skipped lane returns its empty default, which merges exactly
            # like a lane that genuinely matched nothing. Measured 2026-09-04:
            # a recall that overran the deadline came back HTTP 200 with a
            # 2-byte body, indistinguishable from "no matches" - silent recall
            # loss that no caller could detect even in principle. Record it so
            # the drop is at least observable; the log line above is not, since
            # callers do not read our logs.
            if sweep_report is not None:
                sweep_report.setdefault("lanes_timed_out", []).append(name)
                sweep_report["deadline_s"] = deadline_s
                sweep_report["deadline_exceeded"] = True
                _record_lane(name, "timeout", None)
            return default
        errors = sweep_report.get("errored", [])
        degraded = any(e.get("store", "").startswith(name + ":") or
                       e.get("store") == f"lane:{name}" for e in errors)
        _record_lane(name, "partial" if degraded else "ok", len(out) if out is not None else 0)
        return out

    executor = _lane_executor()
    try:
        f_local = executor.submit(copy_context().run, _timed("local", _fetch_local))
        if core.FAST_LOCAL.get():
            # Live-speaking fast path: local exact index only. The other lanes are SKIPPED, not failed, so no
            # deadline trailer; the skip is reported so callers can say coverage is partial.
            f_external = f_cloud = f_vaults = None
            if sweep_report is not None:
                sweep_report["fast_local"] = True
                sweep_report["lanes_skipped"] = ["external", "cloud", "vaults"]
        else:
            f_external = executor.submit(copy_context().run, _timed("external", _fetch_external))
            f_cloud = executor.submit(copy_context().run, _timed("cloud", _fetch_cloud))
            f_vaults = executor.submit(copy_context().run, _timed("vaults", _fetch_vaults))

        if lane_futures is not None:
            # Hand the caller the live lane futures so it can hold its admission slot until
            # the work actually finishes, not just until this function stops waiting on it.
            lane_futures.extend(f for f in (f_local, f_external, f_cloud, f_vaults) if f is not None)
        # retrieve() hands back a reading order; the ranking is in _rank.
        local_results = _lane_result(f_local, "local", [])
        if living_rank.on("federation"):
            local_results = sorted(local_results, key=lambda h: h.get("_rank", 0))
        external_results = _lane_result(f_external, "external", []) if f_external is not None else []
        cloud_results = _lane_result(f_cloud, "cloud", []) if f_cloud is not None else []
        vault_results = _lane_result(f_vaults, "vaults", []) if f_vaults is not None else []
    finally:
        # Deliberately NOT shutdown(): the pool is shared and long-lived.
        # Stragglers keep running on it and free their slot when they finish,
        # which is what bounds them. Calling shutdown here would retire the
        # shared pool out from under concurrent callers.
        pass

    # Merge via WEIGHTED Reciprocal Rank Fusion. The core grid is the curated
    # memory substrate; external DBs / cloud peers / registered local vaults
    # are opportunistic corpora (code indexes, doc dumps). Equal weighting let
    # a filename row from a code-index vault tie the best core shard at the
    # same rank (measured 2026-08-30: top hit 'AuthContext.tsx' over real
    # shards). Core stays 1.0; the side lanes get NOUGEN_FED_LANE_WEIGHT.
    try:
        lane_weight = float(_os.environ.get("NOUGEN_FED_LANE_WEIGHT", "0.20"))
    except ValueError:
        logger.warning("NOUGEN_FED_LANE_WEIGHT invalid; falling back to 0.20")
        lane_weight = 0.20
    combined = core.reciprocal_rank_fusion(
        [local_results, external_results, cloud_results, vault_results], k=60,
        weights=[1.0, lane_weight, lane_weight, lane_weight])
    combined = _keep_local_order(combined)

    # Ensure every combined hit carries machine_id attribution
    default_machine = _os.environ.get("NOUGEN_MACHINE_ID") or machine.machine_id() or "local"
    for hit in combined:
        if isinstance(hit, dict) and "machine_id" not in hit:
            hit["machine_id"] = default_machine

    # Redact the vault bodies that survived the cut. This is the only exit for
    # merged rows, so nothing deferred can leave unmaterialised; a row that
    # somehow did would fail JSON serialisation rather than carry raw text.
    #
    # This runs on the caller's thread after the lanes were collected, so it
    # gets what is left of the recall deadline and no more (a date-bounded
    # /search asks for up to 250 rows, not 5). When the lanes already spent the
    # deadline, the floor grants a short, bounded extension so a normal small
    # recall still returns its bodies. Bodies past the budget leave withheld,
    # never raw, and the shortfall is reported like any other coverage hole.
    body_stats: dict = {}
    body_deadline = max(started + deadline_s, _time.monotonic() + materialize_floor_s())
    kept = materialize_bodies(combined[:limit], deadline=body_deadline, stats=body_stats)
    if body_stats.get("withheld"):
        logger.warning("vault body redaction ran out of the %.1fs recall deadline; "
                       "%d of %d kept bodies withheld", deadline_s,
                       body_stats["withheld"],
                       body_stats["withheld"] + body_stats.get("redacted", 0))
        _note_lane(
            "vaults",
            "redaction ran out of the %.1fs recall deadline; %d kept bodies withheld"
            % (deadline_s, body_stats["withheld"]),
            "transport_timeout",
        )
        sweep_report["bodies_withheld"] = body_stats["withheld"]
        sweep_report["deadline_s"] = deadline_s
        sweep_report["deadline_exceeded"] = True

    # Ship coverage WITH the rows, never only in a log line.
    failures = list(sweep_report.get("errored") or [])
    failures.extend({"store": "deferred", "error": str(store)}
                    for store in sweep_report.get("tier2_deferred", []))
    failures.extend({"store": f"lane:{name}", "error": "lane skipped"}
                    for name in sweep_report.get("lanes_skipped", []))
    result = FederatedResult(kept, failures)
    result.coverage = dict(sweep_report)
    return result
