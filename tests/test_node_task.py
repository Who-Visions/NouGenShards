"""The grid watcher must not start its own tree on a box whose node has its own task."""
import importlib.util
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from nougen_shards import node_task  # noqa: E402

OWN = "NouGen NGS Node (tester-box)"
MISSING = 0x80070002


def _schtasks(monkeypatch, tasks):
    """``tasks`` maps an installed task name to the command it runs."""
    calls = []

    def run(cmd, **_kwargs):
        calls.append(cmd)
        xml = tasks.get(cmd[3])
        return subprocess.CompletedProcess(cmd, 0 if xml is not None else MISSING,
                                           stdout=(xml or "").encode("utf-16-le"))

    monkeypatch.setattr(node_task.subprocess, "run", run)
    monkeypatch.setenv("NOUGEN_NODE_NAME", "Tester-Box")
    monkeypatch.delenv("NOUGEN_NODE_TASK", raising=False)
    return calls


def test_watcher_delegates_to_the_box_own_task(monkeypatch):
    _schtasks(monkeypatch, {OWN: "cmd /c C:\\somewhere\\my_node.cmd"})
    assert node_task.delegated_task() == OWN


def test_watcher_keeps_starting_the_node_without_an_own_task(monkeypatch):
    _schtasks(monkeypatch, {})
    assert node_task.delegated_task() is None


def test_watcher_keeps_starting_when_the_own_task_is_the_boot_script(monkeypatch):
    _schtasks(monkeypatch, {OWN: "wscript run_hidden.vbs C:\\tree\\tools\\NGS_Node_Boot.cmd"})
    assert node_task.delegated_task() is None
    assert node_task.repair_task() == OWN


@pytest.mark.parametrize("tasks, ran", [
    ({node_task.DEFAULT_TASK: "x", OWN: "x"}, OWN),
    ({node_task.DEFAULT_TASK: "x"}, node_task.DEFAULT_TASK),
])
def test_repair_worker_runs_the_right_task(monkeypatch, tasks, ran):
    calls = []

    def run(cmd, **_kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0 if cmd[3] in tasks else MISSING, stdout=b"")

    _schtasks(monkeypatch, tasks)
    monkeypatch.setattr(node_task.subprocess, "run", run)
    assert node_task.main() == 0
    assert calls[-1] == ["schtasks", "/Run", "/TN", ran]


def test_repair_never_guesses_the_shared_task_when_the_query_fails(monkeypatch):
    _schtasks(monkeypatch, {})

    def run(cmd, **_kwargs):
        raise subprocess.TimeoutExpired(cmd, 5)

    monkeypatch.setattr(node_task.subprocess, "run", run)
    assert node_task.repair_task() == OWN
    assert node_task.main() == 1


@pytest.mark.parametrize("code", [0x80070005, 0x800706BA, 1, -2147024891])
def test_a_failed_lookup_is_not_a_missing_task(monkeypatch, code):
    # Access denied, service unavailable, anything unknown: never the other tree.
    _schtasks(monkeypatch, {})
    monkeypatch.setattr(node_task.subprocess, "run",
                        lambda cmd, **_k: subprocess.CompletedProcess(cmd, code, stdout=b""))
    assert node_task.repair_task() == OWN
    assert node_task.delegated_task() == OWN
    monkeypatch.setenv("NOUGEN_NODE_TASK", "my task")
    assert node_task.delegated_task() == "my task"


def test_watcher_still_delegates_when_only_the_second_lookup_fails(monkeypatch):
    _schtasks(monkeypatch, {})
    codes = iter([0, 0x80070005])
    monkeypatch.setattr(node_task.subprocess, "run",
                        lambda cmd, **_k: subprocess.CompletedProcess(cmd, next(codes), stdout=b""))
    assert node_task.delegated_task() == OWN


def test_missing_is_read_from_a_signed_exit_code_too(monkeypatch):
    _schtasks(monkeypatch, {})
    monkeypatch.setattr(node_task.subprocess, "run",
                        lambda cmd, **_k: subprocess.CompletedProcess(cmd, MISSING - 2**32, stdout=b""))
    assert node_task.repair_task() == node_task.DEFAULT_TASK


def test_node_task_env_wins_in_the_worker(monkeypatch):
    calls = _schtasks(monkeypatch, {"my task": "x", OWN: "x"})
    monkeypatch.setenv("NOUGEN_NODE_TASK", "my task")
    assert node_task.main() == 0
    assert calls == [["schtasks", "/Run", "/TN", "my task"]]


@pytest.mark.skipif(sys.platform != "win32", reason="the grid watcher is Windows only")
@pytest.mark.parametrize("own, started, ran", [(OWN, 0, [OWN]), (None, 1, [])])
def test_start_grid_runs_the_own_task_and_still_checks_the_tunnel(tmp_path, monkeypatch, own, started, ran):
    monkeypatch.setitem(sys.modules, "keymaker_peel", types.ModuleType("keymaker_peel"))
    monkeypatch.setenv("NOUGEN_HOME", str(tmp_path))
    monkeypatch.setenv("NGS_REPO", str(ROOT))
    spec = importlib.util.spec_from_file_location("start_grid_under_test", ROOT / "tools" / "start_grid.py")
    grid = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(grid)
    starts, runs, tunnels = [], [], []
    monkeypatch.setattr(grid, "peel", lambda *_a: "token")
    monkeypatch.setattr(grid, "port_up", lambda: None)
    monkeypatch.setattr(grid, "port_taken", lambda: None)
    monkeypatch.setattr(grid, "_start_node", lambda arg: starts.append(arg))
    monkeypatch.setattr(grid, "_own_node_task", lambda: own)
    monkeypatch.setattr(grid, "_run_task", runs.append)
    monkeypatch.setattr(grid, "_start_tunnel_if_needed", lambda: tunnels.append(1) or 0)
    monkeypatch.setattr(grid, "_authenticated_probe", lambda: None)
    grid.main()
    assert (len(starts), runs, len(tunnels)) == (started, ran, 1)
