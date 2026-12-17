"""The shared self model: one append-only, hash-chained record both loops read.

Mirror and Vanity never keep private state. Every observation (turn, task,
artifact), every evaluation, every gap and candidate, and every gate verdict
is appended here as an event. Rows cannot be updated or deleted (SQLite
triggers abort the statement), and each row's hash covers the previous row's
hash, so a suppressed or rewritten record breaks ``verify()``.

That is the governance rule in storage form: no loop can rewrite its own
criteria, suppress unfavorable evidence or falsify a performance record.

Keep this database with the evaluator, outside candidate sandboxes, the same
as ``calibration_ledger`` and ``rsi_evaluation_ledger``.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

GENESIS = "0" * 64


class TamperedLedger(RuntimeError):
    """The hash chain does not verify: a record was changed, removed or forged."""


def default_path() -> Path:
    raw = os.environ.get("NOUGEN_SELF_MODEL_DB", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".nougen" / "state" / "self_model.db"


def _iso(at: datetime | str | None) -> str:
    if at is None:
        at = datetime.now(timezone.utc)
    if isinstance(at, str):
        at = datetime.fromisoformat(at.replace("Z", "+00:00"))
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _row_hash(prev: str, agent: str, kind: str, at: str, payload: str) -> str:
    return hashlib.sha256("\x1f".join((prev, agent, kind, at, payload)).encode()).hexdigest()


@dataclass(frozen=True)
class Event:
    seq: int
    agent: str
    kind: str
    at: str
    payload: dict
    hash: str

    @property
    def when(self) -> datetime:
        return datetime.fromisoformat(self.at)


class SelfModel:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    agent TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    at TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    hash TEXT NOT NULL UNIQUE
                );
                CREATE INDEX IF NOT EXISTS events_agent_kind ON events(agent, kind, seq);
                CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
                BEGIN SELECT RAISE(ABORT, 'self model is append-only'); END;
                CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
                BEGIN SELECT RAISE(ABORT, 'self model is append-only'); END;
                """
            )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            yield db
        finally:
            db.close()

    def append(self, agent: str, kind: str, payload: dict, *, at: datetime | str | None = None) -> Event:
        if not (isinstance(agent, str) and agent.strip() and isinstance(kind, str) and kind.strip()):
            raise ValueError("agent and kind must be nonempty strings")
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        stamp = _iso(at)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute("SELECT hash FROM events ORDER BY seq DESC LIMIT 1").fetchone()
                prev = row[0] if row else GENESIS
                h = _row_hash(prev, agent, kind, stamp, body)
                cur = db.execute(
                    "INSERT INTO events (agent, kind, at, payload, prev_hash, hash) VALUES (?, ?, ?, ?, ?, ?)",
                    (agent, kind, stamp, body, prev, h),
                )
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return Event(cur.lastrowid, agent, kind, stamp, json.loads(body), h)

    def events(
        self,
        agent: str | None = None,
        kind: str | None = None,
        *,
        since: datetime | str | None = None,
        until: datetime | str | None = None,
        limit: int | None = None,
    ) -> list[Event]:
        q, args = "SELECT seq, agent, kind, at, payload, hash FROM events WHERE 1=1", []
        if agent is not None:
            q += " AND agent = ?"
            args.append(agent)
        if kind is not None:
            q += " AND kind = ?"
            args.append(kind)
        if since is not None:
            q += " AND at >= ?"
            args.append(_iso(since))
        if until is not None:
            q += " AND at < ?"
            args.append(_iso(until))
        q += " ORDER BY seq"
        with self._connect() as db:
            rows = db.execute(q, args).fetchall()
        out = [Event(s, a, k, t, json.loads(p), h) for s, a, k, t, p, h in rows]
        return out[-limit:] if limit else out

    def last(self, agent: str, kind: str) -> Event | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT seq, agent, kind, at, payload, hash FROM events WHERE agent = ? AND kind = ? "
                "ORDER BY seq DESC LIMIT 1",
                (agent, kind),
            ).fetchone()
        return Event(row[0], row[1], row[2], row[3], json.loads(row[4]), row[5]) if row else None

    def agents(self) -> list[str]:
        with self._connect() as db:
            return [r[0] for r in db.execute("SELECT DISTINCT agent FROM events ORDER BY agent")]

    def head(self) -> str:
        with self._connect() as db:
            row = db.execute("SELECT hash FROM events ORDER BY seq DESC LIMIT 1").fetchone()
        return row[0] if row else GENESIS

    def verify(self) -> int:
        """Recompute the chain. Returns the number of events; raises TamperedLedger on any break."""
        prev, n, last_seq = GENESIS, 0, 0
        with self._connect() as db:
            for seq, agent, kind, at, payload, prev_hash, h in db.execute(
                "SELECT seq, agent, kind, at, payload, prev_hash, hash FROM events ORDER BY seq"
            ):
                if seq != last_seq + 1:
                    raise TamperedLedger(f"gap in sequence before seq {seq}")
                if prev_hash != prev or _row_hash(prev, agent, kind, at, payload) != h:
                    raise TamperedLedger(f"hash chain breaks at seq {seq}")
                prev, last_seq, n = h, seq, n + 1
        return n

    def snapshot(self, agent: str) -> dict[str, Any] | None:
        """The agent's latest calibrated self model (written by daily recalibration)."""
        ev = self.last(agent, "self_model")
        return ev.payload if ev else None
