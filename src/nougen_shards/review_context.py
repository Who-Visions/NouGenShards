"""Evidence pack for a code review: gather the code around a diff before the model reads it.

A reviewer handed only a diff has to guess, or explore, to learn what a changed function
looks like whole and who calls it. This collects both up front, inside a character budget:

1. for each changed Python file, the full function or class around every changed line;
   other files get a window of lines around the change; code that is all new is left to
   the diff, which already shows it;
2. for each changed Python function, the places that call it, in files the diff leaves alone.

Idea: FlashCodeReview (arXiv 2612.45092) gathers evidence first and explores second.

Everything is read from one commit with ``git show`` and ``git grep``, so the working tree
is never checked out or changed, and nothing from the reviewed branch is executed.
"""
from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from .brain_scan.redaction import redact_content

_FALLBACKS = {"NOUGEN_REVIEW_CONTEXT_CHARS": 60_000, "NOUGEN_REVIEW_WINDOW_LINES": 20,
              "NOUGEN_REVIEW_CALLERS": 6, "NOUGEN_REVIEW_BLOCK_LINES": 160}
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_SECRET_FILE = re.compile(r"(^|/)(\.env(\..*)?|.*\.(pem|key|p12|pfx)|.*secrets?\.(json|db|csv))$", re.I)


def setting(name: str) -> int:
    try:
        return max(0, int(os.environ.get(name, "")))
    except ValueError:
        return _FALLBACKS[name]


@dataclass
class Evidence:
    """Text for the prompt, plus what did not fit: a silent cut reads as "nothing there"."""
    text: str = ""
    blocks: int = 0
    callers: int = 0
    dropped: List[str] = field(default_factory=list)


def _git(repo: str, *args: str) -> Optional[str]:
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", check=False)
    return r.stdout if r.returncode == 0 else None


def changed_lines(diff: str) -> Dict[str, Set[int]]:
    """{path: line numbers in the new version that were added, or that sit where lines were removed}."""
    out: Dict[str, Set[int]] = {}
    path, line, left = None, 0, 0
    for raw in diff.splitlines():
        if left > 0 and path is not None:
            if raw.startswith("+"):
                out[path].add(line)
                line, left = line + 1, left - 1
                continue
            if raw.startswith("-"):
                out[path].add(max(1, line))
                continue
            if not raw.startswith("\\"):
                line, left = line + 1, left - 1
            continue
        if raw.startswith("-") and not raw.startswith("---") and path is not None:
            out[path].add(max(1, line))  # removals at the very end of a hunk
        elif raw.startswith("diff --git "):
            path = None
        elif raw.startswith("+++ "):
            name = raw[4:].split("\t")[0].strip().strip('"')
            path = None if name == "/dev/null" else name[2:] if name.startswith("b/") else name
            if path is not None:
                out.setdefault(path, set())
        else:
            m = _HUNK.match(raw)
            if m:
                line, left = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
    return {p: lines for p, lines in out.items() if lines}


def _merge(ranges: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    merged: List[Tuple[int, int]] = []
    for a, b in sorted(ranges):
        if merged and a <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
        else:
            merged.append((a, b))
    return merged


def enclosing(source: str, lines: Set[int], window: int, max_block: int) -> Tuple[List[Tuple[int, int]], Set[str]]:
    """(line ranges to show, names of changed functions). Falls back to windows when it cannot parse."""
    total = len(source.splitlines())
    try:
        nodes = [n for n in ast.walk(ast.parse(source))
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    except (SyntaxError, ValueError, RecursionError):
        nodes = []
    ranges, names = [], set()
    for ln in lines:
        around = [(min([n.lineno] + [d.lineno for d in n.decorator_list]), n.end_lineno or n.lineno, n) for n in nodes]
        around = [x for x in around if x[0] <= ln <= x[1]]
        inner = min(around, key=lambda x: x[1] - x[0], default=None)
        # A function that is all new has no earlier callers: a match would only share its name.
        if inner is not None and not isinstance(inner[2], ast.ClassDef) and not lines.issuperset(
                range(inner[0], inner[1] + 1)):
            names.add(inner[2].name)
        if inner is not None and inner[1] - inner[0] < max_block:
            ranges.append((inner[0], inner[1]))
        else:
            ranges.append((max(1, ln - window), min(total, ln + window)))
    return _merge(ranges), names


def _numbered(source: str, a: int, b: int) -> str:
    return "\n".join(f"{i:5} {text}" for i, text in enumerate(source.splitlines()[a - 1:b], a))


def secret_paths(repo: str, sha: str) -> Optional[List[str]]:
    """Files in the commit whose names say they may hold secrets. None when the tree cannot be listed."""
    out = _git(repo, "ls-tree", "-r", "--name-only", "-z", "--full-tree", sha)
    return None if out is None else [p for p in out.split("\0") if p and _SECRET_FILE.search(p)]


def callers(repo: str, sha: str, name: str, skip: Set[str], limit: int, secret: Optional[List[str]] = None) -> List[str]:
    """``path:line: text`` for calls to ``name`` outside the changed files. Never searches a secret file."""
    secret = secret_paths(repo, sha) if secret is None else secret
    if name.startswith("__") or limit <= 0 or secret is None:
        return []
    out = _git(repo, "grep", "-nIE", "--full-name", rf"(^|[^A-Za-z0-9_]){re.escape(name)}\(", sha, "--", ":(top)*.py",
               *[f":(top,exclude,literal){p}" for p in secret if p.endswith(".py")])
    hits = []
    for raw in (out or "").splitlines():
        path, _, rest = raw[len(sha) + 1:].partition(":")
        if path in skip or re.search(rf"\bdef {re.escape(name)}\(", rest):
            continue
        hits.append(f"{path}:{rest.strip()[:200]}")
    hits.sort(key=lambda h: h.startswith("tests/"))  # real callers before tests
    return hits[:limit]


def build(repo: str, sha: str, diff: str, budget: Optional[int] = None) -> Evidence:
    budget = setting("NOUGEN_REVIEW_CONTEXT_CHARS") if budget is None else budget
    ev, used, parts = Evidence(), 0, []
    changed = changed_lines(diff)
    names: Set[str] = set()

    def add(label: str, body: str) -> bool:
        nonlocal used
        chunk = f"--- {label}\n{body}\n"
        if used + len(chunk) > budget:
            ev.dropped.append(label)
            return False
        parts.append(chunk)
        used += len(chunk)
        return True
    for path, lines in changed.items():
        if _SECRET_FILE.search(path):
            ev.dropped.append(f"{path} (may hold secrets, not read)")
            continue
        source = _git(repo, "show", f"{sha}:{path}")
        if source is None or "\0" in source[:4096]:
            ev.dropped.append(f"{path} (not readable as text at {sha[:8]})")
            continue
        if path.endswith(".py"):
            ranges, found = enclosing(source, lines, setting("NOUGEN_REVIEW_WINDOW_LINES"),
                                      setting("NOUGEN_REVIEW_BLOCK_LINES"))
            names |= found
        else:
            w, total = setting("NOUGEN_REVIEW_WINDOW_LINES"), len(source.splitlines())
            ranges = _merge([(max(1, n - w), min(total, n + w)) for n in lines])
        for a, b in ranges:
            if lines.issuperset(range(a, b + 1)):
                continue  # all new: the diff already shows every line of it
            ev.blocks += add(f"{path} lines {a}-{b}", _numbered(source, a, b))
    secret = secret_paths(repo, sha)
    for name in sorted(names) if secret is not None else ():
        hits = callers(repo, sha, name, set(changed), setting("NOUGEN_REVIEW_CALLERS"), secret)
        if hits and add(f"calls to {name}() in unchanged files", "\n".join(hits)):
            ev.callers += len(hits)
    if ev.dropped:
        parts.append("--- NOT INCLUDED, read these yourself if they matter\n" + "\n".join(ev.dropped) + "\n")
    ev.text = redact_content("\n".join(parts))  # known key shapes only: not a promise that none is left
    return ev


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="nougen review-context", description="Code around a diff, for a reviewer's prompt.")
    ap.add_argument("base", help="commit or branch the change started from")
    ap.add_argument("head", nargs="?", default="HEAD")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--budget", type=int, help="characters (default NOUGEN_REVIEW_CONTEXT_CHARS or 60000)")
    a = ap.parse_args(argv)
    sha = (_git(a.repo, "rev-parse", "--verify", "--end-of-options", f"{a.head}^{{commit}}") or "").strip()
    base = (_git(a.repo, "rev-parse", "--verify", "--end-of-options", f"{a.base}^{{commit}}") or "").strip()
    diff = _git(a.repo, "diff", "--no-ext-diff", "--no-textconv", f"{base}...{sha}") if sha and base else None
    if diff is None:
        print(f"cannot diff {a.base}...{a.head} in {a.repo}", file=sys.stderr)
        return 2
    ev = build(a.repo, sha, diff, a.budget)
    sys.stdout.buffer.write(ev.text.encode("utf-8"))
    print(f"{ev.blocks} code blocks, {ev.callers} callers, {len(ev.dropped)} left out, {len(ev.text)} chars", file=sys.stderr)
    return 0
