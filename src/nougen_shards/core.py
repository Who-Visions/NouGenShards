"""
NouGenMorph Core — NouGenShards Memory Substrate.
Logic: SQLite + FTS5 + BM25 + Trigram (n-gram) + Vector Embeddings + Weighted Relevance Reranking.
Architecture: NouGenMorph 21-step cognitive loop. Weighted multi-signal relevance blend (BM25 + semantic + usefulness prior).
"""
# pylint: disable=duplicate-code
import bisect
import contextlib
import hashlib
import json
import logging
import math
import os
import random
import re
import socket
import sqlite3
import threading as _threading
import time
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional
import zlib

import numpy as np
from nougen_time import InvalidTimestampError, format_log_time, now as nougen_now, parse as parse_time



logger = logging.getLogger(__name__)

# Request-local collector follows copy_context into both retrieval fan-outs.
RETRIEVAL_FAILURES = ContextVar("nougen_retrieval_failures", default=None)


def _note_retrieval_db_failure(index, exc):
    failures = RETRIEVAL_FAILURES.get()
    if failures is not None:
        entry = {"store": f"local:db:{index}",
                 "error": f"{type(exc).__name__}: {exc}",
                 "failure_class": "database_unreadable"}
        if entry not in failures:
            failures.append(entry)


#: Seconds a capture may wait for its embedding before storing NULL and
#: leaving the row for embedding_backfill. Env-tunable per Rule 0.0 item 4;
#: the literal is a fallback only.
DEFAULT_EMBED_CAPTURE_TIMEOUT_S = float(os.environ.get("NOUGEN_EMBED_CAPTURE_TIMEOUT_S", "15"))

# Configuration (Module 10: Integrate Constraints)
#: Per-database size ceiling used by :func:`is_db_full` to steer writes away
#: from a database that has grown too large. Raised from 1GB to 2GB on
#: 2026-09-06: every database in the restored grid sits at roughly 1.2GB, so
#: under the old ceiling ALL NINE read as full at once. get_write_index then
#: skipped every candidate and fell through to the bare hash target, which
#: silently spread rows for one hash across neighbouring databases. That drift
#: is not cosmetic — a per-database dedup pass over the restored grid reported
#: 61,376 "new" rows when only 253 were genuinely new; the other 61,124 were
#: the same shards already present under a different index. Dedup must still be
#: global (see get_routing_index), but the ceiling should not put the grid in
#: the all-full state as a matter of course.
#: NOT a corruption control: quarantine is driven by integrity failures, never
#: by size, so changing this does not affect that path.
#: Override per node with NOUGEN_MAX_DB_SIZE (bytes) — the fleet does not share
#: one disk, and a node with less headroom must be able to say so.
MAX_DB_SIZE = int(os.environ.get(
    "NOUGEN_MAX_DB_SIZE", 2 * 1024 * 1024 * 1024))  # 2GB safety limit per DB
MAX_DB_COUNT = 9

#: Where the vault came from. Never silent: a node writing somewhere other
#: than the default must say so, because the failure mode is invisible.
VAULT_SOURCE = "default"

_VALID_JOURNAL_MODES = {"WAL", "DELETE", "TRUNCATE", "PERSIST", "MEMORY", "OFF"}


def get_vault_journal_mode() -> str:
    """Return the SQLite PRAGMA journal_mode for vault databases.

    Defaults to WAL for local disk performance, but can be overridden with
    NOUGEN_VAULT_JOURNAL_MODE (e.g. DELETE or TRUNCATE). Object-storage and
    network bucket mounts (like HuggingFace Space /data bucket mounts) lack POSIX
    shared-memory / coherent locking required by WAL; forcing WAL on such mounts
    causes database corruption and spurious quarantines.
    """
    mode = os.environ.get("NOUGEN_VAULT_JOURNAL_MODE", "").strip().upper()
    if mode in _VALID_JOURNAL_MODES:
        return mode
    # Auto-detection for known object-storage / container environments
    if os.environ.get("SPACE_ID") or os.environ.get("HF_SPACE_ID") or os.path.exists("/data/.huggingface"):
        return "DELETE"
    return "WAL"


#: Durability contract for the vault cluster (P0, Native Memory Engine).
#: Before this, no ``PRAGMA synchronous`` was ever set on vault connections,
#: so durability rested on SQLite's implicit default (FULL under WAL) —
#: safe, but undocumented and untested as a deliberate choice. The default
#: below preserves the exact effective behaviour that was already in force;
#: it only makes it explicit and testable.
#:
#: - journal_mode: WAL by default (see :func:`get_vault_journal_mode`).
#: - synchronous: FULL by default (see :func:`get_vault_synchronous_mode`).
#:   FULL + WAL means a committed transaction survives a process crash and,
#:   barring OS/filesystem failure, a power loss. NORMAL would be faster but
#:   risks losing the last transactions on power loss; OFF risks corruption.
#: - checkpoint policy: SQLite's default ``wal_autocheckpoint`` (1000 pages)
#:   plus the passive checkpoint that runs when the last connection to a DB
#:   closes. There is deliberately NO explicit ``wal_checkpoint`` call in the
#:   vault path yet: on a live grid an aggressive checkpoint schedule can
#:   stall readers, and no measurement justifies one. A measured checkpoint
#:   policy is P1 work, not a P0 change.
#: - Linux note: WAL needs POSIX shared-memory (``-shm``) and coherent file
#:   locking on the vault directory. It is correct on local Linux filesystems
#:   (ext4, xfs, btrfs). Network mounts without coherent locking (NFS without
#:   proper lockd, FUSE object-storage mounts) must NOT use WAL — that is why
#:   :func:`get_vault_journal_mode` auto-detects DELETE for such mounts.
#:   A vault directory on ``tmpfs`` is fast but not durable across reboot;
#:   never point NOUGEN_VAULT_DIR at tmpfs for a real vault.
_VALID_SYNCHRONOUS_MODES = {"OFF", "NORMAL", "FULL", "EXTRA"}


def get_vault_synchronous_mode() -> str:
    """Return the SQLite ``PRAGMA synchronous`` mode for vault databases.

    Defaults to FULL — the effective behaviour before this function existed
    (SQLite's default under WAL), now set deliberately rather than inherited.
    Override with ``NOUGEN_VAULT_SYNCHRONOUS`` (OFF, NORMAL, FULL, EXTRA).
    An invalid value logs a warning and falls back to FULL; it never raises,
    because a durability knob must fail closed toward the safest mode.
    """
    mode = os.environ.get("NOUGEN_VAULT_SYNCHRONOUS", "").strip().upper()
    if mode in _VALID_SYNCHRONOUS_MODES:
        return mode
    if mode:
        logger.warning(
            "NOUGEN_VAULT_SYNCHRONOUS=%r is not a valid mode; using FULL", mode)
    return "FULL"


def _min_coverage_pct() -> float:
    """Minimum embedding coverage % below which the semantic lane is degraded.

    ``NOUGEN_MIN_COVERAGE_PCT`` (default 50), env-discovered per Rule 0.2.
    """
    raw = os.environ.get("NOUGEN_MIN_COVERAGE_PCT", "50")
    try:
        return max(0.0, min(100.0, float(raw)))
    except ValueError:
        logger.warning("NOUGEN_MIN_COVERAGE_PCT=%r is not a number; using 50", raw)
        return 50.0


def lane_health() -> dict:
    """Report per-lane health of the local vault grid (HARDENING §4 sensor).

    Read-only and never raising: every probe is guarded, so a broken DB
    reports as degraded instead of crashing the caller. This is the sensor
    that lets recall distinguish "no match" from "degraded lane" — an empty
    result from a grid whose semantic lane is dead must never be reported
    as a verified absence.

    The function deliberately does NOT touch the recall path: it neither
    calls :func:`retrieve` nor alters any recall result. Callers that want
    coverage in a recall packet should call this separately.

    Returns a dict with ``healthy`` (bool), ``degraded_lanes`` (list of lane
    names), ``total_shards`` / ``embedded_shards`` / ``embedding_coverage_pct``
    (``None`` on an empty grid), ``journal_mode`` / ``synchronous`` (the
    durability contract as read back from a live connection), per-DB entries
    under ``databases`` (``db1``..``db9``: exists, readable, quick_check,
    shard/FTS/embedded counts), ``fts`` (present on all existing DBs, rows),
    ``embedding`` (provider status from :mod:`embed_providers`), and
    ``vector_cache`` (sidecar presence and per-DB staleness vs the DB file
    and its ``-wal``; a missing sidecar is "not built", not degraded — the
    cache is written lazily on first vector retrieve by design).
    """
    checked_utc = datetime.now(timezone.utc).isoformat()
    vault_dir = str(active_vault_dir())
    degraded: list[str] = []
    databases: dict[str, dict] = {}
    total = 0
    embedded = 0
    fts_rows = 0
    fts_present_all = True
    journal_mode = get_vault_journal_mode()
    synchronous = get_vault_synchronous_mode()

    for index in range(1, MAX_DB_COUNT + 1):
        key = f"db{index}"
        try:
            path = get_db_path(index)
        except Exception as exc:  # pylint: disable=broad-except
            databases[key] = {"exists": False, "readable": False,
                              "error": f"{type(exc).__name__}: {exc}"}
            degraded.append(key)
            continue
        entry: dict = {"exists": bool(path.exists())}
        if not path.exists():
            entry.update({"readable": False, "shards": 0, "fts_present": False,
                          "fts_rows": 0, "embedded": 0})
            databases[key] = entry
            continue
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        except (sqlite3.Error, OSError) as exc:
            entry.update({"readable": False,
                          "error": f"{type(exc).__name__}: {exc}"})
            databases[key] = entry
            degraded.append(key)
            fts_present_all = False
            continue
        try:
            quick = conn.execute("PRAGMA quick_check").fetchone()
            entry["quick_check"] = (quick[0] if quick else "unknown")
            entry["journal_mode"] = conn.execute(
                "PRAGMA journal_mode").fetchone()[0]
            entry["synchronous"] = conn.execute(
                "PRAGMA synchronous").fetchone()[0]
            has_shards = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='shards'").fetchone() is not None
            entry["readable"] = bool(has_shards) and entry["quick_check"] == "ok"
            if not entry["readable"]:
                degraded.append(key)
            if has_shards:
                row = conn.execute(
                    "SELECT COUNT(*), COALESCE(SUM(embedding IS NOT NULL), 0) "
                    "FROM shards").fetchone()
                entry["shards"] = int(row[0])
                entry["embedded"] = int(row[1])
                total += entry["shards"]
                embedded += entry["embedded"]
            else:
                entry["shards"] = 0
                entry["embedded"] = 0
            fts_present = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='shards_fts'").fetchone() is not None
            entry["fts_present"] = bool(fts_present)
            if not fts_present:
                fts_present_all = False
                if key not in degraded:
                    degraded.append(key)
            else:
                try:
                    # Probe the FTS5 index itself (external-content COUNT(*) only reads shards).
                    conn.execute(
                        "SELECT rowid FROM shards_fts "
                        "WHERE shards_fts MATCH 'a*' LIMIT 1").fetchone()
                    count = conn.execute(
                        "SELECT COUNT(*) FROM shards_fts_docsize").fetchone()[0]
                    entry["fts_rows"] = int(count)
                    fts_rows += int(count)
                except sqlite3.Error:
                    entry["fts_rows"] = 0
                    fts_present_all = False
                    if key not in degraded:
                        degraded.append(key)
        except (sqlite3.Error, OSError) as exc:
            entry.update({"readable": False,
                          "error": f"{type(exc).__name__}: {exc}"})
            degraded.append(key)
            fts_present_all = False
        finally:
            conn.close()
        databases[key] = entry

    if total > 0:
        coverage = round(100.0 * embedded / total, 2)
    else:
        coverage = None
    min_pct = _min_coverage_pct()
    semantic_degraded = bool(
        coverage is not None and coverage < min_pct)
    if semantic_degraded and "embedding" not in degraded:
        degraded.append("embedding")

    embedding_status: dict = {"provider": "unknown", "model": "",
                              "ollama_reachable": False}
    try:
        from . import embed_providers  # pylint: disable=import-outside-toplevel
        embedding_status = embed_providers.provider_status()
    except Exception as exc:  # pylint: disable=broad-except
        embedding_status = {"provider": "unknown", "model": "",
                            "ollama_reachable": False,
                            "error": f"{type(exc).__name__}: {exc}"}
    prov = embedding_status.get("provider")
    if (prov == "none"
            or (prov == "ollama" and not embedding_status.get("ollama_reachable", True))
            or embedding_status.get("error")) and "embedding" not in degraded:
        degraded.append("embedding")

    vector_cache: dict = {"present": False, "files": 0, "stale_dbs": []}
    try:
        sidecar_dir = Path(vault_dir) / ".vector-cache"
        if sidecar_dir.is_dir():
            files = [p for p in sidecar_dir.iterdir()
                     if p.is_file() and p.suffix in (".npy", ".json")]
            vector_cache["present"] = bool(files)
            vector_cache["files"] = len(files)
            for index in range(1, MAX_DB_COUNT + 1):
                paths = _vector_sidecar_paths(
                    index, str(get_db_path(index)))
                if not paths:
                    continue
                npy_path, json_path = (Path(p) for p in paths)
                if not (npy_path.exists() or json_path.exists()):
                    continue
                newest_sidecar = max(
                    (p.stat().st_mtime for p in (npy_path, json_path)
                     if p.exists()), default=0.0)
                db_path = get_db_path(index)
                newest_db = 0.0
                for candidate in (db_path, Path(str(db_path) + "-wal")):
                    try:
                        newest_db = max(newest_db, candidate.stat().st_mtime)
                    except OSError:
                        pass
                if newest_db > newest_sidecar:
                    vector_cache["stale_dbs"].append(f"db{index}")
    except Exception as exc:  # pylint: disable=broad-except
        vector_cache = {"present": False, "files": 0, "stale_dbs": [],
                        "error": f"{type(exc).__name__}: {exc}"}
    if vector_cache["stale_dbs"] and "vector_cache" not in degraded:
        degraded.append("vector_cache")

    return {
        "checked_utc": checked_utc,
        "vault_dir": vault_dir,
        "healthy": not degraded,
        "degraded_lanes": sorted(degraded),
        "total_shards": total,
        "embedded_shards": embedded,
        "embedding_coverage_pct": coverage,
        "min_coverage_pct": min_pct,
        "semantic_degraded": semantic_degraded,
        "journal_mode": journal_mode,
        "synchronous": synchronous,
        "databases": databases,
        "fts": {"present_all": fts_present_all, "rows": fts_rows},
        "embedding": embedding_status,
        "vector_cache": vector_cache,
    }


def _resolve_vault_dir() -> Path:
    """Pick the vault directory. Explicit beats implicit; nothing is CWD-relative.

    `Path(".vault")` used to be honoured here, resolved against the current
    working directory. `bin/ngs-node.sh` does `cd "$REPO"` before exec, so any
    stray `.vault/` directory anywhere in the repo silently captured the whole
    grid: writes reported success and landed in a store nobody was searching.
    That is exactly how 8,289 rows were stranded on one node on 2026-09-03
    while `shards_capture` kept returning `{"captured": true}` (relay legs
    20260904T013055Z, 20260904T042257Z).

    A repo-local vault is still reachable, but it must now be asked for by
    name rather than acquired by accident, and the choice is always logged.
    """
    global VAULT_SOURCE

    explicit = os.environ.get("NOUGEN_VAULT_DIR")
    if explicit:
        VAULT_SOURCE = "NOUGEN_VAULT_DIR"
        chosen = Path(explicit).expanduser().resolve()
        # A node folder may point at the vault a local install already filled,
        # so the node and the local tools use one vault (vault_unify.py).
        from . import vault_unify as _vault_unify  # pylint: disable=import-outside-toplevel
        # One hop only, for the whole process. When the package init has
        # already followed a pointer, the variable names the target; following
        # a pointer found there too would send core to a third folder while
        # every reader of the variable stays on the second.
        already_followed = bool(os.environ.get(_vault_unify.ENV_CONFIGURED, "").strip())
        pointed = None if already_followed else _vault_unify.read_pointer(chosen)
        if pointed is not None:
            VAULT_SOURCE = "NOUGEN_VAULT_DIR -> VAULT_POINTER"
            return pointed
        return chosen

    # Opt-in only, and anchored to the package rather than to CWD, so the
    # answer does not change with the directory a process happens to start in.
    if os.environ.get("NOUGEN_VAULT_ALLOW_LOCAL", "").strip() == "1":
        anchor = Path(__file__).resolve().parent.parent.parent
        local_vault = anchor / ".vault"
        if local_vault.is_dir():
            VAULT_SOURCE = "repo-local (NOUGEN_VAULT_ALLOW_LOCAL=1)"
            logger.warning(
                "NouGen vault: using repo-local %s — this vault is NOT the "
                "shared grid at %s; shards written here are invisible to "
                "federated recall", local_vault, Path.home() / ".nougen" / "shards")
            return local_vault.resolve()

    VAULT_SOURCE = "default"
    return (Path.home() / ".nougen" / "shards").resolve()


GLOBAL_DIR = _resolve_vault_dir()

if VAULT_SOURCE != "default":
    logger.warning("NouGen vault resolved to %s via %s", GLOBAL_DIR, VAULT_SOURCE)
else:
    logger.info("NouGen vault: %s", GLOBAL_DIR)

OWNER_TENANT_ID = "owner"

_ACTIVE_VAULT_DIR: ContextVar[Optional[Path]] = ContextVar(
    "nougen_active_vault_dir", default=None)
_ACTIVE_TENANT_ID: ContextVar[Optional[str]] = ContextVar(
    "nougen_active_tenant_id", default=None)
_ACTIVE_LANE: ContextVar[Optional[str]] = ContextVar(
    "nougen_active_lane", default=None)


def active_vault_dir() -> Path:
    """Request-local vault, falling back to the legacy process-wide vault."""
    return _ACTIVE_VAULT_DIR.get() or GLOBAL_DIR


def active_tenant_id() -> str:
    """Request-local tenant; unset local/CLI work retains owner behaviour."""
    return _ACTIVE_TENANT_ID.get() or OWNER_TENANT_ID


def active_lane() -> str:
    """Request-local execution lane."""
    return _ACTIVE_LANE.get() or "default"


def vault_context_is_set() -> bool:
    return _ACTIVE_VAULT_DIR.get() is not None


def bind_active_vault(vault_dir: Path, tenant_id: str, lane: Optional[str] = None) -> tuple:
    """Bind a tenant and optional lane to the current context and return reset tokens."""
    l_token = _ACTIVE_LANE.set(lane or "default")
    v_token = _ACTIVE_VAULT_DIR.set(Path(vault_dir))
    t_token = _ACTIVE_TENANT_ID.set(tenant_id)
    return (v_token, t_token, l_token)


def reset_active_vault(tokens: tuple) -> None:
    """Undo :func:`bind_active_vault` in the context that created it."""
    if len(tokens) == 3:
        vault_token, tenant_token, lane_token = tokens
        _ACTIVE_LANE.reset(lane_token)
    else:
        vault_token, tenant_token = tokens
    _ACTIVE_TENANT_ID.reset(tenant_token)
    _ACTIVE_VAULT_DIR.reset(vault_token)


_OWNER_HOME_ENV_VARS = ("NOUGEN_ROOT",)
_OWNER_HOME_FALLBACK_LOGGED = False


def owner_home() -> Path:
    """The owner's runtime root (relay, inboxes, secrets, destinies live under it).

    Resolution: NOUGEN_ROOT -> ~/.nougen (fallback, logged once). NOUGEN_HOME is
    the *code* home (Watchtower/NouGen) and deliberately not consulted.
    """
    global _OWNER_HOME_FALLBACK_LOGGED
    for var in _OWNER_HOME_ENV_VARS:
        raw = os.environ.get(var, "").strip()
        if raw:
            return Path(raw).expanduser()
    if not _OWNER_HOME_FALLBACK_LOGGED:
        _OWNER_HOME_FALLBACK_LOGGED = True
        logger.info("owner_home: %s unset; falling back to ~/.nougen", "/".join(_OWNER_HOME_ENV_VARS))
    return Path.home() / ".nougen"


def is_tenant_context() -> bool:
    """True inside a request bound to a non-owner tenant."""
    return vault_context_is_set() and active_tenant_id() != OWNER_TENANT_ID


def active_home() -> Path:
    """Identity-scoped runtime root.

    A tenant request resolves to its own vault dir, so relay legs, message inboxes,
    secrets and destinies all live under ``<tenant_vault>/`` and never under the
    owner's ``~/.nougen``. Owner and CLI work resolve to :func:`owner_home`.
    """
    if is_tenant_context():
        return active_vault_dir()
    return owner_home()


def active_subdir(*parts: str) -> Path:
    """``active_home()/<parts>`` created on first use (tenants must never fall back to owner paths)."""
    target = active_home().joinpath(*parts)
    target.mkdir(parents=True, exist_ok=True)
    return target


def _ensure_active_vault_dir() -> Path:
    vault = active_vault_dir()
    vault.mkdir(parents=True, exist_ok=True, mode=0o700)
    if active_tenant_id() != "owner":
        try:
            vault.chmod(0o700)
        except OSError:
            pass
    return vault



def get_db_path(index: int) -> Path:
    """Returns the path for a specific database index (Module 11: Transform Architecture)."""
    from . import snapshot_mode  # pylint: disable=import-outside-toplevel
    if snapshot_mode.enabled():
        snap = snapshot_mode.snapshot_dir()
        if snap is not None:
            return snap / f"nougen_shards_{index}.db"
    return active_vault_dir() / f"nougen_shards_{index}.db"


def is_db_full(index: int) -> bool:
    """Checks if a database file has reached MAX_DB_SIZE (2GB by default)."""
    path = get_db_path(index)
    if not path.exists():
        return False
    try:
        return path.stat().st_size >= MAX_DB_SIZE
    except OSError:
        return True


def get_routing_index(fhash: str) -> int:
    """
    Module 4: Surface Leverage (Intelligent Scaling).
    Deterministic Hash-Based Routing ensures O(1) deduplication and uniform distribution.
    Distributes load evenly across the 9-DB cluster.
    """
    return (int(fhash, 16) % MAX_DB_COUNT) + 1


def get_write_index(fhash: str) -> int:
    """
    Resolves the destination DB for a new shard (Module 4: Surface Leverage).
    Routes deterministically by content hash for uniform O(1) distribution across
    the 9-DB cluster, then skips any database that has hit MAX_DB_SIZE.
    """
    start = get_routing_index(fhash)
    for offset in range(MAX_DB_COUNT):
        idx = ((start - 1 + offset) % MAX_DB_COUNT) + 1
        if not is_db_full(idx):
            return idx
    return start  # All databases full; fall back to the hash target.


def get_active_db_index() -> int:
    """Legacy alias, preserved for cli.py compatibility."""
    return get_routing_index(hashlib.md5(b"default").hexdigest())


DEFAULT_SQLITE_TIMEOUT_S = 10.0
DEFAULT_SQLITE_MMAP_SIZE = 268435456  # 256MB memory-mapped I/O per DB


def sqlite_mmap_size(default: int | None = None) -> int:
    """Bytes for SQLite PRAGMA mmap_size; NOUGEN_SQLITE_MMAP_SIZE overrides.

    Allows memory-mapped reads of FTS5 indices and table pages to stay sub-50ms
    and avoid disk thrashing across 9-DB federated lookups.
    """
    fallback = DEFAULT_SQLITE_MMAP_SIZE if default is None else default
    raw = os.environ.get("NOUGEN_SQLITE_MMAP_SIZE", "").strip()
    if not raw:
        return fallback
    try:
        return int(raw)
    except ValueError:
        return fallback


def sqlite_timeout_s(default: float | None = None) -> float:
    """Seconds sqlite waits on a locked vault DB; NOUGEN_SQLITE_TIMEOUT_S overrides.

    Read at connect time so a busy fleet node can raise it without a restart.
    Anything that is not a positive finite number logs and uses the default.

    `default` lets a caller that legitimately waits longer than a normal read
    (a whole-vault scan behind a WAL writer, say) keep its own fallback while
    still honouring the same env var; it must itself be a positive finite
    number, or the module default stands.
    """
    fallback = DEFAULT_SQLITE_TIMEOUT_S
    if default is not None:
        if math.isfinite(default) and default > 0:
            fallback = float(default)
        else:
            logger.warning("sqlite_timeout_s(default=%r) is not a positive number; using %ss",
                           default, DEFAULT_SQLITE_TIMEOUT_S)
    raw = os.environ.get("NOUGEN_SQLITE_TIMEOUT_S", "").strip()
    if not raw:
        return fallback
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value <= 0:
        logger.warning("NOUGEN_SQLITE_TIMEOUT_S=%r is not a positive number; using %ss",
                       raw, fallback)
        return fallback
    return value


# Persistent read-only connection pool keyed by thread ID and DB index/path
_RO_POOL_LOCK = _threading.Lock()
_SQLITE_HEAP_LIMIT_LOCK = _threading.Lock()
_SQLITE_HEAP_LIMIT_SET = False


def _apply_sqlite_heap_limit(conn: sqlite3.Connection) -> None:
    """Cap SQLite's process-wide heap once (NOUGEN_SQLITE_SOFT_HEAP_MB, default 512).

    SQLite page caches, sorters and FTS buffers are native memory that Python's
    allocator and tracemalloc never see. On the WhoArt node (2026-11-18) 240
    recalls took commit from 2.2 to 7.4 GB (peak 8.7 GB) with flat Python object
    counts; with this limit the same run held flat near 2.8 GB. soft_heap_limit
    is process-wide: at the limit SQLite recycles cache pages instead of
    allocating more. 0 disables it.
    """
    global _SQLITE_HEAP_LIMIT_SET  # pylint: disable=global-statement
    if _SQLITE_HEAP_LIMIT_SET:
        return
    with _SQLITE_HEAP_LIMIT_LOCK:
        if _SQLITE_HEAP_LIMIT_SET:
            return
        try:
            mb = int(os.environ.get("NOUGEN_SQLITE_SOFT_HEAP_MB", "512"))
        except ValueError:
            mb = 512
        try:
            conn.execute(f"PRAGMA soft_heap_limit={max(0, mb) * 1024 * 1024};")
        except sqlite3.DatabaseError:
            pass
        _SQLITE_HEAP_LIMIT_SET = True
_RO_CONN_POOL: dict[tuple[int, str], sqlite3.Connection] = {}


def get_readonly_connection(index: int) -> sqlite3.Connection:
    """Thread-local / persistent pooled read-only SQLite connection.

    Configured with PRAGMA mmap_size=256MB, PRAGMA cache_size=-64000 (64MB RAM),
    and PRAGMA query_only=ON for lightning-fast sub-50ms FTS5 / shard queries.
    """
    path = get_db_path(index)
    tid = _threading.get_ident()
    pool_key = (tid, str(path))

    with _RO_POOL_LOCK:
        existing = _RO_CONN_POOL.get(pool_key)
        if existing is not None:
            try:
                # Fast liveness check
                existing.execute("SELECT 1;")
                return existing
            except (sqlite3.ProgrammingError, sqlite3.OperationalError):
                _RO_CONN_POOL.pop(pool_key, None)

    # Establish new read-only connection with mmap and memory cache
    from . import snapshot_mode  # pylint: disable=import-outside-toplevel
    if snapshot_mode.enabled() and snapshot_mode.snapshot_dir() is not None:
        conn = sqlite3.connect(f"file:{path}?immutable=1&mode=ro", uri=True, timeout=30.0)
    else:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=sqlite_timeout_s())

    from .darwin_gate import get_scaled_sqlite_cache_size, get_scaled_sqlite_mmap_size
    mmap_bytes = get_scaled_sqlite_mmap_size(sqlite_mmap_size())
    conn.execute(f"PRAGMA mmap_size={mmap_bytes};")
    cache_kb = get_scaled_sqlite_cache_size(ro_cache_kb())
    conn.execute(f"PRAGMA cache_size={cache_kb};")  # dynamically scaled (4MB-64MB)
    conn.execute("PRAGMA query_only=ON;")
    conn.row_factory = sqlite3.Row
    _apply_sqlite_heap_limit(conn)

    with _RO_POOL_LOCK:
        # Connections are keyed by thread id, but a thread-per-request server
        # (http.server, uvicorn threadpools) never comes back to a finished
        # thread's key: its connection, each with a 64 MB page cache plus an mmap
        # window, stayed open until the 64-entry cap. Measured 2026-11-09: the
        # phone bridge grew ~45 MB per vault search and reached 6-8 GB in about an
        # hour. Close connections whose owning thread has ended, then cap the pool.
        _prune_dead_thread_connections()
        cap = _ro_pool_max()
        while len(_RO_CONN_POOL) >= cap:
            oldest_key, oldest_conn = next(iter(_RO_CONN_POOL.items()))
            _RO_CONN_POOL.pop(oldest_key, None)
            try:
                oldest_conn.close()
            except Exception:
                pass
        _RO_CONN_POOL[pool_key] = conn
    return conn


def _ro_pool_max() -> int:
    """Upper bound on pooled read-only connections (env NOUGEN_RO_POOL_MAX, default 24)."""
    try:
        return max(1, int(os.environ.get("NOUGEN_RO_POOL_MAX", "24")))
    except ValueError:
        return 24


def _prune_dead_thread_connections() -> int:
    """Close pooled connections owned by threads that no longer exist. Caller holds _RO_POOL_LOCK."""
    # Drop, don't force-close: the shared grid scan opens connections in worker
    # threads and keeps reading their rows after those threads end, so closing
    # from here broke live readers ("Cannot operate on a closed database"). Once
    # the pool lets go, CPython closes each connection when its last reader does.
    alive = {t.ident for t in _threading.enumerate()}
    dead = [key for key in _RO_CONN_POOL if key[0] not in alive]
    for key in dead:
        _RO_CONN_POOL.pop(key, None)
    return len(dead)


def close_readonly_pool() -> None:
    """Explicitly closes all pooled read-only connections."""
    with _RO_POOL_LOCK:
        for conn in _RO_CONN_POOL.values():
            try:
                conn.close()
            except Exception:
                pass
        _RO_CONN_POOL.clear()


def get_connection(index: int):
    """Establishes an SQLite connection with WAL enabled (Module 19: Stabilize Reasoning).

    In snapshot mode the file is a published read-only artifact on a network
    mount: open it immutable (no locks, no journal probing, no shm) - the
    only sqlite access pattern that is safe over FUSE, and the reason
    snapshot mode exists at all.
    """
    path = get_db_path(index)
    from . import snapshot_mode  # pylint: disable=import-outside-toplevel
    if snapshot_mode.enabled() and snapshot_mode.snapshot_dir() is not None:
        conn = sqlite3.connect(f"file:{path}?immutable=1&mode=ro", uri=True,
                               timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn
    try:
        conn = sqlite3.connect(str(path), timeout=sqlite_timeout_s())
    except sqlite3.OperationalError as exc:
        # "unable to open database file" is how the descriptor ceiling shows
        # up: the file is there, the process just cannot open one more. Every
        # caller degrades ("ONE bad DB must not zero out the read"), so without
        # this line the ceiling is invisible - phoebus ran at it for a day
        # while /health stayed 200. Name the count, then re-raise unchanged.
        if "unable to open" in str(exc).lower():
            from . import fd_budget  # pylint: disable=import-outside-toplevel
            logger.error("grid DB %s: %s - process holds %s open descriptors "
                         "(soft limit %s); see fd_budget.py",
                         index, exc, fd_budget.open_fd_count(), _nofile_soft_limit())
        raise
    mode = get_vault_journal_mode()
    conn.execute(f"PRAGMA journal_mode={mode};")
    # Durability contract (P0): synchronous is set deliberately, not left to
    # SQLite's implicit default. FULL is the behaviour that was already in
    # force under WAL; see get_vault_synchronous_mode().
    conn.execute(f"PRAGMA synchronous={get_vault_synchronous_mode()};")
    from .darwin_gate import get_scaled_sqlite_cache_size, get_scaled_sqlite_mmap_size
    mmap_bytes = get_scaled_sqlite_mmap_size(sqlite_mmap_size())
    conn.execute(f"PRAGMA mmap_size={mmap_bytes};")
    cache_kb = get_scaled_sqlite_cache_size(64000)
    conn.execute(f"PRAGMA cache_size={cache_kb};")
    conn.row_factory = sqlite3.Row
    _apply_sqlite_heap_limit(conn)
    return conn


def _nofile_soft_limit():
    try:
        import resource  # pylint: disable=import-outside-toplevel
        return resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    except (ImportError, ValueError, OSError):
        return None


_INITIALIZED_DBS = set()


_QUARANTINE_STATE = "boot_quick_check.json"


def _quarantine_state_path() -> Path:
    return Path(active_vault_dir()) / _QUARANTINE_STATE


def _quarantine_recheck_s() -> float:
    """Seconds a clean quick_check stays valid. NOUGEN_QUARANTINE_RECHECK_HOURS
    (default 24); 0 checks every boot, the previous behaviour."""
    raw = os.environ.get("NOUGEN_QUARANTINE_RECHECK_HOURS", "24")
    try:
        return max(0.0, float(raw)) * 3600.0
    except ValueError:
        logger.warning("NOUGEN_QUARANTINE_RECHECK_HOURS=%r is not a number; using 24", raw)
        return 24 * 3600.0


def _quarantine_recent_ok() -> set:
    """Paths whose last clean quick_check is inside the recheck window."""
    window = _quarantine_recheck_s()
    if window <= 0:
        return set()
    try:
        state = json.loads(_quarantine_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    now = time.time()
    return {p for p, ts in (state if isinstance(state, dict) else {}).items()
            if isinstance(ts, (int, float)) and 0 <= now - ts < window}


def _quarantine_record_ok(path) -> None:
    """Stamp a clean quick_check. Best-effort: a failed write only costs a recheck."""
    state_path = _quarantine_state_path()
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            state = {}
    except (OSError, ValueError):
        state = {}
    state[str(path)] = time.time()
    try:
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, state_path)
    except OSError as exc:
        logger.debug("boot quick_check state not saved: %s", exc)


def quarantine_malformed_dbs() -> list:
    """Rename unreadable grid DB files aside so the grid heals itself at boot.

    2026-09-01 Space-sqlite P1: six of nine grid DBs went "disk image is
    malformed" on the Space's network-backed volume. The files cannot be
    repaired remotely (no shell on a Space) and a full volume wipe throws away
    every HEALTHY index with them. Surgical alternative: quick_check each grid
    DB; a file that fails is RENAMED (never deleted - forensics) to
    ``<name>.malformed-<utcstamp>`` together with its -wal/-shm sidecars, and
    an empty healthy DB is recreated in its place. Healthy indices are never
    touched, and a missing-only refill can then restore just the lost rows.

    Env-gated per Rule 0.2: ``NOUGEN_QUARANTINE_MALFORMED_ON_BOOT`` (default
    on; "0"/"false"/"no"/"off" disables). No-op in snapshot mode - published
    snapshots are immutable artifacts.

    Returns a list of {"index", "moved_to", "reason"} dicts, one per
    quarantined DB, so callers can log and surface the action.
    """
    flag = os.environ.get("NOUGEN_QUARANTINE_MALFORMED_ON_BOOT", "1")
    if flag.strip().lower() in ("0", "false", "no", "off"):
        return []
    from . import snapshot_mode  # pylint: disable=import-outside-toplevel
    if snapshot_mode.enabled() and snapshot_mode.snapshot_dir() is not None:
        return []
    quarantined = []
    recent_ok = _quarantine_recent_ok()
    for i in range(1, MAX_DB_COUNT + 1):
        path = get_db_path(i)
        if not path.exists():
            continue
        if str(path) in recent_ok:
            # Checked clean inside the recheck window: skip. quick_check is
            # O(file size) - 741s over a 12 GB grid on WhoArt (2026-11-12) - and
            # a node that restarts several times an hour paid it every boot,
            # starving recall the whole time. Corruption between checks is still
            # covered by the per-DB scan guards (see the docstring above).
            continue
        reason = None
        # Attempt 1: check integrity. If it fails, retry once on a fresh connection
        # to ensure transient incoherent reads on network/fuse mounts don't trigger
        # spurious quarantines.
        for attempt in range(2):
            reason = None
            try:
                conn = sqlite3.connect(str(path), timeout=sqlite_timeout_s())
                try:
                    row = conn.execute("PRAGMA quick_check(1);").fetchone()
                finally:
                    conn.close()
                if row and str(row[0]).lower() == "ok":
                    reason = None
                    break
                reason = str(row[0]) if row else "quick_check returned no row"
            except (sqlite3.DatabaseError, OSError) as exc:
                reason = f"{type(exc).__name__}: {exc}"
            if attempt == 0:
                time.sleep(0.1)

        if reason is None:
            _quarantine_record_ok(path)
            continue

        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dest = path.with_name(f"{path.name}.malformed-{stamp}")
        try:
            path.rename(dest)
        except OSError as exc:
            # Locked or volume-level fault: leave it - the per-DB scan guards
            # already skip unreadable files, so this is no worse than before.
            logger.error("grid DB %s failed quick_check but could not be "
                         "quarantined (%s): %s", i, reason, exc)
            continue
        for suffix in ("-wal", "-shm"):
            side = Path(str(path) + suffix)
            if side.exists():
                try:
                    side.rename(Path(str(dest) + suffix))
                except OSError as exc:
                    logger.error("grid DB %s sidecar %s not moved: %s",
                                 i, suffix, exc)
        _INITIALIZED_DBS.discard((str(path.parent), i))
        init_db(i)
        logger.error("grid DB %s quarantined to %s (%s) and recreated empty",
                     i, dest.name, reason)
        try:
            from . import history  # pylint: disable=import-outside-toplevel
            history.log_event(0, i, "DB_QUARANTINED",
                              metadata={"moved_to": dest.name, "reason": reason})
        except Exception:  # pylint: disable=broad-except
            pass
        quarantined.append({"index": i, "moved_to": dest.name, "reason": reason})
    return quarantined


def init_db(index: int = 1):  # noqa: C901
    """Initializes the substrate schema (Module 6: Copy Successful Topology).

    Idempotent, but re-running CREATE TABLE / DROP+CREATE TRIGGER on every
    capture dominates bulk-ingestion cost — so each (vault, index) pair is
    initialized once per process. Keyed by vault dir because tests and tools
    repoint NOUGEN_VAULT_DIR/GLOBAL_DIR mid-process.
    """
    from . import snapshot_mode  # pylint: disable=import-outside-toplevel
    if snapshot_mode.enabled() and snapshot_mode.snapshot_dir() is not None:
        # Snapshot artifacts are published complete and immutable; there is
        # nothing to initialize and nothing may be written.
        return
    vault = _ensure_active_vault_dir()
    key = (str(vault), index)
    if key in _INITIALIZED_DBS:
        return
    conn = get_connection(index)
    try:
        cursor = conn.cursor()

        # Main table for shards (Module 3: Deep Grep Latent Structure)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS shards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                event_type TEXT NOT NULL,
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                tags TEXT,
                utility_score REAL DEFAULT 1.0, -- usefulness prior: weight term in the relevance blend (Module 20)
                access_count INTEGER DEFAULT 0,
                file_hash TEXT UNIQUE NOT NULL,
                domain_key TEXT DEFAULT 'global'
            );
        """)

        # Add embedding column if missing (Module 11: Transform Architecture)
        try:
            cursor.execute("ALTER TABLE shards ADD COLUMN embedding BLOB;")
        except sqlite3.OperationalError:
            pass

        # Add domain_key column if missing (Sub-Graph Context Isolation)
        try:
            cursor.execute("ALTER TABLE shards ADD COLUMN domain_key TEXT DEFAULT 'global';")
        except sqlite3.OperationalError:
            pass

        # Add density_score column if missing
        try:
            cursor.execute("ALTER TABLE shards ADD COLUMN density_score REAL DEFAULT 1.0;")
        except sqlite3.OperationalError:
            pass

        # Add consolidated column if missing
        try:
            cursor.execute("ALTER TABLE shards ADD COLUMN consolidated INTEGER DEFAULT 0;")
        except sqlite3.OperationalError:
            pass

        # Sensitivity classification (schema v2): 'normal' bodies stay plaintext,
        # 'private'/'secret' bodies are AES-GCM encrypted by private_vault before
        # they are written. enc=1 marks a row whose content column is ciphertext.
        try:
            cursor.execute("ALTER TABLE shards ADD COLUMN sensitivity TEXT DEFAULT 'normal';")
        except sqlite3.OperationalError:
            pass

        try:
            cursor.execute("ALTER TABLE shards ADD COLUMN enc INTEGER DEFAULT 0;")
        except sqlite3.OperationalError:
            pass

        # Machine provenance (schema v3): stamps which node (hostname) wrote the shard.
        try:
            cursor.execute("ALTER TABLE shards ADD COLUMN machine TEXT DEFAULT '';")
        except sqlite3.OperationalError:
            pass

        # Validity window (schema v4, Toujou): when a shard stops being
        # true, and when it was last re-confirmed. Both nullable; recall sorts
        # expired shards below live ones (see _mark_expired).
        for _col in ("valid_until TEXT", "last_verified TEXT"):
            try:
                cursor.execute(f"ALTER TABLE shards ADD COLUMN {_col};")
            except sqlite3.OperationalError:
                pass

        # Relay provenance (schema v3): older nodes did not retain the
        # publisher URI, so add it idempotently during normal startup.
        try:
            cursor.execute("ALTER TABLE shards ADD COLUMN source_uri TEXT;")
        except sqlite3.OperationalError:
            pass

        # Bi-temporal (memmesh move, schema v4): `timestamp` is EVENT time (when
        # it happened; original_timestamp wins), learned_utc is when THIS node
        # stored it. retrieve(as_of=) filters on learned_utc; legacy rows are
        # NULL and fall back to timestamp, their best available estimate.
        try:
            cursor.execute("ALTER TABLE shards ADD COLUMN learned_utc TEXT;")
        except sqlite3.OperationalError:
            pass

        # Exact-title lookups: retrieve() pins a shard whose title IS the query.
        try:
            cursor.execute("CREATE INDEX IF NOT EXISTS shards_title_nocase ON shards(title COLLATE NOCASE);")
        except sqlite3.OperationalError:
            pass

        # Replacement links (living_rank): only the few shards that name one they
        # replace are in this partial index, so recall never scans for them. On a
        # large existing DB the build takes seconds, too long for the first recall
        # or a short-lived hook, so build_link_indexes() does it from the node's
        # warm-up; until then recall runs without the links.
        try:
            from . import living_rank  # pylint: disable=import-outside-toplevel
            if (cursor.execute("SELECT MAX(id) FROM shards").fetchone()[0] or 0) <= living_rank.INLINE_INDEX_ROWS:
                cursor.execute(living_rank.LINK_INDEX_SQL)
        except sqlite3.OperationalError:
            pass

        # Create semantic_knowledge table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS semantic_knowledge (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                subject TEXT NOT NULL,
                predicate TEXT NOT NULL,
                confidence_score REAL DEFAULT 1.0,
                domain_key TEXT DEFAULT 'global',
                updated_at TEXT NOT NULL,
                UNIQUE(subject, predicate)
            );
        """)

        # Create index for semantic domain lookup
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_semantic_domain_subject 
            ON semantic_knowledge (domain_key, subject);
        """)

        # Create composite index for domain-bound retrieval
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_shards_domain_utility 
            ON shards (domain_key, utility_score DESC);
        """)


        # FTS5 with Trigram for fuzzy recall (Module 1: Metamers)
        # Tokenizer is env-selectable (P1: NOUGEN_FTS_TOKENIZER, default
        # trigram) so the trigram-vs-plain comparison can build a plain
        # vault without code edits. Vault-creation-time choice: the
        # CREATE below is IF NOT EXISTS, so an existing table keeps its
        # original tokenizer and a mismatch is logged, never silently
        # rebuilt (a rebuild would re-tokenize every row on open).
        fts_tokenizer = _fts_tokenizer()
        try:
            cursor.execute(f"""
                CREATE VIRTUAL TABLE IF NOT EXISTS shards_fts USING fts5(
                    title,
                    content,
                    content='shards',
                    content_rowid='id',
                    tokenize='{fts_tokenizer}'
                );
            """)
        except sqlite3.OperationalError:
            cursor.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS shards_fts USING fts5(
                    title,
                    content,
                    content='shards',
                    content_rowid='id',
                    tokenize='unicode61'
                );
            """)
        _fts_sql_row = cursor.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='shards_fts'"
        ).fetchone()
        if _fts_sql_row and _fts_sql_row[0]:
            _fts_sql = str(_fts_sql_row[0]).lower()
            if ("trigram" in _fts_sql) != (fts_tokenizer == "trigram"):
                logger.warning(
                    "NOUGEN_FTS_TOKENIZER=%r does not match the existing "
                    "shards_fts table (kept as created); rebuild the vault "
                    "to change tokenizers", fts_tokenizer)

        # Sync triggers (Module 18: Reconstruct Coherence).
        # The FTS index must stay coherent on every write, not just inserts. Without
        # the delete/update triggers, edited or removed shards leave stale rows that
        # keep matching searches. External-content FTS5 needs the special 'delete'
        # command rows to retract a row before re-indexing it.
        #
        # The update trigger is scoped to the two columns the index covers. Unscoped,
        # it re-tokenized a row's full text on EVERY update, so decay_utility_scores
        # (an UPDATE of utility_score on every row of all nine databases) became ~270k
        # FTS delete+insert pairs and `dream wake` outran its 900s stage timeout.
        # The DROP/CREATE here runs on first open in each process, so existing
        # databases pick up the narrower trigger without a separate migration.
        cursor.execute("DROP TRIGGER IF EXISTS shards_ai")
        cursor.execute("DROP TRIGGER IF EXISTS shards_ad")
        cursor.execute("DROP TRIGGER IF EXISTS shards_au")
        cursor.execute("""
            CREATE TRIGGER shards_ai AFTER INSERT ON shards BEGIN
                INSERT INTO shards_fts(rowid, title, content) VALUES (new.id, new.title, new.content);
            END;
        """)
        cursor.execute("""
            CREATE TRIGGER shards_ad AFTER DELETE ON shards BEGIN
                INSERT INTO shards_fts(shards_fts, rowid, title, content)
                VALUES ('delete', old.id, old.title, old.content);
            END;
        """)
        cursor.execute("""
            CREATE TRIGGER shards_au AFTER UPDATE OF title, content ON shards BEGIN
                INSERT INTO shards_fts(shards_fts, rowid, title, content)
                VALUES ('delete', old.id, old.title, old.content);
                INSERT INTO shards_fts(rowid, title, content) VALUES (new.id, new.title, new.content);
            END;
        """)

        # Timestamp guard: any writer that stores time.time() (seconds or ms) in `timestamp`
        # produced values that sort as the year 1789 and vanish from date-window recall
        # (2026-10-04: 398 rows on blade, 91 on phoebus from an unidentified Antigravity writer
        # that bypasses capture()). Normalize at the schema so unknown writers are covered too.
        # Only plain numbers in the 2000-2100 epoch range are touched; nothing else is guessed.
        _ts_numeric = (
            "new.timestamp IS NOT NULL AND new.timestamp <> '' "
            "AND new.timestamp NOT GLOB '*[^0-9.]*' "
            "AND CAST(new.timestamp AS REAL) BETWEEN 946684800 AND 4102444800000"
        )
        _ts_iso = (
            "strftime('%Y-%m-%dT%H:%M:%fZ', CASE WHEN CAST(new.timestamp AS REAL) >= 1e12 "
            "THEN CAST(new.timestamp AS REAL) / 1000.0 ELSE CAST(new.timestamp AS REAL) END, 'unixepoch')"
        )
        cursor.execute("DROP TRIGGER IF EXISTS shards_ts_norm_ai")
        cursor.execute("DROP TRIGGER IF EXISTS shards_ts_norm_au")
        cursor.execute(f"""
            CREATE TRIGGER shards_ts_norm_ai AFTER INSERT ON shards WHEN {_ts_numeric} BEGIN
                UPDATE shards SET timestamp = {_ts_iso} WHERE id = new.id;
            END;
        """)
        cursor.execute(f"""
            CREATE TRIGGER shards_ts_norm_au AFTER UPDATE OF timestamp ON shards WHEN {_ts_numeric} BEGIN
                UPDATE shards SET timestamp = {_ts_iso} WHERE id = new.id;
            END;
        """)

        conn.commit()
        _INITIALIZED_DBS.add(key)
    finally:
        conn.close()


def get_dedup_path():
    """Path to the central dedup index (Module 12: Refactor Complexity)."""
    return _ensure_active_vault_dir() / "dedup_index.db"


def _get_dedup_connection():
    """
    Connection to the central file_hash -> db_index map that makes global
    deduplication O(1): one indexed lookup instead of opening all 9 cluster
    databases per capture. The per-DB UNIQUE(file_hash) constraint remains
    the authority; this index is a router/cache in front of it.
    """
    conn = sqlite3.connect(str(get_dedup_path()), timeout=sqlite_timeout_s())
    mode = get_vault_journal_mode()
    conn.execute(f"PRAGMA journal_mode={mode};")
    # Same durability contract as the shard DBs (P0): FULL, set deliberately.
    conn.execute(f"PRAGMA synchronous={get_vault_synchronous_mode()};")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS hashes (
            file_hash TEXT PRIMARY KEY,
            db_index INTEGER NOT NULL
        ) WITHOUT ROWID;
    """)
    return conn


def _ensure_dedup_index(conn) -> None:
    """
    Lazy one-time backfill: an empty index alongside populated shard DBs
    means we predate the index (or it was deleted) — rebuild it with one
    scan so legacy hashes in overflow DBs keep deduplicating correctly.
    """
    if conn.execute("SELECT 1 FROM hashes LIMIT 1").fetchone():
        return
    for i in range(1, MAX_DB_COUNT + 1):
        if not get_db_path(i).exists():
            continue
        # A corrupt DB here does not break a read, it silently degrades DEDUP:
        # the backfill aborts, hashes from the remaining DBs never land, and
        # global dedup starts missing duplicates with no error anywhere.
        src = None
        try:
            src = get_connection(i)
            rows = src.execute("SELECT file_hash FROM shards").fetchall()
            conn.executemany(
                "INSERT OR IGNORE INTO hashes (file_hash, db_index) VALUES (?, ?)",
                [(r["file_hash"], i) for r in rows])
        except (sqlite3.DatabaseError, OSError) as exc:
            logger.error("grid DB %s unreadable during dedup backfill, skipping it: %s: %s",
                         i, type(exc).__name__, exc)
            continue
        finally:
            if src is not None:
                src.close()
    conn.commit()


def cosine_similarity(vec1: list, vec2: list) -> float:
    """Measures semantic alignment (Module 7: Transpose Patterns)."""
    if not vec1 or not vec2 or len(vec1) != len(vec2):
        return 0.0
    return float(np.dot(vec1, vec2))


def resolve_domain_from_path(target_path: Optional[str] = None) -> str:
    """
    Dynamically resolve the domain key by walking up the directory tree
    to find a project indicator (.git, pyproject.toml, package.json, or .nougen_vault).
    """
    if not target_path:
        target_path = os.getcwd()
    
    current = Path(target_path).resolve()
    if current.is_file():
        current = current.parent
        
    for parent in [current] + list(current.parents):
        # Look for project indicators
        indicators = [".git", ".nougen_vault", "pyproject.toml", "package.json"]
        if any((parent / ind).exists() for ind in indicators):
            parts = parent.parts
            if len(parts) >= 2:
                if parts[-2].lower() in ["watchtower", "nougen", "agents"]:
                    return f"{parts[-2]}/{parts[-1]}"
            return parts[-1]
            
    return "global"


def elevated_compression_density(content: str) -> float:
    """Elevated offline information density proxy using zlib compression ratios.

    Subtracts the static 11-byte zlib header/trailer overhead before dividing,
    and applies a sigmoid length penalty so shards under 64 characters cannot
    saturate the density ceiling.
    """
    raw = content.encode("utf-8")
    n = len(raw)
    if n == 0:
        return 0.0
    compressed_len = max(1, len(zlib.compress(raw, level=6)) - 11)
    raw_ratio = min(1.0, compressed_len / n)
    length_gate = 1.0 / (1.0 + math.exp(-(n - 64) / 16.0))
    return float(raw_ratio * length_gate)


def compression_density(content: str) -> float:
    """Local, offline density estimate: elevated zlib ratio with sigmoid length gate.

    Exposed separately from `calculate_contrastive_perplexity` so bulk callers
    can opt out of the per-item LLM round trip.
    """
    if not content:
        return 0.0
    try:
        return elevated_compression_density(content)
    except Exception:
        return 0.5


def _llm_scoring_enabled() -> bool:
    """Whether to spend a model call scoring density. Off unless asked.

    A named function rather than an inline check because the test-environment
    guard used to be inline, which made the opt-in path impossible to exercise:
    "pytest" is always in sys.modules under a test run, so the function
    returned the fallback before reaching anything worth testing. A guard that
    makes its own feature untestable is a guard nobody can verify.
    """
    import sys
    if "pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return (os.environ.get("NOUGEN_DENSITY_LLM") or "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def calculate_contrastive_perplexity(content: str) -> float:
    """Estimates information density / contrastive perplexity using local Ollama or OpenRouter."""
    if not content:
        return 1.0

    # Heuristic compression-based fallback: ratio of gzip size to raw size.
    # (A Lidstone bigram SELF-perplexity per docs/theory/n-gram-topologies.md
    # §9 was evaluated and rejected here: without a reference corpus to fit,
    # self-perplexity is degenerate - both boilerplate AND short novel text
    # have near-deterministic self-transitions and score ~1. The doc's metric
    # needs a fitted reference model; revisit if a vault-wide corpus model is
    # ever built.)
    fallback_score = compression_density(content)

    if not _llm_scoring_enabled():
        return fallback_score

    # LLM scoring is OPT-IN, because it was costing 48 seconds per capture.
    #
    # Measured on this box: the SQLite write is 0.03s and compression_density
    # above is 0.0000s; the whole 48s was one local Ollama inference to produce
    # a single float. Nine shards took six minutes of wall time for nine local
    # writes, and it never failed — it just waited, which is why nobody caught
    # it. A memory system that takes a minute to remember something does not
    # get used at the moment it matters.
    #
    # Nothing is lost by defaulting off. The fallback already fires on every
    # box without Ollama running, so the vault ALREADY holds a mix of
    # LLM-derived and gzip-derived scores depending on which machine happened
    # to capture — the metric was never comparable across records. Deterministic
    # and instant everywhere is strictly better than slow and inconsistent.
    #
    # Set NOUGEN_DENSITY_LLM=1 to restore model scoring; it is then bounded by
    # NOUGEN_DENSITY_TIMEOUT seconds (default 5) so it can degrade rather than
    # hang. The bound is enforced by running the scorer on a daemon thread and
    # abandoning it — no chat() in models_client takes a timeout argument, so a
    # deadline checked only between attempts would gate whether a call STARTS
    # while doing nothing about one already in flight. That version was written
    # first and measured at 48s with the budget set to 3.
    try:
        _budget = float(os.environ.get("NOUGEN_DENSITY_TIMEOUT") or 5.0)
    except ValueError:
        _budget = 5.0

    import threading
    _result: list = []

    def _score() -> None:
        try:
            _result.append(_llm_density(content))
        except Exception:
            pass

    _worker = threading.Thread(target=_score, daemon=True)
    _worker.start()
    _worker.join(_budget)
    return _result[0] if _result else fallback_score


def _llm_density(content: str) -> Optional[float]:
    """Ask a model for a density score. Returns None if no provider answers.

    Split out of calculate_contrastive_perplexity so the caller can abandon it
    on a deadline: it runs on a daemon thread, and a thread that outlives its
    budget is dropped rather than waited on.
    """

    # Try local Ollama first
    try:
        from .models_client import get_best_available_client
        client = get_best_available_client()
        if client and client.is_alive():
            models = client.list_models()
            # Preference order is configuration, not a constant: take the first
            # preferred tag the daemon actually reports, else whatever it has.
            preferred = [
                m.strip()
                for m in os.getenv(
                    "NOUGEN_DENSITY_MODELS", "gemma4:e2b-it-qat,gemma4:e4b-it-qat"
                ).split(",")
                if m.strip()
            ]
            # Ollama cloud models are paid since 2026-11-18: never picked by default.
            local_models = [m for m in models if "cloud" not in str(m)]
            best_model = next(
                (p for p in preferred if p in models),
                local_models[0] if local_models else None,
            )
            if best_model:
                prompt = (
                    "Analyze the following text and estimate its information density / contrastive perplexity score "
                    "between 0.0 (generic filler, boilerplate, highly redundant) and 1.0 (extremely dense, novel, high surprisal). "
                    "Provide ONLY the float number in your response, nothing else.\n\n"
                    f"Text: {content[:1000]}"
                )
                res_str = client.chat(best_model, [{"role": "user", "content": prompt}])
                import re
                match = re.search(r"\d+\.\d+", res_str)
                if match:
                    return float(match.group(0))
    except Exception:
        pass

    # Try OpenRouter free model
    try:
        from openrouter_guard import call_openrouter
        from .models_client import OpenRouterClient
        prompt = (
            "Analyze the following text and estimate its information density / contrastive perplexity score "
            "between 0.0 (generic filler, boilerplate, highly redundant) and 1.0 (extremely dense, novel, high surprisal). "
            "Provide ONLY the float number in your response, nothing else.\n\n"
            f"Text: {content[:1000]}"
        )
        # Resolve the free model dynamically from the live roster — never hardcoded.
        res_str = call_openrouter(prompt=prompt, model=OpenRouterClient().preferred_free_model(), temperature=0.1)
        import re
        match = re.search(r"\d+\.\d+", res_str)
        if match:
            return float(match.group(0))
    except Exception:
        pass

    # No provider answered; the caller substitutes its own fallback.
    return None


def lost_in_the_middle_reorder(shards: list) -> list:
    """Place highest utility shards at the absolute beginning and end of the retrieval packet."""
    if not shards:
        return []
    reordered = [None] * len(shards)
    left = 0
    right = len(shards) - 1
    for i, shard in enumerate(shards):
        if i % 2 == 0:
            reordered[left] = shard
            left += 1
        else:
            reordered[right] = shard
            right -= 1
    return reordered


#: Count of shards written without an embedding since process start. Read by
#: tooling that wants to assert the "born recallable" invariant actually held.
EMBED_AT_CAPTURE_MISSES = 0


def _embed_at_capture_enabled() -> bool:
    return os.environ.get("NOUGEN_EMBED_AT_CAPTURE", "1").strip().lower() not in (
        "0", "false", "no", "off",
    )


def _embed_for_capture(title: str, content: str) -> Optional[List[float]]:
    """Embed at write time so a shard is recallable the moment it exists.

    This closes the gap that let ~46% of the vault accumulate embedding=NULL:
    embedding only ever happened if a caller passed a vector in or if the
    backfill tool was run later, so coverage tracked ollama's uptime rather than
    anything about the shards. A miss here is NON-FATAL -- losing the shard
    would be worse than losing its vector -- but it is counted and logged rather
    than swallowed, because silent degradation is what hid this for two months.
    """
    global EMBED_AT_CAPTURE_MISSES  # pylint: disable=global-statement
    model = os.environ.get("NOUGEN_EMBED_MODEL", "nomic-embed-text")
    try:
        # Capture-time embed budget. 1.5s was the original default and lost
        # ~90% of captures on phoebus (measured 2026-09-03: 0.25s hot, 4.5s
        # warm, 13.4s cold load for nomic-embed-text). Env-tunable, logged fallback.
        timeout = float(os.environ.get("NOUGEN_EMBED_TIMEOUT",
                                       str(DEFAULT_EMBED_CAPTURE_TIMEOUT_S)))
    except ValueError:
        timeout = 1.5
    try:
        from . import embed_providers  # local import: optional dep path
        vec = embed_providers.embed_text(((title or "") + "\n" + (content or ""))[:4000], os.environ.get("NOUGEN_EMBED_MODEL") or None, timeout=timeout)
    except Exception as exc:  # pylint: disable=broad-except
        vec = None
        logger.debug("embed-at-capture raised: %s", exc)
    if not vec:
        EMBED_AT_CAPTURE_MISSES += 1
        try:
            from . import embed_providers  # pylint: disable=import-outside-toplevel
            why = embed_providers.describe_unavailable(model)
        except Exception:  # pylint: disable=broad-except
            why = "is ollama up?"
        logger.warning(
            "shard written WITHOUT embedding (model=%s, miss #%d) -- semantic recall "
            "will not see it until backfill runs; %s",
            model, EMBED_AT_CAPTURE_MISSES, why,
        )
        return None
    return vec


def _query_embed_enabled() -> bool:
    return os.environ.get("NOUGEN_QUERY_EMBED", "1").strip().lower() not in (
        "0", "false", "no", "off",
    )


def _embed_query(query: str) -> Optional[np.ndarray]:
    """Embed the query at read time so the vector lane actually fires.

    Shards are embedded at write ("born recallable"), but until 2026-08-30 no
    recall caller ever computed a QUERY embedding, so _vector_retrieve was a
    permanent no-op and every recall ran keyword-only against a fully-embedded
    vault. A miss here is non-fatal: recall degrades to keyword lanes exactly
    as before, and the miss is logged rather than swallowed.
    """
    model = os.environ.get("NOUGEN_EMBED_MODEL", "nomic-embed-text")
    try:
        # Default is looser than capture's 1.5s: the first query after an
        # idle period pays ollama's model (re)load, and a cold-load miss here
        # silently degrades every recall to keyword-only.
        timeout = float(os.environ.get("NOUGEN_QUERY_EMBED_TIMEOUT",
                                       os.environ.get("NOUGEN_EMBED_TIMEOUT", "6.0")))
    except ValueError:
        # A cold nomic-embed-text load measured 2.6 s on an idle GPU on
        # WhoArt (2026-09-14); under GPU contention it passed 3 s, so 3.0
        # quietly turned most recalls keyword-only. A down ollama refuses the
        # connection at once, so only a hung one ever waits the full budget.
        timeout = 6.0
    try:
        from . import embed_providers  # local import: optional dep path
        vec = embed_providers.embed_text((query or "")[:4000], os.environ.get("NOUGEN_EMBED_MODEL") or None, timeout=timeout)
    except Exception as exc:  # pylint: disable=broad-except
        vec = None
        logger.debug("query embedding raised: %s", exc)
    if not vec:
        try:
            from . import embed_providers  # pylint: disable=import-outside-toplevel
            why = embed_providers.describe_unavailable(model)
        except Exception:  # pylint: disable=broad-except
            why = "is ollama up?"
        logger.warning("query embedding unavailable (model=%s); recall is keyword-only "
                       "for this query -- %s", model, why)
        return None
    arr = np.array(vec, dtype=np.float32)
    norm = np.linalg.norm(arr)
    return (arr / norm) if norm > 0 else None


#: Grid DBs whose FILES failed a write with a corruption-class error this
#: process. Hash-routed writes skip them (content lands in the next healthy
#: DB); retrieval already degrades per-DB on its own.
_QUARANTINED_WRITE_DBS: set = set()


def _next_healthy_write_index(after: int) -> int:
    """Next write target after `after`, skipping quarantined indexes."""
    for step in range(1, MAX_DB_COUNT + 1):
        cand = ((after - 1 + step) % MAX_DB_COUNT) + 1
        if cand not in _QUARANTINED_WRITE_DBS:
            return cand
    raise LookupError("every grid DB is quarantined for writes")


class CaptureResult(dict):
    """What `capture()` hands back: a bool that can also say what happened.

    A bare True/False could not tell a caller whether a write FAILED or was a
    no-op DUPLICATE, and could not name the row it wrote - so every surface
    downstream could only forward "success" or "already exists", and a caller
    that saw a falsy answer had no way to know which. Observed live: a capture
    answered with an empty object and had in fact SUCCEEDED, while later ones
    answered identically and had not landed.

    It subclasses `dict` for two reasons: JSON/MCP serialization keeps working
    with no encoder of its own, and `__bool__` is the `captured` flag, so every
    existing `if capture(...)` / `assert capture(...)` caller keeps its exact
    old meaning. Identity checks (`is True`) do not survive and are not part of
    the contract - truthiness is.

    Keys: `captured` (bool), `shard_id`/`db_index` (ints, present when the row
    is known), `reason` (stable machine token: "written" / "duplicate" /
    "error"), and `error` (short human string, only when nothing was written).
    """

    __slots__ = ()

    def __bool__(self) -> bool:
        return bool(self.get("captured", False))

    # Attribute access alongside the mapping. Callers that serialize this over
    # MCP want the dict; callers reading it in Python want `.captured` rather
    # than `["captured"]`, and a missing key should read as absent instead of
    # raising - a result that failed before it ever reached a DB legitimately
    # has no shard_id.
    @property
    def captured(self) -> bool:
        return bool(self.get("captured", False))

    @property
    def shard_id(self):
        return self.get("shard_id")

    @property
    def db_index(self):
        return self.get("db_index")

    @property
    def reason(self):
        return self.get("reason")

    @property
    def error(self):
        return self.get("error")


def _capture_machine() -> str:
    """Machine stamped on a shard: the resolved node alias, not a raw hostname."""
    try:
        from .machine import sender_identity
        return sender_identity()["node"]
    except Exception:  # identity must never block a capture
        return socket.gethostname()


def capture(event_type: str, title: str, content: str,
            tags: Optional[List[str]] = None, embedding: Optional[List[float]] = None,
            domain_key: Optional[str] = None, density_score: Optional[float] = None,
            sensitivity: Optional[str] = None,
            original_timestamp: Optional[str] = None,
            source_uri: Optional[str] = None,
            utility: Optional[float] = None,
            valid_until: Optional[str] = None,
            consolidate: Optional[bool] = None,
            poe: Optional[dict] = None,
            evidence: Optional[dict] = None) -> bool:
    """Saves a unit of experience (Module 5: Extract Invariants).

    `sensitivity` is 'normal' (default, plaintext -- the existing corpus),
    'private', or 'secret'. Private and secret bodies are AES-256-GCM encrypted
    by private_vault before they reach SQLite, so personal-scope material
    (finances, health, identity documents) is not readable from the DB file.
    Titles and tags stay plaintext: they are the only handle recall has on an
    encrypted shard, so keep identifying detail out of them.

    `original_timestamp` (ISO-8601 string) stamps migrated content at its TRUE
    era instead of migration time, so date-window queries and coverage
    histograms reflect when the experience actually happened. An unparseable
    value logs a warning and falls back to now -- it never crashes a write.

    `source_uri` and `utility` are compatibility fields used by relay and other
    publishers. Provenance is retained in the shard row, while `utility` seeds
    the usefulness prior without requiring callers to know the SQLite schema.
    """
    from . import private_vault as _pv  # pylint: disable=import-outside-toplevel
    from .brain_scan.redaction import redact_content  # pylint: disable=import-outside-toplevel

    # A shard is a durable publication surface. Redact credential-shaped text
    # before hashing, embedding, indexing, or encryption so neither SQLite nor
    # an embedding blob preserves a recoverable copy of a leaked credential.
    title = redact_content(str(title))
    content = redact_content(str(content))
    if tags:
        tags = [redact_content(str(tag)) for tag in tags]

    # Truth Anchor: a completion-tagged shard must carry proof of execution.
    from . import poe_gate as _poe  # pylint: disable=import-outside-toplevel
    allowed, poe_errors = _poe.check(tags, content, poe if poe is not None else evidence,
                                     event_type=event_type, title=title)
    if not allowed:
        logger.warning("capture: rejected unproven completion claim %r: %s",
                       title, "; ".join(poe_errors))
        return CaptureResult(captured=False, reason="unproven_completion",
                             error="completion claim without proof: " + "; ".join(poe_errors)[:300])

    # Opt-in write-time consolidation (consolidate.py): tags a fact that supersedes,
    # conflicts with, or duplicates a neighbour. Never blocks or alters the write.
    from . import consolidate as _cons  # pylint: disable=import-outside-toplevel
    if _cons.enabled(consolidate):
        tags = list(tags or []) + _cons.consolidation_tags(
            title, content, list(tags or []),
            lambda q, limit=5: retrieve(q, limit=limit, domain_key=domain_key))
        # The neighbour was found in this vault, so the link can name this node.
        # Only a link pinned like that may take the old shard out of an answer.
        node = _capture_machine()
        tags = [f"{t}@{node}" if re.fullmatch(r"supersedes:\d+@db\d+", str(t)) else t for t in tags]

    sensitivity = _pv.normalize_sensitivity(sensitivity)
    if not domain_key:
        domain_key = resolve_domain_from_path()

    if density_score is None:
        density_score = calculate_contrastive_perplexity(content)

    try:
        utility_score = float(utility) if utility is not None else 1.0
    except (TypeError, ValueError):
        logger.warning("capture: invalid utility %r; falling back to schema default", utility)
        utility_score = 1.0

    source_uri_value = (
        redact_content(str(source_uri)) if source_uri is not None else None
    )

    # Clean the content for O(1) deduplication hashing to exclude injected recall packets or static context.
    clean_content = content
    if "=== NOUGENSHARDS RECALL PACKET" in content:
        clean_content = content.split("=== NOUGENSHARDS RECALL PACKET")[0].strip()

    # Dedup + vault-routing fingerprint, not a security hash. Must stay MD5:
    # changing the digest would re-route every write and break dedup against
    # every stored fhash.
    fhash = hashlib.md5(
        clean_content.encode("utf-8", errors="ignore"), usedforsecurity=False
    ).hexdigest()

    from . import snapshot_mode  # pylint: disable=import-outside-toplevel
    if snapshot_mode.enabled():
        # This node serves read-only snapshot artifacts and must never write
        # sqlite (that is what corrupted every Space-local grid). Captures
        # forward to the writer node over the tunnel instead.
        fwd = snapshot_mode.forward_capture({
            "title": title, "content": content, "event_type": event_type,
            "tags": tags, "domain_key": domain_key,
            "density_score": density_score, "sensitivity": sensitivity,
            "original_timestamp": original_timestamp,
            "valid_until": valid_until,
        })
        return CaptureResult(fwd)

    # Global Deduplication (Module 12): one indexed lookup in the central
    # hash index — O(1) — instead of scanning all 9 cluster databases.
    # The index also covers legacy hashes living in overflow DBs (a shard's
    # home shifts off its routing target when that DB was full at write time).
    dconn = _get_dedup_connection()
    try:
        _ensure_dedup_index(dconn)
        dup = dconn.execute("SELECT db_index FROM hashes WHERE file_hash = ?",
                            (fhash,)).fetchone()
        if dup:
            # Name the row we are deduplicating AGAINST (blade, 2026-09-07).
            # A bare "duplicate" with no identity is why /sync/push callers
            # could not tell "your payload is already durable at row N" from
            # "your write failed" -- forward_capture inferred the latter and
            # reported captured:false over four writes that had in fact landed
            # (24540@db1, 26155@db9, 27509@db4, 30203@db7). Identity turns a
            # dedup hit into a positive statement about durability.
            dup_index = dup[0] if not isinstance(dup, sqlite3.Row) else dup["db_index"]
            dup_id = None
            # Short-lived READ-ONLY handle, opened and closed here rather than
            # taken from the shared pool: a dedup answer must not leave a new
            # file handle on a grid DB it would not otherwise have touched.
            # (Caught by tmpdir teardown on Windows, which cannot unlink an
            # open .db -- a leaked handle in a test is a leaked handle in
            # production too, it just fails somewhere less visible.)
            dup_conn = None
            try:
                dup_path = get_db_path(dup_index)
                if dup_path.exists():
                    dup_conn = sqlite3.connect(f"file:{dup_path}?mode=ro", uri=True)
                    row = dup_conn.execute(
                        "SELECT id FROM shards WHERE file_hash = ? LIMIT 1",
                        (fhash,)).fetchone()
                    if row is not None:
                        dup_id = row[0]
            except Exception:  # pylint: disable=broad-except
                pass  # identity is a bonus; never fail a dedup answer over it
            finally:
                if dup_conn is not None:
                    try:
                        dup_conn.close()
                    except Exception:  # pylint: disable=broad-except
                        pass
            result = CaptureResult(
                captured=False, reason="duplicate",
                error="duplicate: identical content is already in the vault")
            # NOT `shard_id`/`db_index`: those mean "the row THIS call wrote",
            # and this call wrote nothing. Claiming them here would let a
            # caller take credit for someone else's write. Separate keys keep
            # both facts true at once -- see test_no_silent_failures.py, which
            # pins "nothing was written, so no id may be claimed".
            result["existing_db_index"] = dup_index
            if dup_id is not None:
                result["existing_shard_id"] = dup_id
            # `durable` is the fact the caller actually needs: this exact
            # content IS on disk, whoever put it there.
            result["durable"] = True
            return result

        target_idx = get_write_index(fhash)

        # Born recallable: if the caller did not supply a vector, make one now.
        # Never for private/secret bodies: the embedder sees plaintext (and may be a
        # remote endpoint), and the vector is stored unencrypted and leaks what the
        # encrypted body says. Such shards are recallable by title/tags only. A
        # caller-supplied vector is dropped too, so no importer can bypass this.
        if _pv.should_encrypt(sensitivity):
            embedding = None
        elif embedding is None and _embed_at_capture_enabled():
            embedding = _embed_for_capture(title, content)

        emb_blob = None
        if embedding:
            arr = np.array(embedding, dtype=np.float32)
            norm = np.linalg.norm(arr)
            if norm > 0:
                arr = arr / norm
            emb_blob = sqlite3.Binary(arr.tobytes())

        tags_str = json.dumps(tags or [])
        timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        if original_timestamp:
            try:
                # Validate; store the normalized ISO form so lexicographic
                # date-prefix comparisons (the window contract) stay sound.
                parsed = datetime.fromisoformat(
                    str(original_timestamp).replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                timestamp = parsed.astimezone(timezone.utc).isoformat().replace(
                    "+00:00", "Z")
            except (ValueError, TypeError):
                logger.warning(
                    "capture: unparseable original_timestamp %r; "
                    "falling back to now", original_timestamp)

        # Validity window (Toujou): a shard may declare when it stops being
        # true. Normalized to UTC ISO so recall can compare it; an unparseable
        # value is dropped with a warning, never a failed write.
        valid_until_value = _normalize_iso(valid_until) if valid_until else None
        verified_now = datetime.now(timezone.utc).isoformat(timespec="seconds")

        # Encrypt LAST, immediately before the write: the dedup hash, the blob
        # gate, the redactor and the embedder all need the real text, and the
        # AFTER INSERT trigger that feeds shards_fts reads new.content -- so
        # encrypting here is also what keeps the plaintext body out of the
        # full-text index. Private shards are therefore findable by title and
        # tag, not by body text. That tradeoff is the point.
        stored_content = content
        enc_flag = 0
        if _pv.should_encrypt(sensitivity):
            stored_content = _pv.encrypt_text(content)
            enc_flag = 1

        # Writes route AROUND corrupt DB files. capture() used to let a
        # corruption-class error raise straight out, and /sync/push turned
        # that into a 500 for its whole batch -- so every shard whose hash
        # routed to a malformed DB was un-ingestable, deterministically
        # (observed on the Space 2026-08-30: DB8 malformed, exactly the
        # batches carrying DB8-routed hashes kept failing all three retries).
        if target_idx in _QUARANTINED_WRITE_DBS:
            target_idx = _next_healthy_write_index(target_idx)
            init_db(target_idx)
        inserted = False
        _schema_healed = False
        for _reroute in range(MAX_DB_COUNT + 1):
            conn = None
            try:
                # init_db and get_connection both open the DB file, so they
                # raise the same corruption-class errors as the INSERT and must
                # sit inside this guard.
                init_db(target_idx)
                conn = get_connection(target_idx)
                cursor = conn.execute("""
                    INSERT INTO shards (timestamp, event_type, title, content, tags, file_hash, embedding, domain_key, density_score, sensitivity, enc, source_uri, utility_score, learned_utc, valid_until, last_verified, machine)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (timestamp, event_type, title, stored_content, tags_str, fhash, emb_blob, domain_key, density_score, sensitivity, enc_flag, source_uri_value, utility_score,
                      datetime.now(timezone.utc).isoformat(timespec="seconds"), valid_until_value, verified_now, _capture_machine()))
                conn.commit()

                # Log CREATED event
                from . import history # pylint: disable=import-outside-toplevel
                history.log_event(cursor.lastrowid or 0, target_idx, "CREATED", new_score=utility_score)
                inserted = True
                break
            except sqlite3.IntegrityError:
                # Target DB already holds the hash (index was stale) — repair the
                # index so the next lookup short-circuits without touching shards.
                dconn.execute(
                    "INSERT OR IGNORE INTO hashes (file_hash, db_index) VALUES (?, ?)",
                    (fhash, target_idx))
                dconn.commit()
                return CaptureResult(captured=False, reason="duplicate",
                                     db_index=target_idx,
                                     error="duplicate: row already present in the routed DB")
            except sqlite3.OperationalError as op_err:
                # A DB file replaced or emptied mid-process (rotation, restore,
                # a fresh vault dir) still sits in _INITIALIZED_DBS, so
                # init_db() skips it and the INSERT hits "no such table".
                # Self-heal deterministically: forget the cached init, rebuild
                # the schema (idempotent CREATE IF NOT EXISTS), retry once.
                if "no such table" in str(op_err) and not _schema_healed:
                    _schema_healed = True
                    _INITIALIZED_DBS.discard((str(_ensure_active_vault_dir()), target_idx))
                    logger.warning("grid DB %s lost its schema (%s); re-initializing",
                                   target_idx, op_err)
                    continue
                # Locked/busy is NOT corruption: quarantining a merely-locked
                # DB would permanently divert its hash range. Preserve the
                # pre-quarantine contract and let the caller see it.
                raise
            except sqlite3.DatabaseError as db_err:
                # Checked AFTER IntegrityError (its subclass): reaching here
                # means the DB FILE is bad ("database disk image is
                # malformed"). Quarantine the index for this process, record
                # the degrade, and try the next healthy DB.
                from . import history  # pylint: disable=import-outside-toplevel
                _QUARANTINED_WRITE_DBS.add(target_idx)
                logger.error("grid DB %s quarantined for writes: %s: %s",
                             target_idx, type(db_err).__name__, db_err)
                try:
                    history.log_event(0, target_idx, "DB_DEGRADED",
                                      metadata={"error": f"write: {type(db_err).__name__}: {db_err}"})
                except Exception:  # pylint: disable=broad-except
                    pass
                try:
                    target_idx = _next_healthy_write_index(target_idx)
                except LookupError:
                    logger.error("capture dropped shard %r: every grid DB is "
                                 "quarantined for writes", title[:80])
                    return CaptureResult(
                        captured=False, reason="error",
                        error="every grid DB is quarantined for writes")
                init_db(target_idx)
            finally:
                if conn is not None:
                    conn.close()
        if not inserted:
            return CaptureResult(
                captured=False, reason="error",
                error="write did not land after exhausting healthy grid DBs")

        dconn.execute(
            "INSERT OR IGNORE INTO hashes (file_hash, db_index) VALUES (?, ?)",
            (fhash, target_idx))
        dconn.commit()
        return CaptureResult(captured=True, reason="written",
                             shard_id=int(cursor.lastrowid or 0),
                             db_index=target_idx)
    finally:
        dconn.close()


@dataclass(frozen=True)
class CanonicalShardRef:
    """Deterministic content-addressed shard URI and composite key resolver.

    Eliminates primary key collisions across the 9 SQLite cluster databases
    where integer IDs repeat from 1 to N in every file.
    """
    db_index: int
    shard_id: int
    content_hash: str

    @classmethod
    def compute_hash(cls, domain_key: str, title: str, content: str, origin_ts: str) -> str:
        payload = f"{domain_key.strip()}|{title.strip()}|{content.strip()}|{origin_ts.strip()}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def verify_mutation_target(self, row_domain: str, row_title: str, row_content: str, row_ts: str) -> bool:
        actual_hash = self.compute_hash(row_domain, row_title, row_content, row_ts)
        return actual_hash == self.content_hash


def shards_amend(
    ref: CanonicalShardRef,
    new_content: Optional[str] = None,
    new_title: Optional[str] = None,
    new_utility: Optional[float] = None
) -> bool:
    """Amends a shard only if the target row's CanonicalShardRef cryptographically matches."""
    if not get_db_path(ref.db_index).exists():
        return False
    init_db(ref.db_index)
    conn = get_connection(ref.db_index)
    try:
        row = conn.execute(
            "SELECT domain_key, title, content, timestamp FROM shards WHERE id = ?",
            (ref.shard_id,)
        ).fetchone()
        if not row:
            return False
        if not ref.verify_mutation_target(
            row["domain_key"] or "", row["title"] or "", row["content"] or "", row["timestamp"] or ""
        ):
            logger.error("shards_amend rejected: hash mismatch for ref %s", ref)
            return False
        updates = []
        params = []
        if new_content is not None:
            updates.append("content = ?")
            params.append(new_content)
        if new_title is not None:
            updates.append("title = ?")
            params.append(new_title)
        if new_utility is not None:
            updates.append("utility_score = ?")
            params.append(new_utility)
        if not updates:
            return True
        params.append(ref.shard_id)
        cur = conn.execute(f"UPDATE shards SET {', '.join(updates)} WHERE id = ?", tuple(params))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def shards_retract(ref: CanonicalShardRef, reason: str = "Retracted by cognitive unlearning") -> bool:
    """Retracts a shard by flooring utility to 0.0001, appending a tombstone, and verifying hash."""
    if not get_db_path(ref.db_index).exists():
        return False
    init_db(ref.db_index)
    conn = get_connection(ref.db_index)
    try:
        row = conn.execute(
            "SELECT domain_key, title, content, timestamp, tags FROM shards WHERE id = ?",
            (ref.shard_id,)
        ).fetchone()
        if not row:
            return False
        if not ref.verify_mutation_target(
            row["domain_key"] or "", row["title"] or "", row["content"] or "", row["timestamp"] or ""
        ):
            logger.error("shards_retract rejected: hash mismatch for ref %s", ref)
            return False
        existing_tags = row["tags"] or ""
        new_tags = f"{existing_tags},retracted,tombstone".strip(",")
        tombstone = f"\n[TOMBSTONE: {reason} at {datetime.now(timezone.utc).isoformat()}]"
        updated_content = (row["content"] or "") + tombstone
        cur = conn.execute(
            "UPDATE shards SET utility_score = 0.0001, tags = ?, content = ? WHERE id = ?",
            (new_tags, updated_content, ref.shard_id)
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def purge_shard(shard_id: int, db_index: int, confirm_title: Optional[str] = None,
                content_hash: Optional[str] = None) -> dict:
    """Delete a shard from every place it is recorded, and say so.

    ``shards_forget`` SUPPRESSES (utility 0, tags) and is recoverable. This is
    the irreversible path, and it has to be complete or it is a worse lie than
    suppression: the ``shards_ad`` trigger removes the FTS entry, but the row's
    ``file_hash`` also lives in the central ``dedup_index.db`` ``hashes`` map.
    Leave that behind and a later re-capture of the same text is silently
    reported as a duplicate of a row that no longer exists (observed on the
    node's ``shard_forget`` before this existed). Order: dedup map first, then
    the row, so a crash between the two leaves a re-capturable row rather than
    an unreachable hash.

    Requires ``confirm_title`` (exact current title) or ``content_hash``
    (CanonicalShardRef) so a caller cannot purge a shard it has not seen.
    Returns a receipt with every store touched; raises ValueError on refusal.
    """
    if not confirm_title and not content_hash:
        raise ValueError("purge_shard requires confirm_title or content_hash")
    if not get_db_path(db_index).exists():
        raise ValueError(f"no shard DB at index {db_index}")
    init_db(db_index)
    conn = get_connection(db_index)
    try:
        row = conn.execute(
            "SELECT title, domain_key, content, timestamp, file_hash FROM shards WHERE id = ?",
            (shard_id,)).fetchone()
        if not row:
            raise ValueError(f"no shard with id {shard_id} in db {db_index}")
        title = row["title"] or ""
        domain = row["domain_key"] or ""
        content = row["content"] or ""
        # Core's CanonicalShardRef hashes over `timestamp` (see shards_forget /
        # shards_amend). The node's resolver prefers `original_timestamp` when
        # that column exists and is set, so accept a hash computed either way.
        actual_hash = CanonicalShardRef.compute_hash(domain, title, content, str(row["timestamp"] or ""))
        accepted = {actual_hash.lower()}
        cols = {r[1] for r in conn.execute("PRAGMA table_info(shards)").fetchall()}
        if "original_timestamp" in cols:
            ots = conn.execute("SELECT original_timestamp FROM shards WHERE id = ?", (shard_id,)).fetchone()[0]
            if ots:
                accepted.add(CanonicalShardRef.compute_hash(domain, title, content, str(ots)).lower())
        if content_hash and content_hash.strip().lower() not in accepted:
            raise ValueError(f"CanonicalShardRef hash mismatch for id {shard_id}@db{db_index}: "
                             f"expected {content_hash!r}, found {actual_hash!r}; refusing to purge")
        if confirm_title and title != confirm_title:
            raise ValueError(f"title mismatch for id {shard_id}@db{db_index}: expected "
                             f"{confirm_title[:60]!r}, found {title[:60]!r}; refusing to purge")
        file_hash = row["file_hash"]

        dedup_removed = 0
        if file_hash:
            dconn = _get_dedup_connection()
            try:
                dedup_removed = dconn.execute("DELETE FROM hashes WHERE file_hash = ?", (file_hash,)).rowcount
                dconn.commit()
            finally:
                dconn.close()

        # shards_ad trigger removes the shards_fts entry in the same statement.
        rows_removed = conn.execute("DELETE FROM shards WHERE id = ?", (shard_id,)).rowcount
        conn.commit()
        fts_left = conn.execute("SELECT count(*) FROM shards_fts WHERE rowid = ?", (shard_id,)).fetchone()[0]
    finally:
        conn.close()

    try:
        from . import history  # pylint: disable=import-outside-toplevel
        # Audit row carries identity and hashes only -- never the content.
        history.log_event(shard_id, db_index, "purged",
                          metadata={"content_hash": actual_hash, "file_hash": file_hash})
    except Exception as exc:
        logger.warning("purge_shard: history event not written for %s@db%s: %s", shard_id, db_index, exc)

    return {
        "purged": shard_id, "db_index": db_index, "title": title, "content_hash": actual_hash,
        "canonical_ref": f"{db_index}#{shard_id}:{actual_hash}",
        "rows_removed": rows_removed, "fts_entries_left": fts_left,
        "dedup_entries_removed": dedup_removed, "recoverable": False,
    }


def shards_forget(ref: CanonicalShardRef) -> bool:
    """Suppresses a shard (utility 0.0, tags 'forgotten,suppressed') after
    CanonicalShardRef verification. Recoverable: the row, its FTS entry and its
    dedup hash all stay. For deletion use ``purge_shard``."""
    if not get_db_path(ref.db_index).exists():
        return False
    init_db(ref.db_index)
    conn = get_connection(ref.db_index)
    try:
        row = conn.execute(
            "SELECT domain_key, title, content, timestamp FROM shards WHERE id = ?",
            (ref.shard_id,)
        ).fetchone()
        if not row:
            return False
        if not ref.verify_mutation_target(
            row["domain_key"] or "", row["title"] or "", row["content"] or "", row["timestamp"] or ""
        ):
            logger.error("shards_forget rejected: hash mismatch for ref %s", ref)
            return False
        cur = conn.execute(
            "UPDATE shards SET utility_score = 0.0, tags = 'forgotten,suppressed' WHERE id = ?",
            (ref.shard_id,)
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def mark_verified(shard_id: int, db_index: int, valid_until: Optional[str] = None) -> bool:
    """Record that a shard was re-confirmed true now, optionally moving its
    validity window (Toujou). Returns False when the row does not exist."""
    if not get_db_path(db_index).exists():
        return False
    init_db(db_index)
    conn = get_connection(db_index)
    try:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if valid_until is not None:
            cur = conn.execute("UPDATE shards SET last_verified = ?, valid_until = ? WHERE id = ?",
                               (now, _normalize_iso(valid_until), shard_id))
        else:
            cur = conn.execute("UPDATE shards SET last_verified = ? WHERE id = ?", (now, shard_id))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


# Relevance blend weights (Module 20)
WEIGHT_BM25 = 0.4
WEIGHT_SEMANTIC = 0.6
WEIGHT_LIKELIHOOD = 0.7
WEIGHT_PRIOR = 0.3

# Stage-2 cross-encoder reranker (Tier-1 elevation). 2026 SOTA: a hybrid->rerank
# two-stage pipeline lifts Recall@5 ~+17% / MRR ~+40% over RRF alone. Off by
# default and lazy-loaded, so this is a no-op (zero new deps) until activated:
#   NOUGEN_RERANK=1   pip install FlagEmbedding   (bge-reranker-v2-m3 ~2.27GB)
RERANK_ENABLED = os.environ.get("NOUGEN_RERANK", "0") == "1"
RERANK_MODEL = os.environ.get("NOUGEN_RERANK_MODEL", "BAAI/bge-reranker-v2-m3")
RERANK_CANDIDATES = int(os.environ.get("NOUGEN_RERANK_CANDIDATES", "60"))
_RERANKER = None  # process-cached reranker handle

#: Per-DB ceiling on rows the fuzzy lane will n-gram (see _keyword_retrieve).
#: The lane has no index to lean on — it scores rows in Python — so on a large
#: vault its cost is the whole vault, per query, per retrieval pass. The bound
#: takes the highest-utility rows first, which is the same ordering the LIKE
#: lane already prefers. Raise it to trade latency for fuzzy recall; set 0 for
#: the old unbounded behavior.
FUZZY_MAX_ROWS = int(os.environ.get("NOUGEN_FUZZY_MAX_ROWS", "4000")) or (1 << 62)

#: When the fuzzy lane is allowed to run at all.
#:   "empty"       - only when the exact lanes found NOTHING anywhere (default)
#:   "underfilled" - whenever the exact lanes returned fewer than `limit`
#: "underfilled" is what the lane did originally. On a small vault the two agree,
#: because a query with few shards to find usually finds none. On a large one they
#: diverge hard: most queries return *some* exact hits but nowhere near `limit`
#: (candidate_limit is 20), so "underfilled" fired on nearly every query and paid
#: a Python n-gram sweep to produce rows the exact/fuzzy tiering then dropped.
#: "empty" targets what the lane is actually for — a query whose spelling missed.
FUZZY_TRIGGER = os.environ.get("NOUGEN_FUZZY_TRIGGER", "empty").strip().lower()


#: Per-request opt-out of the fuzzy lane. Exact-title callers (the recursive cron canary) gain nothing
#: from a typo-tolerant scan, and on a miss it costs ~20s (4000 rows x every missed db, pure Python).
#: A ContextVar so it rides federation's copy_context() into the lane threads without signature changes.
NO_FUZZY: ContextVar[bool] = ContextVar("nougen_no_fuzzy", default=False)


#: Per-request fast local mode for live callers (NouGen Q): answer from the local exact keyword/FTS index
#: only. No schema-upgrade sweep, no query embedding, no vector lane, no RRF, no remote lanes. Measured
#: 2026-09-21: keyword-only 0.83s p50 / 0.88s max vs hybrid 2.0s p50 / 29.9s max (vector-cache lock stalls).
#: It is PARTIAL coverage by construction; the caller must say so (see X-NouGen-Lanes-Skipped in app.py).
FAST_LOCAL: ContextVar[bool] = ContextVar("nougen_fast_local", default=False)


def _fuzzy_should_run(results: list, limit: int) -> bool:
    """Whether the deferred fuzzy lane runs, per FUZZY_TRIGGER (and the per-request NO_FUZZY opt-out)."""
    if NO_FUZZY.get():
        return False
    if FUZZY_TRIGGER == "underfilled":
        return len(results) < limit
    return not results


#: Fallback multiplier applied to in-domain hits when the domain was resolved
#: implicitly from the process CWD (see retrieve). >1 keeps local context first
#: on ties without letting it mask cross-domain matches; 1.0 disables the bias.
DEFAULT_DOMAIN_BOOST = 1.2

#: Fallback bm25 magnitude that normalizes to 0.5 keyword strength. Chosen from
#: the measured live-corpus span (weak single-token OR hits ~6-12, near-exact
#: multi-term hits 20-90), so mid-strength matches land mid-scale instead of
#: everything saturating at ~1.0.
DEFAULT_BM25_HALF_SCORE = 20.0


def _bm25_half_score() -> float:
    """Resolve the bm25 half-strength scale: env first, logged fallback."""
    raw = os.environ.get("NOUGEN_BM25_HALF_SCORE")
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
            logger.warning("NOUGEN_BM25_HALF_SCORE=%r must be > 0; "
                           "falling back to %s", raw, DEFAULT_BM25_HALF_SCORE)
        except ValueError:
            logger.warning("NOUGEN_BM25_HALF_SCORE=%r is not a number; "
                           "falling back to %s", raw, DEFAULT_BM25_HALF_SCORE)
    else:
        logger.debug("NOUGEN_BM25_HALF_SCORE unset; using fallback %s",
                     DEFAULT_BM25_HALF_SCORE)
    return DEFAULT_BM25_HALF_SCORE


#: FTS5 tokenizer for the shards_fts table (P1). ``trigram`` is the live
#: default (fuzzy/substring recall); ``unicode61`` is the plain tokenizer
#: used by the trigram-vs-plain comparison in tools/fts_bench.py. This is a
#: VAULT-CREATION-TIME choice: an existing FTS table keeps its original
#: tokenizer (init_db logs a warning on mismatch) -- flipping the env on a
#: live vault does not rebuild the index.
DEFAULT_FTS_TOKENIZER = "trigram"
FTS_TOKENIZERS = ("trigram", "unicode61")


def _fts_tokenizer() -> str:
    """Resolve the FTS5 tokenizer: env first, logged fallback.

    Env: NOUGEN_FTS_TOKENIZER (``trigram`` | ``unicode61``).
    """
    raw = os.environ.get("NOUGEN_FTS_TOKENIZER", "").strip().lower()
    if not raw:
        return DEFAULT_FTS_TOKENIZER
    if raw in FTS_TOKENIZERS:
        return raw
    logger.warning("NOUGEN_FTS_TOKENIZER=%r is not one of %s; falling back to %s",
                   raw, FTS_TOKENIZERS, DEFAULT_FTS_TOKENIZER)
    return DEFAULT_FTS_TOKENIZER


#: BM25 column weights for the FTS MATCH queries in _keyword_retrieve (P1).
#: Defaults (5.0 title / 1.0 body) are the live behaviour measured by the
#: audit; the env knobs exist so weight experiments run without code edits
#: and are judged by measured delta only (tools/fts_bench.py).
DEFAULT_FTS_BM25_TITLE_WEIGHT = 5.0
DEFAULT_FTS_BM25_BODY_WEIGHT = 1.0


def _fts_bm25_weights() -> tuple:
    """Resolve the FTS BM25 (title, body) weights: env first, logged fallback.

    Env: NOUGEN_FTS_BM25_TITLE_WEIGHT, NOUGEN_FTS_BM25_BODY_WEIGHT.
    Each must be a finite number >= 0; anything else falls back to default.
    """
    weights = []
    for env, default in (
        ("NOUGEN_FTS_BM25_TITLE_WEIGHT", DEFAULT_FTS_BM25_TITLE_WEIGHT),
        ("NOUGEN_FTS_BM25_BODY_WEIGHT", DEFAULT_FTS_BM25_BODY_WEIGHT),
    ):
        raw = os.environ.get(env, "")
        if raw.strip():
            try:
                val = float(raw)
                if math.isfinite(val) and val >= 0:
                    weights.append(val)
                    continue
                logger.warning("%s=%r must be a finite number >= 0; "
                               "falling back to %s", env, raw, default)
            except ValueError:
                logger.warning("%s=%r is not a number; falling back to %s",
                               env, raw, default)
        weights.append(default)
    return (weights[0], weights[1])


def _domain_affinity_boost() -> float:
    """Resolve the implicit-domain affinity boost: env first, logged fallback."""
    raw = os.environ.get("NOUGEN_DOMAIN_BOOST")
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return value
            logger.warning("NOUGEN_DOMAIN_BOOST=%r must be > 0; "
                           "falling back to %s", raw, DEFAULT_DOMAIN_BOOST)
        except ValueError:
            logger.warning("NOUGEN_DOMAIN_BOOST=%r is not a number; "
                           "falling back to %s", raw, DEFAULT_DOMAIN_BOOST)
    else:
        logger.debug("NOUGEN_DOMAIN_BOOST unset; using fallback %s",
                     DEFAULT_DOMAIN_BOOST)
    return DEFAULT_DOMAIN_BOOST

def _temporal_decay(ts_str: Optional[str], now: datetime) -> float:
    """Half-life decay (30 days) of a shard timestamp against a fixed reference
    clock, floored at 0.1.

    `now` MUST be captured once per ranking pass and shared by every item in
    that pass. Calling datetime.now() per item made ranking sensitive to I/O
    stalls mid-scan: a slow history write between scoring two items aged the
    later one by the stall duration, nondeterministically flipping the order
    of shards captured milliseconds apart (flaky on fast CI runners).
    """
    if not ts_str:
        return 1.0
    try:
        dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_days = (now - dt).total_seconds() / 86400.0
        return max(0.1, 0.5 ** (age_days / 30.0))
    except Exception:
        return 1.0


def _read_utility(raw, shard_id=None, db_index=None) -> float:
    """Usefulness as ranking may use it: real marks only, unless that part is off."""
    from . import history, living_rank  # pylint: disable=import-outside-toplevel
    if not living_rank.on("utility"):
        return raw
    return living_rank.usefulness(raw, history.mark_scores().get((db_index, shard_id)))


def elevated_final_score(
    bm25_raw: float,
    utility_base: float,
    density: float,
    age_days: float,
    half_life_days: float = 90.0,
    is_canon_lock: bool = False,
    utility_floor: float = 0.25,
) -> float:
    """Flagged alternative to the blend in _process_fts_result (NOUGEN_ELEVATED_SCORE=1).

    Lexical gain is monotone in match strength and bounded in [0, 1): FTS5 bm25 is
    more negative for stronger matches, so the gain is 1 - exp(-|bm25|/10). The
    spec's exp(-|bm25|/10) inverts that, the bug the existing scorer documents.
    Utility decays on a 90-day half-life, with a floor so old canon never vanishes;
    a canon lock is age-invariant.
    """
    lexical_gain = 1.0 - math.exp(-abs(float(bm25_raw)) / 10.0)
    decay = 1.0 if is_canon_lock else math.pow(0.5, max(0.0, age_days) / half_life_days)
    effective_utility = max(utility_floor, utility_base * decay)
    tripartite = (0.50 * effective_utility) + (0.30 * max(0.0, min(1.0, density))) + (0.20 * lexical_gain)
    return lexical_gain * tripartite


def _elevated_scoring_enabled() -> bool:
    return os.environ.get("NOUGEN_ELEVATED_SCORE", "0").strip().lower() in ("1", "true", "yes", "on")


def _process_fts_result(row, db_index, query_embedding, now: datetime):
    """Helper to score a single FTS result via the weighted relevance blend."""
    item = hydrate(dict(row))
    item["_db_index"] = db_index
    # 1. Likelihood Part A: BM25 (The Adjacency Score)
    bm25_raw = float(item.get("bm25_score", 0.0) or 0.0)
    strength = max(0.0, -bm25_raw)
    norm_bm25 = strength / (strength + _bm25_half_score())

    # 2. Likelihood Part B: Semantic (The Latent Score)
    sem_score = 0.0
    if query_embedding is not None and item["embedding"]:
        try:
            if item["embedding"].startswith(b'['):
                raise ValueError("Legacy JSON embedding detected")
            emb_array = np.frombuffer(item["embedding"], dtype=np.float32)
            sem_score = float(np.dot(query_embedding, emb_array))
        except Exception:
            try:
                emb_array = np.array(json.loads(item["embedding"].decode()), dtype=np.float32)
                sem_score = float(np.dot(query_embedding, emb_array))
            except Exception:
                sem_score = 0.0

    # Synthesize Coherent Likelihood (Module 9).
    if query_embedding is None:
        likelihood = norm_bm25
    else:
        likelihood = (norm_bm25 * WEIGHT_BM25) + (sem_score * WEIGHT_SEMANTIC)

    # 3. Density & Temporal decay
    density = float(item.get("density_score") if item.get("density_score") is not None else 1.0)
    age_days = 0.0
    ts_str = item.get("timestamp")
    if ts_str:
        try:
            dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age_days = max(0.0, (now - dt).total_seconds() / 86400.0)
        except Exception:
            age_days = 0.0

    is_canon = bool(item.get("is_canon_lock") or (item.get("tags") and "canon" in str(item.get("tags")).lower()))
    utility_base = float(item.get("utility_score") if item.get("utility_score") is not None else 1.0)

    # Compute elevated score component and decayed utility
    utility_base = _read_utility(utility_base, item.get("id"), db_index)
    decayed_utility = utility_base * _temporal_decay(item.get("timestamp"), now)

    elevated_score = elevated_final_score(
        bm25_raw=bm25_raw,
        utility_base=utility_base,
        density=density,
        age_days=age_days,
        half_life_days=90.0,
        is_canon_lock=is_canon,
    )
    item["elevated_score"] = elevated_score

    # 4. Final relevance: weighted blend of likelihood and decayed utility
    item["final_score"] = (likelihood * WEIGHT_LIKELIHOOD) + (decayed_utility * WEIGHT_PRIOR)
    if _elevated_scoring_enabled():
        age_days = 0.0
        try:
            dt = datetime.fromisoformat(str(item.get("timestamp")).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age_days = max(0.0, (now - dt).total_seconds() / 86400.0)
        except Exception:
            age_days = 0.0
        item["final_score"] = elevated_final_score(
            item["bm25_score"], float(item.get("utility_score") or 0.0),
            float(item.get("density_score") if item.get("density_score") is not None else 1.0),
            age_days, is_canon_lock=str(item.get("event_type") or "").upper() == "CANON")
    return item


def _build_fts_match_query(query: str, joiner: str = " ") -> Optional[str]:
    """
    Build a safe FTS5 MATCH expression from arbitrary user input.

    Every word is treated as a literal phrase: each token is double-quoted (any
    embedded quote doubled, per FTS5 escaping), so query text can never be parsed
    as FTS5 operators (AND/OR/NOT/NEAR/*, bare quotes, parentheses). Without this,
    inputs like `c++`, `foo"bar`, or a lone `AND` raise OperationalError and the
    search silently degrades to a LIKE substring scan. Tokens shorter than 3 chars
    are dropped because the trigram tokenizer cannot index them. Returns None when
    nothing matchable remains (caller then uses the LIKE fallback).

    `joiner` sits BETWEEN the quoted tokens: the default " " keeps FTS5's
    implicit-AND semantics; pass " OR " for the ranked-OR retry (tokens stay
    quoted either way, so user text still cannot inject operators).
    """
    tokens = [t for t in query.split() if len(t) >= 3]
    if not tokens:
        return None

    # Strip common agent boilerplate and stop-words to prevent BM25 inflation
    boilerplate = {
        "write", "python", "script", "code", "file", "fix", "error", "run", "test",
        "implement", "create", "add", "modify", "update", "delete", "change", "verify",
        "using", "with", "from", "that", "this", "here", "there", "what", "where", "how",
        "and", "the", "for", "you", "are", "not", "out", "but"
    }
    filtered_tokens = [t for t in tokens if t.lower() not in boilerplate]
    if filtered_tokens:
        tokens = filtered_tokens

    # Cap the term count. Recall hooks send whole chat prompts; on a 12 GB grid
    # the ranked-OR retry over ~20 common words took 6s per call against 0.4s
    # for four words (WhoArt, 2026-11-12), and hook traffic stacked those scans
    # until every /search missed its 20s deadline. Keep distinct terms, longest
    # first (length is a cheap proxy for rarity), in their original order.
    try:
        max_terms = max(1, int(os.environ.get("NOUGEN_FTS_MAX_TERMS", "8")))
    except ValueError:
        max_terms = 8
    seen: set = set()
    distinct = []
    for t in tokens:
        if t.lower() not in seen:
            seen.add(t.lower())
            distinct.append(t)
    if len(distinct) > max_terms:
        keep = set(sorted(range(len(distinct)), key=lambda k: (-len(distinct[k]), k))[:max_terms])
        distinct = [t for k, t in enumerate(distinct) if k in keep]
    tokens = distinct

    return joiner.join('"' + t.replace('"', '""') + '"' for t in tokens)


def bulk_ingest_event_types() -> List[str]:
    """Event types treated as bulk research corpus rather than agent memory.

    The vault holds two populations that were never separated: agent memory
    (doctrine, corrections, decisions, milestones) and a bulk research ingest
    (arXiv papers and similar). Measured 2026-08-14, the ingest population was
    ~92% of all rows, so an undifferentiated semantic search almost always
    returned a paper -- correctly, by similarity, and uselessly. A query about
    which port the model server listens on matched papers about audio models
    "listening".

    `domain_key` cannot separate them: it records the working directory capture
    ran in, so papers ingested from a repo carry the same domain as that repo's
    doctrine. `event_type` does separate them, and is compared case-insensitively
    because the column was never normalized ('milestone' and 'MILESTONE' both
    occur).
    """
    raw = os.environ.get("NOUGEN_RECALL_EXCLUDE_EVENT_TYPES", "IMPORT,INGEST")
    return [t.strip().upper() for t in raw.split(",") if t.strip()]


def _ingest_filter_sql(alias: str = "s", include_research: bool = False):
    """-> (sql_fragment, params). Fragment ends with ' AND ' or is empty."""
    if include_research:
        return "", ()
    excluded = bulk_ingest_event_types()
    if not excluded:
        return "", ()
    marks = ",".join("?" for _ in excluded)
    return f"UPPER({alias}.event_type) NOT IN ({marks}) AND ", tuple(excluded)


def _retrieve_db_workers() -> int:
    """Concurrent grid-DB scans per retrieval lane. Env-first (Rule 0.2)."""
    raw = os.environ.get("NOUGEN_RETRIEVE_DB_WORKERS", "")
    try:
        n = int(raw) if raw.strip() else 0
    except ValueError:
        logger.warning("NOUGEN_RETRIEVE_DB_WORKERS=%r is not an int; using auto", raw)
        n = 0
    if n <= 0:
        n = min(MAX_DB_COUNT, os.cpu_count() or 4)
    return max(1, n)


def elevated_lane_timeout(
    alpha: float,
    beta_param: float,
    max_deadline: float = 20.0,
    min_deadline: float = 1.5
) -> float:
    """Thompson-sampling adaptive timeout proportional to lane reliability."""
    expected_reliability = alpha / (alpha + beta_param)
    sampled_trust = random.betavariate(alpha, beta_param)
    blended = 0.7 * expected_reliability + 0.3 * sampled_trust
    return max(min_deadline, min(max_deadline, max_deadline * blended))


# Logged fallbacks only: env NOUGEN_RECALL_DEADLINE_S / NOUGEN_SCAN_DEADLINE_MARGIN_S win.
_RECALL_DEADLINE_FALLBACK_S = 20.0
_SCAN_DEADLINE_MARGIN_FALLBACK_S = 2.0
_SCAN_MIN_DEADLINE_FALLBACK_S = 1.5


def recall_deadline_s() -> float:
    """Wall-clock budget for one recall: env NOUGEN_RECALL_DEADLINE_S, logged fallback.

    One resolver for the federation lane deadline and the grid scan ceiling,
    so the two budgets cannot drift apart.
    """
    raw = os.environ.get("NOUGEN_RECALL_DEADLINE_S", "").strip()
    if raw:
        try:
            value = float(raw)
            if value > 0:
                return value
        except ValueError:
            pass
        logger.warning("NOUGEN_RECALL_DEADLINE_S=%r invalid; falling back to %.1f",
                       raw, _RECALL_DEADLINE_FALLBACK_S)
    else:
        logger.debug("NOUGEN_RECALL_DEADLINE_S unset; fallback %.1fs",
                     _RECALL_DEADLINE_FALLBACK_S)
    return _RECALL_DEADLINE_FALLBACK_S


def scan_deadline_ceiling_s() -> float:
    """Upper bound for the shared grid scan deadline, always below the recall deadline.

    The scan deadline and the recall (lane) deadline used to be the same
    number. A scan that ran to its limit then lost the race with the lane
    collector, and the whole lane was skipped instead of one slow DB being
    dropped. The ceiling is the recall deadline minus a margin (env
    NOUGEN_SCAN_DEADLINE_MARGIN_S, logged fallback). The margin is clamped to
    half the recall deadline so a short recall budget still leaves the scans
    a positive window.
    """
    recall = recall_deadline_s()
    margin = _SCAN_DEADLINE_MARGIN_FALLBACK_S
    raw = os.environ.get("NOUGEN_SCAN_DEADLINE_MARGIN_S", "").strip()
    if raw:
        try:
            value = float(raw)
            if value > 0:
                margin = value
            else:
                logger.warning("NOUGEN_SCAN_DEADLINE_MARGIN_S=%r must be > 0; using fallback %.1f",
                               raw, _SCAN_DEADLINE_MARGIN_FALLBACK_S)
        except ValueError:
            logger.warning("NOUGEN_SCAN_DEADLINE_MARGIN_S=%r is not a number; using fallback %.1f",
                           raw, _SCAN_DEADLINE_MARGIN_FALLBACK_S)
    else:
        logger.debug("NOUGEN_SCAN_DEADLINE_MARGIN_S unset; fallback %.1fs",
                     _SCAN_DEADLINE_MARGIN_FALLBACK_S)
    return recall - min(margin, recall / 2.0)


def _scan_deadline_s() -> float:
    """Shared scan deadline for one fan-out: adaptive, capped by the ceiling."""
    ceiling = scan_deadline_ceiling_s()
    return elevated_lane_timeout(
        alpha=10.0, beta_param=1.0, max_deadline=ceiling,
        min_deadline=min(_SCAN_MIN_DEADLINE_FALLBACK_S, ceiling))


_SCAN_POOL = None
_SCAN_POOL_LOCK = _threading.Lock()
# Deadline-miss tracking for warm-up. The holder is a LIST placed in a
# ContextVar by begin_scan_miss_tracking(); lanes that run under
# copy_context().run() inherit the same list object, so a miss recorded inside
# the vector lane's context still reaches the caller that started tracking
# (Codex P2 on PR #880: a plain int ContextVar set inside the lane never
# propagated back, and the caller read the title lane's count or -1).
_SCAN_MISSES: ContextVar[Optional[list]] = ContextVar("ngs_scan_misses", default=None)


def begin_scan_miss_tracking() -> list:
    """Start collecting per-lane grid-DB miss counts for retrieves in this context."""
    holder: list = []
    _SCAN_MISSES.set(holder)
    return holder


def _record_scan_misses(count: int) -> None:
    holder = _SCAN_MISSES.get()
    if holder is not None:
        holder.append(count)


def last_scan_miss_count() -> int:
    """Worst per-lane miss count since begin_scan_miss_tracking(); -1 if no scan ran."""
    holder = _SCAN_MISSES.get()
    if not holder:
        return -1
    return max(holder)
# Logged fallback only: env NOUGEN_SCAN_POOL_WORKERS / NOUGEN_SCAN_POOL_RECALLS win.
_SCAN_POOL_RECALLS_FALLBACK = 3


def _scan_pool_capacity(workers: int) -> int:
    """Bound on outstanding grid scans for the whole process.

    env NOUGEN_SCAN_POOL_WORKERS wins; the fallback allows a few concurrent
    recalls' worth of scans (workers * NOUGEN_SCAN_POOL_RECALLS, default 3) so
    normal overlap never queues, while a slow or locked DB can only pin that
    many threads no matter how many recalls pile up behind it.
    """
    raw = os.environ.get("NOUGEN_SCAN_POOL_WORKERS", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            logger.warning("NOUGEN_SCAN_POOL_WORKERS=%r is not an int; using fallback", raw)
    raw_recalls = os.environ.get("NOUGEN_SCAN_POOL_RECALLS", "").strip()
    recalls = _SCAN_POOL_RECALLS_FALLBACK
    if raw_recalls:
        try:
            recalls = max(1, int(raw_recalls))
        except ValueError:
            logger.warning("NOUGEN_SCAN_POOL_RECALLS=%r is not an int; using fallback %d",
                           raw_recalls, _SCAN_POOL_RECALLS_FALLBACK)
    else:
        logger.debug("NOUGEN_SCAN_POOL_RECALLS unset; fallback %d concurrent recalls",
                     _SCAN_POOL_RECALLS_FALLBACK)
    return max(workers, workers * recalls)


#: Second bounded pool, for the exact lanes (keyword + title) only. They used to
#: share _SCAN_POOL with the vector lane. A vector scan can sit on the vector
#: cache lock for seconds per DB while a cold index loads, and a scan that
#: misses its deadline keeps its slot until it finishes - so a few timed-out
#: vector recalls filled every slot and the sub-second keyword scans queued
#: behind them, then waited out their own full deadline. Measured on whoart
#: 2026-11-09: POST /search fast=true (keyword only, vector lane not even run)
#: took 17.7s inside the node while the identical call in a fresh process took
#: 0.18s. The fast path existed and could not be fast. Each pool is bounded on
#: its own, so the thread ceiling is 2x the cap, still fixed.
_EXACT_SCAN_POOL = None
EXACT_SCAN_LANE = "exact"
VECTOR_SCAN_LANE = "vector"


def _scan_pool(workers: int, lane: str = VECTOR_SCAN_LANE):
    """Lazily build the bounded ThreadPoolExecutor for ``lane``.

    One process-wide pool per lane class, shared by every recall: ``vector``
    (may block on the cache lock) and ``exact`` (keyword/title SQL).
    """
    global _SCAN_POOL, _EXACT_SCAN_POOL  # pylint: disable=global-statement
    import concurrent.futures  # pylint: disable=import-outside-toplevel
    with _SCAN_POOL_LOCK:
        if lane == EXACT_SCAN_LANE:
            if _EXACT_SCAN_POOL is None:
                cap = _scan_pool_capacity(workers)
                _EXACT_SCAN_POOL = concurrent.futures.ThreadPoolExecutor(
                    max_workers=cap, thread_name_prefix="ngs-grid-scan-exact")
                logger.info("exact grid scan pool created: %d worker(s)", cap)
            return _EXACT_SCAN_POOL
        if _SCAN_POOL is None:
            cap = _scan_pool_capacity(workers)
            _SCAN_POOL = concurrent.futures.ThreadPoolExecutor(
                max_workers=cap, thread_name_prefix="ngs-grid-scan")
            logger.info("grid scan pool created: %d worker(s)", cap)
        return _SCAN_POOL


def _run_db_scans(scan_fn, lane: str = VECTOR_SCAN_LANE):
    """Run scan_fn(i) for every grid DB concurrently; yield (i, result) in DB order.

    The per-DB scan loops in both retrieval lanes were serial — on a 9-DB,
    six-figure-shard grid that alone was ~14s per pass (measured 2026-08-30).
    Each scan owns its connection, so threads never share sqlite handles, and
    yielding in DB order keeps downstream merge/sort output bit-identical to
    the serial loop.
    """
    import concurrent.futures  # pylint: disable=import-outside-toplevel
    workers = _retrieve_db_workers()
    if workers == 1:
        for i in range(1, MAX_DB_COUNT + 1):
            yield i, scan_fn(i)
        return
    # One process-wide, bounded pool instead of a fresh executor per recall
    # (Codex P1 on PR #878): a per-request executor shut down with wait=False
    # left every straggler thread alive, so repeated recalls during a slow or
    # locked scan accumulated threads without cap. Dropped scans still finish
    # in the background and are discarded, but outstanding scans are bounded by
    # the pool size and later recalls queue instead of spawning more threads.
    executor = _scan_pool(workers, lane)
    futures = {i: executor.submit(copy_context().run, scan_fn, i)
               for i in range(1, MAX_DB_COUNT + 1)}
    deadline = time.monotonic() + _scan_deadline_s()
    # Collect in COMPLETION order against one shared deadline, then yield in
    # DB order. Waiting on futures[1] first let a single slow DB spend the
    # whole budget, after which DBs 2..9 were declared timed out with 0.10s
    # "remaining" even though their scans had long finished (blade
    # 2026-10-26: 8 of 9 grid DBs dropped on a cold cache, recall returned
    # only side-lane doc mirrors).
    done: dict = {}
    by_future = {f: i for i, f in futures.items()}
    try:
        for fut in concurrent.futures.as_completed(
                futures.values(), timeout=max(0.1, deadline - time.monotonic())):
            done[by_future[fut]] = fut.result()
    except concurrent.futures.TimeoutError:
        pass
    finally:
        # Queued-but-not-started scans are cancelled so they never occupy a
        # pool slot; running stragglers finish and are dropped.
        for fut in futures.values():
            if not fut.done():
                fut.cancel()
    _record_scan_misses(sum(1 for i in range(1, MAX_DB_COUNT + 1) if i not in done))
    for i in range(1, MAX_DB_COUNT + 1):
        if i in done:
            yield i, done[i]
        else:
            logger.warning("grid DB %d missed the shared scan deadline", i)
            # Fallback must match expected scan_fn return signature
            yield i, ([], True)


_FTS_ROW_COLUMNS = ("s.id, s.timestamp, s.title, s.content, s.event_type, s.utility_score, "
                    "s.embedding, s.tags, s.domain_key, s.density_score")
# Logged fallback only: env NOUGEN_FTS_RANK_OVERFETCH wins.
_FTS_RANK_OVERFETCH_FALLBACK = 200
# Ids per IN (...) batch, under SQLite's historic 999 bound-variable limit
# with room for the domain and ingest filter parameters.
_FTS_ID_BATCH = 500


def _fts_rank_overfetch() -> int:
    """Overfetch multiplier for the rank-first FTS fetch. 0 disables rank-first.

    The ranked fetch asks shards_fts for ``limit * multiplier`` ids so the
    domain and ingest filters, applied afterwards, still leave ``limit`` rows.
    """
    raw = os.environ.get("NOUGEN_FTS_RANK_OVERFETCH", "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            logger.warning("NOUGEN_FTS_RANK_OVERFETCH=%r is not an int; using fallback %d",
                           raw, _FTS_RANK_OVERFETCH_FALLBACK)
    else:
        logger.debug("NOUGEN_FTS_RANK_OVERFETCH unset; fallback multiplier %d",
                     _FTS_RANK_OVERFETCH_FALLBACK)
    return _FTS_RANK_OVERFETCH_FALLBACK


def _fts_filters(domain_key, include_research: bool) -> tuple:
    """-> (sql_fragment, params) for the domain and ingest filters on alias ``s``."""
    # domain_key None/"*" => search ALL domains (whole brain), not one bucket.
    dom_clause = "" if domain_key in (None, "*") else "s.domain_key = ? AND "
    dom_params = () if domain_key in (None, "*") else (domain_key,)
    ing_clause, ing_params = _ingest_filter_sql("s", include_research)
    return dom_clause + ing_clause, (*dom_params, *ing_params)


def _fts_joined_fetch(conn, match_expr: str, limit: int, domain_key,
                      include_research: bool, weights: tuple) -> list:
    """Reference form: join shards to shards_fts, filter, then rank.

    Every matching row is joined and filtered before the sort, so a broad
    any-term match pays for the whole match set. Kept as the fallback for
    _fts_rank_first_fetch and as the oracle its results are tested against.
    """
    title_w, body_w = weights
    where, params = _fts_filters(domain_key, include_research)
    return conn.execute(f"""
        SELECT {_FTS_ROW_COLUMNS},
               bm25(shards_fts, {title_w:.6g}, {body_w:.6g}) as bm25_score  -- a title hit outweighs a body hit
        FROM shards s JOIN shards_fts ON s.id = shards_fts.rowid
        WHERE {where}shards_fts MATCH ?
        ORDER BY bm25_score ASC, s.id ASC LIMIT ?
    """, (*params, match_expr, limit)).fetchall()


def _fts_rank_first_fetch(conn, match_expr: str, limit: int, domain_key,
                          include_research: bool, weights: tuple) -> list:
    """_fts_rank_first_steps inside one read transaction.

    The joined form is a single statement and so reads one snapshot. The
    rank-first form is three statements; without a transaction a concurrent
    write between them could change a row after it was ranked or filtered.
    """
    own_txn = not conn.in_transaction
    if own_txn:
        conn.execute("BEGIN")
    try:
        return _fts_rank_first_steps(conn, match_expr, limit, domain_key,
                                     include_research, weights)
    finally:
        if own_txn and conn.in_transaction:
            conn.rollback()


def _fts_rank_first_steps(conn, match_expr: str, limit: int, domain_key,
                          include_research: bool, weights: tuple) -> list:
    """Rank inside shards_fts first, then fetch only the top rows from shards.

    Same rows in the same order as _fts_joined_fetch. The ranked fetch reads
    ``rowid, bm25`` from the FTS index alone with an overfetch cap; the domain
    and ingest filters then run over that short id list instead of the whole
    match set. Filtering a prefix of the global ranking yields a prefix of the
    filtered ranking, so the result is exact whenever the filtered prefix
    holds ``limit`` rows or the ranked fetch saw every match. If neither is
    true (underfilled AND capped) it falls back to the joined statement, so
    results never get thinner.
    """
    overfetch = _fts_rank_overfetch()
    if overfetch <= 0 or limit <= 0:
        return _fts_joined_fetch(conn, match_expr, limit, domain_key, include_research, weights)
    title_w, body_w = weights
    cap = limit * overfetch
    ranked = conn.execute(f"""
        SELECT rowid, bm25(shards_fts, {title_w:.6g}, {body_w:.6g}) as bm25_score
        FROM shards_fts WHERE shards_fts MATCH ?
        ORDER BY bm25_score ASC, rowid ASC LIMIT ?
    """, (match_expr, cap)).fetchall()
    if not ranked:
        return []
    where, params = _fts_filters(domain_key, include_research)
    # Filter pass reads ids only, so the wide columns (content, embedding) are
    # fetched for the surviving ``limit`` rows and never for the overfetch.
    kept: list = []
    for start in range(0, len(ranked), _FTS_ID_BATCH):
        batch = ranked[start:start + _FTS_ID_BATCH]
        marks = ",".join("?" for _ in batch)
        passing = {r[0] for r in conn.execute(
            f"SELECT s.id FROM shards s WHERE {where}s.id IN ({marks})",
            (*params, *(r[0] for r in batch))).fetchall()}
        kept.extend(r for r in batch if r[0] in passing)
        if len(kept) >= limit:
            break
    kept = kept[:limit]
    out: list = []
    if kept:
        marks = ",".join("?" for _ in kept)
        by_id = {r["id"]: r for r in conn.execute(
            f"SELECT {_FTS_ROW_COLUMNS} FROM shards s WHERE s.id IN ({marks})",
            tuple(r[0] for r in kept)).fetchall()}
        for rowid, score in kept:
            row = by_id.get(rowid)
            if row is not None:
                item = dict(row)
                item["bm25_score"] = score
                out.append(item)
    if len(out) >= limit:
        return out
    if len(ranked) >= cap:
        # Underfilled and the ranked fetch was truncated: matches past the
        # cap may still pass the filters. Only the joined form can tell.
        logger.debug("fts rank-first underfilled (%d/%d) at cap %d; joined fallback",
                     len(out), limit, cap)
        return _fts_joined_fetch(conn, match_expr, limit, domain_key, include_research, weights)
    return out


def _keyword_retrieve(query: str, limit: int = 20, query_embedding: Optional[List[float]] = None,
                      domain_key: str = "global", include_research: bool = False) -> list:
    """Scans for keyword matches using FTS5 (with LIKE fallback)."""
    from . import history, ngram  # pylint: disable=import-outside-toplevel

    # One reference clock for the whole scan (see _temporal_decay).
    query_now = datetime.now(timezone.utc)
    # BM25 column weights (P1 env knobs, defaults 5.0 title / 1.0 body).
    # Resolved once per call; the values are validated floats, so formatting
    # them into the MATCH SQL is safe (bm25() takes literals, not params).
    _fts_title_w, _fts_body_w = _fts_bm25_weights()
    results = []
    missed_dbs = []  # DBs where both exact lanes missed; fed to the fuzzy pass below

    def _scan_db(i: int) -> tuple:
        """Scan one grid DB (thread-owned connection). Returns (rows, missed)."""
        from . import history  # pylint: disable=import-outside-toplevel
        # The existence probe belongs INSIDE the guard too. Path.exists() returns
        # False only for ENOENT/ENOTDIR; on EACCES/EPERM it RAISES. An
        # ACL-locked DB file would therefore escape the handler below and kill
        # the whole fan-out - the same failure the handler exists to stop,
        # through a different door, two lines earlier.
        #
        # (PowerShell's Test-Path has the opposite bug: it RETURNS $false on
        #  UnauthorizedAccessException, so "not allowed to look" reads as "not
        #  there". Python raising here is the better default - it just has to be
        #  caught rather than left outside the try.)
        db_rows: list = []
        accessed: list = []
        missed = False
        conn = None
        try:
            if not get_db_path(i).exists():
                return db_rows, missed
            conn = get_readonly_connection(i)
            fts_worked = False
            fts_ran_clean = False
            db_hits = 0
            fts_query = _build_fts_match_query(query)
            if fts_query is not None:
                # Attempt implicit-AND first, then a ranked-OR retry: FTS5's
                # implicit AND starves conversational multi-term queries (one
                # off-corpus token -> 0 rows), and the LIKE fallback below is
                # stricter still (substring of the WHOLE query). The OR retry
                # reuses the exact same safe-quoted tokens, and bm25 ranks
                # best-covering rows first, so AND-quality hits keep their spot.
                # Single-token queries produce an identical expression, so the
                # retry is skipped.
                attempts = [fts_query]
                or_query = _build_fts_match_query(query, joiner=" OR ")
                if or_query is not None and or_query != fts_query:
                    attempts.append(or_query)
                # The try guards ONLY the SQL: sqlite3.OperationalError here
                # means "FTS unavailable, use the LIKE fallback". Row processing
                # happens outside it so an unrelated error can't leave partially
                # appended FTS rows in `results` and then double-append the same
                # shards via the fallback (which scrambled retrieval ordering).
                res = None
                via_or_retry = False
                for match_expr in attempts:
                    try:
                        res = _fts_rank_first_fetch(
                            conn, match_expr, limit, domain_key, include_research,
                            (_fts_title_w, _fts_body_w))
                        fts_ran_clean = True
                    except sqlite3.OperationalError:
                        res = None
                    if res:
                        via_or_retry = match_expr is not fts_query
                        break
                # Ingest rescue: bulk-ingest rows (event types in
                # bulk_ingest_event_types, e.g. NouGenTube transcripts) are held out
                # of default recall so papers do not drown agent memory. But when
                # the filtered pass leaves slots unfilled, an exact all-terms match
                # in the ingest population beats an empty slot -- a rare ID such as
                # a video id otherwise returns semantic neighbours and never the
                # one shard that contains it. Filtered hits keep their place; this
                # only appends. NOUGEN_INGEST_RESCUE=0 disables it.
                extra_rows: list = []
                if (fts_ran_clean and fts_query is not None
                        and os.environ.get("NOUGEN_INGEST_RESCUE", "1") != "0"
                        and (len(res or []) < limit or _id_like_token(query))):
                    try:
                        r_dom = "" if domain_key in (None, "*") else "s.domain_key = ? AND "
                        r_dom_params = () if domain_key in (None, "*") else (domain_key,)
                        if not _ingest_filter_sql("s", include_research)[0]:
                            raise sqlite3.OperationalError("no ingest filter active")
                        have_ids = [r["id"] for r in (res or [])]
                        not_in = (f"s.id NOT IN ({','.join('?' for _ in have_ids)}) AND "
                                  if have_ids else "")
                        extra = conn.execute(f"""
                            SELECT s.id, s.timestamp, s.title, s.content, s.event_type, s.utility_score,
                                   s.embedding, s.tags, s.domain_key, s.density_score,
                                   bm25(shards_fts, {_fts_title_w:.6g}, {_fts_body_w:.6g}) as bm25_score
                            FROM shards s JOIN shards_fts ON s.id = shards_fts.rowid
                            WHERE {r_dom}{not_in}shards_fts MATCH ?
                            ORDER BY bm25_score ASC, s.id ASC LIMIT ?
                        """, (*r_dom_params, *have_ids, fts_query, max(1, limit - len(res or [])))).fetchall()
                        if extra:
                            extra_rows = list(extra)
                            res = list(res or []) + extra_rows
                    except sqlite3.OperationalError:
                        pass
                if res:
                    rescued_ids = {r["id"] for r in extra_rows}
                    for row in res:
                        accessed.append(row["id"])
                        item = _process_fts_result(row, i, query_embedding, query_now)
                        if via_or_retry:
                            item["_or_retry"] = True
                        if row["id"] in rescued_ids:
                            item["_ingest_rescue"] = True
                        db_rows.append(item)
                    fts_worked = True

            if not fts_worked:
                history.log_event(0, i, "SEARCH_FALLBACK", metadata={"query": query})
                
                like_query = f"%{query}%"
                dom_clause = "" if domain_key in (None, "*") else "domain_key = ? AND "
                dom_params = () if domain_key in (None, "*") else (domain_key,)
                cursor = None
                if fts_ran_clean and fts_query is not None and os.environ.get("NOUGEN_LIKE_ON_FTS_MISS", "0") != "1":
                    # The index is healthy and the ingest-filtered pass came up
                    # empty. This fallback exists to surface rows that pass skipped
                    # (e.g. ingested transcripts), and a full LIKE scan of every
                    # multi-GB shard DB measured ~6s on a hit and ~27s on a miss,
                    # which timed out the gateway's blade lane ("fanout blade:miss").
                    # Ask the trigram index for the same rows without the ingest
                    # filter instead; NOUGEN_LIKE_ON_FTS_MISS=1 restores the scan.
                    try:
                        cursor = conn.execute(f"""
                            SELECT s.id, s.timestamp, s.title, s.content, s.event_type, s.utility_score,
                                   s.embedding, s.tags, s.domain_key, s.density_score
                            FROM shards s JOIN shards_fts ON s.id = shards_fts.rowid
                            WHERE {dom_clause.replace("domain_key", "s.domain_key")}shards_fts MATCH ?
                            ORDER BY s.utility_score DESC, s.id ASC LIMIT ?
                        """, (*dom_params, fts_query, limit))
                    except sqlite3.OperationalError:
                        cursor = None
                if cursor is None:
                    cursor = conn.execute(f"""
                        SELECT id, timestamp, title, content, event_type, utility_score, embedding, tags, domain_key, density_score
                        FROM shards
                        WHERE {dom_clause}(title LIKE ? OR content LIKE ?)
                        ORDER BY utility_score DESC, id ASC LIMIT ?
                    """, (*dom_params, like_query, like_query, limit))
                for row in cursor:
                    item = hydrate(dict(row))
                    item["_db_index"] = i
                    accessed.append(item["id"])
                    sem_score = 0.0
                    if query_embedding is not None and item["embedding"]:
                        try:
                            if item["embedding"].startswith(b'['):
                                raise ValueError("Legacy JSON embedding")
                            emb_array = np.frombuffer(item["embedding"], dtype=np.float32)
                            sem_score = float(np.dot(query_embedding, emb_array))
                        except Exception:
                            try:
                                emb_array = np.array(json.loads(item["embedding"].decode()), dtype=np.float32)
                                sem_score = float(np.dot(query_embedding, emb_array))
                            except Exception:
                                sem_score = 0.0
                    likelihood = sem_score if query_embedding is not None else 0.5

                    decayed_utility = _read_utility(item["utility_score"], item["id"], i) * _temporal_decay(item.get("timestamp"), query_now)
                    item["final_score"] = (likelihood * 0.5) + (decayed_utility * 0.5)
                    db_rows.append(item)
                    db_hits += 1

            # Fuzzy lane is DEFERRED, not run here: note the miss and move on.
            # See the second pass below for why.
            if not fts_worked and db_hits == 0:
                missed = True
        except (sqlite3.DatabaseError, OSError) as exc:
            _note_retrieval_db_failure(i, exc)
            # ONE bad DB must not zero out the whole federated read. The try
            # around the FTS SQL below catches only sqlite3.OperationalError,
            # but a corrupt file raises sqlite3.DatabaseError ("database disk
            # image is malformed") -- its PARENT class, so that except never
            # matched. With no except on this loop, the error escaped the
            # for-loop entirely and every ranked read returned empty while the
            # other 8 DBs sat there healthy and unread.
            #
            # 2026-08-29: that is exactly what shipped. shards_coverage showed
            # databases_errored [{index:5, malformed}], and recall AND search
            # both returned 0 against a six-figure vault while shards_window --
            # which filters on timestamp and never touches this path -- happily
            # returned rows. Health said up the whole time.
            #
            # Degrade per DB: record it, skip it, keep scanning. A partial
            # answer from 8 DBs is worth infinitely more than a false empty,
            # and the log line names the index so the corrupt file is findable
            # instead of silently swallowed.
            logger.error("grid DB %s unreadable during scan, skipping it: %s: %s",
                         i, type(exc).__name__, exc)
            try:
                history.log_event(0, i, "DB_DEGRADED",
                                  metadata={"error": f"{type(exc).__name__}: {exc}"})
            except Exception:  # pylint: disable=broad-except
                pass
        # ONE batched history write per DB scan. The per-row log_event calls
        # this replaces each opened a connection, INSERTed, committed, and
        # closed - ~360 synchronous commits per recall, a measured multi-second
        # tax that also serializes parallel scans on the history DB lock.
        if accessed:
            history.log_events([(sid, i, "ACCESSED") for sid in accessed])
        return db_rows, missed

    for i, (db_rows, missed) in _run_db_scans(_scan_db, EXACT_SCAN_LANE):
        results.extend(db_rows)
        if missed:
            missed_dbs.append(i)

    # Fuzzy lane (docs/theory/n-gram-topologies.md §8.2): for DBs where BOTH
    # exact lanes missed, retry with fastText-style character trigram Dice
    # similarity. Substring matchers (LIKE, trigram FTS) can't bridge typos or
    # morphological variants ("automaton" vs "automation"); set similarity can.
    # Fuzzy likelihood is scaled by the Dice score (< exact's 0.5) so exact hits
    # always outrank it.
    #
    # This runs AFTER every DB has been scanned, and only when the exact lanes
    # came up short, because the final sort tiers every exact hit above every
    # fuzzy hit and then truncates to `limit`. Once `limit` exact hits exist,
    # each fuzzy hit is computed and then discarded by that truncation — the
    # output is bit-identical either way.
    #
    # It was previously inline, per DB, on the per-DB miss path. That reasoned
    # about a miss as if it were rare, but a query is only ever "exact" in the
    # DBs that happen to hold its shards: a term living in 1 of 9 DBs sent the
    # other 8 into an unbounded `SELECT ... FROM shards` (no LIMIT), hydrating
    # and n-gramming ~134k rows in Python. That was 40s of a 50s federated
    # /search — spent, then thrown away, on every query that matched anything.
    if _fuzzy_should_run(results, limit) and missed_dbs:
        q_grams = ngram.char_ngrams(query)
        if q_grams:
            dom_params = () if domain_key in (None, "*") else (domain_key,)
            ing_clause, ing_params = _ingest_filter_sql("shards", include_research)
            # Fragment ends in " AND ", so strip it when it is the only predicate.
            if dom_params and ing_clause:
                where = "WHERE domain_key = ? AND " + ing_clause[:-5]
            elif dom_params:
                where = "WHERE domain_key = ?"
            elif ing_clause:
                where = "WHERE " + ing_clause[:-5]
            else:
                where = ""
            dom_params = (*dom_params, *ing_params)
            for i in missed_dbs:
                # Same guard as the first pass above, and this pass needs it
                # MORE: missed_dbs is by definition the set the exact lanes came
                # up short on, so a degraded DB is likelier to be in here than
                # in a random sweep. It was missed on 2026-08-29 because the
                # first pass in this same function was fixed and this one was
                # not -- one function, two fan-outs, one patch.
                conn = None
                try:
                    conn = get_readonly_connection(i)
                    # Score against a cheap projection: the similarity probe only
                    # ever reads title + the first 256 chars of content, so there
                    # is no reason to pull full content and embedding blobs for
                    # every row. Survivors are re-fetched in full below.
                    cursor = conn.execute(f"""
                        SELECT id, substr(content, 1, 256) AS probe_content, title
                        FROM shards {where}
                        ORDER BY utility_score DESC, id ASC
                        LIMIT ?
                    """, (*dom_params, FUZZY_MAX_ROWS))
                    scored = []
                    scanned = 0
                    for row in cursor:
                        scanned += 1
                        probe = f"{row['title'] or ''} {row['probe_content'] or ''}"
                        sim = ngram.overlap_coefficient(q_grams, ngram.char_ngrams(probe))
                        if sim >= ngram.FUZZY_MIN_OVERLAP:
                            scored.append((sim, row["id"]))
                    # No silent caps: say so when the bound actually bit, so a
                    # thin fuzzy result is never mistaken for "nothing similar".
                    if scanned >= FUZZY_MAX_ROWS:
                        logger.info(
                            "fuzzy lane capped on db%d: scanned %d of its shards "
                            "(highest utility_score first); raise NOUGEN_FUZZY_MAX_ROWS to widen",
                            i, scanned)
                    if not scored:
                        continue
                    # Rank on (sim, id) exactly as the old code did before its
                    # own [:limit], so the same rows survive; only then pay for
                    # the full rows.
                    scored.sort(key=lambda t: (-t[0], t[1]))
                    keep = scored[:limit]
                    sim_by_id = {rid: sim for sim, rid in keep}
                    placeholders = ",".join("?" * len(keep))
                    full = conn.execute(f"""
                        SELECT id, timestamp, title, content, event_type, utility_score, embedding, tags, domain_key, density_score
                        FROM shards WHERE id IN ({placeholders})
                    """, tuple(rid for _, rid in keep)).fetchall()
                    fuzzy = []
                    for row in full:
                        item = hydrate(dict(row))
                        sim = sim_by_id[item["id"]]
                        item["_db_index"] = i
                        item["_fuzzy"] = True
                        decayed_utility = _read_utility(item["utility_score"], item["id"], i) * _temporal_decay(item.get("timestamp"), query_now)
                        item["final_score"] = (sim * 0.5) + (decayed_utility * 0.5) * sim
                        fuzzy.append(item)
                    # `IN (...)` does not preserve order; restore the ranking the
                    # old inline sort produced before appending.
                    fuzzy.sort(key=lambda x: (-x["final_score"], x["id"]))
                    for item in fuzzy:
                        history.log_event(item["id"], i, "ACCESSED")
                        results.append(item)
                except (sqlite3.DatabaseError, OSError) as exc:
                    _note_retrieval_db_failure(i, exc)
                    logger.error("grid DB %s unreadable during fuzzy pass, skipping it: %s: %s",
                                 i, type(exc).__name__, exc)
                    try:
                        history.log_event(0, i, "DB_DEGRADED",
                                          metadata={"error": f"{type(exc).__name__}: {exc}",
                                                    "pass": "fuzzy"})
                    except Exception:  # pylint: disable=broad-except
                        pass
                    continue

    # Tiered ordering: every full-coverage hit (FTS implicit-AND / LIKE)
    # outranks every OR-retry hit, which outranks every fuzzy hit, regardless
    # of raw score - the lanes' score scales are not comparable (trigram-FTS
    # bm25 magnitudes are tiny, so a weighted exact score can sit below a
    # strong fuzzy similarity, and an OR hit covering one token must never
    # displace an AND hit covering all of them). Score is exact, not rounded:
    # decay rescales every score by one shared factor, so exact order holds as
    # the clock advances, while a decimal grid slid between near-tied shards
    # and flipped them between calls. bm25 (more negative == stronger, absent
    # treated as weakest) breaks exact score ties by match strength, then
    # (_db_index, id) ASC pins true ties so identical queries never reorder.
    def _tier(x):
        if x.get("_fuzzy"):
            return 2
        if x.get("_or_retry"):
            return 1
        return 0
    results.sort(key=lambda x: (_tier(x),
                                -x.get("final_score", 0.0),
                                x.get("bm25_score") or 0.0,
                                x.get("_db_index", 0),
                                x.get("id", 0)))
    return results[:limit]


def _vector_cache_enabled() -> bool:
    return os.environ.get("NOUGEN_VECTOR_CACHE", "1").strip().lower() not in (
        "0", "false", "no", "off",
    )


#: Process-level embedding matrix cache, one entry per grid DB. Selecting the
#: embedding column from `shards` still reads every row's FULL record (content
#: included) from disk - a per-query vector scan was effectively a 10.7GB table
#: scan across the grid (measured 27s, 2026-08-30). The cache pays that read
#: once per process and answers subsequent queries with an in-RAM matmul.
#: ~800MB RSS for a 260k-shard grid at 768 dims. NOUGEN_VECTOR_CACHE=0 turns
#: the whole semantic lane OFF (there is no uncached fallback scan - see
#: _vector_retrieve), warned once per process.
_VECTOR_CACHE: dict = {}
_VECTOR_LANE_OFF_WARNED = False
_VECTOR_CACHE_LOCK = _threading.Lock()  # eager: lazy init of a lock is itself a race
#: One build lock PER DB, not one for the grid. A single grid-wide lock
#: serialized the nine warm-up builds (15.7s cold, measured) and, worse, made
#: every request that arrived during a build queue behind ALL nine. On
#: phoebus 2026-09-04 one six-way burst 32s after boot left 327 threads
#: parked on that lock, each holding its sqlite connections, draining at ~10
#: threads per 6 minutes while every recall missed its deadline. Per-DB locks
#: let the builds run in parallel and let a waiter wait for one matrix, not
#: the grid.
_VECTOR_DB_LOCKS: dict = {}
#: With NOUGEN_RECALL_MEMORY_GUARD on, one matrix build at a time across the grid, so nine
#: ~70 MB builds do not sit in memory together. It is taken AFTER the per-DB lock and with the
#: same wait budget, so a waiter still answers stale or keyword-only instead of queueing: the
#: per-DB lock comment above is why this is not a plain grid-wide lock.
_VECTOR_BUILD_GATE = _threading.Lock()
_VECTOR_BUILDS_STARTED = 0
_VECTOR_WAIT_WARNED: set = set()


def _vector_cache_lock(i: Optional[int] = None):
    """Build lock for DB ``i``; with no argument, the table guard (compat)."""
    if i is None:
        return _VECTOR_CACHE_LOCK
    with _VECTOR_CACHE_LOCK:
        lock = _VECTOR_DB_LOCKS.get(i)
        if lock is None:
            lock = _VECTOR_DB_LOCKS[i] = _threading.Lock()
        return lock


def _vector_cache_wait_s() -> float:
    """How long a recall may wait for another thread's matrix build."""
    raw = os.environ.get("NOUGEN_VECTOR_CACHE_WAIT_S", "")
    try:
        return float(raw) if raw.strip() else 5.0
    except ValueError:
        logger.warning("NOUGEN_VECTOR_CACHE_WAIT_S=%r is not a number; using 5.0", raw)
        return 5.0


def _db_write_signature(i: int) -> tuple:
    """Staleness key for DB i. Includes the -wal file: under WAL mode a write
    lands there first and the main file's mtime does not move until checkpoint."""
    sig = []
    base = str(get_db_path(i))
    for suffix in ("", "-wal"):
        try:
            st = os.stat(base + suffix)
            sig.append((int(st.st_mtime), st.st_size))
        except OSError:
            sig.append(None)
    return tuple(sig)


class _RowBlocks:
    """A (rows, dim) float32 matrix kept as a base block plus a small tail.

    The base is normally the saved matrix, memory-mapped. Appending a row with
    ``np.vstack`` copied the whole base into the heap (~70 MB per grid DB, for
    one new shard), which undid the mapping one DB at a time. Here an append
    only grows the tail; the next save writes both out and maps the result.

    Supports what the cache does with a matrix: ``.shape``, ``@ vector``,
    row selection by a list of indices, and conversion to an array.
    """

    __slots__ = ("blocks",)

    def __init__(self, blocks):
        self.blocks = tuple(b for b in blocks if b.shape[0]) or (blocks[0],)

    @classmethod
    def appended(cls, matrix, new_rows):
        """``matrix`` followed by ``new_rows``; at most two blocks."""
        blocks = _matrix_blocks(matrix)
        if len(blocks) > 1:
            return cls((blocks[0], np.vstack([*blocks[1:], new_rows])))
        return cls((blocks[0], new_rows))

    @property
    def shape(self):
        return (sum(b.shape[0] for b in self.blocks), self.blocks[0].shape[1])

    def __len__(self):
        return self.shape[0]

    def __matmul__(self, vec):
        if len(self.blocks) == 1:
            return self.blocks[0] @ vec
        return np.concatenate([b @ vec for b in self.blocks])

    def __array__(self, dtype=None, copy=None):
        out = self.blocks[0] if len(self.blocks) == 1 else np.vstack(self.blocks)
        return out if dtype is None else out.astype(dtype, copy=False)

    def take(self, keep):
        """Rows ``keep`` (ascending indices). While every base row is kept the
        base stays as it is and only the tail is copied - the canary's
        write-then-delete lands there, so it never costs a matrix copy."""
        base = self.blocks[0]
        n_base = base.shape[0]
        split = bisect.bisect_left(keep, n_base)
        rest = [k - n_base for k in keep[split:]]
        tail = np.vstack(self.blocks[1:])[rest] if len(self.blocks) > 1 else base[:0]
        if split == n_base:
            return _RowBlocks((base, tail))
        return np.vstack([base[keep[:split]], tail])

    def __getitem__(self, key):
        if isinstance(key, list):
            return self.take(key)
        return np.asarray(self)[key]


def _matrix_blocks(matrix) -> tuple:
    """The array blocks of a cache matrix, in row order."""
    return matrix.blocks if isinstance(matrix, _RowBlocks) else (matrix,)


def _prune_deleted(conn, entry: dict) -> dict:
    """Drop deleted rows from a cache entry without re-reading embeddings.

    A delete shrinks the embedded-row count, which used to force a full
    reload of the DB's matrix. The e2e canary writes then deletes a shard
    every cycle, so each cycle paid the cold rebuild (measured 2026-09-23:
    ~38s cold vs ~2s warm across 9 grid DBs) and missed the 20s recall
    deadline. An id-only scan is cheap; the blobs stay in memory.
    """
    live = {row[0] for row in conn.execute(
        "SELECT id FROM shards WHERE embedding IS NOT NULL AND id <= ?",
        (entry["max_id"],))}
    keep = [k for k, sid in enumerate(entry["ids"]) if sid in live]
    legacy = [row for row in entry["legacy"] if row[0] in live]
    pruned = dict(entry)
    pruned.update({
        "ids": [entry["ids"][k] for k in keep],
        "ts": [entry["ts"][k] for k in keep],
        "dom": [entry["dom"][k] for k in keep],
        "etype": [entry["etype"][k] for k in keep],
        "util": entry["util"][keep],
        "matrix": _RowBlocks(_matrix_blocks(entry["matrix"])).take(keep),
        "legacy": legacy,
    })
    pruned["n_embedded"] = len(pruned["ids"]) + len(legacy)
    return pruned


def _scan_embedding_rows(cursor, dim: Optional[int], capacity: int):
    """Read (id, timestamp, utility, domain, type, embedding) rows into one
    preallocated float32 matrix. Collecting per-row bytes and joining them held
    three copies of every vector at once (~3.7 GB peak for a 950 MB grid), which
    pushed the WhoArt node over its memory watchdog on every rebuild."""
    ids, ts, util, dom, etype, legacy = [], [], [], [], [], []
    matrix = None
    k = 0
    for row in cursor:
        emb = row["embedding"]
        if isinstance(emb, (bytes, bytearray)) and not emb.startswith(b"[") \
                and len(emb) % 4 == 0 and len(emb) > 0:
            row_dim = len(emb) // 4
            if dim is None:
                dim = row_dim
            if row_dim == dim:
                if matrix is None:
                    matrix = np.empty((max(capacity, 1), dim), dtype=np.float32)
                elif k >= matrix.shape[0]:
                    grown = np.empty((matrix.shape[0] * 2, dim), dtype=np.float32)
                    grown[:k] = matrix[:k]
                    matrix = grown
                matrix[k] = np.frombuffer(emb, dtype=np.float32)
                k += 1
                ids.append(row["id"])
                ts.append(row["timestamp"])
                util.append(row["utility_score"] if row["utility_score"] is not None else 0.0)
                dom.append(row["domain_key"] or "")
                etype.append((row["event_type"] or "").upper())
                continue
        legacy.append((row["id"], row["utility_score"] or 0.0, row["timestamp"],
                       row["domain_key"] or "", (row["event_type"] or "").upper(), emb))
    if matrix is None:
        matrix = np.zeros((0, dim or 0), dtype=np.float32)
    elif k < matrix.shape[0]:
        matrix = matrix[:k].copy()
    return ids, ts, util, dom, etype, matrix, legacy, dim


#: Rows compared against the DB when a saved matrix is loaded (catches in-place re-embedding).
_VECTOR_SIDECAR_SPOT_CHECK = 256

#: Re-save a DB's matrix to disk once this many rows were appended since the last save.
_VECTOR_SIDECAR_RESAVE_ROWS = 512


def _vector_sidecar_paths(i: int, path: str):
    """Where DB i's matrix is kept on disk (<vault>/.vector-cache by default),
    keyed by the DB file it was built from. NOUGEN_VECTOR_SIDECAR=0 turns it
    off; NOUGEN_VECTOR_SIDECAR_DIR moves every vault's copies to one place."""
    if os.environ.get("NOUGEN_VECTOR_SIDECAR", "1").strip().lower() in ("0", "false", "no", "off"):
        return None
    # Default: beside the DB itself, so each vault (and each tenant's runtime
    # root on a shared node) keeps its own copy and never reads another's.
    base = os.environ.get("NOUGEN_VECTOR_SIDECAR_DIR") or os.path.join(
        os.path.dirname(os.path.abspath(path)), ".vector-cache")
    key = hashlib.sha256(os.path.normcase(os.path.abspath(path)).encode("utf-8")).hexdigest()[:16]
    stem = os.path.join(base, f"db{i}-{key}")
    return stem + ".npy", stem + ".json"


#: A save lock older than this is treated as left behind by a crashed process.
_VECTOR_SIDECAR_LOCK_STALE_S = 600.0


def _acquire_sidecar_lock(lock_path: str) -> bool:
    """Cross-process: only one writer per DB at a time. Two nodes (or a node
    and a CLI recall) starting together would otherwise both write the same
    files. The loser skips its save; the winner's copy serves both."""
    for _ in range(2):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode("ascii"))
            os.close(fd)
            return True
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock_path) < _VECTOR_SIDECAR_LOCK_STALE_S:
                    return False
                os.remove(lock_path)  # left by a crashed writer: take it over once
            except OSError:
                return False
        except OSError:
            return False
    return False


def _save_vector_sidecar(i: int, entry: dict) -> None:
    """Best effort: a failed or skipped save only costs the next restart a rebuild."""
    paths = _vector_sidecar_paths(i, entry["path"])
    if paths is None:
        return
    npy, meta = paths
    lock_path = npy + ".lock"
    emptied = not len(entry["ids"]) and not entry["legacy"]
    if emptied and not os.path.exists(npy) and not os.path.exists(meta):
        return
    try:
        # Owner-only on POSIX: on a shared node the vectors are tenant data.
        os.makedirs(os.path.dirname(npy), mode=0o700, exist_ok=True)
    except OSError as exc:
        logger.warning("grid DB %s: could not create vector cache dir: %s", i, exc)
        return
    if not _acquire_sidecar_lock(lock_path):
        return
    if emptied:
        # Nothing embedded any more: drop the old copy (under the lock) rather
        # than reload and prune it to empty on every restart.
        for stale in (meta, npy, npy + ".verified", lock_path):
            try:
                os.remove(stale)
            except OSError:
                pass
        return
    tag = f".{os.getpid()}.{_threading.get_ident()}.tmp"
    tmp_npy, tmp_meta = npy + tag + ".npy", meta + tag
    try:
        matrix = entry["matrix"]
        blocks = _matrix_blocks(matrix)
        if len(blocks) == 1:
            matrix = np.ascontiguousarray(blocks[0], dtype=np.float32)
            np.save(tmp_npy, matrix)
        else:
            # Write block by block: joining them first would hold a full copy
            # of the matrix in the heap for the length of the save.
            out = np.lib.format.open_memmap(tmp_npy, mode="w+", dtype=np.float32, shape=matrix.shape)
            row = 0
            for block in blocks:
                out[row:row + block.shape[0]] = block
                row += block.shape[0]
            out.flush()
            del out
        with open(tmp_meta, "w", encoding="utf-8") as fh:
            json.dump({"v": 2, "path": entry["path"], "dim": entry["dim"],
                       "n_embedded": entry["n_embedded"], "max_id": entry["max_id"],
                       "sha256": _matrix_sha256(matrix),
                       "ids": entry["ids"], "ts": entry["ts"],
                       "util": [float(x) for x in entry["util"]],
                       "dom": entry["dom"], "etype": entry["etype"],
                       # Rows stored in an older format (JSON text or another
                       # width) ride along; bytes are kept as hex.
                       "legacy": [[r[0], r[1], r[2], r[3], r[4],
                                   {"hex": bytes(r[5]).hex()} if isinstance(r[5], (bytes, bytearray)) else r[5]]
                                  for r in entry["legacy"]]}, fh)
        # Matrix first, metadata last: a reader that sees the new metadata
        # checks it against the matrix hash, so a half-swapped pair is rejected.
        os.replace(tmp_npy, npy)
        os.replace(tmp_meta, meta)
        entry["saved_n"] = len(entry["ids"])
        if _vector_sidecar_mmap():
            # Serve from the file just written and let the heap copy go (a
            # fresh build, or a tail grown since the last save). Same rows in
            # the same order, so a recall that already holds the old object
            # ranks identically.
            try:
                if matrix.shape[0]:
                    mapped = np.load(npy, mmap_mode="r")
                    if mapped.shape == tuple(matrix.shape):
                        entry["matrix"] = mapped
            except Exception as exc:  # pylint: disable=broad-except
                logger.info("grid DB %s: saved vector cache not mapped, serving from memory: %s", i, exc)
        elif len(blocks) > 1:
            # No mapping here (Windows): fold the tail back in once per save,
            # so it stays small and scoring stays one matmul.
            entry["matrix"] = np.ascontiguousarray(matrix, dtype=np.float32)
    except Exception as exc:  # disk full, permissions: keep serving from memory
        logger.warning("grid DB %s: could not save vector cache to disk: %s", i, exc)
    finally:
        for leftover in (tmp_npy, tmp_meta, lock_path):
            try:
                os.remove(leftover)
            except OSError:
                pass


#: Rows hashed per step by _matrix_sha256 (~12 MB at 768 dims).
_MATRIX_HASH_CHUNK_ROWS = 4096


def _matrix_sha256(matrix) -> str:
    """sha256 of the matrix's float32 bytes, hashed in row chunks.

    ``matrix.tobytes()`` holds a second full copy of the matrix while it is
    hashed (hundreds of MB per grid DB, on every load and every save). The
    digest is identical: sha256 over the chunks in order is sha256 over the
    concatenation.
    """
    digest = hashlib.sha256()
    for block in _matrix_blocks(matrix):
        for start in range(0, block.shape[0], _MATRIX_HASH_CHUNK_ROWS):
            digest.update(np.ascontiguousarray(
                block[start:start + _MATRIX_HASH_CHUNK_ROWS], dtype=np.float32).tobytes())
    return digest.hexdigest()


def _vector_sidecar_mmap() -> bool:
    """Whether a saved matrix is memory-mapped instead of read into the heap.

    Mapped pages are file-backed, so the OS can drop them under memory
    pressure and page them back in; a heap copy can only go to swap. Off on
    Windows, where the mapped file could not be replaced by the next save.
    NOUGEN_VECTOR_SIDECAR_MMAP=0 turns it off, =1 forces it on.
    """
    raw = os.environ.get("NOUGEN_VECTOR_SIDECAR_MMAP", "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    if raw in ("1", "true", "yes", "on"):
        return True
    return os.name != "nt"


def _sidecar_stamp_key(npy_path: str, sha: Optional[str]) -> Optional[dict]:
    try:
        st = os.stat(npy_path)
    except OSError:
        return None
    return {"sha256": sha, "size": st.st_size, "mtime_ns": st.st_mtime_ns, "ino": st.st_ino}


def _sidecar_stamp_ok(npy_path: str, sha: Optional[str], key: Optional[dict] = None) -> bool:
    """True when this exact matrix file already passed its sha256 check.

    The full check reads every byte and costs seconds per DB on a large vault,
    paid again by every short-lived process (each prompt's recall hook). A save
    replaces the file (new inode and mtime), so a stamp naming the same size,
    mtime, inode and recorded sha256 means nothing has been written since it
    was verified. NOUGEN_VECTOR_SIDECAR_VERIFY=full always re-hashes.
    """
    if not sha or os.environ.get("NOUGEN_VECTOR_SIDECAR_VERIFY", "").strip().lower() == "full":
        return False
    try:
        with open(npy_path + ".verified", encoding="utf-8") as fh:
            return key is not None and json.load(fh) == key
    except (OSError, ValueError):
        return False


def _write_sidecar_stamp(npy_path: str, key: Optional[dict]) -> None:
    if key is None:
        return
    tmp = npy_path + ".verified.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(key, fh)
        os.replace(tmp, npy_path + ".verified")
    except OSError:
        pass  # best effort: the next load just verifies in full again


def _load_vector_sidecar(i: int, path: str, conn=None) -> Optional[dict]:
    """Return DB i's saved matrix as a stale entry (sig=None), or None to rebuild.

    Rejected (rebuilt from SQLite instead) when the files are unreadable, the
    matrix bytes do not match the recorded sha256, the copy was built from a
    different DB file, or the DB holds an embedded row at or below the saved
    max_id that the copy does not know (a backfill or replaced rows). Rows
    deleted since the save, and rows newer than max_id, are left to the
    caller's prune and append paths; its consistency gate is the backstop."""
    paths = _vector_sidecar_paths(i, path)
    if paths is None or not os.path.exists(paths[0]) or not os.path.exists(paths[1]):
        return None
    try:
        with open(paths[1], encoding="utf-8") as fh:
            meta = json.load(fh)
        # Bracket the load with two stats: a stamp may only be trusted or written for the file
        # that was actually loaded, never for one another process swapped in meanwhile.
        before = _sidecar_stamp_key(paths[0], meta.get("sha256"))
        matrix = np.load(paths[0], mmap_mode="r" if _vector_sidecar_mmap() else None)
        after = _sidecar_stamp_key(paths[0], meta.get("sha256"))
        loaded_key = before if before == after else None
        n = len(meta["ids"])
        if meta.get("v") != 2 or os.path.normcase(meta["path"]) != os.path.normcase(path) or matrix.shape != (n, meta["dim"]) \
                or not (len(meta["ts"]) == len(meta["util"]) == len(meta["dom"]) == len(meta["etype"]) == n):
            logger.info("grid DB %s: vector cache on disk does not match this build; rebuilding", i)
            return None
        if not _sidecar_stamp_ok(paths[0], meta.get("sha256"), loaded_key):
            if _matrix_sha256(matrix) != meta.get("sha256"):
                logger.warning("grid DB %s: vector cache on disk failed its checksum; rebuilding", i)
                return None
            if loaded_key is not None and _sidecar_stamp_key(paths[0], meta.get("sha256")) == loaded_key:
                _write_sidecar_stamp(paths[0], loaded_key)
        legacy = [(r[0], r[1], r[2], r[3], r[4],
                   bytes.fromhex(r[5]["hex"]) if isinstance(r[5], dict) else r[5])
                  for r in meta.get("legacy", [])]
        if conn is not None and n:
            # In-place re-embedding (embedding_backfill reembed=True after a
            # provider change) rewrites vectors without changing ids or counts.
            # Spot-check evenly spaced rows against the DB; any difference means
            # the copy is stale and is rebuilt.
            k_max = min(n, _VECTOR_SIDECAR_SPOT_CHECK)
            picks = sorted({(k * (n - 1)) // max(1, k_max - 1) for k in range(k_max)})  # spans first..last row
            pick_ids = [meta["ids"][k] for k in picks]
            row_of = {meta["ids"][k]: k for k in picks}
            for start in range(0, len(pick_ids), 500):
                chunk = pick_ids[start:start + 500]
                q = ",".join("?" * len(chunk))
                for rid, emb in conn.execute(
                        f"SELECT id, embedding FROM shards WHERE id IN ({q})", chunk):
                    if not isinstance(emb, (bytes, bytearray)) or bytes(emb) != matrix[row_of[rid]].tobytes():
                        logger.info("grid DB %s: vector cache on disk differs from the DB at row %s "
                                    "(re-embedded since it was saved); rebuilding", i, rid)
                        return None
            known = set(meta["ids"])
            known.update(r[0] for r in legacy)
            for (row_id,) in conn.execute(
                    "SELECT id FROM shards WHERE embedding IS NOT NULL AND id <= ?", (meta["max_id"],)):
                if row_id not in known:
                    logger.info("grid DB %s: vector cache on disk is missing row %s "
                                "(backfilled since it was saved); rebuilding", i, row_id)
                    return None
        return {"sig": None, "path": path, "dim": meta["dim"], "n_embedded": meta["n_embedded"],
                "max_id": meta["max_id"], "ids": meta["ids"], "ts": meta["ts"],
                "util": np.asarray(meta["util"], dtype=np.float32), "dom": meta["dom"],
                "etype": meta["etype"], "matrix": matrix, "saved_n": n, "legacy": legacy}
    except Exception as exc:  # truncated or corrupt: rebuild from SQLite
        logger.warning("grid DB %s: ignoring unreadable vector cache on disk: %s", i, exc)
        return None


def _vector_cache_entry(i: int, conn) -> Optional[dict]:
    """Return the (fresh) cache entry for DB i, loading or refreshing as needed.

    Refresh strategy: the grid is append-mostly. On a signature change, rows
    with id > the cached max are fetched and appended; a shrink in embedded-row
    count prunes the deleted ids in place (see _prune_deleted). An embedding UPDATEd in place (backfill re-run)
    stays stale until the next full reload - logged, accepted: the alternative
    is re-reading the full table per capture, which is the cost this cache
    exists to kill.
    """
    sig = _db_write_signature(i)
    path = str(get_db_path(i))
    entry = _VECTOR_CACHE.get(i)
    if entry is not None and entry["sig"] == sig and entry["path"] == path:
        return entry
    lock = _vector_cache_lock(i)
    if not lock.acquire(timeout=_vector_cache_wait_s()):
        # Another thread is building this DB's matrix and has held it longer
        # than the wait budget. Do NOT queue: a stale matrix still ranks the
        # rows it knows about, and None hands this DB to the keyword lane.
        # Either answer inside the recall deadline; a queued thread does not.
        # Warned once per DB per process - the condition repeats by nature.
        if i not in _VECTOR_WAIT_WARNED:
            _VECTOR_WAIT_WARNED.add(i)
            logger.warning("grid DB %s: vector cache build held its lock past %.1fs; "
                           "answering %s for this recall (NOUGEN_VECTOR_CACHE_WAIT_S)",
                           i, _vector_cache_wait_s(),
                           "from the stale matrix" if entry is not None and entry["path"] == path
                           else "keyword-only")
        if entry is not None and entry["path"] == path:
            return entry
        return None
    build_gate = _VECTOR_BUILD_GATE if recall_memory_guard_enabled() else None
    if build_gate is not None and not build_gate.acquire(timeout=_vector_cache_wait_s()):
        lock.release()
        return entry if entry is not None and entry["path"] == path else None
    try:
        from .darwin_gate import demote_to_background_qos
        demote_to_background_qos()
        entry = _VECTOR_CACHE.get(i)
        if entry is not None and entry["sig"] == sig and entry["path"] == path:
            return entry
        global _VECTOR_BUILDS_STARTED  # pylint: disable=global-statement
        _VECTOR_BUILDS_STARTED += 1
        # The cache key is the DB index, but the index can point at a DIFFERENT
        # file mid-process (tests and tools repoint NOUGEN_VAULT_DIR - same
        # reason init_db keys its guard by vault dir). Appending one vault's
        # rows onto another's matrix would silently corrupt ranking, so a path
        # change always forces a full reload. [codex finding, 2026-08-30]
        if entry is not None and entry["path"] != path:
            entry = None
        if entry is None:
            # A restart would otherwise rebuild the whole matrix from SQLite
            # (minutes on a ~300k-row grid); the copy on disk is topped up
            # by the append path below like any other stale entry.
            entry = _load_vector_sidecar(i, path, conn)
        count = conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM shards WHERE embedding IS NOT NULL"
        ).fetchone()
        n_embedded, max_id = int(count[0]), int(count[1])
        if entry is not None and n_embedded < entry["n_embedded"] and len(entry["ids"]):
            entry = _prune_deleted(conn, entry)
        since_id = 0
        if entry is not None and n_embedded >= entry["n_embedded"] and len(entry["ids"]):
            since_id = entry["max_id"]  # append-only fast path
        else:
            entry = None  # full (re)load
        cursor = conn.execute("""
            SELECT id, timestamp, utility_score, domain_key, event_type, embedding
            FROM shards WHERE embedding IS NOT NULL AND id > ? ORDER BY id ASC
        """, (since_id,))
        ids, ts, util, dom, etype, new_matrix, legacy, dim = _scan_embedding_rows(
            cursor, entry["dim"] if entry else None,
            max(0, n_embedded - (entry["n_embedded"] if entry else 0)))
        if entry is not None:
            fresh = {
                "sig": sig, "path": path, "dim": dim, "n_embedded": n_embedded, "max_id": max_id,
                "ids": entry["ids"] + ids, "ts": entry["ts"] + ts,
                "util": np.concatenate([entry["util"], np.asarray(util, dtype=np.float32)]),
                "dom": entry["dom"] + dom, "etype": entry["etype"] + etype,
                "matrix": _RowBlocks.appended(entry["matrix"], new_matrix) if len(ids) else entry["matrix"],
                "legacy": entry["legacy"] + legacy,
            }
        else:
            fresh = {
                "sig": sig, "path": path, "dim": dim, "n_embedded": n_embedded, "max_id": max_id,
                "ids": ids, "ts": ts, "util": np.asarray(util, dtype=np.float32),
                "dom": dom, "etype": etype, "matrix": new_matrix, "legacy": legacy,
            }
        # Consistency gate: after an incremental append the cache must hold
        # exactly the DB's embedded-row count. A backfill that fills NULL
        # embeddings on OLD ids grows the count without growing max_id, which
        # the append path can never see - detected here and answered with a
        # full reload instead of serving a silently incomplete matrix.
        # [codex finding, 2026-08-30]
        if since_id and (len(fresh["ids"]) + len(fresh["legacy"])) > n_embedded:
            # More cached than embedded means rows were deleted while others
            # were appended (the e2e canary writes+deletes every cycle), so the
            # net count never dipped and the prune above never ran. An id-only
            # scan drops the dead rows; a full blob reload (minutes, and a
            # second resident matrix) is only for a count that still disagrees.
            pruned = _prune_deleted(conn, fresh)
            if pruned["n_embedded"] == n_embedded:
                fresh = pruned
        if since_id and (len(fresh["ids"]) + len(fresh["legacy"])) != n_embedded:
            logger.info(
                "vector cache for DB %s inconsistent after incremental refresh "
                "(%d cached vs %d embedded) - backfill or delete detected, full reload",
                i, len(fresh["ids"]) + len(fresh["legacy"]), n_embedded)
            cursor = conn.execute("""
                SELECT id, timestamp, utility_score, domain_key, event_type, embedding
                FROM shards WHERE embedding IS NOT NULL ORDER BY id ASC
            """)
            ids, ts, util, dom, etype, matrix, legacy, dim = _scan_embedding_rows(cursor, None, n_embedded)
            since_id = 0  # a full rebuild: save it like one
            fresh = {
                "sig": _db_write_signature(i), "path": path, "dim": dim,
                "n_embedded": n_embedded, "max_id": max_id,
                "ids": ids, "ts": ts, "util": np.asarray(util, dtype=np.float32),
                "dom": dom, "etype": etype, "matrix": matrix, "legacy": legacy,
            }
        # Rows already on disk carry over from the entry this refresh grew from;
        # a full build starts from zero and is always saved.
        fresh["saved_n"] = entry.get("saved_n", 0) if (entry is not None and since_id) else 0
        _VECTOR_CACHE[i] = fresh
        save_now = since_id == 0 or len(fresh["ids"]) - fresh["saved_n"] >= _VECTOR_SIDECAR_RESAVE_ROWS
    finally:
        if build_gate is not None:
            build_gate.release()
        lock.release()
    # Outside the DB lock: a ~100 MB write must not make concurrent recalls of
    # this DB wait past NOUGEN_VECTOR_CACHE_WAIT_S and fall back to keyword-only.
    # `fresh` is never mutated after publication except its saved_n counter.
    if save_now:
        _save_vector_sidecar(i, fresh)
    return fresh


#: (db_index, stored_dim, query_dim) triples already warned about this process.
_DIM_MISMATCH_WARNED: set = set()


_GO_LANE_WARNED = False


def _go_vector_lane_url() -> Optional[str]:
    """Where the Go front's vector lane is, when this process should use it.

    Opt-in: NOUGEN_VECTOR_GO=1, and the front must have started this process
    (it sets NGS_GO_FRONT_URL). With it on, this process never builds the
    vector cache for a DB the front answers, so it holds no matrix and no
    per-row lists for that DB.
    """
    if os.environ.get("NOUGEN_VECTOR_GO", "").strip().lower() not in ("1", "true", "yes", "on"):
        return None
    return os.environ.get("NGS_GO_FRONT_URL", "").strip() or None


def _go_vector_rows(q_vec, limit: int, domain_key, excluded_types):
    """Ask the Go front to score the vector lane.

    Returns ({db_index: db_path}, {db_index: [(final_score, id), ...]}) for
    the DBs it answered, or None when the lane is off or the call failed -
    then every DB is scored in this process, exactly as without the front.
    A DB the front hands back, or does not know, is simply absent.
    """
    url = _go_vector_lane_url()
    if url is None:
        return None
    import urllib.request  # pylint: disable=import-outside-toplevel
    body = json.dumps({
        "embedding": [float(x) for x in q_vec], "limit": int(limit),
        "domain_key": "*" if domain_key in (None, "*") else domain_key,
        "excluded_types": sorted(excluded_types),
    }).encode()
    req = urllib.request.Request(
        url.rstrip("/") + "/v1/vector/retrieve", data=body,
        headers={"Content-Type": "application/json", "X-NGS-Token": os.environ.get("NGS_NODE_TOKEN", "")})
    try:
        timeout = float(os.environ.get("NOUGEN_VECTOR_GO_TIMEOUT_S", "") or 5.0)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            out = json.loads(resp.read())
        paths = {int(k): v for k, v in (out.get("paths") or {}).items()}
        answered = set(out.get("dbs") or ()) | set(out.get("skipped_dim_mismatch") or ())
        rows: dict = {}
        for r in out.get("rows") or ():
            # "sem" (raw cosine) is sent by fronts built after the recall
            # evidence floor; an older front omits it and the row stays unjudged.
            sem = r.get("sem")
            rows.setdefault(int(r["db"]), []).append(
                (float(r["final_score"]), int(r["id"]), None if sem is None else float(sem)))
        return {i: paths[i] for i in answered if i in paths}, rows
    except Exception as exc:  # pylint: disable=broad-except
        global _GO_LANE_WARNED  # pylint: disable=global-statement
        if not _GO_LANE_WARNED:
            _GO_LANE_WARNED = True
            logger.warning("Go vector lane unavailable (%s: %s); scoring in-process", type(exc).__name__, exc)
        return None


def _vector_retrieve(query_embedding: Optional[List[float]], limit: int = 20,
                     domain_key: str = "global", include_research: bool = False) -> list:
    """Scans for semantic vector matches independent of FTS.

    Scoring runs against the per-DB embedding matrix cache (one BLAS matvec -
    see _VECTOR_CACHE); only each DB's top `limit` candidates are then fetched
    and hydrate()d from sqlite. hydrate() can mean a DPAPI decrypt per row, so
    it must never run across the whole corpus.
    """
    if query_embedding is None:
        return []

    # There is deliberately NO uncached scan path: the pre-cache implementation
    # read every row's full record per query (a 10.7GB effective scan, 27s).
    # So the cache switch is a LANE switch - turning it off turns semantic
    # recall off entirely, and that must be loud, not a silent empty result.
    if not _vector_cache_enabled():
        global _VECTOR_LANE_OFF_WARNED  # pylint: disable=global-statement
        if not _VECTOR_LANE_OFF_WARNED:
            logger.warning(
                "NOUGEN_VECTOR_CACHE=0: the semantic recall lane is OFF "
                "(no uncached scan path exists) - recall is keyword-only")
            _VECTOR_LANE_OFF_WARNED = True
        return []

    from . import history  # pylint: disable=import-outside-toplevel

    # One reference clock for the whole scan (see _temporal_decay).
    query_now = datetime.now(timezone.utc)
    q_vec = np.asarray(query_embedding, dtype=np.float32)
    qdim = int(q_vec.shape[0])
    excluded_types = frozenset() if include_research else frozenset(bulk_ingest_event_types())
    go_lane = _go_vector_rows(q_vec, limit, domain_key, excluded_types)

    def _scan_db(i: int) -> list:
        from . import history  # pylint: disable=import-outside-toplevel
        db_rows: list = []
        conn = None
        try:
            # Path.exists() raises on EACCES (only ENOENT/ENOTDIR are False),
            # so the probe stays inside the guard - same rationale as the
            # keyword lane.
            if not get_db_path(i).exists():
                return db_rows
            conn = get_readonly_connection(i)
            # The Go front answers for a DB only when it names the same file
            # this request resolves that DB to (a tenant's vault is another
            # file under the same index); anything else is scored here.
            delegated = go_lane is not None and go_lane[0].get(i) == str(get_db_path(i))
            cache = None if delegated else _vector_cache_entry(i, conn)
            scored = list(go_lane[1].get(i, ())) if delegated else []  # (final_score, id, sem|None)
            if cache and cache["dim"] and cache["dim"] != qdim and len(cache["ids"]):
                # A 384-d query against a 768-d DB (or the reverse) is a provider
                # switch without a backfill. Say so once per DB rather than
                # returning an empty lane that reads as "no semantic matches".
                key = (i, cache["dim"], qdim)
                if key not in _DIM_MISMATCH_WARNED:
                    _DIM_MISMATCH_WARNED.add(key)
                    logger.warning(
                        "vector lane skipped DB %s: stored embeddings are %d-d, query is %d-d "
                        "(embedding provider changed?) -- run `nougen embed status` / backfill",
                        i, cache["dim"], qdim)
            if cache and cache["dim"] == qdim and len(cache["ids"]):
                sem_scores = np.array(cache["matrix"] @ q_vec)
                # Mask rows excluded by domain scope / ingest filter by sinking
                # their scores below any real cosine instead of copying the
                # matrix per query.
                if domain_key not in (None, "*"):
                    mask = np.fromiter((d != domain_key for d in cache["dom"]),
                                       dtype=bool, count=len(cache["dom"]))
                    sem_scores[mask] = -1e9
                if excluded_types:
                    mask = np.fromiter((e in excluded_types for e in cache["etype"]),
                                       dtype=bool, count=len(cache["etype"]))
                    sem_scores[mask] = -1e9
                # Exact-score (timestamp parse + decay) only a semantic-top
                # pool: _temporal_decay parses an ISO timestamp per call and
                # doing that for every row was the residual latency after the
                # matmul. The prior term is bounded (<= WEIGHT_PRIOR * utility),
                # so a generous pool cannot exclude a row exact scoring would
                # have promoted into the top `limit`.
                pool_n = min(len(cache["ids"]), max(limit * 8, 256))
                if pool_n < len(cache["ids"]):
                    pool_idx = np.argpartition(-sem_scores, pool_n - 1)[:pool_n]
                else:
                    pool_idx = np.arange(len(cache["ids"]))
                for idx in pool_idx:
                    if sem_scores[idx] <= -1e8:
                        continue
                    decayed_utility = _read_utility(float(cache["util"][idx]), int(cache["ids"][idx]), i) * _temporal_decay(cache["ts"][idx], query_now)
                    scored.append((float(sem_scores[idx]) * WEIGHT_LIKELIHOOD
                                   + decayed_utility * WEIGHT_PRIOR, int(cache["ids"][idx]),
                                   float(sem_scores[idx])))
                for sid, utility, ts, dom, etype, emb in cache["legacy"]:
                    if domain_key not in (None, "*") and dom != domain_key:
                        continue
                    if etype in excluded_types:
                        continue
                    try:
                        emb_array = np.array(json.loads(emb.decode()), dtype=np.float32) \
                            if emb.startswith(b"[") else np.frombuffer(emb, dtype=np.float32)
                        sem = float(np.dot(q_vec, emb_array)) if emb_array.shape[0] == qdim else 0.0
                    except Exception:  # pylint: disable=broad-except
                        sem = 0.0
                    decayed_utility = _read_utility(utility, sid, i) * _temporal_decay(ts, query_now)
                    scored.append((sem * WEIGHT_LIKELIHOOD + decayed_utility * WEIGHT_PRIOR, sid, sem))
            elif cache and cache["dim"] not in (None, qdim):
                logger.warning(
                    "vector lane skipped on DB %s: cached embedding dim %s != query dim %s "
                    "(embed model changed?)", i, cache["dim"], qdim)
            if not scored:
                return db_rows
            scored.sort(key=lambda t: (-t[0], t[1]))
            top = scored[:limit]
            placeholders = ",".join("?" for _ in top)
            by_id = {t[1]: t[0] for t in top}
            # Go-lane tuples are (final_score, id) with no cosine: None = unknown.
            sim_by_id = {t[1]: (t[2] if len(t) > 2 else None) for t in top}
            cursor = conn.execute(f"""
                SELECT id, timestamp, title, content, utility_score, embedding, tags, domain_key
                FROM shards WHERE id IN ({placeholders})
            """, [t[1] for t in top])
            for row in cursor:
                item = hydrate(dict(row))
                item["_db_index"] = i
                item["final_score"] = by_id.get(item["id"], 0.0)
                # Raw cosine, kept so recall can apply an ABSOLUTE floor after
                # fusion (RRF and min-max normalisation are both relative).
                item["_vec_sim"] = sim_by_id.get(item["id"])
                db_rows.append(item)
        except (sqlite3.DatabaseError, OSError) as exc:
            _note_retrieval_db_failure(i, exc)
            # ONE bad DB must not zero out the whole federated read - degrade
            # per DB: record it, skip it, keep scanning (see keyword lane for
            # the 2026-08-29 incident that mandates this).
            logger.error("grid DB %s unreadable during scan, skipping it: %s: %s",
                         i, type(exc).__name__, exc)
            try:
                history.log_event(0, i, "DB_DEGRADED",
                                  metadata={"error": f"{type(exc).__name__}: {exc}"})
            except Exception:  # pylint: disable=broad-except
                pass
        return db_rows

    results = []
    for _i, scan_res in _run_db_scans(_scan_db):
        if isinstance(scan_res, tuple):
            db_rows = scan_res[0]
        else:
            db_rows = scan_res
        if isinstance(db_rows, list):
            results.extend(db_rows)
        else:
            results.append(db_rows)

    # Deterministic order: exact score DESC, then (_db_index, id) ASC. Not
    # rounded: decay rescales every score by one shared factor, so exact order
    # holds as the clock advances, while a decimal grid flips near-ties.
    results.sort(key=lambda x: (-x.get("final_score", 0.0), x.get("_db_index", 0), x.get("id", 0)))
    top_results = results[:limit]

    history.log_events([(item["id"], item["_db_index"], "ACCESSED") for item in top_results])

    return top_results


def _parse_weight_map(raw: str) -> dict:
    """"KEY:1.3,other:0.6" -> {"key": 1.3, "other": 0.6}; malformed entries are skipped."""
    out: dict = {}
    for part in (raw or "").split(","):
        if ":" not in part:
            continue
        key, _, val = part.rpartition(":")  # keys may hold a colon (subconscious:insight)
        try:
            out[key.strip().lower()] = float(val)
        except ValueError:
            continue
    return out


#: Operator memory outranks mirrors. Defaults are fallbacks only; the env wins.
#: Relay 20261026T210020Z: "/search buries operator DECISION shards under doc
#: mirrors and Bash-error captures". RRF fuses by position, so a DECISION that is
#: #4 in the keyword lane and a doc dump that is #3 in a vault lane tie; these
#: priors are the only place the KIND of shard is allowed to speak.
_RECALL_EVENT_TYPE_WEIGHTS_FALLBACK = "DECISION:1.3,CANON:1.3,CORRECTION:1.25,DOCTRINE:1.2,LOCAL_VAULT:0.8,IMPORT:0.7,INGEST:0.7"
_RECALL_TAG_WEIGHTS_FALLBACK = "bash-error:0.6,docs:0.8,indexer:0.8,subconscious:insight:0.5"
_RECALL_TITLE_PREFIX_WEIGHTS_FALLBACK = "Bash error [:0.6"


def recall_kind_weights() -> dict:
    """event_type -> prior weight (env wins over the fallback)."""
    return _parse_weight_map(os.environ.get("NOUGEN_RECALL_EVENT_TYPE_WEIGHTS", _RECALL_EVENT_TYPE_WEIGHTS_FALLBACK))


def recall_tag_weights() -> dict:
    """tag -> prior weight (env wins over the fallback)."""
    return _parse_weight_map(os.environ.get("NOUGEN_RECALL_TAG_WEIGHTS", _RECALL_TAG_WEIGHTS_FALLBACK))


def recall_prior_multiplier(item: dict) -> float:
    """Multiplier for a candidate's fused score from its event_type, tags and title shape.

    1.0 is neutral. Env-shaped: NOUGEN_RECALL_EVENT_TYPE_WEIGHTS,
    NOUGEN_RECALL_TAG_WEIGHTS, NOUGEN_RECALL_TITLE_PREFIX_WEIGHTS, each
    "key:mult,key:mult"; NOUGEN_RECALL_PRIORS=0 disables all three. Several
    matching tag weights multiply, but one tag is counted once.
    """
    if os.environ.get("NOUGEN_RECALL_PRIORS", "1").strip().lower() in ("0", "false", "no", "off"):
        return 1.0
    # Subconscious layer: an own insight whose falsifier was judged false scores 0.
    try:
        from . import subconscious
        if subconscious.is_falsified(item):
            return 0.0
    except Exception:
        pass
    mult = 1.0
    et_weights = recall_kind_weights()
    et = str(item.get("event_type") or "").strip().lower()
    if et and et in et_weights:
        mult *= et_weights[et]
    explicit_tag_weights = os.environ.get("NOUGEN_RECALL_TAG_WEIGHTS")
    tag_weights = _parse_weight_map(explicit_tag_weights if explicit_tag_weights is not None
                                    else _RECALL_TAG_WEIGHTS_FALLBACK)
    if explicit_tag_weights is None:
        # One knob for the own-insight down-rank: NOUGEN_SUBCONSCIOUS_WEIGHT moves this prior
        # and subconscious.rerank together; an explicit tag-weight map still wins.
        try:
            from . import subconscious
            tag_weights[subconscious.INSIGHT_TAG] = subconscious.own_insight_weight()
        except Exception:
            pass
    if tag_weights:
        raw_tags = item.get("tags")
        tags: List[str] = []
        if isinstance(raw_tags, (list, tuple)):
            tags = [str(t) for t in raw_tags]
        elif raw_tags:
            try:
                parsed = json.loads(str(raw_tags))
                tags = [str(t) for t in parsed] if isinstance(parsed, list) else [str(raw_tags)]
            except Exception:
                tags = [t.strip() for t in str(raw_tags).split(",")]
        for tag in {t.strip().lower() for t in tags}:
            if tag in tag_weights:
                mult *= tag_weights[tag]
    prefix_weights = _parse_weight_map(os.environ.get("NOUGEN_RECALL_TITLE_PREFIX_WEIGHTS", _RECALL_TITLE_PREFIX_WEIGHTS_FALLBACK))
    title = str(item.get("title") or "").lower()
    for prefix, w in prefix_weights.items():
        if prefix and title.startswith(prefix):
            mult *= w
            break
    return mult


def reciprocal_rank_fusion(result_lists: List[List[dict]], k: int = 60,
                           weights: Optional[List[float]] = None) -> List[dict]:
    """
    Module 8 / 21: Reciprocal Rank Fusion (RRF) to merge multiple ranked lists.

    Fuses by POSITION only: score = 1/(k+rank), summed across lists. Callers that
    want match quality to influence the merge must hand their list in ranked
    order — that is the supported lever, and it keeps this function's arithmetic
    exactly as specified.
    """
    rrf_scores = {}  # key -> float
    item_map = {}    # key -> dict
    
    def get_rrf_key(item: dict) -> str:
        h = item.get("file_hash")
        if h:
            return f"hash_{h}"
        item_id = item.get("id")
        db_idx = item.get("_db_index")
        if item_id is not None and db_idx is not None:
            return f"id_{db_idx}_{item_id}"
        title = item.get("title", "")
        content = item.get("content", "")
        val = f"{title}|||{content}"
        return hashlib.sha256(val.encode("utf-8", errors="ignore")).hexdigest()

    for list_idx, rank_list in enumerate(result_lists):
        if not rank_list:
            continue
        # Optional per-list weight (default 1.0): lets a caller declare one
        # lane authoritative without changing the 1/(k+rank) arithmetic.
        weight = 1.0
        if weights is not None and list_idx < len(weights):
            weight = float(weights[list_idx])
        for rank_idx, item in enumerate(rank_list):
            key = get_rrf_key(item)
            rank = rank_idx + 1
            score = weight / (k + rank)
            rrf_scores[key] = rrf_scores.get(key, 0.0) + score
            
            if key not in item_map:
                item_map[key] = item.copy()
            else:
                locators = item_map[key].setdefault("source_locators", [])
                for locator in item.get("source_locators", []):
                    if locator not in locators:
                        locators.append(locator)
                for key_name, val in item.items():
                    if item_map[key].get(key_name) is None and val is not None:
                        item_map[key][key_name] = val

    merged = []
    # One reference clock for the whole merge (see _temporal_decay).
    merge_now = datetime.now(timezone.utc)
    for key, item in item_map.items():
        consensus_score = rrf_scores[key]
        decayed_utility = _read_utility(item.get("utility_score", 1.0), item.get("id"), item.get("_db_index")) * _temporal_decay(item.get("timestamp"), merge_now)
        item["final_score"] = consensus_score * (0.7 + (decayed_utility * 0.3)) * recall_prior_multiplier(item)
        merged.append(item)

    # Tie-break fields are stringified: grid rows carry int _db_index/id while
    # federated lanes (local vaults, cloud) carry strings ("vault_<stem>",
    # "vault_x_<hash>"), and Python 3 refuses int<str — one tied score across
    # lanes and the whole federated merge raised TypeError. The tie-break only
    # needs determinism, not numeric order, so lexicographic is sufficient.
    merged.sort(key=lambda x: (-x["final_score"],
                               str(x.get("_db_index", 0)), str(x.get("id", 0))))
    return merged


def _has_exact_query_tokens(query: str, item: dict) -> bool:
    """Whether a keyword candidate contains every literal FTS query token.

    FTS rescue already admits exact all-terms matches from the ingest population,
    but RRF can bury them under semantic neighbours. This predicate builds a
    separate, narrowly scoped RRF lane for literal token matches.
    """
    fts_query = _build_fts_match_query(query)
    if not fts_query:
        return False
    tokens = [token.replace('""', '"') for token in
              re.findall(r'"((?:[^"]|"")*)"', fts_query)]
    if not tokens:
        return False
    text = f"{item.get('title') or ''}\n{item.get('content') or ''}"
    return all(re.search(rf"(?<!\w){re.escape(token)}(?!\w)", text, re.IGNORECASE)
               for token in tokens)


def _get_reranker():
    """Lazy-load and cache the cross-encoder reranker. Returns None if unavailable
    so callers degrade gracefully to the RRF ordering (no hard dependency)."""
    global _RERANKER
    if _RERANKER is not None:
        return _RERANKER
    try:
        from FlagEmbedding import FlagReranker  # pylint: disable=import-outside-toplevel
        _RERANKER = FlagReranker(RERANK_MODEL, use_fp16=True)
    except Exception:  # missing lib/model/VRAM — stay on RRF
        _RERANKER = False
    return _RERANKER


def rerank(query: str, items: List[dict], top_k: int) -> List[dict]:
    """Stage-2 cross-encoder reranking of RRF candidates.

    Scores each (query, title+content) pair with all-to-all attention and returns
    the top_k by that score. Any failure (no model, OOM) falls back to the input
    order, so retrieval never breaks because the reranker is unavailable.
    """
    if not items:
        return items[:top_k]
    reranker = _get_reranker()
    if not reranker:
        return items[:top_k]
    try:
        pairs = [[query, f"{it.get('title','')}\n{it.get('content','')}"[:2048]] for it in items]
        scores = reranker.compute_score(pairs, normalize=True)
        if not isinstance(scores, list):
            scores = [scores]
        for it, sc in zip(items, scores):
            it["rerank_score"] = float(sc)
        ranked = sorted(items, key=lambda x: x.get("rerank_score", 0.0), reverse=True)
        return ranked[:top_k]
    except Exception:
        return items[:top_k]


def _to_dt(value, end_of_day: bool = False) -> Optional[datetime]:
    """ISO string or date -> aware UTC datetime. A bare date means the whole day:
    its end when used as an upper bound, its start otherwise."""
    if not value:
        return None
    s = str(value).strip().replace("Z", "+00:00")
    try:
        if len(s) == 10:
            d = datetime.fromisoformat(s)
            d = d.replace(hour=23, minute=59, second=59) if end_of_day else d
        else:
            d = datetime.fromisoformat(s)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _norm_title(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip().casefold()


def _id_like_token(query) -> bool:
    """Identifier-shaped query: one token, 6+ chars, contains a digit (video id, commit,
    request id). Opt-out NOUGEN_TOKEN_EXACT_TIER=0."""
    if os.environ.get("NOUGEN_TOKEN_EXACT_TIER", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    q = (query or "").strip()
    return len(q) >= 6 and not any(c.isspace() for c in q) and any(c.isdigit() for c in q)


def _title_hit(qnorm: str, title) -> bool:
    """Known-item match: the query IS the title (case/whitespace-insensitive), or a
    long query is the start of a longer title (callers paste truncated titles)."""
    t = _norm_title(title)
    return bool(qnorm) and (t == qnorm or (len(qnorm) >= 40 and t.startswith(qnorm)))


def _title_lane_enabled() -> bool:
    return os.environ.get("NOUGEN_TITLE_LANE", "1").strip().lower() not in ("0", "false", "no", "off")


#: Default per-lane RRF weights. Uniform weights are what weighted-RRF work
#: (arXiv 2610.24341, 2610.30612) shows losing to tuned ones; values here
#: must come from tools/recall_eval.py on a held-out split, never a guess.
RRF_LANES = ("keyword", "vector", "exact", "title", "atoms", "graph")
_RRF_DEFAULT_WEIGHTS = {lane: 1.0 for lane in RRF_LANES}
_RRF_DEFAULT_K = 60


def _rrf_lane_weights() -> dict:
    """Per-lane fusion weights; NOUGEN_RRF_WEIGHTS="vector=1.5,title=2" overrides.

    Malformed or unknown entries are ignored, so a bad env value falls back to
    the defaults instead of breaking recall."""
    weights = dict(_RRF_DEFAULT_WEIGHTS)
    for part in os.environ.get("NOUGEN_RRF_WEIGHTS", "").split(","):
        name, sep, raw = part.partition("=")
        name = name.strip().lower()
        if not sep or name not in weights:
            continue
        try:
            val = float(raw)
        except ValueError:
            continue
        if math.isfinite(val) and val >= 0:
            weights[name] = val
    return weights


# Measured on a production vault (2026-11-21): real vector-only matches 0.58-0.84,
# unrelated-topic neighbours 0.44-0.50, pure nonsense still reaches 0.55-0.59
# on a couple of noise-attractor shards. So vector-only hits need 0.55 when the
# query has lexical support elsewhere, and 0.65 when it has none at all.
_RECALL_MIN_SIM_DEFAULT = 0.55
_RECALL_MIN_SIM_ALONE_DEFAULT = 0.65


def _env_floor(name: str, default: float) -> Optional[float]:
    """Float floor from env; "off"/"none"/"" disables it (returns None)."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    if raw.strip().lower() in ("", "off", "none", "disabled"):
        return None
    try:
        return float(raw)
    except ValueError:
        logger.warning("%s=%r is not a number; using %s", name, raw, default)
        return default


def _recall_min_sim() -> Optional[float]:
    """Absolute vector-similarity floor for recall hits (NOUGEN_RECALL_MIN_SIM).

    "off"/"none"/"" disables the floor (legacy: always return the top hit)."""
    return _env_floor("NOUGEN_RECALL_MIN_SIM", _RECALL_MIN_SIM_DEFAULT)


def _recall_min_sim_alone(base: float) -> float:
    """Stricter floor when no candidate has lexical support (NOUGEN_RECALL_MIN_SIM_ALONE)."""
    v = _env_floor("NOUGEN_RECALL_MIN_SIM_ALONE", _RECALL_MIN_SIM_ALONE_DEFAULT)
    return base if v is None else max(v, base)


def _has_match_evidence(item: dict, min_sim: float, query_has_lexical: bool) -> bool:
    """True when a recall hit has an absolute signal, not just a relative rank."""
    if item.get("_lex_hit") or item.get("_lex_partial") or item.get("_title_exact") or item.get("_token_exact"):
        return True
    if "_vec_sim" not in item:
        # Never matched by the vector lane and no lexical hit: no evidence.
        return False
    sim = item["_vec_sim"]
    if sim is None:
        # Vector row with no cosine (a Go front older than the "sem" field):
        # unjudgeable. Keep it only when the query has an all-terms lexical
        # match, so pure nonsense cannot ride in on an unscored row.
        return query_has_lexical
    return sim >= min_sim


def _rrf_k() -> int:
    try:
        k = int(os.environ.get("NOUGEN_RRF_K", _RRF_DEFAULT_K))
    except ValueError:
        return _RRF_DEFAULT_K
    return k if k > 0 else _RRF_DEFAULT_K


def _title_retrieve(query: str, limit: int, domain_key: Optional[str], include_research: bool) -> list:
    """Exact-title lane. Known-item lookups (a title from a handle, a relay leg, a
    [HELD] line) lost to OR-retry filler and the recency prior: 1 in 5 eligible
    shards could not be found by their own title (recall_eval, 9/13/2026). This
    lane makes the exact-title shard a candidate; retrieve's tier sort puts it first."""
    qnorm = _norm_title(query)
    if len(qnorm) < 3:
        return []
    ing_clause, ing_params = _ingest_filter_sql("s", include_research)
    dom_clause = "" if domain_key in (None, "*") else "s.domain_key = ? AND "
    dom_params = () if domain_key in (None, "*") else (domain_key,)
    pattern = qnorm.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + ("%" if len(qnorm) >= 40 else "")

    def scan(i: int) -> list:
        rows: list = []
        conn = None
        try:
            if not get_db_path(i).exists():
                return rows
            conn = get_connection(i)
            for row in conn.execute(f"""
                    SELECT s.id, s.timestamp, s.title, s.content, s.event_type, s.utility_score,
                           s.embedding, s.tags, s.domain_key, s.density_score
                    FROM shards s WHERE {dom_clause}{ing_clause}s.title LIKE ? ESCAPE '\\'
                    ORDER BY s.id DESC LIMIT ?""", (*dom_params, *ing_params, pattern, limit)):
                item = hydrate(dict(row))
                if _title_hit(qnorm, item.get("title")):
                    item["_db_index"] = i
                    item["final_score"] = 1.0
                    rows.append(item)
        except (sqlite3.DatabaseError, OSError) as exc:
            _note_retrieval_db_failure(i, exc)
            logger.error("title lane: grid DB %s unreadable, skipping it: %s: %s", i, type(exc).__name__, exc)
        finally:  # get_connection opens a fresh handle per call; an unclosed one locks the file on Windows
            if conn is not None:
                conn.close()
        return rows

    out: list = []
    for _, scan_res in _run_db_scans(scan, EXACT_SCAN_LANE):
        if isinstance(scan_res, tuple):
            rows = scan_res[0]
        else:
            rows = scan_res
        if isinstance(rows, list):
            out.extend(rows)
        else:
            out.append(rows)
    return out[:limit]


def _normalize_iso(value) -> Optional[str]:
    """UTC ISO-8601 'Z' form of a timestamp, or None if it cannot be parsed."""
    if value is None or str(value).strip() == "":
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (ValueError, TypeError):
        logger.warning("unparseable timestamp %r ignored", value)
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _mark_expired(items: list, now: datetime) -> None:
    """Flag fused candidates whose ``valid_until`` has passed (Toujou: nou gen toujou, we still have it).

    One query per grid DB, like _learned_times. retrieve() sorts flagged items
    below every live candidate in the same title tier: a superseded fact stays
    findable but never outranks a current one. Tier ordering, not a score
    multiplier, because relevance is min-max normalized per query and a
    multiplier cannot guarantee the order on a small candidate pool.
    NOUGEN_VALIDITY_RANK=0 turns it off. A lookup failure leaves items
    unflagged: a derived signal must never break recall."""
    if os.environ.get("NOUGEN_VALIDITY_RANK", "1").strip().lower() in ("0", "false", "no", "off"):
        return
    by_db: dict = {}
    for it in items:
        if isinstance(it.get("_db_index"), int) and it.get("id") is not None:
            by_db.setdefault(it["_db_index"], []).append(it.get("id"))
    known: dict = {}
    for db, ids in by_db.items():
        conn = None
        try:
            conn = get_connection(db)
            marks = ",".join("?" * len(ids))
            for sid, until in conn.execute(
                    f"SELECT id, valid_until FROM shards WHERE valid_until IS NOT NULL AND id IN ({marks})", ids):
                known[(db, sid)] = until
        except (sqlite3.DatabaseError, OSError):
            continue
        finally:
            if conn is not None:
                conn.close()
    for it in items:
        norm = _normalize_iso(known.get((it.get("_db_index"), it.get("id"))) or it.get("valid_until"))
        if norm is None:
            continue
        it["valid_until"] = norm
        it["_expired"] = datetime.fromisoformat(norm.replace("Z", "+00:00")) < now


def build_link_indexes() -> int:
    """Build the replacement-link index on every DB that lacks it; returns how many
    now have it. Idempotent, one DB at a time, and a failure skips that DB."""
    from . import living_rank  # pylint: disable=import-outside-toplevel
    ready = 0
    for db in range(1, MAX_DB_COUNT + 1):
        conn = None
        try:
            if not get_db_path(db).exists():
                continue
            conn = get_connection(db)
            conn.execute(living_rank.LINK_INDEX_SQL)
            conn.commit()
            ready += 1
        except (sqlite3.DatabaseError, OSError) as exc:
            logger.warning("replacement-link index not built on DB %s: %s", db, exc)
        finally:
            if conn is not None:
                conn.close()
    return ready


def _fill_kind_and_validity(items: list) -> None:
    """Lanes select different columns: a vector-only row has no event_type and no
    lane returns valid_until, so a DECISION read as plain and an expired
    correction as live. One query per DB; a failure leaves rows as they were."""
    by_db: dict = {}
    for it in items:
        if isinstance(it.get("_db_index"), int) and isinstance(it.get("id"), int):
            by_db.setdefault(it["_db_index"], {})[it["id"]] = it
    for db, rows in by_db.items():
        conn = None
        try:
            conn = get_connection(db)
            marks = ",".join("?" * len(rows))
            for sid, kind, until in conn.execute(
                    f"SELECT id, event_type, valid_until FROM shards WHERE id IN ({marks})", list(rows)):
                rows[sid]["event_type"] = rows[sid].get("event_type") or kind
                if until:
                    rows[sid]["valid_until"] = until
        except (sqlite3.DatabaseError, OSError) as exc:
            logger.debug("kind and validity lookup skipped on DB %s: %s", db, exc)
        finally:
            if conn is not None:
                conn.close()


def _add_replacements(items: list, in_bounds, same_domain: bool, lead: bool, include_research: bool,
                      clock: datetime) -> None:
    """Resolve replacement links for the fused candidates, appending any missing
    replacement in place. The caller's filters and an explicit domain bind a
    replacement exactly as they bind a match. A lookup failure leaves the
    candidates as they were: a derived signal must never break recall.

    ``clock`` is the time the question is asked about, so a replacement that was
    valid then counts then. Kinds held out of default recall (bulk research) never
    replace agent memory unless the caller opted in to them."""
    from . import living_rank  # pylint: disable=import-outside-toplevel
    if not items:
        return
    held_out = set() if include_research else set(bulk_ingest_event_types())
    links: dict = {}
    node = _capture_machine()
    for db in range(1, MAX_DB_COUNT + 1):
        conn = None
        try:
            if not get_db_path(db).exists():
                continue
            conn = get_connection(db)
            # INDEXED BY: without the index this is a full scan, so skip instead.
            for row in conn.execute(f"SELECT id, title, tags FROM shards INDEXED BY {living_rank.LINK_INDEX} "
                                    f"WHERE {living_rank.LINK_PREDICATE}"):
                for target, whole, pinned in living_rank.links_in(dict(row), node):
                    links.setdefault(target, []).append(((db, row["id"]), whole, pinned))
        except (sqlite3.DatabaseError, OSError) as exc:
            logger.debug("replacement links skipped on DB %s: %s", db, exc)
        finally:
            if conn is not None:
                conn.close()
    if not links:
        return

    def load(key):
        conn = None
        try:
            conn = get_connection(key[0])
            row = conn.execute("SELECT * FROM shards WHERE id = ?", (key[1],)).fetchone()
        except (sqlite3.DatabaseError, OSError):
            return None
        finally:
            if conn is not None:
                conn.close()
        if row is None:
            return None
        item = hydrate(dict(row))
        item.pop("embedding", None)  # raw bytes: no use here, and a hit must stay JSON-safe
        item["_db_index"] = key[0]
        return item

    neighbour_cache: dict = {}

    def neighbours(key):
        if key not in neighbour_cache:
            conn = None
            try:
                conn = get_connection(key[0])
                neighbour_cache[key] = [dict(r) for r in conn.execute(
                    "SELECT id, title, content FROM shards WHERE id BETWEEN ? AND ?",
                    (key[1] - living_rank.CONTROL_SPAN, key[1] + living_rank.CONTROL_SPAN))]
            except (sqlite3.DatabaseError, OSError):
                neighbour_cache[key] = []
            finally:
                if conn is not None:
                    conn.close()
        return neighbour_cache[key]

    def admissible(new: dict, old: dict) -> bool:
        if same_domain and new.get("domain_key") != old.get("domain_key"):
            return False
        return bool(in_bounds([new]))

    def may_replace(new: dict) -> bool:
        return str(new.get("event_type") or "").upper() not in held_out

    try:
        items.extend(living_rank.resolve(items, links, load, admissible, clock, lead,
                                         neighbours, may_replace))
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("replacement links skipped: %s: %s", type(exc).__name__, exc)


def _learned_times(items: list) -> dict:
    """(db, id) -> learned_utc for fused candidates, one query per DB."""
    by_db: dict = {}
    for it in items:
        if isinstance(it.get("_db_index"), int):
            by_db.setdefault(it["_db_index"], []).append(it.get("id"))
    out = {}
    for db, ids in by_db.items():
        conn = None
        try:
            conn = get_connection(db)
            marks = ",".join("?" * len(ids))
            for sid, learned in conn.execute(f"SELECT id, learned_utc FROM shards WHERE id IN ({marks})", ids):
                out[(db, sid)] = learned
        except (sqlite3.DatabaseError, OSError):
            continue
        finally:
            if conn is not None:
                conn.close()
    return out


def _apply_filters(items: list, scope: Optional[dict] = None, as_of: Optional[str] = None,
                   event_after: Optional[str] = None, event_before: Optional[str] = None) -> list:
    """Scope + bi-temporal filters over fused candidates (EverOS orthogonal
    retrieval, memmesh bi-temporal). Scope comes from existing tags
    (via:<agent>/<user>, machine:<host>) plus domain_key as project, so every
    shard is filterable, distilled or not. as_of = what this node had LEARNED by
    then; event_* = when the thing itself happened. Unknown times never pass."""
    from . import distill  # pylint: disable=import-outside-toplevel
    out = items
    if scope:
        out = [it for it in out if distill.scope_matches(it, scope)]
    if as_of:
        cut = _to_dt(as_of, end_of_day=True)
        learned = _learned_times(out)
        out = [it for it in out
               if (t := _to_dt(learned.get((it.get("_db_index"), it.get("id"))) or it.get("timestamp")))
               and cut and t <= cut]
    if event_after:
        lo = _to_dt(event_after)
        out = [it for it in out if (t := _to_dt(it.get("timestamp"))) and lo and t >= lo]
    if event_before:
        hi = _to_dt(event_before, end_of_day=True)
        out = [it for it in out if (t := _to_dt(it.get("timestamp"))) and hi and t <= hi]
    return out


def retrieve(query: str, limit: int = 3, query_embedding: Optional[List[float]] = None,
             domain_key: Optional[str] = None, include_research: bool = False,
             scope: Optional[dict] = None, as_of: Optional[str] = None,
             event_after: Optional[str] = None, event_before: Optional[str] = None) -> list:
    """
    Advanced Retrieval (Module 21): Runs both keyword (FTS/LIKE) and vector (semantic)
    searches in parallel lanes and merges them using Reciprocal Rank Fusion (RRF).
    When NOUGEN_RERANK=1, a cross-encoder reranks the top RRF candidates (Stage 2).
    """
    import concurrent.futures
    from . import living_rank  # pylint: disable=import-outside-toplevel

    guard = recall_memory_guard_enabled()
    if guard:
        limit = bound_search_limit(limit)

    if FAST_LOCAL.get():
        # Same global-domain keyword sweep the app uses as its own fallback (app.py search()).
        return _keyword_retrieve(query, limit, None, domain_key or "*", include_research)[:limit]

    # Ensure all existing shard databases are schema-upgraded to the current
    # version before querying. Per-DB guard for the same reason as the fan-outs
    # below: Path.exists() RAISES on EACCES (only ENOENT/ENOTDIR return False)
    # and init_db opens the file, so one unreadable DB here would abort recall
    # before a single query ran -- upstream of every handler that exists to
    # prevent exactly that.
    for i in range(1, MAX_DB_COUNT + 1):
        try:
            if get_db_path(i).exists():
                init_db(i)
        except (sqlite3.DatabaseError, OSError) as exc:
            _note_retrieval_db_failure(i, exc)
            logger.error("grid DB %s unreadable during schema upgrade, skipping it: %s: %s",
                         i, type(exc).__name__, exc)
            continue

    # An explicit domain_key is a caller's deliberate scope and stays exclusive
    # (see test_domain_isolation_capture_and_retrieve). A domain resolved
    # implicitly from the process CWD is an accident of where the reader happens
    # to run, so it may only BOOST ranking, never GATE recall -- otherwise
    # shards written under another CWD-domain stay permanently invisible
    # whenever the scoped pass returns anything at all.
    explicit_domain = bool(domain_key)
    if not domain_key:
        domain_key = resolve_domain_from_path()
        
    if query_embedding is not None:
        arr = np.array(query_embedding, dtype=np.float32)
        norm = np.linalg.norm(arr)
        if norm > 0:
            query_embedding = arr / norm
    elif _query_embed_enabled():
        # No caller in the MCP/app path ever passed a query embedding, which
        # left the vector lane permanently dark (see _embed_query). Compute one
        # here, best-effort, so semantic recall works for every entry point.
        query_embedding = _embed_query(query)

    filtering = bool(scope or as_of or event_after or event_before)
    # Filters run after fusion, so over-fetch while they are on or they starve recall.
    candidate_limit = max(limit * 2, 20) * (5 if filtering else 1)
    if guard:
        candidate_limit = min(candidate_limit, bound_search_limit(10**9) * 4)
    use_distill = os.environ.get("NOUGEN_DISTILL_LANES", "1").strip().lower() not in ("0", "false", "no", "off")

    def run_parallel_retrieval(active_domain: str) -> list:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            future_keyword = executor.submit(
                copy_context().run, _keyword_retrieve, query, candidate_limit,
                query_embedding, active_domain, include_research
            )
            future_vector = executor.submit(
                copy_context().run, _vector_retrieve, query_embedding,
                candidate_limit, active_domain, include_research
            )
            
            keyword_results = future_keyword.result()
            vector_results = future_vector.result()
        # Absolute-match evidence survives fusion (RRF fills missing keys):
        # a lexical lane hit is a real match; vector rows carry _vec_sim.
        # An all-terms match is full evidence (_lex_hit). A ranked-OR retry hit
        # really contains a query token, and a fuzzy hit shares character
        # trigrams with it, so both keep themselves (_lex_partial), but neither
        # vouches for vector-only neighbours: those then need the stricter
        # NOUGEN_RECALL_MIN_SIM_ALONE floor.
        for it in keyword_results:
            partial = it.get("_or_retry") or it.get("_fuzzy")
            it["_lex_partial" if partial else "_lex_hit"] = True

        lanes = [keyword_results, vector_results]
        exact_token_results = [item for item in keyword_results
                               if _has_exact_query_tokens(query, item)]
        w = _rrf_lane_weights()
        lane_weights = [w["keyword"], w["vector"]]
        if exact_token_results:
            # Literal all-token hits get an independent RRF vote. This prevents
            # semantic neighbours from displacing exact IDs while preserving
            # positional fusion within the keyword and vector lanes.
            lanes.append(exact_token_results)
            lane_weights.append(w["exact"])
        if _title_lane_enabled():
            title_results = _title_retrieve(query, candidate_limit, active_domain, include_research)
            for it in title_results:
                it["_lex_hit"] = True
            lanes.append(title_results)
            lane_weights.append(w["title"])
        if use_distill:
            # Sidecar lanes (atoms FTS + entity graph) join the fusion only once a
            # distillation sidecar exists; before that this is a cheap stat().
            try:
                from . import distill  # pylint: disable=import-outside-toplevel
                if distill.available():
                    # The atoms lane is FTS over distilled facts: a real token
                    # match, so partial evidence. The entity-graph lane matches
                    # loosely and is not evidence; its rows must clear the floor.
                    atoms = distill.atoms_lane(query, candidate_limit, include_research, active_domain)
                    for it in atoms or []:
                        it["_lex_partial"] = True
                    lanes.append(atoms)
                    lane_weights.append(w["atoms"])
                    lanes.append(distill.graph_lane(query, candidate_limit, include_research, active_domain))
                    lane_weights.append(w["graph"])
            except Exception as exc:  # a derived index must never break recall
                logger.warning("distill lanes skipped: %s: %s", type(exc).__name__, exc)
        return reciprocal_rank_fusion(lanes, k=_rrf_k(), weights=lane_weights)

    if domain_key != "*" and not explicit_domain:
        # Implicit CWD-domain: scoped-plus-global fusion, not scoped-else-
        # global. Always run the whole-brain pass and merge, multiplying
        # scoped (in-domain) scores by a domain-affinity boost so local
        # context still ranks first on ties but can no longer mask
        # near-exact matches that live under another writer's CWD-domain.
        # The two passes are independent, so they run CONCURRENTLY - the
        # serial version doubled recall latency on every implicit-domain call.
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            future_scoped = executor.submit(copy_context().run, run_parallel_retrieval, domain_key)
            future_whole = executor.submit(copy_context().run, run_parallel_retrieval, "*")
            all_results = future_scoped.result()
            whole_brain = future_whole.result()
    else:
        all_results = run_parallel_retrieval(domain_key)
        whole_brain = None
        if domain_key != "*" and not all_results:
            # Fallback: if the deliberately-scoped pass found nothing, sweep the
            # ENTIRE brain (all domain_keys). Without this, recall stays siloed
            # to one bucket (e.g. 'global' = <2% of shards) and misses the rest.
            all_results = run_parallel_retrieval("*")

    if whole_brain is not None:
            boost = _domain_affinity_boost()
            fused: dict = {}
            for item in whole_brain:
                fused[(item.get("_db_index", 0), item.get("id", 0))] = item
            for item in all_results:
                key = (item.get("_db_index", 0), item.get("id", 0))
                boosted = item.get("final_score", 0.0) * boost
                prior = fused.get(key)
                if prior is None or boosted > prior.get("final_score", 0.0):
                    item["final_score"] = boosted
                    fused[key] = item
            all_results = sorted(fused.values(),
                                 key=lambda x: (-x.get("final_score", 0.0),
                                                x.get("_db_index", 0),
                                                x.get("id", 0)))

    def in_bounds(rows: list) -> list:
        return _apply_filters(rows, scope, as_of, event_after, event_before) if filtering else rows

    all_results = in_bounds(all_results)

    # What stopped being true: find shards a newer one replaces, and bring in the
    # replacement when only the old wording matched the question.
    wants_history = living_rank.asks_for_history(query)
    # An as-of question is judged by the clock it asks about, not by today's.
    asked_at = (_to_dt(as_of, end_of_day=True) if as_of else None) or datetime.now(timezone.utc)
    if any(living_rank.on(part) for part in ("supersession", "fade", "length")):
        _fill_kind_and_validity(all_results)
    if living_rank.on("supersession"):
        _add_replacements(all_results, in_bounds, explicit_domain and domain_key != "*", not wants_history,
                          include_research, asked_at)

    # Stage 2: cross-encoder rerank the top RRF candidates (no-op unless enabled).
    if RERANK_ENABLED:
        all_results = rerank(query, all_results[:RERANK_CANDIDATES], len(all_results))

    # Tripartite Utility Score & Eviction policy
    # Formula: U = (w_r * relevance) * (e^(-lambda * delta_t)) * density_score
    # (No random epsilon: jitter made identical queries return different rankings
    # run-to-run. Python's sort is stable, so true ties keep a deterministic order.)
    scored_results = []
    
    # Normalize relevance scores to a consistent [0.1, 1.0] scale to prevent scale mismatch
    # between RRF rank-based scores (max 0.016) and cross-encoder scores (max 1.0).
    raw_relevances = [item.get("rerank_score", item.get("final_score", 0.5)) for item in all_results]
    max_rel = max(raw_relevances) if raw_relevances else 1.0
    min_rel = min(raw_relevances) if raw_relevances else 0.0
    rel_span = max_rel - min_rel

    # One reference clock for the whole scoring pass (see _temporal_decay).
    score_now = datetime.now(timezone.utc)
    _mark_expired(all_results, asked_at)
    densities = sorted(float(d) for it in all_results if (d := it.get("density_score")) is not None)
    typical_density = densities[len(densities) // 2] if densities else 1.0
    # A cross-encoder score already is a match strength; do not second-guess it.
    strengths = (living_rank.match_strengths(all_results, query, _recall_min_sim() or 0.0)
                 if living_rank.on("match") and not RERANK_ENABLED else [1.0] * len(all_results))
    for item, strength in zip(all_results, strengths):
        raw_rel = item.get("rerank_score", item.get("final_score", 0.5))
        if min_rel >= 0 and max_rel > 0:
            # Ratio-to-max preserves relative proximity for non-negative RRF/rerank scores
            # so a small rank gap cannot stretch into a 10x cliff and evict older shards
            # (relevance=0.1 * decay=0.1 * density<1.0 < 0.01).
            relevance = 0.1 + 0.9 * (raw_rel / max_rel) * strength
        elif rel_span > 0:
            relevance = 0.1 + 0.9 * ((raw_rel - min_rel) / rel_span)
        else:
            relevance = 1.0 if raw_rel > 0 else 0.5

        if living_rank.on("fade"):
            decay = 1.0 if wants_history else living_rank.fade(item, score_now)
        else:
            decay = _temporal_decay(item.get("timestamp"), score_now)
        density = float(item.get("density_score") if item.get("density_score") is not None else 1.0)

        # Elevated tripartite utility formulation:
        guard_len = (living_rank.length_guard(item, density, typical_density) if living_rank.on("length")
                     else max(0.25, density))
        u_shard = (1.0 * relevance) * decay * guard_len
        item["utility_score_tripartite"] = u_shard
        scored_results.append(item)
    
    # Sort candidates by the exact tripartite score; exact ties break by
    # (_db_index, id). Do not round: decay rescales every score by one shared
    # factor, so exact order is stable as the clock advances, but a fixed decimal
    # grid slides between near-tied shards and flips them between calls.
    # Known-item tier: a shard whose title IS the query outranks everything else.
    # RRF flattens rank (k=60: #1 and #20 differ by <30%) and the decay x density
    # prior then let newer partial matches bury exact titles; the tier restores
    # the one signal that is unambiguous. Within a tier the tripartite order holds.
    qnorm = _norm_title(query) if _title_lane_enabled() else ""
    for item in scored_results:
        # Rescued ingest rows fill empty slots only; they never take the
        # exact-title tier above filtered memory hits.
        item["_title_exact"] = (not item.get("_ingest_rescue")) and _title_hit(qnorm, item.get("title"))
    # Exact-token tier: an identifier-shaped query (one token, 6+ chars, has a digit:
    # a video id, a PR/commit id, a request id) that appears verbatim in a shard's
    # title or body ranks with the known-item tier. Vector neighbours of an opaque id
    # are noise, and the shard that actually contains it was being dropped by fusion
    # (relay 20261014T154801Z item 3). Natural-language queries never qualify.
    qtok = (query or "").strip()
    token_mode = _id_like_token(query)
    for item in scored_results:
        item["_token_exact"] = bool(
            token_mode and (qtok in str(item.get("title") or "") or qtok in str(item.get("content") or "")))
    gate_replaced = living_rank.on("supersession") and not wants_history
    if gate_replaced:
        living_rank.settle(scored_results, "utility_score_tripartite")
    scored_results.sort(
        key=lambda x: (not (x["_title_exact"] or x["_token_exact"]), bool(x.get("_expired")),
                       -x["utility_score_tripartite"], x.get("_db_index", 0), x.get("id", 0)))
    
    # Dynamic Thresholding / Drop bottom 50% if we have many candidates
    if scored_results:
        # Absolute relevance floor. Relevance above is min-max normalised inside
        # the candidate set, so the best of an all-noise set always scored 1.0 and
        # a gibberish query still returned the newest dense shards. Keep a hit only
        # with real evidence: a lexical lane match, an exact title/token, or a
        # vector cosine >= NOUGEN_RECALL_MIN_SIM. No evidence -> empty result.
        # Applied BEFORE the bottom-half truncation: rejected noise must not use up
        # the slots a genuine match needs (limit=1 with four dense weak rows ahead
        # of a 0.90 cosine match returned [] otherwise).
        min_sim = _recall_min_sim()
        candidates = scored_results
        if min_sim is not None:
            lexical = any(it.get("_lex_hit") or it.get("_title_exact") or it.get("_token_exact")
                          for it in scored_results)
            floor = min_sim if lexical else _recall_min_sim_alone(min_sim)
            candidates = [it for it in scored_results if _has_match_evidence(it, floor, lexical)]
        if gate_replaced:
            candidates = living_rank.drop_replaced(candidates)
        if len(candidates) > limit:
            cutoff = len(candidates) // 2
            surviving = candidates[:max(limit, cutoff)]
        else:
            surviving = candidates
        # Filter anything below dynamic threshold (e.g. 0.01)
        surviving = [it for it in surviving if it["utility_score_tripartite"] >= 0.01 or it["_title_exact"] or it.get("_token_exact")]
        if min_sim is None and not surviving:
            # Floor disabled: legacy behaviour, never return empty.
            surviving = [scored_results[0]]
    else:
        surviving = []
        
    if living_rank.on("federation"):
        # The order below is for the reader; this one is the ranking. It leaves the
        # node with the row and tells a merge downstream to keep this order, so with
        # the part switched off it is absent and every merge ranks as it used to.
        for place, item in enumerate(surviving):
            item["_rank"] = place
    # Lost in the Middle Mitigation (interleave)
    reordered = lost_in_the_middle_reorder(surviving[:limit])
    return reordered


def hydrate(item: Optional[dict]) -> Optional[dict]:
    """Decrypt an encrypted shard body on the way out of the DB.

    Applied at every row->dict boundary so callers never have to know whether a
    shard was stored private. Plaintext passes straight through, which keeps a
    mixed corpus working. If the key is unavailable (wrong Windows profile, no
    recovery key set) the row is returned with a placeholder body rather than
    raising: one unreadable shard must not take down a whole recall.
    """
    if not item:
        return item
    body = item.get("content")
    if not isinstance(body, str):
        return item
    try:
        from . import private_vault as _pv  # pylint: disable=import-outside-toplevel
        if _pv.is_encrypted(body):
            item["content"] = _pv.decrypt_text(body)
    except Exception as exc:  # key missing or tampered ciphertext
        item["content"] = f"[encrypted shard -- unavailable: {type(exc).__name__}]"
    return item


def get_shard_by_id(shard_id: int, db_index: int):
    """Retrieves a specific shard by ID from a specific DB index."""
    if not get_db_path(db_index).exists(): return None
    conn = get_connection(db_index)
    try:
        row = conn.execute("SELECT * FROM shards WHERE id = ?", (shard_id,)).fetchone()
        if not row:
            return None
        item = hydrate(dict(row))
        item["__db_index__"] = db_index
        return item
    finally:
        conn.close()


def get_shard_by_hash(file_hash: str, allow_prefix: bool = True) -> Optional[dict]:
    """Retrieves a specific shard by its content-addressed file_hash.

    Supports:
      - Exact 32-char hex MD5: O(1) indexed probe via dedup_index.db, fallback to cluster DBs.
      - Unique prefix (>= 8 hex chars): range probe against dedup_index.db. Returns if exactly 1 match.
      - Returns hydrated shard dict with '__db_index__' injected, or None if not found or ambiguous.
    """
    clean_hash = file_hash.strip().lower()
    if clean_hash.startswith("sha:"):
        clean_hash = clean_hash[4:].strip()

    if not clean_hash or len(clean_hash) < 8:
        return None

    target_hash = clean_hash
    target_db = None

    # 1. Probe dedup_index.db first (fast O(1) B-tree lookup across 200k+ shards)
    try:
        dedup_conn = _get_dedup_connection()
        try:
            if len(clean_hash) == 32:
                row = dedup_conn.execute(
                    "SELECT file_hash, db_index FROM hashes WHERE file_hash = ?",
                    (clean_hash,)
                ).fetchone()
                if row:
                    target_hash, target_db = row[0], row[1]
            elif allow_prefix and len(clean_hash) >= 8:
                try:
                    next_char = chr(ord(clean_hash[-1]) + 1)
                    upper_bound = clean_hash[:-1] + next_char
                    matches = dedup_conn.execute(
                        "SELECT file_hash, db_index FROM hashes WHERE file_hash >= ? AND file_hash < ? LIMIT 2",
                        (clean_hash, upper_bound)
                    ).fetchall()
                except Exception:
                    matches = dedup_conn.execute(
                        "SELECT file_hash, db_index FROM hashes WHERE file_hash LIKE ? LIMIT 2",
                        (f"{clean_hash}%",)
                    ).fetchall()
                if len(matches) == 1:
                    target_hash, target_db = matches[0][0], matches[0][1]
                elif len(matches) > 1:
                    logger.warning("prefix %s is ambiguous (multiple matches in dedup index)", clean_hash)
                    return None
        finally:
            dedup_conn.close()
    except Exception as exc:
        logger.debug("dedup index lookup failed for %s: %s", clean_hash, exc)

    # 2. If target_db identified, retrieve directly
    if target_db is not None:
        if get_db_path(target_db).exists():
            conn = get_connection(target_db)
            try:
                row = conn.execute("SELECT * FROM shards WHERE file_hash = ?", (target_hash,)).fetchone()
                if row:
                    item = hydrate(dict(row))
                    item["__db_index__"] = target_db
                    return item
            finally:
                conn.close()

    # 3. Fallback: exact lookup across cluster DBs if dedup index missed
    if len(clean_hash) == 32:
        for i in range(1, MAX_DB_COUNT + 1):
            try:
                if not get_db_path(i).exists():
                    continue
                conn = get_connection(i)
                try:
                    row = conn.execute("SELECT * FROM shards WHERE file_hash = ?", (clean_hash,)).fetchone()
                    if row:
                        item = hydrate(dict(row))
                        item["__db_index__"] = i
                        return item
                finally:
                    conn.close()
            except Exception:
                continue

    return None


def locate_shard(shard_id: int) -> List[int]:
    """Returns every cluster DB index holding a shard with this id.

    Ids are per-DB AUTOINCREMENT, so an id is only unique together with its
    database. A caller that wants to mutate a shard must resolve the ambiguity
    before writing, not after — see mark_shard's db_index parameter.
    """
    found = []
    for i in range(1, MAX_DB_COUNT + 1):
        # The existence probe belongs INSIDE the guard too. Path.exists() returns
        # False only for ENOENT/ENOTDIR; on EACCES/EPERM it RAISES. An
        # ACL-locked DB file would therefore escape the handler below and kill
        # the whole fan-out - the same failure the handler exists to stop,
        # through a different door, two lines earlier.
        #
        # (PowerShell's Test-Path has the opposite bug: it RETURNS $false on
        #  UnauthorizedAccessException, so "not allowed to look" reads as "not
        #  there". Python raising here is the better default - it just has to be
        #  caught rather than left outside the try.)
        conn = None
        try:
            if not get_db_path(i).exists():
                continue
            conn = get_connection(i)
            if conn.execute("SELECT 1 FROM shards WHERE id = ?", (shard_id,)).fetchone():
                found.append(i)
        except sqlite3.Error:
            continue
        except (sqlite3.DatabaseError, OSError) as exc:
            _note_retrieval_db_failure(i, exc)
            # ONE bad DB must not zero out the whole federated read. The try
            # around the FTS SQL below catches only sqlite3.OperationalError,
            # but a corrupt file raises sqlite3.DatabaseError ("database disk
            # image is malformed") -- its PARENT class, so that except never
            # matched. With no except on this loop, the error escaped the
            # for-loop entirely and every ranked read returned empty while the
            # other 8 DBs sat there healthy and unread.
            #
            # 2026-08-29: that is exactly what shipped. shards_coverage showed
            # databases_errored [{index:5, malformed}], and recall AND search
            # both returned 0 against a six-figure vault while shards_window --
            # which filters on timestamp and never touches this path -- happily
            # returned rows. Health said up the whole time.
            #
            # Degrade per DB: record it, skip it, keep scanning. A partial
            # answer from 8 DBs is worth infinitely more than a false empty,
            # and the log line names the index so the corrupt file is findable
            # instead of silently swallowed.
            logger.error("grid DB %s unreadable during scan, skipping it: %s: %s",
                         i, type(exc).__name__, exc)
            try:
                from . import history  # pylint: disable=import-outside-toplevel
                history.log_event(0, i, "DB_DEGRADED",
                                  metadata={"error": f"{type(exc).__name__}: {exc}"})
            except Exception:  # pylint: disable=broad-except
                pass
            continue
        finally:
            if conn is not None:
                conn.close()
    return found


def get_shard_title(shard_id: int, db_index: int) -> Optional[str]:
    """Title of one shard, for disambiguating an id that spans several DBs."""
    if not get_db_path(db_index).exists():
        return None
    conn = get_connection(db_index)
    try:
        row = conn.execute("SELECT title FROM shards WHERE id = ?", (shard_id,)).fetchone()
        return row["title"] if row else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def mark_shard(shard_id: int, worked: bool, db_index: Optional[int] = None):
    """Updates the usefulness prior (utility_score) from outcome evidence (helpful / not).

    Shard ids are per-DB AUTOINCREMENT, so the same id exists in several of the
    9 cluster DBs. Pass db_index (a recall result's _db_index) to target the exact
    shard; without it we fall back to the first id match across the grid, which is
    ambiguous once ids collide and can update the wrong shard.
    """
    indices = [db_index] if db_index is not None else range(1, MAX_DB_COUNT + 1)
    for i in indices:
        # The existence probe belongs INSIDE the guard too. Path.exists() returns
        # False only for ENOENT/ENOTDIR; on EACCES/EPERM it RAISES. An
        # ACL-locked DB file would therefore escape the handler below and kill
        # the whole fan-out - the same failure the handler exists to stop,
        # through a different door, two lines earlier.
        #
        # (PowerShell's Test-Path has the opposite bug: it RETURNS $false on
        #  UnauthorizedAccessException, so "not allowed to look" reads as "not
        #  there". Python raising here is the better default - it just has to be
        #  caught rather than left outside the try.)
        conn = None
        try:
            if not get_db_path(i).exists():
                continue
            conn = get_connection(i)
            row = conn.execute("SELECT id, utility_score FROM shards WHERE id = ?", (shard_id,)).fetchone()
            if row:
                old_score = row["utility_score"]
                val = 1.0 if worked else -0.5
                new_score = old_score + val
                conn.execute("UPDATE shards SET utility_score = ? WHERE id = ?", (new_score, shard_id))
                conn.commit()
            else:
                continue
        except (sqlite3.DatabaseError, OSError) as exc:
            _note_retrieval_db_failure(i, exc)
            # Found by tests/test_grid_fanout_guard_invariant.py after TWO
            # careful human reads of this file missed it. It got the
            # open-inside-the-try placement in the first sweep but never the
            # handler, so a corrupt DB still aborted the walk and every later
            # index went unchecked -- silently reporting "shard not found".
            logger.error("grid DB %s unreadable while marking shard %s, skipping it: %s: %s",
                         i, shard_id, type(exc).__name__, exc)
            continue
        finally:
            if conn is not None:
                conn.close()

        # Log UTILITY_CHANGE event
        from . import history # pylint: disable=import-outside-toplevel
        history.log_event(shard_id, i, "UTILITY_CHANGE", old_score=old_score, new_score=new_score)

        return True
    return False


DECAY_STOP = 0.01


def decay_utility_scores(factor: float = 0.95):
    """
    Module 19: Stabilize Reasoning.
    Applies a decay factor to all utility scores to prevent stale dominance.
    """
    for i in range(1, MAX_DB_COUNT + 1):
        # The existence probe belongs INSIDE the guard too. Path.exists() returns
        # False only for ENOENT/ENOTDIR; on EACCES/EPERM it RAISES. An
        # ACL-locked DB file would therefore escape the handler below and kill
        # the whole fan-out - the same failure the handler exists to stop,
        # through a different door, two lines earlier.
        #
        # (PowerShell's Test-Path has the opposite bug: it RETURNS $false on
        #  UnauthorizedAccessException, so "not allowed to look" reads as "not
        #  there". Python raising here is the better default - it just has to be
        #  caught rather than left outside the try.)
        conn = None
        try:
            if not get_db_path(i).exists():
                continue
            # get_connection() does not run init_db(), so without this a database
            # still carrying the old unscoped shards_au trigger stays on it and
            # this UPDATE re-indexes every row (the 10/1 dream-wake timeout).
            # init_db() is idempotent and guarded per process.
            init_db(i)
            conn = get_connection(i)
            # Stop well above living_rank.SUPPRESSED, or years of decay would read as "forgotten".
            conn.execute("UPDATE shards SET utility_score = utility_score * ? WHERE utility_score > ?",
                         (factor, DECAY_STOP))
            conn.commit()
        except (sqlite3.DatabaseError, OSError) as exc:
            _note_retrieval_db_failure(i, exc)
            # ONE bad DB must not zero out the whole federated read. The try
            # around the FTS SQL below catches only sqlite3.OperationalError,
            # but a corrupt file raises sqlite3.DatabaseError ("database disk
            # image is malformed") -- its PARENT class, so that except never
            # matched. With no except on this loop, the error escaped the
            # for-loop entirely and every ranked read returned empty while the
            # other 8 DBs sat there healthy and unread.
            #
            # 2026-08-29: that is exactly what shipped. shards_coverage showed
            # databases_errored [{index:5, malformed}], and recall AND search
            # both returned 0 against a six-figure vault while shards_window --
            # which filters on timestamp and never touches this path -- happily
            # returned rows. Health said up the whole time.
            #
            # Degrade per DB: record it, skip it, keep scanning. A partial
            # answer from 8 DBs is worth infinitely more than a false empty,
            # and the log line names the index so the corrupt file is findable
            # instead of silently swallowed.
            logger.error("grid DB %s unreadable during scan, skipping it: %s: %s",
                         i, type(exc).__name__, exc)
            try:
                from . import history  # pylint: disable=import-outside-toplevel
                history.log_event(0, i, "DB_DEGRADED",
                                  metadata={"error": f"{type(exc).__name__}: {exc}"})
            except Exception:  # pylint: disable=broad-except
                pass
            continue
        finally:
            if conn is not None:
                conn.close()
    return True


def format_shard_when(timestamp: Optional[str]) -> str:
    """
    Render a stored UTC ISO timestamp as local wall-clock time plus relative age,
    so recalled memories are grounded against *now* (e.g.
    '2026-06-12 04:28 PM EDT (2h ago)'). Returns 'unknown time' for missing or
    unparseable values (legacy shards predating the timestamp surfacing).
    """
    if not timestamp:
        return "unknown time"
    try:
        instant = parse_time(timestamp)
    except InvalidTimestampError:
        return "unknown time"
    if instant is None:
        return "unknown time"
    age = nougen_now().utc_dt - instant.utc_dt
    secs = age.total_seconds()
    if secs < 0:
        rel = "in the future?"
    elif secs < 3600:
        rel = f"{int(secs // 60)}m ago"
    elif secs < 86400:
        rel = f"{int(secs // 3600)}h ago"
    else:
        rel = f"{int(secs // 86400)}d ago"
    return f"{format_log_time(instant.utc_iso)} ({rel})"


def _approx_tokens(text: str) -> int:
    return (len(text) + 3) // 4


def compile_recall_packet(shards: list, token_budget: Optional[int] = None, strategy: str = "rank",
                          held: Optional[set] = None, included: Optional[list] = None) -> str:
    """Synthesis of retrieved experience into a coherent context packet (Module 18).

    token_budget (absorbed from mraza007/echovault, MIT): cap the packet at
    ~N tokens (chars/4). Shards arrive ranked, so records are kept in order
    until the next one would overflow; the first record is truncated rather
    than dropped. Omissions are stated in the packet, never silent. None keeps
    the old unbounded behaviour.
    """
    if not shards:
        mode = os.environ.get("NOUGEN_RECON_SWEEP_TRIGGER", "").strip().lower() or "low_confidence"
        if mode != "never":
            try:
                from .reconstruction import retrieval_angle_sweep  # pylint: disable=import-outside-toplevel
                retrieval_angle_sweep("", [])
            except Exception as exc:
                logger.warning("retrieval_angle_sweep failed on zero-hit recall: %s", exc)
        return "<!-- NO RELEVANT MEMORY RECALLED -->"
    output = ["=== NOUGENSHARDS RECALL PACKET [BAYESIAN SYNTHESIS] ==="]
    used = _approx_tokens(output[0])
    omitted = pre_omitted = 0
    if held:
        # cortex-app delta channel: a session never pays twice for tokens it holds.
        fresh = []
        for s in shards:
            if f"{s.get('id')}@{s.get('_db_index')}" in held:
                line = (f"[HELD] #{s.get('id')} (db {s.get('_db_index')}) "
                        f"{str(s.get('title', ''))[:80]}; already in your context")
                output.append(line)
                used += _approx_tokens(line)
            else:
                fresh.append(s)
        shards = fresh
    if strategy == "knapsack" and token_budget is not None and shards:
        # cortex-app knapsack: value by rank (lane scores are not comparable across
        # lanes), cost by tokens; keep the best value per token, then restore rank
        # order so the packet still reads best-first.
        costs = [_approx_tokens(f"{s.get('title', '')}{s.get('content', '')}") + 20 for s in shards]
        order = sorted(range(len(shards)), key=lambda i: -((1.0 / (i + 1) ** 0.5) / costs[i]))
        chosen, spent = set(), used
        for i in order:
            if spent + costs[i] <= token_budget:
                chosen.add(i)
                spent += costs[i]
        pre_omitted = len(shards) - len(chosen)
        shards = [s for i, s in enumerate(shards) if i in chosen]
    for n, s in enumerate(shards):
        if not isinstance(s, dict):
            continue
        if token_budget is not None and used >= token_budget:
            omitted = len(shards) - n
            break
        # Surface the source DB so callers can target this exact shard in the
        # 9-DB grid (mark_utility / link_shards / recall_related take db_index).
        db_idx = s.get("_db_index")
        db_tag = f" (db {db_idx})" if db_idx is not None else ""
        # Federated results come from external DBs and remote cloud nodes whose
        # records may be missing fields; degrade gracefully instead of crashing
        # the whole recall on one malformed shard.
        shard_id = s.get("id", "?")
        try:
            score = f"{float(s['final_score']):.2f}" if s.get("final_score") is not None else "n/a"
        except (TypeError, ValueError):
            score = "n/a"
        record = (f"--- RECORD #{shard_id}{db_tag} [Score: {score}] ---\n"
                  f"When: {format_shard_when(s.get('timestamp'))}\n"
                  f"Title: {s.get('title', '(untitled)')}\n{s.get('content', '')}\n")
        cost = _approx_tokens(record)
        if token_budget is not None and used + cost > token_budget:
            if n > 0:
                omitted = len(shards) - n
                break
            record = record[:max(0, (token_budget - used) * 4)] + " …[truncated to budget]\n"
            cost = token_budget - used
        output.append(record)
        used += cost
        if included is not None:
            included.append(f"{shard_id}@{db_idx}")
    omitted += pre_omitted
    if omitted:
        output.append(f"[BUDGET] {omitted} lower-ranked record(s) omitted at the "
                      f"{token_budget}-token budget; narrow the query or fetch by id.")
    # "Anghkooey" — "remember" (FROM). Spoken only when recall succeeds:
    # the engine's acknowledgment that a past life was actually surfaced.
    output.append("Anghkooey — NouGenShards remembers.")
    return "\n".join(output)


def retrieve_semantic_rules(query: str, limit: int = 5, domain_key: str = "global") -> List[dict]:
    """Retrieve top matching semantic rules using simple keyword containment matching."""
    words = [w.strip().lower() for w in query.split() if len(w.strip()) > 2]
    if not words:
        # Default to loading general rules if query is too generic or short
        words = ["rule", "system", "architecture"]
    
    rules = []
    for i in range(1, MAX_DB_COUNT + 1):
        # The existence probe belongs INSIDE the guard too. Path.exists() returns
        # False only for ENOENT/ENOTDIR; on EACCES/EPERM it RAISES. An
        # ACL-locked DB file would therefore escape the handler below and kill
        # the whole fan-out - the same failure the handler exists to stop,
        # through a different door, two lines earlier.
        #
        # (PowerShell's Test-Path has the opposite bug: it RETURNS $false on
        #  UnauthorizedAccessException, so "not allowed to look" reads as "not
        #  there". Python raising here is the better default - it just has to be
        #  caught rather than left outside the try.)
        conn = None
        try:
            if not get_db_path(i).exists():
                continue
            conn = get_connection(i)
            for word in words[:3]:
                cursor = conn.execute("""
                    SELECT id, subject, predicate, confidence_score, domain_key, updated_at, ? as _db_index
                    FROM semantic_knowledge
                    WHERE (domain_key = ? OR domain_key = 'global')
                      AND (subject LIKE ? OR predicate LIKE ?)
                    ORDER BY confidence_score DESC, id ASC
                    LIMIT ?
                """, (i, domain_key, f"%{word}%", f"%{word}%", limit))
                for row in cursor:
                    rules.append(dict(row))
        except sqlite3.OperationalError:
            pass
        except (sqlite3.DatabaseError, OSError) as exc:
            # ONE bad DB must not zero out the whole federated read. The try
            # around the FTS SQL below catches only sqlite3.OperationalError,
            # but a corrupt file raises sqlite3.DatabaseError ("database disk
            # image is malformed") -- its PARENT class, so that except never
            # matched. With no except on this loop, the error escaped the
            # for-loop entirely and every ranked read returned empty while the
            # other 8 DBs sat there healthy and unread.
            #
            # 2026-08-29: that is exactly what shipped. shards_coverage showed
            # databases_errored [{index:5, malformed}], and recall AND search
            # both returned 0 against a six-figure vault while shards_window --
            # which filters on timestamp and never touches this path -- happily
            # returned rows. Health said up the whole time.
            #
            # Degrade per DB: record it, skip it, keep scanning. A partial
            # answer from 8 DBs is worth infinitely more than a false empty,
            # and the log line names the index so the corrupt file is findable
            # instead of silently swallowed.
            logger.error("grid DB %s unreadable during scan, skipping it: %s: %s",
                         i, type(exc).__name__, exc)
            try:
                from . import history  # pylint: disable=import-outside-toplevel
                history.log_event(0, i, "DB_DEGRADED",
                                  metadata={"error": f"{type(exc).__name__}: {exc}"})
            except Exception:  # pylint: disable=broad-except
                pass
            continue
        finally:
            if conn is not None:
                conn.close()
            
    # Deduplicate
    seen = set()
    unique_rules = []
    for r in rules:
        key = (r["subject"].lower(), r["predicate"].lower())
        if key not in seen:
            seen.add(key)
            unique_rules.append(r)
    
    unique_rules.sort(key=lambda x: x["confidence_score"], reverse=True)
    return unique_rules[:limit]


def retrieve_dual_system(query: str, limit_semantic: int = 5, limit_episodic: int = 3,
                         domain_key: Optional[str] = None) -> dict:
    """Run dual-system query retrieving both semantic rules and episodic logs."""
    if not domain_key:
        domain_key = resolve_domain_from_path()
        
    semantic_rules = retrieve_semantic_rules(query, limit=limit_semantic, domain_key=domain_key)
    episodic_shards = retrieve(query, limit=limit_episodic, domain_key=domain_key)
    
    return {
        "semantic_rules": semantic_rules,
        "episodic_shards": episodic_shards
    }


def compile_recall_packet_dual(result: dict) -> str:
    """Compile both semantic invariants and episodic memories into a unified context packet."""
    semantic_rules = result.get("semantic_rules", [])
    episodic_shards = result.get("episodic_shards", [])
    
    if not semantic_rules and not episodic_shards:
        return "<!-- NO RELEVANT MEMORY RECALLED -->"
        
    output = ["=== NOUGENSHARDS DUAL-SYSTEM RECALL PACKET ==="]
    
    if semantic_rules:
        output.append("\n-- SYSTEM 2: SEMANTIC INVARIANTS (GLOBAL RULES) --")
        for r in semantic_rules:
            db_tag = f" (db {r['_db_index']})" if r.get('_db_index') else ""
            output.append(f"* [{r['subject']}] {r['predicate']} [Confidence: {r['confidence_score']:.1f}]{db_tag}")
            
    if episodic_shards:
        output.append("\n-- SYSTEM 1: EPISODIC STORAGE (RECENT CONTEXT) --")
        for s in episodic_shards:
            db_idx = s.get("_db_index")
            db_tag = f" (db {db_idx})" if db_idx is not None else ""
            output.append(f"--- RECORD #{s['id']}{db_tag} [Score: {s.get('utility_score_tripartite', 0.0):.2f}] ---")
            output.append(f"When: {format_shard_when(s.get('timestamp'))}")
            output.append(f"Title: {s['title']}\n{s['content']}\n")
            
    output.append("\nAnghkooey — NouGenShards remembers.")
    return "\n".join(output)


# --------------------------------------------------------------------------- search admission
# The node on :4444 grew from 169 MB to 2.36 GB and then listened without serving when every
# lane recalled at once (2026-11-15/16). /search has a soft limit (overflow is served from the
# fast local lane) but the overflow itself was unbounded and nothing reported the wedge.
# Everything here is behind NOUGEN_RECALL_MEMORY_GUARD=1 (off by default: behaviour unchanged).
# Knobs: NOUGEN_RECALL_MAX_INFLIGHT (8), NOUGEN_RECALL_MAX_WAITING (16), NOUGEN_RECALL_WAIT_S (2.0),
# NOUGEN_RECALL_STALL_S (60), NOUGEN_RECALL_MAX_LIMIT (250), NOUGEN_RO_CACHE_KB (64000).

def _search_env_num(name: str, default: float, minimum: float) -> float:
    """Float from the environment; a missing, empty, non-numeric, NaN, infinite or
    below-``minimum`` value gives ``default``."""
    val = os.environ.get(name)
    if val is None or val == "":
        return default
    try:
        f = float(val)
    except ValueError:
        return default
    if not math.isfinite(f) or f < minimum:
        return default
    return f


class SearchBusy(RuntimeError):
    """Raised at once when the search admission queue is full."""
    def __init__(self, retry_after: float, active: int, waiting: int):
        self.retry_after = retry_after
        self.active = active
        self.waiting = waiting
        super().__init__(
            f"search busy: {active} active, {waiting} waiting; retry after {retry_after:g}s")


class SearchAdmission:
    """Hard, process-wide cap on searches: ``max_active`` running, ``max_waiting`` queued
    for at most ``wait_s``; anything beyond that is refused at once with SearchBusy.
    ``stats()`` is what a watchdog reads to tell "listening but not serving"."""

    def __init__(self, max_active: int, max_waiting: int, wait_s: float, stall_s: float):
        self.max_active = max_active
        self.max_waiting = max_waiting
        self.wait_s = wait_s
        self.stall_s = stall_s
        self._cond = _threading.Condition()
        self._active = 0
        self._waiting = 0
        self._refused = 0
        self._completed = 0
        self._last_completed_monotonic = None
        self._start_times = {}
        self._next_token = 0
        self._local = _threading.local()

    def enter(self) -> None:
        deadline = time.monotonic() + (self.wait_s if self.wait_s > 0 else 0)
        with self._cond:
            if self._active < self.max_active:
                self._take_slot()
                return
            if self._waiting >= self.max_waiting:
                self._refused += 1
                raise SearchBusy(self.wait_s or 1.0, self._active, self._waiting)
            self._waiting += 1
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._cond.wait(timeout=remaining)
                    if self._active < self.max_active:
                        self._take_slot()
                        return
                self._refused += 1
                raise SearchBusy(self.wait_s or 1.0, self._active, self._waiting)
            finally:
                self._waiting -= 1

    def _take_slot(self):
        token = self._next_token
        self._next_token += 1
        self._start_times[token] = time.monotonic()
        self._active += 1
        if not hasattr(self._local, 'stack'):
            self._local.stack = []
        self._local.stack.append(token)

    def pop_token(self) -> Optional[int]:
        """Pop the current thread's admission token so another thread may release it."""
        stack = getattr(self._local, "stack", None)
        return stack.pop() if stack else None

    def leave(self, token: Optional[int] = None) -> None:
        if token is None:
            stack = getattr(self._local, "stack", None)
            token = stack.pop() if stack else None
        with self._cond:
            if token is None or token not in self._start_times:
                logger.warning("SearchAdmission.leave() called without matching enter()")
                return
            del self._start_times[token]
            self._active -= 1
            self._completed += 1
            self._last_completed_monotonic = time.monotonic()
            self._cond.notify()

    def stats(self) -> dict:
        with self._cond:
            now = time.monotonic()
            oldest_age = 0.0
            if self._start_times:
                oldest_start = min(self._start_times.values())
                oldest_age = now - oldest_start
            idle_s = None
            if self._last_completed_monotonic is not None:
                idle_s = now - self._last_completed_monotonic
            stalled = self._active > 0 and oldest_age > self.stall_s
            return {
                "max_active": self.max_active,
                "max_waiting": self.max_waiting,
                "active": self._active,
                "waiting": self._waiting,
                "refused": self._refused,
                "completed": self._completed,
                "oldest_active_age_s": round(oldest_age, 3),
                "idle_s": round(idle_s, 3) if idle_s is not None else None,
                "stall_s": self.stall_s,
                "stalled": stalled,
            }


_SEARCH_ADMISSION: Optional[SearchAdmission] = None
_SEARCH_ADMISSION_LOCK = _threading.Lock()
_SEARCH_ADMITTED: ContextVar[bool] = ContextVar("nougen_search_admitted", default=False)


def search_admission() -> SearchAdmission:
    global _SEARCH_ADMISSION
    with _SEARCH_ADMISSION_LOCK:
        if _SEARCH_ADMISSION is None:
            max_active = int(_search_env_num("NOUGEN_RECALL_MAX_INFLIGHT", 8, 1))
            max_waiting = int(_search_env_num("NOUGEN_RECALL_MAX_WAITING", 16, 0))
            wait_s = _search_env_num("NOUGEN_RECALL_WAIT_S", 2.0, 0)
            stall_s = _search_env_num("NOUGEN_RECALL_STALL_S", 60.0, 1)
            _SEARCH_ADMISSION = SearchAdmission(max_active, max_waiting, wait_s, stall_s)
        return _SEARCH_ADMISSION


def reset_search_admission() -> None:
    global _SEARCH_ADMISSION
    with _SEARCH_ADMISSION_LOCK:
        _SEARCH_ADMISSION = None


@contextlib.contextmanager
def admitted_search():
    """Hold one search slot for the block. Re-entrant through a ContextVar, so a nested
    retrieve or a lane thread started with copy_context() never takes a second slot."""
    if _SEARCH_ADMITTED.get() or not recall_memory_guard_enabled():
        yield
        return
    gate = search_admission()  # the same instance leaves, even if the singleton is reset meanwhile
    gate.enter()
    token = _SEARCH_ADMITTED.set(True)
    try:
        yield
    finally:
        _SEARCH_ADMITTED.reset(token)
        gate.leave()


def bound_search_limit(limit, default: int = 3) -> int:
    try:
        lim = int(limit)
    except (TypeError, ValueError):
        lim = default
    cap = int(_search_env_num("NOUGEN_RECALL_MAX_LIMIT", 250, 1))
    if lim < 1:
        lim = 1
    if lim > cap:
        lim = cap
    return lim


def recall_memory_guard_enabled() -> bool:
    """NOUGEN_RECALL_MEMORY_GUARD=1 turns the recall memory bounds on. Off by default."""
    val = os.environ.get("NOUGEN_RECALL_MEMORY_GUARD", "").strip().lower()
    return val in ("1", "true", "yes", "on")


def ro_cache_kb(default: int = 64000) -> int:
    """Read-connection page cache in KiB; NOUGEN_RO_CACHE_KB applies only with the guard on."""
    if not recall_memory_guard_enabled():
        return default
    return min(int(_search_env_num("NOUGEN_RO_CACHE_KB", default, 1000)), 1_000_000)


def process_rss_bytes() -> Optional[int]:
    """Resident set size of this process in bytes, or None. Never raises."""
    try:
        import psutil
        return psutil.Process().memory_info().rss
    except Exception:
        pass
    try:
        import resource  # absent on Windows
        import sys
        ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if sys.platform == "darwin":
            return ru
        return ru * 1024
    except Exception:
        return None


def process_private_bytes() -> Optional[int]:
    """Anonymous (non file-backed) memory this process holds, or None. Never raises.

    ``rss_bytes`` counts memory-mapped SQLite file pages, which are reclaimable
    and grow toward the on-disk size as the vault is read (measured on blade
    2026-12-01: rss swung 2.8 to 4.0 GB inside four minutes while private bytes
    moved 25 MB). A watchdog that restarts on rss restarts a healthy node.

    Windows: private bytes (psutil ``private``). Linux: ``RssAnon`` from
    /proc/self/status; USS is not used there because it counts a file mapped by
    one process as private. Elsewhere (macOS) there is no counter that leaves out
    mapped files, so this returns None rather than a misleading number.
    """
    try:
        import psutil
        private = getattr(psutil.Process().memory_info(), "private", None)  # Windows
        if private is not None:
            return int(private)
    except Exception:
        pass
    try:
        with open("/proc/self/status", encoding="ascii", errors="replace") as fh:
            for line in fh:
                if line.startswith("RssAnon:"):
                    return int(line.split()[1]) * 1024
    except Exception:
        pass
    return None


def recall_memory_stats() -> dict:
    """What recall holds in memory, for the health payload and a watchdog. Never raises."""
    stats = {
        "guard": recall_memory_guard_enabled(),
        "rss_bytes": process_rss_bytes(),
        "private_bytes": process_private_bytes(),
        "ro_pool_connections": len(_RO_CONN_POOL),
        "ro_cache_kb": ro_cache_kb(),
        "vector_matrix_bytes": 0,
        "vector_matrices": 0,
        "vector_builds_started": _VECTOR_BUILDS_STARTED,
        "search": search_admission().stats(),
    }
    try:
        total_bytes = 0
        cache = _VECTOR_CACHE
        for entry in list(cache.values()):
            if not isinstance(entry, dict):
                continue
            matrix = entry.get("matrix")
            if matrix is None:
                continue
            try:
                # After an append the matrix is a _RowBlocks (no nbytes of its own): sum its
                # blocks, so a cached matrix does not vanish from the total between saves.
                total_bytes += sum(int(getattr(blk, "nbytes", 0) or 0) for blk in _matrix_blocks(matrix))
            except Exception:
                pass
        stats["vector_matrix_bytes"] = total_bytes
        stats["vector_matrices"] = len(cache)
    except Exception:
        pass
    return stats
