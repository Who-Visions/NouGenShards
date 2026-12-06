"""Private search and the ChatGPT importer, end to end through the real core.capture.

Synthetic chats only. The vault fixture mirrors tests/test_private_vault.py: a
temp vault, a fixed test key, and no reach into the OS secret store.
"""
import base64
import json
import sqlite3
import tempfile
from pathlib import Path

import pytest

import nougen_shards.core as shards
from nougen_shards import chatgpt_import as ci
from nougen_shards import private_search as ps
from nougen_shards import private_vault as pv

TEST_KEY_B64 = base64.b64encode(b"\x11" * 32).decode("ascii")
MARKER = "zanzibarquokka"


@pytest.fixture(autouse=True)
def _no_os_secret_store(monkeypatch):
    import nougen_shards.keymaker as km
    monkeypatch.setattr(km, "_protect", lambda value, key=None: value)
    monkeypatch.setattr(km, "_unprotect", lambda stored: stored)


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv(pv.ENV_KEY, TEST_KEY_B64)
    pv.reset_key_cache()
    yield
    pv.reset_key_cache()


@pytest.fixture
def vault(monkeypatch):
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)
        monkeypatch.setattr(shards, "GLOBAL_DIR", temp_path)
        monkeypatch.setattr(shards, "get_db_path",
                            lambda index: temp_path / f"test_shards_{index}.db")
        monkeypatch.setenv("NOUGEN_EMBED_MODEL", "")
        shards.init_db(1)
        yield temp_path


def _conv(cid, title, user_text, assistant_text="Noted."):
    mapping = {
        "root": {"message": None, "parent": None, "children": ["u"]},
        "u": {"message": {"author": {"role": "user"}, "create_time": 1700000000,
                          "content": {"content_type": "text", "parts": [user_text]}},
              "parent": "root", "children": ["a"]},
        "a": {"message": {"author": {"role": "assistant"}, "create_time": 1700000005,
                          "content": {"content_type": "text", "parts": [assistant_text]}},
              "parent": "u", "children": []},
    }
    return {"conversation_id": cid, "title": title, "create_time": 1700000000,
            "current_node": "a", "mapping": mapping}


def _import(tmp_path, convs, **kw):
    path = tmp_path / "conversations.json"
    path.write_text(json.dumps(convs), encoding="utf-8")
    return ci.import_export(path, **kw)


def _all_rows(vault, sql):
    rows = []
    for db in sorted(vault.glob("test_shards_*.db")):
        conn = sqlite3.connect(db)
        try:
            rows += conn.execute(sql).fetchall()
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()
    return rows


def test_import_through_real_capture_is_encrypted_and_never_embedded(vault, tmp_path, monkeypatch):
    embedded = []
    monkeypatch.setattr(shards, "_embed_at_capture_enabled", lambda: True)
    monkeypatch.setattr(shards, "_embed_for_capture",
                        lambda title, content: embedded.append(content) or [0.1, 0.2])
    stats = _import(tmp_path, [_conv("c1", "Roof quote", f"my {MARKER} number is 4111"),
                               _conv("c2", "Garden", f"plants and {MARKER}")])
    assert stats["shards"] == 2 and stats["failed"] == 0
    assert embedded == []                                      # nothing reached an embedder
    rows = _all_rows(vault, "SELECT enc, sensitivity, embedding, title FROM shards")
    assert len(rows) == 2
    assert all(r[0] == 1 and r[1] == "private" and r[2] is None for r in rows)
    assert all("Roof" not in r[3] and "Garden" not in r[3] for r in rows)   # titles hidden
    for f in vault.iterdir():                                  # db, wal and shm alike
        assert MARKER.encode() not in f.read_bytes(), f.name


def test_reimport_is_counted_as_duplicates_not_new(vault, tmp_path):
    convs = [_conv("c1", "Roof quote", f"my {MARKER}")]
    assert _import(tmp_path, convs)["shards"] == 1
    again = _import(tmp_path, convs)
    assert again["shards"] == 0 and again["duplicates"] == 1 and again["failed"] == 0


def test_private_search_finds_words_inside_encrypted_bodies(vault, tmp_path):
    _import(tmp_path, [_conv("c1", "Roof quote", f"my {MARKER} shingles"),
                       _conv("c2", "Garden", "tomatoes and basil")])
    report = ps.search_private(MARKER)
    assert report["error"] is None and report["scanned"] == 2 and report["unreadable"] == 0
    assert [m["title"] for m in report["matches"]] == ["Roof quote"]   # real title, from the body
    assert MARKER in report["matches"][0]["snippet"]
    assert ps.search_private("nonexistentword")["matches"] == []       # negative control
    assert ps.search_private(f"{MARKER} basil")["matches"] == []       # all words must match


def test_title_hits_rank_above_body_hits(vault, tmp_path):
    _import(tmp_path, [_conv("c1", "Misc", f"a long note mentioning {MARKER} once"),
                       _conv("c2", f"About {MARKER}", f"short {MARKER}")])
    titles = [m["title"] for m in ps.search_private(MARKER)["matches"]]
    assert titles == [f"About {MARKER}", "Misc"]


def test_limit_total_and_tag_filter(vault, tmp_path):
    _import(tmp_path, [_conv(f"c{i}", f"Chat {i}", f"{MARKER} number {i}") for i in range(4)])
    shards.capture("NOTE", "other", f"{MARKER} but a different kind of shard", ["diary"],
                   sensitivity="private")
    everything = ps.search_private(MARKER, limit=2)
    assert len(everything["matches"]) == 2 and everything["total_matches"] == 5
    only_chats = ps.search_private(MARKER, limit=10, tag="chatgpt-import")
    assert only_chats["total_matches"] == 4


def test_plaintext_shards_are_not_scanned(vault, tmp_path):
    shards.capture("NOTE", "plain", f"{MARKER} stored in the clear", ["note"])
    _import(tmp_path, [_conv("c1", "Roof quote", f"my {MARKER}")])
    report = ps.search_private(MARKER)
    assert report["scanned"] == 1 and report["total_matches"] == 1


def test_long_chat_part_two_still_shows_the_real_title(vault, tmp_path, monkeypatch):
    monkeypatch.setenv("NOUGEN_CHATGPT_CHUNK_CHARS", "600")
    filler = "\n\n".join(["lorem ipsum " * 30] * 8)
    convs = [_conv("c1", "Long planning chat", "start", filler + f"\n\nthe {MARKER} is only here")]
    stats = _import(tmp_path, convs)
    assert stats["shards"] > 2
    match = ps.search_private(MARKER)["matches"][0]
    assert match["title"] == "Long planning chat"


def test_wrong_key_is_counted_not_crashed(vault, tmp_path, monkeypatch):
    _import(tmp_path, [_conv("c1", "Roof quote", f"my {MARKER}")])
    monkeypatch.setattr(pv, "load_key", lambda create=True: b"\x22" * 32)
    report = ps.search_private(MARKER)
    assert report["matches"] == [] and report["unreadable"] == 1 and report["error"] is None


def test_missing_key_and_empty_query_report_errors(vault, tmp_path, monkeypatch):
    _import(tmp_path, [_conv("c1", "Roof quote", f"my {MARKER}")])
    assert "at least one word" in ps.search_private("   !!  ")["error"]
    monkeypatch.setattr(pv, "load_key",
                        lambda create=True: (_ for _ in ()).throw(RuntimeError("no key")))
    report = ps.search_private(MARKER)
    assert report["matches"] == [] and "vault key unavailable" in report["error"]


def test_cli_output_and_exit_codes(vault, tmp_path, capsys):
    import argparse
    _import(tmp_path, [_conv("c1", "Roof quote", f"my {MARKER} shingles")])
    ns = argparse.Namespace(query=MARKER, limit=None, json=False)
    assert ps.run_cli(ns) == 0
    out = capsys.readouterr().out
    assert "1 match(es) in 1 encrypted shard(s)" in out and "Roof quote" in out
    ns.json = True
    assert ps.run_cli(ns) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["matches"][0]["title"] == "Roof quote"   # stdout stays pure JSON
    assert "DECRYPTED" in captured.err and "plaintext" in captured.err
    assert ps.run_cli(argparse.Namespace(query="", limit=None, json=False)) == 1


def test_search_flag_routes_to_private_search(vault, tmp_path, monkeypatch, capsys):
    from nougen_shards import cli
    import argparse
    _import(tmp_path, [_conv("c1", "Roof quote", f"my {MARKER}")])
    args = argparse.Namespace(query=MARKER, private=True, limit=5, json=False)

    def node_must_not_run(*a, **k):
        raise AssertionError("--private reached the warm node")

    monkeypatch.setattr(cli, "_search_via_node", node_must_not_run)   # ordering stays pinned
    with pytest.raises(SystemExit) as done:
        cli.cmd_search(args)
    assert done.value.code == 0
    assert "Roof quote" in capsys.readouterr().out


def test_unsearchable_databases_are_reported_not_hidden(vault, tmp_path, monkeypatch, capsys):
    import argparse
    _import(tmp_path, [_conv("c1", "Roof quote", f"my {MARKER}")])

    def locked(index):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(shards, "get_connection", locked)
    report = ps.search_private(MARKER)
    assert report["matches"] == [] and report["scanned"] == 0
    assert report["skipped"] and "locked" in report["skipped"][0]["error"]
    code = ps.run_cli(argparse.Namespace(query=MARKER, limit=None, json=False))
    assert "could not be searched" in capsys.readouterr().out
    assert code == 2                      # a miss with a skipped database is not a clean "absent"
    assert ps.run_cli(argparse.Namespace(query=MARKER, limit=None, json=True)) == 2


def test_database_without_enc_column_is_not_a_problem(vault, tmp_path):
    old = sqlite3.connect(vault / "test_shards_2.db")
    old.execute("CREATE TABLE shards (id INTEGER PRIMARY KEY, timestamp TEXT, title TEXT, "
                "content TEXT, tags TEXT)")
    old.commit()
    old.close()
    _import(tmp_path, [_conv("c1", "Roof quote", f"my {MARKER}")])
    report = ps.search_private(MARKER)
    assert report["skipped"] == [] and report["total_matches"] == 1


def test_tag_filter_matches_literally_not_as_a_wildcard(vault, tmp_path):
    _import(tmp_path, [_conv("c1", "Roof quote", f"my {MARKER}")])
    assert ps.search_private(MARKER, tag="chatgpt-import")["total_matches"] == 1
    assert ps.search_private(MARKER, tag="chatgpt_import")["total_matches"] == 0   # _ is not a wildcard
    assert ps.search_private(MARKER, tag="chat%")["total_matches"] == 0            # nor is %


def test_snippet_width_is_capped(vault, tmp_path, monkeypatch):
    _import(tmp_path, [_conv("c1", "Roof quote", f"{MARKER} " + "word " * 3000)])
    monkeypatch.setenv("NOUGEN_PRIVATE_SNIPPET_CHARS", "1000000")
    snippet = ps.search_private(MARKER)["matches"][0]["snippet"]
    assert len(snippet) <= 2000 + 6


def test_snippet_is_centred_when_lowercasing_changes_length():
    text = "\u0130" * 400 + " the target word is here " + "x" * 400   # U+0130 lower() is 2 chars
    assert "target" in ps._snippet(text, ["target"], 220)


def test_explicit_domain_is_an_exclusive_boundary(vault):
    shards.capture("NOTE", "alpha", f"{MARKER} belongs to project alpha", ["x"],
                   sensitivity="private", domain_key="project-a")
    shards.capture("NOTE", "bravo", f"{MARKER} belongs to project bravo", ["x"],
                   sensitivity="private", domain_key="project-b")
    both = ps.search_private(MARKER)
    assert both["total_matches"] == 2
    only_a = ps.search_private(MARKER, domain="project-a")
    assert [m["snippet"].split()[1] for m in only_a["matches"]] == ["belongs"] and only_a["total_matches"] == 1
    assert "project alpha" in only_a["matches"][0]["snippet"]
    assert "bravo" not in json.dumps(only_a)                          # the other project never leaks
    assert ps.search_private(MARKER, domain="no-such-project")["total_matches"] == 0


def test_cli_passes_the_domain_through(vault, capsys):
    import argparse
    shards.capture("NOTE", "alpha", f"{MARKER} alpha text", ["x"], sensitivity="private",
                   domain_key="project-a")
    shards.capture("NOTE", "bravo", f"{MARKER} bravo text", ["x"], sensitivity="private",
                   domain_key="project-b")
    assert ps.run_cli(argparse.Namespace(query=MARKER, limit=None, json=False, domain="project-b")) == 0
    out = capsys.readouterr().out
    assert "in domain 'project-b'" in out and "bravo" in out and "alpha" not in out
