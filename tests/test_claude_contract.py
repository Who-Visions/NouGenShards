"""The managed contract preserves an operator's own Claude instructions."""
import re
from pathlib import Path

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
    monkeypatch.setenv("NVIDIA_API_KEY", "secret-value")
    lines = "\n".join(cc.available_lanes())
    for command in ("codex exec", "agy -p", "ollama run", "NvidiaNimClient", "nougen router chat", "--provider huggingface"):
        assert command in lines
    assert "secret-value" not in lines


def test_hook_install_manages_contract_on_temp_home(tmp_path, monkeypatch):
    from nougen_shards import agent_hooks
    home = tmp_path / "home"
    for name in ("NOUGEN_NODE_ID", "NOUGEN_MACHINE_ID", "NOUGEN_CLAUDE_MD_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setattr(cc.shutil, "which", lambda _name: None)
    monkeypatch.setattr(cc, "machine_id", lambda: "fixture-machine")
    monkeypatch.setattr(cc, "available_lanes", lambda: [])
    settings = home / ".claude" / "settings.json"
    assert not settings.parent.exists()
    agent_hooks.install(settings, python="/x/python")
    target = home / ".claude" / "CLAUDE.md"
    assert target.exists() and cc.state() == "present"
    assert agent_hooks.status(settings)["contract"] == "present"
    agent_hooks.install(settings, python="/x/python", uninstall=True)
    assert cc.state() == "missing"


def test_golden_render_is_stable_and_machine_specific(monkeypatch):
    monkeypatch.delenv("NOUGEN_NODE_ID", raising=False)
    monkeypatch.setenv("NOUGEN_MACHINE_ID", "fake-machine-a")
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setattr(cc.shutil, "which", lambda _name: None)
    monkeypatch.setattr(cc, "available_lanes", lambda: [])
    first = cc.block().encode()
    assert cc.block().encode() == first
    monkeypatch.setenv("NOUGEN_MACHINE_ID", "fake-machine-b")
    assert cc.block().encode() != first


def test_contract_shipped_surfaces_have_no_private_data(tmp_path, monkeypatch):
    from nougen_shards import keymaker
    repo = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("NOUGEN_MACHINE_ID", "fixture-machine")
    monkeypatch.setenv("SHELL", "/bin/sh")
    monkeypatch.setattr(cc.shutil, "which", lambda _name: None)
    monkeypatch.setattr(keymaker, "list_providers", lambda: [])
    denylist = repo / ".nougen-contract-denylist"
    private = denylist.read_text(encoding="utf-8").splitlines() if denylist.exists() else []
    surfaces = [cc.CONTRACT, cc.block()]
    surfaces += [(repo / name).read_text(encoding="utf-8") for name in ("CLAUDE.md", "AGENTS.md", "GEMINI.md")]
    patterns = (r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", r"/(?:Users|home)/[^/\s]+", r"\b(?:[a-z0-9-]+\.)+(?:local|lan|internal)\b")
    for surface in surfaces:
        for pattern in patterns:
            assert not re.search(pattern, surface, re.I)
        for secret in private:
            if secret.strip() and not secret.lstrip().startswith("#"):
                assert secret not in surface


def test_install_selected_claude_and_detected_peers_preserves_user_lines(tmp_path, monkeypatch):
    from nougen_shards import agent_hooks
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.delenv("NOUGEN_CLAUDE_MD_PATH", raising=False)
    monkeypatch.setattr(cc.shutil, "which", lambda name: "/bin/" + name if name in {"claude", "codex", "gemini"} else None)
    monkeypatch.setattr(cc, "machine_id", lambda: "fixture-machine")
    monkeypatch.setattr(cc, "available_lanes", lambda: [])
    claude = home / ".claude" / "CLAUDE.md"
    codex = home / ".codex" / "AGENTS.md"
    gemini = home / ".gemini" / "GEMINI.md"
    for path in (claude, codex, gemini):
        path.parent.mkdir(parents=True)
        path.write_text("user before\n", encoding="utf-8")
    settings = home / ".claude" / "settings.json"
    agent_hooks.install(settings, python="/x/python")
    agent_hooks.install(settings, python="/x/python")
    for path in (claude, codex, gemini):
        assert path.read_text().count(cc.BEGIN) == 1
        path.write_text(path.read_text() + "user after\n", encoding="utf-8")
    agent_hooks.install(settings, python="/x/python", uninstall=True)
    for path in (claude, codex, gemini):
        assert path.read_text() == "user before\nuser after\n"
    untouched = tmp_path / "other-home"
    monkeypatch.setenv("HOME", str(untouched))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(untouched / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(untouched / ".codex"))
    monkeypatch.setattr(cc.shutil, "which", lambda _name: None)
    agent_hooks.install(untouched / ".claude" / "settings.json", python="/x/python")
    # The selected Claude profile is always managed, but undiscovered peers are not.
    assert sorted(untouched.rglob("*.md")) == [untouched / ".claude" / "CLAUDE.md"]
    assert agent_hooks.status(untouched / ".claude" / "settings.json")["contract"] == "present"


def test_nested_marker_never_deletes_instructions(tmp_path):
    import pytest
    target = tmp_path / "CLAUDE.md"
    original = (cc.BEGIN + " -->\npersonal instructions\n" + cc.block(portable=True)).encode()
    target.write_bytes(original)
    assert cc.state(target) == "malformed"
    for uninstall in (False, True):
        with pytest.raises(ValueError, match="Malformed"):
            cc.update(uninstall=uninstall, path=target)
        assert target.read_bytes() == original


def test_unreadable_contract_is_reported_without_writing(tmp_path):
    target = tmp_path / "CLAUDE.md"
    assert cc.state(target) == "missing"
    original = bytes([255, 254, 10])
    target.write_bytes(original)
    assert cc.state(target) == "unreadable"
    assert target.read_bytes() == original
    assert cc.state(tmp_path) == "unreadable"


def test_profile_install_survives_bad_sibling(monkeypatch, tmp_path):
    from nougen_shards import agent_hooks
    profile = tmp_path / "custom"
    profile.mkdir()
    sibling = tmp_path / "codex"
    sibling.mkdir()
    bad = sibling / "AGENTS.md"
    bad.write_text(cc.BEGIN)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(sibling))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
    monkeypatch.delenv("NOUGEN_CLAUDE_MD_PATH", raising=False)
    monkeypatch.setattr(cc.shutil, "which", lambda _: None)
    monkeypatch.setattr(cc, "available_lanes", lambda: [])
    report = agent_hooks.install(python="/x/python")
    assert report["contract"]["codex"]["state"] == "error"
    assert bad.read_text() == cc.BEGIN
    assert (profile / "settings.json").exists()
    assert (profile / "CLAUDE.md").exists()
    assert not (tmp_path / ".claude").exists()
    assert agent_hooks.status()["contract"] == "present"
    override = tmp_path / "override.md"
    monkeypatch.setenv("NOUGEN_CLAUDE_MD_PATH", str(override))
    assert cc.contract_path() == override
    assert agent_hooks.status()["contract"] == "missing"


def test_discovery_failure_preserves_diagnostics_and_handoff(monkeypatch, tmp_path):
    from unittest.mock import Mock
    from nougen_shards import agent_hooks as hooks, keymaker
    target = tmp_path / "CLAUDE.md"
    target.write_text(cc.block(portable=True))
    monkeypatch.setattr(keymaker, "list_providers", Mock(side_effect=RuntimeError))
    assert cc.state(target) == "unavailable"
    monkeypatch.setattr(hooks, "_marker", lambda _: tmp_path / "marker")
    monkeypatch.setattr(hooks, "latest_handoff_text", lambda: "fixture handoff")
    for name in ("recent_shards", "subscription_digest", "active_relay_summary"):
        monkeypatch.setattr(hooks, name, lambda: None)
    result = str(hooks.session_start({}))
    assert "fixture handoff" in result and "discovery unavailable" in result


def test_hook_contract_tracks_explicit_profile_or_override(tmp_path, monkeypatch):
    from nougen_shards import agent_hooks
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "unrelated"))
    monkeypatch.setattr(cc.shutil, "which", lambda _name: None)
    monkeypatch.setattr(cc, "machine_id", lambda: "fixture-machine")
    monkeypatch.setattr(cc, "available_lanes", lambda: [])
    monkeypatch.delenv("NOUGEN_CLAUDE_MD_PATH", raising=False)
    settings = tmp_path / "custom" / "settings.json"
    report = agent_hooks.install(settings, python="/x/python", dry_run=True)
    assert not settings.parent.exists()
    assert report["contract"]["claude"]["path"] == str(settings.with_name("CLAUDE.md"))
    override = tmp_path / "alternate" / "operator.md"
    monkeypatch.setenv("NOUGEN_CLAUDE_MD_PATH", str(override))
    agent_hooks.install(settings, python="/x/python")
    assert override.is_file()
    assert not settings.with_name("CLAUDE.md").exists()
    assert agent_hooks.status(settings)["contract"] == "present"


def test_text_after_the_opening_marker_is_never_deleted(tmp_path, monkeypatch):
    import pytest
    monkeypatch.setattr(cc, "machine_id", lambda: "fixture-machine")
    monkeypatch.setattr(cc, "available_lanes", lambda: [])
    target = tmp_path / "CLAUDE.md"
    cc.update(path=target)
    text = target.read_text(encoding="utf-8")
    first, rest = text.split("\n", 1)
    target.write_text(first + " <!-- personal reminder -->\n" + rest, encoding="utf-8")
    with pytest.raises(ValueError):
        cc.update(path=target)
    assert "personal reminder" in target.read_text(encoding="utf-8")
    assert cc.state(target) == "malformed"
