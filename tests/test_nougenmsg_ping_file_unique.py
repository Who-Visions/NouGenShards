"""Two pings in the same clock tick must land as two inbox files.

Inbox drops were named ``ping_<ms>.json`` and opened with "w": when
time.time() returned the same millisecond twice (coarse clock, back-to-back
sends) the second ping overwrote the first and one message was lost.
"""

import json
from pathlib import Path

import pytest

from nougen_shards import nougenmsg
from nougen_shards.nougenmsg import AgentPinger


@pytest.fixture
def frozen_clock(monkeypatch):
    monkeypatch.setattr(nougenmsg.time, "time", lambda: 1_764_500_000.123)


def _texts(folder: Path) -> list:
    out = []
    for p in sorted(folder.glob("ping_*.json")):
        data = json.loads(p.read_text(encoding="utf-8"))
        out.append(data.get("text") or data.get("prompt"))
    return out


def test_codex_inbox_keeps_both_pings_in_one_tick(tmp_path, monkeypatch, frozen_clock):
    monkeypatch.setattr(nougenmsg, "_codex_inbox_dirs", lambda archive=False: [str(tmp_path)])
    AgentPinger._drop_codex_inbox("first")
    AgentPinger._drop_codex_inbox("second")
    texts = _texts(tmp_path)
    assert len(texts) == 2
    assert any("first" in t for t in texts) and any("second" in t for t in texts)


def test_antigravity_inbox_keeps_both_pings_in_one_tick(tmp_path, monkeypatch, frozen_clock):
    a, b = tmp_path / "a", tmp_path / "b"
    monkeypatch.setattr(nougenmsg, "_agy_inbox_dirs", lambda archive=False: [str(a), str(b)])
    monkeypatch.setattr(nougenmsg, "_tenant_scope", lambda: True)  # file inboxes only, no pipe
    r1 = AgentPinger.ping_antigravity("first")
    r2 = AgentPinger.ping_antigravity("second")
    for folder in (a, b):
        texts = _texts(folder)
        assert len(texts) == 2
        assert any("first" in t for t in texts) and any("second" in t for t in texts)
    assert r1["primary"] != r2["primary"]


def test_tenant_claude_inbox_keeps_both_pings_in_one_tick(tmp_path, monkeypatch, frozen_clock):
    monkeypatch.setattr(nougenmsg, "_tenant_scope", lambda: True)
    monkeypatch.setattr(AgentPinger, "_claude_inbox_dir", staticmethod(lambda: str(tmp_path)))
    AgentPinger.ping_claude("first")
    AgentPinger.ping_claude("second")
    assert sorted(_texts(tmp_path)) == ["first", "second"]


def test_ping_file_name_matches_reader_glob(frozen_clock):
    name = nougenmsg._ping_file_name()
    assert Path(name).match("ping_*.json")
    assert name.startswith("ping_1764500000123_")
    assert name != nougenmsg._ping_file_name()
