"""The launcher finds a working install each run and never trusts a dead one."""

import os, sys, pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "tools"))
import nougen_launch as L
import pytest

REAL = L.loads


@pytest.fixture(autouse=True)
def ok(monkeypatch):
    monkeypatch.setattr(L, "loads", lambda e, c: True)


SUB = "Scripts" if os.name == "nt" else "bin"
NAME = "nougen.exe" if os.name == "nt" else "nougen"


def make(home, rel, ver, clone=True, shebang=None):
    r = home / rel
    b = r / ".venv" / SUB
    b.mkdir(parents=True)
    (b / NAME).write_text(
        (shebang or "#!" + ("/bin/sh" if os.name != "nt" else "x")) + "\n"
    )
    (r / "pyproject.toml").write_text(f'version = "{ver}"\n')
    if clone:
        (r / ".git").mkdir()
    else:
        (r / ".git").write_text("gitdir: x")
    return b / NAME


def test_newest_full_clone_wins(tmp_path, monkeypatch):
    monkeypatch.delenv("NOUGEN_BIN_DIR", raising=False)
    monkeypatch.delenv("NOUGEN_HOME", raising=False)
    make(tmp_path, "NouGen/old", "1.9.0")
    new = make(tmp_path, ".nougen/repo", "1.10.0")
    make(tmp_path, ".nougen/worktrees/wip", "9.0.0", clone=False)
    assert L.find("nougen", tmp_path) == new


def test_worktree_used_when_it_is_all_there_is(tmp_path, monkeypatch):
    monkeypatch.delenv("NOUGEN_BIN_DIR", raising=False)
    w = make(tmp_path, ".nougen/worktrees/wip", "1.0.0", clone=False)
    assert L.find("nougen", tmp_path) == w


def test_removed_install_is_replaced_next_run(tmp_path, monkeypatch):
    monkeypatch.delenv("NOUGEN_BIN_DIR", raising=False)
    a = make(tmp_path, "NouGen/a", "2.0")
    b = make(tmp_path, "NouGen/b", "1.0")
    assert L.find("nougen", tmp_path) == a
    a.unlink()
    assert L.find("nougen", tmp_path) == b


def test_dead_interpreter_skipped(tmp_path, monkeypatch):
    if os.name == "nt":
        return
    monkeypatch.delenv("NOUGEN_BIN_DIR", raising=False)
    make(tmp_path, "NouGen/a", "2.0", shebang="#!/gone/python")
    b = make(tmp_path, "NouGen/b", "1.0")
    assert L.find("nougen", tmp_path) == b


def test_nothing_found(tmp_path):
    assert L.find("nougen", tmp_path) is None


def test_override(tmp_path, monkeypatch):
    e = make(tmp_path, "x", "1.0")
    monkeypatch.setenv("NOUGEN_BIN_DIR", str(e.parent))
    assert L.find("nougen") == e


def test_default_branch_beats_newer_feature_clone(tmp_path, monkeypatch):
    monkeypatch.delenv("NOUGEN_BIN_DIR", raising=False)
    make(tmp_path, "NouGen/feat", "2.0")
    m = make(tmp_path, "NouGen/main", "1.0")
    (tmp_path / "NouGen/feat/.git/HEAD").write_text("ref: refs/heads/feat/x")
    (tmp_path / "NouGen/main/.git/HEAD").write_text("ref: refs/heads/main")
    assert L.find("nougen", tmp_path) == m


def test_install_that_cannot_start_is_skipped(tmp_path, monkeypatch):
    monkeypatch.delenv("NOUGEN_BIN_DIR", raising=False)
    bad = make(tmp_path, "NouGen/a", "2.0")
    good = make(tmp_path, "NouGen/b", "1.0")
    monkeypatch.setattr(L, "loads", lambda e, c: e != bad)
    assert L.find("nougen", tmp_path) == good


def test_probe_rejects_a_missing_command(tmp_path):
    fake = pathlib.Path(sys.executable).parent / "nougen"
    assert REAL(fake, "no-such-command-xyz") is False
