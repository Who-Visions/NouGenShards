"""Consistent hot backup, restore-test and retention for the shard vault.

Stdlib only, so a copy of this single file can run under any python3 (the
launchd job runs ``~/.nougen/bin/shard_backup.py``).

* Copies use sqlite3's online backup API (``Connection.backup``), which is
  safe with WAL and live writers. Raw files are never copied and the source
  databases are opened read-only: no checkpoint, no write.
* Covers ``nougen_shards_<n>.db`` and ``history.db``. ``secrets/shards_secrets.db``
  is deliberately excluded (it lives in a subfolder and is never matched).
* Each backup directory carries ``manifest.json`` (size, sha256, row counts,
  schema version per DB). The manifest ``tool`` marker is what retention uses
  to recognise directories this tool created; nothing else is ever deleted.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

MARKER = "nougen-shard-backup"
MANIFEST = "manifest.json"
DB_PATTERN = re.compile(r"^(nougen_shards_\d+|history)\.db$")
DIR_PATTERN = re.compile(r"^\d{8}-\d{4}$")
DEFAULT_KEEP = 7
FTS_QUERY = "the OR and OR of OR to"
_FTS_SHADOW = ("_data", "_idx", "_content", "_docsize", "_config")


class BackupError(RuntimeError):
    """A backup or verify step failed; the message is the operator report."""


class VerifyError(BackupError):
    """The fresh copy failed its restore test; older backups were left alone."""


def _private(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:  # filesystems without POSIX modes (exFAT etc.)
        pass


def default_vault() -> Path:
    env = os.environ.get("NOUGEN_VAULT_DIR")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".nougen" / "shards"


def default_dest_root() -> Path:
    return Path.home() / ".nougen" / "backups" / "shards"


def discover_dbs(vault: Path) -> List[Path]:
    """Top-level grid DBs and history.db only (no subfolders, no secrets)."""
    found = [p for p in vault.iterdir() if p.is_file() and DB_PATTERN.match(p.name)]
    return sorted(found, key=lambda p: (p.name == "history.db", [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", p.name)]))


def _ro(path: Path, immutable: bool = False) -> sqlite3.Connection:
    flags = "mode=ro&immutable=1" if immutable else "mode=ro"
    return sqlite3.connect(f"file:{path}?{flags}", uri=True, timeout=60)


def _tables(conn: sqlite3.Connection) -> List[str]:
    rows = conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table'").fetchall()
    virtual = [n for n, sql in rows if sql and sql.upper().startswith("CREATE VIRTUAL")]
    shadows = {v + s for v in virtual for s in _FTS_SHADOW}
    return sorted(n for n, _ in rows if not n.startswith("sqlite_") and n not in shadows)


def row_counts(conn: sqlite3.Connection) -> Dict[str, int]:
    return {t: conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in _tables(conn)}


def schema_info(conn: sqlite3.Connection) -> dict:
    sqls = [r[0] or "" for r in conn.execute(
        "SELECT sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name")]
    return {
        "user_version": conn.execute("PRAGMA user_version").fetchone()[0],
        "schema_hash": hashlib.sha256("\n".join(sqls).encode()).hexdigest()[:16],
    }


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def needed_bytes(dbs: List[Path]) -> int:
    total = 0
    for db in dbs:
        for suffix in ("", "-wal"):
            p = Path(str(db) + suffix)
            if p.exists():
                total += p.stat().st_size
    return total


VOLUMES_ROOT = Path("/Volumes")


def require_mounted(dest_root: Path, volumes_root: Optional[Path] = None) -> None:
    """A destination under /Volumes/<name> needs <name> to be a real mount.

    An unmounted external disk leaves a plain (or absent) directory behind;
    creating the backup tree there would silently fill the internal disk.
    """
    root = volumes_root or VOLUMES_ROOT
    try:
        rel = Path(os.path.abspath(dest_root)).relative_to(root)
    except ValueError:
        return
    if not rel.parts:
        raise BackupError(f"destination {dest_root} is the volumes root itself")
    volume = root / rel.parts[0]
    if not os.path.ismount(volume):
        raise BackupError(
            f"volume {volume} is not mounted; refusing to write {dest_root} "
            f"(no fallback to the internal disk)")


def check_disk(dest_root: Path, needed: int, free_override: Optional[int] = None) -> int:
    probe = dest_root
    while not probe.exists():
        probe = probe.parent
    free = free_override if free_override is not None else shutil.disk_usage(probe).free
    if free < 2 * needed:
        raise BackupError(
            f"insufficient disk: {free} bytes free at {probe}, need >= 2x {needed} "
            f"({2 * needed}); nothing was copied")
    return free


def backup_one(src_path: Path, dst_path: Path) -> None:
    src = _ro(src_path)
    dst = sqlite3.connect(str(dst_path))
    try:
        src.backup(dst)  # single step: one read snapshot, never restarts under writers
        mode = dst.execute("PRAGMA journal_mode=DELETE").fetchone()[0]  # self-contained file, stable sha256
        dst.commit()
    finally:
        dst.close()
        src.close()
    if mode != "delete":
        raise BackupError(f"{dst_path.name} is still in {mode} mode")
    _drop_sidecars(dst_path)


def _drop_sidecars(dst_path: Path) -> None:
    """Remove the empty -wal/-shm Apple's SQLite keeps after leaving WAL mode.

    /usr/bin/python3, which the nightly job runs, always leaves them. A -wal with
    bytes in it could hold rows the copy lacks, so that still fails the backup.
    """
    wal, shm = (Path(str(dst_path) + ext) for ext in ("-wal", "-shm"))
    if wal.exists() and wal.stat().st_size:
        raise BackupError(f"stray {wal.name} beside {dst_path.name}")
    for side in (wal, shm):
        side.unlink(missing_ok=True)


def run_backup(vault: Path, dest_root: Path, keep: int = DEFAULT_KEEP,
               now: Optional[datetime] = None, free_override: Optional[int] = None,
               log=print, verify_after: bool = False) -> Path:
    """Copy -> (optional) verify -> prune. Prune only runs after success.

    Everything is created owner-only (0700 dirs, 0600 files) whatever the umask.
    """
    old_umask = os.umask(0o077)
    try:
        return _run_backup(vault, dest_root, keep, now, free_override, log, verify_after)
    finally:
        os.umask(old_umask)


def _run_backup(vault, dest_root, keep, now, free_override, log, verify_after) -> Path:
    dbs = discover_dbs(vault)
    if not dbs:
        raise BackupError(f"no shard databases found in {vault}")
    need = needed_bytes(dbs)
    require_mounted(dest_root)
    created_root = not dest_root.exists()
    dest_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if created_root:
        _private(dest_root, 0o700)
    check_disk(dest_root, need, free_override)
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M")
    final = dest_root / stamp
    if final.exists():
        raise BackupError(f"{final} already exists; refusing to overwrite")
    tmp = dest_root / f".{stamp}.partial"
    if tmp.exists():
        raise BackupError(f"{tmp} exists from an interrupted run; inspect it first")
    tmp.mkdir(mode=0o700)
    _private(tmp, 0o700)
    started = time.time()
    entries = []
    try:
        for db in dbs:
            t0 = time.time()
            dst = tmp / db.name
            backup_one(db, dst)
            _private(dst, 0o600)
            conn = _ro(dst, immutable=True)
            try:
                counts, schema = row_counts(conn), schema_info(conn)
            finally:
                conn.close()
            entries.append({
                "name": db.name, "bytes": dst.stat().st_size, "sha256": sha256_file(dst),
                "row_counts": counts, **schema, "seconds": round(time.time() - t0, 1)})
            log(f"  copied {db.name}: {entries[-1]['bytes']} bytes, {sum(counts.values())} rows")
        manifest = {
            "tool": MARKER, "version": 1, "created": datetime.now().astimezone().isoformat(timespec="seconds"),
            "source_vault": str(vault), "total_bytes": sum(e["bytes"] for e in entries),
            "duration_seconds": round(time.time() - started, 1),
            "excluded": ["secrets/shards_secrets.db (never backed up by this tool)"],
            "databases": entries}
        (tmp / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n")
        _private(tmp / MANIFEST, 0o600)
        os.rename(tmp, final)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)  # only the partial dir this run just created
        raise
    if verify_after:
        fails = verify(final, log=log)
        if fails:
            # Park the bad copy under a name retention never matches, keep every older backup.
            bad = dest_root / f"{stamp}.failed-verify"
            if not bad.exists():
                os.rename(final, bad)
            raise VerifyError("verify failed, older backups kept: " + "; ".join(fails))
        log("  verify ok (quick_check)")
    pruned = prune(dest_root, keep)
    for p in pruned:
        log(f"  retention removed {p.name}")
    return final


def list_backups(dest_root: Path) -> List[Path]:
    """Directories this tool created (name pattern AND manifest marker), oldest first."""
    out = []
    if not dest_root.is_dir():
        return out
    for p in sorted(dest_root.iterdir()):
        if p.is_dir() and DIR_PATTERN.match(p.name) and (p / MANIFEST).is_file():
            try:
                if json.loads((p / MANIFEST).read_text()).get("tool") == MARKER:
                    out.append(p)
            except (OSError, ValueError):
                continue
    return out


def prune(dest_root: Path, keep: int) -> List[Path]:
    if keep < 1:
        raise BackupError("--keep must be >= 1")
    mine = list_backups(dest_root)
    doomed = mine[:-keep] if len(mine) > keep else []
    for p in doomed:
        shutil.rmtree(p)
    return doomed


def verify(backup_dir: Path, full: bool = False, log=print) -> List[str]:
    """Return a list of failures (empty means the restore test passed)."""
    failures: List[str] = []
    mpath = backup_dir / MANIFEST
    if not mpath.is_file():
        return [f"no {MANIFEST} in {backup_dir}"]
    manifest = json.loads(mpath.read_text())
    if manifest.get("tool") != MARKER:
        return [f"{MANIFEST} is not a {MARKER} manifest"]
    pragma = "integrity_check" if full else "quick_check"
    fts_done = False
    for entry in manifest["databases"]:
        name, path = entry["name"], backup_dir / entry["name"]
        if not path.is_file():
            failures.append(f"{name}: missing")
            continue
        if path.stat().st_size != entry["bytes"]:
            failures.append(f"{name}: size {path.stat().st_size} != manifest {entry['bytes']}")
        conn = _ro(path, immutable=True)
        try:
            res = [r[0] for r in conn.execute(f"PRAGMA {pragma}").fetchall()]
            if res != ["ok"]:
                failures.append(f"{name}: {pragma} -> {res[:3]}")
            counts = row_counts(conn)
            if counts != entry["row_counts"]:
                failures.append(f"{name}: row counts {counts} != manifest {entry['row_counts']}")
            if not fts_done and "shards_fts" in _all_names(conn):
                try:
                    hits = conn.execute(
                        "SELECT count(*) FROM (SELECT rowid FROM shards_fts WHERE shards_fts MATCH ? LIMIT 5)",
                        (FTS_QUERY,)).fetchone()[0]
                    log(f"  fts query on {name}: {hits} hit(s)")
                    fts_done = True
                except sqlite3.Error as exc:
                    failures.append(f"{name}: fts query failed: {exc}")
                    fts_done = True
        except sqlite3.Error as exc:
            failures.append(f"{name}: {exc}")
        finally:
            conn.close()
        if sha256_file(path) != entry["sha256"]:
            failures.append(f"{name}: sha256 mismatch")
        log(f"  {name}: {pragma} checked")
    if not fts_done:
        failures.append("no copy with a shards_fts table to run the keyword query on")
    return failures


def _all_names(conn: sqlite3.Connection) -> set:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="nougen backup", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd")
    pr = sub.add_parser("run", help="take a backup (default)")
    for p in (ap, pr):
        p.add_argument("--vault", type=Path, default=None, help="vault dir (default: resolved vault)")
        p.add_argument("--dest", type=Path, default=None, help="backup root (default ~/.nougen/backups/shards)")
        p.add_argument("--keep", type=int, default=DEFAULT_KEEP, help="newest N backups to keep")
        p.add_argument("--verify", action="store_true", help="run a quick verify after the backup")
    pv = sub.add_parser("verify", help="restore-test a backup dir (default: newest)")
    pv.add_argument("dir", nargs="?", type=Path)
    pv.add_argument("--dest", type=Path, default=None)
    pv.add_argument("--full", action="store_true", help="integrity_check instead of quick_check")
    pl = sub.add_parser("list", help="list backups this tool created")
    pl.add_argument("--dest", type=Path, default=None)
    args = ap.parse_args(argv)
    cmd = args.cmd or "run"
    try:
        if cmd == "run":
            vault = (args.vault or default_vault()).expanduser()
            dest = (args.dest or default_dest_root()).expanduser()
            t0 = time.time()
            out = run_backup(vault, dest, keep=args.keep, verify_after=args.verify)
            m = json.loads((out / MANIFEST).read_text())
            print(f"backup ok: {out} ({m['total_bytes']} bytes, {time.time() - t0:.1f}s)")
            print("note: secrets/shards_secrets.db is excluded from this backup")
            return 0
        if cmd == "list":
            for p in list_backups((args.dest or default_dest_root()).expanduser()):
                print(p)
            return 0
        target = args.dir
        if target is None:
            mine = list_backups((args.dest or default_dest_root()).expanduser())
            if not mine:
                raise BackupError("no backups found to verify")
            target = mine[-1]
        t0 = time.time()
        fails = verify(target.expanduser(), full=args.full)
        if fails:
            print("VERIFY FAILED:\n  " + "\n  ".join(fails), file=sys.stderr)
            return 2
        print(f"verify ok: {target} ({'integrity_check' if args.full else 'quick_check'}, {time.time() - t0:.1f}s)")
        return 0
    except VerifyError as exc:
        print(f"VERIFY FAILED: {exc}", file=sys.stderr)
        return 2
    except BackupError as exc:
        print(f"backup error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
