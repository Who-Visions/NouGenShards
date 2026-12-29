"""Which Windows scheduled task owns this box's NGS node.

A box that serves its node from somewhere other than the installer's tree
registers "NouGen NGS Node (<node name>)" for it. Every launcher that would
otherwise start the installer's tree (recall auto-repair, the grid watcher)
asks here first. Stdlib only: the watcher loads this file by path, and recall
repair runs it as a detached script to find and start the task.
"""
from __future__ import annotations

import os
import socket
import subprocess
from typing import Optional

#: The task tools/install_ngs_node_task.ps1 installs.
DEFAULT_TASK = "NouGen NGS Node"
BOOT_SCRIPT = b"ngs_node_boot"
#: HRESULTs that mean "no such task" (file / path not found). Anything else is "cannot tell".
MISSING = (0x80070002, 0x80070003)


def node_name() -> str:
    """Same order as node_state.observer_name, shortened for a task name."""
    name = os.environ.get("NOUGEN_NODE_NAME") or os.environ.get("NOUGEN_MACHINE") or socket.gethostname()
    return name.split(".")[0].lower()


def _query(task: str) -> Optional[bytes]:
    """The task's XML, None only when Windows says there is no such task.

    Raises OSError when it cannot tell (access denied, service down).
    """
    done = subprocess.run(["schtasks", "/Query", "/TN", task, "/XML", "/HRESULT"], stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=5, check=False, creationflags=0x08000000)  # NO_WINDOW
    code = done.returncode & 0xFFFFFFFF
    if code in MISSING:
        return None
    if code:
        raise OSError(f"schtasks /Query failed: 0x{code:08X}")
    return (done.stdout or b"").replace(b"\0", b"").lower()


def repair_task() -> str:
    """The task to run to restart this box's node.

    When the query cannot answer, the box's own name is used: /Run on a missing
    task only fails, while running the wrong task succeeds.
    """
    configured = os.environ.get("NOUGEN_NODE_TASK", "").strip()
    if configured:
        return configured
    own = f"{DEFAULT_TASK} ({node_name()})"
    try:
        found = _query(own) is not None
    except (OSError, subprocess.SubprocessError):
        found = True
    return own if found else DEFAULT_TASK


def delegated_task() -> Optional[str]:
    """The task the grid watcher must run instead of starting its own tree, or None.

    None also when the box's task runs the boot script itself: that task ends in
    the watcher, so handing the start back to it would never start a node.
    """
    task = repair_task()
    if task == DEFAULT_TASK:
        return None
    try:
        xml = _query(task)
    except (OSError, subprocess.SubprocessError):
        return task
    return None if xml is None or BOOT_SCRIPT in xml else task


def main() -> int:
    """Find this box's node task and run it. Output goes to the repair log."""
    task = repair_task()
    try:
        code = subprocess.run(["schtasks", "/Run", "/TN", task], stdin=subprocess.DEVNULL,
                              timeout=30, check=False, creationflags=0x08000000).returncode  # NO_WINDOW
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[node_task] could not run '{task}': {type(exc).__name__}", flush=True)
        return 1
    print(f"[node_task] ran '{task}' (rc {code})", flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
