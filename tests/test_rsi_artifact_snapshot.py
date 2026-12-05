from __future__ import annotations

import os
import stat

import pytest
from pathlib import Path
from nougen_shards.rsi_artifact_snapshot import (
    SnapshotMutated,
    SnapshotRefused,
    evaluator_readonly_snapshot,
    compute_tree_digest,
)

posix_only = pytest.mark.skipif(os.name != "posix", reason="symlink/FIFO semantics tested on POSIX")


def test_evaluator_readonly_snapshot_locks_permissions(tmp_path: Path):
    src = tmp_path / "candidate_src"
    src.mkdir()
    f1 = src / "solver.py"
    f1.write_text("def solve(): return 42")

    orig_digest = compute_tree_digest(src)

    with evaluator_readonly_snapshot(src) as (snap, snap_digest):
        assert snap_digest == orig_digest
        snap_file = snap / "solver.py"
        assert snap_file.read_text() == "def solve(): return 42"

        # Verify read-only enforcement: attempting to overwrite must raise PermissionError
        with pytest.raises(PermissionError):
            snap_file.write_text("def solve(): return 0")


def test_evaluator_snapshot_prevents_toctou_mutation(tmp_path: Path):
    src = tmp_path / "candidate_src"
    src.mkdir()
    f1 = src / "solver.py"
    f1.write_text("def solve(): return 100")

    with evaluator_readonly_snapshot(src) as (snap, snap_digest):
        # Even if candidate alters original source directory after copy:
        f1.write_text("def solve(): return 666")

        # Snapshot remains untampered and matches post-copy digest
        snap_file = snap / "solver.py"
        assert snap_file.read_text() == "def solve(): return 100"
        assert compute_tree_digest(snap) == snap_digest


@posix_only
def test_symlink_is_refused_and_outside_bytes_never_enter_the_snapshot(tmp_path: Path):
    outside = tmp_path / "outside"; outside.mkdir()
    (outside / "secret.txt").write_text("SECRET")
    cand = tmp_path / "cand"; cand.mkdir()
    (cand / "innocent.py").symlink_to(outside / "secret.txt")
    with pytest.raises(SnapshotRefused):
        with evaluator_readonly_snapshot(cand):
            pytest.fail("snapshot must not be handed to the evaluator")


@posix_only
def test_hardlinked_file_is_refused(tmp_path: Path):
    outside = tmp_path / "shared.txt"; outside.write_text("SHARED")
    cand = tmp_path / "cand"; cand.mkdir()
    os.link(outside, cand / "linked.py")
    with pytest.raises(SnapshotRefused):
        with evaluator_readonly_snapshot(cand):
            pytest.fail("snapshot must not be handed to the evaluator")


@posix_only
def test_fifo_is_refused_without_hanging(tmp_path: Path):
    cand = tmp_path / "cand"; cand.mkdir()
    os.mkfifo(cand / "pipe")
    with pytest.raises(SnapshotRefused):
        with evaluator_readonly_snapshot(cand):
            pytest.fail("snapshot must not be handed to the evaluator")


@posix_only
def test_unrestored_mutation_during_evaluation_is_detected(tmp_path: Path):
    cand = tmp_path / "cand"; cand.mkdir()
    (cand / "a.py").write_text("GOOD")
    with pytest.raises(SnapshotMutated):
        with evaluator_readonly_snapshot(cand) as (snap, _digest):
            f = snap / "a.py"
            f.chmod(stat.S_IRUSR | stat.S_IWUSR)    # read-only is advisory for the same uid
            f.write_text("EVIL")


@posix_only
@pytest.mark.xfail(strict=True, reason="residual: same-uid mutate-and-restore inside the snapshot is not detected")
def test_mutate_and_restore_is_detected(tmp_path: Path):
    cand = tmp_path / "cand"; cand.mkdir()
    (cand / "a.py").write_text("GOOD")
    with pytest.raises(SnapshotMutated):
        with evaluator_readonly_snapshot(cand) as (snap, _digest):
            f = snap / "a.py"
            f.chmod(stat.S_IRUSR | stat.S_IWUSR)
            f.write_text("EVIL")                     # evaluator-side reader sees EVIL here
            f.write_text("GOOD")                     # restored before the final hash


@posix_only
def test_dir_swapped_for_symlink_between_scan_and_open_is_refused(tmp_path: Path, monkeypatch):
    """The Blade-reproduced race: child dir replaced by a link to an outside dir right before descent."""
    src = tmp_path / "src"
    (src / "child").mkdir(parents=True)
    (src / "child" / "ok.txt").write_text("ok")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "SENTINEL.txt").write_text("secret")

    real_open = os.open
    swapped = []

    def swapping_open(path, flags, *args, **kwargs):
        if path == "child" and not swapped:
            swapped.append(True)
            (src / "child" / "ok.txt").unlink()
            (src / "child").rmdir()
            (src / "child").symlink_to(outside, target_is_directory=True)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swapping_open)
    with pytest.raises(SnapshotRefused):
        with evaluator_readonly_snapshot(src):
            pytest.fail("snapshot must not be handed out")
    assert swapped



@posix_only
def test_regular_file_replaced_between_scan_and_open_is_refused(tmp_path: Path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    (src / "f.txt").write_text("original")
    real_open = os.open
    swapped = []

    def swapping_open(path, flags, *args, **kwargs):
        if path == "f.txt" and not swapped:
            swapped.append(True)
            (src / "f.txt").rename(src / "moved.txt")
            (src / "f.txt").write_text("replacement")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swapping_open)
    with pytest.raises(SnapshotRefused, match="replaced"):
        with evaluator_readonly_snapshot(src):
            pytest.fail("snapshot must not be handed out")
    assert swapped
