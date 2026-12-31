"""The installer keeps other hooks, backs files up, and settles after one run."""
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "tools"))
import install_native_recall as I  # noqa: E402

OTHER = {"type": "command", "command": "other-tool"}


def home(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".gemini/config").mkdir(parents=True)
    (tmp_path / ".claude/settings.json").write_text(json.dumps(
        {"model": "x", "hooks": {"UserPromptSubmit": [{"hooks": [OTHER]}]}}), encoding="utf-8")
    return tmp_path


def test_wires_both_assistants_and_keeps_other_hooks(tmp_path, monkeypatch):
    h = home(tmp_path, monkeypatch)
    I.install(h, h / "bin")
    s = json.loads((h / ".claude/settings.json").read_text(encoding="utf-8"))
    prompts = [k["command"] for g in s["hooks"]["UserPromptSubmit"] for k in g["hooks"]]
    assert prompts == ["nougen-reflex prompt", "other-tool"] and s["model"] == "x"
    assert "nougen-reflex" in json.loads((h / ".gemini/config/hooks.json").read_text(encoding="utf-8"))
    assert (h / "bin/nougen-reflex").is_file() and list((h / ".claude").glob("settings.json.bak-*"))


def test_second_run_changes_nothing(tmp_path, monkeypatch):
    h = home(tmp_path, monkeypatch)
    I.install(h, h / "bin")
    assert I.install(h, h / "bin") == []


def test_dry_run_writes_nothing(tmp_path, monkeypatch):
    h = home(tmp_path, monkeypatch)
    before = (h / ".claude/settings.json").read_text(encoding="utf-8")
    assert I.install(h, h / "bin", dry=True)
    assert not (h / "bin").exists() and (h / ".claude/settings.json").read_text(encoding="utf-8") == before


def test_absent_assistants_are_left_alone(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    I.install(tmp_path, tmp_path / "bin")
    assert not (tmp_path / ".claude").exists() and not (tmp_path / ".gemini").exists()


def test_target_reuses_the_existing_command_folder_only(tmp_path, monkeypatch):
    for rel in (".cargo/bin", "repo/.venv/bin", "tools/bin"):
        (tmp_path / rel).mkdir(parents=True)
    (tmp_path / "repo/.venv/pyvenv.cfg").write_text("")
    (tmp_path / "repo/.venv/bin/nougen").write_text("")
    monkeypatch.setenv("PATH", I.os.pathsep.join(str(tmp_path / r) for r in (".cargo/bin", "repo/.venv/bin", "tools/bin")))
    assert I.bin_dir(tmp_path) == tmp_path / ".local/bin"
    (tmp_path / "tools/bin/nougen").write_text("")
    assert I.bin_dir(tmp_path) == tmp_path / "tools/bin"
