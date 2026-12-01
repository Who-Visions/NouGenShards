"""bin/nougen_relay_mcp.py _message_files must survive a message vanishing mid-listing.

The inbox is shared with other consumers (drains, archivers, relay_sync pulls).
A file that glob() returned but that is gone by the time it is stat'ed must be
skipped, not crash nougenmsg_latest / nougenmsg_inbox / nougenmsg_search.
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
from pathlib import Path

import pytest

_MOD_PATH = Path(__file__).resolve().parents[1] / "bin" / "nougen_relay_mcp.py"


@pytest.fixture()
def relay_mcp(tmp_path, monkeypatch):
    monkeypatch.setenv("NOUGEN_AGY_INBOX", str(tmp_path / "inbox"))
    monkeypatch.setenv("NOUGEN_RELAY_DIR", str(tmp_path / "relay"))
    spec = importlib.util.spec_from_file_location("nougen_relay_mcp_under_test", _MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write(path: Path, body: str, mtime: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"id": path.stem, "body": body, "origin_machine": "m", "origin_agent": "a"}), encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


def _with_ghost_glob(fn):
    """Run fn() while every Path.glob also yields a file that no longer exists."""
    real_glob = pathlib.Path.glob

    def ghost_glob(self, pattern, *a, **kw):
        yield from real_glob(self, pattern, *a, **kw)
        yield self / "ghost_vanished.json"

    pathlib.Path.glob = ghost_glob
    try:
        return fn()
    finally:
        pathlib.Path.glob = real_glob


def test_message_files_newest_first_and_dedup(relay_mcp, tmp_path):
    inbox = tmp_path / "inbox"
    _write(inbox / "a.json", "old a", 1_000)
    _write(inbox / "b.json", "b", 2_000)
    newer_a = _write(tmp_path / "relay" / "node1" / "nougenmsg" / "a.json", "new a", 3_000)

    files = relay_mcp._message_files()

    assert [f.stem for f in files] == ["a", "b"]
    assert files[0] == newer_a


def test_message_files_skips_file_vanished_after_glob(relay_mcp, tmp_path):
    _write(tmp_path / "inbox" / "a.json", "a", 1_000)
    _write(tmp_path / "inbox" / "b.json", "b", 2_000)

    files = _with_ghost_glob(relay_mcp._message_files)

    assert [f.stem for f in files] == ["b", "a"]


def test_nougenmsg_latest_survives_vanished_file(relay_mcp, tmp_path):
    _write(tmp_path / "inbox" / "a.json", "hello", 1_000)

    _, data = _with_ghost_glob(lambda: relay_mcp.tool_nougenmsg_latest(limit=5))

    assert data["total_messages"] == 1
    assert data["returned"] == 1
