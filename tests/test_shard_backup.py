"""Tests for nougen_shards.shard_backup (tiny temp DBs only)."""
import json
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from nougen_shards import shard_backup as sb


def _mk(path, n=5, wal=False, fts=True):
    c = sqlite3.connect(str(path))
    if wal:
        c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE shards (id INTEGER PRIMARY KEY, content TEXT)")
    if fts:
        c.execute("CREATE VIRTUAL TABLE shards_fts USING fts5(content)")
    for i in range(n):
        c.execute("INSERT INTO shards(content) VALUES (?)", (f"the shard number {i} and more",))
        if fts:
            c.execute("INSERT INTO shards_fts(content) VALUES (?)", (f"the shard number {i} and more",))
    c.commit()
    return c


@pytest.fixture()
def vault(tmp_path):
    v = tmp_path / "vault"
    (v / "secrets").mkdir(parents=True)
    _mk(v / "nougen_shards_1.db", wal=True).close()
    _mk(v / "nougen_shards_2.db").close()
    h = sqlite3.connect(str(v / "history.db"))
    h.execute("CREATE TABLE shard_events (id INTEGER PRIMARY KEY, e TEXT)")
    h.executemany("INSERT INTO shard_events(e) VALUES (?)", [("x",)] * 7)
    h.commit()
    h.close()
    (v / "secrets" / "shards_secrets.db").write_bytes(b"SECRET")
    (v / "dedup_index.db").write_bytes(b"other")
    return v


def test_backup_manifest_and_verify(vault, tmp_path):
    dest = tmp_path / "bk"
    out = sb.run_backup(vault, dest, log=lambda *_: None, now=datetime(2026, 12, 5, 3, 30))
    assert out.name == "20261205-0330"
    m = json.loads((out / "manifest.json").read_text())
    assert m["tool"] == sb.MARKER
    names = [d["name"] for d in m["databases"]]
    assert names == ["nougen_shards_1.db", "nougen_shards_2.db", "history.db"]
    assert not (out / "shards_secrets.db").exists()
    assert not list(out.glob("*-wal")) and not list(out.glob("*-shm"))
    counts = {d["name"]: d["row_counts"] for d in m["databases"]}
    assert counts["history.db"] == {"shard_events": 7}
    assert counts["nougen_shards_1.db"]["shards"] == 5
    assert sb.verify(out, log=lambda *_: None) == []
    assert sb.verify(out, full=True, log=lambda *_: None) == []


def test_live_writer_during_backup_is_consistent_and_source_untouched(vault, tmp_path):
    writer = sqlite3.connect(str(vault / "nougen_shards_1.db"))
    writer.execute("INSERT INTO shards(content) VALUES ('uncheckpointed')")
    writer.commit()  # lives in the WAL
    wal = vault / "nougen_shards_1.db-wal"
    before = wal.stat().st_size
    assert before > 0
    out = sb.run_backup(vault, tmp_path / "bk", log=lambda *_: None)
    m = json.loads((out / "manifest.json").read_text())
    assert m["databases"][0]["row_counts"]["shards"] == 6  # WAL content captured
    assert wal.stat().st_size == before  # source WAL not checkpointed/truncated
    writer.close()


def test_verify_detects_corruption_and_count_drift(vault, tmp_path):
    out = sb.run_backup(vault, tmp_path / "bk", log=lambda *_: None)
    victim = out / "history.db"
    c = sqlite3.connect(str(victim))
    c.execute("DELETE FROM shard_events WHERE id=1")
    c.commit()
    c.close()
    fails = sb.verify(out, log=lambda *_: None)
    assert any("history.db" in f and "row counts" in f for f in fails)
    assert any("sha256" in f for f in fails)
    # byte-level damage is caught by the size/sha/integrity checks
    data = bytearray((out / "nougen_shards_2.db").read_bytes())
    data[len(data) // 2: len(data) // 2 + 64] = b"\xff" * 64
    (out / "nougen_shards_2.db").write_bytes(bytes(data))
    assert any("nougen_shards_2.db" in f for f in sb.verify(out, full=True, log=lambda *_: None))


def test_main_exit_codes(vault, tmp_path, capsys):
    dest = tmp_path / "bk"
    assert sb.main(["run", "--vault", str(vault), "--dest", str(dest), "--verify"]) == 0
    out = sb.list_backups(dest)[-1]
    assert sb.main(["verify", str(out)]) == 0
    (out / "history.db").write_bytes(b"garbage")
    assert sb.main(["verify", str(out)]) == 2
    assert sb.main(["verify", str(tmp_path / "nope")]) == 2


def test_disk_check_aborts_cleanly(vault, tmp_path):
    dest = tmp_path / "bk"
    with pytest.raises(sb.BackupError, match="insufficient disk"):
        sb.run_backup(vault, dest, free_override=10, log=lambda *_: None)
    assert list(dest.iterdir()) == []  # nothing created
    assert sb.check_disk(dest, 100, free_override=200) == 200
    with pytest.raises(sb.BackupError):
        sb.check_disk(dest, 100, free_override=199)


def test_retention_only_removes_marked_dirs(vault, tmp_path):
    dest = tmp_path / "bk"
    for day in range(1, 6):
        sb.run_backup(vault, dest, keep=3, now=datetime(2026, 12, day, 3, 30), log=lambda *_: None)
    assert [p.name for p in sb.list_backups(dest)] == ["20261203-0330", "20261204-0330", "20261205-0330"]
    # an unmarked lookalike and an unrelated dir survive pruning
    (dest / "20250101-0000").mkdir()
    (dest / "20250101-0000" / "keep.txt").write_text("mine")
    (dest / "notes").mkdir()
    sb.run_backup(vault, dest, keep=1, now=datetime(2026, 12, 6, 3, 30), log=lambda *_: None)
    assert [p.name for p in sb.list_backups(dest)] == ["20261206-0330"]
    assert (dest / "20250101-0000" / "keep.txt").exists() and (dest / "notes").exists()
    with pytest.raises(sb.BackupError):
        sb.prune(dest, 0)


def test_failed_backup_leaves_no_partial_dir(tmp_path):
    v = tmp_path / "v"
    v.mkdir()
    (v / "nougen_shards_1.db").write_bytes(b"not a database at all" * 100)
    dest = tmp_path / "bk"
    with pytest.raises(sqlite3.DatabaseError):
        sb.run_backup(v, dest, log=lambda *_: None)
    assert list(dest.iterdir()) == []


def test_cli_dispatch(vault, tmp_path):
    import subprocess
    import sys
    r = subprocess.run([sys.executable, "-m", "nougen_shards.cli", "backup", "run", "--vault", str(vault),
                        "--dest", str(tmp_path / "bk"), "--verify"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "verify ok" in r.stdout and "secrets" in r.stdout


def test_unmounted_volume_dest_fails_cleanly_without_fallback(vault, tmp_path, monkeypatch, capsys):
    vols = tmp_path / "Volumes"
    vols.mkdir()
    monkeypatch.setattr(sb, "VOLUMES_ROOT", vols)
    dest = vols / "EXT DISK" / "nougen-backups" / "shards"
    # absent mount point
    with pytest.raises(sb.BackupError, match="not mounted"):
        sb.run_backup(vault, dest, log=lambda *_: None)
    assert not (vols / "EXT DISK").exists()  # nothing created
    # stale plain directory left behind by an unmounted disk is not a mount either
    (vols / "EXT DISK").mkdir()
    assert sb.main(["run", "--vault", str(vault), "--dest", str(dest)]) == 1
    assert "not mounted" in capsys.readouterr().err
    assert list((vols / "EXT DISK").iterdir()) == []
    # once it is a mount, the backup proceeds
    monkeypatch.setattr(sb.os.path, "ismount", lambda p: str(p) == str(vols / "EXT DISK"))
    out = sb.run_backup(vault, dest, log=lambda *_: None)
    assert (out / "manifest.json").exists()


def test_failed_verify_keeps_older_backups_and_exits_nonzero(vault, tmp_path, monkeypatch, capsys):
    dest = tmp_path / "bk"
    for day in (1, 2, 3):
        sb.run_backup(vault, dest, keep=3, now=datetime(2026, 12, day, 3, 30), log=lambda *_: None)
    older = [p.name for p in sb.list_backups(dest)]
    assert len(older) == 3
    # make the new copy fail its restore test (row-count mismatch vs manifest)
    real_verify = sb.verify
    monkeypatch.setattr(sb, "verify", lambda d, full=False, log=print: ["history.db: row counts drift"])
    with pytest.raises(sb.VerifyError):
        sb.run_backup(vault, dest, keep=1, now=datetime(2026, 12, 4, 3, 30), log=lambda *_: None,
                      verify_after=True)
    assert [p.name for p in sb.list_backups(dest)] == older  # nothing pruned, bad copy parked
    assert (dest / "20261204-0330.failed-verify").is_dir()
    # via the CLI path: damage the copy after it is recorded, then let the real verify run
    def damaging_verify(d, full=False, log=print):
        (d / "history.db").write_bytes(b"garbage")
        return real_verify(d, full=full, log=log)

    monkeypatch.setattr(sb, "verify", damaging_verify)
    monkeypatch.setattr(sb, "datetime", type("D", (), {"now": staticmethod(lambda: datetime(2026, 12, 5, 3, 30))}))
    rc = sb.main(["run", "--vault", str(vault), "--dest", str(dest), "--keep", "1", "--verify"])
    assert rc == 2
    assert [p.name for p in sb.list_backups(dest)] == older
    assert "VERIFY FAILED" in capsys.readouterr().err


def test_backup_is_owner_only_regardless_of_umask(vault, tmp_path):
    import os
    import stat
    old = os.umask(0o000)
    try:
        dest = tmp_path / "newroot" / "bk"
        out = sb.run_backup(vault, dest, log=lambda *_: None)
    finally:
        os.umask(old)
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    assert stat.S_IMODE(dest.stat().st_mode) == 0o700
    for f in out.iterdir():
        assert stat.S_IMODE(f.stat().st_mode) == 0o600, f.name
    assert os.umask(old) == old  # umask restored


def test_empty_sidecars_are_removed_but_a_wal_with_data_fails(tmp_path):
    db = tmp_path / "copy.db"
    wal, shm = tmp_path / "copy.db-wal", tmp_path / "copy.db-shm"
    wal.write_bytes(b"")
    shm.write_bytes(b"\0" * 32768)
    sb._drop_sidecars(db)
    assert not wal.exists() and not shm.exists()
    wal.write_bytes(b"rows")
    with pytest.raises(sb.BackupError, match="stray copy.db-wal"):
        sb._drop_sidecars(db)
    assert wal.exists()


@pytest.mark.skipif(sys.platform != "darwin" or not Path("/usr/bin/python3").exists(), reason="Apple's Python only")
def test_apple_python_can_back_up_a_wal_database(tmp_path):
    """The nightly launchd job runs /usr/bin/python3, whose SQLite keeps a -shm behind."""
    src = tmp_path / "live.db"
    conn = sqlite3.connect(src)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t(x)")
    conn.execute("INSERT INTO t VALUES (7)")
    conn.commit()
    code = ("import runpy, sys, pathlib; m = runpy.run_path(sys.argv[1]);"
            "m['backup_one'](pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3]))")
    out = tmp_path / "out" / "copy.db"
    out.parent.mkdir()
    r = subprocess.run(["/usr/bin/python3", "-c", code, sb.__file__, str(src), str(out)], capture_output=True, text=True)
    conn.close()
    assert r.returncode == 0, r.stderr
    assert [p.name for p in out.parent.iterdir()] == ["copy.db"]
    assert sqlite3.connect(out).execute("SELECT x FROM t").fetchall() == [(7,)]
