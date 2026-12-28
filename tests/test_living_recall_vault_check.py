"""The real-vault comparison must leave the vault alone and hold on a loss."""
import hashlib
import socket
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


def _run(n=50, recall=0.8, asked=50, incomplete=0):
    return {"known": {"n": n, "recall@5": recall, "mrr": recall}, "asked": asked, "incomplete": incomplete}


@pytest.mark.parametrize("run, reasons", [
    (_run(), 0),
    (_run(recall=0.0), 1),       # both orders find nothing: equal, and worthless
    (_run(n=10), 1),
    ({"known": {}, "asked": 50, "incomplete": 50}, 2),
    (_run(incomplete=6), 1),
])
def test_a_run_that_proves_nothing_does_not_pass(run, reasons):
    assert len(check.unproven(run)) == reasons


def test_questions_never_leave_this_machine(monkeypatch):
    from nougen_shards import embedding_backfill
    dialled = []
    monkeypatch.setattr(socket.socket, "connect", lambda self, address: dialled.append(address))
    monkeypatch.setattr(socket.socket, "connect_ex", lambda self, address: dialled.append(address))
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("NOUGEN_QUERY_EMBED", "1")
    monkeypatch.setattr(embedding_backfill, "ollama_host", lambda: "http://192.0.2.10:11434")
    check.stay_on_this_machine()
    assert check.os.environ["NOUGEN_QUERY_EMBED"] == "0" and "HTTPS_PROXY" not in check.os.environ
    with socket.socket() as s:
        for address in (("192.0.2.10", 11434), ("embed.example", 443), ("10.0.0.5", 80)):
            with pytest.raises(ConnectionRefusedError):
                s.connect(address)
        s.connect(("127.0.0.1", 11434))
    assert dialled == [("127.0.0.1", 11434)]


def test_sensitive_and_encrypted_shards_are_never_asked_about(tmp_path):
    core = _Core(tmp_path)
    conn = sqlite3.connect(core.get_db_path(1))
    conn.execute("CREATE TABLE shards(id INTEGER PRIMARY KEY, title TEXT, content TEXT, tags TEXT, "
                 "event_type TEXT, enc INTEGER, sensitivity TEXT)")
    rows = [("parcel scanner channel", "normal", 0, ""), ("parcel scanner channel moved", "normal", 0, 1),
            ("clinic visit reminder", "private", 0, ""), ("clinic visit reminder moved", "normal", 0, 3),
            ("garage door schedule", "normal", 0, ""), ("garage door schedule moved", "private", 0, 5),
            ("locker shelf number", "normal", 1, ""), ("locker shelf number moved", "normal", 0, 7)]
    for title, sensitivity, enc, target in rows:
        conn.execute("INSERT INTO shards(title, content, tags, event_type, enc, sensitivity) VALUES(?,?,?,?,?,?)",
                     (title, title, f'["supersedes:{target}@db1"]' if target else "[]", "KNOWLEDGE", enc, sensitivity))
    conn.commit()
    conn.close()
    core.get_connection = lambda i: sqlite3.connect(core.get_db_path(i))
    core._capture_machine = lambda: "here"
    core.MAX_DB_COUNT = 1
    assert check.replaced_pairs(core, 9, 1) == [("channel parcel scanner", "2@1", "1@1", "parcel scanner channel")]


@pytest.mark.parametrize("linked, scored, led, both_ways, shown", [
    (0, 0, 0, 0, False),   # no links in the vault
    (5, 0, 0, 0, False),   # links, but every sweep was thrown out
    (5, 5, 0, 0, False),   # scored, and the new one never led: equal zeros are not a pass
    (5, 5, 3, 0, False),   # led, but the old one can no longer be found
    (5, 5, 3, 1, True),
])
def test_the_promise_is_reported_apart_from_the_loss_check(linked, scored, led, both_ways, shown):
    said = check.replacement({"linked_pairs": linked, "pairs": scored, "pairs_new_first": led, "both_ways": both_ways})
    assert said.startswith("shown") is shown


def test_the_built_in_example_needs_the_ranking(monkeypatch):
    from nougen_shards import core, living_rank
    assert check.example_passes(core)
    monkeypatch.setattr(living_rank, "on", lambda *a: False)
    assert not check.example_passes(core)
