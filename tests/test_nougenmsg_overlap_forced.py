import json
import sqlite3
import threading

from nougen_shards.nougenmsg import NouGenMsgBus


def _write(path, message_id):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"message_id": message_id, "sender": "claude",
                                "text": "forced overlap phrase", "timestamp": "2026-10-25T18:00:00Z"}),
                    encoding="utf-8")


def test_forced_overlap_cannot_duplicate_fts_rows(tmp_path, monkeypatch):
    """Both builders are held at a barrier right after the FTS tables exist, i.e. before the
    messages_meta snapshot. Without a write lock taken first, both then see every file as new
    and both insert it, so FTS rows exceed distinct files. With the lock, one builder waits or
    falls back to the existing index and no row is duplicated."""
    inbox = tmp_path / "codex"
    monkeypatch.setenv("NOUGEN_CODEX_INBOX", str(inbox))
    monkeypatch.setenv("NOUGEN_ROOT", str(tmp_path / "home"))
    for i in range(20):
        _write(inbox / f"m{i}.json", f"forced-{i}")

    gate = threading.Barrier(2, timeout=10)
    real_init = NouGenMsgBus._init_msg_fts5.__func__

    def init_then_wait(cls, conn):
        real_init(cls, conn)
        conn.commit()
        try:
            gate.wait()
        except threading.BrokenBarrierError:
            pass

    monkeypatch.setattr(NouGenMsgBus, "_init_msg_fts5", classmethod(init_then_wait))

    def run():
        NouGenMsgBus.search_messages("forced overlap", target="codex", limit=40, timeout_s=10, as_contract=True)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    with sqlite3.connect(tmp_path / "home" / "cache" / "nougenmsg_index.db") as conn:
        rows = conn.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0]
        files = conn.execute("SELECT COUNT(DISTINCT file_path) FROM messages_fts").fetchone()[0]
    assert rows == files, f"{rows} FTS rows for {files} files"
