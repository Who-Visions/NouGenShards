"""Immutable, read-only filesystem snapshotting for RSI artifact evaluation.

Mitigates TOCTOU (CWE-367) attacks where candidate workspaces alter code
between reservation and scoring. Creates an evaluator-owned directory copy,
computes deterministic SHA-256 tree hashes post-copy, strips write permissions
before handing the root to the evaluator, and re-hashes the snapshot afterwards.

Symlinks, hardlinked files and special files (FIFO, device, socket) are refused, never
followed (CWE-59). Read-only permissions only stop accidents: code running as the same uid
can chmod and write. The post-evaluation re-hash detects an unrestored mutation; a
mutate-and-restore by same-uid code is NOT detected (needs a separate uid or a read-only
mount), and on POSIX descent holds directory fds (O_NOFOLLOW), so a swap to a symlink after the scan is
refused; the non-POSIX fallback keeps the path-based descent race (Windows needs held-handle
CreateFileW, not done here).
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Tuple


class SnapshotRefused(ValueError):
    """The source tree holds a symlink, hardlinked file or special file."""


class SnapshotMutated(RuntimeError):
    """The snapshot changed while the evaluator held it."""


# O_NONBLOCK keeps a FIFO swapped in after the scan from hanging open(); O_NOFOLLOW is POSIX-only.
_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)


_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_HAS_DIR_FD = os.open in os.supports_dir_fd and os.scandir in os.supports_fd and hasattr(os, "O_NOFOLLOW")


def _write_regular(fd: int, label: str, target: Path, scanned: os.stat_result) -> None:
    try:
        fst = os.fstat(fd)
        if (fst.st_dev, fst.st_ino) != (scanned.st_dev, scanned.st_ino):
            raise SnapshotRefused(f"{label}: file replaced after scan")
        if not stat.S_ISREG(fst.st_mode) or fst.st_nlink > 1:
            raise SnapshotRefused(f"{label}: not a plain single-link file")
        with os.fdopen(fd, "rb", closefd=False) as fh:
            data = fh.read()
    finally:
        os.close(fd)
    target.write_bytes(data)
    target.chmod(stat.S_IMODE(fst.st_mode))


def _copy_dir_fd(dir_fd: int, label: str, dst: Path) -> None:
    """Descend by held directory fd: a name swapped for a symlink after the scan fails O_NOFOLLOW."""
    dst.mkdir(mode=0o700)
    with os.scandir(dir_fd) as it:
        entries = sorted(it, key=lambda e: e.name)
    for entry in entries:
        st = entry.stat(follow_symlinks=False)
        target = dst / entry.name
        child = f"{label}/{entry.name}"
        if stat.S_ISDIR(st.st_mode):
            try:
                sub = os.open(entry.name, _DIR_FLAGS, dir_fd=dir_fd)
            except OSError as exc:  # ELOOP/ENOTDIR: swapped after the scan
                raise SnapshotRefused(f"{child}: {exc.strerror}") from exc
            try:
                sst = os.fstat(sub)
                if (sst.st_dev, sst.st_ino) != (st.st_dev, st.st_ino):
                    raise SnapshotRefused(f"{child}: directory replaced during copy")
                _copy_dir_fd(sub, child, target)
            finally:
                os.close(sub)
        elif stat.S_ISREG(st.st_mode):
            try:
                fd = os.open(entry.name, _OPEN_FLAGS, dir_fd=dir_fd)
            except OSError as exc:
                raise SnapshotRefused(f"{child}: {exc.strerror}") from exc
            _write_regular(fd, child, target, st)
        else:
            raise SnapshotRefused(f"{child}: symlink or special file")


def _copy_tree_strict(src: Path, dst: Path) -> None:
    if _HAS_DIR_FD:
        try:
            root_fd = os.open(src, _DIR_FLAGS)
        except OSError as exc:
            raise SnapshotRefused(f"{src}: {exc.strerror}") from exc
        try:
            _copy_dir_fd(root_fd, str(src), dst)
        finally:
            os.close(root_fd)
        return
    dst.mkdir(mode=0o700)
    for entry in sorted(os.scandir(src), key=lambda e: e.name):
        st = entry.stat(follow_symlinks=False)
        target = dst / entry.name
        if stat.S_ISDIR(st.st_mode):
            _copy_tree_strict(Path(entry.path), target)
        elif stat.S_ISREG(st.st_mode):
            try:
                fd = os.open(entry.path, _OPEN_FLAGS)
            except OSError as exc:  # ELOOP: swapped for a symlink after the scan
                raise SnapshotRefused(f"{entry.path}: {exc.strerror}") from exc
            _write_regular(fd, entry.path, target, st)
        else:
            raise SnapshotRefused(f"{entry.path}: symlink or special file")


def compute_tree_digest(root_path: Path) -> str:
    """Computes a deterministic digest of all files and relative paths in root."""
    entries = []
    for p in sorted(root_path.rglob("*")):
        if p.is_file() and not p.is_symlink():
            rel = p.relative_to(root_path).as_posix()
            data = p.read_bytes()
            fhash = hashlib.sha256(data).hexdigest()
            entries.append(f"{rel}:{len(data)}:{fhash}")
    blob = "\n".join(entries).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def make_tree_readonly(root_path: Path) -> None:
    """Recursively removes write permissions from files and directories."""
    for p in root_path.rglob("*"):
        mode = p.stat().st_mode
        if p.is_file():
            p.chmod(mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)
        elif p.is_dir():
            p.chmod(mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)


def restore_tree_writable(root_path: Path) -> None:
    """Restores user write permissions to allow cleanup."""
    for p in root_path.rglob("*"):
        mode = p.stat().st_mode
        p.chmod(mode | stat.S_IWUSR)


@contextmanager
def evaluator_readonly_snapshot(source_root: str | Path) -> Iterator[Tuple[Path, str]]:
    """Copies source_root into an isolated evaluator-owned directory, locks permissions,
    and yields (snapshot_path, post_copy_digest). Cleans up safely on exit.
    """
    src = Path(source_root).resolve()
    if not src.exists() or not src.is_dir():
        raise ValueError(f"Source directory does not exist: {src}")

    tmp_dir = tempfile.mkdtemp(prefix="rsi_snapshot_")
    snap_path = Path(tmp_dir) / "eval_root"

    try:
        _copy_tree_strict(src, snap_path)
        digest = compute_tree_digest(snap_path)
        make_tree_readonly(snap_path)
        yield snap_path, digest
        if compute_tree_digest(snap_path) != digest:
            raise SnapshotMutated("snapshot changed during evaluation")
    finally:
        restore_tree_writable(snap_path)
        shutil.rmtree(tmp_dir, ignore_errors=True)
