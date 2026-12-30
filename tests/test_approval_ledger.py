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


def test_runner_runs_an_approved_call_once_and_records_it(ledger):
    d = Driver()
    r = runner(ledger, d)
    assert "approval_required" in r.run_batch([BLOCK])[0]["content"]
    key, info = next(iter(r.pending.items()))
    assert "4242" not in ledger.get(info["request_id"])["label"]
    r.approve_pending(key)
    assert not r.run_batch([BLOCK])[0].get("is_error")
    assert ledger.get(info["request_id"])["state"] == DONE
    assert r.run_batch([BLOCK])[0]["is_error"] and d.calls == 1


def test_a_new_session_cannot_use_an_old_approval(ledger):
    """Same URL, same click, but the reference may be another control now."""
    old, new = Driver(), Driver()
    ra, rb = runner(ledger, old), runner(ledger, new)
    ra.run_batch([BLOCK])
    key, info = next(iter(ra.pending.items()))
    ra.approve_pending(key)
    rb._granted[key] = info["request_id"]
    rb.policy.approve(key)
    assert "already used or expired" in rb.run_batch([BLOCK])[0]["content"] and new.calls == 0
    assert ledger.answer(info["request_id"]) == "not run yet: approved"
    ra.run_batch([BLOCK])
    assert old.calls == 1


def test_an_approval_the_record_never_saw_is_refused(ledger):
    d = Driver()
    r = runner(ledger, d)
    r.run_batch([BLOCK])
    r.policy.approve(next(iter(r.pending)))
    assert "no record" in r.run_batch([BLOCK])[0]["content"] and d.calls == 0


def test_a_late_yes_is_refused(tmp_path):
    d = Driver()
    r = runner(ApprovalLedger(tmp_path / "late.db", ttl_s=-1), d, confirm=lambda _: True)
    assert "cannot be used" in r.run_batch([BLOCK])[0]["content"] and d.calls == 0


def test_auto_allowed_calls_need_no_approval_record(ledger):
    d = Driver()
    r = bt.ToolsetRunner(d, bt.ScopePolicy(auto_allow=["left_click"]), bt.AuditLog(None), ledger=ledger)
    assert not r.run_batch([BLOCK])[0].get("is_error") and d.calls == 1


@pytest.mark.parametrize("with_ledger", [True, False])
def test_two_batches_at_once_share_no_approval(ledger, with_ledger):
    d = Driver()
    r = runner(ledger if with_ledger else None, d)
    r.run_batch([BLOCK])
    r.approve_pending(next(iter(r.pending)))
    real, both = r.policy.decide, threading.Barrier(2)

    def decide(*a):
        got = real(*a)
        try:
            both.wait(timeout=0.5)  # without the lock, both threads meet here holding an ALLOW
        except threading.BrokenBarrierError:
            pass
        return got
    r.policy.decide = decide
    ts = [threading.Thread(target=r.run_batch, args=([BLOCK],)) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert d.calls == 1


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
