"""Living cheat sheet: rank what is true now first, keep everything that was true.

Operator formula (2026-12-28), per fact f, query q, time t:

    S = Rel(f,q) * D(t - t_event) * P(f) * L(f) * (1 - Sup(f)) * U(f)

``core.retrieve`` already owned Rel (rank fusion) and most of P
(``recall_prior_multiplier``). This module holds the rest, and derives it from
settings that already exist instead of adding new lists:

* authority comes from the recall prior table and the consolidation lock tags;
* the fade rate is one base half-life scaled by one ratio per authority step;
* a replacement is only believed when the link checks out (see ``resolve``).

Two rules from the operator's review: a replaced shard is never deleted or
rewritten, and no fact can replace one of higher authority; that pair stays a
conflict for the operator to rule on.

``NOUGEN_LIVING_RANK`` picks the parts: unset = all, ``0`` = none (the ranking
from before this module), or a comma list such as ``supersession,fade``.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .conflict_set import _env_float
from .consolidate import _LOCK_TAGS, _tokens

log = logging.getLogger(__name__)

PARTS = ("match", "supersession", "fade", "length", "utility", "federation")

#: Authority steps. Order is all that matters; the numbers are only its index.
MIRROR, PLAIN, RULING, LOCKED = 0, 1, 2, 3

_FALLBACK_HALF_LIFE_DAYS = 30.0
_FALLBACK_HALF_LIFE_RATIO = 12.0
_FALLBACK_FADE_FLOOR = 0.1
UTILITY_MIN, UTILITY_MAX = 0.5, 1.5
#: The highest value a suppressing write leaves in utility_score (forget, retract, unlearn).
SUPPRESSED = 0.0001
#: Places a shard directly under the one that outranks it without moving it further.
JUST_BELOW = 0.99
#: Word stems two linked shards must share, as a count and as a part of the shorter one.
_MIN_SHARED_STEMS, _MIN_SHARED_PART = 2, 0.1
_STEM = 5
_COMMON = frozenset("about after also been before could does each every from have into just more most only other "
                    "over same should since some such than that their them then there these they this those through "
                    "under until very were what when where which while will with would your correction shard".split())

#: The question itself asks for the past: nothing is gated or faded for it.
HISTORY_CUE = re.compile(
    r"\b(used to|previous(?:ly)?|former(?:ly)?|originally|histor(?:y|ical(?:ly)?)|superseded|"
    r"no longer|back then|at the time|as of|timeline|changelog)\b", re.I)

_TAG_LINK = re.compile(r"^\s*supersedes:\s*(?:shard:)?(\d+)\s*@\s*db\s*(\d+)(?:\s*@\s*([\w.-]+))?\s*$", re.I)
#: How lanes really write a correction: the verb and the reference share the title.
_TITLE_LINK = re.compile(
    r"^\W*(?:correction(?:\s+(?:to|of|for))?|corrects|supersedes|replaces)\W+(?:the\s+)?(?:shard\W*)?"
    r"(\d+)\s*@\s*db\s*(\d+)(?:\s*@\s*([\w.-]+))?", re.I)
#: A clock time in the title marks a point-in-time reading ("Tunnel check 21:05 EST").
_CLOCK_TITLE = re.compile(r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b")
_DEAD_TAGS = {"retracted", "tombstone", "forgotten"}

#: Partial index so finding every replacement never scans the vault. The query
#: must repeat this text exactly or SQLite will not use the index.
LINK_PREDICATE = "instr(tags, 'supersedes:') > 0 OR instr(lower(title), '@db') > 0"
LINK_INDEX = "shards_replacing"
LINK_INDEX_SQL = f"CREATE INDEX IF NOT EXISTS {LINK_INDEX} ON shards(id) WHERE {LINK_PREDICATE}"

Key = Tuple[int, int]  # (db index, shard id)
Link = Tuple[Key, bool, bool]  # (replacing shard, may remove the old one, pinned to this node)
#: Rows with an id this close to a target form its control group (see _same_subject).
CONTROL_SPAN = 10
#: Above this many rows the link index is left to the node's warm-up.
INLINE_INDEX_ROWS = 5000


def on(part: str) -> bool:
    raw = os.environ.get("NOUGEN_LIVING_RANK")
    if raw is None:
        return True
    raw = raw.strip().lower()
    if raw in ("0", "false", "no", "off", "none"):
        return False
    return raw in ("", "1", "true", "yes", "on", "all") or part in {p.strip() for p in raw.split(",")}


def asks_for_history(query: str) -> bool:
    return bool(HISTORY_CUE.search(query or ""))


def tags_of(item: Dict[str, Any]) -> List[str]:
    raw = item.get("tags")
    if isinstance(raw, (list, tuple, set)):
        return [str(t) for t in raw]
    if not raw:
        return []
    try:
        parsed = json.loads(str(raw))
        if isinstance(parsed, list):
            return [str(t) for t in parsed]
    except ValueError:
        pass
    return [t.strip() for t in str(raw).split(",") if t.strip()]


def authority(item: Dict[str, Any]) -> int:
    """How much a shard's word counts, read off the settings that already say so."""
    from . import core  # pylint: disable=import-outside-toplevel
    tags = {t.strip().lower() for t in tags_of(item)}
    kind = str(item.get("event_type") or "").strip().lower()
    if tags & _LOCK_TAGS or kind in _LOCK_TAGS or item.get("is_canon_lock"):
        return LOCKED
    kinds, tag_weights = core.recall_kind_weights(), core.recall_tag_weights()
    weight = kinds.get(kind, 1.0)
    if weight < 1.0 or any(tag_weights.get(t, 1.0) < 1.0 for t in tags):
        return MIRROR
    return RULING if weight > 1.0 else PLAIN


# --- Rel: how strong the match is, not only its place in line ---------------
def match_strengths(items: List[Dict[str, Any]], query: str, sim_floor: float) -> List[float]:
    """Best evidence per candidate in [0, 1].

    Rank fusion scores place 1 and place 10 within 15% of each other, so a shard
    holding every rare word of the question lost to a newer one sharing only
    "how" and "the". Either lane may vouch in full: the share of the question's
    distinctive words the shard holds (squared: half the words is far less than half
    an answer), or cosine above ``sim_floor`` (unrelated
    text already scores near it) relative to the pool's best.

    Words are weighed by rarity over the candidate pool, the measure the fleet
    connector re-ranks with, so node and connector agree. Raw BM25 is not used:
    each database keeps its own word statistics, and in a small one a perfect
    match scores near zero."""
    texts = [f"{it.get('title') or ''}\n{it.get('content') or ''}".lower() for it in items]
    weigh: Dict[str, float] = {}
    for word in dict.fromkeys(w.strip("._") for w in re.findall(r"[\w.]+", (query or "").lower())):
        holders = sum(word in text for text in texts) if len(word) > 1 else 0
        if holders:
            weigh[word] = math.log(1 + len(texts) / holders)
    total = sum(weigh.values())
    cosine = [max(0.0, float(s) - sim_floor) if isinstance(s := it.get("_vec_sim"), (int, float)) else 0.0
              for it in items]
    best = max(cosine, default=0.0)
    out = [max((sum(v for w, v in weigh.items() if w in text) / total) ** 2 if total else 0.0, c / best if best else 0.0)
           for text, c in zip(texts, cosine)]
    if not any(out):
        return [1.0] * len(items)  # nothing to tell them apart by; leave the order to the other factors
    # A replacement answers for the shard that matched.
    place = {(it.get("_db_index"), it.get("id")): n for n, it in enumerate(items)}
    for n, it in enumerate(items):
        target = place.get(it.get("_replaced_by"))
        if target is not None and it.get("_hands_over"):
            out[target] = max(out[target], out[n])
    return out


# --- D: fade by event age, at the pace of the kind of fact ------------------
def half_life_days(item: Dict[str, Any]) -> float:
    """Base half-life, one ratio slower per authority step above plain, one ratio
    faster for a point-in-time reading. Near zero fade for a lock, never exactly
    zero, so the newer of two equal locks still leads."""
    base = max(_env_float("NOUGEN_RECALL_HALF_LIFE_DAYS", _FALLBACK_HALF_LIFE_DAYS), 0.01)
    ratio = max(_env_float("NOUGEN_RECALL_HALF_LIFE_RATIO", _FALLBACK_HALF_LIFE_RATIO), 1.0)
    level = authority(item)
    if level > PLAIN:
        return base * ratio ** (level - PLAIN)
    return base / ratio if _CLOCK_TITLE.search(str(item.get("title") or "")) else base


def fade(item: Dict[str, Any], now: datetime) -> float:
    floor = min(max(_env_float("NOUGEN_RECALL_FADE_FLOOR", _FALLBACK_FADE_FLOOR), 0.0), 1.0)
    when = _when(item)
    if when is None:
        return 1.0
    return max(floor, 0.5 ** (max(0.0, (now - when).total_seconds() / 86400.0) / half_life_days(item)))


# --- U: helpfulness, bounded -------------------------------------------------
def bounded_utility(raw: Any) -> float:
    """The stored counter only ever grows, so read it through the [0.5, 1.5] band.
    Read-side on purpose: no stored score is rewritten."""
    try:
        value = float(raw) if raw is not None else 1.0
    except (TypeError, ValueError):
        return 1.0
    return min(UTILITY_MAX, max(UTILITY_MIN, value))


def usefulness(stored: Any, marked: Optional[float]) -> float:
    """U(f): only what people marked counts, plus the floor of a suppressed shard.

    ``stored`` (the utility_score column) mixes marks with import defaults and nightly
    decay, so on a real vault it mostly says how a shard arrived and how old it is. It is
    read for one thing: forget, retract and unlearn write a value at or under SUPPRESSED.
    ``marked`` comes from history.mark_scores(); None means nobody marked it.
    """
    try:
        if stored is not None and float(stored) <= SUPPRESSED:
            return UTILITY_MIN
    except (TypeError, ValueError):
        pass
    return bounded_utility(marked)


# --- L: length guard that cannot bury a ruling -------------------------------
def length_guard(item: Dict[str, Any], density: float, typical: float) -> float:
    """A ruling is often the shortest record there is ("108 is canon"), so it is
    never scored below the typical density of the shards it competes with."""
    guard = max(0.25, density)
    return max(guard, typical) if authority(item) >= RULING else guard


# --- Sup: checked replacement links ------------------------------------------
def _when(item: Dict[str, Any]) -> Optional[datetime]:
    try:
        when = datetime.fromisoformat(str(item.get("timestamp") or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def links_in(item: Dict[str, Any], node: str = "") -> List[Link]:
    """[(target key, whole, pinned)] this shard says it replaces.

    Every node numbers its own rows, so ``id@dbN`` written on one names an
    unrelated row on another. ``pinned`` means the link carries this node's name
    (``supersedes:<id>@db<N>@<node>``, what consolidation stamps); one that carries
    another node's name is not ours. ``whole`` means the link may take the old
    shard out of the answer: a pinned tag only. An unpinned tag, or a correction
    named in the title (it may fix only part), can at most rank above it."""
    found: List[Link] = []
    matches = [(m, True) for t in tags_of(item) if (m := _TAG_LINK.match(t))]
    title = _TITLE_LINK.match(str(item.get("title") or ""))
    if title:
        matches.append((title, False))
    for m, tag in matches:
        named = (m.group(3) or "").lower()
        pinned = bool(named) and named == node.lower()
        if named and not pinned:
            continue
        key = (int(m.group(2)), int(m.group(1)))
        if key not in [f[0] for f in found]:
            found.append((key, tag and pinned, pinned))
    return found


def _stems(item: Dict[str, Any]) -> Set[str]:
    words = _tokens(f"{item.get('title') or ''} {item.get('content') or ''}") - _COMMON
    return {w[:_STEM] for w in words if not w.isdigit()}


def _alive(item: Dict[str, Any], now: datetime) -> bool:
    if {t.lower() for t in tags_of(item)} & _DEAD_TAGS or str(item.get("title") or "").startswith("[RETRACTED]"):
        return False
    until = _when({"timestamp": item.get("valid_until")}) if item.get("valid_until") else None
    return until is None or until >= now


def _same_subject(new: Set[str], chain: List[Set[str]], controls: List[Set[str]]) -> bool:
    """Is ``new`` about what the chain is about, more than about any unrelated row?

    Shared words alone prove little: in one fleet's vocabulary 58% of random pairs
    passed (measured on a live vault). So the target must also beat a control
    group, the rows stored next to it, on words weighed by how rare they are in
    that group. A link that names another node's row by accident points at a
    random row, and a random row seldom beats twenty others."""
    if not any(len(new & old) >= _MIN_SHARED_STEMS
               and len(new & old) >= _MIN_SHARED_PART * min(len(new), len(old)) for old in chain):
        return False
    if not controls:
        return True
    rows = chain + controls

    def rarity(words: Set[str]) -> float:
        return sum(math.log(1 + len(rows) / max(1, sum(w in r for r in rows))) ** 2 for w in sorted(words))

    def likeness(old: Set[str]) -> float:
        return rarity(new & old) / math.sqrt(rarity(new) * rarity(old)) if new & old else 0.0
    return max(map(likeness, chain)) > max(map(likeness, controls))


def resolve(items: List[Dict[str, Any]], links: Dict[Key, List[Link]],
            load: Callable[[Key], Optional[Dict[str, Any]]],
            admissible: Callable[[Dict[str, Any], Dict[str, Any]], bool],
            now: datetime, lead: bool = True,
            neighbours: Callable[[Key], List[Dict[str, Any]]] = lambda key: [],
            may_replace: Callable[[Dict[str, Any]], bool] = lambda new: True) -> List[Dict[str, Any]]:
    """Mark replaced candidates and return the replacements recall had missed.

    ``links`` maps a target to the (key, whole, pinned) shards that claim to
    replace it. Sets on the old shard ``_replaced_by`` (key) and
    ``_replaced_whole``; on a claim that lacks authority ``_outranked_by``.
    Follows a chain to the newest live end; every step must be strictly newer, so
    a loop cannot form. The replacement takes over the old shard's match, unless
    ``lead`` is False (a question about the past), when it only comes along
    directly behind it. A shard ``may_replace`` refuses can never take over, but
    one recall already found still ranks below the fact it disputes."""
    have: Dict[Key, Dict[str, Any]] = {(it["_db_index"], it["id"]): it for it in items
                                       if isinstance(it.get("_db_index"), int) and isinstance(it.get("id"), int)}
    added: List[Dict[str, Any]] = []
    cache: Dict[Key, Optional[Dict[str, Any]]] = {}

    def get(key: Key) -> Optional[Dict[str, Any]]:
        if key in have:
            return have[key]
        if key not in cache:
            cache[key] = load(key)
        return cache[key]

    def checks_out(new: Dict[str, Any], old: Dict[str, Any], old_key: Key, new_key: Key,
                   chain: List[Set[str]], pinned: bool) -> bool:
        t_new, t_old = _when(new), _when(old)
        if t_new is None or t_old is None or t_new <= t_old or not _alive(new, now):
            return False
        controls = [] if pinned else [_stems(r) for r in neighbours(old_key)
                                      if (old_key[0], r.get("id")) not in (old_key, new_key)]
        return _same_subject(_stems(new), chain, controls)

    for key, old in list(have.items()):
        if key not in links:
            continue
        current_key, current, whole, replaced = key, old, True, None
        chain = [_stems(old)]
        while True:
            best = None
            for new_key, link_whole, pinned in links.get(current_key, ()):
                new = get(new_key)
                if (new is None or not admissible(new, old)
                        or not checks_out(new, current, current_key, new_key, chain, pinned)):
                    continue
                allowed = may_replace(new)
                if not allowed and new_key not in have:
                    continue
                if allowed and authority(new) >= authority(current):
                    if best is None or (_when(new), new_key) > (_when(best[1]), best[0]):
                        best = (new_key, new, link_whole)
                elif current is old:
                    if new_key in have:
                        have[new_key]["_outranked_by"] = key
                    old.setdefault("supersede_conflict", []).append(_ref(new_key))
            if best is None:
                break
            current_key, current, link_whole = best
            whole, replaced = whole and link_whole, current_key
            chain.append(_stems(current))
        if replaced is None:
            continue
        old["_replaced_by"], old["_replaced_whole"] = replaced, whole
        old["superseded_by"], old["_hands_over"] = _ref(replaced), lead
        if replaced not in have:
            have[replaced] = dict(current, final_score=old.get("final_score", 0.0) * (1.0 if lead else JUST_BELOW))
            added.append(have[replaced])
        elif lead:
            have[replaced]["final_score"] = max(have[replaced].get("final_score", 0.0), old.get("final_score", 0.0))
        _hand_over_evidence(old, have[replaced])
        have[replaced].setdefault("supersedes", []).append(_ref(key))
    return added


def _hand_over_evidence(old: Dict[str, Any], new: Dict[str, Any]) -> None:
    """A replacement answers for the shard that matched, so the evidence floor must
    judge it on that match, whether recall had already found it or not."""
    for flag in ("_lex_hit", "_lex_partial"):
        if old.get(flag):
            new[flag] = True
    if "_vec_sim" in old:
        sims = [s for s in (old["_vec_sim"], new.get("_vec_sim")) if s is not None]
        new["_vec_sim"] = max(sims) if sims else None


def _ref(key: Key) -> str:
    return f"{key[1]}@db{key[0]}"


def settle(items: List[Dict[str, Any]], score_field: str) -> None:
    """Put each replaced shard, and each claim without the authority to replace,
    directly below the shard that outranks it. An exact title or id asks for that
    very shard, so it is never moved."""
    have = {(it.get("_db_index"), it.get("id")): it for it in items}
    pairs = [(it, over) for it in items if not (it.get("_title_exact") or it.get("_token_exact"))
             and (over := have.get(it.get("_replaced_by")) or have.get(it.get("_outranked_by"))) is not None]
    # A cap can lower a shard that others sit below, so repeat until nothing moves.
    # Every step up has more authority, or equal authority and a newer date, so no
    # loop can form and the longest chain bounds the passes.
    for _ in pairs:
        moved = False
        for it, over in pairs:
            cap = over[score_field] * JUST_BELOW
            if it[score_field] > cap:
                it[score_field], moved = cap, True
        if not moved:
            break


def drop_replaced(survivors: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Take a shard replaced as a whole out of the active answer. Call this after
    the evidence floor: it goes only when its replacement is really in the answer."""
    present = {(it.get("_db_index"), it.get("id")) for it in survivors}
    return [it for it in survivors
            if not (it.get("_replaced_whole") and it.get("_replaced_by") in present)
            or it.get("_title_exact") or it.get("_token_exact")]
