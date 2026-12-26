#!/usr/bin/env python
"""
Cross-agent handoff enforcement guard (Claude Code hooks; reusable by any harness).

The NouGen handoff contract only works if every agent (1) reads the latest
handoff before planning and (2) leaves one before ending. Relying on each agent
to *remember* is why parallel agents trip over each other. This guard makes it
structural:

  --mode sessionstart : record a session marker + inject the latest handoff as
                        context, so no agent can claim it didn't see prior work.
  --mode stop         : NON-blocking nudge. If the repo has uncommitted work and
                        no handoff was written this session, remind the agent to
                        write one. (Stop fires every turn, so it must not block.)
  --mode sessionend   : if no handoff was written this session, AUTO-WRITE a
                        git-state stub handoff so a session is NEVER traceless.

Reads the hook event JSON on stdin (Claude Code protocol). Safe to run anywhere;
all failures are swallowed so a hook can never wedge the session.
"""
import sys, os, json, glob, math, time, subprocess, datetime
from pathlib import Path

# Repo root resolves from this file (tools/ sits one level under the root); env wins.
REPO = Path(os.environ.get("NOUGEN_REPO") or Path(__file__).resolve().parents[1])
# Same registry the handoff CLI writes (nougen_shards.handoff._default_handoff_dir).
# The old default was the repo's stale .handoffs folder, so the guard never saw new handoffs.
HANDOFF_DIR = Path(os.environ.get("NOUGEN_HANDOFF_DIR") or (Path.home() / ".nougen" / "handoffs"))
SESS_DIR = HANDOFF_DIR / ".sessions"
AGENT = os.environ.get("NOUGEN_AGENT", "claude-cli")


def _arg(name, default=None):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


def _handoff_files():
    return glob.glob(str(HANDOFF_DIR / "**" / "handoff_*.md"), recursive=True)


def _latest_mtime():
    return max((os.path.getmtime(f) for f in _handoff_files()), default=0.0)


def _newest_text(limit=1800):
    files = _handoff_files()
    if not files:
        return "(no handoffs in registry yet)"
    # Prefer a manual handoff: an auto-stub (session ended without one) carries
    # only git state, so it is shown only when no manual handoff exists at all.
    manual = [f for f in files if not os.path.basename(f).endswith("_auto.md")]
    newest = max(manual or files, key=os.path.getmtime)
    try:
        return Path(newest).read_text(encoding="utf-8", errors="replace")[:limit]
    except Exception:
        return "(latest handoff unreadable)"


def _git(*args):
    try:
        return subprocess.run(["git", "-C", str(REPO), *args],
                              capture_output=True, text=True, timeout=15).stdout.strip()
    except Exception:
        return ""


def _marker(sid):
    return SESS_DIR / f"{sid}.start"


def _read_start(marker):
    """The recorded session start, or None when the marker is missing or damaged."""
    try:
        start = float(marker.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    return start if math.isfinite(start) else None


def _emit_context(event, text):
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": event, "additionalContext": text}}))


def main():
    try:
        evt = json.load(sys.stdin)
    except Exception:
        evt = {}
    mode = _arg("--mode", "stop")
    sid = evt.get("session_id", "unknown")
    SESS_DIR.mkdir(parents=True, exist_ok=True)
    marker = _marker(sid)

    if mode == "sessionstart":
        # SessionStart also fires when a running session is compacted or resumed. Resetting the
        # start then would make a handoff already written this session look too old to count.
        continuing = evt.get("source") in ("compact", "resume")
        if not (continuing and _read_start(marker) is not None):
            try:
                marker.write_text(str(time.time()), encoding="utf-8")
            except Exception:
                pass
        _emit_context("SessionStart",
                      "📋 LATEST CROSS-AGENT HANDOFF — read before planning; you MUST "
                      "leave a fresh handoff before this session ends:\n\n" + _newest_text())
        return

    # determine session start time (fallback: 12h ago if marker missing)
    start = _read_start(marker)
    if start is None:
        start = time.time() - 43200
    fresh = _latest_mtime() > start

    if mode == "stop":
        # Per-turn: never block. Nudge only when real work is pending a handoff.
        if not fresh and _git("status", "--short"):
            _emit_context("Stop",
                          "⚠️ Uncommitted work exists and no handoff has been written this "
                          "session. Before you stop for the user, write one: "
                          "`python -m nougen_shards.cli handoff create -a " + AGENT +
                          " -g \"<goal>\" -M <note-file>` (-M, never -m, for multi-line notes) then `handoff rebuild-db`.")
        return

    if mode == "sessionend":
        if fresh:
            _cleanup(marker)
            return
        # Auto-write a stub so the session is never traceless.
        branch = _git("branch", "--show-current") or "unknown"
        status = _git("status", "--short") or "(clean)"
        log = _git("log", "--oneline", "-3")
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        body = (f"# 🤝 Agent Handoff (AUTO): {branch} @ {ts}\n\n"
                f"**Agent**: `{AGENT}` (auto-stub — agent ended without writing one)\n"
                f"**Session ID**: `{sid}`\n\n"
                f"## Recent Changes\n- Session ended without a manual handoff. Git state below.\n\n"
                f"## Uncommitted Changes\n```\n{status}\n```\n\n"
                f"## Recent Commits\n```\n{log}\n```\n\n"
                f"> Auto-generated by handoff_guard to preserve the cross-agent trace.\n")
        outdir = HANDOFF_DIR / f"{AGENT.replace('-', ' ')} handoffs"
        try:
            outdir.mkdir(parents=True, exist_ok=True)
            (outdir / f"handoff_{ts}_{AGENT}_auto.md").write_text(body, encoding="utf-8")
            # best-effort index rebuild
            py = os.environ.get("NOUGEN_PY", str(REPO / ".venv/Scripts/python.exe"))
            subprocess.run([py, "-m", "nougen_shards.cli", "handoff", "rebuild-db"],
                           cwd=str(REPO), env={**os.environ, "PYTHONPATH": str(REPO / "src")},
                           capture_output=True, timeout=60)
        except Exception:
            pass
        _cleanup(marker)
        return


def _cleanup(marker):
    try:
        if marker.exists():
            marker.unlink()
    except Exception:
        pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass  # a hook must never wedge the session
