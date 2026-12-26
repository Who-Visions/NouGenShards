"""Keep CPython's WMI queries out of this process on Windows.

On Windows, CPython 3.12 and later answer ``platform.uname()``, ``system()``,
``machine()``, ``win32_ver()`` and friends through ``_wmi.exec_query``. That
function runs the query on a native thread and waits 100 ms for the WMI
connection; when that is missed (a busy machine is enough) it returns
``OSError`` while the native thread keeps running.

On builds without python/cpython GH-134313 (3.12.13 is one) that thread holds
a pointer to a struct on the caller's own stack, and goes on to call
``SetEvent``, ``WriteFile`` and ``CloseHandle`` on whatever values now sit
there. If the caller was a short-lived thread, such as a pool worker, its
stack is unmapped when it exits and the native thread faults. The whole
process dies with an access violation, and the Python traceback only shows
where the other threads happened to be (issue #1376). ``platform`` hides the
timeout, so nothing in Python sees it coming.

Builds with that change copy the struct when the thread starts. That narrows
the fault but does not remove it: a thread that starts late makes the copy
after the caller has already returned, and it can still signal handles the
caller has closed (python/cpython gh-163380). The full fix, which hands the
memory and the handles over to the thread, is GH-163387: merged to CPython's
main branch on 2026-12-19, backports planned for 3.14 and 3.15 only. 3.12 and
3.13 take security fixes only, so they keep the race. Not starting the thread
avoids all of it on every version.

``platform`` already has a non-WMI path for every value (the Windows version
API and the ``PROCESSOR_*`` environment variables), used whenever the query
raises ``OSError``. This module makes the query raise at once, so that path is
always taken and no native query thread is ever started.

Set ``NOUGEN_PLATFORM_WMI=1`` to leave ``platform`` untouched.
"""
from __future__ import annotations

import logging
import os
import sys

logger = logging.getLogger(__name__)

#: Opt back in to CPython's WMI queries (any of 1/true/yes/on).
ENV_ALLOW_WMI = "NOUGEN_PLATFORM_WMI"

#: Name of the private helper every WMI-backed ``platform`` call goes through.
_QUERY_ATTR = "_wmi_query"

#: Marks our replacement so a second call is a no-op and tests can tell.
_MARKER = "__nougen_no_wmi__"

_TRUTHY = frozenset({"1", "true", "yes", "on"})


def wmi_queries_allowed() -> bool:
    """True when the operator asked to keep CPython's WMI queries."""
    return os.environ.get(ENV_ALLOW_WMI, "").strip().lower() in _TRUTHY


def _no_wmi_query(*_args, **_kwargs):
    """Stand-in for ``platform._wmi_query``: always the error platform expects."""
    raise OSError("not supported")


setattr(_no_wmi_query, _MARKER, True)


def platform_wmi_disabled() -> bool:
    """True when ``platform`` is currently routed away from WMI by this module."""
    module = sys.modules.get("platform")
    return bool(getattr(getattr(module, _QUERY_ATTR, None), _MARKER, False))


def disable_platform_wmi() -> bool:
    """Route ``platform`` away from WMI. Returns True when it changed anything.

    Safe to call more than once, on any OS and any Python version: it does
    nothing off Windows, when the operator opted out, or when this Python's
    ``platform`` has no WMI helper to replace. Never raises.
    """
    try:
        if sys.platform != "win32" or wmi_queries_allowed():
            return False
        import platform

        current = getattr(platform, _QUERY_ATTR, None)
        if current is None or getattr(current, _MARKER, False):
            return False
        setattr(platform, _QUERY_ATTR, _no_wmi_query)
        return True
    except Exception as exc:  # pragma: no cover - never block package import
        logger.debug("platform WMI guard not installed: %s", exc)
        return False
