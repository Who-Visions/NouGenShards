"""The npm `nougen` command runs where the caller is, and only ever runs its own code."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

LAUNCHER = Path(__file__).resolve().parents[1] / "bin" / "nougenshards.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="needs node")

CLI = '''
import json, os, sys
import app, helper
print(json.dumps({"cwd": os.getcwd(), "argv": sys.argv[1:], "file": __file__, "json": json.__file__,
                  "app": app.__file__, "helper": helper.__file__}))
sys.exit(7)
'''


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_it_picks_the_same_python_as_the_shell(tmp_path):
    """Not the next one down: the first may be a Microsoft Store link, which a plain exists() misses."""
    (tmp_path / "bin").mkdir()
    shutil.copy(LAUNCHER, tmp_path / "bin" / "nougenshards.js")
    (tmp_path / "src" / "nougen_shards").mkdir(parents=True)
    (tmp_path / "src" / "nougen_shards" / "__init__.py").write_text("")
    (tmp_path / "src" / "nougen_shards" / "cli.py").write_text("import sys\nprint(sys.executable)")
    shell = subprocess.run("python -c \"import sys; print(sys.executable)\"", shell=True, capture_output=True,
                           text=True, timeout=60)
    ours = subprocess.run([NODE, str(tmp_path / "bin" / "nougenshards.js")], capture_output=True, text=True, timeout=60)
    assert shell.stdout.strip() and ours.stdout == shell.stdout, ours.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_with_no_python_on_path_it_stops_and_runs_nothing_from_the_callers_folder(tmp_path):
    here, empty = tmp_path / "caller", tmp_path / "empty"
    here.mkdir()
    empty.mkdir()
    shutil.copy(Path(os.environ["SYSTEMROOT"]) / "System32" / "whoami.exe", here / "python.exe")  # it would run
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("NODEFAULTCURRENTDIRECTORYINEXEPATH", "PATH")}
    done = subprocess.run([NODE, str(LAUNCHER), "chain", "ranks"], cwd=here, env={**env, "PATH": str(empty)},
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 1 and done.stdout == "" and "Python not found on PATH" in done.stderr


def test_it_runs_in_the_callers_folder_and_loads_nothing_from_it(tmp_path):
    pkg, here, extra = tmp_path / "pkg", tmp_path / "caller", tmp_path / "extra"
    for d in (pkg / "bin", pkg / "src" / "nougen_shards", here / "nougen_shards", extra):
        d.mkdir(parents=True)
    shutil.copy(LAUNCHER, pkg / "bin" / "nougenshards.js")
    (pkg / "src" / "nougen_shards" / "__init__.py").write_text("")
    (pkg / "src" / "nougen_shards" / "cli.py").write_text(CLI)
    (pkg / "app.py").write_text("")          # the dashboard is imported from the package's own top folder
    (extra / "helper.py").write_text("")     # and the caller's PYTHONPATH still counts
    for name in ("json.py", "app.py", "nougen_shards/__init__.py", "nougen_shards/cli.py"):
        (here / name).write_text("raise SystemExit('loaded from the caller')")
    (here / "python.exe").write_text("not a program")

    # This Python first on PATH, under the name the launcher asks for on each system.
    path = str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]
    # This setting makes Windows skip the current folder by itself, which would hide a launcher that does not.
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("NODEFAULTCURRENTDIRECTORYINEXEPATH", "PATH")}
    done = subprocess.run([NODE, str(pkg / "bin" / "nougenshards.js"), "chain", "a b", "--context", "notes.txt"],
                          cwd=here, env={**env, "PATH": path, "PYTHONPATH": str(extra)},
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 7, done.stderr  # the exit code comes through
    said = json.loads(done.stdout)
    assert os.path.realpath(said["cwd"]) == os.path.realpath(here)
    assert said["argv"] == ["chain", "a b", "--context", "notes.txt"]
    for key in ("file", "app"):
        assert Path(os.path.realpath(said[key])).is_relative_to(os.path.realpath(pkg))
    assert Path(os.path.realpath(said["helper"])).parent == Path(os.path.realpath(extra))
    assert not Path(os.path.realpath(said["json"])).is_relative_to(os.path.realpath(here))
