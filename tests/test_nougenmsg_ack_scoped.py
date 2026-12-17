"""ack_message archives from the same identity-scoped inbox read_inbox reads,
and the inbox reader prints the id that --ack-message needs."""
import json
import os
import subprocess
import sys
from pathlib import Path

from nougen_shards import nougenmsg

REPO = Path(__file__).resolve().parents[1]


def _drop(inbox: Path, message_id: str, name: str = "m.json") -> Path:
    inbox.mkdir(parents=True, exist_ok=True)
    path = inbox / name
    path.write_text(json.dumps({"message_id": message_id, "text": "hi", "sender": "peer"}),
                    encoding="utf-8")
    return path


def _owner_home(monkeypatch, home: Path) -> None:
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))


def test_ack_honors_codex_inbox_override(tmp_path, monkeypatch):
    monkeypatch.setattr(nougenmsg, "_tenant_scope", lambda: False)
    _owner_home(monkeypatch, tmp_path / "owner")
    override = tmp_path / "custom_codex_inbox"
    monkeypatch.setenv("NOUGEN_CODEX_INBOX", str(override))
    msg = _drop(override, "m-override")

    assert [m["message_id"] for m in nougenmsg.NouGenMsgBus.read_inbox(target="codex")] == ["m-override"]
    assert nougenmsg.NouGenMsgBus.ack_message("m-override", target="codex") == 1
    assert not msg.exists()
    assert (override / "archive" / "m.json").exists()


def test_tenant_ack_archives_tenant_inbox_not_owner(tmp_path, monkeypatch):
    owner_home = tmp_path / "owner"
    tenant_root = tmp_path / "tenant"
    _owner_home(monkeypatch, owner_home)
    monkeypatch.delenv("NOUGEN_CODEX_INBOX", raising=False)
    monkeypatch.setattr(nougenmsg, "_tenant_scope", lambda: True)
    monkeypatch.setattr(nougenmsg, "_home", lambda: str(tenant_root))
    owner_msg = _drop(owner_home / ".codex" / "inbox", "m-shared")
    tenant_msg = _drop(tenant_root / "inbox" / "codex", "m-shared")

    assert nougenmsg.NouGenMsgBus.ack_message("m-shared", target="codex") == 1
    assert owner_msg.exists(), "a tenant ack must never touch the owner's inbox"
    assert not tenant_msg.exists()
    assert (tenant_root / "inbox" / "codex" / "archive" / "m.json").exists()


def test_tenant_ack_antigravity_stays_in_tenant_root(tmp_path, monkeypatch):
    owner_home = tmp_path / "owner"
    tenant_root = tmp_path / "tenant"
    _owner_home(monkeypatch, owner_home)
    monkeypatch.setattr(nougenmsg, "_tenant_scope", lambda: True)
    monkeypatch.setattr(nougenmsg, "_home", lambda: str(tenant_root))
    owner_msg = _drop(owner_home / ".gemini" / "config" / "inbox", "m-agy")
    tenant_msg = _drop(tenant_root / "inbox" / "antigravity", "m-agy")

    assert nougenmsg.NouGenMsgBus.ack_message("m-agy", target="antigravity") == 1
    assert owner_msg.exists()
    assert not tenant_msg.exists()


def test_inbox_reader_prints_the_id_ack_needs(tmp_path):
    inbox = tmp_path / "codex_inbox"
    _drop(inbox, "m-visible-123")
    env = dict(os.environ)
    env.update({
        "NOUGEN_CODEX_INBOX": str(inbox),
        "HOME": str(tmp_path / "owner"),
        "USERPROFILE": str(tmp_path / "owner"),
        "PYTHONPATH": str(REPO / "src"),
        "PYTHONIOENCODING": "utf-8",
    })
    out = subprocess.run(
        [sys.executable, str(REPO / "tools" / "nougenmsg.py"), "--inbox", "--target", "codex"],
        capture_output=True, text=True, encoding="utf-8", env=env,
        timeout=int(os.environ.get("NOUGEN_TEST_CLI_TIMEOUT_S", "60")),
    )
    assert out.returncode == 0, out.stderr
    assert "id: m-visible-123" in out.stdout
