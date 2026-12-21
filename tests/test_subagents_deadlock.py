# Deadlock regression (live report 2026-12-21, v7.9.7): the agent-command
# /subagents held _subagent_lock while formatting lines, and
# subagent_color() -> viewable_sessions() re-acquired the same
# non-reentrant lock — the calling thread deadlocked on ITSELF and every
# other thread (subagent streams, run_cmd sleep-caps, the 1h reaper)
# piled onto the dead lock. Whole app frozen with 2+ agents running.
#
# Repro proven live via py-spy (MainThread at viewable_sessions:8643
# inside _try_plugin_cmd:10980) and deterministically below.
#
# NOTE on cleanup: registration/cleanup use direct dict ops (GIL-atomic)
# instead of `with _subagent_lock` — against the UNFIXED code the worker
# thread dies holding the lock, and a locked cleanup would hang the
# whole test process instead of failing the assert.
import threading
import time

import prism32


class _FakeSubAgent:
    """Minimal stand-in registered in _SUBAGENTS."""

    id = "sa_99"
    done = False
    error = ""
    result = ""
    task = "deadlock repro task"
    _step = 3
    max_steps = 200
    used_providers = ["repro-provider"]
    resolved_provider = "repro-provider"
    provider = ""

    def status_str(self):
        return f"[sa_99] RUNNING step 3/200  prov: repro-provider  task: t"


def test_subagents_agent_cmd_completes_with_subagent_registered():
    """_try_plugin_cmd('/subagents') must return, not hang, when a
    subagent is registered (the v7.9.7 freeze repro)."""
    prism32._SUBAGENTS["sa_99"] = _FakeSubAgent()  # GIL-atomic registration
    try:
        result = {}
        err = {}

        def _run():
            try:
                result["out"] = prism32._try_plugin_cmd("/subagents")
            except Exception as e:  # pragma: no cover
                err["e"] = e

        th = threading.Thread(target=_run)
        th.daemon = True
        th.start()
        th.join(timeout=10)
        assert not th.is_alive(), (
            "/subagents agent command deadlocked (self re-acquire of "
            "_subagent_lock while holding it)")
        assert "e" not in err, err.get("e")
        assert result.get("out"), "expected a subagent listing"
        assert "sa_99" in result["out"]
    finally:
        prism32._SUBAGENTS.pop("sa_99", None)  # GIL-atomic cleanup


def test_subagent_lock_is_reentrant():
    """Defense in depth: _subagent_lock must be reentrant (RLock) so a
    same-thread nested acquire (viewable_sessions inside a locked
    listing) can never self-deadlock again."""
    assert isinstance(prism32._subagent_lock, type(threading.RLock())), (
        "_subagent_lock must be reentrant (threading.RLock)")
    with prism32._subagent_lock:
        # same-thread nested acquire must not block (this is the exact
        # v7.9.7 hang: /subagents held the lock, subagent_color walked
        # viewable_sessions and re-acquired it on the SAME thread)
        prism32._subagent_lock.acquire(timeout=2)
        prism32._subagent_lock.release()


def test_viewable_sessions_callable_while_lock_held():
    """subagent_color() (used inside locked listings) walks
    viewable_sessions() — same-thread nested acquire must return."""
    with prism32._subagent_lock:
        started = time.time()
        sessions = prism32.viewable_sessions()
        assert time.time() - started < 2, "nested viewable_sessions() blocked"
    assert isinstance(sessions, list)


def test_subagent_color_callable_while_lock_held():
    """The exact v7.9.7 hang path: subagent_color('sa_99') while the
    lock is held by the SAME thread (the /subagents listing did this)."""
    prism32._SUBAGENTS["sa_99"] = _FakeSubAgent()
    try:
        with prism32._subagent_lock:
            started = time.time()
            color = prism32.subagent_color("sa_99")
            name = prism32.subagent_color_name("sa_99")
            assert time.time() - started < 2, (
                "subagent_color() deadlocked under a held _subagent_lock")
        assert color, "expected a color for a registered subagent"
        assert name, "expected a color NAME for a registered subagent"
    finally:
        prism32._SUBAGENTS.pop("sa_99", None)
