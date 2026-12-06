"""Import a ChatGPT data export into the local shard vault.

Also reads what third-party exporters write (per-conversation JSON files, a
folder or zip of them, Markdown transcripts with speaker headings), so chats
saved with those tools land in the same encrypted path.

ChatGPT's "Export data" produces a zip holding ``conversations.json``: a list
of conversations, each a tree of messages (``mapping``) with a
``current_node`` pointing at the last message of the branch the user kept.
This module walks that branch, flattens it to a transcript, and captures it
as one or more shards.

Search: ``nougen search --private <words>`` (see private_search.py) decrypts
the encrypted shards in memory at query time and matches there.

Privacy defaults (the point of this importer):
- Bodies are written with sensitivity ``private`` so ``core.capture`` hands
  them to ``private_vault`` (AES-256-GCM) before they reach SQLite.
- ``core.capture`` already runs the shared credential redactor on title,
  body and tags before hashing or storage.
- Shard titles and tags stay plaintext (recall needs them), so by default the
  ChatGPT conversation title is NOT copied into the shard title; the title
  lives inside the encrypted body. ``keep_titles=True`` opts out.
- Nothing here touches the network.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import logging
import os
import re
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

log = logging.getLogger(__name__)

EXPORT_MEMBER = "conversations.json"
_DEFAULT_CHUNK_CHARS = 12000
_SENSITIVITY_LEVELS = ("normal", "private", "secret")


def _chunk_chars() -> int:
    """Max characters per shard; env override, logged fallback (Rule 0.2)."""
    raw = os.environ.get("NOUGEN_CHATGPT_CHUNK_CHARS", "")
    try:
        value = int(raw)
        if value >= 500:
            return value
    except ValueError:
        pass
    if raw:
        log.warning("NOUGEN_CHATGPT_CHUNK_CHARS=%r invalid; using %d", raw, _DEFAULT_CHUNK_CHARS)
    return _DEFAULT_CHUNK_CHARS


def _as_conversations(data: Any, origin: str) -> List[Dict[str, Any]]:
    """Normalise the JSON shapes exporters write into a list of conversations.

    Official export: a list. Per-conversation files written by browser and
    API exporters: one object with ``mapping``. Some wrap the list in
    ``{"conversations": [...]}``.
    """
    if isinstance(data, list):
        return [c for c in data if isinstance(c, dict)]
    if isinstance(data, dict):
        if isinstance(data.get("mapping"), dict):
            return [data]
        if isinstance(data.get("conversations"), list):
            return [c for c in data["conversations"] if isinstance(c, dict)]
    raise ValueError(f"{origin} is not a ChatGPT export (no conversation list or mapping)")


_SPEAKER = re.compile(
    r"^\s*(?:#{1,6}\s*|\*\*)?(you|user|chatgpt|assistant)(?:\s+said)?\s*:?\s*(?:\*\*)?\s*:?\s*$",
    re.IGNORECASE,
)
_LABELLED = re.compile(r"^\s*(?:#{1,6}\s*\S|\*\*\S.*\*\*\s*:?\s*$)")
_FRONT_MATTER = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)


def parse_markdown(text: str, fallback_title: str) -> Optional[Dict[str, Any]]:
    """Read a Markdown transcript written by a browser exporter.

    A turn starts at a line that is only a speaker label written as a heading
    or in bold (``#### You:``, ``**ChatGPT:**``, ``## Assistant``). Returns
    None when the file has no such labels, so unrelated Markdown in a folder
    is left alone.
    """
    text = _FRONT_MATTER.sub("", text.replace("\r\n", "\n"), count=1)
    title = fallback_title
    messages: List[Dict[str, Any]] = []
    role: Optional[str] = None
    buf: List[str] = []

    def flush() -> None:
        body = "\n".join(buf).strip()
        if role and body:
            messages.append({"role": role, "text": body, "time": None})

    fenced = False
    for line in text.split("\n"):
        if line.lstrip().startswith("```"):
            fenced = not fenced
        match = None
        if not fenced and _LABELLED.match(line):
            match = _SPEAKER.match(line)
        if match:
            flush()
            role = "user" if match.group(1).lower() in ("you", "user") else "assistant"
            buf = []
        elif role is None:
            if line.startswith("# ") and title == fallback_title:
                title = line[2:].strip() or fallback_title
        else:
            buf.append(line)
    flush()
    if not messages:
        return None
    return {"title": title, "_messages": messages}


class ExportTooLarge(ValueError):
    """A member of the export is over the size limit (never silently skipped)."""


_MAX_MB_ENV = "NOUGEN_CHATGPT_MAX_MB"
_DEFAULT_MAX_MB = 1024


def _max_bytes() -> int:
    """Largest single file read into memory; env override, constant fallback."""
    try:
        mb = int(os.environ.get(_MAX_MB_ENV, ""))
    except ValueError:
        mb = 0
    return (mb if mb > 0 else _DEFAULT_MAX_MB) * 1024 * 1024


def _check_size(size: int, origin: str) -> None:
    if size > _max_bytes():
        raise ExportTooLarge(
            f"{origin} is {size / 1e6:.0f} MB, over the {_max_bytes() // (1024 * 1024)} MB "
            f"limit; set {_MAX_MB_ENV} to raise it")


def _iter_json_array(text: str, i: int) -> Iterator[Any]:
    """Yield the elements of a JSON array one at a time, starting just after
    its '['. Holds the text and ONE parsed element, not the whole parsed list
    (a parsed export is about five times its file size).

    Strict like ``json.loads``: the closing ']' is required, elements must be
    separated by a single ',', and nothing may follow the array. A truncated
    export is an error, never a shorter successful import.
    """
    decoder = json.JSONDecoder()
    n = len(text)

    def skip(j: int) -> int:
        while j < n and text[j] in " \t\r\n":
            j += 1
        return j

    i = skip(i)
    if i < n and text[i] == "]":
        i += 1
    else:
        while True:
            if i >= n:
                raise ValueError("the export is truncated: its JSON array is never closed")
            obj, i = decoder.raw_decode(text, i)
            yield obj
            i = skip(i)
            if i >= n:
                raise ValueError("the export is truncated: its JSON array is never closed")
            if text[i] == ",":
                i = skip(i + 1)
                continue
            if text[i] == "]":
                i += 1
                break
            raise ValueError(f"the export is not valid JSON: unexpected {text[i]!r} between conversations")
    if skip(i) < n:
        raise ValueError("the export is not valid JSON: unexpected content after the closing ']'")


def _iter_json_text(text: str, origin: str) -> Iterator[Dict[str, Any]]:
    start = len(text) - len(text.lstrip())
    if text[start:start + 1] == "[":
        for obj in _iter_json_array(text, start + 1):
            if isinstance(obj, dict):
                yield obj
    else:
        yield from _as_conversations(json.loads(text), origin)


_MD_SUFFIXES = (".md", ".markdown")
_SKIPPABLE = (ValueError, json.JSONDecodeError, UnicodeDecodeError)


def _iter_file(p: Path) -> Iterator[Dict[str, Any]]:
    _check_size(p.stat().st_size, str(p))
    if p.suffix.lower() in _MD_SUFFIXES:
        conv = parse_markdown(p.read_text(encoding="utf-8-sig"), p.stem)
        if conv:
            yield conv
        return
    yield from _iter_json_text(p.read_bytes().decode("utf-8-sig"), str(p))


def iter_export(path: str | os.PathLike) -> Iterator[Dict[str, Any]]:
    """Yield conversations from an official export (zip, folder or
    conversations.json), a single-conversation JSON file, a Markdown
    transcript, or a folder or zip of such files.

    The official ``conversations.json`` is streamed. Folders and zips of mixed
    files are read one file at a time, and files that are not conversations
    are skipped with a warning.
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"No ChatGPT export at {p}")
    if p.is_dir():
        official = p / EXPORT_MEMBER
        if official.exists():
            yield from _iter_file(official)
            return
        found = False
        for f in sorted(p.rglob("*")):
            if f.is_file() and f.suffix.lower() in (".json",) + _MD_SUFFIXES:
                try:
                    convs = list(_iter_file(f))
                except ExportTooLarge:
                    raise
                except _SKIPPABLE:
                    log.warning("skipping %s: not a ChatGPT conversation file", f.name)
                    continue
                found = found or bool(convs)
                yield from convs
        if not found:
            raise ValueError(f"{p} holds no ChatGPT conversation files")
        return
    if zipfile.is_zipfile(p):
        with zipfile.ZipFile(p) as zf:
            names = zf.namelist()
            official_names = [n for n in names if n.rsplit("/", 1)[-1] == EXPORT_MEMBER]
            if official_names:
                name = official_names[0]
                _check_size(zf.getinfo(name).file_size, f"{p}!{name}")
                yield from _iter_json_text(zf.read(name).decode("utf-8-sig"), f"{p}!{name}")
                return
            found = False
            for n in sorted(names):
                low = n.lower()
                if not low.endswith((".json",) + _MD_SUFFIXES):
                    continue
                try:
                    _check_size(zf.getinfo(n).file_size, f"{p}!{n}")
                    text = zf.read(n).decode("utf-8-sig")
                    if low.endswith(".json"):
                        convs = list(_iter_json_text(text, f"{p}!{n}"))
                    else:
                        conv = parse_markdown(text, Path(n).stem)
                        convs = [conv] if conv else []
                except ExportTooLarge:
                    raise
                except _SKIPPABLE:
                    log.warning("skipping %s: not a ChatGPT conversation file", n)
                    continue
                found = found or bool(convs)
                yield from convs
            if not found:
                raise ValueError(f"{p} has no {EXPORT_MEMBER} or conversation files")
        return
    yield from _iter_file(p)


def load_export(path: str | os.PathLike) -> List[Dict[str, Any]]:
    """All conversations as a list (see ``iter_export`` for the streaming form)."""
    return list(iter_export(path))


def _fence(body: str, lang: str = "") -> str:
    return f"```{lang}\n{body}\n```" if body else ""


# Profile blobs, hidden reasoning and browsing chrome: never part of the chat.
_DROPPED_TYPES = ("user_editable_context", "thoughts", "reasoning_recap",
                  "tether_browsing_display", "system_error")


def _text_of(message: Dict[str, Any]) -> str:
    """Flatten one message's content to text, by ChatGPT content type."""
    content = message.get("content") or {}
    kind = content.get("content_type") or "text"
    if kind in _DROPPED_TYPES:
        return ""
    if kind == "code":
        lang = str(content.get("language") or "")
        return _fence(str(content.get("text") or "").strip(),
                      "" if lang == "unknown" else lang)
    if kind == "execution_output":
        return _fence(str(content.get("text") or "").strip())
    if kind == "tether_quote":
        quote = str(content.get("text") or "").strip()
        if not quote:
            return ""
        source = content.get("title") or content.get("url") or ""
        return "> " + quote.replace("\n", "\n> ") + (f"\n> ({source})" if source else "")
    parts = content.get("parts")
    if isinstance(parts, list):
        out = []
        for part in parts:
            if isinstance(part, str):
                out.append(part)
            elif isinstance(part, dict):
                sub = part.get("content_type")
                if sub == "audio_transcription" and isinstance(part.get("text"), str):
                    out.append(part["text"])
                elif sub == "image_asset_pointer":
                    out.append("[image]")
        return "\n".join(out).strip()
    text = content.get("text")
    return text.strip() if isinstance(text, str) else ""


def _iso(ts: Any) -> Optional[str]:
    if isinstance(ts, (int, float)) and ts > 0:
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    return None


def active_branch(conv: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Messages on the kept branch, oldest first, user/assistant text only."""
    if isinstance(conv.get("_messages"), list):   # parsed Markdown transcript
        return conv["_messages"]
    mapping = conv.get("mapping") or {}
    node_id = conv.get("current_node")
    if node_id not in mapping:
        # Fall back to the newest leaf when current_node is missing.
        leaves = [k for k, v in mapping.items() if not v.get("children")]
        node_id = max(
            leaves,
            key=lambda k: ((mapping[k].get("message") or {}).get("create_time") or 0),
            default=None,
        )
    chain: List[Dict[str, Any]] = []
    seen = set()
    while node_id and node_id in mapping and node_id not in seen:
        seen.add(node_id)
        node = mapping[node_id]
        msg = node.get("message")
        if msg:
            role = (msg.get("author") or {}).get("role")
            text = _text_of(msg)
            kind = (msg.get("content") or {}).get("content_type")
            if role == "tool" and kind != "execution_output":
                text = ""  # keep code output, drop other tool plumbing
            if role in ("user", "assistant", "tool") and text:
                chain.append({"role": role, "text": text, "time": msg.get("create_time")})
        node_id = node.get("parent")
    chain.reverse()
    return chain


_LABELS = {"user": "You", "assistant": "ChatGPT", "tool": "Output"}


def transcript(conv: Dict[str, Any]) -> str:
    title = conv.get("title") or "Untitled"
    lines = [f"# {title}", ""]
    for m in active_branch(conv):
        lines.append(f"**{_LABELS.get(m['role'], 'ChatGPT')}:** {m['text']}")
        lines.append("")
    return "\n".join(lines).strip()


def _chunks(text: str, size: int) -> Iterator[str]:
    while text:
        if len(text) <= size:
            yield text
            return
        cut = text.rfind("\n\n", 0, size)
        if cut < size // 2:
            cut = size
        yield text[:cut].rstrip()
        text = text[cut:].lstrip()


def _progress_every() -> int:
    """How many conversations between progress callbacks; env, then fallback."""
    try:
        return max(1, int(os.environ.get("NOUGEN_CHATGPT_PROGRESS_EVERY", "")))
    except ValueError:
        return 50


def _source_uri(conv_id: str, part: int) -> Optional[str]:
    """A stable per-part reference that does not carry the real conversation id
    (a UUID that points back at the user's OpenAI account)."""
    if not conv_id:
        return None
    digest = hashlib.sha256(conv_id.encode("utf-8")).hexdigest()[:16]
    return f"chatgpt://conversation/{digest}#part{part}"


def import_export(
    path: str | os.PathLike,
    *,
    sensitivity: str = "private",
    keep_titles: bool = False,
    dry_run: bool = False,
    limit: Optional[int] = None,
    capture=None,
    progress=None,
) -> Dict[str, int]:
    """Capture every conversation in the export. Returns counts.

    ``progress(stats)`` is called every ``NOUGEN_CHATGPT_PROGRESS_EVERY``
    conversations (default 50) so a long import is not silent.
    """
    if sensitivity not in _SENSITIVITY_LEVELS:
        raise ValueError(f"sensitivity must be one of {_SENSITIVITY_LEVELS}")
    if capture is None:
        from . import core  # pylint: disable=import-outside-toplevel
        capture = core.capture
    size = _chunk_chars()
    convs = iter_export(path)
    if limit is not None:
        convs = itertools.islice(convs, max(0, limit))
    every = _progress_every()
    stats = {"conversations": 0, "skipped_empty": 0, "shards": 0, "duplicates": 0, "failed": 0}
    try:
        _import_loop(convs, stats, capture, sensitivity, keep_titles, dry_run, size, every, progress)
    except ValueError as exc:  # raised mid-stream by the loader (truncated or malformed export)
        stats["error"] = str(exc)
    return stats


def _import_loop(convs, stats, capture, sensitivity, keep_titles, dry_run, size, every, progress):
    for conv in convs:
        if not active_branch(conv):
            stats["skipped_empty"] += 1
            continue
        body = transcript(conv)
        stats["conversations"] += 1
        conv_id = str(conv.get("conversation_id") or conv.get("id") or "")
        when = _iso(conv.get("create_time"))
        day = (when or "")[:10] or "undated"
        real_title = conv.get("title") or "Untitled"
        label = real_title if keep_titles else f"ChatGPT chat {day}"
        # Every part after the first repeats the title line, so a search over the
        # encrypted bodies can show the real title for any part.
        header = f"# {real_title} (continued)\n\n"
        pieces = list(_chunks(body, max(500, size - len(header))))
        for i, piece in enumerate(pieces, 1):
            title = label if len(pieces) == 1 else f"{label} (part {i}/{len(pieces)})"
            if i > 1:
                piece = header + piece
            if dry_run:
                stats["shards"] += 1
                continue
            ok = capture(
                "CHATGPT_IMPORT", title, piece,
                ["chatgpt", "chatgpt-import"],
                sensitivity=sensitivity,
                original_timestamp=when,
                source_uri=_source_uri(conv_id, i),
            )
            if ok:
                stats["shards"] += 1
            elif isinstance(ok, dict) and ok.get("reason") == "duplicate":
                stats["duplicates"] += 1  # re-import of a chat already in the vault
            else:
                stats["failed"] += 1
        if progress is not None and stats["conversations"] % every == 0:
            progress(dict(stats))


def main_args(args) -> int:
    """CLI entry: ``nougen import-chatgpt <export>``."""
    try:
        stats = import_export(
            args.export,
            sensitivity=args.sensitivity,
            keep_titles=args.keep_titles,
            dry_run=args.dry_run,
            limit=args.limit,
            progress=lambda st: print(
                f"  ... {st['conversations']} conversations, {st['shards']} shards so far",
                file=sys.stderr, flush=True),
        )
    except (OSError, ValueError, zipfile.BadZipFile, json.JSONDecodeError) as exc:
        print(f"Import failed: {exc}")
        return 1
    if stats.get("error"):
        print(f"Import failed: {stats['error']}")
        print(f"Before it stopped: {stats['shards']} shard(s) from {stats['conversations']} "
              "conversation(s) were already processed; fix the file and run it again "
              "(finished chats are recognised and not duplicated).")
        return 1
    verb = "Would write" if args.dry_run else "Wrote"
    print(
        f"{verb} {stats['shards']} shard(s) from {stats['conversations']} conversation(s) "
        f"(sensitivity={args.sensitivity}; skipped {stats['skipped_empty']} empty; "
        f"already in vault {stats['duplicates']}; failed {stats['failed']})."
    )
    if args.sensitivity == "normal":
        print("WARNING: --sensitivity normal stores chat bodies UNENCRYPTED on disk.")
    else:
        print("Bodies are encrypted at rest, so normal search cannot see inside them. "
              "Search them with:  nougen search --private <words>  (decrypted in memory, "
              "on this machine only).")
    return 0 if stats["failed"] == 0 else 2


def add_parser(subparsers: Any) -> None:
    p = subparsers.add_parser(
        "import-chatgpt",
        help="Import a ChatGPT data export (zip or conversations.json) as private shards",
    )
    p.add_argument("export", help="Official export (zip/folder/conversations.json), a single-chat JSON, "
                        "a Markdown transcript, or a folder or zip of those")
    p.add_argument("--sensitivity", choices=_SENSITIVITY_LEVELS, default="private",
                   help="private (default) and secret bodies are encrypted at rest")
    p.add_argument("--keep-titles", action="store_true",
                   help="Copy ChatGPT titles into shard titles (titles are NOT encrypted)")
    p.add_argument("--dry-run", action="store_true", help="Count only, write nothing")
    p.add_argument("--limit", type=int, help="Import only the first N conversations")
    p.set_defaults(func=main_args)
