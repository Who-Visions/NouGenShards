"""Deferred redaction of LOCAL_VAULT bodies: same output, no readable raw form.

Measured on blade 2026-12-25: one federated search for 5 rows redacted 5.94M
characters across 56 candidate rows from 45 stores (13.2 of 17.7 sweep seconds,
GIL held) and the weighted merge kept at most 5 of them. The sweep now hands
bodies back deferred and federation redacts only what survives its cut.

These tests pin the two things that change must never break:

1. A caller gets exactly the rows it got before, redacted.
2. A deferred body has no path to its raw text: not str, not repr, not pickle,
   not copy, not JSON.
"""
# pylint: disable=protected-access
import concurrent.futures
import copy
import json
import pickle
import sqlite3
import time

import pytest

import nougen_shards.brain_scan.redaction as redaction
from nougen_shards import core, federation, keymaker
from nougen_shards.connectors import local_vault
from nougen_shards.connectors.local_vault import DeferredRedaction, materialize_bodies

# Built at run time so no token-shaped literal sits in the repo. Same shape the
# read-path test uses; it is not a real credential.
FAKE_TOKEN = "ntn_" + "5433204355" + "a" * 36
MARKER = "<REDACTED_NOTION_TOKEN>"
SECRET_BODY = f"const notion = new Client({{ auth: '{FAKE_TOKEN}' }}); zebra"


@pytest.fixture
def vault(tmp_path, monkeypatch):
    """A registered side store with one secret-bearing body and two clean ones."""
    monkeypatch.setenv("NOUGEN_LOCAL_VAULT_ROOTS", str(tmp_path))
    monkeypatch.delenv(local_vault.ENV_DEFER_REDACTION, raising=False)
    path = tmp_path / "docs_vault.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE docs (title TEXT, content TEXT)")
    conn.executemany("INSERT INTO docs VALUES (?, ?)", [
        ("zebra client setup", SECRET_BODY),
        ("zebra notes", "plain zebra notes with nothing sensitive"),
        ("zebra empty", ""),
    ])
    conn.commit()
    conn.close()
    return {"id": 1, "path": str(path), "table_name": "docs",
            "title_col": "title", "content_col": "content"}


def test_deferred_body_has_no_readable_raw_form():
    body = DeferredRedaction(f"auth: '{FAKE_TOKEN}'")

    assert FAKE_TOKEN not in repr(body)
    assert "pending" in repr(body)
    with pytest.raises(TypeError):
        pickle.dumps(body)
    with pytest.raises(TypeError):
        copy.copy(body)
    with pytest.raises(TypeError):
        copy.deepcopy({"content": body})
    with pytest.raises(TypeError):
        json.dumps({"content": body})

    text = str(body)
    assert FAKE_TOKEN not in text
    assert MARKER in text
    assert body.resolve() == text
    assert "resolved" in repr(body)


def _attribute_dump(obj):
    """What a generic serialiser sees: every slot value, stringified."""
    return " ".join(repr(getattr(obj, name, None)) for name in type(obj).__slots__)


def test_deferred_body_holds_the_raw_text_in_no_attribute():
    """A JSON ``default`` or debug dump that walks slots must find no body."""
    body = DeferredRedaction(f"auth: '{FAKE_TOKEN}'")
    assert not hasattr(body, "__dict__")
    assert FAKE_TOKEN not in _attribute_dump(body)
    leaked = json.dumps({"content": body}, default=_attribute_dump)
    assert FAKE_TOKEN not in leaked

    body.resolve()
    # After resolution the only text it holds is the redacted one.
    assert FAKE_TOKEN not in _attribute_dump(body)
    assert MARKER in _attribute_dump(body)


def test_deferred_body_withholds_when_the_redactor_returns_a_non_string(monkeypatch):
    monkeypatch.setattr(local_vault, "_redact", lambda _text: None)
    text = DeferredRedaction(f"auth: '{FAKE_TOKEN}'").resolve()
    assert "WITHHELD" in text


def test_deferred_body_withholds_when_redaction_raises_past_the_helper(monkeypatch):
    def boom(_text):
        raise RuntimeError("helper exploded")

    monkeypatch.setattr(local_vault, "_redact", boom)
    text = DeferredRedaction(f"auth: '{FAKE_TOKEN}'").resolve()
    assert FAKE_TOKEN not in text
    assert "WITHHELD" in text


def test_concurrent_resolve_redacts_once(monkeypatch):
    """Eight readers of one deferred body cost one redaction, not eight."""
    calls = []
    real = local_vault._redact

    def counting(text):
        calls.append(1)
        time.sleep(0.05)
        return real(text)

    monkeypatch.setattr(local_vault, "_redact", counting)
    body = DeferredRedaction(f"auth: '{FAKE_TOKEN}'")
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        out = list(pool.map(lambda _n: body.resolve(), range(8)))
    assert len(calls) == 1
    assert len(set(out)) == 1
    assert FAKE_TOKEN not in out[0]


def test_deferred_body_withholds_when_the_redactor_cannot_run(monkeypatch):
    def boom(_content):
        raise RuntimeError("redactor exploded")

    monkeypatch.setattr(redaction, "redact_content", boom)
    text = DeferredRedaction(f"auth: '{FAKE_TOKEN}'").resolve()
    assert FAKE_TOKEN not in text
    assert "WITHHELD" in text


def test_deferred_sweep_equals_eager_sweep_after_materialize(vault):
    eager = local_vault.query_local_vaults("zebra", [vault], limit=5)
    lazy = local_vault.query_local_vaults("zebra", [vault], limit=5, defer_bodies=True)

    assert len(eager) == 3
    deferred = [r for r in lazy if isinstance(r["content"], DeferredRedaction)]
    # The empty body stays a plain string; the two real bodies are deferred.
    assert len(deferred) == 2
    assert all(FAKE_TOKEN not in r["title"] for r in lazy)

    materialize_bodies(lazy)
    assert lazy == eager
    assert all(isinstance(r["content"], str) for r in lazy)
    assert not any(FAKE_TOKEN in r["content"] for r in lazy)
    assert any(MARKER in r["content"] for r in lazy)
    # Idempotent: a second pass changes nothing.
    assert materialize_bodies(lazy) == eager


def test_default_sweep_still_returns_redacted_strings(vault):
    """A direct caller that never asked for deferral must never see one."""
    rows = local_vault.query_local_vaults("zebra", [vault], limit=5)
    assert all(isinstance(r["content"], str) for r in rows)
    assert not any(FAKE_TOKEN in r["content"] for r in rows)


def test_deferred_sweep_redacts_bodies_only_when_materialized(vault, monkeypatch):
    calls = []
    real = redaction.redact_content

    def counting(content):
        calls.append(len(content or ""))
        return real(content)

    monkeypatch.setattr(redaction, "redact_content", counting)
    rows = local_vault.query_local_vaults("zebra", [vault], limit=5, defer_bodies=True)
    # Titles only: three rows, three title redactions, zero bodies.
    assert len(calls) == 3

    keep = [r for r in rows if isinstance(r["content"], DeferredRedaction)][:1]
    materialize_bodies(keep)
    assert len(calls) == 4


def _federate(monkeypatch, vault):
    monkeypatch.delenv("NOUGEN_LOCAL_ONLY", raising=False)
    monkeypatch.setattr(core, "active_tenant_id", lambda: "owner")
    monkeypatch.setattr(core, "retrieve", lambda *a, **k: [])
    monkeypatch.setattr(keymaker, "list_external_dbs", lambda: [])
    monkeypatch.setattr(keymaker, "list_cloud_nodes", lambda: [])
    monkeypatch.setattr(keymaker, "list_local_vaults", lambda: [vault])
    return federation.federated_retrieve("zebra", limit=5)


def _comparable(rows):
    # ids are int for core rows and str for vault rows; compare as text.
    return sorted((str(r["id"]), r["title"], r["content"]) for r in rows)


def test_federated_rows_leave_redacted_and_serialisable(vault, monkeypatch):
    rows = _federate(monkeypatch, vault)

    assert len(rows) == 3
    assert all(isinstance(r["content"], str) for r in rows)
    dumped = json.dumps(list(rows))
    assert FAKE_TOKEN not in dumped
    assert MARKER in dumped


def test_federated_output_is_the_same_with_deferral_off(vault, monkeypatch):
    deferred = _comparable(_federate(monkeypatch, vault))
    monkeypatch.setenv(local_vault.ENV_DEFER_REDACTION, "0")
    assert local_vault.defer_redaction_enabled() is False
    assert _comparable(_federate(monkeypatch, vault)) == deferred


def test_federation_redacts_only_the_rows_it_keeps(vault, monkeypatch):
    calls = []
    real = redaction.redact_content

    def counting(content):
        calls.append(len(content or ""))
        return real(content)

    monkeypatch.setattr(redaction, "redact_content", counting)
    monkeypatch.delenv("NOUGEN_LOCAL_ONLY", raising=False)
    monkeypatch.setattr(core, "active_tenant_id", lambda: "owner")
    monkeypatch.setattr(core, "retrieve", lambda *a, **k: [])
    monkeypatch.setattr(keymaker, "list_external_dbs", lambda: [])
    monkeypatch.setattr(keymaker, "list_cloud_nodes", lambda: [])
    monkeypatch.setattr(keymaker, "list_local_vaults", lambda: [vault])

    rows = federation.federated_retrieve("zebra", limit=1)
    assert len(rows) == 1
    # Three titles, plus at most one body: the row that survived the cut.
    assert len(calls) <= 4
    assert isinstance(rows[0]["content"], str)
    assert FAKE_TOKEN not in rows[0]["content"]


def test_mixed_lanes_keep_core_rows_intact_and_vault_rows_redacted(vault, monkeypatch):
    """Core rows carry plain strings; materialising must leave them alone."""
    core_row = {"id": 7, "_db_index": 1, "title": "core zebra shard",
                "content": "curated core body", "file_hash": "corehash",
                "event_type": "KNOWLEDGE"}
    monkeypatch.delenv("NOUGEN_LOCAL_ONLY", raising=False)
    monkeypatch.setattr(core, "active_tenant_id", lambda: "owner")
    monkeypatch.setattr(core, "retrieve", lambda *a, **k: [dict(core_row)])
    monkeypatch.setattr(keymaker, "list_external_dbs", lambda: [])
    monkeypatch.setattr(keymaker, "list_cloud_nodes", lambda: [])
    monkeypatch.setattr(keymaker, "list_local_vaults", lambda: [vault])

    rows = federation.federated_retrieve("zebra", limit=4)
    assert len(rows) == 4
    assert all(isinstance(r["content"], str) for r in rows)
    assert rows[0]["content"] == "curated core body"
    assert FAKE_TOKEN not in json.dumps(list(rows))


def test_vault_lane_failure_returns_no_deferred_rows(vault, monkeypatch):
    """A sweep that raises degrades to no vault rows, never to raw ones."""
    def boom(*_a, **_k):
        raise RuntimeError("sweep exploded")

    monkeypatch.delenv("NOUGEN_LOCAL_ONLY", raising=False)
    monkeypatch.setattr(core, "active_tenant_id", lambda: "owner")
    monkeypatch.setattr(core, "retrieve", lambda *a, **k: [])
    monkeypatch.setattr(keymaker, "list_external_dbs", lambda: [])
    monkeypatch.setattr(keymaker, "list_cloud_nodes", lambda: [])
    monkeypatch.setattr(keymaker, "list_local_vaults", lambda: [vault])
    monkeypatch.setattr(federation, "query_local_vaults", boom)

    rows = federation.federated_retrieve("zebra", limit=5)
    assert not any(isinstance(r.get("content"), DeferredRedaction) for r in rows)
    json.dumps(list(rows))


def test_unmaterialised_row_fails_json_instead_of_leaking(vault):
    """The whole row, not just the bare object, must refuse to serialise."""
    rows = local_vault.query_local_vaults("zebra", [vault], limit=5, defer_bodies=True)
    deferred = [r for r in rows if isinstance(r["content"], DeferredRedaction)]
    assert deferred
    for row in deferred:
        with pytest.raises(TypeError):
            json.dumps(row)
    assert FAKE_TOKEN not in repr(rows)


def _federate_with_core(monkeypatch, vault, core_rows, limit):
    monkeypatch.delenv("NOUGEN_LOCAL_ONLY", raising=False)
    monkeypatch.setattr(core, "active_tenant_id", lambda: "owner")
    monkeypatch.setattr(core, "retrieve", lambda *a, **k: [dict(r) for r in core_rows])
    monkeypatch.setattr(keymaker, "list_external_dbs", lambda: [])
    monkeypatch.setattr(keymaker, "list_cloud_nodes", lambda: [])
    monkeypatch.setattr(keymaker, "list_local_vaults", lambda: [vault])
    return federation.federated_retrieve("zebra", limit=limit)


def test_secret_row_dropped_by_the_cut_never_appears(vault, monkeypatch):
    """A secret-bearing vault row ranked below the cut leaves no trace."""
    core_rows = [{"id": 7, "_db_index": 1, "title": "core zebra shard",
                  "content": "curated core body", "file_hash": "corehash",
                  "event_type": "KNOWLEDGE"}]
    rows = _federate_with_core(monkeypatch, vault, core_rows, limit=1)
    assert len(rows) == 1
    assert rows[0]["content"] == "curated core body"
    dumped = json.dumps(list(rows))
    assert FAKE_TOKEN not in dumped
    assert FAKE_TOKEN not in repr(list(rows))


def test_duplicate_file_hash_across_lanes_matches_eager(vault, monkeypatch):
    """A core row and a vault row with one file_hash merge the same way, deferred or not."""
    core_rows = [{"id": 9, "_db_index": 2, "title": "core copy of the client setup",
                  "content": "curated summary, no secret", "event_type": "KNOWLEDGE",
                  "file_hash": local_vault._stable_hash(SECRET_BODY)}]
    deferred = _comparable(_federate_with_core(monkeypatch, vault, core_rows, limit=5))
    assert all(isinstance(content, str) for _id, _title, content in deferred)
    assert not any(FAKE_TOKEN in content for _id, _title, content in deferred)

    monkeypatch.setenv(local_vault.ENV_DEFER_REDACTION, "0")
    eager = _comparable(_federate_with_core(monkeypatch, vault, core_rows, limit=5))
    assert deferred == eager


# --- redaction after the cut is bounded by the recall deadline ---------------
# Review of PR 1375 (phoebus, 2026-12-25): a date-bounded /search asks for up to
# 250 rows, so "at most limit bodies" was not a bound on the work done after the
# lanes were collected, and the overrun was not reported.

def test_withhold_drops_raw_text_without_redacting(monkeypatch):
    calls = []
    monkeypatch.setattr(local_vault, "_redact", lambda text: calls.append(1) or "x")
    body = DeferredRedaction(SECRET_BODY)

    assert body.withhold() == local_vault.WITHHELD_OVER_BUDGET
    assert str(body) == local_vault.WITHHELD_OVER_BUDGET
    assert body.resolve() == local_vault.WITHHELD_OVER_BUDGET
    assert calls == []
    assert FAKE_TOKEN not in _attribute_dump(body)


def test_withhold_after_resolve_keeps_the_redacted_text():
    body = DeferredRedaction(SECRET_BODY)
    redacted = body.resolve()

    assert body.withhold() == redacted
    assert MARKER in redacted


def test_materialize_withholds_every_body_past_the_deadline():
    rows = [{"id": i, "content": DeferredRedaction(SECRET_BODY)} for i in range(3)]
    stats = {}

    materialize_bodies(rows, deadline=time.monotonic() - 1, stats=stats)

    assert [r["content"] for r in rows] == [local_vault.WITHHELD_OVER_BUDGET] * 3
    assert stats == {"redacted": 0, "withheld": 3}
    assert FAKE_TOKEN not in json.dumps(rows)


def test_materialize_stops_redacting_once_a_slow_redactor_spends_the_budget(monkeypatch):
    """A fake clock that each redaction advances by one second: with 2.5
    seconds of budget, three bodies are redacted and the rest are withheld."""
    clock = [0.0]

    class _Clock:
        def __getattr__(self, name):
            return getattr(time, name)

        @staticmethod
        def monotonic():
            return clock[0]

    real_redact = local_vault._redact

    def slow_redact(text):
        clock[0] += 1.0
        return real_redact(text)

    monkeypatch.setattr(local_vault, "time", _Clock())
    monkeypatch.setattr(local_vault, "_redact", slow_redact)
    rows = [{"id": i, "content": DeferredRedaction(SECRET_BODY)} for i in range(6)]
    stats = {}

    materialize_bodies(rows, deadline=2.5, stats=stats)

    assert stats == {"redacted": 3, "withheld": 3}
    assert all(MARKER in r["content"] for r in rows[:3])
    assert [r["content"] for r in rows[3:]] == [local_vault.WITHHELD_OVER_BUDGET] * 3
    assert FAKE_TOKEN not in json.dumps(rows)


def test_materialize_without_a_deadline_redacts_everything():
    rows = [{"id": i, "content": DeferredRedaction(SECRET_BODY)} for i in range(4)]
    stats = {}

    materialize_bodies(rows, stats=stats)

    assert stats == {"redacted": 4, "withheld": 0}
    assert all(MARKER in r["content"] for r in rows)


def test_materialize_floor_reads_the_environment(monkeypatch):
    monkeypatch.delenv(local_vault.ENV_MATERIALIZE_FLOOR_S, raising=False)
    fallback = local_vault.materialize_floor_s()
    assert fallback >= 0

    monkeypatch.setenv(local_vault.ENV_MATERIALIZE_FLOOR_S, "0")
    assert local_vault.materialize_floor_s() == 0
    monkeypatch.setenv(local_vault.ENV_MATERIALIZE_FLOOR_S, "2.5")
    assert local_vault.materialize_floor_s() == 2.5
    for bad in ("soon", "-1"):
        monkeypatch.setenv(local_vault.ENV_MATERIALIZE_FLOOR_S, bad)
        assert local_vault.materialize_floor_s() == fallback


def test_federation_withholds_and_reports_bodies_past_the_recall_deadline(vault, monkeypatch):
    """Slow redactor, deadline spent after the first kept body: the next
    body leaves withheld, never raw, and the recall says so. The fixture has
    two deferred bodies; its third row is empty and is never deferred."""
    import threading

    real_monotonic = time.monotonic
    jump = [0.0]
    real_redact = local_vault._redact

    def slow_redact(text):
        # Titles are redacted on the lane's pool thread. Bodies are redacted on
        # the caller's thread after the cut; each one costs an hour of clock.
        if threading.current_thread() is threading.main_thread():
            jump[0] += 3600.0
        return real_redact(text)

    monkeypatch.setattr(time, "monotonic", lambda: real_monotonic() + jump[0])
    monkeypatch.setattr(local_vault, "_redact", slow_redact)
    monkeypatch.setenv(local_vault.ENV_MATERIALIZE_FLOOR_S, "0")

    rows = _federate(monkeypatch, vault)

    bodies = [r["content"] for r in rows]
    withheld = [b for b in bodies if b == local_vault.WITHHELD_OVER_BUDGET]
    assert len(rows) == 3
    assert all(isinstance(b, str) for b in bodies)
    assert len(withheld) == 1
    assert "" in bodies
    assert FAKE_TOKEN not in json.dumps(list(rows))
    assert rows.coverage["bodies_withheld"] == 1
    assert rows.coverage["deadline_exceeded"] is True
    assert any(f.get("store") == "lane:vaults" and "withheld" in f.get("error", "")
               for f in rows.coverage["errored"])


def test_federation_reports_nothing_when_bodies_fit_the_deadline(vault, monkeypatch):
    rows = _federate(monkeypatch, vault)

    assert local_vault.WITHHELD_OVER_BUDGET not in [r["content"] for r in rows]
    assert "bodies_withheld" not in rows.coverage
    assert not rows.coverage.get("deadline_exceeded")
