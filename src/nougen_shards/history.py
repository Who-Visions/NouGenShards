"""
NouGenShards: History Substrate & Event Logging.
Tracks machine experience evolution across multiple horizons.
"""
import logging
import os
import sqlite3
import json
import sys
import time
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Optional

logger = logging.getLogger(__name__)

# Configuration
def get_history_db_path() -> Path:
    """Gets the path to the history database in the active vault.

    Snapshot mode redirects telemetry to ephemeral local disk: the vault is a
    read-only artifact on a network mount, and history is the one writer that
    would otherwise still touch it.
    """
    from . import core, snapshot_mode
    if snapshot_mode.enabled():
        import tempfile
        ep = Path(tempfile.gettempdir()) / "nougen_snapshot_history"
        ep.mkdir(parents=True, exist_ok=True)
        return ep / "history.db"
    vault = core.active_vault_dir()
    vault.mkdir(parents=True, exist_ok=True, mode=0o700)
    return vault / "history.db"


def get_history_connection():
    """Establishes a connection to the history substrate with WAL enabled."""
    db_path = get_history_db_path()
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    from . import core  # pylint: disable=import-outside-toplevel
    mode = core.get_vault_journal_mode()
    conn.execute(f"PRAGMA journal_mode={mode};")
    conn.execute("PRAGMA busy_timeout=10000;")
    conn.row_factory = sqlite3.Row
    return conn


MARK_INDEX = "idx_history_marks"
MARK_INDEX_SQL = (f"CREATE INDEX IF NOT EXISTS {MARK_INDEX} ON shard_events(shard_id, db_index, timestamp) "
                  "WHERE event_type = 'UTILITY_CHANGE'")
_FALLBACK_MARKS_TTL_S = 5.0
_FALLBACK_INLINE_MB = 64.0
_marks_cache: dict = {}  # {history path: (read at, scores)}


def _marks_ttl() -> float:
    try:
        return max(0.0, float(os.environ.get("NOUGEN_MARKS_TTL_S", "")))
    except ValueError:
        return _FALLBACK_MARKS_TTL_S


def _small_enough_to_index_now() -> bool:
    """A tenant or CLI-only vault never reaches the node's warm-up, so a small history is indexed on first read."""
    try:
        limit = float(os.environ.get("NOUGEN_MARKS_INLINE_MB", ""))
    except ValueError:
        limit = _FALLBACK_INLINE_MB
    try:
        return get_history_db_path().stat().st_size <= limit * 1024 * 1024
    except OSError:
        return False


def _has_mark_index(conn) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?", (MARK_INDEX,)).fetchone() is not None


def mark_scores() -> dict:
    """{(db_index, shard_id): 1.0 + 1.0 per "worked" - 0.5 per "did not"} for marked shards only.

    A mark made before the shard now at that id was created is left out: grids have been
    rebuilt and the ids handed out again, so it was about another shard. Read through a
    partial index and never by scanning, because this file grows to gigabytes. A small
    history gets the index here, a large one from the node's warm-up or the next mark;
    until then nothing counts as marked. Never raises.
    """
    path = str(get_history_db_path())
    now = time.monotonic()
    held = _marks_cache.get(path)
    if held and now - held[0] < _marks_ttl():
        return held[1]
    scores: dict = {}
    conn = None
    try:
        if Path(path).exists():
            conn = get_history_connection()
            if not _has_mark_index(conn) and _small_enough_to_index_now():
                conn.execute(MARK_INDEX_SQL)
                conn.commit()
            for sid, db, worked, missed in conn.execute(f"""
                    SELECT m.shard_id, m.db_index, SUM(m.new_score > m.old_score), SUM(m.new_score < m.old_score)
                    FROM shard_events m INDEXED BY {MARK_INDEX}
                    WHERE m.event_type = 'UTILITY_CHANGE' AND m.timestamp >= COALESCE((
                        SELECT MAX(c.timestamp) FROM shard_events c INDEXED BY idx_history_shard
                        WHERE c.shard_id = m.shard_id AND c.db_index = m.db_index AND c.event_type = 'CREATED'), '')
                    GROUP BY m.shard_id, m.db_index"""):
                scores[(db, sid)] = 1.0 + (worked or 0) - 0.5 * (missed or 0)
    except (sqlite3.Error, OSError) as exc:
        logger.debug("no usefulness marks read from history: %s", exc)
        scores = held[1] if held else {}
    finally:
        if conn is not None:
            conn.close()
    _marks_cache[path] = (now, scores)
    return scores


def build_mark_index() -> bool:
    """Build the index mark_scores() needs. One pass over the file, for the node's warm-up."""
    conn = None
    try:
        if not get_history_db_path().exists():
            return False
        conn = get_history_connection()
        conn.execute(MARK_INDEX_SQL)
        conn.commit()
        _marks_cache.clear()
        return True
    except (sqlite3.Error, OSError) as exc:
        logger.warning("usefulness mark index not built: %s", exc)
        return False
    finally:
        if conn is not None:
            conn.close()


def init_history_db():
    """Initializes the shard_events table and optimized indexes."""
    conn = get_history_connection()
    cursor = conn.cursor()

    # Module 3: Deep Grep Latent Structure (Tracking evolution)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS shard_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shard_id INTEGER NOT NULL,
            db_index INTEGER NOT NULL,
            event_type TEXT NOT NULL,
            old_score REAL,
            new_score REAL,
            timestamp TEXT NOT NULL,
            metadata JSON
        );
    """)

    # Module 10: Integrate Constraints (Performance Indexes)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_history_timestamp ON shard_events(timestamp);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_history_shard ON shard_events(shard_id, db_index);")
    cursor.execute(MARK_INDEX_SQL)

    conn.commit()
    conn.close()


def _count_shard_rows() -> Optional[int]:
    """Actual shard rows across the cluster, or None if the grid can't be read.

    Kept here rather than imported from core to avoid a circular import: core
    already imports history to log capture events.
    """
    try:
        from .core import MAX_DB_COUNT, get_db_path  # pylint: disable=import-outside-toplevel
    except Exception:  # pylint: disable=broad-except
        return None
    total = 0
    seen_any = False
    for i in range(1, MAX_DB_COUNT + 1):
        path = get_db_path(i)
        if not path.exists():
            continue
        conn = None
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
            total += conn.execute("SELECT COUNT(*) FROM shards").fetchone()[0]
            seen_any = True
        except (sqlite3.Error, OSError):
            continue
        finally:
            if conn is not None:
                conn.close()
    return total if seen_any else None


def log_event(shard_id: int, db_index: int, event_type: str,
              old_score: Optional[float] = None, new_score: Optional[float] = None, metadata: Optional[dict] = None):
    """Writes a historical event to the substrate."""
    if event_type == ACCESS_EVENT and not _ACCESS_LOGGING:
        return
    timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    meta_json = json.dumps(metadata or {})

    # The ENTIRE body degrades gracefully: telemetry must never raise into
    # callers. The lazy init and connection open used to sit outside the try,
    # so concurrent retrieval lanes racing init/commit could leak an
    # sqlite3.OperationalError into _keyword_retrieve's FTS block, where it
    # was misread as "FTS unavailable" and scrambled retrieval ordering.
    conn = None
    try:
        # Same writer lock as log_events: every in-process writer serializes
        # here so telemetry never contends with itself on sqlite's single
        # writer slot. [codex finding, 2026-08-30]
        _writer_lock().acquire()
        # Lazy init to prevent side-effects on import
        if not get_history_db_path().exists():
            init_history_db()
        conn = get_history_connection()
        conn.execute("""
            INSERT INTO shard_events (shard_id, db_index, event_type, old_score, new_score, timestamp, metadata)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (shard_id, db_index, event_type, old_score, new_score, timestamp, meta_json))
        conn.commit()
        if event_type == "UTILITY_CHANGE":
            _marks_cache.clear()
            conn.execute(MARK_INDEX_SQL)  # a no-op once it exists; the first mark on an old vault pays for it
            conn.commit()
    except sqlite3.Error as exc:
        # Module 10: Graceful Degradation (Log failure but don't crash main memory).
        # Write to stderr: a stray stdout line corrupts the MCP stdio JSON-RPC stream.
        # "unable to open database file" here is the descriptor ceiling, not a
        # broken history DB (phoebus logged it 1,698 times in one day at
        # exactly 256 open files). Say what the process holds so the line
        # diagnoses itself instead of pointing at the wrong file.
        from . import fd_budget  # pylint: disable=import-outside-toplevel
        print(f"[Warning] Failed to log history event: {exc} "
              f"(open descriptors: {fd_budget.open_fd_count()})", file=sys.stderr)
    finally:
        _writer_lock().release()
        if conn is not None:
            conn.close()


import threading as _threading

_WRITER_LOCK = _threading.Lock()  # eager: lazy init of a lock is itself a race


def _writer_lock():
    return _WRITER_LOCK


#: The event a read leaves behind. It is the only write a recall makes.
ACCESS_EVENT = "ACCESSED"
_ACCESS_LOGGING = True


def set_access_logging(enabled: bool) -> bool:
    """Turn the ACCESSED write of a read on or off for this process; returns the old setting.

    A short-lived caller that only reads (the per-prompt recall hook) turns it
    off: the write queues on the history database's single writer slot, so a
    busy vault made every scan wait for telemetry and kept the hook process
    alive long after it had answered (measured 2026-11-16: 24.8 s for an
    800 ms recall). Every other event type is still written.
    """
    global _ACCESS_LOGGING  # pylint: disable=global-statement
    previous, _ACCESS_LOGGING = _ACCESS_LOGGING, bool(enabled)
    return previous


def log_events(events: list):
    """Batch-writes multiple events in a single transaction.

    One connection + commit for the whole batch: the per-row log_event() above
    costs an open+INSERT+commit+close per call, and retrieval was paying ~360
    of those per recall (measured 2026-08-30). Batch writers are serialized
    in-process (parallel grid scans all land here at once; letting them pile
    onto sqlite's single-writer lock turned telemetry into "database is
    locked" noise); cross-process contention is handled by busy_timeout.
    Degrades gracefully exactly like log_event.
    """
    if not _ACCESS_LOGGING:
        events = [ev for ev in events if len(ev) < 3 or ev[2] != ACCESS_EVENT]
    if not events:
        return
    timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    rows = []
    for ev in events:
        if len(ev) == 3:
            sid, db_idx, ev_type = ev
            rows.append((sid, db_idx, ev_type, None, None, timestamp, "{}"))
        elif len(ev) == 6:
            sid, db_idx, ev_type, old_s, new_s, meta = ev
            rows.append((sid, db_idx, ev_type, old_s, new_s, timestamp, json.dumps(meta or {})))
        else:
            rows.append((*ev[:5], timestamp, json.dumps(ev[5] if len(ev) > 5 else {})))

    conn = None
    try:
        _writer_lock().acquire()
        if not get_history_db_path().exists():
            init_history_db()
        conn = get_history_connection()
        conn.executemany("""
            INSERT INTO shard_events (shard_id, db_index, event_type, old_score, new_score, timestamp, metadata)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, rows)
        conn.commit()
    except sqlite3.Error as exc:
        print(f"[Warning] Failed to log history events batch: {exc}", file=sys.stderr)
    finally:
        _writer_lock().release()
        if conn is not None:
            conn.close()


class HistoryEngine:
    """Module 2: Activate Orchestration (Analytical Control Loop)."""

    @staticmethod
    def get_period_delta(period: str) -> timedelta:
        """Maps friendly period names to timedeltas."""
        mapping = {
            "24h": timedelta(hours=24),
            "week": timedelta(days=7),
            "month": timedelta(days=30),
            "quarter": timedelta(days=90),
            "year": timedelta(days=365)
        }
        return mapping.get(period, mapping["week"])

    @staticmethod
    def get_growth_rate(period: str = "week"):
        """Calculates memory growth in the specified window."""
        delta = HistoryEngine.get_period_delta(period)
        cutoff = (datetime.now(timezone.utc) - delta).isoformat().replace("+00:00", "Z")

        conn = get_history_connection()
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM shard_events WHERE event_type = 'CREATED' AND timestamp > ?",
                (cutoff,)
            ).fetchone()[0]

            # total_shards must be a REAL row count, not a count of CREATED events.
            # The event log only sees writes that went through history.log_event, so
            # bulk-ingest and repair paths that write rows directly never register.
            # The event log undercounts by construction, and the result was being
            # surfaced to the user as "Total Memory Size" -- a label that promises
            # a row count. Prefer the real thing.
            total = _count_shard_rows()
            if total is None:  # grid unreadable -- fall back to the event proxy
                total = conn.execute(
                    "SELECT COUNT(*) FROM shard_events WHERE event_type = 'CREATED'"
                ).fetchone()[0]
            return {"period": period, "new_shards": count, "total_shards": total}
        except sqlite3.Error:
            return {"period": period, "new_shards": 0, "total_shards": 0}
        finally:
            conn.close()

    @staticmethod
    def get_utility_delta(period: str = "week"):
        """Measures the net change in usefulness across the fabric."""
        delta = HistoryEngine.get_period_delta(period)
        cutoff = (datetime.now(timezone.utc) - delta).isoformat().replace("+00:00", "Z")

        conn = get_history_connection()
        try:
            res = conn.execute("""
                SELECT SUM(new_score - old_score) FROM shard_events 
                WHERE event_type = 'UTILITY_CHANGE' AND timestamp > ?
            """, (cutoff,)).fetchone()[0]
            return res or 0.0
        except sqlite3.Error: return 0.0
        finally: conn.close()

    @staticmethod
    def get_utility_stats(period: str = "week"):
        """Alias for get_utility_delta (used by tests)."""
        return HistoryEngine.get_utility_delta(period)

    @staticmethod
    def get_top_shards(period: str = "week", limit: int = 5):
        """Identifies top shards by utility growth in the period."""
        delta = HistoryEngine.get_period_delta(period)
        cutoff = (datetime.now(timezone.utc) - delta).isoformat().replace("+00:00", "Z")
        
        conn = get_history_connection()
        try:
            # Query for net positive utility changes
            query = """
                SELECT shard_id, db_index, SUM(new_score - old_score) as growth
                FROM shard_events
                WHERE event_type = 'UTILITY_CHANGE' AND timestamp > ?
                GROUP BY shard_id, db_index
                ORDER BY growth DESC
                LIMIT ?
            """
            rows = conn.execute(query, (cutoff, limit)).fetchall()
            
            # Enrich with titles from core
            from . import core # pylint: disable=import-outside-toplevel
            enriched = []
            for r in rows:
                item = dict(r)
                shard = core.get_shard_by_id(item['shard_id'], item['db_index'])
                if shard:
                    item['title'] = shard['title']
                    item['utility_score'] = shard['utility_score']
                else:
                    item['title'] = "Unknown Shard"
                    item['utility_score'] = 0.0
                enriched.append(item)
            return enriched
        except sqlite3.Error: return []
        finally: conn.close()

    @staticmethod
    def export_stats_json(period: str = "week"):
        """Consolidates all stats into a single JSON packet."""
        return json.dumps({
            "period": period,
            "growth": HistoryEngine.get_growth_rate(period),
            "utility_delta": HistoryEngine.get_utility_delta(period),
            "top_shards": HistoryEngine.get_top_shards(period)
        }, indent=2)

    @staticmethod
    def get_timeline(period: str = "week"):

        """Generates a simple ASCII timeline of memory growth."""
        delta = HistoryEngine.get_period_delta(period)
        now = datetime.now(timezone.utc)
        steps = 10
        step_delta = delta / steps

        buckets = []
        conn = get_history_connection()
        try:
            for i in range(steps):
                start = (now - delta + (i * step_delta)).isoformat().replace("+00:00", "Z")
                end = (now - delta + ((i + 1) * step_delta)).isoformat().replace("+00:00", "Z")
                count = conn.execute(
                    "SELECT COUNT(*) FROM shard_events WHERE event_type = 'CREATED' AND timestamp >= ? AND timestamp < ?",
                    (start, end)
                ).fetchone()[0]
                buckets.append(count)
        except sqlite3.Error:
            buckets = [0] * steps
        finally:
            conn.close()

        m_val = max(buckets) if buckets and max(buckets) > 0 else 1
        normalized = [int((b / m_val) * 5) for b in buckets]

        chart = ""
        for h in range(5, 0, -1):
            line = "  "
            for val in normalized:
                line += "█ " if val >= h else "  "
            chart += line + "\n"

        return chart + f"  {period} growth timeline"
