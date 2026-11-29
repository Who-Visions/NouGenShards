"""Regression coverage for the nougenmsg CLI argument shapes.

Callers across the fleet emit `send --target-node X --target-agent Y --text ...`,
but the CLI had no `send` verb and did not know --target-node/--target-agent.
Every one of those tokens fell through to the positional join, so the message
was delivered VERBATIM AS ITS OWN BODY -- routing flags included -- broadcast to
every agent instead of the one addressed.

Measured on 2026-09-05 across the four inboxes: 97 of 1136 stored messages, 8%
of fleet traffic, misrouted this way. These tests pin the parse so it cannot
regress, and pin the guard that keeps a message which merely *starts* with the
word "send" from being eaten.
"""
from __future__ import annotations

import importlib.util

import pytest

CLI_PATH = "tools/nougenmsg.py"


@pytest.fixture
def cli(monkeypatch):
    """The CLI module with the bus stubbed, returning what it would dispatch."""
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    spec = importlib.util.spec_from_file_location(
        "nougenmsg_cli", os.path.join(root, CLI_PATH))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    sent = {}

    class StubBus:
        @staticmethod
        def emit_fleet(text, target="all", origin=None, **_kw):
            sent.update(kind="fleet", node=None, target=target, text=text)
            return {}

        @staticmethod
        def live_ping(target="all", text="", origin=None, **_kw):
            sent.update(kind="local", node="whoart", target=target, text=text)
            return {}

        @staticmethod
        def emit_node(node, target, text, origin=None, **_kw):
            sent.update(kind="node", node=node, target=target, text=text)
            return {}

        @staticmethod
        def parse_destination(token):
            node, _, agent = token[1:].partition(":")
            return node, (agent or "all")

        @staticmethod
        def ack_message(message_id, target="antigravity"):
            sent.update(kind="ack", message_id=message_id, target=target)
            return {"acked": True, "archived": 1, "message_id": message_id, "target": target, "files": []}

        @staticmethod
        def clear_inbox(target="antigravity", confirmed=False):
            if not confirmed:
                raise ValueError("confirmed required")
            sent.update(kind="clear_inbox", target=target, confirmed=confirmed)
            return 2

    monkeypatch.setattr(module, "NouGenMsgBus", StubBus)
    monkeypatch.setattr(module, "get_current_node", lambda: "whoart")
    # dispatch_node() tries the direct HTTP route before the bus. On a machine
    # where the target node answers, that would send for real and skip the stub.
    monkeypatch.setattr(module, "send_direct_http",
                        lambda *args, **kwargs: (None, "stubbed in tests"))

    # dispatch_node tries a direct HTTP post before it ever reaches the bus, so
    # the StubBus above cannot see a remote send on a machine where the peer
    # answers: the parse assertions read an empty dict, and the test emits real
    # fleet traffic. Report the http route unreachable so dispatch falls back to
    # the stubbed emit_node, the way it does on an isolated runner.
    monkeypatch.setattr(module, "send_direct_http",
                        lambda *a, **k: (None, "http route stubbed out in tests"))

    def run(argv):
        sent.clear()
        monkeypatch.setattr("sys.argv", ["nougenmsg.py"] + argv)
        module.main()
        return dict(sent)

    return run


def test_send_verb_shape_routes_instead_of_broadcasting_itself(cli):
    """The 8% case: this used to arrive as its own message body, fleet-wide."""
    body = "ACK from Antigravity (phoebus). Scope: diagnostics."
    result = cli(["send", "--target-node", "phoebus", "--target-agent", "codex",
                  "--text", body])

    assert result["kind"] == "node"
    assert result["node"] == "phoebus"
    assert result["target"] == "codex"
    assert result["text"] == body
    # The routing flags must not survive into the body.
    for leaked in ("--target-node", "--target-agent", "--text", "send "):
        assert leaked not in result["text"]


def test_target_flags_work_without_the_send_verb(cli):
    result = cli(["--target-node", "blade", "--target-agent", "claude",
                  "--text", "hello there"])
    assert (result["node"], result["target"], result["text"]) == (
        "blade", "claude", "hello there")


def test_text_flag_keeps_an_unquoted_body_whole(cli):
    """--text takes the remainder, so spaces survive without shell quoting."""
    result = cli(["send", "--target-node", "blade", "--text",
                  "several", "separate", "words"])
    assert result["text"] == "several separate words"


def test_message_beginning_with_send_is_not_swallowed(cli):
    """`send` is only a verb when a flag from that shape follows it."""
    result = cli(["send me the build logs please"])
    assert result["kind"] == "fleet"
    assert result["text"] == "send me the build logs please"


def test_bare_send_word_without_flags_stays_in_the_body(cli):
    result = cli(["send", "the", "logs"])
    assert result["kind"] == "fleet"
    assert result["text"] == "send the logs"


def test_at_destination_token_still_routes(cli):
    result = cli(["@blade:antigravity", "routed the old way"])
    assert (result["node"], result["target"], result["text"]) == (
        "blade", "antigravity", "routed the old way")


def test_plain_broadcast_is_unchanged(cli):
    result = cli(["just a normal message"])
    assert result["kind"] == "fleet"
    assert result["target"] == "all"
    assert result["text"] == "just a normal message"


@pytest.mark.parametrize("flag", ["--target-node", "--target-agent"])
def test_target_flag_without_a_value_is_refused(cli, capsys, flag):
    cli(["send", flag])
    assert "requires a value" in capsys.readouterr().out


def test_stdin_flag_sends_stdin_body_not_the_flag(cli, monkeypatch):
    """`--stdin` used to arrive fleet-wide as the literal body "--stdin"."""
    import io
    body = "## multi-line\n- keeps\n- newlines"
    monkeypatch.setattr("sys.stdin", io.StringIO(body + "\n"))
    result = cli(["@phoebus:codex", "--stdin"])
    # The CLI wraps bodies in its fleet header; every body line must survive.
    for line in ("multi-line", "keeps", "newlines"):
        assert line in result["text"]
    assert "--stdin" not in result["text"]


def test_clear_inbox_requires_explicit_confirmation(cli, capsys):
    with pytest.raises(SystemExit) as exc:
        cli(["--clear-inbox"])
    assert exc.value.code == 2
    assert "Refusing bulk inbox clear" in capsys.readouterr().err


def test_clear_inbox_with_confirm_flag_proceeds(cli, capsys):
    result = cli(["--clear-inbox", "--confirm", "--target", "codex"])
    assert result == {"kind": "clear_inbox", "target": "codex", "confirmed": True}
    assert "Archived 2 message(s)" in capsys.readouterr().out


def test_ack_exact_message_routes_to_bus(cli, capsys):
    result = cli(["--ack", "msg-1234", "--target", "antigravity"])
    assert result == {"kind": "ack", "message_id": "msg-1234", "target": "antigravity"}
    assert "Acknowledged msg-1234" in capsys.readouterr().out


def test_bus_ack_message_archives_only_exact_match(tmp_path, monkeypatch):
    import json
    from nougen_shards.nougenmsg import NouGenMsgBus

    inbox = tmp_path / "agy_inbox"
    gemini_inbox = tmp_path / "gemini_inbox"
    inbox.mkdir()
    gemini_inbox.mkdir()
    monkeypatch.setenv("NOUGEN_AGY_INBOX_DIR", str(inbox))
    monkeypatch.setenv("NOUGEN_GEMINI_INBOX", str(gemini_inbox))

    for d in (inbox, gemini_inbox):
        (d / "ping_1.json").write_text(json.dumps({"message_id": "keep-1", "text": "keep"}), encoding="utf-8")
        (d / "ping_2.json").write_text(json.dumps({"message_id": "ack-me", "text": "done"}), encoding="utf-8")

    res = NouGenMsgBus.ack_message("ack-me", target="antigravity")
    assert res["acked"] is True
    assert res["archived"] == 2
    assert (inbox / "ping_1.json").exists()
    assert not (inbox / "ping_2.json").exists()
    assert (inbox / "archive" / "ping_2.json").exists()
    assert (gemini_inbox / "archive" / "ping_2.json").exists()

    with pytest.raises(ValueError):
        NouGenMsgBus.clear_inbox(target="antigravity", confirmed=False)

