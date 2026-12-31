"""Install the runtime-discovering `nougen` commands and native recall for this user.

    python tools/install_native_recall.py [--dry-run] [--bin DIR]

Copies nougen_launch.py and nougen_reflex.py beside three small commands (nougen,
nougen-mcp, nougen-reflex), then wires recall into the assistants found here: Claude
Code (UserPromptSubmit, PreToolUse) and Antigravity (PreInvocation). Every file that
already exists is backed up first. Other hooks are kept. Running it again changes nothing.
"""
import argparse
import json
import os
import shutil
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
COMMANDS = {"nougen": "nougen_launch.py nougen", "nougen-mcp": "nougen_launch.py nougen-mcp",
            "nougen-reflex": "nougen_reflex.py"}
GATED = "mcp__[0-9a-f]{8}-.*|mcp__.*(search|fetch).*|Grep|WebSearch|WebFetch"
SH = '''#!/bin/sh
# Finds the NouGen install when it runs (tools/install_native_recall.py).
d=$(cd "$(dirname "$0")" && pwd)
command -v cygpath >/dev/null 2>&1 && d=$(cygpath -m "$d")
p=$(command -v python3 || command -v python)
case "$p" in *WindowsApps*) p=$(command -v python);; esac
exec "$p" "$d/{script}" {args}"$@"
'''
CMD = '''@echo off\r
rem Finds the NouGen install when it runs (tools/install_native_recall.py).\r
where py >nul 2>nul\r
if errorlevel 1 goto plain\r
py -3 "%~dp0{script}" {args}%*\r
exit /b %errorlevel%\r
:plain\r
python "%~dp0{script}" {args}%*\r
exit /b %errorlevel%\r
'''


def bin_dir(home):
    """Where a `nougen` command already lives on PATH under home, else ~/.local/bin."""
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        path = Path(entry) if entry else None
        if (path and (path / "nougen").is_file() and home in path.parents
                and not (path.parent / "pyvenv.cfg").exists()):
            return path
    return home / ".local" / "bin"


def claude_settings(settings):
    hooks = settings.setdefault("hooks", {})
    for event, group in (
            ("UserPromptSubmit", {"hooks": [{"type": "command", "command": "nougen-reflex prompt",
                                             "timeout": 20}]}),
            ("PreToolUse", {"matcher": GATED, "hooks": [
                {"type": "command", "command": "nougen-reflex gate", "timeout": 15}]})):
        kept = []
        for old in hooks.get(event, []):
            rest = [h for h in old.get("hooks", []) if "nougen-reflex" not in h.get("command", "")]
            if rest:
                kept.append({**old, "hooks": rest})
        hooks[event] = [group, *kept]
    return settings


def antigravity_hooks(hooks):
    hooks["nougen-reflex"] = {"enabled": True, "PreInvocation": [
        {"type": "command", "command": "nougen-reflex prompt", "timeout": 20}]}
    return hooks


def put(path, data, dry, log):
    old = path.read_bytes() if path.exists() else None
    if old == data:
        return
    log.append(f"{'would write' if dry else 'wrote'} {path}")
    if dry:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if old is not None:
        shutil.copy2(path, path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}"))
    path.write_bytes(data)


def put_json(path, change, dry, log):
    old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    new = change(json.loads(json.dumps(old)))
    if new != old:
        put(path, (json.dumps(new, indent=2, ensure_ascii=False) + "\n").encode("utf-8"), dry, log)


def install(home, target, dry=False):
    log = []
    for script in ("nougen_launch.py", "nougen_reflex.py"):
        put(target / script, (HERE / script).read_bytes(), dry, log)
    for name, call in COMMANDS.items():
        script, _, args = call.partition(" ")
        fill = {"{script}": script, "{args}": args + " " if args else ""}
        sh, cmd = SH, CMD
        for key, value in fill.items():
            sh, cmd = sh.replace(key, value), cmd.replace(key, value)
        put(target / name, sh.encode(), dry, log)
        if not dry:
            (target / name).chmod(0o755)
        if os.name == "nt":
            put(target / f"{name}.cmd", cmd.encode(), dry, log)
    claude = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude")
    if claude.is_dir():
        put_json(claude / "settings.json", claude_settings, dry, log)
    if (home / ".gemini" / "config").is_dir():
        put_json(home / ".gemini" / "config" / "hooks.json", antigravity_hooks, dry, log)
    return log


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--bin", type=Path, help="command folder (default: found on PATH)")
    args = ap.parse_args()
    target = args.bin or bin_dir(Path.home())
    print("\n".join(install(Path.home(), target, args.dry_run)) or "already up to date")
    if str(target) not in os.environ.get("PATH", "").split(os.pathsep):
        print(f"note: {target} is not on PATH, so the assistants cannot find nougen-reflex yet")


if __name__ == "__main__":
    main()
