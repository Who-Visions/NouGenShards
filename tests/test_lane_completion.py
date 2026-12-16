import json
import sys
from unittest.mock import Mock
import pytest

from nougen_shards import lane_completion as lc
from nougen_shards import claude_contract as cc


def test_run_sends_once_for_success_failure_missing_pr_and_timeout(monkeypatch):
    sent = []
    monkeypatch.setattr(lc, "done", lambda *args: sent.append(args))
    url = "https://github.com/example/repo/pull/7"
    assert lc.run("one", [sys.executable, "-c", f"print('{url}')"]) == 0
    assert sent[-1][1:3] == ("ok", url)
    assert lc.run("two", [sys.executable, "-c", "raise SystemExit(3)"]) == 3
    assert sent[-1][1:3] == ("fail", "")
    assert lc.run("three", [sys.executable, "-c", "import time; time.sleep(2)"], timeout=.01) == 124
    assert sent[-1][1:3] == ("fail", "")
    assert len(sent) == 3
    assert "secret-value" not in repr(sent)


def test_route_explicit_and_fallback(monkeypatch):
    monkeypatch.setattr(lc, "route", lambda text, explicit=None, dispatcher=None: {"to": [explicit or "claude"]})
    from nougen_shards import nougenmsg
    send = Mock(return_value={"delivered": True})
    monkeypatch.setattr(nougenmsg.NouGenMsgBus, "send_resolved", send)
    lc.send("work", target="codex")
    send.assert_called_once_with("codex", "work")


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
