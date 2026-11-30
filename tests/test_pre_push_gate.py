"""tools/pre_push_gate.py: the checks, and the neighbour-leak scenario it exists for.

Synthetic git repos only. URL-literal samples are built by concatenation so this
file does not trip its own check.
"""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

_TOOL = Path(__file__).resolve().parents[1] / "tools" / "pre_push_gate.py"
BAD_URL_LINE = '    assert "' + "https://gateway" + ".invalid" + '" in targets'


@pytest.fixture(scope="module")
def gate():
    spec = importlib.util.spec_from_file_location("pre_push_gate_under_test", _TOOL)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "-c", "commit.gpgsign=false", *args],
                   cwd=str(cwd), check=True, capture_output=True, text=True)


def _write(root, rel, text):
    path = Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(root, msg="change"):
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", msg)


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    _write(tmp_path, "tests/test_a.py", "def test_ok():\n    assert True\n")
    _write(tmp_path, "tests/test_b.py", "def test_ok():\n    assert True\n")
    _write(tmp_path, "tests/test_c.py",
           'import os\n\n\ndef test_clean():\n    assert "LEAK" not in os.environ\n')
    _write(tmp_path, "src/mod.py", "def old_fn():\n    return 1\n")
    _write(tmp_path, "src/other.py", "from mod import old_fn\n\nVALUE = old_fn()\n")
    _commit(tmp_path, "base")
    _git(tmp_path, "checkout", "-q", "-b", "feature")
    return tmp_path


# --- pure helpers -----------------------------------------------------------

def test_parse_added_tracks_line_numbers(gate):
    diff = ("diff --git a/tests/test_x.py b/tests/test_x.py\n--- a/tests/test_x.py\n"
            "+++ b/tests/test_x.py\n@@ -3,0 +4,2 @@\n+first\n+second\n@@ -9 +11 @@\n-old\n+third\n")
    assert gate.parse_added(diff) == [("tests/test_x.py", 4, "first"),
                                      ("tests/test_x.py", 5, "second"),
                                      ("tests/test_x.py", 11, "third")]


def test_url_literal_check_flags_only_the_codeql_shape(gate):
    tests = "tests/test_x.py"
    flagged = [(tests, 1, BAD_URL_LINE), (tests, 2, "    if 'http://x.test/a' in url:")]
    clean = [(tests, 3, '    assert url == "https://x.test"'), (tests, 4, '    assert "node" in targets'),
             (tests, 5, '    urls = ["https://a.test"]'), ("src/mod.py", 6, BAD_URL_LINE)]
    assert [n for _p, n, _t in gate.find_url_literal_in(flagged + clean)] == [1, 2]


def test_test_scope_adds_the_file_that_runs_next(gate):
    names = ["tests/test_c.py", "tests/test_a.py", "tests/test_b.py"]
    assert gate.test_scope(["tests/test_b.py"], names) == ["tests/test_b.py", "tests/test_c.py"]
    assert gate.test_scope(["tests/test_c.py"], names) == ["tests/test_c.py"]
    assert gate.test_scope(["tests/test_a.py", "tests/test_c.py"], names) == sorted(names)   # CI order
    assert gate.test_scope(["tests/test_zzz.py"], names) == []


def test_changed_symbols_collects_defs_classes_and_env_names(gate):
    added = [("src/mod.py", 1, "def helper_fn(x):"), ("src/mod.py", 2, "class Widget:"),
             ("src/mod.py", 3, "    def __init__(self):"), ("src/mod.py", 4, 'FLAG = "NOUGEN_DEMO_ONLY"'),
             ("tests/test_x.py", 5, "def test_thing():")]
    assert gate.changed_symbols(added) == {"helper_fn": ["src/mod.py"], "Widget": ["src/mod.py"],
                                           "NOUGEN_DEMO_ONLY": ["src/mod.py"]}


def test_unresolved_threads_summary(gate):
    payload = {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [
        {"isResolved": True, "path": "a.py", "line": 1, "comments": {"nodes": [{"body": "done"}]}},
        {"isResolved": False, "path": "b.py", "line": 7, "comments": {"nodes": [{"body": "Fix\nthis  please"}]}},
    ]}}}}}
    assert gate.unresolved_threads(payload) == ["b.py:7 Fix this please"]
    assert gate.unresolved_threads({}) == []


# --- the whole gate on a real git repo --------------------------------------

def test_clean_branch_passes_and_runs_the_touched_file_plus_the_next(gate, repo, capsys):
    _write(repo, "tests/test_b.py", "def test_ok():\n    assert True\n\n\ndef test_more():\n    assert 1 + 1 == 2\n")
    _commit(repo)
    assert gate.main(["--base", "main", "--no-gh"], cwd=repo) == 0
    out = capsys.readouterr().out
    assert "[PASS] test-scope" in out and "test_b.py" in out and "test_c.py" in out
    assert "RESULT: ok to push" in out


def test_a_test_that_breaks_its_neighbour_is_caught_before_push(gate, repo, capsys):
    """Passes alone, breaks the next file: the shape of tonight's CI failures."""
    _write(repo, "tests/test_b.py",
           'import os\n\nos.environ["LEAK"] = "1"\n\n\ndef test_ok():\n    assert True\n')
    _commit(repo)
    assert gate.main(["--base", "main", "--no-gh"], cwd=repo) == 1
    out = capsys.readouterr().out
    assert "[FAIL] test-scope" in out and "test_c.py" in out
    # control: each file on its own passes, so only the neighbour run exposes it
    alone = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                            "tests/test_b.py"], cwd=str(repo), capture_output=True, text=True)
    assert alone.returncode == 0


def test_url_literal_in_a_test_fails(gate, repo, capsys):
    _write(repo, "tests/test_b.py", "def test_ok():\n    targets = {'node'}\n" + BAD_URL_LINE + "\n")
    _commit(repo)
    assert gate.main(["--base", "main", "--no-gh", "--no-pytest"], cwd=repo) == 1
    out = capsys.readouterr().out
    assert "[FAIL] url-literal" in out and "tests/test_b.py:3" in out


def test_other_users_of_a_changed_function_are_listed(gate, repo, capsys):
    _write(repo, "src/mod.py", "def old_fn(x=0):\n    return x + 1\n")
    _commit(repo)
    assert gate.main(["--base", "main", "--no-gh", "--no-pytest"], cwd=repo) == 0
    out = capsys.readouterr().out
    assert "[INFO] callers: old_fn: also used in src/other.py" in out


def test_no_changes_and_bad_base(gate, repo, capsys):
    assert gate.main(["--base", "main", "--no-gh"], cwd=repo) == 0
    assert "nothing to check" in capsys.readouterr().out
    assert gate.main(["--base", "no-such-ref", "--no-gh"], cwd=repo) == 2


def test_json_output(gate, repo, capsys):
    _write(repo, "src/mod.py", "def old_fn(x=0):\n    return x\n")
    _commit(repo)
    assert gate.main(["--base", "main", "--no-gh", "--no-pytest", "--json"], cwd=repo) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["failed"] is False and any(i["check"] == "callers" for i in data["items"])


def test_pr_threads_and_failing_checks_fail_the_gate(gate, monkeypatch):
    report = gate.Report()
    monkeypatch.setattr(gate, "pr_state", lambda cwd: {
        "number": 9, "threads": ["a.py:3 Fix"], "failing": ["CodeQL"], "pending": 2})
    gate.check_pr(Path("."), report)
    levels = {(i["check"], i["level"]) for i in report.items}
    assert ("pr-threads", "FAIL") in levels and ("pr-checks", "FAIL") in levels and report.failed
    clean = gate.Report()
    monkeypatch.setattr(gate, "pr_state", lambda cwd: {
        "number": 9, "threads": [], "failing": [], "pending": 1})
    gate.check_pr(Path("."), clean)
    assert not clean.failed and "1 pending" in clean.items[-1]["detail"]
    none = gate.Report()
    monkeypatch.setattr(gate, "pr_state", lambda cwd: None)
    gate.check_pr(Path("."), none)
    assert none.items[0]["level"] == "INFO" and not none.failed
