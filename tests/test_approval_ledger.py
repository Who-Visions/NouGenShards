import threading

import pytest

from nougen_shards import browser_toolset as bt
from nougen_shards.approval_ledger import DONE, FAILED, RUNNING, ApprovalLedger


@pytest.fixture
def ledger(tmp_path):
    return ApprovalLedger(tmp_path / "a.db", ttl_s=60)


def test_one_approval_runs_once_and_a_repeated_reply_is_refused(ledger):
    rid = ledger.request("k")
    assert not ledger.claim(rid, "k")  # nobody said yes yet
    assert ledger.decide(rid, True) and not ledger.decide(rid, True)
    assert ledger.claim(rid, "k") and not ledger.claim(rid, "k")
    assert ledger.finish(rid, True) and ledger.get(rid)["state"] == DONE
    assert not ledger.decide(rid, True) and not ledger.claim(rid, "k")


def test_an_approval_does_not_fit_another_call(ledger):
    rid = ledger.request("k")
    ledger.decide(rid, True)
    assert not ledger.claim(rid, "other") and ledger.claim(rid, "k")


def test_refused_or_expired_never_runs(ledger, tmp_path):
    rid = ledger.request("k")
    ledger.decide(rid, False)
    assert not ledger.decide(rid, True) and not ledger.claim(rid, "k")
    late = ApprovalLedger(tmp_path / "b.db", ttl_s=-1)
    assert not late.decide(late.request("k"), True)


def test_many_threads_one_winner(ledger):
    rid = ledger.request("k")
    ledger.decide(rid, True)
    wins, gate = [], threading.Barrier(8)

    def go():
        gate.wait()
        wins.append(ledger.claim(rid, "k"))
    ts = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(wins) == [False] * 7 + [True]


class Driver:
    def __init__(self, boom=None):
        self.calls, self.boom = 0, boom

    def implemented(self):
        return bt.BROWSER_MEMBERS

    def page_url(self):
        return "https://shop.example.com/pay?card=4242"

    def viewport(self):
        return (800, 600)

    def browser_state(self):
        return None

    def call(self, member, tool_input):
        self.calls += 1
        if self.boom:
            raise self.boom
        return "OK"


BLOCK = {"type": "tool_use", "toolset_name": bt.BROWSER, "id": "t1", "name": "left_click", "input": {"coordinate": [1, 2]}}


def runner(ledger, driver, **kw):
    return bt.ToolsetRunner(driver, bt.ScopePolicy(), bt.AuditLog(None), ledger=ledger, **kw)


def test_runner_approval_survives_a_restart_and_runs_once(ledger):
    first = Driver()
    r = runner(ledger, first)
    assert "approval_required" in r.run_batch([BLOCK])[0]["content"]
    rid = next(iter(r.pending.values()))["request_id"]
    assert "4242" not in ledger.get(rid)["label"]
    again = Driver()
    r2 = runner(ledger, again)
    r2.approve_request(rid)
    assert not r2.run_batch([BLOCK])[0].get("is_error")
    assert ledger.get(rid)["state"] == DONE
    with pytest.raises(bt.ToolError, match="run once"):
        r2.approve_request(rid)
    assert r2.run_batch([BLOCK])[0]["is_error"] and (first.calls, again.calls) == (0, 1)


def test_two_runners_cannot_both_spend_one_approval(ledger):
    a, b = Driver(), Driver()
    ra, rb = runner(ledger, a), runner(ledger, b)
    ra.run_batch([BLOCK])
    key, info = next(iter(ra.pending.items()))
    ra.approve_pending(key)
    rb._granted[key] = info["request_id"]
    rb.policy.approve(key)
    ra.run_batch([BLOCK])
    assert "already used" in rb.run_batch([BLOCK])[0]["content"] and (a.calls, b.calls) == (1, 0)


def test_error_and_crash_are_told_apart(ledger):
    for boom, state in ((RuntimeError("x"), FAILED), (KeyboardInterrupt(), RUNNING)):
        seen = []
        real = ledger.request
        ledger.request = lambda *a: seen.append(real(*a)) or seen[-1]
        r = runner(ledger, Driver(boom), confirm=lambda _: True)
        if state == RUNNING:
            with pytest.raises(KeyboardInterrupt):
                r.run_batch([BLOCK])
            assert "may have happened" in ledger.answer(seen[0])
        else:
            r.run_batch([BLOCK])
        ledger.request = real
        assert ledger.get(seen[0])["state"] == state


def test_no_ledger_unless_the_setting_names_one(monkeypatch, tmp_path):
    monkeypatch.delenv("NOUGEN_APPROVAL_LEDGER", raising=False)
    assert ApprovalLedger.from_env() is None
    monkeypatch.setenv("NOUGEN_APPROVAL_LEDGER", str(tmp_path / "x" / "a.db"))
    assert ApprovalLedger.from_env().path.exists()
