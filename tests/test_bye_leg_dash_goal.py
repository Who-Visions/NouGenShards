"""publish_bye_leg must hand dash-led goals to the relay CLI intact.

The relay `create` parser (nougen_relay.core.build_parser) is mirrored here:
as a separate argv token, a one-word goal like "-wip" or "--force" is read as
a flag, argparse exits 2, and the bye leg is never written.
"""
import argparse
import subprocess
import sys

import pytest

from nougen_shards import cli, session_probe


def _relay_parser():
    p = argparse.ArgumentParser(prog="relay")
    sub = p.add_subparsers(dest="command")
    c = sub.add_parser("create")
    c.add_argument("-g", "--goal", default="")
    c.add_argument("-m", "--message")
    c.add_argument("-M", "--message-file")
    c.add_argument("--parent")
    c.add_argument("--target-agent")
    c.add_argument("--tags")
    return p


@pytest.fixture
def relay(monkeypatch, tmp_path):
    seen = {}

    def fake_main():
        args = _relay_parser().parse_args(sys.argv[1:])
        seen["args"] = args
        print("handoff written: .handoffs/20261130T000000Z__test__claude.md")
        return 0

    monkeypatch.setattr(cli, "find_relay_registry", lambda: tmp_path)
    monkeypatch.setattr(cli, "_import_relay_main", lambda registry: fake_main)
    monkeypatch.setattr(
        session_probe.subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""),
    )
    return seen


@pytest.mark.parametrize("goal", ["-wip", "--force", "-", "--", "-x", "plain goal", "- bullet"])
def test_dash_led_goal_reaches_relay_create(relay, goal):
    ok, leg = session_probe.publish_bye_leg(goal=goal, body="b", agent="claude")
    assert ok, leg
    assert leg == "20261130T000000Z__test__claude"
    assert relay["args"].goal == goal


def test_dash_led_target_agent_reaches_relay_create(relay):
    ok, leg = session_probe.publish_bye_leg(
        goal="g", body="b", agent="claude", target_agent="-codex")
    assert ok, leg
    assert relay["args"].target_agent == "-codex"
    assert relay["args"].message_file
