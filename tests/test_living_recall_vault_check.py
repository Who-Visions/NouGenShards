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
