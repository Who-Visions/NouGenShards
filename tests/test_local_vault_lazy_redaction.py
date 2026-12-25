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
import copy
import json
import pickle
import sqlite3

import pytest

import nougen_shards.brain_scan.redaction as redaction
from nougen_shards import core, federation, keymaker
from nougen_shards.connectors import local_vault
from nougen_shards.connectors.local_vault import DeferredRedaction, materialize_bodies

# Built at run time so no token-shaped literal sits in the repo. Same shape the
# read-path test uses; it is not a real credential.
FAKE_TOKEN = "ntn_" + "5433204355" + "a" * 36
MARKER = "<REDACTED_NOTION_TOKEN>"


@pytest.fixture
def vault(tmp_path, monkeypatch):
    """A registered side store with one secret-bearing body and two clean ones."""
    monkeypatch.setenv("NOUGEN_LOCAL_VAULT_ROOTS", str(tmp_path))
    monkeypatch.delenv(local_vault.ENV_DEFER_REDACTION, raising=False)
    path = tmp_path / "docs_vault.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE docs (title TEXT, content TEXT)")
    conn.executemany("INSERT INTO docs VALUES (?, ?)", [
        ("zebra client setup", f"const notion = new Client({{ auth: '{FAKE_TOKEN}' }}); zebra"),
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
    # The raw text is dropped once redacted: nothing left to leak.
    assert body._raw is None
    assert "resolved" in repr(body)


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
    return sorted((r["id"], r["title"], r["content"]) for r in rows)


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
