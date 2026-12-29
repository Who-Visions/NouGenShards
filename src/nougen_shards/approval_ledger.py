"""One approval, one execution, and a record both sides can read afterwards.

``browser_toolset`` already ties an approval to the exact call, but keeps it in memory, so
after a crash nobody can say whether the action ran. This keeps each request as a row that
only moves forward:

    waiting -> approved -> running -> done | failed
    waiting -> denied

* A reply names a request id. The same reply twice changes nothing the second time.
* ``claim`` is one conditional UPDATE, so of two processes holding one approval one runs it.
* A row left in ``running`` means the process died mid-call. It is reported as unknown and
  never retried here: the action may have happened.

The record outlives a restart; permission does not have to. The caller chooses what goes in
``call_key``, and a browser runner puts its own session in, so a new session asks again.

Calls are stored as a hash and a short label, never their input.
Idea: arXiv 2612.44732, repeated and misapplied approvals in twelve agent frameworks.
"""
from __future__ import annotations

import os
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Optional

WAITING, APPROVED, DENIED, RUNNING, DONE, FAILED = "waiting", "approved", "denied", "running", "done", "failed"
_FALLBACK_TTL_S = 900.0
_SCHEMA = """CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY, call_key TEXT NOT NULL, label TEXT NOT NULL, state TEXT NOT NULL,
    created REAL NOT NULL, decided REAL, decided_by TEXT, finished REAL)"""


def _ttl() -> float:
    try:
        return max(0.0, float(os.environ.get("NOUGEN_APPROVAL_TTL_S", "")))
    except ValueError:
        return _FALLBACK_TTL_S


class ApprovalLedger:
    def __init__(self, path: os.PathLike, ttl_s: Optional[float] = None):
        self.path = Path(path)
        self.ttl_s = _ttl() if ttl_s is None else ttl_s
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._open()) as c, c:
            c.execute(_SCHEMA)

    @classmethod
    def from_env(cls) -> Optional["ApprovalLedger"]:
        raw = os.environ.get("NOUGEN_APPROVAL_LEDGER")
        return cls(Path(raw)) if raw else None

    def _open(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def _move(self, sql: str, args: tuple) -> bool:
        with closing(self._open()) as c, c:
            return c.execute(sql, args).rowcount == 1

    def request(self, call_key: str, label: str = "") -> str:
        """Open a request for one execution of one exact call. Returns its id."""
        rid = uuid.uuid4().hex
        with closing(self._open()) as c, c:
            c.execute("INSERT INTO approvals (id, call_key, label, state, created) VALUES (?,?,?,?,?)",
                      (rid, call_key, label[:120], WAITING, time.time()))
        return rid

    def decide(self, request_id: str, approve: bool, by: str = "") -> bool:
        """Record the person's answer. False when it was already answered, too old or unknown."""
        now = time.time()
        return self._move("UPDATE approvals SET state=?, decided=?, decided_by=? WHERE id=? AND state=? AND created>=?",
                          (APPROVED if approve else DENIED, now, by[:80], request_id, WAITING, now - self.ttl_s))

    def claim(self, request_id: str, call_key: str) -> bool:
        """Take the approval for this call, once. A different call cannot use it."""
        return self._move("UPDATE approvals SET state=? WHERE id=? AND call_key=? AND state=? AND decided>=?",
                          (RUNNING, request_id, call_key, APPROVED, time.time() - self.ttl_s))

    def finish(self, request_id: str, ok: bool) -> bool:
        return self._move("UPDATE approvals SET state=?, finished=? WHERE id=? AND state=?",
                          (DONE if ok else FAILED, time.time(), request_id, RUNNING))

    def get(self, request_id: str) -> Optional[dict]:
        with closing(self._open()) as c:
            row = c.execute("SELECT * FROM approvals WHERE id=?", (request_id,)).fetchone()
        return dict(row) if row else None

    def answer(self, request_id: str) -> str:
        """Was it done? One sentence that never guesses."""
        row = self.get(request_id)
        if not row:
            return "unknown request: no record of it"
        return {WAITING: "not run: still waiting for an answer", DENIED: "not run: it was refused",
                APPROVED: "not run yet: approved", DONE: "run once, and it finished",
                FAILED: "started once and reported an error: check before trying again",
                RUNNING: "started, with no result recorded: it may have happened, check before trying again",
                }[row["state"]]
