"""Which Windows scheduled task owns this box's NGS node.

A box that serves its node from somewhere other than the installer's tree
registers "NouGen NGS Node (<node name>)" for it. Every launcher that would
otherwise start the installer's tree (recall auto-repair, the grid watcher)
asks here first. Stdlib only: the watcher loads this file by path.
"""
from __future__ import annotations

import os
import socket
import subprocess
from typing import Optional

#: The task tools/install_ngs_node_task.ps1 installs.
DEFAULT_TASK = "NouGen NGS Node"
BOOT_SCRIPT = b"ngs_node_boot"


def node_name() -> str:
    """Same order as node_state.observer_name, shortened for a task name."""
    name = os.environ.get("NOUGEN_NODE_NAME") or os.environ.get("NOUGEN_MACHINE") or socket.gethostname()
    return name.split(".")[0].lower()


def _query(task: str) -> Optional[bytes]:
    """The task's XML, None when there is no such task. Raises when schtasks cannot answer."""
    done = subprocess.run(["schtasks", "/Query", "/TN", task, "/XML"], stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=5, check=False, creationflags=0x08000000)  # NO_WINDOW
    if done.returncode:
        return None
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
