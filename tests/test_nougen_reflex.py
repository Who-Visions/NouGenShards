"""Native recall: private rows stay hidden, faults are visible, the gate is not fooled."""

import sqlite3, json, sys, pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "tools"))
import nougen_reflex as R


def db(folder, name, rows, extra=True):
    folder.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(folder / name)
    c.execute(
        "create table shards(id integer primary key,title,content,tags,timestamp"
        + (",enc,sensitivity,valid_until)" if extra else ")")
    )
    c.execute(
        "create virtual table shards_fts using fts5(title,content,content='shards',content_rowid='id',tokenize='trigram')"
    )
    for r in rows:
        r = {
            "tags": "",
            "timestamp": "2026-12-31T00",
            "enc": 0,
            "sensitivity": "normal",
            "valid_until": None,
            **r,
        }
        k = [x for x in r if extra or x not in ("enc", "sensitivity", "valid_until")]
        c.execute(
            f"insert into shards({','.join(k)}) values({','.join('?' * len(k))})",
            [r[x] for x in k],
        )
    c.execute("insert into shards_fts(shards_fts) values('rebuild')")
    c.commit()
    c.close()


def titles(h):
    return [x[3] for x in h[0]]


def test_private_encrypted_expired_forgotten_never_shown(tmp_path):
    db(
        tmp_path,
        "a.db",
        [
            dict(title="launcher good", content="x"),
            dict(title="launcher enc", content="x", enc=1),
            dict(title="launcher private", content="x", sensitivity="secret"),
            dict(title="launcher old", content="x", valid_until="2001-01-01"),
            dict(title="launcher gone", content="x", tags='["forgotten"]'),
        ],
    )
    assert titles(R.recall("launcher", tmp_path)) == ["launcher good"]


def test_older_schema_still_read(tmp_path):
    db(tmp_path, "a.db", [dict(title="launcher", content="x")], extra=False)
    assert titles(R.recall("launcher", tmp_path)) == ["launcher"]


def test_broken_db_is_reported_not_hidden(tmp_path, monkeypatch):
    db(tmp_path, "a.db", [dict(title="launcher", content="x")])
    (tmp_path / "b.db").write_bytes(b"junk" * 500)
    monkeypatch.setenv("NOUGEN_VAULT_DIR", str(tmp_path))
    assert "1 UNREADABLE" in R.block("launcher")


def test_vault_discovered(tmp_path, monkeypatch):
    monkeypatch.delenv("NOUGEN_VAULT_DIR", raising=False)
    monkeypatch.setattr(R.Path, "home", lambda: tmp_path)
    assert "DID NOT RUN" in R.block("launcher")
    db(tmp_path / ".nougen/shards", "a.db", [dict(title="launcher", content="x")])
    assert "launcher" in R.block("launcher").split("\n")[1]


def test_odd_text_is_safe(tmp_path):
    db(tmp_path, "a.db", [dict(title="launcher", content="x")])
    for q in ('"', "a OR (b", 'launcher* NEAR/3 " --', "", "\u00e9\u4e2d"):
        assert R.recall(q, tmp_path)[2] == 0


def test_agy_once_per_message(monkeypatch, tmp_path):
    monkeypatch.setattr(R.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(R, "block", lambda t: "B")
    e = {"conversationId": "c", "lastUserInput": "launcher one"}
    assert "injectSteps" in R.prompt(e)
    assert R.prompt(e) == {}
    assert "injectSteps" in R.prompt({**e, "lastUserInput": "launcher two"})


def test_recall_fault_is_visible(monkeypatch):
    monkeypatch.setattr(R, "block", lambda t: 1 / 0)
    assert "DID NOT RUN" in json.dumps(R.prompt({"prompt": "launcher discovery"}))


LIST = '{"attachment":{"addedNames":["mcp__new-id-1__recall_memory","mcp__new-id-1__relay_open_legs"]}}\n'


def g(tmp_path, body, tool):
    t = tmp_path / "t.jsonl"
    t.write_text(body, encoding="utf-8")
    return bool(R.gate({"tool_name": tool, "transcript_path": str(t)}))


def test_gate(tmp_path):
    for tool in ("mcp__any-other-id__search_threads", "Grep", "WebSearch"):
        assert g(tmp_path, LIST, tool)
    for tool in ("mcp__new-id-1__recall_memory", "mcp__new-id-1__relay_open_legs"):
        assert not g(tmp_path, LIST, tool)
    for used in (
        '{"type":"tool_use","id":"t","name":"mcp__new-id-1__recall_memory","input":{}}',
        '{"type":"tool_use","id":"t","name":"Bash","input":{"command":"nougen search x"}}',
    ):
        assert not g(tmp_path, LIST + used, "Grep")


def test_gate_not_fooled_by_talk_about_recall(tmp_path):
    assert g(
        tmp_path, LIST + '{"text":"please use recall_memory or nougen search"}', "Grep"
    )


def test_gate_without_transcript_does_not_block():
    assert R.gate({"tool_name": "Grep"}) == {}


def test_short_reply_gets_no_unrelated_matches(monkeypatch):
    monkeypatch.setattr(R, "block", lambda t: "MATCHES")
    for q in ("Switch it", "Merge it", "yes"):
        assert "too short" in json.dumps(R.prompt({"prompt": q}))
    assert "MATCHES" in json.dumps(R.prompt({"prompt": "check the fleet deploy"}))
