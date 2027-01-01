import json
import sys
from pathlib import Path
from unittest.mock import Mock
import pytest

from nougen_shards import lane_completion as lc
from nougen_shards import claude_contract as cc


@pytest.fixture(autouse=True)
def _lane_logs(tmp_path, monkeypatch):
    monkeypatch.setenv("NOUGEN_LANE_LOG_DIR", str(tmp_path / "lane-logs"))


def test_run_sends_once_for_success_failure_missing_pr_and_timeout(monkeypatch):
    sent = []
    monkeypatch.setattr(lc, "done", lambda *args, **kwargs: sent.append(args[:3]))
    url = "https://github.com/example/repo/pull/7"
    assert lc.run("one", [sys.executable, "-c", f"print('secret-value'); print('{url}')"]) == 0
    assert sent[-1][1:] == ("ok", url)
    assert lc.run("two", [sys.executable, "-c", "raise SystemExit(3)"]) == 3
    assert sent[-1][1:] == ("fail", "")
    assert lc.run("three", [sys.executable, "-c", "import time; time.sleep(2)"], timeout=.01) == 124
    assert sent[-1][1:] == ("fail", "")
    assert len(sent) == 3
    assert "secret-value" not in repr(sent)


def test_route_explicit_and_fallback(monkeypatch):
    offline = Mock(side_effect=OSError)
    monkeypatch.setattr(lc.urllib.request, "urlopen", offline)
    from nougen_shards import nougenmsg
    send = Mock(return_value={"delivered": True})
    monkeypatch.setattr(nougenmsg.NouGenMsgBus, "send_resolved", send)
    lc.send("work", target="codex")
    send.assert_called_once_with("codex", "work")
    offline.assert_not_called()
    monkeypatch.setattr(nougenmsg, "resolve_target", lambda _: Mock(resolvable=["claude"]))
    lc.send("work", dispatcher="claude")
    offline.assert_called_once()
    send.assert_called_with("claude", "work")


@pytest.mark.parametrize("target", ["all", "@all", "fleet", "@fleet"])
def test_broadcast_aliases_never_send_without_flag(monkeypatch, target):
    from nougen_shards import nougenmsg, cli
    send = Mock(return_value={"delivered": True})
    monkeypatch.setattr(nougenmsg.NouGenMsgBus, "send_resolved", send)
    with pytest.raises(ValueError, match="broadcast"):
        lc.send("work", target=target)
    with pytest.raises(ValueError, match="broadcast"):
        lc.done("job", "ok", to=target)
    args = type("Args", (), {"target": target, "message": "work", "broadcast": False,
                               "peers": False, "dry_run": False})()
    with pytest.raises(ValueError, match="broadcast"):
        cli.cmd_msg(args)
    send.assert_not_called()


def test_router_cannot_broadcast_without_flag(monkeypatch):
    from nougen_shards import nougenmsg, cli
    send = Mock()
    monkeypatch.setattr(nougenmsg.NouGenMsgBus, "send_resolved", send)
    monkeypatch.setattr(lc, "route", lambda *_args, **_kwargs: {"to": ["@all"]})
    with pytest.raises(ValueError, match="broadcast"):
        lc.send("work")
    args = type("Args", (), {"target": None, "message": "work", "broadcast": False,
                               "peers": False, "dry_run": False})()
    with pytest.raises(ValueError, match="broadcast"):
        cli.cmd_msg(args)
    send.assert_not_called()


def test_contract_deterministic_hosts(tmp_path, monkeypatch):
    home = tmp_path / "home"
    for name in (".claude", ".codex", ".gemini"):
        (home / name).mkdir(parents=True)
    for name in ("NOUGEN_CLAUDE_MD_PATH", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("NOUGEN_MACHINE_ID", "fake-machine-a")
    monkeypatch.setattr(cc.shutil, "which", lambda name: None)
    monkeypatch.setattr(cc, "available_lanes", lambda: ["lane-a"])
    paths = cc.host_paths()
    assert set(paths) == {"claude", "codex", "gemini"}
    for name, path in paths.items():
        assert home in path.parents, f"{path} escapes the temp home"
        path.write_text("user line\n")
        cc.update(path=path, host=name)
        first = path.read_bytes()
        cc.update(path=path, host=name)
        assert path.read_bytes() == first
        assert first.count(cc.BEGIN.encode()) == 1
        assert b"user line" in first
        cc.update(uninstall=True, path=path, host=name)
        assert path.read_text() == "user line\n"
    first = cc.block()
    monkeypatch.setenv("NOUGEN_MACHINE_ID", "fake-machine-b")
    monkeypatch.setattr(cc, "available_lanes", lambda: ["lane-b"])
    assert cc.block() != first


def test_model_routing_and_bad_responses(monkeypatch):
    from nougen_shards import nougenmsg
    monkeypatch.setattr(nougenmsg, "resolve_target", lambda _: type("R", (), {"resolvable": ["claude", "codex"]})())
    class Reply:
        def __init__(self, value):
            self.value = value
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return json.dumps(self.value).encode()
    def make_open(choice):
        def opener(request, timeout=None):
            if isinstance(request, str) and request.endswith("/tags"):
                return Reply({"models": [{"name": "tiny-instruct", "size": 10}]})
            return Reply({"response": choice})
        return opener
    monkeypatch.setattr(lc.urllib.request, "urlopen", make_open('{"to":["codex"],"reason":"relevant"}'))
    assert lc.route("work", dispatcher="claude")["to"] == ["codex"]
    for response in ('{"to":["unknown"],"reason":"x"}', 'not json'):
        monkeypatch.setattr(lc.urllib.request, "urlopen", make_open(response))
        assert lc.route("work", dispatcher="claude")["to"] == ["claude"]
    monkeypatch.setattr(lc.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(TimeoutError()))
    assert lc.route("work", dispatcher="claude")["to"] == ["claude"]
    monkeypatch.setattr(lc.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    assert lc.route("work", dispatcher="claude")["to"] == ["claude"]
    assert lc.route("work", explicit="codex")["to"] == ["codex"]


def test_contract_no_personal_data(tmp_path, monkeypatch):
    import re
    monkeypatch.setenv("NOUGEN_MACHINE_ID", "fixture-machine")
    monkeypatch.setattr(cc, "available_lanes", lambda: ["fixture-lane"])
    rendered = cc.block()
    for text in (cc.CONTRACT, rendered):
        assert not re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", text)
        assert not re.search(r"/(?:Users|home)/[^/\s]+", text)
        denylist = tmp_path / "denylist.txt"
        denylist.write_text("private-fixture-string\n")
        assert all(word not in text for word in denylist.read_text().splitlines())


@pytest.mark.parametrize("broken_pipe", [False, True])
def test_success_wakes_once_despite_output_errors(monkeypatch, broken_pipe):
    wake = Mock()
    monkeypatch.setattr(lc, "done", wake)
    if broken_pipe:
        monkeypatch.setattr(lc, "print", Mock(side_effect=BrokenPipeError), raising=False)
    assert lc.run("job", [sys.executable, "-c", "import os; os.write(1, bytes([255, 129]))"]) == 0
    wake.assert_called_once()
    log = wake.call_args.kwargs["details"]["log"]
    assert wake.call_args.args == ("job", "ok", "", f"completed (exit 0) [log: {log}]", None, False)


def test_invalid_model_discovery_falls_back(monkeypatch):
    from io import BytesIO
    from nougen_shards import nougenmsg
    monkeypatch.delenv("NOUGEN_ROUTER_MODEL", raising=False)
    monkeypatch.setattr(nougenmsg, "resolve_target", lambda _: Mock(resolvable=["codex"]))
    monkeypatch.setattr(lc.urllib.request, "urlopen", Mock(return_value=BytesIO(b'{"models":[null]}')))
    assert lc.route("work", dispatcher="codex")["to"] == ["codex"]


@pytest.mark.parametrize("names", [["codex", "codex"], ["codex", "claude"]])
def test_cli_preview_matches_unique_deliveries(monkeypatch, names):
    from io import BytesIO
    from types import SimpleNamespace
    from nougen_shards import cli, nougenmsg

    def resolve(name):
        delivery = {"node": "local", "lane": name, "how": "direct"}
        return Mock(resolvable=names, as_dict=lambda: {"deliveries": [delivery]})

    def respond(request, timeout):
        data = ({"models": [{"name": "tiny"}]} if isinstance(request, str) else
                {"response": json.dumps({"to": names, "reason": "work"})})
        return BytesIO(json.dumps(data).encode())

    monkeypatch.setattr(lc.urllib.request, "urlopen", respond)
    monkeypatch.setattr(nougenmsg, "resolve_target", resolve)
    monkeypatch.setattr(nougenmsg, "target_unknown", lambda _: None)
    send = Mock()
    monkeypatch.setattr(nougenmsg.NouGenMsgBus, "send_resolved", send)
    emit = Mock()
    monkeypatch.setattr(cli, "emit", emit)
    args = SimpleNamespace(message="work", dry_run=True)
    cli.cmd_msg(args)
    send.assert_not_called()
    expected = list(dict.fromkeys(names))
    assert [d["lane"] for d in emit.call_args.args[0]["deliveries"]] == expected
    args.dry_run = False
    cli.cmd_msg(args)
    assert [call.args[0] for call in send.call_args_list] == expected


def test_done_relay_uses_registry_create_arguments(monkeypatch):
    send = Mock(return_value=[{"delivered": True}])
    spawn = Mock()
    monkeypatch.setattr(lc, "send", send)
    monkeypatch.setattr(lc.subprocess, "run", spawn)
    expected = {"event": "lane.done", "task": "demo", "status": "ok",
                "summary": "line one\nline two", "pr": ""}
    args = (sys.executable, "-m", "nougen_shards.cli", "relay", "create")
    result = lc.done("demo", "ok", summary=expected["summary"], to="codex", relay=True)
    assert result == [{"delivered": True}]
    argv, options = spawn.call_args
    call = argv[0]
    assert tuple(call[:5]) == args
    assert call[5:8] == ["--goal", "Lane done: demo", "--message"]
    assert json.loads(call[8]) == expected
    assert "\n" not in call[8]
    assert options == {"check": True}
    send.assert_called_once_with(call[8], target="codex", broadcast=False)
    spawn.reset_mock()
    lc.done("demo", "ok", to="codex")
    spawn.assert_not_called()


def test_run_survives_completion_failure(monkeypatch, capsys):
    monkeypatch.setattr(lc, "done", Mock(side_effect=RuntimeError("bus down")))
    code = lc.run("demo", [sys.executable, "-c", "print('hello'); raise SystemExit(3)"])
    captured = capsys.readouterr()
    assert code == 3
    assert "hello" in captured.out
    assert "completion message failed (RuntimeError)" in captured.err


def _run(monkeypatch, script, **kwargs):
    send = Mock(return_value=[{"delivered": True}])
    monkeypatch.setattr(lc, "send", send)
    code = lc.run("demo/job", [sys.executable, "-c", script], **kwargs)
    send.assert_called_once()
    return code, json.loads(send.call_args.args[0])


def test_run_logs_output_and_reports_exit_error_and_log(monkeypatch, capsys, tmp_path):
    token = "gh" + "p_" + "a1B2" * 9
    script = f"print('step one'); print('RuntimeError: rejected {token}'); print('bye'); raise SystemExit(3)"
    code, event = _run(monkeypatch, script)
    assert code == 3
    assert (event["exit_code"], event["timed_out"], event["status"]) == (3, False, "fail")
    assert event["error"].startswith("RuntimeError: rejected")
    assert token not in json.dumps(event)
    log = Path(event["log"])
    assert log.parent == tmp_path / "lane-logs"
    text = log.read_text(encoding="utf-8")
    assert "step one" in text and "bye" in text and token not in text
    assert "exit 3" in event["summary"] and str(log) in event["summary"]
    assert "step one" in capsys.readouterr().out


def test_run_timeout_keeps_partial_output(monkeypatch, capsys):
    script = "import sys, time; print('fatal: stuck', flush=True); time.sleep(30)"
    code, event = _run(monkeypatch, script, timeout=3)
    assert code == 124
    assert (event["exit_code"], event["timed_out"], event["error"]) == (124, True, "fatal: stuck")
    assert event["summary"].startswith("timed out (exit 124)")
    assert "fatal: stuck" in Path(event["log"]).read_text(encoding="utf-8")
    assert "fatal: stuck" in capsys.readouterr().out


def test_private_key_body_never_reaches_log(monkeypatch):
    head, tail = "-----BEGIN " + "PRIVATE KEY-----", "-----END " + "PRIVATE KEY-----"
    script = f"print({head!r}); print('QUJDREVGR0g'); print({tail!r}); print('after')"
    _, event = _run(monkeypatch, script)
    text = Path(event["log"]).read_text(encoding="utf-8")
    assert "QUJDREVGR0g" not in text and "after" in text


def test_missing_command_and_unwritable_log_dir(monkeypatch, tmp_path, capsys):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("NOUGEN_LANE_LOG_DIR", str(blocker / "sub"))
    send = Mock(return_value=[{"delivered": True}])
    monkeypatch.setattr(lc, "send", send)
    assert lc.run("demo", [str(tmp_path / "no-such-program")]) == 127
    event = json.loads(send.call_args.args[0])
    assert event["log"] == "" and event["exit_code"] == 127 and event["error"]
    assert "could not open a log file" in capsys.readouterr().err


def test_log_dir_defaults_under_owner_home(monkeypatch, tmp_path):
    monkeypatch.delenv("NOUGEN_LANE_LOG_DIR")
    monkeypatch.setenv("NOUGEN_ROOT", str(tmp_path))
    assert lc.log_dir() == tmp_path / "logs" / "lane"
