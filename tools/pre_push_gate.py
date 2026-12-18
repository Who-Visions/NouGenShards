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

  5. WIRING       A new source module in src/, tools/ or the root must be reachable
                  from a CLI, MCP, app, another module or a scheduled job, or be
                  declared library-only with an owner and a review date. Tests and
                  docs do not count, and new modules that import only each other
                  are an island, so they all fail. The 2026-12-18 bloat audit
                  found 58 modules, 14,306 lines, that nothing calls; the largest
                  is a 1,694-line video compiler with tests and no caller, and it
                  is the negative control in the test suite.
  6. REPLACEMENT  A module named elevated, v2, new or rewrite (or a branch or PR
                  title saying elevated, rewrite or v2) states what it replaces
                  and when the old path dies. Plain "new" in a title is ignored,
                  because it would fire on half the PRs here.
  7. BUDGET       Lines counted by kind, code, tests, docs, data and other, never
                  as one ratio. Pure code growth over a threshold with no deletion
                  and no replacement note warns. Only an unlabelled corpus or data
                  dump, and a generated file without its generator in the tree,
                  block the push.

Declarations live in a commit message or the PR body, one line each, and the
FAIL message prints the exact line to paste:

    library-only: src/nougen_shards/foo.py owner=<lane> review=<YYYY-MM-DD>
    replaces: src/nougen_shards/foo_elevated.py -> src/nougen_shards/foo.py dies=<YYYY-MM-DD>
    data: evals/bench-x source=<where it came from> because <why it is here>
    generated: tools/manifest.json generator=tools/gen_manifest.py

These checks look only at what a branch adds. The orphans already in the tree
stay a review queue for a sweep, not a wall in front of every PR.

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
from datetime import date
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


def deleted_files_in(cwd: Path, base: str) -> List[str]:
    out = git(cwd, "diff", "--name-only", "--diff-filter=D", "--no-renames", f"{base}...HEAD")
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


# --- wiring, replacement and budget ---------------------------------------
#
# The 2026-12-18 bloat audit found 58 source modules (14,306 lines) with no
# non-test reference anywhere: finished, tested code that nothing calls. The
# largest, a 1,694-line video compiler, had no caller, CLI entry, MCP tool or
# desk import. These checks catch that shape on the branch that introduces it.
# They look only at what a branch ADDS, so the modules already in the tree
# are a review queue for the weekly sweep, not a wall in front of every PR.

_CODE_GROWTH_WARN = 800      # net new non-test code lines worth a look
_DATA_DUMP_LINES = 1000      # unlabelled data lines in one branch
_DATA_DUMP_BYTES = 2_000_000  # one new unlabelled binary this big
_WAIVER_MAX_DAYS = 180       # a library-only review date further out is not a plan
_DEATH_MAX_DAYS = 366        # same, for when a replaced path dies
_LOCKFILES = {"uv.lock", "package-lock.json", "bun.lock", "requirements.txt",
              "poetry.lock", "Cargo.lock", "go.sum", "yarn.lock"}
_CODE_EXTS = {".py", ".ts", ".tsx", ".js", ".mjs", ".c", ".h", ".cpp", ".go",
              ".rs", ".sh", ".ps1", ".bat", ".css", ".html"}
_DATA_EXTS = {".json", ".jsonl", ".csv", ".tsv", ".txt", ".xml", ".ndjson"}
_OPERATIONAL_EXTS = {".toml", ".yml", ".yaml", ".sh", ".bat", ".ps1", ".plist",
                     ".service", ".timer", ".json", ".cfg", ".ini"}
_REPLACEMENT_WORDS = {"elevated", "rewrite", "new"}
_BRANCH_REPLACEMENT_WORDS = {"elevated", "rewrite"}   # plain "new" in a title means nothing


def commit_texts(cwd: Path, base: str) -> str:
    """Every commit message on the branch, where declarations usually live."""
    try:
        return git(cwd, "log", "--format=%B", f"{base}..HEAD")
    except GateError:
        return ""


def pr_text(cwd: Path) -> Tuple[str, str]:
    """(title, body) of this branch's PR if gh can read it, else empty strings.

    A pre-push run often happens before the PR exists, which is why commit
    messages count too and why a missing PR is never an error here.
    """
    if not shutil.which("gh"):
        return "", ""
    try:
        view = run(["gh", "pr", "view", "--json", "title,body"], cwd, timeout=60)
        info = json.loads(view.stdout) if view.returncode == 0 else {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return "", ""
    return str(info.get("title") or ""), str(info.get("body") or "")


def declaration_lines(text: str, key: str) -> List[str]:
    """Lines that declare `key: ...`, bullets and quoting stripped."""
    out = []
    for raw in (text or "").splitlines():
        line = raw.strip().lstrip("-*># ").strip("`").strip()
        if line.lower().startswith(f"{key}:"):
            out.append(line)
    return out


def _parse_date(value: str) -> Optional[date]:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _keyed(line: str, *keys: str) -> Optional[str]:
    """The value of `key=value`, `key: value` or `key value` on a declaration line."""
    for key in keys:
        m = re.search(rf"\b{re.escape(key)}\s*(?:=|:)?\s*([^\s,;]+)", line, re.I)
        if m:
            return m.group(1).strip("`\"'.,;()[]{}<>")
    return None


def is_source_module(path: str) -> bool:
    """A Python module this gate holds to wiring: src/, tools/, or the root.

    C, Go and TypeScript have build systems that already refuse to build an
    orphan, and evals/ and skills/ scripts count as callers rather than as
    source. Tests never count either way.
    """
    if not path.endswith(".py"):
        return False
    name = path.rsplit("/", 1)[-1]
    if name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py":
        return False
    return path.startswith(("src/", "tools/")) or "/" not in path


def module_dotted(path: str) -> str:
    """`src/nougen_shards/foo.py` -> `nougen_shards.foo`; an __init__ is its package."""
    stem = path[4:] if path.startswith("src/") else path
    stem = stem[:-3]                                   # drop .py
    if stem.endswith("/__init__"):
        stem = stem[: -len("/__init__")]
    return stem.replace("/", ".")


def _module_candidates(path: str) -> List[str]:
    dotted = module_dotted(path)
    out = [dotted]
    if dotted.startswith("tools."):
        out.append(dotted[len("tools."):])             # tools scripts import siblings by package
    return out


def _importer_package(path: str) -> str:
    if "/" not in path:
        return ""
    dotted = module_dotted(path)
    if path.endswith("/__init__.py"):
        return dotted
    return dotted.rsplit(".", 1)[0] if "." in dotted else ""


def _parse(source: str) -> Optional[ast.Module]:
    try:
        return ast.parse(source)
    except SyntaxError:
        return None


def import_targets(source: str, importer: str, tree: Optional[ast.Module] = None) -> set:
    """Dotted names a file imports, relative imports resolved.

    `from a.b import c` yields both `a.b` and `a.b.c`, because c may be a
    submodule or a name inside b, and the gate cannot tell which without
    importing the thing.
    """
    tree = tree if tree is not None else _parse(source)
    if tree is None:
        return set()
    package = _importer_package(importer)
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = package.split(".") if package else []
                parts = parts[: len(parts) - (node.level - 1)] if node.level > 1 else parts
                base = ".".join([p for p in parts if p] + ([base] if base else []))
            if base:
                out.add(base)
            for alias in node.names:
                if alias.name != "*":
                    out.add(f"{base}.{alias.name}" if base else alias.name)
    return out


def code_strings(source: str, tree: Optional[ast.Module] = None) -> List[str]:
    """String literals that are code, not docstrings.

    A dynamic import, a plugin registry, a `python -m ...` command and a
    by-path loader all name their module in a string. A docstring that
    mentions a module is prose, so docstrings do not count as wiring.
    """
    tree = tree if tree is not None else _parse(source)
    if tree is None:
        return []
    docstrings = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) \
                and body and isinstance(body[0], ast.Expr) \
                and isinstance(body[0].value, ast.Constant) \
                and isinstance(body[0].value.value, str):
            docstrings.add(id(body[0].value))
    return [n.value for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
            and id(n) not in docstrings]


def has_main_guard(source: str) -> bool:
    """A real `if __name__ == "__main__":`, not the words in a comment."""
    tree = _parse(source)
    if tree is None:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
            sides = [node.test.left] + list(node.test.comparators)
            names = {s.id for s in sides if isinstance(s, ast.Name)}
            values = {s.value for s in sides if isinstance(s, ast.Constant)}
            if "__name__" in names and "__main__" in values:
                return True
    return False


def _bounded(haystack: str, token: str) -> bool:
    return re.search(rf"(?<![A-Za-z0-9_.]){re.escape(token)}(?![A-Za-z0-9_])", haystack) is not None


def _python_references(importer: str, imports: set, strings: Sequence[str], path: str) -> bool:
    """Does this Python file call the module at `path`, by import or by name in code?"""
    candidates = _module_candidates(path)
    stem = path.rsplit("/", 1)[-1][:-3]
    same_dir = importer.rsplit("/", 1)[0] == path.rsplit("/", 1)[0] if "/" in path and "/" in importer else False
    for imp in imports:
        if any(imp == c or imp.startswith(c + ".") for c in candidates):
            return True
        # A sibling or a tools/ script that fixes up sys.path imports by bare stem.
        if stem not in ("__init__", "__main__") and (same_dir or importer.startswith("tools/")) \
                and (imp == stem or imp.startswith(stem + ".")):
            return True
    filename = path.rsplit("/", 1)[-1]
    for text in strings:
        if any(_bounded(text, c) or f"{c}:" in text for c in candidates):
            return True
        if path in text:
            return True
        if filename not in ("__init__.py", "__main__.py") and filename in text:
            return True                                # loaded by path
        # A lazy public-export table in the package's own __init__ names the
        # submodule by bare stem: "capture": ("core", "capture").
        if same_dir and importer.endswith("/__init__.py") and text.strip() == stem:
            return True
    return False


def _is_operational(path: str) -> bool:
    """A file that runs things: workflow, console script, cron, hook, launcher.

    Documentation is deliberately absent. A module described in a design doc
    and called by nothing is exactly what the audit found.
    """
    if path.startswith(("docs/", "tests/", "evals/", "designs/", "data/")):
        return False
    name = path.rsplit("/", 1)[-1]
    if name in _LOCKFILES or name.endswith(".md"):
        return False
    if name.startswith(("Makefile", "Dockerfile")) or path.startswith(("hooks/", "bin/")):
        return True
    return Path(path).suffix in _OPERATIONAL_EXTS or name.endswith(".plist.example")


def _operational_references(text: str, path: str) -> bool:
    if path in text:
        return True
    if any(_bounded(text, c) or f"{c}:" in text for c in _module_candidates(path)):
        return True
    filename = path.rsplit("/", 1)[-1]
    return filename not in ("__init__.py", "__main__.py") and filename in text


def _mentions(line: str, path: str) -> bool:
    return path in line or _bounded(line, module_dotted(path))


def library_only_waiver(path: str, declarations: str,
                        today: Optional[date] = None) -> Tuple[Optional[str], Optional[str]]:
    """(waiver summary, why a declaration for this module did not count)."""
    today = today or date.today()
    problem = None
    for line in declaration_lines(declarations, "library-only"):
        if not _mentions(line, path):
            continue
        owner = _keyed(line, "owner")
        review = _keyed(line, "review-by", "review")
        when = _parse_date(review or "")
        if not owner:
            problem = "its library-only line names no owner"
        elif not when:
            problem = "its library-only line has no readable review date (review=YYYY-MM-DD)"
        elif when < today:
            problem = f"its library-only review date {when} has already passed"
        elif (when - today).days > _WAIVER_MAX_DAYS:
            problem = (f"its library-only review date {when} is more than "
                       f"{_WAIVER_MAX_DAYS} days out")
        else:
            return f"library-only, owner {owner}, review {when}", None
    return None, problem


def _read(cwd: Path, path: str) -> str:
    try:
        return (cwd / path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def wiring_of(cwd: Path, new_files: Sequence[str], declarations: str = "",
              today: Optional[date] = None) -> Dict[str, Dict[str, Any]]:
    """{new source module: {reason, problem}}; reason is None when nothing reaches it.

    Reachability runs from real entry points, not from "some file mentions
    it". A pre-existing file, a console script, a workflow or cron entry, a
    tools/ or root script with a __main__ guard, a __main__.py, and a
    library-only waiver all count as roots, and what a rooted new module
    imports is rooted through it. That is what catches an island: two new
    modules that import only each other both fail, however well tested they
    are. A __main__ guard buried in src/ does not make a package module an
    entry point on its own, or three lines would defeat the whole check.
    """
    modules = [p for p in new_files if is_source_module(p)]
    result: Dict[str, Dict[str, Any]] = {p: {"reason": None, "problem": None} for p in modules}
    if not modules:
        return result
    fresh = set(new_files)
    try:
        tracked = [ln.strip() for ln in git(cwd, "ls-files").splitlines() if ln.strip()]
    except GateError:
        tracked = list(new_files)
    stems = {p: (p.rstrip("/").split("/")[-2] if p.endswith("/__init__.py")
                 else p.rsplit("/", 1)[-1][:-3]) for p in modules}
    edges: Dict[str, List[str]] = {p: [] for p in modules}   # new caller -> new callees

    def root(path: str, reason: str) -> None:
        if result[path]["reason"] is None:
            result[path]["reason"] = reason

    for path in modules:
        waiver, problem = library_only_waiver(path, declarations, today)
        result[path]["problem"] = problem
        if waiver:
            root(path, waiver)
        elif path.endswith("/__main__.py"):
            root(path, "a __main__.py, so the package runs with python -m")
        elif not path.startswith("src/") and has_main_guard(_read(cwd, path)):
            root(path, "a script with a __main__ guard, so it is its own entry point")

    for caller in tracked:
        if caller.startswith("tests/") or caller.endswith(".md"):
            continue
        targets = [p for p in modules if p != caller and result[p]["reason"] is None]
        if not targets:
            continue
        operational = not caller.endswith(".py")
        if operational and not _is_operational(caller):
            continue
        text = _read(cwd, caller)
        # a stem may sit behind a dot, as in pkg.console:main, so only word
        # characters disqualify it here; the real checks below are stricter
        if not text or not any(re.search(rf"(?<![A-Za-z0-9_]){re.escape(stems[p])}(?![A-Za-z0-9_])", text)
                               for p in targets):
            continue                                   # cheap prefilter before parsing
        if operational:
            for path in targets:
                if _operational_references(text, path):
                    root(path, f"named in {caller}, which runs things")
            continue
        tree = _parse(text)
        imports, strings = import_targets(text, caller, tree), code_strings(text, tree)
        called = [p for p in targets if _python_references(caller, imports, strings, p)]
        if not called:
            continue
        if caller in edges:
            edges[caller].extend(called)               # only as reachable as the caller
        elif caller not in fresh:
            for path in called:
                root(path, f"called from {caller}")
        elif has_main_guard(text):
            for path in called:                        # a new bench or skill script that runs
                root(path, f"called from {caller}, a new script with a __main__ guard")

    changed = True
    while changed:
        changed = False
        for caller, callees in edges.items():
            if result[caller]["reason"] is None:
                continue
            for path in callees:
                if result[path]["reason"] is None:
                    result[path]["reason"] = f"called from {caller}, which is itself reachable"
                    changed = True
    return result


def check_wiring(cwd: Path, new_files: Sequence[str], declarations: str, report: Report,
                 today: Optional[date] = None) -> None:
    found = wiring_of(cwd, new_files, declarations, today)
    if not found:
        report.add("INFO", "wiring", "no new source module")
        return
    for path, info in sorted(found.items()):
        if info["reason"]:
            report.add("PASS", "wiring", f"{path}: {info['reason']}")
        elif path.endswith("/__init__.py"):
            # A package marker is not code looking for a caller, and the
            # modules under it still have to be reachable on their own.
            report.add("INFO", "wiring", f"{path}: package marker, nothing imports the package yet")
        else:
            why = f" ({info['problem']})" if info["problem"] else ""
            lines = len(_read(cwd, path).splitlines())
            report.add("FAIL", "wiring",
                       f"{path} ({lines} lines) is reachable from nothing{why}: no CLI, MCP, app, "
                       "other module or scheduled job calls it, and tests and docs do not count. "
                       "Wire it, or declare it in a commit message or the PR body: "
                       f"`library-only: {path} owner=<lane> review=<YYYY-MM-DD within "
                       f"{_WAIVER_MAX_DAYS} days>`")


def _replacement_trigger(path: str) -> bool:
    stem = path.rsplit("/", 1)[-1][:-3]
    tokens = stem.split("_")
    return bool(_REPLACEMENT_WORDS & set(tokens)) or \
        any(re.fullmatch(r"v[2-9]\d*", t) for t in tokens)


def _name_says_replacement(name: str) -> bool:
    tokens = [t for t in re.split(r"[^A-Za-z0-9]+", (name or "").lower()) if t]
    return bool(_BRANCH_REPLACEMENT_WORDS & set(tokens)) or \
        any(re.fullmatch(r"v[2-9]\d*", t) for t in tokens)


def check_replacement(cwd: Path, new_files: Sequence[str], deleted: Sequence[str],
                      declarations: str, report: Report, branch: str = "", title: str = "",
                      today: Optional[date] = None) -> None:
    """Elevated, v2, new and rewrite code says what it replaces and when the old path dies.

    The name test runs on module filenames, where _elevated and _v2 actually
    live, and on the branch and PR title for elevated/rewrite/v2 only. Plain
    "new" in a title would fire on half the PRs in this repo and teach every
    lane to ignore the gate, so "new" counts in a filename and nowhere else.
    """
    today = today or date.today()
    modules = [p for p in new_files if is_source_module(p) and not p.endswith("/__init__.py")]
    triggered = [p for p in modules if _replacement_trigger(p)]
    if not triggered and modules and (_name_says_replacement(branch) or _name_says_replacement(title)):
        triggered = modules
    if not triggered:
        return
    lines = declaration_lines(declarations, "replaces")
    for path in triggered:
        line = next((ln for ln in lines if _mentions(ln, path)), None)
        template = f"`replaces: {path} -> <old path> dies=<YYYY-MM-DD>`"
        if line is None:
            report.add("FAIL", "replacement",
                       f"{path} is named like a replacement and nothing says what it replaces. "
                       f"Declare it in a commit message or the PR body: {template}, or "
                       f"`replaces: {path} -> nothing, because <reason>` if it truly replaces nothing")
            continue
        old = ""
        if "->" in line:
            rest = line.split("->", 1)[1].strip()
            old = rest.split()[0].strip("`\"'.,;()[]{}<>") if rest.split() else ""
        if not old:
            others = [t.strip("`\"'.,;()[]{}<>") for t in line.split()
                      if "/" in t and t.strip("`\"'.,;()[]{}<>") != path]
            old = others[0] if others else ""
        if old.lower() == "nothing":
            if len(line.split()) < 6:
                report.add("FAIL", "replacement",
                           f"{path} claims to replace nothing without saying why: {template}")
            else:
                report.add("PASS", "replacement", f"{path}: declared as replacing nothing, with a reason")
            continue
        if not old:
            report.add("FAIL", "replacement", f"{path}: its replaces line names no old path: {template}")
        elif old in deleted:
            report.add("PASS", "replacement", f"{path} replaces {old}, which this branch deletes")
        elif "/" in old and not (cwd / old).exists():
            report.add("FAIL", "replacement",
                       f"{path} says it replaces {old}, which is not in the tree and this branch "
                       "does not delete it; that is usually a typo")
        else:
            when = _parse_date(_keyed(line, "dies", "die", "removed") or "")
            if not when:
                report.add("FAIL", "replacement",
                           f"{path} replaces {old} and never says when the old path dies: {template}")
            elif when < today or (when - today).days > _DEATH_MAX_DAYS:
                report.add("FAIL", "replacement",
                           f"{path} replaces {old} with a death date of {when}, which is not a plan "
                           f"(today to {_DEATH_MAX_DAYS} days out)")
            else:
                report.add("PASS", "replacement", f"{path} replaces {old}, old path dies {when}")


def diff_numstat(cwd: Path, base: str) -> List[Tuple[Optional[int], Optional[int], str]]:
    out = []
    # Renames stay detected, or moving a corpus would read as a fresh dump.
    for line in git(cwd, "diff", "--numstat", "-M", f"{base}...HEAD").splitlines():
        parts = line.split("\t")
        if len(parts) >= 3:
            num = lambda v: int(v) if v.isdigit() else None   # noqa: E731 - binary is "-"
            path = parts[2].strip()
            if "=>" in path:
                path = re.sub(r"\{[^}]*=>\s*([^}]*)\}", r"\1", path) if "{" in path \
                    else path.split("=>")[-1].strip()
                path = path.replace("//", "/").strip("/")
            out.append((num(parts[0]), num(parts[1]), path))
    return out


def file_kind(path: str) -> str:
    """Code, tests, docs, data or other, counted separately on purpose.

    One added-to-deleted ratio would punish engines, tests and benchmark
    evidence alike, and lanes would learn to delete cosmetically. Lockfiles
    are other, not data, so a dependency bump never reads as a corpus dump.
    """
    name = path.rsplit("/", 1)[-1]
    if name in _LOCKFILES:
        return "other"
    if path.startswith("tests/"):
        return "tests" if path.endswith(".py") else "data"
    if path.endswith(".md"):
        return "docs"
    suffix = Path(path).suffix.lower()
    if suffix in _CODE_EXTS:
        return "code"
    if suffix in _DATA_EXTS or path.startswith(("data/", "evals/")):
        return "data"
    return "other"


def _labelled(path: str, declarations: str, key: str) -> Optional[str]:
    """The `key:` line covering a path exactly or by directory prefix."""
    for line in declaration_lines(declarations, key):
        rest = line.split(":", 1)[1].strip()
        target = rest.split()[0].strip("`\"'.,;()[]{}<>") if rest.split() else ""
        if target and (path == target or path.startswith(target.rstrip("/") + "/")):
            return line
    return None


def _generated_marker(cwd: Path, path: str) -> Optional[str]:
    """The header or name that says a file was generated, if there is one."""
    name = path.rsplit("/", 1)[-1]
    if name in _LOCKFILES:
        return None
    head = "\n".join(_read(cwd, path).splitlines()[:6])
    if re.search(r"@generated|generated by|do not edit|auto-?generated", head, re.I):
        return head
    if re.search(r"(^|[/_.-])generated([/_.-]|$)", path):
        return head
    return None


def check_budget(cwd: Path, numstat: Sequence[Tuple[Optional[int], Optional[int], str]],
                 new_files: Sequence[str], declarations: str, report: Report) -> None:
    """Lines by kind, a warning on pure growth, and two blocks that earn their keep.

    Blocking is reserved for an unlabelled corpus or data dump and for a
    generated file that arrives without its generator. Everything else is a
    number a reviewer can see, because tests at two lines for every three of
    code is this fleet's gate culture and I am not going to tax it.
    """
    totals: Dict[str, List[int]] = {}
    for added, deleted, path in numstat:
        kind = file_kind(path)
        entry = totals.setdefault(kind, [0, 0, 0])
        entry[0] += added or 0
        entry[1] += deleted or 0
        entry[2] += 1
    order = ["code", "tests", "docs", "data", "other"]
    shown = ", ".join(f"{k} +{totals[k][0]}/-{totals[k][1]} in {totals[k][2]} file(s)"
                      for k in order if k in totals)
    report.add("INFO", "budget", shown or "no line changes")

    code = totals.get("code", [0, 0, 0])
    if code[0] - code[1] > _CODE_GROWTH_WARN and code[1] == 0 \
            and not declaration_lines(declarations, "replaces"):
        report.add("WARN", "budget",
                   f"non-test code grows by {code[0]} lines with no deletion and no replaces: "
                   "note. That is sometimes right, an engine looks like this, but say so in the PR")

    fresh = set(new_files)
    unlabelled = [(added or 0, path) for added, _d, path in numstat
                  if file_kind(path) == "data" and not _labelled(path, declarations, "data")]
    total = sum(n for n, _p in unlabelled)
    if total > _DATA_DUMP_LINES:
        biggest = ", ".join(f"{p} +{n}" for n, p in sorted(unlabelled, reverse=True)[:4])
        report.add("FAIL", "budget",
                   f"{total} unlabelled data lines ({biggest}). A corpus or benchmark result set "
                   "belongs in an artifact store or a compressed fixture unless the PR says why it "
                   "lives beside source: `data: <path or directory> source=<where it came from> "
                   "because <why it is here>`")
    for _a, _d, path in numstat:
        target = cwd / path
        if path in fresh and _a is None and target.is_file() \
                and target.stat().st_size > _DATA_DUMP_BYTES \
                and not _labelled(path, declarations, "data"):
            report.add("FAIL", "budget",
                       f"{path} is a new {target.stat().st_size // 1_000_000} MB binary with no "
                       f"data: label: `data: {path} source=<where it came from> because <why>`")

    for path in sorted(fresh):
        head = _generated_marker(cwd, path)
        if head is None:
            continue
        line = _labelled(path, declarations, "generated")
        generator = _keyed(line, "generator", "by") if line else None
        if not generator:
            named = [t.strip("`\"'.,;()[]{}<>") for t in re.split(r"\s+", head)
                     if "/" in t and t.strip("`\"'.,;()[]{}<>") != path]
            generator = next((t for t in named if (cwd / t).exists()), None)
        if generator and (cwd / generator).exists():
            report.add("PASS", "budget", f"{path}: generated, and its generator {generator} is in the tree")
        else:
            report.add("FAIL", "budget",
                       f"{path} says it was generated and its generator is not in the tree"
                       + (f" ({generator} does not exist)" if generator else "")
                       + f". Commit the generator, or declare `generated: {path} "
                         "generator=<path in this repo>`")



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
    ap.add_argument("--pr-body-file", default=None,
                    help="read declarations (library-only, replaces, data, generated) from this "
                         "file instead of asking gh for the PR body; CI has the body but no branch PR")
    ap.add_argument("--pr-title", default="", help="PR title, for CI where gh has no branch to look up")
    ap.add_argument("--branch", default=None, help="branch name, for CI's detached checkout")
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
        deleted = deleted_files_in(root, args.base)
        numstat = diff_numstat(root, args.base)
        branch = args.branch if args.branch is not None else git(root, "branch", "--show-current").strip()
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
    title, body = args.pr_title, ""
    if args.pr_body_file:
        body = Path(args.pr_body_file).read_text(encoding="utf-8", errors="replace")
    elif not args.no_gh:
        title, body = pr_text(root)
    declarations = commit_texts(root, args.base) + "\n" + body
    check_wiring(root, new_files, declarations, report)
    check_replacement(root, new_files, deleted, declarations, report, branch=branch, title=title)
    check_budget(root, numstat, new_files, declarations, report)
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
