#!/usr/bin/env python3
"""Pre-push self-gate: catch, before you push, what costs reviewers extra rounds.

Every new head on a PR makes earlier approvals stale, so each avoidable miss
found AFTER the first approval costs another full review round. The misses that
repeat are mechanical, so this script checks them locally:

  1. TEST SCOPE   Run the test files you touched AND the file that runs right
                  after each one. A test that leaves threads, env or patched
                  state behind passes alone and breaks its neighbour in CI.
  2. URL LITERAL  No `"https://..." in <thing>` in tests: CodeQL reads it as
                  incomplete URL sanitization and fails a required check.
                  Found by parsing the file, so a URL inside a string is fine.
  3. CALLERS      For every function or class you changed in an existing file and
                  every NOUGEN_* name you touched, list the other files that
                  reference it (new files are skipped), so a
                  "nothing leaves the box" style switch is applied everywhere,
                  not only where the symptom showed. Informational.
  4. PR STATE     If the branch already has a PR, its unresolved review threads and
                  failing checks (the merge gate reads both) are reported. Before
                  a push they belong to the head you are replacing, so they are
                  INFO; once the PR head equals your HEAD (pushed, about to ask
                  for approval or merge) they FAIL.

The test scope assumes pytest's default order (files sorted by name); a repo that
randomises or parallelises collection gets an approximation, not a guarantee.
The gate cannot catch a failure that only appears under CI's timing.

Usage (from the repo root, on the branch you are about to push):
    python tools/pre_push_gate.py [--base origin/main] [--no-pytest] [--no-gh] [--json]

Exit 0 = nothing to fix, 1 = at least one FAIL, 2 = could not run (git could not
be read, for example an unknown --base, or tracked files have uncommitted changes;
the gate checks what you would push). Stdlib only.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

DEFAULT_BASE = "origin/main"
BASE_ENV = "NOUGEN_GATE_BASE"
TEST_TIMEOUT_ENV = "NOUGEN_GATE_TEST_TIMEOUT_S"
_DEFAULT_TEST_TIMEOUT_S = 900
_MAX_NAMES = 12
_MAX_FILES_PER_NAME = 5
_TOO_GENERIC = 30   # referenced from more files than this: listing them helps nobody

_URL_START = re.compile(r"https?://")
_ENV_NAME = re.compile(r"\bNOUGEN_[A-Z0-9_]+\b")


class GateError(RuntimeError):
    """A git or gh call the gate depends on failed."""


def run(cmd: Sequence[str], cwd: Path, timeout: Optional[float] = None) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), cwd=str(cwd), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout, check=False)


def git(cwd: Path, *args: str) -> str:
    proc = run(["git", *args], cwd)
    if proc.returncode != 0:
        raise GateError(f"git {' '.join(args)} failed: {proc.stderr.strip()[:200]}")
    return proc.stdout


def new_files_in(cwd: Path, base: str) -> List[str]:
    out = git(cwd, "diff", "--name-only", "--diff-filter=A", f"{base}...HEAD")
    return [line.strip() for line in out.splitlines() if line.strip()]


def changed_files(cwd: Path, base: str) -> List[str]:
    out = git(cwd, "diff", "--name-only", f"{base}...HEAD")
    return [line.strip() for line in out.splitlines() if line.strip()]


def parse_added(diff_text: str) -> List[Tuple[str, int, str]]:
    """(path, line number, text) for every added line of a `git diff -U0`."""
    out: List[Tuple[str, int, str]] = []
    path: Optional[str] = None
    lineno = 0
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else None
        elif line.startswith("@@"):
            m = re.search(r"\+(\d+)", line)
            lineno = int(m.group(1)) if m else 0
        elif line.startswith("+") and path:
            out.append((path, lineno, line[1:]))
            lineno += 1
    return out


def added_lines(cwd: Path, base: str) -> List[Tuple[str, int, str]]:
    return parse_added(git(cwd, "diff", "-U0", "--no-color", f"{base}...HEAD"))


def _url_compare_lines(source: str) -> List[int]:
    """Lines of real `"https://..." in x` / `not in` comparisons (the shape CodeQL flags).

    Parsed, not pattern-matched, so a URL inside a string or comment is not a hit.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    hits = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Compare) and isinstance(node.left, ast.Constant)
                and isinstance(node.left.value, str) and _URL_START.match(node.left.value)
                and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops)):
            hits.append(node.lineno)
    return hits


def find_url_literal_in(cwd: Path, added: Sequence[Tuple[str, int, str]]) -> List[Tuple[str, int, str]]:
    """Added lines in tests/*.py that are a URL-literal `in` comparison."""
    by_file: Dict[str, Dict[int, str]] = {}
    for path, n, text in added:
        if path.startswith("tests/") and path.endswith(".py"):
            by_file.setdefault(path, {})[n] = text
    hits: List[Tuple[str, int, str]] = []
    for path, lines in sorted(by_file.items()):
        target = cwd / path
        if not target.is_file():
            continue
        for ln in _url_compare_lines(target.read_text(encoding="utf-8", errors="replace")):
            if ln in lines:
                hits.append((path, ln, lines[ln].strip()))
    return hits


def test_scope(touched: Sequence[str], all_tests: Sequence[str]) -> List[str]:
    """Touched test files plus the one that runs right after each (sorted order)."""
    ordered = sorted(all_tests)
    wanted = set()
    for name in touched:
        if name in ordered:
            wanted.add(name)
            i = ordered.index(name)
            if i + 1 < len(ordered):
                wanted.add(ordered[i + 1])
    return [t for t in ordered if t in wanted]


def enclosing_symbols(source: str, lines: Sequence[int]) -> List[str]:
    """Innermost function or class around each line number, by name.

    A body-only edit leaves the `def` line untouched, so the declaration is not
    in the diff; mapping the changed line to its enclosing definition is what
    finds the callers of a function whose behaviour changed.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    spans = [(n.lineno, getattr(n, "end_lineno", n.lineno), n.name) for n in ast.walk(tree)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    names: List[str] = []
    for ln in lines:
        inside = [s for s in spans if s[0] <= ln <= s[1]]
        if not inside:
            continue
        name = min(inside, key=lambda s: s[1] - s[0])[2]
        if not name.startswith("__") and name not in names:
            names.append(name)
    return names


def changed_symbols(cwd: Path, added: Sequence[Tuple[str, int, str]],
                    new_files: Sequence[str] = ()) -> Dict[str, List[str]]:
    """{symbol or NOUGEN_ name: [defining files]} touched by the added source lines.

    Symbols in files this branch ADDS are skipped: nothing else can call a
    function that did not exist, and a same-named hit elsewhere is a collision.
    """
    found: Dict[str, List[str]] = {}
    fresh = set(new_files)
    by_file: Dict[str, List[Tuple[int, str]]] = {}
    for path, n, text in added:
        if path.endswith(".py") and not path.startswith("tests/") and path not in fresh:
            by_file.setdefault(path, []).append((n, text))
    for path, lines in by_file.items():
        names = []
        target = cwd / path
        if target.is_file():
            names += enclosing_symbols(target.read_text(encoding="utf-8", errors="replace"),
                                       [n for n, _t in lines])
        for _n, text in lines:
            names += _ENV_NAME.findall(text)
        for name in names:
            files = found.setdefault(name, [])
            if path not in files:
                files.append(path)
    return found


def other_references(cwd: Path, name: str, defining: Sequence[str]) -> List[str]:
    proc = run(["git", "grep", "-l", "-w", "-e", name, "--", "*.py"], cwd)
    if proc.returncode not in (0, 1):
        return []
    skip = set(defining)
    return [f for f in proc.stdout.splitlines() if f and f not in skip and not f.startswith("tests/")]


def unresolved_threads(graphql: Dict[str, Any]) -> Optional[List[str]]:
    """'path:line first words' per unresolved review thread; None if the reply is unreadable."""
    try:
        nodes = graphql["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
    except (KeyError, TypeError):
        return None
    out = []
    for node in nodes:
        if node.get("isResolved"):
            continue
        comments = (node.get("comments") or {}).get("nodes") or [{}]
        first = " ".join(str(comments[0].get("body", "")).split())[:80]
        out.append(f"{node.get('path')}:{node.get('line')} {first}")
    return out


_THREADS_QUERY = (
    "query($o:String!,$n:String!,$p:Int!){repository(owner:$o,name:$n){pullRequest(number:$p)"
    "{reviewThreads(first:100){nodes{isResolved path line comments(first:1){nodes{body}}}}}}}"
)


def pr_state(cwd: Path) -> Optional[Dict[str, Any]]:
    """Open PR for this branch: number, unresolved thread summaries, failing checks."""
    if not shutil.which("gh"):
        return None
    view = run(["gh", "pr", "view", "--json", "number,headRefOid"], cwd, timeout=60)
    if view.returncode != 0:
        return None
    info = json.loads(view.stdout)
    number = info["number"]
    repo = run(["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"], cwd, timeout=60)
    owner, _, name = repo.stdout.strip().partition("/")
    # None means "could not read it", which is NOT the same as "nothing found".
    threads: Optional[List[str]] = None
    if owner and name:
        gql = run(["gh", "api", "graphql", "-f", f"query={_THREADS_QUERY}", "-F", f"o={owner}",
                   "-F", f"n={name}", "-F", f"p={number}"], cwd, timeout=60)
        if gql.returncode == 0:
            try:
                threads = unresolved_threads(json.loads(gql.stdout))
            except ValueError:
                threads = None
    checks = run(["gh", "pr", "checks", str(number), "--json", "name,bucket"], cwd, timeout=60)
    failing: Optional[List[str]] = None
    pending = 0
    try:
        parsed = json.loads(checks.stdout) if checks.stdout.strip() else None
    except ValueError:
        parsed = None
    if isinstance(parsed, list):
        failing = []
        for c in parsed:
            if c.get("bucket") == "fail":
                failing.append(str(c.get("name")))
            elif c.get("bucket") == "pending":
                pending += 1
    return {"number": number, "head": info.get("headRefOid"), "threads": threads,
            "failing": failing, "pending": pending}


class Report:
    def __init__(self) -> None:
        self.items: List[Dict[str, str]] = []

    def add(self, level: str, check: str, detail: str) -> None:
        self.items.append({"level": level, "check": check, "detail": detail})

    @property
    def failed(self) -> bool:
        return any(i["level"] == "FAIL" for i in self.items)


def _test_timeout() -> int:
    try:
        return max(30, int(os.environ.get(TEST_TIMEOUT_ENV, "")))
    except ValueError:
        return _DEFAULT_TEST_TIMEOUT_S


def check_tests(cwd: Path, files: Sequence[str], report: Report, use_pytest: bool) -> None:
    touched = [f for f in files if re.fullmatch(r"tests/(?:.+/)?test_[^/]+\.py", f) and (cwd / f).exists()]
    if not touched:
        src = [f for f in files if f.endswith(".py") and not f.startswith("tests/")]
        report.add("INFO", "test-scope", "no test file changed" + (
            f" although {len(src)} source file(s) did; consider adding one" if src else ""))
        return
    all_tests = sorted(p.relative_to(cwd).as_posix() for p in (cwd / "tests").rglob("test_*.py"))
    scope = test_scope(touched, all_tests)
    if not use_pytest:
        report.add("INFO", "test-scope", f"would run {len(scope)} file(s): {', '.join(scope)} (--no-pytest)")
        return
    env = dict(os.environ)
    if (cwd / "src").is_dir():
        env["PYTHONPATH"] = str(cwd / "src") + os.pathsep + env.get("PYTHONPATH", "")
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *scope]
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=_test_timeout(), check=False)
    except subprocess.TimeoutExpired:
        report.add("FAIL", "test-scope", f"timed out after {_test_timeout()} s running {', '.join(scope)}")
        return
    tail = (proc.stdout.strip().splitlines() or ["(no output)"])[-1]
    if proc.returncode == 0:
        report.add("PASS", "test-scope", f"{', '.join(scope)}: {tail}")
    else:
        failed = [ln for ln in proc.stdout.splitlines() if ln.startswith("FAILED ")][:5]
        report.add("FAIL", "test-scope", f"{tail} | " + " | ".join(failed or ["see pytest output"]))


def check_urls(cwd: Path, added: Sequence[Tuple[str, int, str]], report: Report) -> None:
    hits = find_url_literal_in(cwd, added)
    if not hits:
        report.add("PASS", "url-literal", "no URL literal on the left of `in` in changed tests")
        return
    for path, n, text in hits:
        report.add("FAIL", "url-literal",
                   f"{path}:{n}: {text[:90]} (CodeQL: incomplete URL substring sanitization; "
                   "compare the whole value instead, e.g. == a constant)")


def check_callers(cwd: Path, added: Sequence[Tuple[str, int, str]], new_files: Sequence[str],
                  report: Report) -> None:
    symbols = changed_symbols(cwd, added, new_files)
    if not symbols:
        report.add("INFO", "callers", "no changed function, class or NOUGEN_ name in source files")
        return
    shown = 0
    for name, defining in sorted(symbols.items()):
        refs = other_references(cwd, name, defining)
        if not refs:
            continue
        shown += 1
        if shown > _MAX_NAMES:
            report.add("INFO", "callers", "... more names omitted")
            break
        if len(refs) > _TOO_GENERIC:
            report.add("INFO", "callers", f"{name}: referenced from {len(refs)} files, too generic to list")
            continue
        extra = "" if len(refs) <= _MAX_FILES_PER_NAME else f" (+{len(refs) - _MAX_FILES_PER_NAME} more)"
        report.add("INFO", "callers", f"{name}: also used in {', '.join(refs[:_MAX_FILES_PER_NAME])}{extra}; "
                                      "is the change applied there too?")
    if not shown:
        report.add("INFO", "callers", "changed names are not referenced from other source files")


def check_pr(cwd: Path, report: Report, local_head: Optional[str] = None) -> None:
    """PR threads and checks. They FAIL only when the PR head IS this commit.

    Before a push, a red check or an open thread belongs to the head you are
    about to replace; failing on it would block the very push that fixes it, so
    it is reported as INFO. Once the PR head equals your HEAD (you pushed and are
    about to ask for approval or a merge) the same findings FAIL.
    """
    try:
        state = pr_state(cwd)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        report.add("INFO", "pr", f"could not read the PR ({type(exc).__name__}); skipped")
        return
    if state is None:
        report.add("INFO", "pr", "no PR for this branch yet (or gh unavailable); re-run after the first push")
        return
    current = bool(local_head) and state.get("head") == local_head
    level = "FAIL" if current else "INFO"
    note = "" if current else (f" [PR head {str(state.get('head'))[:7]} is not this commit "
                               f"{str(local_head)[:7]}; this push supersedes it]")
    if state["threads"] is None:
        report.add(level, "pr-threads", f"PR #{state['number']}: could not read the review threads; "
                                        f"the PR is NOT confirmed clear{note}")
    elif state["threads"]:
        for t in state["threads"]:
            report.add(level, "pr-threads", f"PR #{state['number']} unresolved review thread: {t}{note}")
    else:
        report.add("PASS", "pr-threads", f"PR #{state['number']}: no unresolved review threads")
    if state["failing"] is None:
        report.add(level, "pr-checks", f"PR #{state['number']}: could not read the check results; "
                                       f"the PR is NOT confirmed clear{note}")
    for name in state["failing"] or []:
        report.add(level, "pr-checks", f"PR #{state['number']} check failing: {name}{note}")
    if state["failing"] == []:
        pend = f", {state['pending']} pending" if state["pending"] else ""
        report.add("PASS", "pr-checks", f"PR #{state['number']}: no failing checks{pend}")


def main(argv: Optional[Sequence[str]] = None, cwd: Optional[Path] = None) -> int:
    ap = argparse.ArgumentParser(description="Pre-push self-gate for a PR branch.")
    ap.add_argument("--base", default=os.environ.get(BASE_ENV, DEFAULT_BASE),
                    help=f"base ref to diff against (default ${BASE_ENV} or {DEFAULT_BASE})")
    ap.add_argument("--no-pytest", action="store_true", help="list the test scope but do not run it")
    ap.add_argument("--no-gh", action="store_true", help="skip the PR thread and check lookup")
    ap.add_argument("--json", action="store_true", help="print the report as JSON")
    ap.add_argument("--allow-dirty", action="store_true",
                    help="run even though tracked files have uncommitted changes (results then "
                         "describe your disk, not what you push)")
    args = ap.parse_args(argv)
    root = Path(cwd) if cwd else Path.cwd()
    report = Report()
    try:
        files = changed_files(root, args.base)
        added = added_lines(root, args.base)
        new_files = new_files_in(root, args.base)
        local_head = git(root, "rev-parse", "HEAD").strip()
        dirty = git(root, "status", "--porcelain", "--untracked-files=no").strip()
    except GateError as exc:
        print(f"pre_push_gate: {exc}", file=sys.stderr)
        return 2
    if dirty and not args.allow_dirty:
        # The diff describes commits but the checks read files on disk, so a dirty
        # tree could hide a committed violation behind an uncommitted fix.
        print("pre_push_gate: tracked files have uncommitted changes:\n  "
              + "\n  ".join(dirty.splitlines()[:8])
              + "\nThe gate checks what you would push. Commit or stash them, or pass --allow-dirty.",
              file=sys.stderr)
        return 2
    if not files:
        print(f"pre_push_gate: no changes against {args.base}; nothing to check")
        return 0
    check_urls(root, added, report)
    check_callers(root, added, new_files, report)
    check_tests(root, files, report, use_pytest=not args.no_pytest)
    if not args.no_gh:
        check_pr(root, report, local_head)
    if args.json:
        print(json.dumps({"base": args.base, "failed": report.failed, "items": report.items}, indent=2))
    else:
        for item in report.items:
            print(f"[{item['level']}] {item['check']}: {item['detail']}")
        print("RESULT: " + ("FAIL, fix before pushing" if report.failed else "ok to push"))
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(main())
