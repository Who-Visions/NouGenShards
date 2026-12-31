"""NouGen mesh: identity, endpoints, repo discovery and cross-repo tool calls."""
import json
import re
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from nougen_shards import mesh

_ENV = ("NOUGEN_ROOT", "NOUGEN_MESH_FILE", "NOUGEN_FLEET_NODE", "NOUGEN_NODE_NAME", "NOUGEN_MACHINE",
        "NOUGEN_AGENT", "NOUGEN_TENANT", "NOUGEN_FLEET_HOSTS_FILE", "NOUGEN_ENDPOINTS_FILE", "NOUGEN_INGRESS_URL",
        "NOUGEN_REPOS_DIR", "NOUGEN_OPEN_URL", "NOUGEN_OPEN_PORT", "NOUGEN_OPEN_DIR")


@pytest.fixture(autouse=True)
def clean_home(tmp_path, monkeypatch):
    """Every test runs as a fresh box, even on a fleet machine with its own mesh and repo env."""
    import os
    for var in list(os.environ):
        if var.startswith(("NOUGEN_", "NGS_")) or var in _ENV:
            monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "user"))
    monkeypatch.setenv("NOUGEN_ROOT", str(tmp_path / "home"))
    monkeypatch.setattr(mesh, "_git_config", lambda key: "")
    monkeypatch.setattr(mesh, "_hostname", lambda: "tester-laptop")
    return tmp_path


def _write(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_fresh_box_is_standalone_and_names_itself():
    ident = mesh.identity()
    assert ident["node"] == "standalone"
    assert ident["machine"] == "tester-laptop"
    assert ident["agent"] == "unknown-agent"
    assert mesh.nodes() == {}
    assert mesh.ingress() is None
    assert mesh.self_address("claude") == "claude"


def test_env_beats_mesh_file_beats_box(monkeypatch, tmp_path):
    _write(tmp_path / "home" / "mesh.json", {"identity": {"machine": "from-file", "agent": "file-agent", "node": "lab"}})
    assert mesh.machine() == "from-file" and mesh.node() == "lab" and mesh.agent() == "file-agent"
    monkeypatch.setenv("NOUGEN_MACHINE", "From Env")
    monkeypatch.setenv("NOUGEN_FLEET_NODE", "edge1")
    assert mesh.machine() == "from-env"
    assert mesh.node() == "edge1"
    assert mesh.self_address("Claude Code") == "claude-code@edge1"


def test_existing_fleet_box_keeps_identity_from_fleet_hosts(monkeypatch, tmp_path):
    _write(tmp_path / "home" / "fleet_hosts.json", {"nodes": {"north": {"host_patterns": ["tester-lap"]}}})
    assert mesh.node() == "north"
    assert "north" in mesh.nodes()


def test_endpoints_local_remote_and_ingress(monkeypatch, tmp_path):
    assert mesh.endpoint("open") == "http://127.0.0.1:8765"
    assert mesh.endpoint("open-mcp") == "http://127.0.0.1:8767"
    monkeypatch.setenv("NOUGEN_OPEN_PORT", "9000")
    assert mesh.endpoint("open") == "http://127.0.0.1:9000"
    assert mesh.endpoint("shards", at="south") is None          # no ingress: never someone else's host
    _write(tmp_path / "home" / "endpoints.json", {"fleet_gateway_url": "https://door.example/"})
    assert mesh.endpoint("shards", at="south") == "https://door.example/south/shards"
    _write(tmp_path / "home" / "mesh.json", {"nodes": {"south": {"endpoints": {"shards": "https://s.example/"}}}})
    assert mesh.endpoint("shards", at="south") == "https://s.example"


def _fake_repo(root: Path, dirname: str, short: str, tools, module_src: str = "") -> Path:
    d = root / dirname
    (d / "src").mkdir(parents=True)
    (d / ".git").mkdir()
    if module_src:
        (d / "src" / f"fake_{short}.py").write_text(module_src, encoding="utf-8")
    _write(d / mesh.MANIFEST_FILE, {"schema": mesh.MANIFEST_SCHEMA, "repo": short, "tools": tools})
    return d


_SERVER_SRC = '''
class _T:
    def __init__(self, fn): self.fn = fn
class _M:
    def __init__(self): self.t = {}
    def get_tool(self, n): return self.t.get(n)
class Server:
    def __init__(self): self._tool_manager = _M()
    def tool(self, fn): self._tool_manager.t[fn.__name__] = _T(fn); return fn
server = Server()
@server.tool
def echo(text: str, times: int = 1):
    return {"echo": text * times}
@server.tool
async def later(x: int):
    return x + 1
def plain(a, b):
    return a + b
'''


def test_cross_repo_calls_python_mcp_and_cli(tmp_path):
    root = tmp_path / "repos"
    tools = [
        {"name": "echo", "transport": "mcp", "server": "fake_open:server"},
        {"name": "later", "transport": "mcp", "server": "fake_open:server"},
        {"name": "add", "transport": "python", "entry": "fake_open:plain"},
        {"name": "say", "transport": "cli", "argv": [sys.executable, "-c", "import json,sys;print(json.dumps(sys.argv[1:]))", "{word}", "{opt?}"]},
    ]
    _fake_repo(root, "NouGenOpen", "open", tools, _SERVER_SRC)
    me = _fake_repo(root, "nougenshards", "shards", [])
    near = str(me / "src")
    assert mesh.repo_dir("open", near) == root / "NouGenOpen"
    assert set(mesh.tools(near)) == {"open.echo", "open.later", "open.add", "open.say"}
    assert mesh.call("open.echo", {"text": "ab", "times": 2}, near=near) == {"echo": "abab"}
    assert mesh.call("open.later", {"x": 41}, near=near) == 42
    assert mesh.call("open.add", {"a": 2, "b": 3}, near=near) == 5
    assert mesh.call("open.say", {"word": "hi"}, near=near) == ["hi"]
    with pytest.raises(mesh.MeshError, match="missing argument"):
        mesh.call("open.say", {}, near=near)
    with pytest.raises(mesh.MeshError, match="not installed"):
        mesh.call("tracker.anything", {}, near=near)
    with pytest.raises(mesh.MeshError, match="only http"):
        mesh.call("open.echo", {"text": "x"}, near=near, at="south")


def test_setup_writes_this_boxs_identity_and_repos(tmp_path):
    root = tmp_path / "repos"
    me = _fake_repo(root, "NouGenShards", "shards", [])
    _fake_repo(root, "NouGenRelay", "relay", [])
    cfg = mesh.setup(near=str(me), agent_name="tester-claude")
    assert cfg["identity"] == {"machine": "tester-laptop", "agent": "tester-claude", "node": "standalone"}
    assert set(cfg["repos"]) == {"shards", "relay"}
    on_disk = json.loads((tmp_path / "home" / "mesh.json").read_text())
    assert on_disk["schema"] == mesh.CONFIG_SCHEMA
    # a second run keeps what the tester chose
    assert mesh.setup(near=str(me))["identity"]["agent"] == "tester-claude"
    doc = mesh.doctor(str(me))
    assert doc["repos"]["relay"] and doc["repos"]["open"] is None


def test_shards_manifest_is_current_and_carries_no_fleet_names():
    repo = Path(__file__).resolve().parents[1]
    data = json.loads((repo / mesh.MANIFEST_FILE).read_text(encoding="utf-8"))
    assert data["schema"] == mesh.MANIFEST_SCHEMA and data["repo"] == "shards"
    assert len(data["tools"]) >= 50
    assert all(t["transport"] in ("mcp", "python", "cli", "http") for t in data["tools"])


_FLEET_WORDS = re.compile(r"(?i)\b(blade|phoebus|whoart|kaedra|apollo|hyperion|nougenai\.com|whovisions|aiwithdav3|super)\b")


@pytest.mark.parametrize("rel", ["src/nougen_shards/mesh.py", "nougen.tools.json"])
def test_no_fleet_names(rel):
    text = (Path(__file__).resolve().parents[1] / rel).read_text(encoding="utf-8")
    assert not _FLEET_WORDS.search(text), _FLEET_WORDS.search(text)


def test_services_start_status_stop_and_need_config(tmp_path, monkeypatch):
    root = tmp_path / "repos"
    d = _fake_repo(root, "NouGenOpen", "open", [])
    (d / "srv.py").write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    m = json.loads((d / mesh.MANIFEST_FILE).read_text())
    m["services"] = [{"name": "open", "argv": ["python", "srv.py", "{port}"], "env": {"X_PORT": "{port}"}},
                     {"name": "gated", "argv": ["python", "srv.py"], "env_required": ["NEEDS_TOKEN_X"]}]
    (d / mesh.MANIFEST_FILE).write_text(json.dumps(m))
    monkeypatch.setenv("NOUGEN_OPEN_PORT", "59871")
    near = str(d)
    up = mesh.start(near=near)
    assert up["open"]["state"] == "started" and up["gated"] == {"repo": "open", "state": "needs_config", "set": ["NEEDS_TOKEN_X"]}
    st = mesh.status(near)
    assert st["open"]["pid"] == up["open"]["pid"] and st["open"]["url"] == "http://127.0.0.1:59871"
    assert mesh.start(["open"], near=near)["open"]["state"] == "already_up"
    assert mesh.stop(["open"], near=near) == {"open": "stopped", "gated": "not_running"}   # a repo name covers its services
    assert mesh.stop(["open"], near=near)["open"] == "not_running"


def test_install_clones_only_missing_repos_from_the_package_file(tmp_path):
    src = tmp_path / "src-relay"
    src.mkdir()
    import subprocess
    subprocess.run(["git", "init", "-q", str(src)], check=True)
    subprocess.run(["git", "-C", str(src), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
                    "--allow-empty", "-m", "x"], check=True)
    pkg = _write(tmp_path / "pkg.json", {"repos": {"relay": {"clone": str(src)}}})
    root = tmp_path / "repos"
    me = _fake_repo(root, "NouGenShards", "shards", [])
    out = mesh.install(str(root), source=str(pkg), only=["shards", "relay", "msg"], near=str(me))
    assert out["shards"]["state"] == "present"
    assert out["relay"]["state"] == "cloned" and (root / "NouGenRelay" / ".git").exists()
    assert out["msg"]["state"] == "no_source"


def test_cli_args_accept_key_value_or_json():
    assert mesh.parse_args(['{"a": 1}']) == {"a": 1}
    assert mesh.parse_args(["prompt=hi there", "n=3", "flag=true"]) == {"prompt": "hi there", "n": 3, "flag": True}
    with pytest.raises(ValueError):
        mesh.parse_args(["bare"])


def test_nougen_cli_forwards_mesh_verbs(monkeypatch, capsys):
    from nougen_shards import cli
    seen = {}
    monkeypatch.setattr(mesh, "main", lambda argv: seen.setdefault("argv", argv) and 0)
    for argv, want in ((["nougen", "mesh", "doctor"], ["doctor"]), (["nougen", "call", "open.x", "a=1"], ["call", "open.x", "a=1"])):
        seen.clear()
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit):
            cli.main()
        assert seen["argv"] == want


def test_http_rpc_tools_call_a_remote_mcp_server(tmp_path, monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen = {}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            seen["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen["auth"] = self.headers.get("Authorization")
            name = seen["body"]["params"]["name"]
            if name == "boom":
                reply = {"jsonrpc": "2.0", "id": 1, "result": {"isError": True, "content": [{"type": "text", "text": "nope"}]}}
            else:
                reply = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": '{"ok": true}'}]}}
            out = ("event: message\ndata: " + json.dumps(reply) + "\n\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    root = tmp_path / "repos"
    tools = [{"name": "latest", "transport": "http", "path": "/mcp", "rpc": "tools/call"},
             {"name": "boom", "transport": "http", "path": "/mcp", "rpc": "tools/call"}]
    _fake_repo(root, "nougen-fleet-mcp", "fleet-mcp", tools)
    me = _fake_repo(root, "NouGenShards", "shards", [])
    monkeypatch.setenv("NOUGEN_FLEET_MCP_URL", f"http://127.0.0.1:{srv.server_port}")
    monkeypatch.setenv("NOUGEN_FLEET_MCP_TOKEN", "t0k")
    try:
        assert mesh.call("fleet-mcp.latest", {"limit": 2}, near=str(me)) == {"ok": True}
        assert seen["body"]["method"] == "tools/call"
        assert seen["body"]["params"] == {"name": "latest", "arguments": {"limit": 2}}
        assert seen["auth"] == "Bearer t0k"
        with pytest.raises(mesh.MeshError, match="nope"):
            mesh.call("fleet-mcp.boom", {}, near=str(me))
    finally:
        srv.shutdown()


# --- a failed call is an error whatever else the reply carries --------------------------------

def _reply(result) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": 1, "result": result})


def test_tool_error_is_read_before_structured_content():
    spec = {"repo": "open", "name": "t"}
    failed = {"isError": True, "structuredContent": {"ok": True, "rows": [1]},
              "content": [{"type": "text", "text": "permission denied"}]}
    with pytest.raises(mesh.MeshError, match="permission denied"):
        mesh._rpc_result(spec, _reply(failed))
    with pytest.raises(mesh.MeshError, match="tool error"):
        mesh._rpc_result(spec, _reply({"isError": True, "structuredContent": {"ok": True}}))    # no content list at all
    worked = {"structuredContent": {"ok": True}, "content": [{"type": "text", "text": "{}"}]}
    assert mesh._rpc_result(spec, _reply(worked)) == {"ok": True}
    assert mesh._rpc_result(spec, _reply({"content": [{"type": "text", "text": '{"n": 2}'}]})) == {"n": 2}
    assert mesh._rpc_result(spec, _reply({"plain": 1})) == {"plain": 1}


# --- liveness never signals, and a pid is only the service when its start stamp matches --------

class _FakeKernel32:
    """Stands in for kernel32 so the Windows path runs on any box."""

    def __init__(self, table, errors):
        self.table, self.errors, self.closed, self.last = table, errors, [], 0

    def OpenProcess(self, access, inherit, pid):  # noqa: N802
        self.last = self.errors.get(pid, 87)
        return pid if pid in self.table else 0

    def GetExitCodeProcess(self, handle, code):  # noqa: N802
        code._obj.value = self.table[handle][0]
        return 1

    def GetProcessTimes(self, handle, created, exited, kernel, user):  # noqa: N802
        created._obj.dwHighDateTime, created._obj.dwLowDateTime = self.table[handle][1]
        return 1

    def CloseHandle(self, handle):  # noqa: N802
        self.closed.append(handle)
        return 1


class _Fn:
    """A callable that also takes restype/argtypes, as a ctypes function does."""

    def __init__(self, fn):
        self.fn = fn

    def __call__(self, *args):
        return self.fn(*args)


def test_windows_liveness_reads_a_handle_and_never_signals(monkeypatch):
    fake = _FakeKernel32({41: (259, (7, 9)), 42: (0, (1, 1))}, errors={43: 5})
    surface = type("K", (), {name: _Fn(getattr(fake, name)) for name in
                             ("OpenProcess", "GetExitCodeProcess", "GetProcessTimes", "CloseHandle")})()
    monkeypatch.setattr(mesh, "_IS_WINDOWS", True)
    monkeypatch.setattr(mesh, "_kernel32", lambda: surface)
    monkeypatch.setattr(mesh, "_last_error", lambda: fake.last)

    def no_signal(*args):
        raise AssertionError(f"os.kill{args} must not run on Windows: signal 0 there is CTRL_C_EVENT")

    monkeypatch.setattr(mesh.os, "kill", no_signal)
    assert mesh._pid_alive(41) is True and mesh._pid_started(41) == "win:7:9"
    assert mesh._pid_alive(42) is False            # opened, but it has exited
    assert mesh._pid_alive(43) is True             # access denied: it exists, it is not ours to read
    assert mesh._pid_started(43) == ""
    assert mesh._pid_alive(44) is False            # no such process
    assert fake.closed.count(41) == 2 and 42 in fake.closed
    assert mesh._pid_alive(0) is False and mesh._pid_alive(-1) is False and mesh._pid_alive("x") is False
    assert mesh._pid_alive(None) is False and mesh._pid_started(None) == ""


def test_this_process_is_alive_and_a_spent_pid_is_not():
    import os
    import subprocess

    assert mesh._pid_alive(os.getpid()) is True
    assert mesh._pid_started(os.getpid()) != ""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    assert mesh._pid_alive(child.pid) is False


def test_a_reused_pid_is_not_the_service(tmp_path, monkeypatch):
    import os

    root = tmp_path / "repos"
    d = _fake_repo(root, "NouGenOpen", "open", [])
    m = json.loads((d / mesh.MANIFEST_FILE).read_text())
    m["services"] = [{"name": "open", "argv": ["python", "srv.py"]}]
    (d / mesh.MANIFEST_FILE).write_text(json.dumps(m))
    near = str(d)
    pidfile = mesh._run_dir() / "open.pid"
    pidfile.parent.mkdir(parents=True, exist_ok=True)
    killed = []
    monkeypatch.setattr(mesh.os, "kill", lambda pid, sig: killed.append((pid, sig)) if sig else None)

    # A live pid whose start stamp is someone else's: an unrelated process took the number.
    pidfile.write_text(f"{os.getpid()}\nps:Thu Jan  1 00:00:00 1970\n", encoding="utf-8")
    assert mesh._recorded_pid(pidfile) is None
    assert mesh.status(near)["open"]["pid"] is None
    assert mesh.stop(["open"], near=near) == {"open": "not_running"}
    assert killed == [] and not pidfile.exists()

    # The same pid with its own stamp is the service; so is a pid file from before stamps existed.
    pidfile.write_text(f"{os.getpid()}\n{mesh._pid_started(os.getpid())}\n", encoding="utf-8")
    assert mesh._recorded_pid(pidfile) == os.getpid()
    pidfile.write_text(str(os.getpid()), encoding="utf-8")
    assert mesh._recorded_pid(pidfile) == os.getpid()
    for junk in ("", "abc", "-4", "0", "12 34"):
        pidfile.write_text(junk, encoding="utf-8")
        assert mesh._recorded_pid(pidfile) is None, junk


def test_start_records_a_start_stamp_beside_the_pid(tmp_path, monkeypatch):
    root = tmp_path / "repos"
    d = _fake_repo(root, "NouGenOpen", "open", [])
    (d / "srv.py").write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    m = json.loads((d / mesh.MANIFEST_FILE).read_text())
    m["services"] = [{"name": "open", "argv": ["python", "srv.py"]}]
    (d / mesh.MANIFEST_FILE).write_text(json.dumps(m))
    monkeypatch.setenv("NOUGEN_OPEN_PORT", "59873")         # nothing answers here, so it really starts
    near = str(d)
    up = mesh.start(near=near)
    assert up["open"]["state"] == "started"
    try:
        pid, stamp = mesh._read_pidfile(mesh._run_dir() / "open.pid")
        assert pid == up["open"]["pid"] and stamp == mesh._pid_started(pid) != ""
    finally:
        assert mesh.stop(near=near) == {"open": "stopped"}


# --- setup leaves a config it cannot read alone -----------------------------------------------

def test_setup_refuses_to_replace_an_unreadable_config(tmp_path):
    path = mesh.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    broken = '{"identity": {"machine": "mine"},}'           # one stray comma
    path.write_text(broken, encoding="utf-8")
    with pytest.raises(mesh.MeshError, match="left it alone"):
        mesh.setup(machine_name="other")
    assert path.read_text(encoding="utf-8") == broken
    assert mesh.main(["setup"]) == 1 and path.read_text(encoding="utf-8") == broken

    cfg = mesh.setup(machine_name="other", force=True)
    assert cfg["identity"]["machine"] == "other"
    assert json.loads(path.read_text(encoding="utf-8"))["identity"]["machine"] == "other"
    assert path.with_name(path.name + ".unreadable").read_text(encoding="utf-8") == broken
    assert not path.with_name(path.name + ".tmp").exists()

    path.write_text("   \n", encoding="utf-8")              # an empty file is not somebody's config
    assert mesh.setup()["identity"]["machine"]


# --- the mesh token never leaves the service it was meant for ----------------------------------

@pytest.fixture
def http_box():
    """Start small loopback servers; each records the Authorization header it was sent."""
    import http.server
    import threading
    servers = []

    def make(redirect_to=None):
        seen = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get("Authorization")))
                target = redirect_to(self) if redirect_to and self.path.startswith("/start") else None
                self.send_response(302 if target else 200)
                if target:
                    self.send_header("Location", target)
                self.end_headers()
                if not target:
                    self.wfile.write(b'{"ok": true}')

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return srv.server_address[1], seen

    yield make
    for srv in servers:
        srv.shutdown()
        srv.server_close()


def _http_tool(tmp_path):
    return _fake_repo(tmp_path / "repos", "NouGenOpen", "open",
                      [{"name": "ping", "transport": "http", "method": "GET", "path": "/start"}])


def test_token_is_dropped_when_a_redirect_leaves_the_service(tmp_path, monkeypatch, http_box):
    other, other_seen = http_box()
    port, seen = http_box(lambda h: f"http://127.0.0.1:{other}/landed")
    monkeypatch.setenv("NOUGEN_OPEN_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("NOUGEN_OPEN_TOKEN", "t0ken")
    assert mesh.call("open.ping", {}, near=str(_http_tool(tmp_path))) == {"ok": True}
    assert seen == [("/start", "Bearer t0ken")]
    assert other_seen == [("/landed", None)]


def test_token_is_kept_when_a_redirect_stays_on_the_service(tmp_path, monkeypatch, http_box):
    port, seen = http_box(lambda h: "/moved")
    monkeypatch.setenv("NOUGEN_OPEN_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("NOUGEN_OPEN_TOKEN", "t0ken")
    assert mesh.call("open.ping", {}, near=str(_http_tool(tmp_path))) == {"ok": True}
    assert seen == [("/start", "Bearer t0ken"), ("/moved", "Bearer t0ken")]


def test_origin_covers_scheme_host_and_port():
    assert mesh._origin("https://A.example/x") == mesh._origin("https://a.example:443/y")
    for other in ("http://a.example/x", "https://b.example/x", "https://a.example:8443/x"):
        assert mesh._origin("https://a.example/x") != mesh._origin(other)


def test_forced_setup_starts_over_and_keeps_the_old_file(tmp_path):
    path = mesh.config_path()
    _write(path, {"identity": {"machine": "old-box", "agent": "old-agent", "node": "old-node"},
                  "repos": {"relay": str(tmp_path)}})
    before = path.read_text(encoding="utf-8")
    assert mesh.setup()["identity"]["machine"] == "old-box"
    path.write_text(before, encoding="utf-8")
    cfg = mesh.setup(force=True)
    assert cfg["identity"] == {"machine": "tester-laptop", "node": "standalone"}
    assert cfg["repos"] == {}
    assert path.with_name(path.name + ".replaced").read_text(encoding="utf-8") == before
    assert mesh.machine() == "tester-laptop"             # the file is read again afterwards
    second = path.read_text(encoding="utf-8")
    mesh.setup(force=True)                               # a second force keeps both earlier files
    assert path.with_name(path.name + ".replaced").read_text(encoding="utf-8") == before
    assert path.with_name(path.name + ".replaced.2").read_text(encoding="utf-8") == second


@pytest.mark.parametrize("before", [None, "/elsewhere"])
def test_setup_and_install_leave_the_environment_as_it_was(tmp_path, monkeypatch, before):
    import os
    if before:
        monkeypatch.setenv("NOUGEN_REPOS_DIR", before)
    root = tmp_path / "repos"
    _fake_repo(root, "NouGenRelay", "relay", [])
    assert set(mesh.setup(repos_dir=str(root))["repos"]) == {"relay"}
    assert os.environ.get("NOUGEN_REPOS_DIR") == before
    assert mesh.install(str(root), only=["relay"], dry_run=True)["relay"]["state"] == "present"
    assert os.environ.get("NOUGEN_REPOS_DIR") == before


def test_remote_call_without_the_repo_says_why():
    with pytest.raises(mesh.MeshError, match="manifest is needed to call it on south") as err:
        mesh.call("tracker.anything", {}, at="south")
    assert "at=<node>" not in str(err.value)


# ---- a token never crosses the network in clear -----------------------------------------------
@pytest.mark.parametrize("url, safe", [
    ("https://mesh.example/x", True), ("http://127.0.0.1:8790/x", True), ("http://localhost:1/x", True),
    ("http://[::1]:8790/x", True), ("http://10.0.0.5:8790/x", False), ("http://mesh.example/x", False),
    ("http://127.0.0.1.evil.example/x", False), ("http://127.0.0.1@evil.example/x", False)])
def test_token_rides_only_over_tls_or_loopback(url, safe, monkeypatch):
    assert mesh._token_safe(url) is safe
    monkeypatch.setenv("NOUGEN_MESH_ALLOW_CLEARTEXT_TOKEN", "1")
    assert mesh._token_safe(url)


@pytest.mark.parametrize("base, sent", [("http://10.0.0.5:8790", False), ("https://mesh.example", True)])
def test_a_withheld_token_is_not_sent_and_the_refusal_says_why(base, sent, monkeypatch):
    seen = {}

    class Refuses:
        def open(self, req, timeout):
            seen["auth"] = req.get_header("Authorization")
            raise mesh.urllib.error.HTTPError(req.full_url, 401, "no", {}, None)

    monkeypatch.setenv("NOUGEN_OPEN_TOKEN", "t0ken")
    monkeypatch.setattr(mesh, "endpoint", lambda *a, **k: base)
    monkeypatch.setattr(mesh.urllib.request, "build_opener", lambda *a: Refuses())
    with pytest.raises(mesh.MeshError) as err:
        mesh._call_http({"repo": "open", "name": "ask"}, {}, None, 1)
    assert (seen["auth"] == "Bearer t0ken") is sent
    assert ("token was not sent" in str(err.value)) is (not sent)
    assert "t0ken" not in str(err.value)


def test_a_clones_own_name_wins_over_the_box_file(monkeypatch, tmp_path):
    _write(tmp_path / "home" / "mesh.json", {"identity": {"machine": "box", "agent": "box-lane"}})
    monkeypatch.setattr(mesh, "_git_config", {"nougen.machine": "clone", "nougen.agent": "clone-lane"}.get)
    assert (mesh.machine(), mesh.agent()) == ("clone", "clone-lane")
    monkeypatch.setenv("NOUGEN_AGENT", "env-lane")
    assert mesh.agent() == "env-lane"


def test_setup_never_saves_or_trusts_a_placeholder_lane(tmp_path):
    assert "agent" not in mesh.setup()["identity"]
    path = tmp_path / "home" / "mesh.json"
    _write(path, {"identity": {"machine": "box", "agent": "unknown-agent"}})
    assert "agent" not in mesh.setup()["identity"]
    assert mesh.setup(agent_name="mine")["identity"]["agent"] == "mine"
    assert mesh.setup()["identity"]["agent"] == "mine"


def test_the_network_suffix_is_not_part_of_the_name(monkeypatch):
    for host, want in (("Studio-Mac.local", "studio-mac"), ("box.corp.example", "box-corp-example"), (".local", "local")):
        monkeypatch.setattr(mesh, "_hostname", lambda host=host: host)
        assert mesh.machine() == want


def test_a_call_to_this_box_skips_the_proxy(monkeypatch):
    """The real opener, with a listener standing in for a proxy on another machine."""
    import http.server
    import threading
    seen = []

    class Listener(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append((self.server.role, self.headers.get("Authorization")))
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    servers = {}
    for role in ("service", "proxy"):
        servers[role] = http.server.HTTPServer(("127.0.0.1", 0), Listener)
        servers[role].role = role
        threading.Thread(target=servers[role].serve_forever, daemon=True).start()
    try:
        for var in ("no_proxy", "NO_PROXY"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{servers['proxy'].server_port}")
        monkeypatch.setenv("NOUGEN_MESH_TOKEN", "t0ken")
        monkeypatch.setenv("NOUGEN_RELAY_URL", f"http://127.0.0.1:{servers['service'].server_port}")
        mesh._call_http({"repo": "relay", "name": "ping", "path": "/ping"}, {}, None, 5)
    finally:
        for server in servers.values():
            server.shutdown()
            server.server_close()
    assert seen == [("service", "Bearer t0ken")]


# ---------------------------------------------------------------- review follow-up
def _cli(tmp_path, code, *argv):
    return {"repo": "open", "name": "say", "repo_dir": str(tmp_path), "argv": [sys.executable, "-c", code, *argv]}


_ECHO = "import json,sys;print(json.dumps(sys.argv[1:]))"


@pytest.mark.parametrize("value", ["--save", "-o", "--out=/etc/x y"])
def test_a_caller_cannot_add_an_option_to_a_cli_tool(tmp_path, value):
    with pytest.raises(mesh.MeshError, match="read as an option"):
        mesh._call_cli(_cli(tmp_path, _ECHO, "{path}"), {"path": value}, 20)


@pytest.mark.parametrize("value", ["-5", "- item", "-", "./-name", "a --b"])
def test_values_that_only_start_with_a_dash_still_pass(tmp_path, value):
    assert mesh._call_cli(_cli(tmp_path, _ECHO, "{path}"), {"path": value}, 20) == [value]


def test_after_a_double_dash_every_value_passes(tmp_path):
    assert mesh._call_cli(_cli(tmp_path, _ECHO, "--", "{q}"), {"q": "--save"}, 20)[-1] == "--save"


@pytest.mark.parametrize("text", ["caf\u00e9 \u2713", "\u201cquoted\u201d", "\u0141\u00f3d\u017a"])
def test_tool_output_keeps_its_letters(tmp_path, text):
    python_child = f"print({ascii(text)})"
    raw_bytes = f"import sys;sys.stdout.buffer.write({text.encode('utf-8')!r})"
    for code in (python_child, raw_bytes):
        assert mesh._call_cli(_cli(tmp_path, code), {}, 20) == text
    with pytest.raises(mesh.MeshError, match=re.escape(text)):
        mesh._call_cli(_cli(tmp_path, f"import sys;sys.exit({ascii(text)})"), {}, 20)


def test_output_that_is_not_utf8_is_still_read(tmp_path, monkeypatch):
    monkeypatch.setattr(mesh.locale, "getpreferredencoding", lambda do_setlocale=True: "cp1252")
    assert mesh._call_cli(_cli(tmp_path, "import sys;sys.stdout.buffer.write(b'caf\\xe9')"), {}, 20) == "caf\u00e9"


@pytest.mark.parametrize("at", ["../admin#", "..", "x?y=", "a/b", "a b", "evil@host"])
def test_a_node_name_cannot_rewrite_the_address(monkeypatch, at):
    monkeypatch.setenv("NOUGEN_INGRESS_URL", "https://door.example")
    with pytest.raises(mesh.MeshError, match="not a node name"):
        mesh.endpoint("open", at)
    assert mesh.endpoint("open", "South") == "https://door.example/south/open"


@pytest.mark.parametrize("encoding", ["utf-16", "utf-8-sig"])
def test_setup_keeps_a_config_saved_by_a_windows_tool(encoding):
    path = mesh.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(json.dumps({"identity": {"machine": "mine"}, "nodes": {"south": {}}}).encode(encoding))
    assert mesh.machine() == "mine"
    assert mesh.setup()["identity"]["machine"] == "mine"
    assert "south" in json.loads(path.read_text(encoding="utf-8"))["nodes"]


def test_setup_leaves_bytes_it_cannot_read_alone():
    path = mesh.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x81\x8d\xff not text")
    with pytest.raises(mesh.MeshError, match="left it alone"):
        mesh.setup()
    assert path.read_bytes() == b"\x81\x8d\xff not text"


@pytest.mark.parametrize("alive,said,kept", [(True, "failed", True), (False, "not_running", False)])
def test_a_failed_stop_keeps_the_record_while_the_service_runs(monkeypatch, alive, said, kept):
    def refuse(pid, sig):
        raise PermissionError("denied")
    pidfile = mesh._run_dir() / "svc.pid"
    pidfile.parent.mkdir(parents=True, exist_ok=True)
    pidfile.write_text("4242\n", encoding="utf-8")
    monkeypatch.setattr(mesh, "services", lambda near=None: {"svc": {"repo": "open"}})
    monkeypatch.setattr(mesh, "_recorded_pid", lambda f: 4242)
    monkeypatch.setattr(mesh, "_pid_alive", lambda pid: alive)
    monkeypatch.setattr(mesh.os, "kill", refuse)
    assert mesh.stop()["svc"].startswith(said)
    assert pidfile.exists() is kept


def test_two_setups_at_once_keep_both_answers(monkeypatch):
    """The second run waits for the first: neither saves over the other's answer."""
    first_is_in, second_is_done, turn = threading.Event(), threading.Event(), []

    def slow_scan(near=None):
        turn.append(1)
        if len(turn) == 1:          # the first run stops halfway: it has read the config, not written it
            first_is_in.set()
            second_is_done.wait(1)
        return {}
    monkeypatch.setattr(mesh, "installed", slow_scan)
    failed = []

    def run(done=None, **answers):
        try:
            mesh.setup(**answers)
        except Exception as exc:    # a thread would swallow it
            failed.append(exc)
        if done:
            done.set()
    first = threading.Thread(target=run, kwargs={"machine_name": "from-first"})
    first.start()
    assert first_is_in.wait(10)
    second = threading.Thread(target=run, kwargs={"done": second_is_done, "node_name": "from-second"})
    second.start()
    first.join(20), second.join(20)
    assert failed == []
    saved = json.loads(mesh.config_path().read_text(encoding="utf-8"))["identity"]
    assert (saved["machine"], saved["node"]) == ("from-first", "from-second")


def test_setup_uses_its_own_temporary_file_and_leaves_none_behind():
    path = mesh.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    someone_elses = path.with_name(path.name + ".tmp")
    someone_elses.write_text("half a config", encoding="utf-8")
    mesh.setup()
    assert someone_elses.read_text(encoding="utf-8") == "half a config"
    assert [p.name for p in path.parent.glob("*.tmp")] == [someone_elses.name]


def test_setup_says_so_when_another_run_never_finishes(monkeypatch):
    monkeypatch.setenv("NOUGEN_MESH_LOCK_WAIT_S", "0.2")
    path = mesh.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with mesh._writer_lock(path):
        with pytest.raises(mesh.MeshError, match="another setup"):
            mesh.setup()
    assert not path.exists()
    mesh.setup()                    # the lock goes with its holder
    assert path.exists()


def _recorded_service(monkeypatch, pid=4242):
    pidfile = mesh._run_dir() / "svc.pid"
    pidfile.parent.mkdir(parents=True, exist_ok=True)
    pidfile.write_text(f"{pid}\n{mesh._pid_started(pid)}\n", encoding="utf-8")
    monkeypatch.setattr(mesh, "services", lambda near=None: {"svc": {"repo": "open"}})
    return pidfile


def test_stop_keeps_the_record_until_the_service_has_exited(monkeypatch):
    monkeypatch.setenv("NOUGEN_MESH_STOP_WAIT_S", "0")
    pidfile = _recorded_service(monkeypatch)
    alive = [True]
    monkeypatch.setattr(mesh, "_recorded_pid", lambda f: 4242 if alive[0] else None)
    monkeypatch.setattr(mesh.os, "kill", lambda pid, sig: None)      # delivered, not obeyed
    assert mesh.stop() == {"svc": "stopping"}
    assert pidfile.exists()
    alive[0] = False
    assert mesh.stop() == {"svc": "not_running"}
    assert not pidfile.exists()


def test_stop_waits_for_a_service_that_is_slow_to_exit(monkeypatch):
    pidfile = _recorded_service(monkeypatch)
    looks = []
    monkeypatch.setattr(mesh, "_recorded_pid", lambda f: looks.append(1) or (4242 if len(looks) < 4 else None))
    monkeypatch.setattr(mesh.os, "kill", lambda pid, sig: None)
    assert mesh.stop() == {"svc": "stopped"}
    assert len(looks) >= 4
    assert not pidfile.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows ends the process outright, so nothing can ignore it")
def test_a_service_that_ignores_the_signal_is_still_on_record(monkeypatch):
    monkeypatch.setenv("NOUGEN_MESH_STOP_WAIT_S", "0.3")
    stubborn = "import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);print('up',flush=True);time.sleep(60)"
    proc = subprocess.Popen([sys.executable, "-c", stubborn], stdout=subprocess.PIPE)
    try:
        assert proc.stdout.readline().strip() == b"up"
        pidfile = _recorded_service(monkeypatch, proc.pid)
        assert mesh.stop() == {"svc": "stopping"}
        assert pidfile.exists()
        proc.kill()
        proc.wait(10)
        assert mesh.stop() == {"svc": "not_running"}
    finally:
        proc.kill()
        proc.wait(10)
        proc.stdout.close()


def test_a_proxy_answer_is_not_the_service_answering(monkeypatch):
    """Health is asked on loopback; a proxy's 502 there read as "already up", so the service never started."""
    import http.server
    import socket
    import urllib.request

    class Proxy(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(502)
            self.end_headers()

        def log_message(self, *a):
            pass

    proxy = http.server.HTTPServer(("127.0.0.1", 0), Proxy)
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        closed = s.getsockname()[1]
    for var in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy.server_port}")
    monkeypatch.setenv("NOUGEN_OPEN_PORT", str(closed))
    monkeypatch.setattr(urllib.request, "_opener", None)  # urlopen keeps the proxies it first saw
    try:
        assert mesh._service_state({"name": "open", "repo": "open"})["answers"] is False
        monkeypatch.setenv("NOUGEN_OPEN_PORT", str(proxy.server_port))
        assert mesh._service_state({"name": "open", "repo": "open"})["answers"] is True  # a real listener still counts
    finally:
        proxy.shutdown()
        proxy.server_close()
