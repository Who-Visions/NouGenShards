"""Self-repair for the Keymaker store: seal, check, snapshot, restore.

One pass (`heal`) does, in this order:

1. Permissions: the store folder is 0700, its files 0600 (POSIX).
2. Reader copies: every `--reader` checkout must understand `enc1:` rows. An old
   copy does not fail on one, it returns the ciphertext as if it were the secret.
   An outdated copy is replaced from the running package, but only when git says
   the file has no local edits. While any reader is outdated, nothing is sealed.
3. Store file: missing, or proven damaged by SQLite's own check -> newest good
   snapshot. The report then says that values saved after that snapshot may be
   gone. Any other read error (a drive that dropped, too many open files) proves
   nothing: the pass stops there, restores nothing, and reports it.
4. Encryption key: missing or damaged -> the escrowed copy that is proven to open
   the rows. A new key is never minted over rows that need the old one. Rows left
   on an older escrowed key are moved to the current one. A key file that cannot
   be read just now is not replaced, and a damaged one is kept before it is.
5. Rows: an unreadable `enc1:` row is restored from the newest snapshot that can
   still open it.
6. Sealing: plaintext rows are encrypted, each one decrypted again and compared
   before it is written, all in one transaction, then the file is rebuilt so no
   plaintext remains in its free pages or its write-ahead log. A program with
   the store open can prevent that cleanup; it is then reported and tried again
   on every pass until it succeeds.
7. Snapshot: kept only from a healthy store with no plaintext rows.

Reports carry counts and key names, never values. Sealing protects a copied or
leaked store file. The key lives beside the store so that background jobs can
read it, so a program running as the same user can still read secrets.

    nougen auth heal --check
    python -m nougen_shards.keymaker_heal --reader ~/src/checkout --state heal.json
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from nougen_shards import keymaker as km

KEEP_SNAPSHOTS = 7
LOCK_STALE_S = 600
READER_FILE = Path("src/nougen_shards/keymaker.py")
#: Present only in versions that can open an enc1 row.
READER_MARK = "def _local_decrypt("
KEY_NAME = ".vault_enc_key"
ENC = "enc1:"
SQLITE_CORRUPT = 11  # low byte of every "the contents are bad" result code


class Busy(RuntimeError):
    """Another heal pass holds the lock."""


class Unreadable(RuntimeError):
    """A file could not be read just now, which does not prove it is damaged."""


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _connect(path: Path, write: bool = False) -> sqlite3.Connection:
    mode = "rw" if write else "ro"
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True, timeout=10)


def _rows(path: Path) -> list:
    with closing(_connect(path)) as conn:
        return conn.execute("SELECT id, secret_key, secret_value FROM secrets").fetchall()


def _proves_damage(exc: sqlite3.Error) -> bool:
    """True only for errors about the file's contents, never for a failed read."""
    text = str(exc)
    return "malformed" in text or "file is not a database" in text or "no such table: secrets" in text


def _check_text_ok(path: Path, text: str) -> bool:
    """Judge quick_check's answer, which can carry a failed read as plain text."""
    if text == "ok":
        return True
    for line in re.findall(r"[^\n]*(?:(?:unable|failed) to (?:get|read)|returns error code)[^\n]*", text, re.I):
        code = re.search(r"error code[ =](\d+)", line)
        if code is None or int(code[1]) & 0xFF != SQLITE_CORRUPT:
            raise Unreadable(f"{path.name}: {line.strip()}")
    return False


def _exists(path: Path) -> bool:
    """False only when the file is really gone, not when it cannot be looked at."""
    try:
        path.stat()
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise Unreadable(f"{path.name}: {exc.strerror or type(exc).__name__}") from exc


def _db_ok(path: Path) -> bool:
    """True when healthy, False when proven damaged; raises when it cannot tell."""
    try:
        with closing(_connect(path)) as conn:
            text = "\n".join(str(row[0]) for row in conn.execute("PRAGMA quick_check"))
            if not _check_text_ok(path, text):
                return False
            conn.execute("SELECT count(*) FROM secrets").fetchone()
        return True
    except sqlite3.DatabaseError as exc:
        if _proves_damage(exc):
            return False
        if "locked" in str(exc) or "busy" in str(exc):
            raise Busy(str(exc)) from exc  # in use is not the same as damaged
        raise Unreadable(f"{path.name}: {exc}") from exc


def _digest(path: Path) -> str:
    """Fingerprint of a store's contents; empty when it is damaged."""
    try:
        with closing(_connect(path)) as conn:
            return hashlib.sha256("\n".join(conn.iterdump()).encode("utf-8")).hexdigest()[:16]
    except sqlite3.DatabaseError as exc:
        if _proves_damage(exc):
            return ""
        raise


def _kind(stored: str) -> str:
    if stored.startswith(ENC):
        return "enc1"
    if stored.startswith("keyring1:"):
        return "keyring"
    if stored.startswith("dpapi1:") or km._as_dpapi_blob(stored) is not None:  # pylint: disable=protected-access
        return "dpapi"
    return "plain"


def _read_key(path: Path) -> Optional[bytes]:
    """The key; None when missing or damaged. Raises when it cannot be read."""
    try:
        raw = base64.b64decode(path.read_text("utf-8").strip(), validate=True)
    except (FileNotFoundError, ValueError):
        return None
    except OSError as exc:
        raise Unreadable(f"{path.name}: {exc.strerror or type(exc).__name__}") from exc
    return raw if len(raw) == 32 else None


def _open(stored: str, key: Optional[bytes]) -> Optional[str]:
    """Decrypt one enc1 value with `key`; None when it does not fit."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if key is None:
        return None
    try:
        blob = base64.b64decode(stored[len(ENC):], validate=True)
        return AESGCM(key).decrypt(blob[:12], blob[12:], None).decode("utf-8")
    except Exception:  # pylint: disable=broad-except
        return None  # wrong key or damaged row; the caller decides


def _seal(value: str, key: bytes) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(12)
    return ENC + base64.b64encode(nonce + AESGCM(key).encrypt(nonce, value.encode("utf-8"), None)).decode("ascii")


def _write_private(path: Path, data: bytes) -> None:
    """Atomic 0600 write."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


class Healer:
    """One store, its escrow folder, and the checkouts that read the store."""

    def __init__(self, store: Path, escrow: Path, readers=(), apply: bool = True):
        self.store, self.escrow, self.apply = Path(store), Path(escrow), apply
        self.db = self.store / "shards_secrets.db"
        self.key_path = self.store / KEY_NAME
        self.unscrubbed = self.escrow / ".unscrubbed"
        self.readers = [Path(r).expanduser() for r in readers]
        self.fixed: list = []
        self.problems: list = []

    # -- helpers -----------------------------------------------------------
    def _snapshots(self) -> list:
        return sorted(self.escrow.glob("store-*.db"), reverse=True)

    def _escrowed_keys(self) -> list:
        found = [_read_key(p) for p in sorted(self.escrow.glob("key-*"), reverse=True)]
        return [k for k in found if k]

    def _fix(self, text: str) -> bool:
        """Record a repair; False in check mode, where nothing is touched."""
        self.fixed.append(text)
        return self.apply

    # -- steps -------------------------------------------------------------
    def permissions(self) -> None:
        if os.name == "nt":
            return
        targets = [(self.store, 0o700), (self.escrow, 0o700)]
        targets += [(p, 0o600) for p in self.store.glob("shards_secrets*") if p.is_file()]
        targets += [(self.key_path, 0o600)]
        for path, mode in targets:
            if path.exists() and (path.stat().st_mode & 0o777) != mode:
                if self._fix(f"permissions tightened: {path.name}"):
                    os.chmod(path, mode)

    def reader_copies(self) -> bool:
        """True when every reader understands enc1."""
        good = Path(km.__file__).resolve()
        if READER_MARK not in good.read_text("utf-8"):
            self.problems.append(f"this Keymaker is itself outdated: {good}")
            return False
        all_ok = True
        for repo in self.readers:
            target = repo / READER_FILE
            if not target.is_file():
                continue  # checkout is gone, so nothing reads through it
            if READER_MARK in target.read_text("utf-8", errors="replace"):
                continue
            try:
                done = subprocess.run(["git", "-C", str(repo), "status", "--porcelain", "--", str(READER_FILE)],
                                      capture_output=True, text=True, timeout=20, check=False)
                clean = done.returncode == 0 and not done.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                clean = False
            if not clean:
                self.problems.append(f"outdated Keymaker with local edits, left alone: {repo}")
                all_ok = False
                continue
            if self._fix(f"outdated Keymaker copy replaced: {repo}"):
                _write_private(self.escrow / f"reader-{repo.name}-{_stamp()}.py", target.read_bytes())
                mode = target.stat().st_mode & 0o777
                _write_private(target, good.read_bytes())
                os.chmod(target, mode)
            else:
                all_ok = False
        return all_ok

    def store_file(self) -> bool:
        present = _exists(self.db)
        if present and _db_ok(self.db):
            return True
        state = "damaged" if present else "missing"
        for snap in self._snapshots():
            if not _db_ok(snap):
                continue
            if self._fix(f"store was {state}, restored from {snap.name}"):
                stamp = _stamp()
                # Set aside the journal files too: replaying them onto the
                # restored file would damage it again.
                for suffix in ("", "-wal", "-shm", "-journal"):
                    old = Path(str(self.db) + suffix)
                    if old.exists():
                        os.replace(old, self.escrow / f"damaged-{stamp}.db{suffix}")
                _write_private(self.db, snap.read_bytes())
                kept = f"; the damaged file is kept as damaged-{stamp}.db" if present else ""
                self.problems.append(f"store was rolled back to {snap.name}: check for values saved "
                                     f"after that snapshot{kept}")
            return self.apply
        self.problems.append(f"store is {state} and there is no good snapshot")
        return False

    def key_and_rows(self) -> bool:
        """Every enc1 row opens with the current key. False if any cannot."""
        enc = [r for r in _rows(self.db) if _kind(str(r[2])) == "enc1"]
        if not enc:
            return True
        current = _read_key(self.key_path)
        keys = self._escrowed_keys()
        if current is None:
            best = max(keys, key=lambda k: sum(_open(r[2], k) is not None for r in enc), default=None)
            if best is None or not any(_open(r[2], best) is not None for r in enc):
                self.problems.append("encryption key is missing or damaged and no saved copy opens the store")
                return False
            if self._fix("encryption key restored from its saved copy"):
                if _exists(self.key_path):
                    _write_private(self.escrow / f"damaged-key-{_stamp()}", self.key_path.read_bytes())
                _write_private(self.key_path, base64.b64encode(best))
            current = best
        lost = []
        changes = []
        for row_id, name, stored in enc:
            if _open(stored, current) is not None:
                continue
            value = next((v for v in (_open(stored, k) for k in keys) if v is not None), None)
            how = "moved to the current key"
            if value is None:
                value, how = self._from_snapshots(name, [current, *keys]), "restored from a snapshot"
            if value is None:
                lost.append(name)
                continue
            if self._fix(f"{name}: {how}"):
                changes.append((row_id, stored, _seal(value, current)))
        self._swap(changes)
        if lost:
            self.problems.append("cannot be read and not in any snapshot: " + ", ".join(sorted(lost)))
        return not lost

    def _from_snapshots(self, name: str, keys: list) -> Optional[str]:
        for snap in self._snapshots():
            try:
                with closing(_connect(snap)) as conn:
                    row = conn.execute("SELECT secret_value FROM secrets WHERE secret_key=?", (name,)).fetchone()
            except sqlite3.DatabaseError as exc:
                if _proves_damage(exc):
                    continue
                raise  # an older snapshot may hold an older value
            if row and _kind(str(row[0])) == "enc1":
                for key in keys:
                    value = _open(row[0], key)
                    if value is not None:
                        return value
        return None

    def _swap(self, changes: list) -> int:
        """Replace values, skipping any row someone else changed meanwhile."""
        if not changes:
            return 0
        with closing(_connect(self.db, write=True)) as conn:
            conn.execute("PRAGMA secure_delete=ON")
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            try:
                count = sum(conn.execute("UPDATE secrets SET secret_value=? WHERE id=? AND secret_value=?",
                                         (new, row_id, old)).rowcount for row_id, old, new in changes)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return count

    def seal(self) -> None:
        plain = [r for r in _rows(self.db) if _kind(str(r[2])) == "plain"]
        if not plain and self.unscrubbed.exists():
            if self._fix("leftover plaintext cleaned out of the store file"):
                self._scrub()
            return
        if not plain or not self._fix(f"plaintext values encrypted: {len(plain)}"):
            return
        key = None
        if os.name != "nt":
            _read_key(self.key_path)  # raises when unreadable, so no new key is minted over it
            key = km._local_enc_key(create=True, key_dir=None) if self._is_active() else _read_key(self.key_path)  # pylint: disable=protected-access
            if key is None:
                raise RuntimeError("no encryption key for this store")
            self._escrow_key(key)  # saved before anything depends on it
        changes = []
        for row_id, name, value in plain:
            value = str(value)
            if os.name == "nt":
                sealed = km._protect(value, name)  # pylint: disable=protected-access
                back = km._unprotect(sealed)  # pylint: disable=protected-access
            else:
                sealed = _seal(value, key)
                back = _open(sealed, key)
            if back != value:
                raise RuntimeError(f"{name}: did not read back the same; nothing was changed")
            changes.append((row_id, value, sealed))
        # Written first, so a pass that dies half way is still finished later.
        _write_private(self.unscrubbed, b"")
        self._swap(changes)
        self._scrub()

    def _scrub(self) -> None:
        """Rebuild the file and empty its log; both can still hold old plaintext."""
        try:
            with closing(_connect(self.db, write=True)) as conn:
                conn.execute("VACUUM")
                # A blocked checkpoint does not raise, it returns busy=1.
                busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) and "busy" not in str(exc):
                raise
            busy = 1
        if busy:
            self.problems.append("values are encrypted, but another program has the store open, so old "
                                 "plaintext may remain in its file or log; the next pass tries again")
        else:
            self.unscrubbed.unlink(missing_ok=True)

    def _is_active(self) -> bool:
        return km.vault_dir().resolve() == self.store.resolve()

    def _escrow_key(self, key: bytes) -> None:
        if key not in self._escrowed_keys():
            _write_private(self.escrow / f"key-{_stamp()}", base64.b64encode(key))

    def snapshot(self) -> None:
        if any(_kind(str(r[2])) == "plain" for r in _rows(self.db)):
            return  # never copy plaintext
        key = _read_key(self.key_path)
        if key and self.apply:
            self._escrow_key(key)
        digest = _digest(self.db)
        target = self.escrow / f"store-{_stamp()}-{digest}.db"
        newest = next(iter(self._snapshots()), None)
        if newest and newest.name.endswith(f"-{digest}.db"):
            # The name only says what it held when it was written.
            if _db_ok(newest) and _digest(newest) == digest:
                return
            target = newest
        if not self._fix("damaged snapshot replaced" if target == newest else "snapshot saved"):
            return
        tmp = self.escrow / f".snap-{os.getpid()}.tmp"
        with closing(_connect(self.db)) as src, closing(sqlite3.connect(str(tmp))) as dst:
            src.backup(dst)
        if os.name != "nt":
            os.chmod(tmp, 0o600)
        os.replace(tmp, target)
        for old in self._snapshots()[KEEP_SNAPSHOTS:]:
            old.unlink()

    # -- one pass ----------------------------------------------------------
    def run(self) -> dict:
        if not self.store.is_dir():
            self.problems.append("store folder does not exist")
            return self.report()
        if self.apply:
            self.escrow.mkdir(parents=True, exist_ok=True)
        lock = self.escrow / ".heal.lock"
        if self.apply:
            self._lock(lock)
        try:
            self.permissions()
            readers_ok = self.reader_copies()
            if self.store_file():
                rows_ok = self.key_and_rows()
                if not readers_ok:
                    self.problems.append("not sealing: a reader copy would misread encrypted values")
                elif rows_ok:
                    self.seal()
                if rows_ok:
                    self.snapshot()
        except (Unreadable, OSError, sqlite3.OperationalError) as exc:
            self.problems.append(f"could not read or write a needed file ({exc}); "
                                 "this pass stopped there and the next one tries again")
        finally:
            if self.apply:
                lock.unlink(missing_ok=True)
        return self.report()

    @staticmethod
    def _lock(lock: Path) -> None:
        for _ in range(2):
            try:
                os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
                return
            except FileExistsError:
                try:
                    if time.time() - lock.stat().st_mtime < LOCK_STALE_S:
                        raise Busy("another heal pass is running") from None
                    lock.unlink(missing_ok=True)
                except FileNotFoundError:
                    pass
        raise Busy("another heal pass is running")

    def report(self) -> dict:
        counts: dict = {}
        try:
            for row in _rows(self.db):
                kind = _kind(str(row[2]))
                counts[kind] = counts.get(kind, 0) + 1
        except sqlite3.Error:
            pass
        return {"checked_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "ok": not self.problems and (self.apply or not self.fixed),
                "applied": self.apply, "rows": counts, "fixed": self.fixed, "problems": self.problems,
                "snapshots": len(self._snapshots())}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Check and repair the Keymaker store. Never prints values.")
    parser.add_argument("--check", action="store_true", help="report only, change nothing")
    parser.add_argument("--escrow", type=Path, help="folder for snapshots and the saved key "
                                                    "(default: <store>-recovery beside the store)")
    parser.add_argument("--reader", action="append", default=[], help="checkout that reads this store (repeatable)")
    parser.add_argument("--state", type=Path, help="also write the report to this file")
    args = parser.parse_args(argv)
    store = km.vault_dir()
    escrow = args.escrow or store.with_name(store.name + "-recovery")
    try:
        report = Healer(store, escrow, args.reader, apply=not args.check).run()
    except Busy as exc:
        print(json.dumps({"ok": True, "skipped": str(exc)}))
        return 0
    text = json.dumps(report, indent=1)
    if args.state:
        _write_private(args.state.expanduser(), text.encode("utf-8"))
    print(text)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
