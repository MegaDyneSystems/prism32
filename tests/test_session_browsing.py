"""Feature 1 — Left/Right arrow session browsing.

While swarms run, Left/Right arrows cycle the viewed session through the
main agent session and every active subagent session. The status bar shows
which session is being viewed ("[Viewing: sa_3]") plus that session's
recent output/context; viewing the main agent shows the normal status.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import prism32
from prism32 import build_status_bar, strip_ansi


class _FakeSA:
    """Minimal running-subagent stand-in (attributes read by the viewer)."""

    def __init__(self, sid="sa_1", done=False):
        self.id = sid
        self.task = "fake task"
        self.done = done
        self.result = None
        self.error = None
        self._step = 4
        self.max_steps = 200
        self._history = [{"role": "assistant", "content": "checking the logs now"}]
        self._last_cmd_snippet = "tail -n 50 /var/log/syslog"
        self._steered = []

    def steer(self, message):
        self._steered.append(message)
        self._history.append({"role": "user",
                              "content": f"[STEER — from the captain agent] {message}"})


class _SessionBrowsingBase:
    """Shared state reset — the viewer globals are module-level."""

    def setup_method(self):
        self._saved_subs = dict(prism32._SUBAGENTS)
        self._saved_viewed = prism32._VIEWED_SESSION
        prism32._SUBAGENTS.clear()
        prism32._VIEWED_SESSION = "main"

    def teardown_method(self):
        prism32._SUBAGENTS.clear()
        prism32._SUBAGENTS.update(self._saved_subs)
        prism32._VIEWED_SESSION = self._saved_viewed


class TestViewableSessions(_SessionBrowsingBase):
    def test_main_only_when_no_subagents(self):
        assert prism32.viewable_sessions() == ["main"]

    def test_active_subagents_are_viewable(self):
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1", done=False)
        prism32._SUBAGENTS["sa_2"] = _FakeSA("sa_2", done=True)
        assert prism32.viewable_sessions() == ["main", "sa_1"]

    def test_order_is_main_then_subagents(self):
        prism32._SUBAGENTS["sa_2"] = _FakeSA("sa_2")
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        assert prism32.viewable_sessions()[0] == "main"
        assert set(prism32.viewable_sessions()[1:]) == {"sa_1", "sa_2"}


class TestCycleViewedSession(_SessionBrowsingBase):
    def test_no_subagents_does_nothing(self):
        assert prism32.cycle_viewed_session(1) is None
        assert prism32.viewed_session() == "main"

    def test_right_cycles_forward_and_wraps(self):
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        assert prism32.cycle_viewed_session(1) == "sa_1"
        assert prism32.cycle_viewed_session(1) == "main"

    def test_left_cycles_backward_and_wraps(self):
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        prism32._SUBAGENTS["sa_2"] = _FakeSA("sa_2")
        assert prism32.cycle_viewed_session(-1) == "sa_2"
        assert prism32.cycle_viewed_session(-1) == "sa_1"
        assert prism32.cycle_viewed_session(-1) == "main"

    def test_viewed_subagent_that_finishes_snaps_back_to_main(self):
        sa = _FakeSA("sa_1")
        prism32._SUBAGENTS["sa_1"] = sa
        prism32.cycle_viewed_session(1)
        assert prism32.viewed_session() == "sa_1"
        sa.done = True
        assert prism32.viewed_session() == "main"

    def test_viewed_session_snippet_shows_recent_output(self):
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        prism32.cycle_viewed_session(1)
        snip = prism32.viewed_session_snippet()
        assert "checking the logs" in snip or "tail -n" in snip
        assert "step 4/200" in snip

    def test_viewed_session_snippet_empty_for_main(self):
        assert prism32.viewed_session_snippet() == ""


class TestStatusBarIndicator(_SessionBrowsingBase):
    def test_main_view_shows_normal_status(self):
        bar = strip_ansi(build_status_bar())
        assert "[Viewing:" not in bar
        assert "Prism32" in bar

    def test_subagent_view_shows_viewing_tag(self):
        prism32._SUBAGENTS["sa_3"] = _FakeSA("sa_3")
        prism32.cycle_viewed_session(1)
        bar = strip_ansi(build_status_bar())
        assert "[Viewing: sa_3]" in bar

    def test_subagent_view_shows_recent_output_in_status_area(self):
        prism32._SUBAGENTS["sa_3"] = _FakeSA("sa_3")
        prism32.cycle_viewed_session(1)
        bar = strip_ansi(build_status_bar())
        assert "checking the logs" in bar or "tail -n" in bar


class TestArrowKeyBrowsing(_SessionBrowsingBase):
    """Raw keyboard loop (_interjection_poll) handles \\x1b[D / \\x1b[C."""

    def _poll_key(self, data):
        old_select = prism32.select
        old_read = os.read
        old_stdin = sys.stdin
        old_active = prism32._INTERJECTION_ACTIVE
        old_buf = prism32._INTERJECTION_BUF
        old_cur = prism32._INTERJECTION_CURSOR
        old_typed = prism32._INTERJECTION_HAS_TYPED
        old_esc = prism32._INTERJECTION_ESCAPE
        old_esc_buf = prism32._INTERJECTION_ESCAPE_BUF

        class FakeSelect:
            @staticmethod
            def select(readable, writable, exceptional, timeout):
                return ([0], [], [])

        class FakeStdin:
            def fileno(self):
                return 0

        try:
            prism32.clear_agent_cancel()
            prism32.select = FakeSelect
            os.read = lambda fd, size: data
            sys.stdin = FakeStdin()
            prism32._INTERJECTION_ACTIVE = True
            prism32._INTERJECTION_BUF = ""
            prism32._INTERJECTION_CURSOR = 0
            prism32._INTERJECTION_HAS_TYPED = False
            prism32._INTERJECTION_ESCAPE = False
            prism32._INTERJECTION_ESCAPE_BUF = ""
            return prism32._interjection_poll()
        finally:
            prism32.clear_agent_cancel()
            prism32.select = old_select
            os.read = old_read
            sys.stdin = old_stdin
            prism32._INTERJECTION_ACTIVE = old_active
            prism32._INTERJECTION_BUF = old_buf
            prism32._INTERJECTION_CURSOR = old_cur
            prism32._INTERJECTION_HAS_TYPED = old_typed
            prism32._INTERJECTION_ESCAPE = old_esc
            prism32._INTERJECTION_ESCAPE_BUF = old_esc_buf

    def test_right_arrow_cycles_to_next_session(self):
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        prism32._SUBAGENTS["sa_2"] = _FakeSA("sa_2")
        assert self._poll_key(b"\x1b[C") is None
        assert prism32.viewed_session() == "sa_1"
        assert self._poll_key(b"\x1b[C") is None
        assert prism32.viewed_session() == "sa_2"
        assert self._poll_key(b"\x1b[C") is None
        assert prism32.viewed_session() == "main"

    def test_left_arrow_cycles_to_previous_session(self):
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        prism32._SUBAGENTS["sa_2"] = _FakeSA("sa_2")
        assert self._poll_key(b"\x1b[D") is None
        assert prism32.viewed_session() == "sa_2"

    def test_arrow_keys_do_not_cancel_agent(self):
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        assert self._poll_key(b"\x1b[D") is None
        assert not prism32.agent_cancel_requested()

    def test_typed_text_arrows_still_move_cursor(self):
        """Buffer non-empty → Left/Right keep editing the interjection."""
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        old_select = prism32.select
        old_read = os.read
        old_stdin = sys.stdin

        class FakeSelect:
            @staticmethod
            def select(readable, writable, exceptional, timeout):
                return ([0], [], [])

        class FakeStdin:
            def fileno(self):
                return 0

        try:
            prism32.select = FakeSelect
            os.read = lambda fd, size: b"\x1b[D"
            sys.stdin = FakeStdin()
            prism32._INTERJECTION_ACTIVE = True
            prism32._INTERJECTION_BUF = "hello"
            prism32._INTERJECTION_CURSOR = 5
            prism32._INTERJECTION_HAS_TYPED = True
            prism32._INTERJECTION_ESCAPE = False
            prism32._INTERJECTION_ESCAPE_BUF = ""
            assert prism32._interjection_poll() is None
            assert prism32._INTERJECTION_CURSOR == 4
            assert prism32.viewed_session() == "main"
        finally:
            prism32.select = old_select
            os.read = old_read
            sys.stdin = old_stdin
            prism32._INTERJECTION_ACTIVE = False
            prism32._INTERJECTION_BUF = ""
            prism32._INTERJECTION_CURSOR = 0
            prism32._INTERJECTION_HAS_TYPED = False

    def test_no_subagents_arrows_do_not_break(self):
        assert self._poll_key(b"\x1b[C") is None
        assert prism32.viewed_session() == "main"
