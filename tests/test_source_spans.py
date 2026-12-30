import pytest

from nougen_shards import core, source_spans as sp

TEXT = "The first line.\nThe lens is a 35mm prime.\nThe last line.\n"
QUOTE = "The lens is a 35mm prime."


@pytest.fixture
def shard(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setenv("NOUGEN_VAULT_DIR", str(vault))
    monkeypatch.setenv("NOUGEN_EMBED_AT_CAPTURE", "0")
    monkeypatch.setattr(core, "GLOBAL_DIR", vault)
    core.close_readonly_pool()

    def make(content, **kw):
        r = core.capture("KNOWLEDGE", content[:20], content, tags=["t"], **kw)
        return f"{r['shard_id']}@db{r['db_index']}"
    yield make
    core.close_readonly_pool()


def test_exact_then_moved_then_lost(shard, tmp_path):
    f, ref = tmp_path / "notes.txt", shard("The operator shoots with a 35mm lens.")
    f.write_text(TEXT, encoding="utf-8")
    sp.pin(ref, str(f), QUOTE)
    assert [(x["state"], x["quote"]) for x in sp.sources(ref)] == [(sp.EXACT, QUOTE)]
    f.write_text("New opening, longer than before.\n" + TEXT, encoding="utf-8")
    got = sp.sources(ref)[0]
    assert (got["state"], got["quote"], got["start"]) == (sp.MOVED, QUOTE, TEXT.index(QUOTE) + 33)
    f.write_text(TEXT.replace("35mm", "50mm"), encoding="utf-8")
    got = sp.sources(ref)[0]
    assert (got["state"], got["quote"]) == (sp.LOST, None)
    f.unlink()
    assert sp.sources(ref)[0]["state"] == sp.MISSING


def test_line_endings_do_not_matter(shard, tmp_path):
    f, ref = tmp_path / "n.txt", shard("A fact about line endings.")
    f.write_bytes(TEXT.encode())
    sp.pin(ref, str(f), "line.\nThe lens")
    f.write_bytes(TEXT.replace("\n", "\r\n").encode())
    assert sp.sources(ref)[0]["state"] == sp.EXACT


def test_moved_passage_at_either_end_and_nearest_copy(shard):
    ref = shard("A fact pinned to a page.")
    sp.pin(ref, "https://example.com/a", "tail", text="xx tail")
    for text, at in (("tail", 0), ("tail....tail", 0), ("..............tail", 14)):
        got = sp.sources(ref, text)[0]
        assert (got["state"], got["start"], got["quote"]) == (sp.MOVED, at, "tail")


def test_refuses_absent_repeated_and_unreadable(shard, tmp_path):
    ref = shard("Another fact entirely.")
    with pytest.raises(ValueError, match="not in the source"):
        sp.pin(ref, "https://example.com", "nope", text=TEXT)
    with pytest.raises(ValueError, match="more than once"):
        sp.pin(ref, "https://example.com", "line.", text=TEXT)
    assert sp.pin(ref, "https://example.com", "line.", start=TEXT.rindex("line."), text=TEXT)["start"] == TEXT.rindex("line.")
    with pytest.raises(ValueError, match="cannot read"):
        sp.pin(ref, "https://example.com", "line.")
    with pytest.raises(ValueError, match="no shard"):
        sp.pin("99999@db1", "https://example.com", "x", text="x")


def test_shard_can_be_the_source_and_passage_is_not_stored(shard, tmp_path):
    src, ref = shard("The long original shard says the gate opens at nine sharp."), shard("Gate opens at 9.")
    sp.pin(ref, src, "opens at nine sharp")
    assert sp.sources(ref)[0]["quote"] == "opens at nine sharp"
    raw = (tmp_path / "vault" / "source_spans.db").read_bytes()
    assert b"nine sharp" not in raw


def test_cli_round_trip(shard, tmp_path, capsys):
    f, ref = tmp_path / "n.txt", shard("A command line fact.")
    f.write_text(TEXT, encoding="utf-8")
    assert sp.main(["pin", ref, str(f), "--quote", QUOTE]) == 0
    assert sp.main(["show", ref]) == 0 and QUOTE in capsys.readouterr().out
    f.write_text("gone", encoding="utf-8")
    assert sp.main(["show", ref]) == 1
