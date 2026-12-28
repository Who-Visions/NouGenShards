"""The real-vault comparison must leave the vault alone and hold on a loss."""
import hashlib
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import living_recall_vault_check as check  # noqa: E402


class _Core:
    MAX_DB_COUNT = 2

    def __init__(self, root):
        self.root = root

    def get_db_path(self, i):
        return self.root / f"grid_{i}.db"


def _score(recall, mrr, first, p95):
    return {"known": {"recall@5": recall, "mrr": mrr}, "pairs_new_first": first, "latency_ms": {"p95": p95}}


def test_copy_leaves_the_vault_byte_for_byte(tmp_path):
    core = _Core(tmp_path / "vault")
    core.root.mkdir()
    conn = sqlite3.connect(core.get_db_path(1))
    conn.execute("CREATE TABLE shards(id INTEGER PRIMARY KEY, title TEXT)")
    conn.execute("INSERT INTO shards(title) VALUES('kept')")
    conn.commit()
    conn.close()
    before = hashlib.sha256(core.get_db_path(1).read_bytes()).hexdigest()
    assert check.copy_vault(core, tmp_path / "copy") == 1
    assert hashlib.sha256(core.get_db_path(1).read_bytes()).hexdigest() == before
    copied = sqlite3.connect(tmp_path / "copy" / "grid_1.db")
    assert copied.execute("SELECT title FROM shards").fetchone() == ("kept",)
    copied.close()
    with pytest.raises(SystemExit):
        check.copy_vault(core, core.root)


@pytest.mark.parametrize("new, reasons", [
    (_score(0.90, 0.80, 10, 120), 0),
    (_score(0.80, 0.80, 10, 120), 1),
    (_score(0.90, 0.70, 10, 120), 1),
    (_score(0.90, 0.80, 4, 120), 1),
    (_score(0.90, 0.80, 10, 400), 1),
])
def test_any_loss_holds_the_release(new, reasons):
    assert len(check.verdict(_score(0.90, 0.80, 5, 100), new)) == reasons


def test_live_mode_cannot_write_and_needs_no_index(tmp_path, monkeypatch):
    from nougen_shards import living_rank
    core = _Core(tmp_path)
    conn = sqlite3.connect(core.get_db_path(1))
    conn.execute("CREATE TABLE shards(id INTEGER PRIMARY KEY, title TEXT, tags TEXT)")
    conn.execute("INSERT INTO shards(title, tags) VALUES('new', '[\"supersedes:1@db1\"]')")
    conn.commit()
    conn.close()
    monkeypatch.setattr(sqlite3, "connect", sqlite3.connect)  # restored after the test
    check.open_read_only(core)
    for opened in (core.get_connection(1), sqlite3.connect(str(core.get_db_path(1)))):
        with pytest.raises(sqlite3.OperationalError):
            opened.execute("INSERT INTO shards(title) VALUES('x')")
        links = opened.execute(f"SELECT id, title, tags FROM shards INDEXED BY {living_rank.LINK_INDEX} "
                               f"WHERE {living_rank.LINK_PREDICATE}")
        assert [r["title"] for r in links] == ["new"]
        opened.close()
    with pytest.raises(sqlite3.OperationalError):
        sqlite3.connect(tmp_path / "not-there.db")
