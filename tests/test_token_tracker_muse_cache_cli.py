"""`token_tracker.py --muse-cache < rows.json` must print only the estimate.

The module runs its whole cross-provider report at top level (scanning
~/.claude, Antigravity, Codex, Gemini CLI and the Fleet ledger). The
--muse-cache exit used to sit after that report, so piping Muse rows in
first scanned every local transcript and printed the full report, then
the estimate. The estimate must be the whole output.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "token_tracker.py"


def test_muse_cache_flag_prints_only_the_estimate(tmp_path):
    rows = [
        {"agent_id": "main", "message_id": "m1", "input_tokens": 100_000,
         "output_tokens": 1_000, "created_at": 1},
        {"agent_id": "main", "message_id": "m2", "input_tokens": 120_000,
         "output_tokens": 1_000, "created_at": 2},
    ]
    env = dict(os.environ)
    # Empty home: nothing real is scanned even if the report runs.
    env["HOME"] = str(tmp_path)
    env["USERPROFILE"] = str(tmp_path)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--muse-cache"],
        input=json.dumps(rows),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout.lstrip()
    assert out.startswith("--- Muse cache estimate"), out[:400]
    assert "--- Claude Code ---" not in out
    assert "Total input: 220,000" in out
