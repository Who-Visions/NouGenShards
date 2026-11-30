"""tools/pre_push_gate.py: the checks, and the neighbour-leak scenario it exists for.

Synthetic git repos only.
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


def test_url_literal_check_flags_only_real_codeql_shaped_comparisons(gate, tmp_path):
    sample = "\n".join([
        "def test_a(targets, url):",
        "    assert 'https://gateway.invalid' in targets",        # line 2: flagged
        "    assert 'http://x.test/a' not in url",                 # line 3: flagged
        "    assert url == 'https://x.test'",                      # clean: equality
        "    assert 'node' in targets",                            # clean: not a URL
        "    urls = ['https://a.test']",                           # clean: not a comparison
        '    message = "if \'http://x.test/a\' in url:"',          # clean: inside a string
        "    # assert 'https://c.test' in url",                    # clean: a comment
        "",
    ])
    _write(tmp_path, "tests/test_x.py", sample)
    _write(tmp_path, "src/mod.py", sample)
    added = [(path, n, line) for path in ("tests/test_x.py", "src/mod.py")
             for n, line in enumerate(sample.splitlines(), 1)]
    # only tests/, only the two real comparisons
    assert [n for _p, n, _t in gate.find_url_literal_in(tmp_path, added)] == [2, 3]
    # a hit on a line the branch did not add is not reported
    assert gate.find_url_literal_in(tmp_path, [("tests/test_x.py", 4, "x")]) == []
    # a file that does not parse is skipped, not a crash
    _write(tmp_path, "tests/test_broken.py", "def (:\n")
    assert gate.find_url_literal_in(tmp_path, [("tests/test_broken.py", 1, "def (:")]) == []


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
    assert gate.changed_symbols(added, new_files=["src/mod.py"]) == {}   # a new file has no other callers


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
    # control: the touched file on its own passes, so only the neighbour run exposes it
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
    assert "[INFO] callers: old_fn: also used in src/other.py" in capsys.readouterr().out


def test_symbols_of_a_brand_new_file_are_not_listed(gate, repo, capsys):
    _write(repo, "src/brand_new.py", "def shared_name():\n    return 2\n")
    _write(repo, "src/other.py", "from mod import old_fn\n\nVALUE = old_fn()\nSECOND = shared_name()\n")
    _commit(repo)
    assert gate.main(["--base", "main", "--no-gh", "--no-pytest"], cwd=repo) == 0
    assert "shared_name" not in capsys.readouterr().out


def test_a_name_used_everywhere_is_summarised_not_listed(gate, repo, capsys):
    for i in range(31):
        _write(repo, f"src/user_{i}.py", "from mod import common\n\nVALUE = common()\n")
    _write(repo, "src/mod.py", "def old_fn():\n    return 1\n\n\ndef common():\n    return 0\n")
    _commit(repo)
    assert gate.main(["--base", "main", "--no-gh", "--no-pytest"], cwd=repo) == 0
    out = capsys.readouterr().out
    assert "common: referenced from 31 files, too generic to list" in out and "user_3.py" not in out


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


def _pr(head, threads=(), failing=(), pending=0):
    return lambda cwd: {"number": 9, "head": head, "threads": list(threads),
                        "failing": list(failing), "pending": pending}


def test_red_checks_and_threads_on_the_old_head_do_not_block_the_fixing_push(gate, monkeypatch):
    """The PR is red because of the head you are about to replace: pushing the fix must be allowed."""
    report = gate.Report()
    monkeypatch.setattr(gate, "pr_state", _pr("oldhead1", ["a.py:3 Fix"], ["CodeQL"], 2))
    gate.check_pr(Path("."), report, local_head="newhead2")
    levels = {(i["check"], i["level"]) for i in report.items}
    assert ("pr-threads", "INFO") in levels and ("pr-checks", "INFO") in levels
    assert not report.failed
    assert "this push supersedes it" in report.items[0]["detail"]


def test_the_same_findings_fail_once_the_pr_head_is_this_commit(gate, monkeypatch):
    report = gate.Report()
    monkeypatch.setattr(gate, "pr_state", _pr("samehead", ["a.py:3 Fix"], ["CodeQL"], 2))
    gate.check_pr(Path("."), report, local_head="samehead")
    levels = {(i["check"], i["level"]) for i in report.items}
    assert ("pr-threads", "FAIL") in levels and ("pr-checks", "FAIL") in levels and report.failed
    unknown = gate.Report()                      # local head unknown: never fail on stale data
    gate.check_pr(Path("."), unknown)
    assert not unknown.failed


def test_clean_pr_and_no_pr(gate, monkeypatch):
    clean = gate.Report()
    monkeypatch.setattr(gate, "pr_state", _pr("samehead", pending=1))
    gate.check_pr(Path("."), clean, local_head="samehead")
    assert not clean.failed and "1 pending" in clean.items[-1]["detail"]
    none = gate.Report()
    monkeypatch.setattr(gate, "pr_state", lambda cwd: None)
    gate.check_pr(Path("."), none, local_head="samehead")
    assert none.items[0]["level"] == "INFO" and not none.failed


def test_a_git_failure_anywhere_in_the_setup_exits_2(gate, repo, monkeypatch, capsys):
    def boom(cwd, base):
        raise gate.GateError("git diff --diff-filter=A failed: simulated")
    monkeypatch.setattr(gate, "new_files_in", boom)
    _write(repo, "src/mod.py", "def old_fn(x=0):\n    return x\n")
    _commit(repo)
    assert gate.main(["--base", "main", "--no-gh", "--no-pytest"], cwd=repo) == 2
    assert "simulated" in capsys.readouterr().err
