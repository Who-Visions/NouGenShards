"""The platform WMI guard (issue #1376).

On Windows, CPython 3.12+ answers platform.uname() through a WMI query thread
that can kill the process when the machine is busy. These tests pin that a
NouGen process never starts that query, and that the values platform reports
are still there without it.

Each probe runs in a fresh interpreter: platform caches its answers, and an
audit hook cannot be removed once installed.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from nougen_shards import platform_guard

SRC = str(Path(__file__).resolve().parents[1] / "src")

# Counts CPython's "_wmi.exec_query" audit event, which fires before the native
# query thread is created. The hook goes in first so nothing can slip past it.
_PROBE = r"""
import json, sys
events = []
sys.addaudithook(lambda name, args: events.append(name) if name == "_wmi.exec_query" else None)
{body}
import platform
u = platform.uname()
print(json.dumps({{
    "wmi_events": len(events),
    "system": u.system, "machine": u.machine, "release": u.release, "version": u.version,
    "has_helper": hasattr(platform, "_wmi_query"),
    "marked": bool(getattr(getattr(platform, "_wmi_query", None), "__nougen_no_wmi__", False)),
}}))
"""


def _probe(body: str, **env_overrides: str) -> dict:
    env = dict(os.environ)
    env.pop(platform_guard.ENV_ALLOW_WMI, None)
    env["PYTHONPATH"] = SRC + os.pathsep + env.get("PYTHONPATH", "")
    env.update(env_overrides)
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE.format(body=body)],
        capture_output=True, text=True, env=env, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_package_import_keeps_platform_off_wmi():
    got = _probe("import nougen_shards")
    assert got["wmi_events"] == 0
    assert got["system"] and got["machine"] and got["release"] and got["version"]
    if sys.platform == "win32" and got["has_helper"]:
        assert got["marked"] is True


def test_darwin_gate_import_makes_no_wmi_query_even_with_the_guard_off():
    """The import-time platform.system() call was the trigger; it must stay gone.

    The guard is switched off here so this fails if that call ever comes back.
    The probe's own uname() comes after the count is taken."""
    body = (
        "import nougen_shards.darwin_gate\n"
        "at_import = len(events)\n"
        "print(json.dumps({'at_import': at_import}))"
    )
    env = dict(os.environ)
    env[platform_guard.ENV_ALLOW_WMI] = "1"
    env["PYTHONPATH"] = SRC + os.pathsep + env.get("PYTHONPATH", "")
    code = (
        "import json, sys\n"
        "events = []\n"
        "sys.addaudithook(lambda name, args: events.append(name) if name == '_wmi.exec_query' else None)\n"
        + body
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120)
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {"at_import": 0}


def test_darwin_gate_import_never_asks_platform_for_uname():
    """Same regression, caught on every OS.

    The WMI audit event only exists on Windows, so the test above cannot fail
    on the Linux and macOS jobs. platform.system() goes through
    platform.uname() everywhere, so counting those calls during the import
    does."""
    code = (
        "import json, platform, sys\n"
        "calls = []\n"
        "real = platform.uname\n"
        "def counted():\n"
        "    calls.append(1)\n"
        "    return real()\n"
        "platform.uname = counted\n"
        "import nougen_shards\n"
        "before = 0 if 'nougen_shards.darwin_gate' in sys.modules else len(calls)\n"
        "import nougen_shards.darwin_gate\n"
        "print(json.dumps({'during_import': len(calls) - before}))\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = SRC + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120)
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {"during_import": 0}


@pytest.mark.skipif(sys.platform != "win32", reason="CPython only queries WMI on Windows")
def test_opt_in_env_leaves_platform_alone():
    got = _probe("import nougen_shards", **{platform_guard.ENV_ALLOW_WMI: "1"})
    assert got["marked"] is False


@pytest.mark.skipif(sys.platform != "win32", reason="CPython only queries WMI on Windows")
def test_values_come_from_the_non_wmi_sources():
    """With WMI off, platform must still report the real version and machine."""
    guarded = _probe("import nougen_shards")
    assert guarded["system"] == "Windows"
    assert guarded["machine"] == (
        os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE")
    )
    # platform's own non-WMI path asks `ver`, then the version API; either way
    # the answer is a dotted major.minor.build, never empty.
    assert re.fullmatch(r"\d+\.\d+\.\d+", guarded["version"]), guarded["version"]
    assert guarded["release"]


def test_disable_is_a_no_op_off_windows(monkeypatch):
    import platform

    monkeypatch.setattr(platform_guard.sys, "platform", "linux")
    before = getattr(platform, "_wmi_query", None)
    assert platform_guard.disable_platform_wmi() is False
    assert getattr(platform, "_wmi_query", None) is before


def test_disable_replaces_the_helper_once_and_only_once(monkeypatch):
    import platform

    def original(*_a, **_k):  # stands in for the stdlib helper on any OS
        return iter(())

    monkeypatch.setattr(platform_guard.sys, "platform", "win32")
    monkeypatch.delenv(platform_guard.ENV_ALLOW_WMI, raising=False)
    monkeypatch.setattr(platform, "_wmi_query", original, raising=False)

    assert platform_guard.disable_platform_wmi() is True
    assert platform_guard.platform_wmi_disabled() is True
    with pytest.raises(OSError, match="not supported"):
        platform._wmi_query("OS", "Version")
    assert platform_guard.disable_platform_wmi() is False  # already done


def test_disable_respects_the_opt_in(monkeypatch):
    import platform

    def original(*_a, **_k):
        return iter(())

    monkeypatch.setattr(platform_guard.sys, "platform", "win32")
    monkeypatch.setattr(platform, "_wmi_query", original, raising=False)
    for value in ("1", "true", "YES", " on "):
        monkeypatch.setenv(platform_guard.ENV_ALLOW_WMI, value)
        assert platform_guard.wmi_queries_allowed() is True
        assert platform_guard.disable_platform_wmi() is False
        assert platform._wmi_query is original
    for value in ("", "0", "no", "off"):
        monkeypatch.setenv(platform_guard.ENV_ALLOW_WMI, value)
        assert platform_guard.wmi_queries_allowed() is False


def test_disable_does_nothing_when_this_python_has_no_wmi_helper(monkeypatch):
    import platform

    monkeypatch.setattr(platform_guard.sys, "platform", "win32")
    monkeypatch.delenv(platform_guard.ENV_ALLOW_WMI, raising=False)
    monkeypatch.delattr(platform, "_wmi_query", raising=False)
    assert platform_guard.disable_platform_wmi() is False
    assert not hasattr(platform, "_wmi_query")
