"""keymaker_heal: sealing, the reader gate, and each repair, on throwaway stores."""
import base64
import os
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

from nougen_shards import keymaker as km
from nougen_shards import keymaker_heal as kh

posix = pytest.mark.skipif(os.name == "nt", reason="Windows seals with DPAPI; enc1 is the POSIX path")
VALUES = {f"KEY_{i}": f"plain-value-{i}-{'x' * 30}" for i in range(12)}


@pytest.fixture
def store(tmp_path, monkeypatch):
    folder = tmp_path / "secrets"
    folder.mkdir()
    monkeypatch.setenv("NOUGEN_SECRETS_VAULT_DIR", str(folder))
    monkeypatch.setattr(km, "VAULT_DIR", folder)
    monkeypatch.setattr(km, "DB_PATH", folder / km.DB_FILENAME)
    with closing(sqlite3.connect(folder / "shards_secrets.db")) as conn:
        conn.execute("CREATE TABLE secrets (id INTEGER PRIMARY KEY AUTOINCREMENT, secret_key TEXT UNIQUE NOT NULL,"
                     " secret_value TEXT NOT NULL, last_rotated TEXT NOT NULL)")
        conn.executemany("INSERT INTO secrets(secret_key,secret_value,last_rotated) VALUES(?,?,'t')", VALUES.items())
        conn.commit()
    assert km.vault_dir().resolve() == folder.resolve()
    return folder


@pytest.fixture
def enc1(store, monkeypatch):
    """Run the enc1 path on any OS: only the seal step asks which OS this is."""
    if os.name == "nt":
        real_seal = kh.Healer.seal

        def seal(self):
            key = km._local_enc_key(create=True)
            self._escrow_key(key)
            rows = [r for r in kh._rows(self.db) if kh._kind(r[2]) == "plain"]
            if rows:
                self._fix(f"plaintext values encrypted: {len(rows)}")
                self._swap([(r[0], r[2], kh._seal(r[2], key)) for r in rows])
        assert real_seal
        monkeypatch.setattr(kh.Healer, "seal", seal)
    return store


def heal(store, **kw):
    return kh.Healer(store, store.parent / "recovery", **kw).run()


def read_all(store):
    return {name: km._read_secret_row(store / "shards_secrets.db", name) for name in VALUES}


def test_seals_every_value_and_leaves_no_plaintext_in_the_file(store):
    report = heal(store)
    assert report["ok"], report
    assert "plain" not in report["rows"]
    assert read_all(store) == VALUES
    for path in [*store.iterdir(), *(store.parent / "recovery").iterdir()]:
        assert b"plain-value-" not in path.read_bytes(), path.name


def test_second_pass_changes_nothing(store):
    heal(store)
    before = (store / "shards_secrets.db").read_bytes()
    report = heal(store)
    assert report["ok"] and report["fixed"] == []
    assert (store / "shards_secrets.db").read_bytes() == before


def test_check_mode_touches_nothing(store):
    before = {p.name: p.read_bytes() for p in store.iterdir()}
    report = heal(store, apply=False)
    assert not report["ok"] and report["fixed"]
    assert {p.name: p.read_bytes() for p in store.iterdir()} == before
    assert not (store.parent / "recovery").exists()


def test_report_never_carries_a_value(store):
    assert "plain-value" not in str(heal(store))


def _checkout(root: Path, text: str) -> Path:
    target = root / kh.READER_FILE
    target.parent.mkdir(parents=True)
    target.write_text(text, "utf-8")
    for args in (["init", "-q"], ["add", "."],
                 ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x"]):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    return target


def test_outdated_clean_reader_is_replaced_then_store_is_sealed(store, tmp_path):
    target = _checkout(tmp_path / "old", "# old keymaker\n")
    report = heal(store, readers=[tmp_path / "old"])
    assert report["ok"], report
    assert target.read_bytes() == Path(km.__file__).read_bytes()
    assert "plain" not in report["rows"]


def test_outdated_reader_with_edits_blocks_sealing(store, tmp_path):
    target = _checkout(tmp_path / "old", "# old keymaker\n")
    target.write_text("# old keymaker, edited\n", "utf-8")
    report = heal(store, readers=[tmp_path / "old"])
    assert not report["ok"]
    assert report["rows"] == {"plain": len(VALUES)}
    assert target.read_text("utf-8") == "# old keymaker, edited\n"


def test_missing_key_is_restored(enc1):
    heal(enc1)
    (enc1 / kh.KEY_NAME).unlink()
    report = heal(enc1)
    assert report["ok"], report
    assert read_all(enc1) == VALUES


def test_replaced_key_moves_rows_to_the_new_key(enc1):
    heal(enc1)
    (enc1 / kh.KEY_NAME).write_text(base64.b64encode(os.urandom(32)).decode(), "utf-8")
    report = heal(enc1)
    assert report["ok"], report
    assert read_all(enc1) == VALUES


def test_missing_key_without_escrow_is_reported_and_never_minted(enc1):
    heal(enc1)
    (enc1 / kh.KEY_NAME).unlink()
    for path in (enc1.parent / "recovery").glob("key-*"):
        path.unlink()
    report = heal(enc1)
    assert not report["ok"]
    assert not (enc1 / kh.KEY_NAME).exists()


@pytest.mark.parametrize("damage", ["garbage", "missing", "truncated"])
def test_damaged_store_is_restored(enc1, damage):
    heal(enc1)
    db = enc1 / "shards_secrets.db"
    if damage == "missing":
        db.unlink()
    else:
        db.write_bytes(b"not a database" * 500 if damage == "garbage" else db.read_bytes()[:3000])
    report = heal(enc1)
    # Restored, but a person is told once: values newer than the snapshot may be gone.
    assert not report["ok"] and "rolled back to store-" in report["problems"][0]
    kept = list((enc1.parent / "recovery").glob("damaged-*.db"))
    assert [p.name in report["problems"][0] for p in kept] == ([] if damage == "missing" else [True])
    assert read_all(enc1) == VALUES
    assert heal(enc1)["ok"]


@pytest.fixture
def later(enc1):
    """A store with a value saved after its only snapshot."""
    heal(enc1)
    key = kh._read_key(enc1 / kh.KEY_NAME)
    with closing(sqlite3.connect(enc1 / "shards_secrets.db")) as conn:
        conn.execute("INSERT INTO secrets(secret_key,secret_value,last_rotated) VALUES('LATER',?,'t')",
                     (kh._seal("later-value", key),))
        conn.commit()
    return enc1


def _fail_open(monkeypatch, bad, message):
    """Opening `bad` fails, as it does when a drive drops for a moment."""
    real = kh._connect

    def connect(path, write=False):
        if Path(path) == bad:
            raise sqlite3.OperationalError(message)
        return real(path, write)
    monkeypatch.setattr(kh, "_connect", connect)
    return lambda: monkeypatch.setattr(kh, "_connect", real)


READ_ERRORS = ["disk I/O error", "unable to open database file"]


@pytest.mark.parametrize("message", READ_ERRORS)
def test_read_error_is_reported_and_restores_nothing(later, monkeypatch, message):
    db, recovery = later / "shards_secrets.db", later.parent / "recovery"
    before, saved = db.read_bytes(), sorted(p.name for p in recovery.iterdir())
    undo = _fail_open(monkeypatch, db, message)
    report = heal(later)
    undo()
    assert not report["ok"] and message in report["problems"][0]
    assert report["fixed"] == []
    assert db.read_bytes() == before
    assert sorted(p.name for p in recovery.iterdir()) == saved  # nothing set aside, lock released
    assert heal(later)["ok"]
    assert km._read_secret_row(db, "LATER") == "later-value"


def test_store_that_cannot_be_looked_at_is_not_missing(later, monkeypatch):
    db = later / "shards_secrets.db"
    before, real = db.read_bytes(), Path.stat

    def stat(self, **kw):
        if self == db:
            raise PermissionError(13, "Permission denied")
        return real(self, **kw)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", stat)
        with pytest.raises(kh.Unreadable):
            kh.Healer(later, later.parent / "recovery").store_file()
    assert db.read_bytes() == before


@pytest.mark.parametrize("message", READ_ERRORS)
def test_unreadable_newest_snapshot_does_not_fall_back_to_an_older_one(later, monkeypatch, message):
    assert heal(later)["ok"]  # second snapshot, holding LATER
    db = later / "shards_secrets.db"
    newest = sorted((later.parent / "recovery").glob("store-*.db"))[-1]
    db.unlink()
    undo = _fail_open(monkeypatch, newest, message)
    report = heal(later)
    undo()
    assert not report["ok"] and not db.exists()
    heal(later)
    assert km._read_secret_row(db, "LATER") == "later-value"


@pytest.mark.parametrize("message", READ_ERRORS)
def test_row_is_not_restored_from_an_older_snapshot_on_a_read_error(later, monkeypatch, message):
    assert heal(later)["ok"]
    db = later / "shards_secrets.db"
    newest = sorted((later.parent / "recovery").glob("store-*.db"))[-1]
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("UPDATE secrets SET secret_value='enc1:AAAA' WHERE secret_key='KEY_3'")
        conn.commit()
    before = db.read_bytes()
    undo = _fail_open(monkeypatch, newest, message)
    report = heal(later)
    undo()
    assert not report["ok"] and db.read_bytes() == before
    assert heal(later)["ok"]
    assert read_all(later) == VALUES


def _quick_check_says(monkeypatch, bad, text):
    """SQLite reports a failed page read as quick_check text instead of raising."""
    real = kh._connect

    class Conn(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql == "PRAGMA quick_check":
                return super().execute("SELECT ?", (text,))
            return super().execute(sql, *args)

    def connect(path, write=False):
        if Path(path) != bad:
            return real(path, write)
        return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, factory=Conn)
    monkeypatch.setattr(kh, "_connect", connect)
    return lambda: monkeypatch.setattr(kh, "_connect", real)


@pytest.mark.parametrize("text", [
    "*** in database main ***\nPage 3: unable to get the page. error code=266",
    "*** in database main ***\nMain freelist: failed to get page 9",
    "*** in database main ***\nPage 3: unable to get the page. error code=11\n"
    "Page 4: unable to get the page. error code=266",
])
def test_failed_page_read_in_the_check_text_is_not_damage(later, monkeypatch, text):
    db = later / "shards_secrets.db"
    before = db.read_bytes()
    undo = _quick_check_says(monkeypatch, db, text)
    report = heal(later)
    undo()
    assert not report["ok"] and report["fixed"] == [] and "to get" in report["problems"][0]
    assert db.read_bytes() == before
    assert heal(later)["ok"]


@pytest.mark.parametrize("text", [
    "*** in database main ***\nPage 3: unable to get the page. error code=11",
    "*** in database main ***\nPage 3: btreeInitPage() returns error code 779",
    "row 4 missing from index sqlite_autoindex_secrets_1",
])
def test_damage_in_the_check_text_is_still_damage(enc1, monkeypatch, text):
    db = enc1 / "shards_secrets.db"
    _quick_check_says(monkeypatch, db, text)
    assert kh._db_ok(db) is False


@pytest.fixture
def newer_key(store):
    """One row under an escrowed key, one under a current key that is saved nowhere else."""
    old, new = b"1" * 32, b"2" * 32
    kh._write_private(store / kh.KEY_NAME, base64.b64encode(new))
    kh._write_private(store.parent / "recovery" / "key-20260101T000000000000Z", base64.b64encode(old))
    with closing(sqlite3.connect(store / "shards_secrets.db")) as conn:
        conn.execute("DELETE FROM secrets")
        conn.executemany("INSERT INTO secrets(secret_key,secret_value,last_rotated) VALUES(?,?,'t')",
                         [("OLD", kh._seal("o", old)), ("NEW", kh._seal("n", new))])
        conn.commit()
    return store, new


def test_unreadable_key_is_never_replaced(newer_key, monkeypatch):
    store, new = newer_key
    real = Path.read_text

    def read_text(self, *args, **kw):
        if self == store / kh.KEY_NAME:
            raise PermissionError(13, "Permission denied")
        return real(self, *args, **kw)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", read_text)
        report = heal(store)
    # A first pass also tightens permissions on POSIX; nothing else may change.
    assert not report["ok"] and not [f for f in report["fixed"] if "permissions" not in f]
    assert kh._read_key(store / kh.KEY_NAME) == new
    assert heal(store)["ok"]
    assert km._read_secret_row(store / "shards_secrets.db", "NEW") == "n"


def test_damaged_key_file_is_kept_before_it_is_replaced(newer_key):
    store, _ = newer_key
    (store / kh.KEY_NAME).write_bytes(b"half a key")
    heal(store)
    kept, = (store.parent / "recovery").glob("damaged-key-*")
    assert kept.read_bytes() == b"half a key"


def test_failed_file_move_is_reported_and_unlocks(enc1, monkeypatch):
    heal(enc1)
    db = enc1 / "shards_secrets.db"
    db.write_bytes(b"not a database" * 500)
    with monkeypatch.context() as patch:
        def replace(src, dst):
            raise PermissionError(13, "in use", str(src))
        patch.setattr(kh.os, "replace", replace)
        report = heal(enc1)
    assert not report["ok"] and "next one tries again" in report["problems"][-1]
    assert not (enc1.parent / "recovery" / ".heal.lock").exists()
    heal(enc1)
    assert heal(enc1)["ok"]
    assert read_all(enc1) == VALUES


def test_one_damaged_row_is_restored(enc1):
    heal(enc1)
    with closing(sqlite3.connect(enc1 / "shards_secrets.db")) as conn:
        conn.execute("UPDATE secrets SET secret_value='enc1:AAAA' WHERE secret_key='KEY_3'")
        conn.commit()
    report = heal(enc1)
    assert report["ok"], report
    assert read_all(enc1) == VALUES


def test_new_plaintext_row_is_sealed_on_the_next_pass(store):
    heal(store)
    with closing(sqlite3.connect(store / "shards_secrets.db")) as conn:
        conn.execute("INSERT INTO secrets(secret_key,secret_value,last_rotated) VALUES('LATE','late-plain','t')")
        conn.commit()
    assert "plain" not in heal(store)["rows"]
    assert km._read_secret_row(store / "shards_secrets.db", "LATE") == "late-plain"


def test_row_changed_meanwhile_is_not_overwritten(enc1):
    healer = kh.Healer(enc1, enc1.parent / "recovery")
    assert healer._swap([(1, "stale value", "enc1:new")]) == 0
    assert read_all(enc1) == VALUES


def test_locked_store_is_not_mistaken_for_a_damaged_one(enc1):
    heal(enc1)
    with closing(sqlite3.connect(enc1 / "shards_secrets.db", isolation_level=None)) as conn:
        conn.execute("BEGIN EXCLUSIVE")
        real = kh._connect
        kh._connect = lambda p, write=False: sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True, timeout=0)
        try:
            with pytest.raises(kh.Busy):
                kh._db_ok(enc1 / "shards_secrets.db")
        finally:
            kh._connect = real
            conn.execute("ROLLBACK")


def test_lock_blocks_a_second_pass(store):
    (store.parent / "recovery").mkdir()
    (store.parent / "recovery" / ".heal.lock").touch()
    with pytest.raises(kh.Busy):
        heal(store)


def test_blocked_cleanup_is_reported_and_retried(store, monkeypatch):
    db = store / "shards_secrets.db"
    real = sqlite3.connect
    monkeypatch.setattr(kh, "_connect", lambda p, write=False: real(
        f"{p.resolve().as_uri()}?mode={'rw' if write else 'ro'}", uri=True, timeout=0.1))

    def leftovers():
        return [p.name for p in store.iterdir() if b"plain-value-" in p.read_bytes()]

    with closing(real(db, isolation_level=None)) as reader:
        reader.execute("PRAGMA journal_mode=WAL")
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM secrets").fetchone()
        for _ in range(2):
            report = heal(store)
            assert not report["ok"] and "tries again" in report["problems"][0]
            assert "plain" not in report["rows"]
        assert leftovers()
        reader.execute("ROLLBACK")
        report = heal(store)
        assert report["ok"], report
        assert not leftovers()
    assert heal(store)["fixed"] == []
    assert read_all(store) == VALUES


def test_damaged_snapshot_is_replaced_while_the_store_is_healthy(enc1):
    heal(enc1)
    snap, = (enc1.parent / "recovery").glob("store-*.db")
    snap.write_bytes(snap.read_bytes()[:100])
    assert heal(enc1)["fixed"] == ["damaged snapshot replaced"]
    (enc1 / "shards_secrets.db").unlink()
    heal(enc1)
    assert heal(enc1)["ok"]
    assert read_all(enc1) == VALUES


def test_cli_runs_a_check(store, monkeypatch, capsys):
    from nougen_shards import cli
    monkeypatch.setattr("sys.argv", ["nougen", "auth", "heal", "--check"])
    try:
        code = cli.main()
    except SystemExit as exc:
        code = exc.code
    assert code == 1  # plaintext rows found, nothing changed
    assert '"applied": false' in capsys.readouterr().out
    assert not (store.parent / "secrets-recovery").exists()


def test_snapshots_are_bounded(enc1):
    for i in range(kh.KEEP_SNAPSHOTS + 4):
        with closing(sqlite3.connect(enc1 / "shards_secrets.db")) as conn:
            conn.execute("UPDATE secrets SET last_rotated=? WHERE id=1", (str(i),))
            conn.commit()
        report = heal(enc1)
    assert report["snapshots"] == kh.KEEP_SNAPSHOTS


@posix
def test_permissions_are_tightened(store):
    os.chmod(store / "shards_secrets.db", 0o644)
    heal(store)
    assert (store / "shards_secrets.db").stat().st_mode & 0o777 == 0o600
    assert store.stat().st_mode & 0o777 == 0o700


@posix
def test_sealing_never_makes_a_new_key_over_an_unreadable_one(store, monkeypatch):
    key = b"3" * 32
    kh._write_private(store / kh.KEY_NAME, base64.b64encode(key))
    real = Path.read_text

    def read_text(self, *args, **kw):
        if self == store / kh.KEY_NAME:
            raise PermissionError(13, "Permission denied")
        return real(self, *args, **kw)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", read_text)
        report = heal(store)
    assert not report["ok"] and kh.KEY_NAME in report["problems"][-1]
    assert kh._read_key(store / kh.KEY_NAME) == key
    assert heal(store)["ok"]
    assert kh._read_key(store / kh.KEY_NAME) == key
    assert {kh._kind(str(r[2])) for r in kh._rows(store / "shards_secrets.db")} == {"enc1"}
