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


def _schtasks(monkeypatch, tasks):
    """``tasks`` maps an installed task name to the command it runs."""
    calls = []

    def run(cmd, **_kwargs):
        calls.append(cmd)
        xml = tasks.get(cmd[3])
        return subprocess.CompletedProcess(cmd, 0 if xml is not None else 1,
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
