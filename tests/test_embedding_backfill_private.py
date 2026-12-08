"""embed backfill must never embed encrypted (private/secret) rows."""
import sqlite3

from nougen_shards import embed_providers
from nougen_shards import embedding_backfill as bf


def _db(tmp_path):
    p = tmp_path / "shards_test.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE shards (id INTEGER PRIMARY KEY, title TEXT, content TEXT, embedding BLOB)")
    c.execute("INSERT INTO shards (title, content) VALUES ('plain', 'an ordinary public body')")
    c.execute("INSERT INTO shards (title, content) VALUES ('secret', 'ngenc1:QUJDREVGR0g=')")
    c.execute("INSERT INTO shards (title, content) VALUES ('empty', NULL)")
    c.commit()
    c.close()
    return p


def test_backfill_skips_encrypted_rows(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(embed_providers, "embed_text",
                        lambda text, model=None: seen.append(text) or [0.1, 0.2, 0.3])
    monkeypatch.setattr(embed_providers, "embed_texts",
                        lambda texts, model=None: [seen.append(t) or [0.1, 0.2, 0.3] for t in texts])
    db = _db(tmp_path)
    bf.backfill_db(str(db), "onnx", execute=True, probe=False, progress=False)
    assert not any("ngenc1:" in t for t in seen)
    rows = dict(sqlite3.connect(db).execute("SELECT title, embedding IS NOT NULL FROM shards").fetchall())
    assert rows["secret"] == 0
    assert rows["plain"] == 1
