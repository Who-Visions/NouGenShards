"""Progressive tool disclosure: search a tool catalog instead of listing it.

The MCP ``tools/list`` of a full node carries every tool schema, and a client
re-reads that block on every turn. This module keeps the catalog server side and
lets an agent pull only what the task needs: ``search`` returns one line per
match, ``describe`` returns one full schema. Ranking is plain BM25 over tool
name, description and parameter names, stdlib only: no embeddings, no hosted
model, no network. Deterministic: equal scores sort by tool name.

The wire profile that hides the full list lives in ``mcp_lazy_tools.py``.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any, Dict, Iterable, List, Optional

# Tools that make up the discovery surface itself. They are never returned as
# search hits (an agent that can already see them gains nothing from them).
META_TOOLS = ("tool_search", "tool_describe", "tool_call")

# Ranking constants. Env-free on purpose: they are BM25 textbook defaults and
# NAME_BOOST is the one knob that matters (a name hit outranks a prose hit).
BM25_K1 = 1.5
BM25_B = 0.75
NAME_BOOST = 3
MIN_PREFIX = 3  # a query token this long also matches terms that start with it
SUMMARY_CHARS = 140

_TOKEN = re.compile(r"[a-z0-9]+")

# Filler that appears in nearly every description and would otherwise outweigh
# the one word that matters in a natural-language query ("work to another lane").
_STOP = frozenset(
    "a an and any are as at be by can do for from has have how i in into is it its me my of on or "
    "that the this to up use used uses using want what when which with you your another".split()
)


def _tokens(text: Any) -> List[str]:
    """Lower-case alphanumeric runs; underscores and punctuation split."""
    return _TOKEN.findall(str(text or "").lower())


def _query_tokens(text: Any) -> List[str]:
    """Query terms with filler removed; if nothing is left, keep the raw terms
    so a query made only of common words still searches."""
    raw = _tokens(text)
    return [t for t in raw if t not in _STOP] or raw


def _summary(description: Any) -> str:
    """First non-empty line of the description, trimmed to SUMMARY_CHARS."""
    for line in str(description or "").splitlines():
        line = line.strip()
        if line:
            return line if len(line) <= SUMMARY_CHARS else line[: SUMMARY_CHARS - 1].rstrip() + "…"
    return ""


def _param_names(schema: Any) -> List[str]:
    props = schema.get("properties") if isinstance(schema, dict) else None
    return [p for p in props if isinstance(p, str)] if isinstance(props, dict) else []


class ToolIndex:
    """BM25 index over a list of tool descriptors.

    A descriptor is a dict with ``name`` and optionally ``description`` and
    ``inputSchema``. Entries without a string name are skipped, never fatal.
    """

    def __init__(self, tools: Iterable[Dict[str, Any]]):
        self._tools: Dict[str, Dict[str, Any]] = {}
        self._tf: Dict[str, Counter] = {}
        self._len: Dict[str, int] = {}
        df: Counter = Counter()
        for t in tools:
            name = t.get("name") if isinstance(t, dict) else None
            if not isinstance(name, str) or not name or name in META_TOOLS:
                continue
            terms = _tokens(name) * NAME_BOOST + _tokens(t.get("description"))
            for p in _param_names(t.get("inputSchema")):
                terms += _tokens(p)
            tf = Counter(terms)
            self._tools[name] = t
            self._tf[name] = tf
            self._len[name] = sum(tf.values())
            df.update(tf.keys())
        self._df = df
        n = len(self._tools)
        self._avg = (sum(self._len.values()) / n) if n else 0.0

    def __len__(self) -> int:
        return len(self._tools)

    def names(self) -> List[str]:
        return sorted(self._tools)

    def _idf(self, term: str) -> float:
        n, d = len(self._tools), self._df.get(term, 0)
        return math.log(1.0 + (n - d + 0.5) / (d + 0.5))

    def search(self, query: str, limit: int = 5) -> List[Dict[str, Any]]:
        """Top ``limit`` tools for ``query``, best first.

        Each hit is ``{"name", "summary", "score"}``; the schema stays on the
        server until ``describe`` asks for it. An empty query returns nothing,
        not the whole catalog.
        """
        q = _query_tokens(query)
        if not q or not self._tools:
            return []
        limit = max(1, min(int(limit or 5), 20))
        # A query token matches a term exactly, or by prefix once it is long
        # enough that the prefix is not noise ("recal" finds "recall").
        expand: Dict[str, List[str]] = {}
        for qt in set(q):
            expand[qt] = [t for t in self._df if t == qt or (len(qt) >= MIN_PREFIX and t.startswith(qt))]
        scored = []
        for name, tf in self._tf.items():
            norm = 1.0 - BM25_B + BM25_B * (self._len[name] / self._avg if self._avg else 1.0)
            score = 0.0
            for qt in q:
                for term in expand[qt]:
                    f = tf.get(term, 0)
                    if f:
                        score += self._idf(term) * (f * (BM25_K1 + 1.0)) / (f + BM25_K1 * norm)
            if score > 0:
                scored.append((-score, name))
        scored.sort()
        return [
            {"name": name, "summary": _summary(self._tools[name].get("description")), "score": round(-neg, 3)}
            for neg, name in scored[:limit]
        ]

    def describe(self, name: str) -> Optional[Dict[str, Any]]:
        """Full descriptor for one tool, or None if the catalog has no such tool."""
        t = self._tools.get(name) if isinstance(name, str) else None
        if t is None:
            return None
        return {
            "name": name,
            "description": t.get("description") or "",
            "inputSchema": t.get("inputSchema") or {},
        }
