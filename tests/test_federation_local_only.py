"""NOUGEN_LOCAL_ONLY keeps a recall inside the active vault.

The sibling-vault, external-DB and cloud registries are machine-wide, so
without this switch a search against a scratch vault still returns rows from
the owner's other stores.
"""
import pytest

from nougen_shards import federation


LOCAL_ROW = {"id": 1, "title": "local", "content": "x", "relevance_score": 1.0,
             "_db_index": 0}


@pytest.fixture
def lanes(monkeypatch):
    """Owner with one external DB, one cloud node and one sibling vault
    registered; each lane records whether it was asked."""
    asked = []
    monkeypatch.setattr(federation.core, "active_tenant_id", lambda: "owner")
    monkeypatch.setattr(federation.core, "retrieve", lambda *a, **k: [dict(LOCAL_ROW)])
    monkeypatch.setattr(federation.keymaker, "list_external_dbs", lambda: [{"name": "ext"}])
    monkeypatch.setattr(federation.keymaker, "list_cloud_nodes", lambda: [{"name": "cloud"}])
    monkeypatch.setattr(federation.keymaker, "list_local_vaults", lambda: [{"name": "sibling"}])

    def lane(name):
        def fetch(*a, **k):
            asked.append(name)
            return [{"id": 9, "title": f"from {name}", "content": "y",
                     "relevance_score": 0.5, "_db_index": f"vault_{name}"}]
        return fetch

    monkeypatch.setattr(federation, "query_external_dbs", lane("external"))
    monkeypatch.setattr(federation, "query_cloud_shards", lane("cloud"))
    monkeypatch.setattr(federation, "query_local_vaults", lane("vaults"))
    return asked


def test_control_other_lanes_answer_by_default(lanes, monkeypatch):
    monkeypatch.delenv(federation.LOCAL_ONLY_ENV, raising=False)
    report = {}
    rows = federation.federated_retrieve("q", sweep_report=report)
    assert sorted(lanes) == ["cloud", "external", "vaults"]
    assert any(r["title"].startswith("from ") for r in rows)
    assert "local_only" not in report


@pytest.mark.parametrize("value", ["1", "true", "YES", " on "])
def test_local_only_asks_no_other_lane(lanes, monkeypatch, value):
    monkeypatch.setenv(federation.LOCAL_ONLY_ENV, value)
    report = {}
    rows = federation.federated_retrieve("q", sweep_report=report)
    assert lanes == []
    assert [r["title"] for r in rows] == ["local"]
    assert report["local_only"] is True


@pytest.mark.parametrize("value", ["", "0", "false", "off", "nope"])
def test_falsy_values_do_not_enable_it(monkeypatch, value):
    monkeypatch.setenv(federation.LOCAL_ONLY_ENV, value)
    assert federation.local_only() is False


def test_search_flag_sets_the_switch_and_skips_the_node(monkeypatch):
    from nougen_shards import cli
    import argparse

    monkeypatch.delenv(federation.LOCAL_ONLY_ENV, raising=False)
    monkeypatch.delenv("NOUGEN_VAULT_DIR", raising=False)
    seen = {}

    def fake_retrieve(query, **kw):
        seen["local_only"] = federation.local_only()
        return []

    def node_must_not_run(*a, **k):
        raise AssertionError("local-only search went to the node")

    monkeypatch.setattr(cli.federation, "federated_retrieve", fake_retrieve)
    monkeypatch.setattr(cli, "_search_via_node", node_must_not_run)
    args = argparse.Namespace(query="plain words", semantic=False, provider=None, json=True,
                              domain=None, dual=False, fast=False, no_window=True,
                              local=False, local_only=True)
    try:
        cli.cmd_search(args)
    finally:
        # cmd_search exports the switch for the process; do not leak it.
        import os
        os.environ.pop(federation.LOCAL_ONLY_ENV, None)
    assert seen == {"local_only": True}
