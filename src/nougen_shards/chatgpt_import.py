"""Import a ChatGPT data export into the local shard vault.

ChatGPT's "Export data" produces a zip holding ``conversations.json``: a list
of conversations, each a tree of messages (``mapping``) with a
``current_node`` pointing at the last message of the branch the user kept.
This module walks that branch, flattens it to a transcript, and captures it
as one or more shards.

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

import json
import logging
import os
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional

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


def load_export(path: str | os.PathLike) -> List[Dict[str, Any]]:
    """Read conversations from an export zip, its folder, or conversations.json."""
    p = Path(path)
    if p.is_dir():
        p = p / EXPORT_MEMBER
    if not p.exists():
        raise FileNotFoundError(f"No ChatGPT export at {p}")
    if zipfile.is_zipfile(p):
        with zipfile.ZipFile(p) as zf:
            names = [n for n in zf.namelist() if n.rsplit("/", 1)[-1] == EXPORT_MEMBER]
            if not names:
                raise ValueError(f"{p} has no {EXPORT_MEMBER}")
            data = json.loads(zf.read(names[0]).decode("utf-8"))
    else:
        data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"{EXPORT_MEMBER} should hold a list of conversations")
    return data


def _text_of(message: Dict[str, Any]) -> str:
    content = message.get("content") or {}
    parts = content.get("parts")
    if isinstance(parts, list):
        return "\n".join(p for p in parts if isinstance(p, str)).strip()
    text = content.get("text")
    return text.strip() if isinstance(text, str) else ""


def _iso(ts: Any) -> Optional[str]:
    if isinstance(ts, (int, float)) and ts > 0:
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    return None


def active_branch(conv: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Messages on the kept branch, oldest first, user/assistant text only."""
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
            if role in ("user", "assistant") and text:
                chain.append({"role": role, "text": text, "time": msg.get("create_time")})
        node_id = node.get("parent")
    chain.reverse()
    return chain


def transcript(conv: Dict[str, Any]) -> str:
    title = conv.get("title") or "Untitled"
    lines = [f"# {title}", ""]
    for m in active_branch(conv):
        lines.append(f"**{'You' if m['role'] == 'user' else 'ChatGPT'}:** {m['text']}")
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


def import_export(
    path: str | os.PathLike,
    *,
    sensitivity: str = "private",
    keep_titles: bool = False,
    dry_run: bool = False,
    limit: Optional[int] = None,
    capture=None,
) -> Dict[str, int]:
    """Capture every conversation in the export. Returns counts."""
    if sensitivity not in _SENSITIVITY_LEVELS:
        raise ValueError(f"sensitivity must be one of {_SENSITIVITY_LEVELS}")
    if capture is None:
        from . import core  # pylint: disable=import-outside-toplevel
        capture = core.capture
    size = _chunk_chars()
    convs = load_export(path)
    if limit is not None:
        convs = convs[: max(0, limit)]
    stats = {"conversations": 0, "skipped_empty": 0, "shards": 0, "duplicates": 0, "failed": 0}
    for conv in convs:
        body = transcript(conv)
        if not active_branch(conv):
            stats["skipped_empty"] += 1
            continue
        stats["conversations"] += 1
        conv_id = str(conv.get("conversation_id") or conv.get("id") or "")
        when = _iso(conv.get("create_time"))
        day = (when or "")[:10] or "undated"
        label = (conv.get("title") or "Untitled") if keep_titles else f"ChatGPT chat {day}"
        pieces = list(_chunks(body, size))
        for i, piece in enumerate(pieces, 1):
            title = label if len(pieces) == 1 else f"{label} (part {i}/{len(pieces)})"
            if dry_run:
                stats["shards"] += 1
                continue
            ok = capture(
                "CHATGPT_IMPORT", title, piece,
                ["chatgpt", "chatgpt-import"],
                sensitivity=sensitivity,
                original_timestamp=when,
                source_uri=f"chatgpt://conversation/{conv_id}#part{i}" if conv_id else None,
            )
            if ok:
                stats["shards"] += 1
            elif isinstance(ok, dict) and ok.get("reason") == "duplicate":
                stats["duplicates"] += 1  # re-import of a chat already in the vault
            else:
                stats["failed"] += 1
    return stats


def main_args(args) -> int:
    """CLI entry: ``nougen import-chatgpt <export>``."""
    try:
        stats = import_export(
            args.export,
            sensitivity=args.sensitivity,
            keep_titles=args.keep_titles,
            dry_run=args.dry_run,
            limit=args.limit,
        )
    except (OSError, ValueError, zipfile.BadZipFile, json.JSONDecodeError) as exc:
        print(f"Import failed: {exc}")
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
        print("Bodies are encrypted at rest, so search matches these shards by title "
              "and tags only. Use --keep-titles to search by ChatGPT title (titles are "
              "stored unencrypted).")
    return 0 if stats["failed"] == 0 else 2


def add_parser(subparsers: Any) -> None:
    p = subparsers.add_parser(
        "import-chatgpt",
        help="Import a ChatGPT data export (zip or conversations.json) as private shards",
    )
    p.add_argument("export", help="Export zip, its unzipped folder, or conversations.json")
    p.add_argument("--sensitivity", choices=_SENSITIVITY_LEVELS, default="private",
                   help="private (default) and secret bodies are encrypted at rest")
    p.add_argument("--keep-titles", action="store_true",
                   help="Copy ChatGPT titles into shard titles (titles are NOT encrypted)")
    p.add_argument("--dry-run", action="store_true", help="Count only, write nothing")
    p.add_argument("--limit", type=int, help="Import only the first N conversations")
    p.set_defaults(func=main_args)
