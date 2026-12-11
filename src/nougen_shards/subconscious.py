"""Subconscious layer: falsifiable insights shared by dream, evolve, shards and destinies.

Operator rule (2026-12-09, m-3b544dec6a8f9b00fc0e / 33690@db7): compounding turns into an
echo chamber once recall surfaces the fleet's own prior insights as top hits. So:

1. Every insight entry carries a dated falsifier, due 24 h after it was written
   (``NOUGEN_SUBCONSCIOUS_TTL_HOURS``, bounded, read on every write).
2. Before a writer records a new insight, the previous pass's due falsifiers must be checked
   (held or falsified). ``write_insight`` refuses while any are outstanding.
3. Recall down-ranks the fleet's own insights and drops falsified ones (``rerank``).

This module adds no new store for the insight text itself: the text goes through
``core.capture`` (shards), and an optional destiny gets the shard linked through
``destiny.link``. Only the falsifier ledger is new: ``<vault>/subconscious.db``
(``NOUGEN_SUBCONSCIOUS_DB`` overrides it for the owner, like ``NOUGEN_DESTINY_DB``).
"""
from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional

INSIGHT_TAG = "subconscious:insight"
_log = logging.getLogger(__name__)

#: Fallbacks, used only when the env value is unset or invalid (the operator rule is 24 h).
_TTL_HOURS_DEFAULT = 24.0
_TTL_HOURS_RANGE = (0.25, 24.0 * 30)  # 15 min to 30 days; anything else is a typo
_WEIGHT_DEFAULT = 0.5
_WEIGHT_RANGE = (0.01, 1.0)  # above 1 an own insight would outrank outside evidence


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    """Read a bounded float from env at call time. Unset, unparsable, non-finite or out of
    range all fall back to ``default`` (logged), so a bad value can never make every
    falsifier due at once, never due at all, or crash the import."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        val = math.nan
    if not math.isfinite(val) or not lo <= val <= hi:
        _log.warning("%s=%r is not a number in [%s, %s]; using %s", name, raw, lo, hi, default)
        return default
    return val


def falsifier_ttl() -> timedelta:
    """How long an insight's falsifier runs before the next pass must check it.
    ``NOUGEN_SUBCONSCIOUS_TTL_HOURS`` (default 24), read on every write."""
    return timedelta(hours=_env_float("NOUGEN_SUBCONSCIOUS_TTL_HOURS", _TTL_HOURS_DEFAULT, *_TTL_HOURS_RANGE))


def own_insight_weight() -> float:
    """Score multiplier for the fleet's own insights in recall: an own insight needs
    1/weight times the score to outrank an outside shard. ``NOUGEN_SUBCONSCIOUS_WEIGHT``
    (default 0.5), read on every call; core's tag prior uses the same value unless
    ``NOUGEN_RECALL_TAG_WEIGHTS`` is set explicitly."""
    return _env_float("NOUGEN_SUBCONSCIOUS_WEIGHT", _WEIGHT_DEFAULT, *_WEIGHT_RANGE)


# Import-time snapshots kept for callers that read the constants; live code calls the functions.
FALSIFIER_TTL = falsifier_ttl()
OWN_INSIGHT_WEIGHT = own_insight_weight()
SOURCES = ("dream", "evolve", "shards", "destiny")
VERDICTS = ("held", "falsified")


class FalsifiersDue(RuntimeError):
    """A writer tried to add an insight while its earlier falsifiers are due and unchecked."""

    def __init__(self, due: List[Dict[str, Any]]):
        self.due = due
        ids = ", ".join(str(d["id"]) for d in due)
        super().__init__(f"check falsifier(s) {ids} before writing another insight")


def _utc(now: Optional[datetime] = None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def db_path() -> Path:
    from . import core
    if not core.is_tenant_context():
        raw = os.environ.get("NOUGEN_SUBCONSCIOUS_DB", "").strip()
        if raw:
            return Path(raw)
    return Path(core.active_vault_dir()) / "subconscious.db"


def _connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS insights (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            writer TEXT NOT NULL,
            title TEXT NOT NULL,
            falsifier TEXT NOT NULL,
            created_at TEXT NOT NULL,
            due_at TEXT NOT NULL,
            shard_ref TEXT,
            destiny_id INTEGER,
            verdict TEXT,
            evidence TEXT,
            checked_at TEXT
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS insights_open ON insights(writer, verdict, due_at)")
    return conn


@contextmanager
def _db() -> Iterator[sqlite3.Connection]:
    """Commit (or roll back) and always close: ``with sqlite3.Connection`` never closes."""
    conn = _connect()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def falsifier_line(falsifier: str, due: datetime) -> str:
    """The line appended to the shard text, so a reader of the shard alone sees the test."""
    from .evolve_loop import fmt_et
    return f"FALSIFIER (by {fmt_et(_iso(due))}): {falsifier.strip()}"


def due_unchecked(writer: str, *, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """This writer's insights whose 24 h falsifier is due and has no verdict yet."""
    with _db() as conn:
        rows = conn.execute(
            "SELECT * FROM insights WHERE writer=? AND verdict IS NULL AND due_at<=? ORDER BY id",
            (writer, _iso(_utc(now)))).fetchall()
    return [dict(r) for r in rows]


def check(insight_id: int, verdict: str, evidence: str, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Record the next pass's verdict on one falsifier. Evidence is required: no blind holds."""
    if verdict not in VERDICTS:
        raise ValueError(f"verdict must be one of {VERDICTS}")
    if not (evidence or "").strip():
        raise ValueError("a verdict needs evidence")
    with _db() as conn:
        cur = conn.execute(
            "UPDATE insights SET verdict=?, evidence=?, checked_at=? WHERE id=? AND verdict IS NULL",
            (verdict, evidence.strip(), _iso(_utc(now)), insight_id))
        if cur.rowcount != 1:
            raise KeyError(f"insight {insight_id} not found or already checked")
        row = conn.execute("SELECT * FROM insights WHERE id=?", (insight_id,)).fetchone()
    return dict(row)


def write_insight(source: str, writer: str, title: str, content: str, falsifier: str, *,
                  tags: Optional[Iterable[str]] = None, destiny_id: Optional[int] = None,
                  utility: Optional[float] = None, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Write one insight through the normal shard path, with its dated falsifier.

    Refuses (``FalsifiersDue``) while this writer has due, unchecked falsifiers.
    """
    if source not in SOURCES:
        raise ValueError(f"source must be one of {SOURCES}")
    if not (falsifier or "").strip():
        raise ValueError("every insight needs a falsifier")
    pending = due_unchecked(writer, now=now)
    if pending:
        raise FalsifiersDue(pending)
    from . import core
    created = _utc(now)
    due = created + falsifier_ttl()
    body = f"{content.rstrip()}\n\n{falsifier_line(falsifier, due)}"
    all_tags = sorted({*(tags or ()), INSIGHT_TAG, f"subconscious:{source}"})
    res = core.capture(event_type="KNOWLEDGE", title=title, content=body, tags=all_tags, utility=utility)
    reason = res.get("reason") if isinstance(res, dict) else None
    if not res and reason != "duplicate":
        raise RuntimeError(f"shard capture failed ({reason or 'no reason'}); insight not recorded")
    # The ref is the row capture wrote (or already had), in destiny.link's "db:id" form,
    # so a linked destiny resolves to a real shard (review on #1288).
    if isinstance(res, dict) and res.get("shard_id") is not None and res.get("db_index") is not None:
        shard_ref = f"{res['db_index']}:{res['shard_id']}"
    else:
        shard_ref = None
    with _db() as conn:
        cur = conn.execute(
            "INSERT INTO insights (source, writer, title, falsifier, created_at, due_at, shard_ref, destiny_id)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (source, writer, title, falsifier.strip(), _iso(created), _iso(due), shard_ref, destiny_id))
        insight_id = cur.lastrowid
    if destiny_id is not None:
        if shard_ref is None:
            raise RuntimeError(f"insight {insight_id} written but capture named no row to link")
        from . import destiny
        linked = destiny.link(destiny_id, "shard", shard_ref, role="evidence", note=f"subconscious insight {insight_id}")
        if "error" in linked:
            raise RuntimeError(f"insight {insight_id} written but destiny link failed: {linked['error']}")
    return {"id": insight_id, "shard_ref": shard_ref, "due_at": _iso(due), "tags": all_tags}


_FALSIFIED_CACHE: Dict[str, Any] = {"key": None, "titles": frozenset()}


def _falsified_titles() -> frozenset:
    """Titles judged false. Cached on the ledger's path+mtime, so recall pays one stat per call."""
    path = db_path()
    try:
        st = path.stat()
    except OSError:
        return frozenset()
    key = (str(path), st.st_mtime_ns, st.st_size)
    if _FALSIFIED_CACHE["key"] != key:
        with _db() as conn:
            titles = frozenset(r[0] for r in conn.execute("SELECT title FROM insights WHERE verdict='falsified'"))
        _FALSIFIED_CACHE.update(key=key, titles=titles)
    return _FALSIFIED_CACHE["titles"]


def _tag_set(raw: Any) -> frozenset:
    """Lower-cased tags from a list, a JSON list string (how shard rows store them) or a
    comma string; the same reading as core.recall_prior_multiplier, so the tag prior,
    ``is_falsified`` and ``rerank`` agree on what an own insight is."""
    if isinstance(raw, (list, tuple, set, frozenset)):
        tags = [str(t) for t in raw]
    elif raw:
        try:
            parsed = json.loads(str(raw))
            tags = [str(t) for t in parsed] if isinstance(parsed, list) else [str(raw)]
        except ValueError:
            tags = str(raw).split(",")
    else:
        tags = []
    return frozenset(t.strip().lower() for t in tags)


def is_falsified(item: Dict[str, Any]) -> bool:
    """True for an own insight whose falsifier was judged false: recall drops it."""
    if INSIGHT_TAG not in _tag_set(item.get("tags")):
        return False
    try:
        return item.get("title") in _falsified_titles()
    except sqlite3.Error:
        return False


def rerank(results: List[Dict[str, Any]], *, score_key: str = "score",
           weight: Optional[float] = None) -> List[Dict[str, Any]]:
    """Down-rank the fleet's own insights and drop falsified ones.

    A result is an own insight when its tags carry ``INSIGHT_TAG``. Each such result gets
    ``own_insight=True`` and its score multiplied by ``weight`` (default ``own_insight_weight()``);
    one whose falsifier was judged false is removed. Order is stable for equal scores.
    Outside shards are untouched.
    """
    if weight is None:
        weight = own_insight_weight()
    dead = _falsified_titles()
    out: List[Dict[str, Any]] = []
    for r in results:
        if INSIGHT_TAG not in _tag_set(r.get("tags")):
            out.append(r)
            continue
        if r.get("title") in dead:
            continue
        r = dict(r, own_insight=True)
        if isinstance(r.get(score_key), (int, float)):
            r[score_key] = r[score_key] * weight
        out.append(r)
    return sorted(out, key=lambda r: -(r.get(score_key) or 0.0))
