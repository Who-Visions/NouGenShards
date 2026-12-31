"""Run a NouGen command from whichever install is on this machine right now.

Nothing is pinned: every run looks for installs under the home folder.
Override with NOUGEN_BIN_DIR (a folder holding the commands) or NOUGEN_HOME
(an extra folder to search). `NOUGEN_WHICH=1 nougen` prints the choice only.
"""
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def roots(home):
    extra = os.environ.get("NOUGEN_HOME")
    found = [Path(extra)] if extra else []
    try:
        found += [p for p in home.iterdir()
                  if p.is_dir() and p.name.lower().lstrip(".").startswith("nougen")]
    except OSError:
        pass
    return found


def runnable(exe):
    """A venv script whose interpreter was deleted is not an install."""
    if not exe.is_file():
        return False
    if os.name == "nt":
        return True
    try:
        with exe.open("rb") as f:
            line = f.readline(512).decode("utf-8", "replace").strip()
    except OSError:
        return False
    return not line.startswith("#!/") or Path(line[2:].split()[0]).exists()


def on_default_branch(git):
    """True when the clone has its own default branch checked out, not feature work."""
    def ref(name):
        try:
            return (git / name).read_text(encoding="utf-8").strip().split("/")[-1]
        except OSError:
            return ""
    head = ref("HEAD")
    default = ref("refs/remotes/origin/HEAD")
    return head == default if default else head in ("main", "master")


def rank(exe):
    """Default branch first, then full clones, newest version, latest git activity."""
    repo = exe.parents[2]
    git = repo / ".git"
    try:
        text = (repo / "pyproject.toml").read_text(encoding="utf-8")
        ver = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
        version = tuple(int(n) for n in re.findall(r"\d+", ver.group(1))[:3]) if ver else ()
    except OSError:
        version = ()
    head = git / "logs" / "HEAD" if git.is_dir() else exe
    return (on_default_branch(git), git.is_dir(), version, head.stat().st_mtime if head.exists() else 0)


PROBE = ("import importlib.metadata as m, sys\n"
         "e = [x for x in m.entry_points(group='console_scripts') if x.name == sys.argv[1]]\n"
         "e[0].load() if e else sys.exit(3)")


def loads(exe, command, ttl=600):
    """Does this install start? A pass is remembered briefly, until its code moves."""
    key = hashlib.sha1(f"{exe}|{command}|{rank(exe)}".encode()).hexdigest()[:20]
    memo = Path(tempfile.gettempdir()) / f"nougen-ok-{key}"
    try:
        if time.time() - memo.stat().st_mtime < ttl:
            return True
    except OSError:
        pass
    python = exe.parent / ("python.exe" if os.name == "nt" else "python")
    try:
        ok = subprocess.run([str(python), "-c", PROBE, command], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=40).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False
    if ok:
        try:
            memo.write_text("")
        except OSError:
            pass
    return ok


def find(command, home=None):
    pinned = os.environ.get("NOUGEN_BIN_DIR")
    names = [command + ".exe", command] if os.name == "nt" else [command]
    if pinned:
        return next((Path(pinned) / n for n in names if (Path(pinned) / n).is_file()), None)
    hits = []
    for root in roots(home or Path.home()):
        for depth in ("", "*/", "*/*/"):
            for name in names:
                for venv in (".venv", "venv"):
                    for sub in ("Scripts", "bin"):
                        hits += [p for p in root.glob(f"{depth}{venv}/{sub}/{name}") if runnable(p)]
    ordered = sorted(set(hits), key=rank, reverse=True)
    return next((p for p in ordered if loads(p, command)), None)


def main():
    command, args = sys.argv[1], sys.argv[2:]
    exe = find(command)
    if exe is None:
        sys.exit(f"{command}: no working NouGen install found under {Path.home()}. "
                 "Set NOUGEN_BIN_DIR to the folder that holds it.")
    if os.environ.get("NOUGEN_WHICH"):
        print(exe)
        return
    if os.name == "nt":
        sys.exit(subprocess.call([str(exe), *args]))
    os.execv(str(exe), [str(exe), *args])


if __name__ == "__main__":
    main()
