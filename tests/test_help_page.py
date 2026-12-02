"""GET /help: public connect info, never an API map."""
import os
import tempfile

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("gradio")

_tmp = tempfile.mkdtemp(prefix="ngs_help_")
os.environ.setdefault("NGS_NODE_TOKEN", "test-node-token")
os.environ["NOUGEN_HOME"] = _tmp
os.environ["NOUGEN_VAULT_DIR"] = os.path.join(_tmp, ".vault")

import app as node  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


def test_help_is_public_and_describes_how_to_connect():
    r = TestClient(node.app).get("/help")
    assert r.status_code == 200
    body = r.json()
    assert body["connect"]["mcp_endpoint"].endswith("/mcp")
    assert "/health" in body["endpoints"] and "/help" in body["endpoints"]


def test_help_does_not_publish_the_internal_api_map():
    text = TestClient(node.app).get("/help").text
    for hidden in ("/sync/pull", "/sync/", "/agent", "/dav1d", "/capture"):
        assert hidden not in text


def test_help_advertises_the_configured_public_origin(monkeypatch):
    """Behind a proxy the ASGI host/scheme is internal; NGS_PUBLIC_URL must win."""
    monkeypatch.setenv("NGS_PUBLIC_URL", "https://node.example.test/")
    body = TestClient(node.app).get("/help").json()
    assert body["connect"]["mcp_endpoint"] == "https://node.example.test/mcp"


def test_help_honours_forwarded_headers_without_a_configured_origin(monkeypatch):
    monkeypatch.delenv("NGS_PUBLIC_URL", raising=False)
    r = TestClient(node.app).get(
        "/help", headers={"x-forwarded-proto": "https", "x-forwarded-host": "front.example.test"}
    )
    assert r.json()["connect"]["mcp_endpoint"] == "https://front.example.test/mcp"
