"""tools/pre_push_gate.py: the checks, and the neighbour-leak scenario it exists for.

Synthetic git repos only.
"""
import importlib.util
import json
import subprocess
import sys
from datetime import date, timedelta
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


def test_changed_symbols_maps_body_only_edits_to_the_enclosing_definition(gate, tmp_path):
    source = "\n".join([
        "LIMIT = 3",                       # 1  module level
        "",                                # 2
        "def helper_fn(x):",               # 3
        "    y = x + 1",                   # 4  body only
        "    return y",                    # 5
        "",                                # 6
        "class Widget:",                   # 7
        "    size = 2",                    # 8  class body
        "    def __init__(self):",         # 9  dunder: skipped
        "        self.n = 0",              # 10
        "    def grow(self):",             # 11
        "        return self.n + 1",       # 12 innermost = the method
        "",
    ])
    _write(tmp_path, "src/mod.py", source)
    _write(tmp_path, "tests/test_x.py", source)
    def lines(path, *nums):
        return [(path, n, source.splitlines()[n - 1]) for n in nums]

    got = gate.changed_symbols(tmp_path, lines("src/mod.py", 4))
    assert got == {"helper_fn": ["src/mod.py"]}                       # no `def` line in the diff
    assert gate.changed_symbols(tmp_path, lines("src/mod.py", 8, 12)) == {
        "Widget": ["src/mod.py"], "grow": ["src/mod.py"]}               # class body vs innermost method
    assert gate.changed_symbols(tmp_path, lines("src/mod.py", 1, 10)) == {}   # module level, dunder
    env = [("src/mod.py", 1, 'FLAG = "NOUGEN_DEMO_ONLY"')]
    assert gate.changed_symbols(tmp_path, env) == {"NOUGEN_DEMO_ONLY": ["src/mod.py"]}
    assert gate.changed_symbols(tmp_path, lines("tests/test_x.py", 4)) == {}  # tests are not callers' concern
    assert gate.changed_symbols(tmp_path, lines("src/mod.py", 4), new_files=["src/mod.py"]) == {}


def test_unresolved_threads_summary(gate):
    payload = {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [
        {"isResolved": True, "path": "a.py", "line": 1, "comments": {"nodes": [{"body": "done"}]}},
        {"isResolved": False, "path": "b.py", "line": 7, "comments": {"nodes": [{"body": "Fix\nthis  please"}]}},
    ]}}}}}
    assert gate.unresolved_threads(payload) == ["b.py:7 Fix this please"]
    assert gate.unresolved_threads({}) is None            # unreadable is not the same as "none"
    assert gate.unresolved_threads({"errors": [{"message": "x"}]}) is None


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
    _write(repo, "src/fresh_module.py", "def shared_name():\n    return 2\n")
    _write(repo, "src/other.py",
           "from fresh_module import shared_name\nfrom mod import old_fn\n\nVALUE = old_fn()\nSECOND = shared_name()\n")
    _commit(repo)
    assert gate.main(["--base", "main", "--no-gh", "--no-pytest"], cwd=repo) == 0
    assert "shared_name" not in capsys.readouterr().out


def test_a_name_used_everywhere_is_summarised_not_listed(gate, repo, capsys):
    for i in range(31):
        _write(repo, f"src/user_{i}.py", "from mod import common\n\nVALUE = common()\n")
    _write(repo, "src/mod.py", "def old_fn():\n    return 1\n\n\ndef common():\n    return 0\n")
    # the 31 users are new modules, so an existing module has to reach them
    _write(repo, "src/other.py", "import " + ", ".join(f"user_{i}" for i in range(31)) + "\n")
    _commit(repo)
    assert gate.main(["--base", "main", "--no-gh", "--no-pytest"], cwd=repo) == 0
    out = capsys.readouterr().out
    assert "common: referenced from 31 files, too generic to list" in out
    assert "common: also used in" not in out      # callers summarises, it does not list 31 files


def test_a_body_only_change_still_lists_its_callers(gate, repo, capsys):
    _write(repo, "src/mod.py", "def old_fn():\n    return 2\n")     # the def line is unchanged
    _commit(repo)
    assert gate.main(["--base", "main", "--no-gh", "--no-pytest"], cwd=repo) == 0
    assert "[INFO] callers: old_fn: also used in src/other.py" in capsys.readouterr().out


def test_nested_test_files_are_in_scope_with_their_neighbour(gate, repo, capsys):
    _write(repo, "tests/decision/test_plane.py", "def test_plane():\n    assert True\n")
    _write(repo, "tests/wake/test_wake.py", "def test_wake():\n    assert True\n")
    _commit(repo, "nested tests")
    _write(repo, "tests/decision/test_plane.py", "def test_plane():\n    assert 2 > 1\n")
    _commit(repo)
    assert gate.main(["--base", "HEAD~1", "--no-gh", "--no-pytest"], cwd=repo) == 0
    out = capsys.readouterr().out
    # sorted order: tests/decision/test_plane.py, tests/test_a.py, ... so the next file is test_a
    assert "[INFO] test-scope: would run 2 file(s): tests/decision/test_plane.py, tests/test_a.py" in out
    assert "no test file changed" not in out


def test_uncommitted_changes_stop_the_gate_unless_allowed(gate, repo, capsys):
    """A committed violation plus an uncommitted fix would otherwise read as PASS."""
    _write(repo, "tests/test_b.py", "def test_ok():\n    targets = {'node'}\n" + BAD_URL_LINE + "\n")
    _commit(repo)
    _write(repo, "tests/test_b.py", "def test_ok():\n    assert True\n")        # the uncommitted "fix"
    assert gate.main(["--base", "main", "--no-gh", "--no-pytest"], cwd=repo) == 2
    err = capsys.readouterr().err
    assert "uncommitted changes" in err and "tests/test_b.py" in err
    assert gate.main(["--base", "main", "--no-gh", "--no-pytest", "--allow-dirty"], cwd=repo) == 0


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


def test_an_unreadable_pr_is_never_reported_as_clear(gate, monkeypatch):
    """A failed lookup used to leave empty lists, which printed PASS for threads and checks."""
    before = gate.Report()
    monkeypatch.setattr(gate, "pr_state", lambda cwd: {
        "number": 9, "head": "oldhead1", "threads": None, "failing": None, "pending": 0})
    gate.check_pr(Path("."), before, local_head="newhead2")
    assert [i["level"] for i in before.items] == ["INFO", "INFO"] and not before.failed
    assert all("NOT confirmed clear" in i["detail"] for i in before.items)
    assert not any(i["level"] == "PASS" for i in before.items)
    after = gate.Report()                                  # PR head is this commit: cannot confirm, so FAIL
    gate.check_pr(Path("."), after, local_head="oldhead1")
    assert [i["level"] for i in after.items] == ["FAIL", "FAIL"] and after.failed


def _fake_gh(gate, monkeypatch, graphql_rc=0, graphql_out="{}", checks_rc=0, checks_out="[]"):
    def fake_run(cmd, cwd, timeout=None):
        class P:
            returncode = 0
            stdout = ""
            stderr = ""
        p = P()
        text = " ".join(cmd)
        if "pr view" in text:
            p.stdout = json.dumps({"number": 9, "headRefOid": "abc"})
        elif "repo view" in text:
            p.stdout = "owner/name"
        elif "graphql" in text:
            p.returncode, p.stdout = graphql_rc, graphql_out
        elif "pr checks" in text:
            p.returncode, p.stdout = checks_rc, checks_out
        return p
    monkeypatch.setattr(gate, "run", fake_run)
    monkeypatch.setattr(gate.shutil, "which", lambda name: "/usr/bin/gh")


def test_pr_state_marks_failed_api_calls_as_unreadable(gate, monkeypatch):
    _fake_gh(gate, monkeypatch, graphql_rc=1, graphql_out="", checks_rc=1, checks_out="")
    state = gate.pr_state(Path("."))
    assert state["threads"] is None and state["failing"] is None
    _fake_gh(gate, monkeypatch, graphql_out="not json", checks_out="not json")
    state = gate.pr_state(Path("."))
    assert state["threads"] is None and state["failing"] is None
    ok_threads = json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": []}}}}})
    _fake_gh(gate, monkeypatch, graphql_out=ok_threads,
             checks_out=json.dumps([{"name": "CodeQL", "bucket": "fail"}, {"name": "py", "bucket": "pending"}]))
    state = gate.pr_state(Path("."))
    assert state["threads"] == [] and state["failing"] == ["CodeQL"] and state["pending"] == 1
    assert state["head"] == "abc"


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


# --- wiring, replacement and budget ---------------------------------------

def _day(days):
    return (date.today() + timedelta(days=days)).isoformat()


def _levels(report, check):
    return {i["detail"].split(" ")[0].rstrip(":"): i["level"]
            for i in report.items if i["check"] == check}


def test_the_video_compiler_fails_and_wired_modules_in_this_repo_pass(gate):
    """The audit's negative control, against the real tree rather than a copy of it.

    nougen_news_video_compiler.py is 1,694 lines whose only references are
    itself and its test. If somebody wires it up this test starts failing,
    which is the good kind of failure: pick the next orphan from the audit
    and make that the control.
    """
    root = Path(__file__).resolve().parents[1]
    compiler = "src/nougen_shards/nougen_news_video_compiler.py"
    if not (root / compiler).exists():
        pytest.skip("the compiler left the tree; pick the next orphan as the control")
    report = gate.Report()
    gate.check_wiring(root, [compiler,
                             "src/nougen_shards/cli.py",              # console script and callers
                             "src/nougen_shards/vault_unify.py",      # imported by the package
                             "src/nougen_shards/tenant_policy.py",    # imported by app.py
                             "tools/pre_push_gate.py"], "", report)   # this gate, a real script
    levels = _levels(report, "wiring")
    assert levels[compiler] == "FAIL"
    assert all(v == "PASS" for k, v in levels.items() if k != compiler), report.items
    detail = next(i["detail"] for i in report.items if i["level"] == "FAIL")
    assert "1694 lines" in detail and "library-only:" in detail and "owner=" in detail


def test_wiring_counts_real_entry_points_and_not_prose(gate, repo):
    new = []
    for name in ("imported", "relative_target", "lazy_export", "dynamic", "by_path",
                 "console", "scheduled", "via_tool", "orphan", "guard_only"):
        _write(repo, f"src/pkg/{name}.py", "def run():\n    return 1\n")
        new.append(f"src/pkg/{name}.py")
    _write(repo, "src/pkg/guard_only.py",
           'def run():\n    return 1\n\n\nif __name__ == "__main__":\n    run()\n')
    _write(repo, "src/pkg/__init__.py", '_EXPORTS = {"run": ("lazy_export", "run")}\n')
    _write(repo, "src/pkg/existing.py", '"""Mentions pkg.orphan and orphan.py in prose."""\n'
           "from . import relative_target\n\nVALUE = relative_target.run()\n")
    _write(repo, "src/other.py", "import importlib\nfrom pkg import imported\n\n"
           'A = importlib.import_module("pkg.dynamic")\n'
           'B = importlib.util.spec_from_file_location("bp", "src/pkg/by_path.py")\n'
           "VALUE = imported.run()\n")
    _write(repo, "pyproject.toml", '[project.scripts]\ndemo = "pkg.console:main"\n')
    _write(repo, ".github/workflows/nightly.yml", "jobs:\n  x:\n    steps:\n      - run: python -m pkg.scheduled\n")
    _write(repo, "tools/runner.py", "from pkg import via_tool\n\n\n"
           'if __name__ == "__main__":\n    via_tool.run()\n')
    _write(repo, "src/pkg2/__main__.py", "from . import helper\n\nhelper.run()\n")
    _write(repo, "src/pkg2/helper.py", "def run():\n    return 1\n")
    _write(repo, "src/pkg2/__init__.py", "")
    _write(repo, "tests/test_orphan.py", "from pkg import orphan\n\n\ndef test_o():\n    assert orphan.run()\n")
    _write(repo, "docs/orphan.md", "# pkg.orphan is wonderful and orphan.py exists\n")
    new += [".github/workflows/nightly.yml", "tools/runner.py",
            "src/pkg2/__main__.py", "src/pkg2/helper.py", "src/pkg2/__init__.py"]
    _commit(repo, "everything")

    report = gate.Report()
    gate.check_wiring(repo, new, "", report)
    levels = _levels(report, "wiring")
    # a new workflow counts, a tools script carries what it imports, and a
    # __main__.py carries its package
    for path in new:
        if path.endswith((".py",)) and "orphan" not in path and "guard_only" not in path \
                and not path.endswith("__init__.py"):
            assert levels[path] == "PASS", (path, report.items)
    assert levels["src/pkg/orphan.py"] == "FAIL"          # tests, docs and docstrings only
    assert levels["src/pkg/guard_only.py"] == "FAIL"      # three lines in src/ is not an entry point
    assert levels["src/pkg2/__init__.py"] in ("PASS", "INFO")


def test_new_modules_that_import_only_each_other_are_an_island(gate, repo):
    """The AMV shape: a renderer whose only caller is a converter nobody calls."""
    _write(repo, "src/pkg/renderer.py", "def render():\n    return 1\n")
    _write(repo, "src/pkg/converter.py", "from pkg import renderer\n\n\ndef convert():\n    return renderer.render()\n")
    _write(repo, "src/pkg/__init__.py", "")
    _write(repo, "tests/test_converter.py", "from pkg import converter\n\n\ndef test_c():\n    assert converter.convert()\n")
    _commit(repo, "island")
    report = gate.Report()
    gate.check_wiring(repo, ["src/pkg/renderer.py", "src/pkg/converter.py"], "", report)
    assert _levels(report, "wiring") == {"src/pkg/renderer.py": "FAIL",
                                          "src/pkg/converter.py": "FAIL"}
    # one real caller for the converter reaches the renderer through it
    _write(repo, "src/other.py", "from pkg import converter\n\nVALUE = converter.convert()\n")
    _commit(repo, "wire it")
    report = gate.Report()
    gate.check_wiring(repo, ["src/pkg/renderer.py", "src/pkg/converter.py"], "", report)
    assert set(_levels(report, "wiring").values()) == {"PASS"}


def test_a_library_only_waiver_needs_an_owner_and_a_real_review_date(gate, repo):
    _write(repo, "src/pkg/lib.py", "from pkg import inner\n\nVALUE = inner.run()\n")
    _write(repo, "src/pkg/inner.py", "def run():\n    return 1\n")
    _write(repo, "src/pkg/__init__.py", "")
    _commit(repo, "library")
    paths = ["src/pkg/lib.py", "src/pkg/inner.py"]

    def run(declarations):
        report = gate.Report()
        gate.check_wiring(repo, paths, declarations, report)
        return report

    ok = run(f"- library-only: src/pkg/lib.py owner=nou review={_day(60)}")
    # the waived library carries its own helper; one waiver per library, not per file
    assert set(_levels(ok, "wiring").values()) == {"PASS"}
    assert "owner nou" in " ".join(i["detail"] for i in ok.items)
    assert run(f"library-only: pkg.lib owner: nou review: {_day(30)}").failed is False
    for bad, why in [
            ("library-only: src/pkg/lib.py review=" + _day(60), "names no owner"),
            ("library-only: src/pkg/lib.py owner=nou", "no readable review date"),
            (f"library-only: src/pkg/lib.py owner=nou review={_day(-1)}", "already passed"),
            (f"library-only: src/pkg/lib.py owner=nou review={_day(3000)}", "more than 180 days"),
            (f"library-only: src/pkg/other.py owner=nou review={_day(60)}", "reachable from nothing")]:
        report = run(bad)
        assert report.failed and why in " ".join(i["detail"] for i in report.items), bad


def test_an_orphan_blocks_the_push_and_a_commit_or_pr_declaration_clears_it(gate, repo, capsys, tmp_path):
    _write(repo, "src/pkg/orphan.py", "def run():\n    return 1\n")
    _write(repo, "src/pkg/__init__.py", "")
    _write(repo, "tests/test_orphan.py", "def test_o():\n    assert True\n")
    _commit(repo, "add a compiler nobody calls")
    assert gate.main(["--base", "main", "--no-gh", "--no-pytest"], cwd=repo) == 1
    assert "[FAIL] wiring: src/pkg/orphan.py" in capsys.readouterr().out

    body = tmp_path / "body.md"
    body.write_text(f"Why this exists.\n\nlibrary-only: src/pkg/orphan.py owner=nou review={_day(45)}\n",
                    encoding="utf-8")
    assert gate.main(["--base", "main", "--no-gh", "--no-pytest",
                      "--pr-body-file", str(body)], cwd=repo) == 0
    _write(repo, "README.md", "note\n")
    _commit(repo, f"note\n\nlibrary-only: src/pkg/orphan.py owner=nou review={_day(45)}")
    assert gate.main(["--base", "main", "--no-gh", "--no-pytest"], cwd=repo) == 0


def test_elevated_code_says_what_it_replaces_and_when_the_old_path_dies(gate, repo):
    _write(repo, "src/pkg/foo.py", "def run():\n    return 1\n")
    _write(repo, "src/pkg/foo_elevated.py", "def run():\n    return 2\n")
    _commit(repo, "elevated")
    path = "src/pkg/foo_elevated.py"

    def run(declarations="", deleted=(), branch="", title="", paths=None):
        report = gate.Report()
        gate.check_replacement(repo, paths or [path], deleted, declarations, report,
                               branch=branch, title=title)
        return report

    assert run().failed and "dies=" in run().items[0]["detail"]
    assert not run(f"replaces: {path} -> src/pkg/foo.py dies={_day(90)}").failed
    assert run(f"replaces: {path} -> src/pkg/foo.py").failed                 # no death date
    assert run(f"replaces: {path} -> src/pkg/foo.py dies={_day(4000)}").failed
    assert run(f"replaces: {path} -> src/pkg/typo.py dies={_day(90)}").failed
    # deleting the old path in the same branch is the death date
    assert not run(f"replaces: {path} -> src/pkg/foo.py", deleted=["src/pkg/foo.py"]).failed
    assert not run(f"replaces: {path} -> nothing, because the donor had no counterpart here").failed
    assert run(f"replaces: {path} -> nothing").failed                        # a reason, not a shrug
    # plain "new" in a title must not fire, or lanes learn to ignore the gate
    plain = ["src/pkg/plain.py"]
    assert run(title="Add a new flag and a new test", paths=plain).items == []
    assert run(branch="feat/rewrite-recall", paths=plain).failed
    assert run(paths=["src/pkg/news.py", "src/pkg/renewal.py"]).items == []


def test_budget_counts_by_kind_and_blocks_only_dumps_and_generatorless_output(gate, repo):
    assert gate.file_kind("src/a.py") == "code" and gate.file_kind("tests/test_a.py") == "tests"
    assert gate.file_kind("tests/fixtures/x.json") == "data" and gate.file_kind("docs/a.md") == "docs"
    assert gate.file_kind("uv.lock") == "other" and gate.file_kind("package-lock.json") == "other"

    def run(numstat, new=(), declarations=""):
        report = gate.Report()
        gate.check_budget(repo, numstat, list(new), declarations, report)
        return report

    # tests and docs growing alongside code is not taxed, and no ratio is computed
    healthy = run([(300, 0, "src/a.py"), (900, 0, "tests/test_a.py"), (200, 0, "docs/a.md")])
    assert not healthy.failed and "code +300/-0" in healthy.items[0]["detail"]
    assert "tests +900/-0" in healthy.items[0]["detail"]
    growth = run([(1694, 0, "src/compiler.py")])
    assert not growth.failed and any(i["level"] == "WARN" for i in growth.items)
    assert not any(i["level"] == "WARN" for i in run([(1694, 400, "src/compiler.py")]).items)

    corpus = [(600, 0, "evals/bench/q1.json"), (600, 0, "evals/bench/q2.json"),
              (600, 0, "evals/bench/source.txt")]
    assert run(corpus).failed                                                # many small files still add up
    assert not run(corpus, declarations="data: evals/bench source=arxiv because the bench is pinned").failed
    assert not run([(900, 0, "evals/bench/q1.json")]).failed                 # a fixture, not a dump
    assert not run([(9000, 9000, "uv.lock")]).failed                         # a dependency bump

    _write(repo, "tools/manifest.json", '{"note": "generated by tools/gen_manifest.py"}\n')
    _write(repo, "tools/other_manifest.json", "# @generated\n{}\n")
    _commit(repo, "manifests")
    both = ["tools/manifest.json", "tools/other_manifest.json"]
    assert run([(1, 0, p) for p in both], new=both).failed                   # no generator in the tree
    _write(repo, "tools/gen_manifest.py", "def main():\n    return 1\n")
    _commit(repo, "generator")
    # the header naming a generator that now exists is enough for the first file
    assert not run([(1, 0, both[0])], new=[both[0]]).failed
    assert not run([(1, 0, both[1])], new=[both[1]],
                   declarations=f"generated: {both[1]} generator=tools/gen_manifest.py").failed
    assert run([(1, 0, both[1])], new=[both[1]],
               declarations=f"generated: {both[1]} generator=tools/missing.py").failed
