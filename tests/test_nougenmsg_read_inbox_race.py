"""Vendored bus read_inbox must survive a file vanishing between glob and sort.

Inbox dirs are shared: clear_inbox (here or in another process) and other
consumers archive/delete *.json files at any moment. read_inbox sorted with
``key=os.path.getmtime``, so one file removed after the glob raised
FileNotFoundError out of the sort and hid every other message.
Port of nougenmsg elev/inbox-mtime-race (T76).
"""
from __future__ import annotations

import json
import os

from nougen_shards import nougenmsg
from nougen_shards.nougenmsg import NouGenMsgBus


def _inbox(tmp_path, monkeypatch):
    d = tmp_path / "inbox"
    d.mkdir()
    monkeypatch.setattr(nougenmsg, "_codex_inbox_dirs", lambda archive=False: [str(d)])
    return d


def _write(d, name, text, mtime):
    p = d / name
    p.write_text(json.dumps({"text": text}), encoding="utf-8")
    os.utime(p, (mtime, mtime))
    return p


def test_vanished_file_between_glob_and_sort(tmp_path, monkeypatch):
    d = _inbox(tmp_path, monkeypatch)
    _write(d, "a.json", "older", 1_700_000_000)
    _write(d, "b.json", "newer", 1_700_000_100)
    gone = str(d / "archived-meanwhile.json")

    real_glob = nougenmsg.glob.glob
    monkeypatch.setattr(nougenmsg.glob, "glob", lambda pat: real_glob(pat) + [gone])

    msgs = NouGenMsgBus.read_inbox(target="codex")

    assert [m["text"] for m in msgs] == ["newer", "older"]


def test_newest_first_limit_and_mtime(tmp_path, monkeypatch):
    d = _inbox(tmp_path, monkeypatch)
    for i in range(4):
        _write(d, f"m{i}.json", f"msg{i}", 1_700_000_000 + i * 10)

    msgs = NouGenMsgBus.read_inbox(target="codex", limit=2)

    assert [m["text"] for m in msgs] == ["msg3", "msg2"]
    assert msgs[0]["_file"] == "m3.json"
    assert msgs[0]["_mtime"] == 1_700_000_030


def test_duplicate_copies_collapse(tmp_path, monkeypatch):
    d = _inbox(tmp_path, monkeypatch)
    for name, t in (("x1.json", 1_700_000_000), ("x2.json", 1_700_000_050)):
        p = d / name
        p.write_text(json.dumps({"message_id": "m-1", "content": "hi"}), encoding="utf-8")
        os.utime(p, (t, t))

    msgs = NouGenMsgBus.read_inbox(target="codex")

    assert len(msgs) == 1
    assert msgs[0]["text"] == "hi"
    assert msgs[0]["_file"] == "x2.json"
