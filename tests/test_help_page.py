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
