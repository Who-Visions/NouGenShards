import subprocess

import pytest

from nougen_shards import review_context as rc


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
                           "-c", "commit.gpgsign=false", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    (tmp_path / "lib.py").write_text(
        "import os\n\n\ndef price(n):\n    base = 2\n    # note\n    return n * base\n\n\ndef other():\n    return 1\n", encoding="utf-8")
    (tmp_path / "shop.py").write_text("from lib import price\n\n\ndef total(x):\n    return price(x) + 1\n", encoding="utf-8")
    (tmp_path / ".env").write_text("TOKEN=old\n", encoding="utf-8")
    git(tmp_path, "add", "-f", ".")
    git(tmp_path, "commit", "-qm", "one")
    base = git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "lib.py").write_text(
        "import os\n\n\ndef price(n):\n    base = 3\n    # note\n    return n * base\n\n\ndef other():\n    return 1\n", encoding="utf-8")
    (tmp_path / ".env").write_text("TOKEN=hunter2\n", encoding="utf-8")
    git(tmp_path, "commit", "-qam", "two")
    return tmp_path, base, git(tmp_path, "rev-parse", "HEAD")


def test_shows_whole_changed_function_and_its_caller_only(repo):
    path, base, sha = repo
    ev = rc.build(str(path), sha, git(path, "diff", base, sha))
    assert "return n * base" in ev.text and "shop.py:5:    return price(x) + 1" in ev.text
    assert "def other" not in ev.text
    assert (ev.blocks, ev.callers) == (1, 1)


def test_secret_files_are_named_but_never_read(repo):
    path, base, sha = repo
    ev = rc.build(str(path), sha, git(path, "diff", base, sha))
    assert "hunter2" not in ev.text and any(".env" in d for d in ev.dropped)


def test_what_does_not_fit_is_listed(repo):
    path, base, sha = repo
    ev = rc.build(str(path), sha, git(path, "diff", base, sha), budget=10)
    assert ev.blocks == 0 and "NOT INCLUDED" in ev.text and any(d.startswith("lib.py") for d in ev.dropped)


def test_reads_the_commit_not_the_working_tree(repo):
    path, base, sha = repo
    (path / "lib.py").write_text("broken", encoding="utf-8")
    assert "base = 3" in rc.build(str(path), sha, git(path, "diff", base, sha)).text


def test_all_new_code_is_left_to_the_diff(repo):
    path, _, base = repo
    (path / "fresh.py").write_text("def total_new():\n    return 1\n", encoding="utf-8")
    (path / "shop.py").write_text("from fresh import total_new\nprint(total_new())\n", encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-qm", "three")
    sha = git(path, "rev-parse", "HEAD")
    ev = rc.build(str(path), sha, git(path, "diff", base, sha, "--", "fresh.py"))
    assert (ev.blocks, ev.callers, ev.dropped) == (0, 1, [])


def test_changed_lines_counts_removals_and_ignores_header_lookalikes():
    diff = ("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,3 +1,3 @@\n one\n-two\n+++ plus\n three\n"
            "@@ -9,2 +9,0 @@\n-x\n-y\ndiff --git a/b.py b/b.py\n--- a/b.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-gone\n")
    assert rc.changed_lines(diff) == {"a.py": {2, 9}}


def test_unparseable_python_falls_back_to_a_window():
    ranges, names = rc.enclosing("def broken(:\n" + "x\n" * 50, {25}, 3, 100)
    assert ranges == [(22, 28)] and names == set()


def test_cli_refuses_an_unknown_commit(repo, capsys):
    assert rc.main(["nope", "--repo", str(repo[0])]) == 2
    assert "cannot diff" in capsys.readouterr().err
