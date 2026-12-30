"""Exact source passages for shards: a pointer that can be checked, not another summary.

``source_uri`` says which document a shard came from. A pin adds which characters, and two
fingerprints: one of the whole source, one of the passage. ``open_pin`` then answers one of:

    exact    the source is unchanged; here is the passage
    moved    the source changed, the passage is still in it, word for word; here is where
    lost     the passage is no longer in the source: do not quote the shard as if it were
    missing  the source cannot be read here

The passage itself is never stored, so a pin adds no second copy of private text. Pins live
beside the grid in ``source_spans.db``; no shard row or table is changed.
Idea: TETHER (arXiv 2612.44278) and SPECTRA (arXiv 2612.44151).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import List, Optional, Tuple

EXACT, MOVED, LOST, MISSING = "exact", "moved", "lost", "missing"
_REF = re.compile(r"^(?:shard:)?(\d+)@(?:db)?(\d+)$", re.I)
_URL = re.compile(r"^[a-z][a-z0-9+.-]+://", re.I)
_MOD, _BASE = (1 << 61) - 1, 1_000_003
_FALLBACK_MAX_CHARS = 5_000_000
_SCHEMA = """CREATE TABLE IF NOT EXISTS source_spans (
    id INTEGER PRIMARY KEY, db_index INTEGER NOT NULL, shard_id INTEGER NOT NULL, uri TEXT NOT NULL,
    start INTEGER NOT NULL, length INTEGER NOT NULL, source_sha TEXT NOT NULL, quote_sha TEXT NOT NULL,
    quote_roll INTEGER NOT NULL, created REAL NOT NULL,
    UNIQUE (db_index, shard_id, uri, start, length, source_sha))"""


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def _roll(text: str) -> int:
    h = 0
    for ch in text:
        h = (h * _BASE + ord(ch)) % _MOD
    return h


def _max_chars() -> int:
    try:
        return int(os.environ["NOUGEN_SPAN_MAX_CHARS"])
    except (KeyError, ValueError):
        return _FALLBACK_MAX_CHARS


def parse_ref(ref: str) -> Tuple[int, int]:
    m = _REF.match(ref.strip())
    if not m:
        raise ValueError(f"not a shard ref: {ref!r} (use 123@db4)")
    return int(m.group(1)), int(m.group(2))


def _connect() -> sqlite3.Connection:
    from . import core  # pylint: disable=import-outside-toplevel
    c = sqlite3.connect(Path(core.get_db_path(1)).parent / "source_spans.db", timeout=10)
    c.row_factory = sqlite3.Row
    c.execute(_SCHEMA)
    return c


def read_source(uri: str) -> Optional[str]:
    """Text of a shard or a local file. A web address is never fetched here: pass its text in."""
    from . import core  # pylint: disable=import-outside-toplevel
    if _REF.match(uri):
        sid, db = parse_ref(uri)
        row = core.get_shard_by_id(sid, db)
        if not row or str(row.get("sensitivity") or "normal") != "normal":
            return None
        return str(row.get("content") or "")
    if _URL.match(uri):
        return None
    try:
        path = Path(uri)
        if path.stat().st_size > 4 * _max_chars():
            return None
        return path.read_bytes().decode("utf-8").replace("\r\n", "\n")
    except (OSError, ValueError):
        return None


def pin(shard_ref: str, uri: str, quote: str, start: Optional[int] = None, text: Optional[str] = None) -> dict:
    """Tie a shard to the exact passage ``quote`` in ``uri``. Raises ValueError when it is not there."""
    from . import core  # pylint: disable=import-outside-toplevel
    sid, db = parse_ref(shard_ref)
    if not core.get_shard_by_id(sid, db):
        raise ValueError(f"no shard {sid}@db{db}")
    source = read_source(uri) if text is None else text.replace("\r\n", "\n")
    if source is None:
        raise ValueError(f"cannot read {uri} here; for a web page pass its text")
    if len(source) > _max_chars():
        raise ValueError("source is over NOUGEN_SPAN_MAX_CHARS")
    quote = quote.replace("\r\n", "\n")
    if not quote.strip():
        raise ValueError("the passage is empty")
    if start is None:
        start = source.find(quote)
        if start >= 0 and source.find(quote, start + 1) >= 0:
            raise ValueError("the passage appears more than once: quote more of it, or give its start")
    if start < 0 or source[start:start + len(quote)] != quote:
        raise ValueError("the passage is not in the source, word for word")
    if not _REF.match(uri) and not _URL.match(uri):
        uri = str(Path(uri).resolve())
    with closing(_connect()) as c, c:
        c.execute("INSERT OR IGNORE INTO source_spans (db_index, shard_id, uri, start, length, source_sha, quote_sha,"
                  " quote_roll, created) VALUES (?,?,?,?,?,?,?,?,?)",
                  (db, sid, uri, start, len(quote), _sha(source), _sha(quote), _roll(quote), time.time()))
    return {"shard": f"{sid}@db{db}", "uri": uri, "start": start, "length": len(quote)}


def _find(source: str, length: int, roll: int, sha: str, near: int) -> List[int]:
    """Every place the passage now sits, nearest to the old spot first."""
    if length > len(source):
        return []
    top, h, out = pow(_BASE, length - 1, _MOD), _roll(source[:length]), []
    for i in range(len(source) - length + 1):
        if h == roll and _sha(source[i:i + length]) == sha:
            out.append(i)
        if i + length < len(source):
            h = ((h - ord(source[i]) * top) * _BASE + ord(source[i + length])) % _MOD
    return sorted(out, key=lambda i: abs(i - near))


def open_pin(row: dict, text: Optional[str] = None) -> dict:
    out = {"uri": row["uri"], "state": MISSING, "start": row["start"], "quote": None}
    source = read_source(row["uri"]) if text is None else text.replace("\r\n", "\n")
    if source is None or len(source) > _max_chars():
        return out
    if _sha(source) == row["source_sha"]:
        return dict(out, state=EXACT, quote=source[row["start"]:row["start"] + row["length"]])
    spots = _find(source, row["length"], row["quote_roll"], row["quote_sha"], row["start"])
    if not spots:
        return dict(out, state=LOST)
    return dict(out, state=MOVED, start=spots[0], quote=source[spots[0]:spots[0] + row["length"]], places=len(spots))


def sources(shard_ref: str, text: Optional[str] = None) -> List[dict]:
    """Every pinned passage of a shard, opened and checked now."""
    sid, db = parse_ref(shard_ref)
    with closing(_connect()) as c:
        rows = c.execute("SELECT * FROM source_spans WHERE db_index=? AND shard_id=? ORDER BY id", (db, sid)).fetchall()
    return [open_pin(dict(r), text) for r in rows]


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="nougen source", description="Exact source passages for shards.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pin", help="tie a shard to an exact passage")
    p.add_argument("shard", help="123@db4")
    p.add_argument("uri", help="a file, another shard (55@db2), or a web address with --text-file")
    q = p.add_mutually_exclusive_group(required=True)
    q.add_argument("--quote")
    q.add_argument("--quote-file", type=Path)
    p.add_argument("--start", type=int)
    s = sub.add_parser("show", help="open and check a shard's passages")
    s.add_argument("shard")
    s.add_argument("--json", action="store_true")
    for x in (p, s):
        x.add_argument("--text-file", type=Path, help="the source's text, for a web address")
    a = ap.parse_args(argv)
    try:
        # Windows PowerShell and many editors save a byte order mark and a final newline
        # that are not part of what was quoted.
        text = a.text_file.read_text(encoding="utf-8-sig") if a.text_file else None
        if a.cmd == "pin":
            quote = a.quote if a.quote is not None else a.quote_file.read_text(encoding="utf-8-sig").removesuffix("\n")
            got = pin(a.shard, a.uri, quote, a.start, text)
            print(f"pinned {got['shard']} to {got['uri']} at {got['start']}, {got['length']} characters")
            return 0
        found = sources(a.shard, text)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if a.json:
        print(json.dumps(found))
    else:
        for f in found:
            print(f"[{f['state']}] {f['uri']} at {f['start']}" + (f"\n{f['quote']}" if f["quote"] else ""))
        if not found:
            print("no passages pinned")
    return 1 if any(f["state"] in (LOST, MISSING) for f in found) else 0
