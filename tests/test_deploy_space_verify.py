"""The Space deploy workflow's verify step, run for real with stubbed network.

The step used to wait ten minutes and then print an HTML page when the Space
was paused by Hugging Face. It now reads the Space's runtime stage and fails
with the reason. These tests run the step's own shell script, taken from the
workflow file, with `curl` and `sleep` replaced on PATH.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "deploy-space.yml"
SHA = "0123456789abcdef0123456789abcdef01234567"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _verify_script() -> str:
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    for job in doc["jobs"].values():
        for step in job.get("steps", []):
            if step.get("name") == "Verify deployed node boots":
                return step["run"]
    raise AssertionError("verify step not found in deploy-space.yml")


def _run(tmp_path: Path, health: str, runtime: str) -> subprocess.CompletedProcess:
    """Run the verify script with canned responses for the two URLs it calls."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (tmp_path / "health.txt").write_text(health, encoding="utf-8")
    (tmp_path / "api.json").write_text(runtime, encoding="utf-8")
    calls = tmp_path / "calls.log"
    curl = bin_dir / "curl"
    curl.write_text(
        "#!/bin/bash\n"
        'url="${@: -1}"\n'
        f'echo "$url" >> "{calls}"\n'
        'case "$url" in\n'
        f'  *huggingface.co/api/spaces/*) cat "{tmp_path / "api.json"}" ;;\n'
        f'  *) cat "{tmp_path / "health.txt"}" ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    sleep = bin_dir / "sleep"
    sleep.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    for tool in (curl, sleep):
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HF_TOKEN": "stub-token",
        "HF_SPACE": "owner/Some_Space",
        "HF_SPACE_HOST": "",
        "DEPLOY_SHA": SHA,
    }
    result = subprocess.run(
        ["bash", "-e", "-c", _verify_script()],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    result.calls = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
    return result


def test_new_build_reporting_its_sha_passes(tmp_path):
    result = _run(tmp_path, f'{{"status":"ok","deploy_sha":"{SHA}"}}', '{"runtime":{"stage":"RUNNING"}}')
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Node is up on the new build" in result.stdout
    assert result.calls == ["https://owner-some-space.hf.space/health"]


def test_paused_space_fails_fast_with_the_reason(tmp_path):
    result = _run(
        tmp_path,
        "<!DOCTYPE html><html><title>Hugging Face</title></html>",
        '{"runtime":{"stage":"PAUSED","errorMessage":"Flagged as abusive"}}',
    )
    assert result.returncode == 1
    assert "is PAUSED" in result.stdout
    assert "Flagged as abusive" in result.stdout
    # Six polls of each URL, not sixty: the stage held for a minute.
    assert len(result.calls) == 12


def test_building_space_waits_the_full_window(tmp_path):
    page = "<!DOCTYPE html>" + "x" * 5000
    result = _run(tmp_path, page, '{"runtime":{"stage":"BUILDING"}}')
    assert result.returncode == 1
    assert "within 10 minutes" in result.stdout
    assert "Space stage: BUILDING" in result.stdout
    assert len(result.calls) == 120
    # The page is cut, not dumped whole into the log.
    assert "x" * 400 not in result.stdout


def test_unreadable_runtime_answer_does_not_fail_fast(tmp_path):
    result = _run(tmp_path, "not ready", "<html>gateway error</html>")
    assert result.returncode == 1
    assert "within 10 minutes" in result.stdout
    assert len(result.calls) == 120
