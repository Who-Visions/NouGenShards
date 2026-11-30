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
import sqlite3
import sys
from typing import Any, Dict, Iterator, List, Optional, Tuple

DEFAULT_LIMIT = 10
_SNIPPET_ENV = "NOUGEN_PRIVATE_SNIPPET_CHARS"
_DEFAULT_SNIPPET = 220
_MAX_SNIPPET = 2000   # a huge env value must not print whole decrypted chats
_TITLE_WEIGHT = 3
_CONTINUED = "(continued)"


def _snippet_chars() -> int:
    """Snippet width; env override with a logged-nowhere constant fallback."""
    try:
        return min(_MAX_SNIPPET, max(40, int(os.environ.get(_SNIPPET_ENV, ""))))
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
    # Offsets come from the original text: lower() can change a string's length
    # (some Unicode letters), which would shift a slice taken from the original.
    hits = []
    for t in terms:
        m = re.search(re.escape(t), text, re.IGNORECASE)
        if m:
            hits.append(m.start())
    start = max(0, min(hits) - width // 4) if hits else 0
    chunk = " ".join(text[start:start + width].split())
    return ("..." if start else "") + chunk + ("..." if start + width < len(text) else "")


def _like_escape(text: str) -> str:
    """Escape LIKE wildcards so a tag is matched literally (ESCAPE '!')."""
    return text.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def _encrypted_rows(tag: Optional[str], skipped: List[Dict[str, Any]],
                    domain: Optional[str] = None) -> Iterator[Tuple[int, tuple]]:
    """(db index, row) for every encrypted shard in the active vault.

    A database that cannot be searched (locked, corrupt) is recorded in
    ``skipped`` instead of being passed over silently: otherwise "0 matches"
    would read as "not in my vault" when it meant "could not look". A database
    with no ``enc`` column simply has nothing encrypted and is not a problem.
    """
    from . import core  # pylint: disable=import-outside-toplevel
    sql = "SELECT id, timestamp, title, content FROM shards WHERE enc = 1"
    args: tuple = ()
    if tag:
        sql += " AND tags LIKE ? ESCAPE '!'"
        args += (f"%{_like_escape(tag)}%",)
    if domain:
        # An explicit domain is an exclusive boundary, as in core.retrieve.
        sql += " AND domain_key = ?"
        args += (domain,)
    for index in range(1, core.MAX_DB_COUNT + 1):
        if not core.get_db_path(index).exists():
            continue
        try:
            conn = core.get_connection(index)
        except Exception as exc:  # locked, unreadable
            skipped.append({"db": index, "error": f"{type(exc).__name__}: {str(exc)[:80]}"})
            continue
        try:
            for row in conn.execute(sql, args):
                yield index, row
        except sqlite3.OperationalError as exc:
            if "no such column" not in str(exc):
                skipped.append({"db": index, "error": f"OperationalError: {str(exc)[:80]}"})
        except sqlite3.Error as exc:
            skipped.append({"db": index, "error": f"{type(exc).__name__}: {str(exc)[:80]}"})
        finally:
            conn.close()


def search_private(query: str, limit: int = DEFAULT_LIMIT, *,
                   tag: Optional[str] = None, domain: Optional[str] = None) -> Dict[str, Any]:
    """Rank encrypted shards that contain every word of ``query``."""
    from . import private_vault as pv  # pylint: disable=import-outside-toplevel
    terms = terms_of(query)
    report: Dict[str, Any] = {"query": query, "domain": domain, "scanned": 0, "unreadable": 0,
                              "skipped": [], "matches": [], "error": None}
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
    for index, (shard_id, stamp, title, body) in _encrypted_rows(tag, report["skipped"], domain):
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


def _exit_code(report: Dict[str, Any]) -> int:
    """0 = searched everything (hits or a true miss); 1 = could not search;
    2 = nothing found but some database could not be searched, so the miss is
    not trustworthy (a script must not read it as 'absent')."""
    if report["error"]:
        return 1
    return 2 if report["skipped"] and not report["matches"] else 0


def run_cli(args) -> int:
    """``nougen search --private <words>``."""
    limit = getattr(args, "limit", None)
    domain = getattr(args, "domain", None)
    report = search_private(args.query, limit if isinstance(limit, int) else DEFAULT_LIMIT,
                            domain=domain if isinstance(domain, str) and domain else None)
    if getattr(args, "json", False) is True:
        # stderr, so the JSON on stdout stays machine-readable.
        print("WARNING: this output contains DECRYPTED text; redirecting it to a file "
              "writes plaintext to disk.", file=sys.stderr)
        print(json.dumps(report, indent=2, default=str))
        return _exit_code(report)
    if report["error"]:
        print(f"Private search failed: {report['error']}")
        return _exit_code(report)
    shown, total = len(report["matches"]), report.get("total_matches", 0)
    scope = f" in domain '{report['domain']}'" if report.get("domain") else ""
    print(f"{total} match(es){scope} in {report['scanned']} encrypted shard(s) "
          "(decrypted in memory on this machine; nothing stored or sent).")
    if report["unreadable"]:
        print(f"WARNING: {report['unreadable']} shard(s) could not be decrypted with this key.")
    if report["skipped"]:
        dbs = ", ".join(f"db{d['db']}" for d in report["skipped"])
        print(f"WARNING: {len(report['skipped'])} database(s) could not be searched ({dbs}); "
              "a miss does not mean the chat is absent.")
    for i, m in enumerate(report["matches"], 1):
        print(f"[{i}] {m['title']}  ({m['ref']}, {str(m['timestamp'])[:10]}, score {m['score']})")
        print(f"    {m['snippet']}")
    if total > shown:
        print(f"... {total - shown} more; use --limit to see them.")
    return _exit_code(report)
