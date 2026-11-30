"""pending_nougenmsgs / pending_relays survive files vanishing mid-listing.

Inbox pings and relay legs are archived by other processes; a file removed
between glob() and stat() used to raise FileNotFoundError from the sort key
and hide every pending message or relay.
"""
import json
import pathlib

from nougen_shards.live import LiveControlPlane


def _with_ghost(call, ghost_name):
    """Run call() while every Path.glob also yields a nonexistent file."""
    original = pathlib.Path.glob

    def glob_with_ghost(self, pattern):
        yield from original(self, pattern)
        yield self / ghost_name

    pathlib.Path.glob = glob_with_ghost
    try:
        return call()
    finally:
        pathlib.Path.glob = original


def _plane(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    inbox = tmp_path / "claude_inbox"
    inbox.mkdir()
    monkeypatch.setenv("NOUGEN_CLAUDE_INBOX", str(inbox))
    monkeypatch.setenv("NOUGEN_CODEX_INBOX", str(tmp_path / "no_codex"))
    relay = tmp_path / "relay"
    (relay / ".handoffs").mkdir(parents=True)
    plane = LiveControlPlane(home_dir=home / ".nougen", relay_root=relay)
    return plane, inbox, relay / ".handoffs"


def test_pending_nougenmsgs_skips_file_archived_mid_read(tmp_path, monkeypatch):
    plane, inbox, _ = _plane(tmp_path, monkeypatch)
    (inbox / "ping_1.json").write_text(
        json.dumps({"message_id": "m1", "source": "codex", "text": "hello"}), encoding="utf-8")

    result = _with_ghost(lambda: plane.pending_nougenmsgs(), "ping_ghost.json")

    assert result["retained"] == 1
    assert [m["message_id"] for m in result["messages"]] == ["m1"]


def test_pending_relays_skips_leg_acked_mid_read(tmp_path, monkeypatch):
    plane, _, handoffs = _plane(tmp_path, monkeypatch)
    (handoffs / "leg1.json").write_text(
        json.dumps({"id": "leg1", "status": "open", "goal": "ship it"}), encoding="utf-8")

    result = _with_ghost(lambda: plane.pending_relays(), "ghost.json")

    assert result["open"] == 1
    assert result["relays"][0]["id"] == "leg1"


def test_pending_nougenmsgs_newest_first_and_dedup(tmp_path, monkeypatch):
    import os

    plane, inbox, _ = _plane(tmp_path, monkeypatch)
    old = inbox / "ping_old.json"
    new = inbox / "ping_new.json"
    dup = inbox / "ping_dup.json"
    old.write_text(json.dumps({"message_id": "a", "text": "old"}), encoding="utf-8")
    new.write_text(json.dumps({"message_id": "b", "text": "new"}), encoding="utf-8")
    dup.write_text(json.dumps({"message_id": "a", "text": "old copy"}), encoding="utf-8")
    os.utime(old, (1000, 1000))
    os.utime(dup, (900, 900))
    os.utime(new, (2000, 2000))

    result = plane.pending_nougenmsgs()

    assert result["retained"] == 2
    assert [m["text"] for m in result["messages"]] == ["new", "old"]
