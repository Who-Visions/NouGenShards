"""handoff_guard.py run the way the harness runs it: a subprocess with the hook event on stdin."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

GUARD = Path(__file__).resolve().parents[1] / "tools" / "handoff_guard.py"
SID = "session-under-test"


@pytest.fixture
def guard(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "unfinished.txt").write_text("work in progress", encoding="utf-8")
    handoffs = tmp_path / "handoffs"
    env = {**os.environ, "NOUGEN_REPO": str(repo), "NOUGEN_HANDOFF_DIR": str(handoffs), "PYTHONIOENCODING": "utf-8"}

    class Guard:
        marker = handoffs / ".sessions" / f"{SID}.start"

        @staticmethod
        def run(mode, **event):
            out = subprocess.run([sys.executable, str(GUARD), "--mode", mode], env=env, encoding="utf-8",
                                 input=json.dumps({"session_id": SID, **event}), capture_output=True, timeout=60)
            assert out.returncode == 0, out.stderr
            return out.stdout

        @classmethod
        def started(cls, seconds_ago):
            cls.marker.parent.mkdir(parents=True, exist_ok=True)
            cls.marker.write_text(str(time.time() - seconds_ago), encoding="utf-8")

        @staticmethod
        def handoff(seconds_ago):
            folder = handoffs / "claude cli handoffs"
            folder.mkdir(parents=True, exist_ok=True)
            note = folder / "handoff_20260101T000000Z_node_main.md"
            note.write_text("# note", encoding="utf-8")
            when = time.time() - seconds_ago
            os.utime(note, (when, when))

    return Guard


@pytest.mark.parametrize("source", ["compact", "resume"])
def test_handoff_still_counts_after_the_session_continues(guard, source):
    guard.started(seconds_ago=3600)
    guard.handoff(seconds_ago=600)
    assert guard.run("stop") == ""
    guard.run("sessionstart", source=source)
    assert guard.run("stop") == ""


@pytest.mark.parametrize("source", ["compact", "resume"])
def test_continuing_still_shows_the_latest_handoff(guard, source):
    guard.started(seconds_ago=3600)
    guard.handoff(seconds_ago=600)
    assert "# note" in json.loads(guard.run("sessionstart", source=source))["hookSpecificOutput"]["additionalContext"]


def test_warning_survives_compaction_when_no_handoff_was_written(guard):
    guard.handoff(seconds_ago=7200)
    guard.started(seconds_ago=3600)
    guard.run("sessionstart", source="compact")
    assert "no handoff has been written" in guard.run("stop")


@pytest.mark.parametrize("event", [{"source": "startup"}, {"source": "clear"}, {}])
def test_a_new_session_does_not_inherit_an_older_handoff(guard, event):
    guard.started(seconds_ago=3600)
    guard.handoff(seconds_ago=600)
    guard.run("sessionstart", **event)
    assert "no handoff has been written" in guard.run("stop")


@pytest.mark.parametrize("content", [None, "", "not a time", "nan", "inf"])
def test_missing_or_damaged_marker_is_replaced(guard, content):
    if content is not None:
        guard.started(seconds_ago=0)
        guard.marker.write_text(content, encoding="utf-8")
    before = time.time()
    guard.run("sessionstart", source="compact")
    assert before - 1 <= float(guard.marker.read_text(encoding="utf-8")) <= time.time() + 1
