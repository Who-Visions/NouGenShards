"""Search inside encrypted (private / secret) shards, on this machine only.

Encrypted bodies cannot be indexed without writing their words to disk in the
clear, so ordinary search never sees inside them. This module does the other
thing: at query time it opens the active vault, decrypts each encrypted row in
memory with the vault key, matches there, and keeps only a short snippet for
the hits. Nothing is written, nothing is sent anywhere, and the plaintext of
rows that do not match is dropped as soon as it has been checked.

Cost is one AES-GCM decrypt per encrypted row, so it is meant for a personal
vault (thousands of chats), not for a shared corpus.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, Iterator, List, Optional, Tuple

DEFAULT_LIMIT = 10
_SNIPPET_ENV = "NOUGEN_PRIVATE_SNIPPET_CHARS"
_DEFAULT_SNIPPET = 220
_TITLE_WEIGHT = 3
_CONTINUED = "(continued)"


def _snippet_chars() -> int:
    """Snippet width; env override with a logged-nowhere constant fallback."""
    try:
        return max(40, int(os.environ.get(_SNIPPET_ENV, "")))
    except ValueError:
        return _DEFAULT_SNIPPET


def terms_of(query: str) -> List[str]:
    return [t for t in re.findall(r"\w+", (query or "").lower()) if t]


def title_of(text: str, fallback: str) -> str:
    """The real title: importers keep it as the first '# ' line of the body."""
    first = text.lstrip().split("\n", 1)[0].strip()
    if first.startswith("# ") and len(first) > 2:
        title = first[2:].strip()
        # Later parts of a long chat carry "# <title> (continued)".
        return title[:-len(_CONTINUED)].rstrip() if title.endswith(_CONTINUED) else title
    return fallback


def _snippet(text: str, terms: List[str], width: int) -> str:
    low = text.lower()
    hits = [low.find(t) for t in terms if low.find(t) >= 0]
    start = max(0, min(hits) - width // 4) if hits else 0
    chunk = " ".join(text[start:start + width].split())
    return ("..." if start else "") + chunk + ("..." if start + width < len(text) else "")


def _encrypted_rows(tag: Optional[str]) -> Iterator[Tuple[int, tuple]]:
    """(db index, row) for every encrypted shard in the active vault."""
    from . import core  # pylint: disable=import-outside-toplevel
    sql = "SELECT id, timestamp, title, content FROM shards WHERE enc = 1"
    args: tuple = ()
    if tag:
        sql += " AND tags LIKE ?"
        args = (f"%{tag}%",)
    for index in range(1, core.MAX_DB_COUNT + 1):
        if not core.get_db_path(index).exists():
            continue
        conn = core.get_connection(index)
        try:
            for row in conn.execute(sql, args):
                yield index, row
        except Exception:  # an old DB without the enc column has nothing encrypted
            continue
        finally:
            conn.close()


def search_private(query: str, limit: int = DEFAULT_LIMIT, *,
                   tag: Optional[str] = None) -> Dict[str, Any]:
    """Rank encrypted shards that contain every word of ``query``."""
    from . import private_vault as pv  # pylint: disable=import-outside-toplevel
    terms = terms_of(query)
    report: Dict[str, Any] = {"query": query, "scanned": 0, "unreadable": 0,
                              "matches": [], "error": None}
    if not terms:
        report["error"] = "give at least one word to search for"
        return report
    try:
        key = pv.load_key(create=False)
    except Exception as exc:  # no key on this profile: nothing can be read
        report["error"] = (f"vault key unavailable ({type(exc).__name__}); "
                           "encrypted shards cannot be read on this account")
        return report
    width = _snippet_chars()
    for index, (shard_id, stamp, title, body) in _encrypted_rows(tag):
        report["scanned"] += 1
        try:
            text = pv.decrypt_text(body, key)
        except Exception:
            report["unreadable"] += 1
            continue
        low = text.lower()
        counts = [low.count(t) for t in terms]
        if not all(counts):
            continue
        real_title = title_of(text, title)
        score = sum(counts) + _TITLE_WEIGHT * sum(real_title.lower().count(t) for t in terms)
        report["matches"].append({
            "ref": f"{shard_id}@db{index}", "timestamp": stamp, "title": real_title,
            "score": score, "snippet": _snippet(text, terms, width)})
    # Best score first; among equal scores the newest chat first (stable sorts).
    report["matches"].sort(key=lambda m: m["timestamp"] or "", reverse=True)
    report["matches"].sort(key=lambda m: -m["score"])
    report["total_matches"] = len(report["matches"])
    report["matches"] = report["matches"][:max(1, limit)]
    return report


def run_cli(args) -> int:
    """``nougen search --private <words>``."""
    limit = getattr(args, "limit", None)
    report = search_private(args.query, limit if isinstance(limit, int) else DEFAULT_LIMIT)
    if getattr(args, "json", False) is True:
        print(json.dumps(report, indent=2, default=str))
        return 0 if not report["error"] else 1
    if report["error"]:
        print(f"Private search failed: {report['error']}")
        return 1
    shown, total = len(report["matches"]), report.get("total_matches", 0)
    print(f"{total} match(es) in {report['scanned']} encrypted shard(s) "
          "(decrypted in memory on this machine; nothing stored or sent).")
    if report["unreadable"]:
        print(f"WARNING: {report['unreadable']} shard(s) could not be decrypted with this key.")
    for i, m in enumerate(report["matches"], 1):
        print(f"[{i}] {m['title']}  ({m['ref']}, {str(m['timestamp'])[:10]}, score {m['score']})")
        print(f"    {m['snippet']}")
    if total > shown:
        print(f"... {total - shown} more; use --limit to see them.")
    return 0
