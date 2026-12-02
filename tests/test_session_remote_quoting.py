"""Remote ssh commands built by RemoteSessionManager must keep untrusted text as one inert argument.

The POSIX remote login shell expands $(...), backticks and $VAR inside double quotes, so a
message interpolated with plain double quotes could run commands on the remote node.
"""
import shlex

import pytest

from nougen_shards import sessions
from nougen_shards.sessions import RemoteSessionManager

HOSTILE = 'hi there $(touch /tmp/pwned) `id` "quoted" $HOME'


class _Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)

        class _Res:
            stdout = ""
            stderr = ""

        return _Res()


@pytest.fixture
def recorder(monkeypatch):
    rec = _Recorder()
    monkeypatch.setattr(sessions.subprocess, "run", rec)
    monkeypatch.setattr(sessions, "get_current_node", lambda: "whoart")
    return rec


def test_send_to_session_posix_node_quotes_message(recorder):
    RemoteSessionManager.send_to_session("sess-1", HOSTILE, node="phoebus")
    argv = recorder.calls[-1]
    assert argv[0] == "ssh" and argv[1] == "phoebus"
    remote = argv[2]
    tokens = shlex.split(remote)
    assert tokens[-1] == HOSTILE
    assert tokens[-2] == "sess-1"


def test_wake_remote_session_posix_node_quotes_task(recorder):
    RemoteSessionManager.wake_remote_session("phoebus", HOSTILE)
    remote = recorder.calls[-1][2]
    tokens = shlex.split(remote)
    assert tokens[-1] == f"[FLEET WAKE COMMAND from whoart]: {HOSTILE}"
