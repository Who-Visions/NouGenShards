"""ChatGPT export importer: synthetic data only."""
import json
import zipfile

import pytest

from nougen_shards import chatgpt_import as ci


def _conv(cid="c1", title="Trip budget", extra_branch=True):
    mapping = {
        "root": {"message": None, "parent": None, "children": ["s"]},
        "s": {"message": {"author": {"role": "system"}, "content": {"parts": ["sys"]}},
              "parent": "root", "children": ["u1"]},
        "u1": {"message": {"author": {"role": "user"}, "create_time": 1700000000,
                           "content": {"content_type": "text", "parts": ["hello there"]}},
               "parent": "s", "children": ["a1", "a_old"]},
        "a1": {"message": {"author": {"role": "assistant"}, "create_time": 1700000005,
                           "content": {"parts": ["kept answer", {"asset": "img"}]}},
               "parent": "u1", "children": []},
    }
    if extra_branch:
        mapping["a_old"] = {
            "message": {"author": {"role": "assistant"}, "create_time": 1700000002,
                        "content": {"parts": ["discarded answer"]}},
            "parent": "u1", "children": []}
    return {"conversation_id": cid, "title": title, "create_time": 1700000000,
            "current_node": "a1", "mapping": mapping}


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, event, title, content, tags, **kw):
        self.calls.append({"event": event, "title": title, "content": content, "tags": tags, **kw})
        return True


def _write(tmp_path, convs, as_zip=False):
    if as_zip:
        p = tmp_path / "export.zip"
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("conversations.json", json.dumps(convs))
            zf.writestr("user.json", "{}")
        return p
    p = tmp_path / "conversations.json"
    p.write_text(json.dumps(convs), encoding="utf-8")
    return p


def test_active_branch_only_and_roles():
    body = ci.transcript(_conv())
    assert "hello there" in body and "kept answer" in body
    assert "discarded answer" not in body and "sys" not in body.split("\n", 1)[1]


@pytest.mark.parametrize("as_zip", [False, True])
def test_import_defaults_private_and_hides_title(tmp_path, as_zip):
    rec = Recorder()
    stats = ci.import_export(_write(tmp_path, [_conv()], as_zip), capture=rec)
    assert stats == {"conversations": 1, "skipped_empty": 0, "shards": 1,
                     "duplicates": 0, "failed": 0}
    call = rec.calls[0]
    assert call["sensitivity"] == "private"
    assert "Trip budget" not in call["title"]          # title stays out of plaintext
    assert "Trip budget" in call["content"]            # ...and inside the encrypted body
    assert call["original_timestamp"].startswith("2023-11-14")
    assert call["source_uri"] == "chatgpt://conversation/c1#part1"


def test_folder_input_and_keep_titles(tmp_path):
    _write(tmp_path, [_conv()])
    rec = Recorder()
    ci.import_export(tmp_path, capture=rec, keep_titles=True)
    assert rec.calls[0]["title"] == "Trip budget"


def test_dry_run_writes_nothing_and_empty_is_skipped(tmp_path):
    empty = {"conversation_id": "e", "title": "x", "mapping": {}, "current_node": None}
    rec = Recorder()
    stats = ci.import_export(_write(tmp_path, [_conv(), empty]), capture=rec, dry_run=True)
    assert rec.calls == []
    assert stats["shards"] == 1 and stats["skipped_empty"] == 1


def test_long_conversation_chunks(tmp_path, monkeypatch):
    monkeypatch.setenv("NOUGEN_CHATGPT_CHUNK_CHARS", "600")
    conv = _conv(extra_branch=False)
    conv["mapping"]["a1"]["message"]["content"]["parts"] = ["\n\n".join(["word " * 40] * 10)]
    rec = Recorder()
    stats = ci.import_export(_write(tmp_path, [conv]), capture=rec)
    assert stats["shards"] > 1
    assert all(len(c["content"]) <= 600 for c in rec.calls)
    assert rec.calls[0]["title"].endswith(f"(part 1/{stats['shards']})")


def test_missing_current_node_falls_back_to_newest_leaf():
    conv = _conv()
    conv["current_node"] = "gone"
    assert "kept answer" in ci.transcript(conv)


def test_bad_inputs(tmp_path):
    with pytest.raises(FileNotFoundError):
        ci.load_export(tmp_path / "nope.json")
    bad = tmp_path / "conversations.json"
    bad.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError):
        ci.load_export(bad)
    with pytest.raises(ValueError):
        ci.import_export(bad, sensitivity="public", capture=Recorder())


def test_failed_capture_is_counted(tmp_path):
    stats = ci.import_export(_write(tmp_path, [_conv()]), capture=lambda *a, **k: False)
    assert stats["failed"] == 1 and stats["shards"] == 0


class _Falsy(dict):
    """Stands in for core.CaptureResult: a dict whose truth is `captured`."""
    def __bool__(self):
        return bool(self.get("captured"))


@pytest.mark.parametrize("result,key", [
    (_Falsy(captured=False, reason="duplicate"), "duplicates"),
    (_Falsy(captured=False, reason="error"), "failed"),
    (None, "failed"),
    (_Falsy(captured=True, reason="written"), "shards"),
])
def test_capture_result_truthiness_drives_counts(tmp_path, result, key):
    stats = ci.import_export(_write(tmp_path, [_conv()]), capture=lambda *a, **k: result)
    assert stats[key] == 1
    assert sum(stats[k] for k in ("shards", "duplicates", "failed")) == 1
