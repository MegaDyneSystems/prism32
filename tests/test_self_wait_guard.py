"""Self-wait guard (live deadlock 2026-12-18): a spawned subagent read
its own spawn notice in the shared quantum context, decided to 'wait for
the running subagent', and emitted `/wait sa_0` — parking itself in
_wait_for_work FOREVER (its own done flag can never flip while it is the
one waiting, the default wait is indefinite, and subagent threads get no
Escape). _wait_for_work must exclude the calling subagent (via who=
'shard_<id>') from its own wait targets."""
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
exec(open(os.path.join(os.path.dirname(__file__), '..', 'prism32.py')).read().split("if __name__")[0])


class _FakeSA:
    def __init__(self, sid):
        self.id = sid
        self.task = "test task for " + sid
        self.done = False
        self.result = None
        self.error = None

    def status_str(self):
        return f"[{self.id}] {'DONE' if self.done else 'RUNNING'}"


def _with_sa(sid):
    sa = _FakeSA(sid)
    with _subagent_lock:
        _SUBAGENTS[sid] = sa
    return sa


def _drop_sa(sid):
    with _subagent_lock:
        _SUBAGENTS.pop(sid, None)


def test_subagent_waiting_on_itself_returns_immediately():
    sa = _with_sa("sa_42")
    try:
        out = {}

        def _call():
            out['r'] = _wait_for_work("sa_42", who="shard_sa_42")

        th = threading.Thread(target=_call, daemon=True)
        th.start()
        th.join(timeout=5)
        assert not th.is_alive(), "self-wait deadlocked (guard missing)"
        assert "cannot wait for itself" in out.get('r', ""), out.get('r')
    finally:
        _drop_sa("sa_42")


def test_subagent_self_wait_excluded_but_others_still_waited():
    """who='shard_sa_1' waiting on 'sa_1 sa_2' must drop sa_1 (itself)
    but keep waiting for sa_2 — and finish once sa_2 completes."""
    sa1 = _with_sa("sa_1")
    sa2 = _with_sa("sa_2")
    try:
        out = {}

        def _call():
            out['r'] = _wait_for_work("sa_1 sa_2", who="shard_sa_1")

        th = threading.Thread(target=_call, daemon=True)
        th.start()
        time.sleep(1.0)
        assert th.is_alive(), "must keep waiting for sa_2 (the other id)"
        sa2.done = True
        sa2.result = "finished"
        th.join(timeout=5)
        assert not th.is_alive(), "did not finish after sa_2 completed"
        assert "Waited work finished" in out.get('r', ""), out.get('r')
    finally:
        _drop_sa("sa_1")
        _drop_sa("sa_2")


def test_operator_wait_unaffected_by_guard():
    """who=None (the operator at the REPL) still waits for everything —
    the guard must only exclude the CALLING subagent."""
    sa = _with_sa("sa_7")
    try:
        out = {}

        def _call():
            out['r'] = _wait_for_work("sa_7")

        th = threading.Thread(target=_call, daemon=True)
        th.start()
        time.sleep(1.0)
        assert th.is_alive(), "operator wait must still block for sa_7"
        sa.done = True
        sa.result = "ok"
        th.join(timeout=5)
        assert not th.is_alive()
        assert "Waited work finished" in out.get('r', "")
    finally:
        _drop_sa("sa_7")


def test_wait_dispatch_passes_who_through():
    """/wait from an execute block routes through _try_plugin_cmd, which
    must forward `who` so subagent callers get the guard."""
    sa = _with_sa("sa_9")
    try:
        out = {}
        t0 = time.time()

        def _call():
            out['r'] = _try_plugin_cmd("/wait sa_9", who="shard_sa_9")

        th = threading.Thread(target=_call, daemon=True)
        th.start()
        th.join(timeout=5)
        assert not th.is_alive(), "/wait routed without the self-guard"
        assert time.time() - t0 < 5
        assert "cannot wait for itself" in out.get('r', "")
    finally:
        _drop_sa("sa_9")


if __name__ == '__main__':
    import pytest
    raise SystemExit(pytest.main([__file__]))
