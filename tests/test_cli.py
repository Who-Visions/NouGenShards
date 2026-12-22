import tempfile
import os
"""Tests for the NouGenShards CLI."""
import argparse
import unittest
from unittest.mock import patch, MagicMock, mock_open
import io
import sys
import json
import numpy as np
import nougen_shards.cli as cli
import pytest


@pytest.fixture(autouse=True)
def _no_live_node_search(monkeypatch):
    """`nougen search` asks the warm NGS node first; no test here may reach the host's live node.

    Kept in this file (not conftest.py) so this change shares no file with #1047.
    The node-path tests below opt back in.
    """
    monkeypatch.setenv("NOUGEN_SEARCH_VIA_NODE", "0")

class TestCLI(unittest.TestCase):
    """Test suite for CLI commands."""

    @patch('nougen_shards.cli.shards.init_db')
    def test_cmd_init(self, mock_init):
        """Test the init command.

        Real argparse args, not a bare MagicMock: init now takes --json and
        --no-onboarding, and every MagicMock attribute is truthy, so a loose
        mock silently selects the quiet, skip-onboarding path and asserts
        nothing about the behaviour it means to cover.
        """
        args = argparse.Namespace(json=False, defaults=True, no_onboarding=False)
        with patch('sys.stdout', new=io.StringIO()) as fake_out:
            cli.cmd_init(args)
            self.assertIn("Initializing NouGenMorph", fake_out.getvalue())
            self.assertIn("[IGNITION COMPLETE]", fake_out.getvalue())
            mock_init.assert_called_once()

    @patch('nougen_shards.cli.shards.init_db')
    def test_cmd_init_no_onboarding_skips_discovery(self, mock_init):
        """--no-onboarding still builds the substrate, just without probing."""
        args = argparse.Namespace(json=False, defaults=False, no_onboarding=True)
        with patch('sys.stdout', new=io.StringIO()) as fake_out:
            self.assertIsNone(cli.cmd_init(args))
            self.assertIn("Onboarding skipped", fake_out.getvalue())
            mock_init.assert_called_once()

    @patch('nougen_shards.cli.shards.init_db')
    def test_cmd_init_json_emits_the_profile(self, mock_init):
        """--json must be a machine-readable profile, not decorated text."""
        args = argparse.Namespace(json=True, defaults=True, no_onboarding=False)
        with patch('sys.stdout', new=io.StringIO()) as fake_out:
            cli.cmd_init(args)
            profile = json.loads(fake_out.getvalue())
        self.assertIn("route_order", profile)
        self.assertEqual(profile["on_all_lanes_down"], "report")

    @patch('nougen_shards.cli.shards.capture')
    def test_cmd_add(self, mock_capture):
        """Test the add command with content."""
        args = MagicMock()
        args.stdin = False
        args.content = "Test content"
        args.tags = "tag1,tag2"
        args.embed = False
        mock_capture.return_value = True
    
        with patch('sys.stdout', new=io.StringIO()) as fake_out:
            cli.cmd_add(args)
            self.assertIn("✅ Shard captured!", fake_out.getvalue())
            mock_capture.assert_called_once_with(
                "KNOWLEDGE", "Test content", "Test content", ["tag1", "tag2"], embedding=None, domain_key=None
            )

    @patch('nougen_shards.cli.shards.capture')
    def test_cmd_add_json_reports_capture_result(self, mock_capture):
        args = MagicMock(stdin=False, content="Test content", tags=None, embed=False, domain=None, json=True)
        mock_capture.return_value = {"captured": False, "reason": "error"}
        with patch('sys.stdout', new=io.StringIO()) as fake_out:
            cli.cmd_add(args)
        self.assertEqual(json.loads(fake_out.getvalue()), {"captured": False, "reason": "error"})

    @patch('nougen_shards.cli.federation.federated_retrieve')
    def test_cmd_search(self, mock_retrieve):
        """Test the search command."""
        args = MagicMock()
        args.query = "test"
        args.semantic = False
        mock_retrieve.return_value = [
            {
                'id': 1,
                'utility_score': 1.0,
                'final_score': 0.85,
                '_db_index': 1,
                'tags': '["tag1"]',
                'title': 'Test Title',
                'content': 'Test Content'
            }
        ]
    
        with patch('sys.stdout', new=io.StringIO()) as fake_out:
            cli.cmd_search(args)
            self.assertIn("🔍 Found 1 records across the fabric", fake_out.getvalue())
            self.assertIn("Final Score: 0.85", fake_out.getvalue())

    @patch('nougen_shards.cli.federation.federated_retrieve')
    def test_cmd_search_json_serializes_float32_blob(self, mock_retrieve):
        args = MagicMock()
        args.query = "test"
        args.semantic = False
        args.dual = False
        args.json = True
        args.domain = None
        vector = np.array([0.25, -1.5, 3.0], dtype=np.float32)
        mock_retrieve.return_value = [{"id": 1, "embedding": vector.tobytes()}]

        with patch('sys.stdout', new=io.StringIO()) as fake_out:
            cli.cmd_search(args)

        payload = json.loads(fake_out.getvalue())
        self.assertEqual(payload[0]["embedding"], vector.tolist())

    @patch('nougen_shards.cli.federation.federated_retrieve')
    def test_cmd_search_json_supports_legacy_embedding(self, mock_retrieve):
        args = MagicMock()
        args.query = "test"
        args.semantic = False
        args.dual = False
        args.json = True
        args.domain = None
        mock_retrieve.return_value = [{"id": 1, "embedding": b"[0.5, -0.5]"}]

        with patch('sys.stdout', new=io.StringIO()) as fake_out:
            cli.cmd_search(args)

        payload = json.loads(fake_out.getvalue())
        self.assertEqual(payload[0]["embedding"], [0.5, -0.5])

    @patch('nougen_shards.cli.shards.mark_shard')
    def test_cmd_mark(self, mock_mark):
        """Test the mark command with an explicit db index."""
        args = MagicMock()
        args.id = 1
        args.worked = True
        args.db = 3
        mock_mark.return_value = True
        with patch('sys.stdout', new=io.StringIO()) as fake_out:
            cli.cmd_mark(args)
            out = fake_out.getvalue()
            self.assertIn("Shard #1", out)
            self.assertIn("updated", out)
        # The resolved db must reach core, or the wrong shard gets the credit.
        mock_mark.assert_called_once_with(1, worked=True, db_index=3)

    @patch('nougen_shards.cli.shards.get_shard_title', return_value="a title")
    @patch('nougen_shards.cli.shards.locate_shard', return_value=[2, 7])
    @patch('nougen_shards.cli.shards.mark_shard')
    def test_cmd_mark_ambiguous_id_refuses(self, mock_mark, mock_locate, mock_title):
        """An id living in several DBs must not be resolved by guessing.

        Ids are per-DB AUTOINCREMENT. Silently taking the first match trains the
        usefulness prior on an unrelated shard and still reports success, which
        corrupts the signal this command exists to build.
        """
        args = MagicMock()
        args.id = 10032
        args.worked = True
        args.db = None
        with patch('sys.stdout', new=io.StringIO()) as fake_out:
            cli.cmd_mark(args)
            out = fake_out.getvalue()
        mock_mark.assert_not_called()
        self.assertIn("ambiguous", out)
        self.assertIn("--db 2", out)
        self.assertIn("--db 7", out)

    @patch('nougen_shards.cli.shards.locate_shard', return_value=[5])
    @patch('nougen_shards.cli.shards.mark_shard')
    def test_cmd_mark_unique_id_resolves(self, mock_mark, mock_locate):
        """A globally unique id needs no --db: resolve it rather than refuse."""
        args = MagicMock()
        args.id = 10150
        args.worked = True
        args.db = None
        mock_mark.return_value = True
        with patch('sys.stdout', new=io.StringIO()):
            cli.cmd_mark(args)
        mock_mark.assert_called_once_with(10150, worked=True, db_index=5)

    @patch('nougen_shards.cli.shards.locate_shard', return_value=[])
    @patch('nougen_shards.cli.shards.mark_shard')
    def test_cmd_mark_missing_id(self, mock_mark, mock_locate):
        """An id in no database reports not-found instead of writing."""
        args = MagicMock()
        args.id = 999999
        args.worked = True
        args.db = None
        with patch('sys.stdout', new=io.StringIO()) as fake_out:
            cli.cmd_mark(args)
            self.assertIn("Error finding shard", fake_out.getvalue())
        mock_mark.assert_not_called()

    @patch('nougen_shards.cli.shards.get_connection')
    @patch('nougen_shards.cli.shards.get_db_path')
    @patch('nougen_shards.cli.shards.get_active_db_index', return_value=1)
    def test_cmd_status(self, mock_active, mock_get_path, mock_get_conn):
        """Test the status command."""
        args = MagicMock()
        mock_conn = MagicMock()
        mock_get_conn.return_value = mock_conn
        mock_cursor = mock_conn.execute.return_value
        mock_cursor.fetchone.return_value = [10]
        
        mock_path = MagicMock()
        mock_path.exists.return_value = True
        mock_path.stat.return_value.st_size = 1024 * 1024
        
        def side_effect(idx):
            if idx == 1: return mock_path
            m = MagicMock()
            m.exists.return_value = False
            return m
        mock_get_path.side_effect = side_effect

        with patch('sys.stdout', new=io.StringIO()) as fake_out:
            cli.cmd_status(args)
            self.assertIn("DB #1: 10 shards", fake_out.getvalue())
            self.assertIn("1.00 MB / 1024 MB", fake_out.getvalue())

    @patch('nougen_shards.cli.shards.get_connection')
    @patch('nougen_shards.cli.shards.get_db_path')
    @patch('nougen_shards.cli.shards.get_active_db_index', return_value=1)
    def test_cmd_status_names_a_failing_db_without_reddening_the_substrate(
            self, mock_active, mock_get_path, mock_get_conn):
        """A DB that errors used to vanish silently; now it is named, alone."""
        import sqlite3
        good, bad = MagicMock(), MagicMock()
        good.execute.return_value.fetchone.return_value = [10]
        bad.execute.side_effect = sqlite3.DatabaseError("database disk image is malformed")
        mock_get_conn.side_effect = lambda idx: good if idx == 1 else bad

        def path_for(idx):
            m = MagicMock()
            m.exists.return_value = idx in (1, 2)
            m.stat.return_value.st_size = 1024 * 1024
            return m
        mock_get_path.side_effect = path_for

        with patch('sys.stdout', new=io.StringIO()) as fake_out:
            cli.cmd_status(MagicMock(json=False))
        out = fake_out.getvalue()
        self.assertIn("🔴 DB #2: count failed: DatabaseError", out)
        self.assertIn("🟡 Local shard substrate: partial: 1/2 verified", out)
        self.assertNotIn("🔴 Local shard substrate", out)
        self.assertIn("excludes non-green DBs", out)

    def test_cmd_config(self):
        """Test the config command."""
        args = MagicMock()
        args.action = "set"
        args.key = "test_key"
        args.value = "test_value"
        # Isolate the store: cmd_config now really writes, and must never touch
        # the developer's own ~/.nougen/config.json.
        with tempfile.TemporaryDirectory() as tmp:
            cfg = os.path.join(tmp, "config.json")
            with patch.dict(os.environ, {"NOUGEN_CONFIG_FILE": cfg}):
                with patch('sys.stdout', new=io.StringIO()) as fake_out:
                    cli.cmd_config(args)
                out = json.loads(fake_out.getvalue())
            self.assertEqual(out["key"], "test_key")
            self.assertEqual(out["value"], "test_value")
            self.assertEqual(out["file"], cfg)
            with open(cfg, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh), {"test_key": "test_value"})

    @patch('nougen_shards.cli.shards.capture')
    @patch('pathlib.Path.exists', return_value=True)
    def test_cmd_ingest(self, _mock_exists, mock_capture):
        """Test the ingest command."""
        args = MagicMock()
        args.file = "test.md"
        mock_capture.return_value = True
        with patch('builtins.open', mock_open(read_data="content")):
            with patch('sys.stdout', new=io.StringIO()) as fake_out:
                cli.cmd_ingest(args)
                self.assertIn("✅ Ingestion complete", fake_out.getvalue())

    @patch('nougen_shards.cli.get_client')
    @patch('nougen_shards.cli.federation.federated_retrieve', return_value=[])
    def test_cmd_chat_single_query(self, _mock_retrieve, mock_get_client):
        mock_client = MagicMock()
        mock_client.is_alive.return_value = True
        mock_client.chat.return_value = "Memory response"
        mock_get_client.return_value = mock_client

        args = MagicMock()
        args.provider = "local"
        args.model = "sol-ai:e4b"
        args.query = "What is the stadium?"
        args.agent = "Sol-Ai"

        with patch('sys.stdout', new=io.StringIO()) as fake_out:
            cli.cmd_chat(args)
            self.assertIn("Querying sol-ai:e4b (Sol-Ai)", fake_out.getvalue())
            self.assertIn("Memory response", fake_out.getvalue())

    @patch('nougen_shards.cli.get_client')
    @patch('builtins.input', side_effect=['/help', '/agents', '/exit'])
    def test_run_interactive_chat_slash_commands(self, _mock_input, mock_get_client):
        mock_client = MagicMock()
        mock_client.is_alive.return_value = True
        mock_get_client.return_value = mock_client

        args = MagicMock()
        args.provider = "local"
        args.model = "gemma4:e2b-qat"
        args.query = None
        args.agent = "NouGen"

        with patch('sys.stdout', new=io.StringIO()) as fake_out:
            cli.cmd_chat(args)
            output = fake_out.getvalue()
            self.assertIn("NouGen Interactive Intelligence Grid", output)
            self.assertIn("Commands & Top 1% Controls", output)
            self.assertIn("NOUGEN ROSTER", output)
            self.assertIn("Session closed", output)

    @patch('sys.stdout', new_callable=io.StringIO)
    def test_main_no_args(self, mock_stdout):
        """Test main with no args."""
        with patch('sys.argv', ['nougen']):
            with self.assertRaises(SystemExit) as cm:
                cli.main()
            self.assertEqual(cm.exception.code, 0)
            self.assertIn("🪩 NouGenShards CLI", mock_stdout.getvalue())



class TestRelaySubcommand(unittest.TestCase):
    """`nougen relay ...` forwards to the NouGenRelay CLI inside the registry clone."""

    def test_parser_forwards_remainder(self):
        args = cli.get_parser().parse_args(["relay", "ack", "--id", "leg1", "-m", "taking it"])
        self.assertEqual(args.command, "relay")
        self.assertEqual(args.relay_args, ["ack", "--id", "leg1", "-m", "taking it"])

    def test_help_reaches_the_engine(self):
        # `nougen relay --help` must be the engine's help, not this parser's:
        # main() hands everything after `relay` over before argparse runs.
        for flag in ("--help", "-h"):
            with patch("sys.argv", ["nougen", "relay", flag, "open"]), \
                 patch("nougen_shards.cli.cmd_relay") as fake:
                cli.main()
            fake.assert_called_once()
            self.assertEqual(fake.call_args[0][0].relay_args, [flag, "open"])

    def test_forwards_argv_and_cwd_then_restores(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            registry = os.path.realpath(tmp)
            seen = {}

            def fake_main():
                seen["argv"] = list(sys.argv)
                seen["cwd"] = os.path.realpath(os.getcwd())
                return 0

            before_cwd = os.getcwd()
            before_argv = list(sys.argv)
            args = MagicMock()
            args.relay_args = ["--", "open", "--json"]
            with patch("nougen_shards.cli.find_relay_registry", return_value=cli.Path(registry)), \
                 patch("nougen_shards.cli._import_relay_main", return_value=fake_main):
                cli.cmd_relay(args)
            self.assertEqual(seen["argv"], ["relay", "open", "--json"])
            self.assertEqual(seen["cwd"], registry)
            self.assertEqual(os.getcwd(), before_cwd)
            self.assertEqual(list(sys.argv), before_argv)

    def test_nonzero_relay_exit_propagates(self):
        args = MagicMock()
        args.relay_args = ["ack"]
        with patch("nougen_shards.cli.find_relay_registry", return_value=cli.Path(".")), \
             patch("nougen_shards.cli._import_relay_main", return_value=lambda: 3):
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_relay(args)
        self.assertEqual(ctx.exception.code, 3)

    def test_missing_registry_fails_loudly(self):
        args = MagicMock()
        args.relay_args = ["open"]
        with patch("nougen_shards.cli.find_relay_registry", return_value=None), \
             patch("sys.stderr", new=io.StringIO()) as err:
            with self.assertRaises(SystemExit) as ctx:
                cli.cmd_relay(args)
        self.assertEqual(ctx.exception.code, cli.EX_CONFIG)
        self.assertIn("NOUGEN_RELAY_DIR", err.getvalue())

    def test_registry_requires_handoffs_and_package(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            bare = cli.Path(tmp) / "bare"
            bare.mkdir()
            (bare / ".handoffs").mkdir()  # a legacy per-repo registry, no engine
            good = cli.Path(tmp) / "good"
            (good / ".handoffs").mkdir(parents=True)
            (good / "src" / "nougen_relay").mkdir(parents=True)
            with patch.dict(os.environ, {"NOUGEN_RELAY_DIR": str(bare), "FLEET_RELAY_DIR": str(good)}):
                self.assertEqual(cli.find_relay_registry(), good)

    def test_cmd_open(self):
        args = argparse.Namespace(open_args=["status"])
        with patch("nougen_shards.cli.cmd_open") as mock_cmd:
            cli.cmd_open(args)
            mock_cmd.assert_called_once_with(args)

    def test_cmd_open_execution(self):
        args = argparse.Namespace(open_args=["status"])
        with patch.dict("sys.modules", {"nougen_open": MagicMock(), "nougen_open.cli": MagicMock()}):
            import sys
            mock_open_main = sys.modules["nougen_open.cli"].main
            cli.cmd_open(args)
            mock_open_main.assert_called_once_with(["status"])


if __name__ == '__main__':
    unittest.main()




def test_search_uses_the_warm_node_and_reads_its_coverage_trailer(monkeypatch, capsys):
    """A cold CLI process overran the 20 s deadline on phoebus (2026-11-12); the warm node answers first."""
    import argparse
    import io
    from nougen_shards import cli as cli_mod, recall_hook
    monkeypatch.delenv("NOUGEN_VAULT_DIR", raising=False)  # CI sets it; an explicit vault stays local
    monkeypatch.setenv("NOUGEN_SEARCH_VIA_NODE", "1")
    monkeypatch.setattr(recall_hook, "_node_token", lambda: "t")
    sent = {}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        sent["url"], sent["body"], sent["token"] = req.full_url, json.loads(req.data), req.headers.get("X-ngs-token")
        rows = [{"id": 7, "_db_index": 2, "title": "probe", "content": "loopprobe row", "final_score": 1.0},
                {"id": "federation_meta", "content": 'federation: {"lanes_timed_out": ["cloud"]}'}]
        return Resp(json.dumps(rows).encode())

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr(cli_mod.federation, "federated_retrieve",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("in-process path must not run")))
    args = argparse.Namespace(query="loopprobe", json=True, domain=None, dual=False, semantic=False,
                              provider=None, fast=False, no_window=True, local=False, plain=False)
    cli_mod.cmd_search(args)
    out = capsys.readouterr()
    assert sent["url"].endswith("/search") and sent["body"]["query"] == "loopprobe" and sent["token"] == "t"
    assert json.loads(out.out)[0]["id"] == 7
    assert "INCOMPLETE" in out.err and "cloud" in out.err


def test_search_falls_back_in_process_when_the_node_is_down(monkeypatch, capsys):
    import argparse
    from nougen_shards import cli as cli_mod, recall_hook
    monkeypatch.delenv("NOUGEN_VAULT_DIR", raising=False)  # CI sets it; an explicit vault stays local
    monkeypatch.setenv("NOUGEN_SEARCH_VIA_NODE", "1")
    monkeypatch.setattr(recall_hook, "_node_token", lambda: "t")

    def down(req, timeout=None):
        raise OSError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", down)
    monkeypatch.setattr(cli_mod.federation, "federated_retrieve",
                        lambda *a, **k: [{"id": 9, "_db_index": 1, "title": "local", "content": "x"}])
    args = argparse.Namespace(query="x", json=True, domain=None, dual=False, semantic=False,
                              provider=None, fast=False, no_window=True, local=False, plain=False)
    cli_mod.cmd_search(args)
    out = capsys.readouterr()
    assert json.loads(out.out)[0]["id"] == 9
    assert "searching in-process" in out.err


def test_search_reads_the_nodes_real_trailer_contract(monkeypatch):
    """Codex review on #1051: test against the node's own trailer (app._deadline_trailer), not a hand-made row,
    and accept the FEDERATION_STATUS event_type the /search contract test pins, even without the id."""
    import io
    import importlib.util
    from pathlib import Path
    from nougen_shards import cli as cli_mod, recall_hook
    spec = importlib.util.spec_from_file_location("node_app_for_trailer", Path(__file__).resolve().parents[1] / "app.py")
    node_app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(node_app)
    real = node_app._deadline_trailer({"lanes_timed_out": ["vaults"], "lanes": {"vaults": {"status": "timeout"}}})
    no_id = {k: v for k, v in real.items() if k != "id"}
    monkeypatch.setenv("NOUGEN_SEARCH_VIA_NODE", "1")
    monkeypatch.setattr(recall_hook, "_node_token", lambda: "t")

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    for trailer in (real, no_id):
        rows = [{"id": 3, "_db_index": 1, "title": "hit", "content": "c", "final_score": 1.0}, trailer]
        monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None, rows=rows: Resp(json.dumps(rows).encode()))
        kept, coverage = cli_mod._search_via_node("q", 5, False)
        assert [r["id"] for r in kept] == [3]
        assert coverage.get("complete") is False and coverage.get("lanes_timed_out") == ["vaults"]


def test_search_falls_back_when_the_node_answers_an_unrecognised_body(monkeypatch):
    """Codex review on #1051: {} or an error object is not an empty result set; use the in-process path."""
    import io
    from nougen_shards import cli as cli_mod, recall_hook
    monkeypatch.setenv("NOUGEN_SEARCH_VIA_NODE", "1")
    monkeypatch.setattr(recall_hook, "_node_token", lambda: "t")

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    for body in ({}, {"error": "boom"}, {"results": "nope"}, "text"):
        monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None, body=body: Resp(json.dumps(body).encode()))
        assert cli_mod._search_via_node("q", 5, False) is None, body
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: Resp(json.dumps({"results": [{"id": 1}]}).encode()))
    assert cli_mod._search_via_node("q", 5, False)[0] == [{"id": 1}]


def _node_must_not_be_called(monkeypatch):
    from nougen_shards import cli as cli_mod, recall_hook
    monkeypatch.setenv("NOUGEN_SEARCH_VIA_NODE", "1")
    monkeypatch.setattr(recall_hook, "_node_token", lambda: "t")
    monkeypatch.setattr("urllib.request.urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("the node must not be asked")))
    monkeypatch.setattr(cli_mod.federation, "federated_retrieve",
                        lambda *a, **k: [{"id": 5, "_db_index": 1, "title": "local", "content": "x"}])
    return cli_mod


def test_semantic_search_stays_local_even_when_the_embedding_is_unavailable(monkeypatch, capsys):
    """Codex review on #1051: --semantic with no embedding client must not quietly become a node keyword search."""
    import argparse
    cli_mod = _node_must_not_be_called(monkeypatch)
    monkeypatch.delenv("NOUGEN_VAULT_DIR", raising=False)
    monkeypatch.setattr(cli_mod, "get_client", lambda prov: None)
    args = argparse.Namespace(query="x", json=True, domain=None, dual=False, semantic=True,
                              provider=None, fast=False, no_window=True, local=False, plain=False)
    cli_mod.cmd_search(args)
    assert json.loads(capsys.readouterr().out)[0]["id"] == 5


def test_an_explicit_vault_dir_stays_local(monkeypatch, capsys, tmp_path):
    """Connector review on #1051: the node searches its own vault, not the one NOUGEN_VAULT_DIR points at."""
    import argparse
    cli_mod = _node_must_not_be_called(monkeypatch)
    monkeypatch.setenv("NOUGEN_VAULT_DIR", str(tmp_path))
    args = argparse.Namespace(query="x", json=True, domain=None, dual=False, semantic=False,
                              provider=None, fast=False, no_window=True, local=False, plain=False)
    cli_mod.cmd_search(args)
    assert json.loads(capsys.readouterr().out)[0]["id"] == 5
