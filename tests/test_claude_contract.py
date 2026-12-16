"""The managed contract preserves an operator's own Claude instructions."""
from nougen_shards import claude_contract as cc


def test_contract_lifecycle(tmp_path, monkeypatch):
    target = tmp_path / ".claude" / "CLAUDE.md"
    target.parent.mkdir()
    target.write_text("user before\n", encoding="utf-8")
    monkeypatch.setenv("NOUGEN_CLAUDE_MD_PATH", str(target))
    assert cc.update()["changed"]
    first = target.read_text()
    assert first.count(cc.BEGIN) == 1 and cc.state() == "present"
    assert not cc.update()["changed"]
    assert target.read_text() == first
    target.write_text(first + "user after\n")
    assert not cc.update()["changed"]
    assert cc.update(uninstall=True)["changed"]
    assert target.read_text() == "user before\nuser after\n"
    assert cc.state() == "missing"


def test_stale_and_discovery(tmp_path, monkeypatch):
    target = tmp_path / "CLAUDE.md"
    monkeypatch.setenv("NOUGEN_CLAUDE_MD_PATH", str(target))
    cc.update()
    target.write_text(target.read_text().replace("Claude coaches", "Claude directs"))
    assert cc.state() == "stale"
    monkeypatch.setattr(cc.shutil, "which", lambda name: f"/bin/{name}" if name in {"codex", "agy", "ollama"} else None)
    from nougen_shards import keymaker
    monkeypatch.setattr(keymaker, "list_providers", lambda: ["NVIDIA_API_KEY", "OPENROUTER_API_KEY", "HF_TOKEN"])
    lines = "\n".join(cc.available_lanes())
    for command in ("codex exec", "agy -p", "ollama run", "NvidiaNimClient", "nougen router chat", "--provider huggingface"):
        assert command in lines
    assert "secret-value" not in lines


def test_hook_install_manages_contract_on_temp_home(tmp_path, monkeypatch):
    from nougen_shards import agent_hooks
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("NOUGEN_CLAUDE_MD_PATH", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "other-profile"))
    monkeypatch.setattr(cc, "host_paths", lambda: {})
    settings = home / ".claude" / "settings.json"
    agent_hooks.install(settings, python="/x/python")
    target = home / ".claude" / "CLAUDE.md"
    assert target.exists() and cc.state(target) == "present"
    assert not cc.contract_path().exists()
    assert agent_hooks.status(settings)["contract"] == "present"
    agent_hooks.install(settings, python="/x/python", uninstall=True)
    assert cc.state(target) == "missing"


def test_hook_honors_explicit_contract_override(tmp_path, monkeypatch):
    target = tmp_path / "custom.md"
    monkeypatch.setenv("NOUGEN_CLAUDE_MD_PATH", str(target))
    monkeypatch.setattr(cc, "host_paths", lambda: {})
    assert cc.hook_contract_paths(tmp_path / "settings.json") == {"claude": target}


def test_unreadable_contract_is_reported_without_writing(tmp_path):
    target = tmp_path / "CLAUDE.md"
    assert cc.state(target) == "missing"
    original = bytes([0xff, 0xfe, 0x0a])
    target.write_bytes(original)
    assert cc.state(target) == "unreadable"
    assert target.read_bytes() == original
    assert cc.state(tmp_path) == "unreadable"
