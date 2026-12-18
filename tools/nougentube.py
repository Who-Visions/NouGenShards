"""NouGenTube — YouTube URLs/playlists -> transcripts -> era-stamped shards.

Recomposition of a proven ingest pipeline (tiered transcript fetch, playlist
expansion, Recursive-512 splitting, verbatim preservation) with the grid as
the sink: each video becomes one or more shards captured at the video's TRUE
publish date via ``capture(original_timestamp=...)``, tagged ``tube:<id>`` so
the exact-id dedupe gate can short-circuit re-ingestion.

Usage:
  python tools/nougentube.py <video-or-playlist-url> [--dry-run] [--limit N]
  python tools/nougentube.py --manifest sources.json [--dry-run] [--limit N]

Manifest shape: {"sources": [{"url": "...", "title": "...", "channel": "..."}]}
Adding a channel/video is one manifest entry — config, not code. Manifest runs
keep a resume state file so a crashed run heals on restart.

Design commitments (recorded defects in the ancestor pipeline, fixed here):
  * ``--dry-run`` ACTUALLY gates every write: no shard capture, no state-file
    update, nothing persistent. A dry run that writes is a defect, not a mode.
  * The dedupe gate keys on the EXACT video id (``tube:<id>`` tag), never on
    semantic similarity — near-miss text must not silently block an ingest.
  * Playlists are first-class: a playlist URL expands and each entry runs the
    full per-video pipeline.
  * A failed transcript never aborts a batch: both fetch tiers failing yields
    a metadata-only stub shard tagged ``no-transcript``. An unobtainable
    publish date captures at now (no invented dates) tagged ``era-unknown``.

Environment (env -> default, every fallback logged via --print-config):
  NOUGEN_TUBE_MAX_SHARD_CHARS   max content chars per shard   (default 30000)
  NOUGEN_TUBE_SPLIT_OVERLAP     split overlap chars           (default 2000)
  NOUGEN_TUBE_EXTRACT_CHARS     first-pass extract size       (default 2000)
  NOUGEN_TUBE_EVENT_TYPE        shard event type              (default INGEST)
  NOUGEN_TUBE_LANGS             ';'-separated caption langs   (default en;en-US;en-GB)
  NOUGEN_TUBE_STATE             resume state path             (default <manifest>.state.json)
  NGS_NODE_URL / NGS_NODE_TOKEN optional node for the dedupe gate; without
                                them the gate scans the local grid directly.

Deps (optional extra ``[tube]``): youtube-transcript-api, yt-dlp. Both are
lazy-loaded so the missing-deps failure mode is a clear message, not a crash
at import time.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import time
import json
import logging
import os
import re
import sys
import tempfile
import threading
import urllib.parse
import urllib.request
import uuid
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Sequence

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

logging.basicConfig(level=os.environ.get("NOUGEN_TUBE_LOG_LEVEL", "INFO"),
                    format="%(levelname)s %(message)s")
logger = logging.getLogger("nougentube")

_CONFIG_SOURCES: List[Tuple[str, Any, str]] = []


def _env(name: str, default, cast=str):
    """Env-first resolution with the fallback logged, never silent."""
    raw = os.environ.get(name)
    if raw is not None and str(raw).strip() != "":
        try:
            value, source = cast(raw), "env"
        except (TypeError, ValueError):
            logger.warning("%s=%r not a valid %s; using default %r",
                           name, raw, cast.__name__, default)
            value, source = default, "default(bad-env)"
    else:
        value, source = default, "default"
    _CONFIG_SOURCES.append((name, value, source))
    return value


MAX_SHARD_CHARS = _env("NOUGEN_TUBE_MAX_SHARD_CHARS", 30000, int)
SPLIT_OVERLAP = _env("NOUGEN_TUBE_SPLIT_OVERLAP", 2000, int)
EXTRACT_CHARS = _env("NOUGEN_TUBE_EXTRACT_CHARS", 2000, int)
EVENT_TYPE = _env("NOUGEN_TUBE_EVENT_TYPE", "INGEST")
LANGS = [l.strip() for l in
         _env("NOUGEN_TUBE_LANGS", "en;en-US;en-GB").split(";") if l.strip()]
DELAY_S = _env("NOUGEN_TUBE_DELAY_S", 12.0, float)

_VIDEO_ID_RE = re.compile(
    r"(?:youtu\.be/|youtube\.com/(?:watch\?(?:[^#]*&)?v=|shorts/|embed/|live/))"
    r"([A-Za-z0-9_-]{11})")


# ---------------------------------------------------------------- URL parsing

def extract_video_id(url: str) -> Optional[str]:
    m = _VIDEO_ID_RE.search(url or "")
    return m.group(1) if m else None


def is_search(url: str) -> bool:
    """True for a YouTube search-results page (/results?search_query=...)."""
    try:
        u = urllib.parse.urlparse(url or "")
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    if not (host == "youtube.com" or host.endswith(".youtube.com")):
        return False
    return u.path.rstrip("/") == "/results" and bool(
        urllib.parse.parse_qs(u.query).get("search_query"))


def canonical_search_url(url: str) -> str:
    """Normalize any accepted search URL (m./music. hosts, trailing slash) to the form yt-dlp's extractor matches."""
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    keep = {k: v[0] for k, v in q.items() if k in ("search_query", "sp") and v}
    return "https://www.youtube.com/results?" + urllib.parse.urlencode(keep)


def is_playlist(url: str) -> bool:
    """A multi-video job: a playlist (list= and no single video id) or a search-results page.

    Search pages expand through expand_playlist() like playlists, so every caller gets them via this one gate."""
    if is_search(url):
        return True
    return "list=" in (url or "") and extract_video_id(url) is None


def _entry_meta(e: Dict[str, Any], vid: str) -> Dict[str, Any]:
    """Flat-extraction entry -> compact result row; empty/None fields are dropped, never emitted as noise."""
    row = {
        "url": f"https://www.youtube.com/watch?v={vid}",
        "id": vid,
        "title": e.get("title"),
        "channel": e.get("channel") or e.get("uploader"),
        "views": e.get("view_count"),
        "duration_s": e.get("duration"),
        "live": True if e.get("live_status") == "is_live" else None,
    }
    return {k: v for k, v in row.items() if v not in (None, "")}


def expand_entries(url: str) -> List[Dict[str, Any]]:
    """Playlist or search URL -> ordered rows with url/id plus title, channel, views, duration_s, live when known."""
    import yt_dlp  # lazy: optional [tube] extra
    opts = {"extract_flat": "in_playlist", "quiet": True, "no_warnings": True,
            "skip_download": True}
    if is_search(url):
        # Searches are unbounded; cap the expansion (env NOUGEN_TUBE_SEARCH_MAX, resolved at call time).
        opts["playlistend"] = max(1, _env("NOUGEN_TUBE_SEARCH_MAX", 25, int))
        url = canonical_search_url(url)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    rows = []
    for e in (info or {}).get("entries") or []:
        vid = e.get("id") if isinstance(e, dict) else None
        # Channel tabs nest playlists here; their ids are not video ids.
        if vid and _STRICT_ID_RE.match(vid):
            rows.append(_entry_meta(e, vid))
    return rows


def rank_entries(rows: List[Dict[str, Any]], sort: str = "relevance", min_views: int = 0) -> List[Dict[str, Any]]:
    """Filter by min_views and order by relevance (source order, default), views, duration or title.

    Rows missing the sort key keep their relative order after the ones that have it."""
    out = [r for r in rows if not min_views or (r.get("views") or 0) >= min_views]
    keys = {"views": ("views", True), "duration": ("duration_s", True), "title": ("title", False)}
    if sort in keys:
        field, desc = keys[sort]
        have = sorted((r for r in out if r.get(field) is not None),
                      key=lambda r: (str(r[field]).lower() if field == "title" else r[field]), reverse=desc)
        out = have + [r for r in out if r.get(field) is None]
    elif sort not in ("", "relevance"):
        raise ValueError(f"unknown sort {sort!r}; use relevance, views, duration or title")
    return out


def prepare_rows(url: str, sort: str = "relevance", min_views: int = 0) -> Tuple[List[Dict[str, Any]], int]:
    """Rows to process for a URL plus the pre-filter total.

    A playlist/search with no videos at all raises ValueError; rows removed by min_views are NOT an error
    (returns ([], total) so callers can report an empty, successful result)."""
    if not is_playlist(url):
        return [{"url": url}], 1
    raw = expand_entries(url)
    if not raw:
        raise ValueError("the YouTube playlist did not contain any videos")
    return rank_entries(raw, sort=sort, min_views=max(0, int(min_views))), len(raw)


def expand_playlist(url: str) -> List[str]:
    """Playlist or search URL -> ordered list of video URLs (flat extraction, no media)."""
    return [r["url"] for r in expand_entries(url)]


# ------------------------------------------------------------------- fetching

def _fetch_via_transcript_api(video_id: str) -> Optional[str]:
    """Tier 1: youtube-transcript-api. Returns timestamped text or None."""
    try:
        from youtube_transcript_api import YouTubeTranscriptApi  # lazy
        api = YouTubeTranscriptApi()
        fetched = api.fetch(video_id, languages=LANGS)
        lines = []
        for entry in fetched:
            start = getattr(entry, "start", None)
            text = (getattr(entry, "text", "") or "").replace("\n", " ").strip()
            if isinstance(entry, dict):  # older API shape
                start, text = entry.get("start", 0), (entry.get("text") or "").replace("\n", " ").strip()
            if text:
                stamp = f"[{int((start or 0) // 60):02d}:{int((start or 0) % 60):02d}]"
                lines.append(f"{stamp} {text}")
        return "\n\n".join(lines) or None
    except Exception as exc:  # noqa: BLE001 — any tier-1 failure falls to tier 2
        logger.info("tier-1 transcript-api failed for %s: %s", video_id, exc)
        return None


def _fetch_via_innertube(video_id: str) -> Optional[str]:
    """Tier 1b: YouTube's own player endpoint, caption tracks picked manual-first (see nougentube_study)."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import nougentube_study as study  # sibling module, stdlib only
        return study.fetch_via_innertube(video_id, LANGS)
    except Exception as exc:  # noqa: BLE001 - any failure falls to the next tier
        logger.info("tier-1b innertube failed for %s: %s", video_id, exc)
        return None


_STRICT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_VTT_TAG_RE = re.compile(r"<[^>]*>")
_VTT_TS_RE = re.compile(r"^(\d+):(\d\d):(\d\d)\.\d+\s+-->")


def _parse_vtt(text: str) -> str:
    """Minimal VTT -> timestamped transcript (no extra dependency).

    Rolling captions repeat a line in the next cue, so a line is dropped only
    when it was in the previous cue or this one. The same words spoken again
    later stay in the transcript."""
    lines: List[str] = []
    previous_cue: set = set()
    this_cue: set = set()
    stamp = "[00:00]"
    for raw in text.splitlines():
        line = raw.strip()
        m = _VTT_TS_RE.match(line)
        if m:
            h, mnt, s = int(m.group(1)), int(m.group(2)), int(m.group(3))
            total = h * 3600 + mnt * 60 + s
            stamp = f"[{total // 60:02d}:{total % 60:02d}]"
            previous_cue, this_cue = this_cue, set()
            continue
        if not line or line in ("WEBVTT",) or line.startswith(("Kind:", "Language:", "NOTE")):
            continue
        clean = _VTT_TAG_RE.sub("", line)
        clean = clean.replace("&amp;", "&").replace("&gt;", ">").replace("&lt;", "<").strip()
        if not clean:
            continue
        if clean not in previous_cue and clean not in this_cue:
            lines.append(f"{stamp} {clean}")
        this_cue.add(clean)
    return "\n\n".join(lines)


def _fetch_via_ytdlp(url: str) -> Optional[str]:
    """Tier 2: yt-dlp auto/manual subs, parsed from VTT in a temp dir."""
    try:
        import yt_dlp  # lazy
        with tempfile.TemporaryDirectory(prefix="nougentube_") as tmp:
            opts = {
                "skip_download": True,
                "writesubtitles": True,
                "writeautomaticsub": True,
                "subtitleslangs": LANGS,
                "subtitlesformat": "vtt",
                "outtmpl": os.path.join(tmp, "sub"),
                "quiet": True,
                "no_warnings": True,
            }
            with yt_dlp.YoutubeDL(opts) as ydl:
                try:
                    ydl.download([url])
                except Exception as exc:  # noqa: BLE001
                    logger.info("yt-dlp sub download issue for %s: %s", url, exc)
            found = sorted(Path(tmp).glob("sub*.vtt"))
            preferred = [Path(tmp) / f"sub.{lang}.vtt" for lang in (LANGS)]
            # Language priority, not filename order, picks the track.
            for f in [p for p in preferred if p in found] + [p for p in found if p not in preferred]:
                parsed = _parse_vtt(f.read_text(encoding="utf-8", errors="replace"))
                if parsed:
                    return parsed
        return None
    except Exception as exc:  # noqa: BLE001
        logger.info("tier-2 yt-dlp failed for %s: %s", url, exc)
        return None


def fetch_transcript(video_id: str, url: str) -> Tuple[Optional[str], Optional[str]]:
    """Tiered fetch: transcript-api first, yt-dlp autosubs second.

    Returns (text, tier_name); (None, None) means both tiers failed and the
    caller should capture a metadata-only stub — never abort the batch.
    """
    text = _fetch_via_transcript_api(video_id)
    if text:
        return text, "youtube-transcript-api"
    text = _fetch_via_innertube(video_id)
    if text:
        return text, "innertube-android"
    text = _fetch_via_ytdlp(url)
    if text:
        return text, "yt-dlp-autosubs"
    return None, None


def fetch_metadata(url: str, video_id: str) -> Dict[str, Any]:
    """Title/channel via oEmbed; publish date, duration, chapters via yt-dlp.

    Every field is best-effort: a missing publish date is reported as None so
    the caller can apply the era-unknown fork instead of inventing a date.
    """
    meta: Dict[str, Any] = {"title": None, "channel": None, "published": None,
                            "duration": None, "chapters": []}
    try:
        q = urllib.parse.urlencode({"url": url, "format": "json"})
        with urllib.request.urlopen(
                f"https://www.youtube.com/oembed?{q}", timeout=15) as r:
            data = json.loads(r.read().decode("utf-8", errors="replace"))
        meta["title"] = data.get("title")
        meta["channel"] = data.get("author_name")
    except Exception as exc:  # noqa: BLE001
        logger.info("oEmbed lookup failed for %s: %s", video_id, exc)
    try:
        import yt_dlp  # lazy
        opts = {"quiet": True, "no_warnings": True, "skip_download": True}
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False) or {}
        upload = info.get("upload_date")  # YYYYMMDD
        if upload and len(str(upload)) == 8:
            u = str(upload)
            meta["published"] = f"{u[:4]}-{u[4:6]}-{u[6:8]}T00:00:00Z"
        meta["duration"] = info.get("duration")
        meta["chapters"] = info.get("chapters") or []
        meta["title"] = meta["title"] or info.get("title")
        meta["channel"] = meta["channel"] or info.get("channel") or info.get("uploader")
    except Exception as exc:  # noqa: BLE001
        logger.info("yt-dlp metadata failed for %s: %s", video_id, exc)
    return meta


# ---------------------------------------------------------------- dedupe gate

def dedupe_check(video_id: str) -> bool:
    """True when the grid already holds this EXACT video id (tag tube:<id>).

    Exact-id keying is deliberate: the ancestor pipeline's semantic gate could
    false-positive on near-miss text and silently block a legitimate ingest.
    Tries the node /search first (when NGS_NODE_URL/NGS_NODE_TOKEN are set),
    falls back to a direct tag scan of the local grid.
    """
    marker = f"tube:{video_id}"
    node = os.environ.get("NGS_NODE_URL")
    token = os.environ.get("NGS_NODE_TOKEN")
    if node and token:
        try:
            req = urllib.request.Request(
                f"{node.rstrip('/')}/search", method="POST",
                data=json.dumps({"query": marker, "limit": 5}).encode())
            req.add_header("Content-Type", "application/json")
            req.add_header("X-NGS-Token", token)
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.loads(r.read().decode("utf-8", errors="replace"))
            hits = data.get("results", data) if isinstance(data, dict) else data
            for hit in hits or []:
                blob = json.dumps(hit) if isinstance(hit, dict) else str(hit)
                if marker in blob:
                    return True
            return False
        except Exception as exc:  # noqa: BLE001
            logger.info("node dedupe probe failed (%s); scanning local grid", exc)
    try:
        import nougen_shards.core as core  # lazy: keeps --help dep-free
        for idx in range(1, core.MAX_DB_COUNT + 1):
            if not core.get_db_path(idx).exists():
                continue
            conn = core.get_connection(idx)
            try:
                row = conn.execute(
                    "SELECT 1 FROM shards WHERE tags LIKE ? LIMIT 1",
                    (f'%"{marker}"%',)).fetchone()
                if row:
                    return True
            finally:
                conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("local dedupe scan failed (%s); treating as new", exc)
    return False


# ----------------------------------------------------------------- distilling

def _slug(text: Optional[str]) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "unknown-channel").lower()).strip("-")
    return s or "unknown-channel"


def _fmt_duration(seconds) -> str:
    try:
        s = int(seconds)
        return f"{s // 60}m{s % 60:02d}s"
    except (TypeError, ValueError):
        return "unknown"


def recursive_split(text: str, max_size: int, overlap: int,
                    separators: Sequence[str] = ("\n\n", "\n", ". ", " ")) -> List[str]:
    """Recursive character splitting (the Recursive-512 shape): try paragraph,
    newline, sentence, then space boundaries; keep `overlap` chars of context
    between adjacent chunks. A piece over `max_size` recurses on the remaining
    separators, so no chunk exceeds `max_size`."""
    if len(text) <= max_size:
        return [text]
    index = next((i for i, s in enumerate(separators) if s in text), None)
    if index is None:
        step = max(1, max_size - min(overlap, max_size // 2))
        return [text[i:i + max_size] for i in range(0, len(text), step)]
    separator = separators[index]
    pieces: List[str] = []
    for piece in text.split(separator):
        if len(piece) > max_size:
            pieces.extend(recursive_split(piece, max_size, overlap, separators[index + 1:]))
        else:
            pieces.append(piece)
    chunks: List[str] = []
    current = ""
    for piece in pieces:
        if len(current) + len(piece) + len(separator) > max_size:
            if current:
                chunks.append(current.strip())
            tail = current[max(0, len(current) - overlap):]
            current = tail + separator + piece
            if len(current) > max_size:  # the overlap yields to the cap
                current = piece
        else:
            current = current + separator + piece if current else piece
    if current.strip():
        chunks.append(current.strip())
    return chunks


def _first_pass_extract(meta: Dict[str, Any], transcript: str) -> str:
    """Chapters when the video declares them; else the transcript lead."""
    chapters = meta.get("chapters") or []
    if chapters:
        lines = ["Declared chapters:"]
        for ch in chapters:
            start = ch.get("start_time")
            stamp = (f"[{int(start // 60):02d}:{int(start % 60):02d}] "
                     if isinstance(start, (int, float)) else "")
            lines.append(f"- {stamp}{ch.get('title', '(untitled)')}")
        return "\n".join(lines)
    lead = transcript[:EXTRACT_CHARS]
    return "Transcript lead (no declared chapters):\n" + lead


def _header(meta: Dict[str, Any], url: str, tier: Optional[str]) -> str:
    return "\n".join([
        f"# {meta.get('title') or '(title unknown)'}",
        f"Creator: {meta.get('channel') or '(channel unknown)'}",
        f"URL: {url}",
        f"Published: {meta.get('published') or 'unknown'}",
        f"Duration: {_fmt_duration(meta.get('duration'))}",
        f"Transcript source: {tier or 'none'}",
        "Provenance: third-party content (YouTube captions), verbatim preserved.",
    ])


def distill(meta: Dict[str, Any], url: str, transcript: Optional[str],
            tier: Optional[str]) -> List[Dict[str, str]]:
    """Video -> one or more shard payloads (title + content).

    No LLM in v1: structured header + first-pass extract + full verbatim tail.
    Oversized transcripts split Recursive-512-style into numbered parts; every
    part carries the header so each shard stands alone.
    """
    title = meta.get("title") or f"YouTube video {extract_video_id(url) or url}"
    head = _header(meta, url, tier)
    if not transcript:
        content = head + ("\n\n## First-Pass Extract\n"
                          "No transcript obtainable from any fetch tier; "
                          "metadata-only stub so the id is on record.")
        return [{"title": f"{title} — NouGenTube capture [no-transcript]",
                 "content": content}]
    extract = _first_pass_extract(meta, transcript)
    verbatim_intro = "## Raw Capture (Verbatim)\n"
    single = (head + "\n\n## First-Pass Extract\n" + extract
              + "\n\n" + verbatim_intro + transcript)
    if len(single) <= MAX_SHARD_CHARS:
        return [{"title": f"{title} — NouGenTube capture", "content": single}]
    # Part 1 also carries the extract, so the chunk budget must reserve room
    # for it — otherwise part 1 lands over the cap by exactly the extract size.
    # The extract itself is trimmed so header+extract never eat more than half
    # the cap, and the overlap is clamped to the budget so the cap holds at ANY
    # configured MAX_SHARD_CHARS, not just the default.
    extract = extract[:max(0, MAX_SHARD_CHARS // 2 - len(head))]
    budget = max(MAX_SHARD_CHARS - len(head) - len(verbatim_intro)
                 - len(extract) - 400, MAX_SHARD_CHARS // 4)
    parts = recursive_split(transcript, budget,
                            min(SPLIT_OVERLAP, budget // 4))
    payloads = []
    for i, chunk in enumerate(parts, start=1):
        body = [head, ""]
        if i == 1:
            body += ["## First-Pass Extract", extract, ""]
        body += [f"{verbatim_intro}(part {i}/{len(parts)})", chunk]
        payloads.append({
            "title": f"{title} — NouGenTube capture (part {i}/{len(parts)})",
            "content": "\n".join(body)})
    return payloads


# ------------------------------------------------------------------ capturing

def _local_density(content: str) -> float:
    """core's own gzip fallback computed locally: skips 4 model round-trips
    per shard (same heuristic, same score family; profiled in the arxiv lane)."""
    try:
        raw = content.encode("utf-8")
        ratio = len(zlib.compress(raw)) / max(1, len(raw))
        return float(min(1.0, max(0.1, ratio * 1.5)))
    except Exception:  # noqa: BLE001
        return 0.5


def grid_capture(title: str, content: str, tags: List[str],
                 original_timestamp: Optional[str]) -> bool:
    """Single write chokepoint — the only line in this tool that mutates the
    grid, so dry-run gating and tests both hang off one seam."""
    import nougen_shards.core as core  # lazy
    result = core.capture(EVENT_TYPE, title, content, tags=tags,
                          density_score=_local_density(content),
                          original_timestamp=original_timestamp)
    # A duplicate is already stored: a resumed video must pass its landed parts.
    return bool(result) or getattr(result, "reason", None) == "duplicate"


def part_key(video_id: str, index: int, content: str) -> str:
    """Idempotency key for one part: tube:<id>:part:<n>:<content hash>."""
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
    return f"tube:{video_id}:part:{index}:{digest}"


def key_exists(key: str) -> bool:
    """True when some grid shard already carries this exact idempotency tag."""
    try:
        import nougen_shards.core as core  # lazy
        for idx in range(1, core.MAX_DB_COUNT + 1):
            if not core.get_db_path(idx).exists():
                continue
            conn = core.get_connection(idx)
            try:
                if conn.execute("SELECT 1 FROM shards WHERE tags LIKE ? LIMIT 1",
                                (f'%"{key}"%',)).fetchone():
                    return True
            finally:
                conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("key scan failed (%s); treating %s as new", exc, key)
    return False


# A second ingest of the same video while the first is still writing is what
# stored eys5TpLWdgQ twice (2026-11-12: a 524 made the caller retry). One lease
# per video id; a lease whose heartbeat is older than LEASE_STALE_S is a dead
# worker and is taken over.
LEASE_STALE_S = 60.0


def _lease_dir() -> Path:
    override = os.environ.get("NOUGEN_TUBE_LEASE_DIR")
    return Path(override) if override else Path.home() / ".nougen" / "tube_inflight"


@contextlib.contextmanager
def _lease_guard(d: Path):
    """Serialise takeover and release so a stale owner cannot unlink a successor's lease
    between checking the token and unlinking (same-host lease dir)."""
    with open(d / ".guard", "a+") as fh:
        try:
            import fcntl  # POSIX
            fcntl.flock(fh, fcntl.LOCK_EX)
            unlock = lambda: fcntl.flock(fh, fcntl.LOCK_UN)  # noqa: E731
        except ImportError:  # Windows nodes (blade, whoart)
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            unlock = lambda: (fh.seek(0), msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1))  # noqa: E731
        try:
            yield
        finally:
            unlock()


def acquire_lease(video_id: str) -> Optional[Path]:
    """Claim the per-video lease, or None while another live run holds it."""
    d = _lease_dir()
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{video_id}.lease"
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            token = uuid.uuid4().hex
            os.write(fd, json.dumps({"pid": os.getpid(), "at": time.time(), "token": token}).encode())
            os.close(fd)
            lease = _Lease(path)
            lease.token = token
            return lease
        except FileExistsError:
            try:
                age = time.time() - path.stat().st_mtime
            except OSError:
                continue  # released between our checks; try again
            if age < LEASE_STALE_S:
                return None
            with _lease_guard(d):
                try:  # re-check under the guard: it may have just been refreshed or replaced
                    if time.time() - path.stat().st_mtime < LEASE_STALE_S:
                        return None
                    logger.warning("taking over stale tube lease %s (%.0fs old)", video_id, age)
                    path.unlink()
                except OSError:
                    pass
    return None


class _Lease(type(Path())):
    """A lease path that remembers the ownership token this acquire wrote."""
    token: str = ""


def _owns(lease: Path) -> bool:
    """True while the lease file still carries the token this handle wrote."""
    want = getattr(lease, "token", "")
    try:
        return bool(want) and json.loads(lease.read_text()).get("token") == want
    except (OSError, ValueError):
        return False


def _keep_alive(lease: Path, stop: threading.Event) -> None:
    """Heartbeat for the WHOLE pipeline, so a slow fetch/transcript/distil never looks stale."""
    while not stop.wait(LEASE_STALE_S / 4):
        if not _owns(lease):
            return
        heartbeat(lease)


def heartbeat(lease: Path) -> None:
    try:
        os.utime(lease, None)
    except OSError:
        pass


def release_lease(lease: Optional[Path]) -> None:
    """Unlink only a lease this run still owns; never another run's takeover."""
    if lease is None:
        return
    try:
        with _lease_guard(lease.parent):
            if _owns(lease):
                lease.unlink()
    except OSError:
        pass


def process_video(url: str, dry_run: bool = False,
                  manifest_hint: Optional[Dict[str, Any]] = None) -> str:
    """Full per-video pipeline. Returns a status string:
    captured / captured-stub / skipped-duplicate / skipped-bad-url / failed."""
    video_id = extract_video_id(url)
    if not video_id:
        logger.warning("no video id in %s; skipping", url)
        return "skipped-bad-url"
    if "list=" in url:
        logger.info("ingesting %s alone; its list= is ignored", video_id)
    if dedupe_check(video_id):
        logger.info("SKIP tube:%s already in the grid (%s)", video_id, url)
        return "skipped-duplicate"
    if dry_run:
        return _process_video_locked(url, video_id, True, manifest_hint, None)
    lease = acquire_lease(video_id)
    if lease is None:
        logger.info("SKIP tube:%s is being ingested by another run", video_id)
        return "in-progress"
    stop = threading.Event()
    keeper = threading.Thread(target=_keep_alive, args=(lease, stop), daemon=True)
    keeper.start()
    try:
        # Re-check under the lease: the run we waited on may have just finished.
        if dedupe_check(video_id):
            return "skipped-duplicate"
        return _process_video_locked(url, video_id, False, manifest_hint, lease)
    finally:
        stop.set()
        keeper.join(timeout=5)
        release_lease(lease)


def _process_video_locked(url: str, video_id: str, dry_run: bool,
                          manifest_hint: Optional[Dict[str, Any]],
                          lease: Optional[Path]) -> str:

    meta = fetch_metadata(url, video_id)
    for key in ("title", "channel"):  # manifest may pre-supply metadata
        if not meta.get(key) and manifest_hint and manifest_hint.get(key):
            meta[key] = manifest_hint[key]
    transcript, tier = fetch_transcript(video_id, url)

    tags = ["youtube", "nougentube", _slug(meta.get("channel")),
            "provenance:third_party"]
    published = meta.get("published")
    if not published:
        tags.append("era-unknown")  # capture at now; never invent a date
    if not transcript:
        tags.append("no-transcript")

    payloads = distill(meta, url, transcript, tier)
    total = len(payloads)

    def part_tags(index: int, content: str = "") -> List[str]:
        """tube:<id> is the dedupe marker, so only the last part carries it: a
        run that dies partway must not read as complete on the next run."""
        marker = [f"tube:{video_id}"] if index == total else []
        key = [part_key(video_id, index, content)] if content else []
        return tags + [f"tube-part:{video_id}:{index}/{total}"] + key + marker

    if dry_run:
        for i, p in enumerate(payloads, start=1):
            logger.info("DRY-RUN would capture: %r (%d chars, ts=%s, tags=%s)",
                        p["title"], len(p["content"]), published or "now", part_tags(i))
        return "captured-stub" if not transcript else "captured"

    # The gate above ran before the slow transcript fetch and distill. Another node, or an earlier request
    # whose HTTP reply timed out (a 524) after its write landed, can have stored this id meanwhile; two lanes
    # ingesting one video at the same moment stored it twice on 2026-11-12. Check again right before writing.
    if dedupe_check(video_id):
        logger.info("SKIP tube:%s appeared in the grid while fetching (%s)", video_id, url)
        return "skipped-duplicate"

    for i, p in enumerate(payloads, start=1):
        if lease is not None:
            heartbeat(lease)
        key = part_key(video_id, i, p["content"])
        if key_exists(key):
            logger.info("part already stored, skipping: %s", key)
            continue
        ok = grid_capture(p["title"], p["content"], part_tags(i, p["content"]), published)
        logger.info("%s %s", "captured:" if ok else "REJECTED:", p["title"])
        if not ok:
            return "failed"
    return "captured-stub" if not transcript else "captured"


# -------------------------------------------------------------- manifest mode

def _state_path(manifest: Path) -> Path:
    override = os.environ.get("NOUGEN_TUBE_STATE")
    return Path(override) if override else manifest.with_suffix(
        manifest.suffix + ".state.json")


def load_state(path: Path) -> Dict[str, Any]:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("unreadable state file %s (%s); starting fresh", path, exc)
    return {"done": {}}


def save_state(path: Path, state: Dict[str, Any]) -> None:
    """Atomic: a kill mid-write must not cost the whole resume history."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def run_manifest(manifest_path: Path, dry_run: bool, limit: int) -> Dict[str, int]:
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    sources = data.get("sources") or []
    state_file = _state_path(manifest_path)
    state = load_state(state_file)
    counts: Dict[str, int] = {}
    processed = 0
    for src in sources:
        if limit and processed >= limit:
            break
        url = src.get("url")
        if not url:
            continue
        jobs = expand_playlist(url) if is_playlist(url) else [url]
        for vurl in jobs:
            if limit and processed >= limit:
                break
            vid = extract_video_id(vurl)
            if vid and vid in state.get("done", {}):
                logger.info("resume-skip %s (already in state)", vid)
                counts["resume-skipped"] = counts.get("resume-skipped", 0) + 1
                continue
            status = process_video(vurl, dry_run=dry_run, manifest_hint=src)
            counts[status] = counts.get(status, 0) + 1
            processed += 1
            if not dry_run and vid and status.startswith(("captured", "skipped-dup")):
                state.setdefault("done", {})[vid] = datetime.now(
                    timezone.utc).isoformat()
                save_state(state_file, state)  # heal-on-crash: save per video
            if DELAY_S > 0 and processed < len(sources):
                import time
                time.sleep(DELAY_S)
    return counts


# ------------------------------------------------------------------------ CLI

def _study_main(args) -> int:
    """Export / summarise / ask / prompt for ONE video. Reads only; writes no shard."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import nougentube_study as study
    vid = extract_video_id(args.source or "")
    if not vid:
        print("study commands need one video URL", file=sys.stderr)
        return 2
    text, tier = fetch_transcript(vid, args.source)
    segs = study.parse_segments(text or "")
    if not segs:
        print(f"no transcript could be fetched for {vid} (tried every tier)", file=sys.stderr)
        return 1
    title = fetch_metadata(args.source, vid).get("title") or vid
    try:
        if args.export:
            print(study.export(segs, args.export, vid, title))
        elif args.prompt:
            print(study.handoff_prompt(title, segs, lang=args.lang, timestamps=not args.no_timestamps))
        else:
            if args.summary:
                r = study.summarize(title, segs, args.length, args.lang, not args.no_timestamps)
            else:
                r = study.chat(title, segs, args.ask)
            print(r["text"])
            if r["dropped"]:
                print(f"\n[{len(r['dropped'])} line(s) left out: the transcript did not support them]", file=sys.stderr)
            print(f"\n[transcript tier: {tier}; model: {study.OLLAMA_MODEL}; revisions: {r['revisions']}]", file=sys.stderr)
    except study.StudyError as exc:
        print(f"nougentube: {exc}", file=sys.stderr)
        return 1
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="nougentube", description=__doc__.splitlines()[0])
    ap.add_argument("source", nargs="?",
                    help="video URL, playlist URL, or path to a manifest .json")
    ap.add_argument("--manifest", help="manifest json path (sources list)")
    ap.add_argument("--dry-run", action="store_true",
                    help="report what would be captured; performs ZERO writes")
    ap.add_argument("--limit", type=int,
                    default=_env("NOUGEN_TUBE_LIMIT", 0, int),
                    help="stop after N videos (0 = no limit)")
    ap.add_argument("--print-config", action="store_true",
                    help="show every resolved value and its source")
    study = ap.add_argument_group("study (work on one video; nothing is captured unless you omit these)")
    study.add_argument("--export", choices=["txt", "md", "srt", "vtt"], help="print the transcript in this format")
    study.add_argument("--summary", action="store_true", help="summarise with the local model (verified against the transcript)")
    study.add_argument("--length", choices=["short", "medium", "long"], default="medium", help="summary length")
    study.add_argument("--lang", default="en", help="summary language code")
    study.add_argument("--no-timestamps", action="store_true", help="summary without timestamps")
    study.add_argument("--ask", metavar="QUESTION", help="answer a question from the transcript, citing moments")
    study.add_argument("--prompt", action="store_true", help="print a paste-ready prompt (task + transcript) for another chat")
    args = ap.parse_args(argv)

    if args.export or args.summary or args.ask or args.prompt:
        return _study_main(args)

    if args.print_config:
        for name, value, source in _CONFIG_SOURCES:
            print(f"{name} = {value!r}  [{source}]")
        return 0
    manifest = args.manifest or (
        args.source if args.source and args.source.lower().endswith(".json")
        else None)
    if manifest:
        counts = run_manifest(Path(manifest), args.dry_run, args.limit)
    elif args.source:
        if is_playlist(args.source):
            counts = {}
            for i, vurl in enumerate(expand_playlist(args.source)):
                if args.limit and i >= args.limit:
                    break
                status = process_video(vurl, dry_run=args.dry_run)
                counts[status] = counts.get(status, 0) + 1
        else:
            counts = {process_video(args.source, dry_run=args.dry_run): 1}
    else:
        ap.error("provide a URL/playlist/manifest.json or --manifest")
        return 2
    mode = "DRY-RUN (zero writes)" if args.dry_run else "execute"
    print(f"nougentube [{mode}]: " + json.dumps(counts))
    return 0 if not counts.get("failed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
