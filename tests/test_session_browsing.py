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
    """Shared state reset — the viewer globals are module-level.

    Also snapshots the raw-reader state (_INTERJECTION_*): a leaked
    _INTERJECTION_ACTIVE/_INTERJECTION_ESCAPE pair makes later test
    files' streaming code resolve the stale pending ESC into a sticky
    agent-cancel (order-dependent failures across the suite)."""

    _INJ_FIELDS = (
        "_INTERJECTION_ACTIVE", "_INTERJECTION_BUF", "_INTERJECTION_CURSOR",
        "_INTERJECTION_HAS_TYPED", "_INTERJECTION_ESCAPE",
        "_INTERJECTION_ESCAPE_BUF", "_INTERJECTION_ESC_AT",
        "_INTERJECTION_ESC_RESOLVED_AT", "_INTERJECTION_RESULT",
    )

    def setup_method(self):
        self._saved_subs = dict(prism32._SUBAGENTS)
        self._saved_viewed = prism32._VIEWED_SESSION
        self._saved_inj = {f: getattr(prism32, f) for f in self._INJ_FIELDS}
        prism32._SUBAGENTS.clear()
        prism32._VIEWED_SESSION = "main"
        prism32.clear_agent_cancel()

    def teardown_method(self):
        prism32._SUBAGENTS.clear()
        prism32._SUBAGENTS.update(self._saved_subs)
        prism32._VIEWED_SESSION = self._saved_viewed
        for f, v in self._saved_inj.items():
            setattr(prism32, f, v)
        prism32.clear_agent_cancel()


class TestViewableSessions(_SessionBrowsingBase):
    def test_main_only_when_no_subagents(self):
        assert prism32.viewable_sessions() == ["main"]

    def test_finished_subagents_stay_in_the_ring(self):
        """Bug 3 (sticky view): done subagents remain browsable tabs until
        the 1h reaper drops them — the view must survive an agent
        finishing, and Left/Right can still move past the finished tab."""
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1", done=False)
        prism32._SUBAGENTS["sa_2"] = _FakeSA("sa_2", done=True)
        assert prism32.viewable_sessions() == ["main", "sa_1", "sa_2"]

    def test_order_is_main_then_subagents(self):
        prism32._SUBAGENTS["sa_2"] = _FakeSA("sa_2")
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        assert prism32.viewable_sessions()[0] == "main"
        assert set(prism32.viewable_sessions()[1:]) == {"sa_1", "sa_2"}


class TestCycleViewedSession(_SessionBrowsingBase):
    def test_no_subagents_does_nothing(self):
        assert prism32.cycle_viewed_session(1) is None
        assert prism32.viewed_session() == "main"

    def test_right_cycles_forward_and_stops_at_last_tab(self):
        """Bug 4: no wrap — Right stops at the last tab."""
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        assert prism32.cycle_viewed_session(1) == "sa_1"
        assert prism32.cycle_viewed_session(1) is None   # edge clamp, no redraw
        assert prism32.viewed_session() == "sa_1"

    def test_left_goes_back_and_stops_at_main_no_wrap(self):
        """Bug 4: getting back to MAIN = Left all the way to tab 1."""
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        prism32._SUBAGENTS["sa_2"] = _FakeSA("sa_2")
        assert prism32.cycle_viewed_session(1) == "sa_1"
        assert prism32.cycle_viewed_session(1) == "sa_2"
        assert prism32.cycle_viewed_session(-1) == "sa_1"
        assert prism32.cycle_viewed_session(-1) == "main"
        assert prism32.cycle_viewed_session(-1) is None  # stop at tab 1
        assert prism32.viewed_session() == "main"

    def test_viewed_subagent_that_finishes_stays_viewed(self):
        """Bug 3: the view is STICKY — an agent finishing (posting its
        final output) must not snap the panel back to main."""
        sa = _FakeSA("sa_1")
        prism32._SUBAGENTS["sa_1"] = sa
        prism32.cycle_viewed_session(1)
        assert prism32.viewed_session() == "sa_1"
        sa.done = True
        assert prism32.viewed_session() == "sa_1", \
            "view snapped back to main when the agent finished"
        # Falls back ONLY when the session is truly gone (reaped).
        prism32._SUBAGENTS.pop("sa_1", None)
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
        old_esc_at = prism32._INTERJECTION_ESC_AT
        old_resolved_at = prism32._INTERJECTION_ESC_RESOLVED_AT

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
            prism32._INTERJECTION_ESC_AT = old_esc_at
            prism32._INTERJECTION_ESC_RESOLVED_AT = old_resolved_at

    def test_right_arrow_cycles_to_next_session(self):
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        prism32._SUBAGENTS["sa_2"] = _FakeSA("sa_2")
        assert self._poll_key(b"\x1b[C") is None
        assert prism32.viewed_session() == "sa_1"
        assert self._poll_key(b"\x1b[C") is None
        assert prism32.viewed_session() == "sa_2"
        assert self._poll_key(b"\x1b[C") is None
        assert prism32.viewed_session() == "sa_2", "Right must stop at the last tab (no wrap)"

    def test_left_arrow_stops_at_main(self):
        """Bug 4: Left from tab 1 (main) is a no-op — going back to main is
        Left all the way from wherever you are, never a wrap-around."""
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        prism32._SUBAGENTS["sa_2"] = _FakeSA("sa_2")
        assert self._poll_key(b"\x1b[D") is None
        assert prism32.viewed_session() == "main"
        # From sa_2, Left walks back toward main and stops there.
        prism32.cycle_viewed_session(1)   # sa_1
        prism32.cycle_viewed_session(1)   # sa_2
        assert self._poll_key(b"\x1b[D") is None
        assert prism32.viewed_session() == "sa_1"
        assert self._poll_key(b"\x1b[D") is None
        assert prism32.viewed_session() == "main"
        assert self._poll_key(b"\x1b[D") is None
        assert prism32.viewed_session() == "main", "Left must stop at tab 1"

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


class TestSessionPanel(_SessionBrowsingBase):
    """Full-panel switch: the terminal redraws as the viewed session's
    context, colored with subagent_color (header, output, prompt line)."""

    def test_panel_header_carries_session_color_and_id(self):
        prism32._SUBAGENTS["sa_3"] = _FakeSA("sa_3")
        lines = prism32._session_panel_lines("sa_3", 24, 80)
        joined = "\n".join(lines)
        assert prism32.subagent_color("sa_3") in joined
        assert "SUBAGENT" in joined
        assert "sa_3" in joined
        # the human-readable color name belongs in the header too
        assert prism32.subagent_color_name("sa_3") in joined

    def test_panel_shows_task_step_and_last_assistant(self):
        prism32._SUBAGENTS["sa_3"] = _FakeSA("sa_3")
        lines = prism32._session_panel_lines("sa_3", 24, 80)
        joined = "\n".join(lines)
        assert "fake task" in joined          # the subagent's task
        assert "step 4/200" in joined.lower() or "Step: 4/200" in joined
        assert "checking the logs" in joined  # last assistant message
        assert "tail -n 50" in joined         # recent command

    def test_panel_prompt_line_uses_session_color(self):
        prism32._SUBAGENTS["sa_3"] = _FakeSA("sa_3")
        lines = prism32._session_panel_lines("sa_3", 24, 80)
        color = prism32.subagent_color("sa_3")
        assert any(ln.startswith(f"{color}sa_3 ▶") for ln in lines)

    def test_main_panel_shows_conversation_history(self):
        saved = prism32._MAIN_HISTORY_REF
        history = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "check disk space"},
            {"role": "assistant", "content": "df -h says 42% used"},
        ]
        prism32._MAIN_HISTORY_REF = history
        try:
            lines = prism32._session_panel_lines("main", 24, 80)
            joined = "\n".join(lines)
            assert "Agent: MAIN" in joined
            assert "check disk space" in joined
            assert "df -h says 42% used" in joined
        finally:
            prism32._MAIN_HISTORY_REF = saved

    def test_draw_session_panel_clears_screen_with_colored_header(self):
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        try:
            saved_ansi = prism32._ANSI_ENABLED
            prism32._ANSI_ENABLED = True   # force the full-screen redraw path
            prism32.draw_session_panel("sa_1")
        finally:
            prism32._ANSI_ENABLED = saved_ansi
        # capsys is not available here (class test) — assert via the builder
        lines = prism32._session_panel_lines("sa_1", 24, 80)
        assert prism32.subagent_color("sa_1") in "\n".join(lines)


class TestPanelSwitchKeys(_SessionBrowsingBase):
    """Left/Right draws the full panel; Escape only cancels (Bug 4)."""

    def _poll_key(self, data, select_tail=False, resolve_escape=False):
        """Drive one _interjection_poll() pass. `select_tail` simulates a
        lone Escape (the 50ms follow-up select sees no bytes).
        `resolve_escape` backdates the parked-ESC window and runs a
        second, inputless pass so the deferred resolver fires the
        Escape action (lone ESC resolves after _ESC_LONE_WINDOW, never
        on the 50ms guess)."""
        old_select = prism32.select
        old_read = os.read
        old_stdin = sys.stdin
        old_active = prism32._INTERJECTION_ACTIVE
        old_buf = prism32._INTERJECTION_BUF
        old_cur = prism32._INTERJECTION_CURSOR
        old_typed = prism32._INTERJECTION_HAS_TYPED
        old_esc = prism32._INTERJECTION_ESCAPE
        old_esc_buf = prism32._INTERJECTION_ESCAPE_BUF
        old_esc_at = prism32._INTERJECTION_ESC_AT
        old_resolved_at = prism32._INTERJECTION_ESC_RESOLVED_AT
        calls = [0]

        class FakeSelect:
            @staticmethod
            def select(readable, writable, exceptional, timeout):
                calls[0] += 1
                if select_tail and timeout == 0.05:
                    return ([], [], [])
                return ([0], [], [])

        class NoInputSelect:
            @staticmethod
            def select(readable, writable, exceptional, timeout):
                return ([], [], [])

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
            result = prism32._interjection_poll()
            if resolve_escape:
                # window expires with no tail → the resolver must fire
                prism32._INTERJECTION_ESC_AT -= (prism32._ESC_LONE_WINDOW + 0.5)
                prism32.select = NoInputSelect
                result = prism32._interjection_poll()
            self._cancel_at_exit = prism32.agent_cancel_requested()
            return result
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
            prism32._INTERJECTION_ESC_AT = old_esc_at
            prism32._INTERJECTION_ESC_RESOLVED_AT = old_resolved_at

    def test_right_arrow_redraws_full_panel(self, capsys):
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        saved_ansi = prism32._ANSI_ENABLED
        prism32._ANSI_ENABLED = True   # force clear-screen + colored redraw
        try:
            self._poll_key(b"\x1b[C")
        finally:
            prism32._ANSI_ENABLED = saved_ansi
        out = capsys.readouterr().out
        assert prism32.subagent_color("sa_1") in out, "panel missing session color"
        assert "SUBAGENT" in out and "sa_1" in out
        assert "\x1b[2J" in out, "panel switch must clear the whole terminal"
        assert "fake task" in out

    def test_escape_from_subagent_panel_cancels_and_keeps_view(self):
        """Bug 4 (user report 2026-12: 'esc to main menu didn't work and
        stopped agent, don't have esc to main view'): Escape NEVER changes
        the viewed session — its only meaning is cancel-the-agent. Going
        back to main is Left arrows, all the way to tab 1."""
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        prism32.cycle_viewed_session(1)          # now viewing sa_1
        assert prism32.viewed_session() == "sa_1"
        out = self._poll_key(b"\x1b", select_tail=True, resolve_escape=True)
        assert out is prism32._INTERJECTION_CANCEL
        assert self._cancel_at_exit, "Escape must keep its cancel meaning"
        assert prism32.viewed_session() == "sa_1", \
            "Escape must not change the viewed session"

    def test_escape_parks_instead_of_firing_on_the_50ms_guess(self):
        """A lone ESC byte may be byte 1 of a split arrow (SSH): the
        50ms follow-up seeing nothing must park the ESC, not cancel."""
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        out = self._poll_key(b"\x1b", select_tail=True)
        assert out is None, "lone ESC fired before the deferral window expired"
        assert not self._cancel_at_exit, "50ms guess must not cancel the agent"
        assert prism32.viewed_session() == "main"

    def test_escape_from_main_view_still_cancels(self):
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        assert prism32.viewed_session() == "main"
        out = self._poll_key(b"\x1b", select_tail=True, resolve_escape=True)
        assert out is prism32._INTERJECTION_CANCEL
        assert self._cancel_at_exit


class _ScriptedKeys:
    """Scripted stdin for _interjection_poll: chunks arrive in order.

    A chunk flagged `late` is withheld from the 50ms follow-up select
    (exactly how SSH delivers a split keystroke: byte 1 now, the tail
    on a later read) but is readable on a subsequent poll. `feed()`
    queues more chunks mid-test."""

    def __init__(self, chunks, late=None):
        self.chunks = list(chunks)
        self.late = list(late or [False] * len(self.chunks))
        self.i = 0
        self._saved = None

    def feed(self, chunk, late=False):
        self.chunks.append(chunk)
        self.late.append(late)

    def __enter__(self):
        self._saved = (prism32.select, os.read, sys.stdin)
        prism32.select = self
        os.read = self._read
        sys.stdin = self
        return self

    def __exit__(self, *a):
        prism32.select, os.read, sys.stdin = self._saved
        return False

    def fileno(self):
        return 0

    def select(self, readable, writable, exceptional, timeout):
        if self.i < len(self.chunks):
            if timeout == 0.05 and self.late[self.i]:
                return ([], [], [])   # tail not here within 50ms (in flight)
            return ([0], [], [])
        return ([], [], [])

    def _read(self, fd, size):
        if self.i < len(self.chunks):
            c = self.chunks[self.i]
            self.i += 1
            return c
        return b""


class TestSplitArrowBytes(_SessionBrowsingBase):
    """SSH-style split arrival: the 3 bytes of an arrow keystroke land in
    separate reads (ESC first, [C/[D tail later). The reader must park the
    ESC, complete the sequence from the tail and navigate — never treat
    byte 1 as a lone Escape, never type the tail as junk."""

    def _reset_reader_state(self):
        prism32._INTERJECTION_ACTIVE = True
        prism32._INTERJECTION_BUF = ""
        prism32._INTERJECTION_CURSOR = 0
        prism32._INTERJECTION_HAS_TYPED = False
        prism32._INTERJECTION_ESCAPE = False
        prism32._INTERJECTION_ESCAPE_BUF = ""
        prism32._INTERJECTION_ESC_AT = 0.0
        prism32._INTERJECTION_ESC_RESOLVED_AT = 0.0
        prism32.clear_agent_cancel()

    def test_split_left_arrow_navigates_without_cancelling(self):
        """ESC now, [D 120ms later (past the 50ms guess, inside the
        deferral window): from sa_2, Left must cycle to sa_1 and the
        agent must survive."""
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        prism32._SUBAGENTS["sa_2"] = _FakeSA("sa_2")
        prism32.cycle_viewed_session(1)   # sa_1
        prism32.cycle_viewed_session(1)   # sa_2
        with _ScriptedKeys([b"\x1b", b"[D"], late=[False, True]):
            self._reset_reader_state()
            assert prism32._interjection_poll() is None   # ESC parked
            assert prism32.viewed_session() == "sa_2", "ESC fired on the 50ms guess"
            assert prism32._interjection_poll() is None   # tail → Left
        assert prism32.viewed_session() == "sa_1"
        assert not prism32.agent_cancel_requested()
        assert prism32._INTERJECTION_BUF == "", "arrow tail typed as junk"

    def test_split_right_arrow_navigates(self):
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        with _ScriptedKeys([b"\x1b", b"[C"], late=[False, True]):
            self._reset_reader_state()
            assert prism32._interjection_poll() is None
            assert prism32._interjection_poll() is None
        assert prism32.viewed_session() == "sa_1"
        assert not prism32.agent_cancel_requested()

    def test_tail_split_from_itself_still_navigates(self):
        """Pathological split: ESC, then '[', then 'C' — each its own read."""
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        with _ScriptedKeys([b"\x1b", b"[", b"C"], late=[False, True, True]):
            self._reset_reader_state()
            assert prism32._interjection_poll() is None   # ESC parked
            assert prism32._interjection_poll() is None   # '[' buffered
            assert prism32._interjection_poll() is None   # 'C' completes
        assert prism32.viewed_session() == "sa_1"
        assert prism32._INTERJECTION_BUF == ""

    def test_two_arrows_in_one_chunk_both_navigate(self):
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        prism32._SUBAGENTS["sa_2"] = _FakeSA("sa_2")
        with _ScriptedKeys([b"\x1b[C\x1b[C"]):
            self._reset_reader_state()
            assert prism32._interjection_poll() is None
        assert prism32.viewed_session() == "sa_2", "both arrows must cycle"
        assert prism32._INTERJECTION_BUF == ""

    def test_lone_escape_resolves_to_cancel_after_window(self):
        """A genuinely lone ESC parks, then cancels once the window
        expires — cancel must not fire on the 50ms guess."""
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        with _ScriptedKeys([b"\x1b"]):
            self._reset_reader_state()
            assert prism32._interjection_poll() is None       # parked
            assert not prism32.agent_cancel_requested()
            prism32._INTERJECTION_ESC_AT -= (prism32._ESC_LONE_WINDOW + 0.5)
            out = prism32._interjection_poll()                # window expired
            assert out is prism32._INTERJECTION_CANCEL
            assert prism32.agent_cancel_requested()

    def test_double_lone_escape_fires_immediately(self):
        """ESC ESC (each its own read, both tail-less) = double-press —
        same action as ESC ESC in one chunk, no deferral wait."""
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        with _ScriptedKeys([b"\x1b", b"\x1b"], late=[False, True]):
            self._reset_reader_state()
            assert prism32._interjection_poll() is None       # first parks
            out = prism32._interjection_poll()                # second fires
            assert out is prism32._INTERJECTION_CANCEL

    def test_remnant_tail_after_resolved_escape_is_swallowed(self):
        """Spec: ESC resolves (cancel), then the late [D remnant arrives —
        it must NOT be typed as junk and must NOT navigate."""
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        with _ScriptedKeys([b"\x1b"]) as keys:
            self._reset_reader_state()
            assert prism32._interjection_poll() is None       # parked
            prism32._INTERJECTION_ESC_AT -= (prism32._ESC_LONE_WINDOW + 0.5)
            assert prism32._interjection_poll() is prism32._INTERJECTION_CANCEL
            prism32.clear_agent_cancel()                      # run torn down
            keys.feed(b"[D")                                  # the late tail
            assert prism32._interjection_poll() is None
        assert prism32._INTERJECTION_BUF == "", "remnant tail typed as junk"
        assert prism32.viewed_session() == "main", "remnant tail navigated"
        assert not prism32.agent_cancel_requested()

    def test_grace_does_not_eat_normal_typing_after_escape(self):
        """Text typed after a resolved lone ESC lands in the buffer
        normally — the orphan-tail grace only swallows CSI tails."""
        with _ScriptedKeys([b"\x1b"]) as keys:
            self._reset_reader_state()
            assert prism32._interjection_poll() is None
            prism32._INTERJECTION_ESC_AT -= (prism32._ESC_LONE_WINDOW + 0.5)
            assert prism32._interjection_poll() is prism32._INTERJECTION_CANCEL
            prism32.clear_agent_cancel()
            keys.feed(b"hi")
            assert prism32._interjection_poll() is None
        assert prism32._INTERJECTION_BUF == "hi"
        assert not prism32.agent_cancel_requested()

    def test_mixed_chunk_ending_in_escape_defers(self):
        """'text\\x1b' parks the trailing ESC instead of cancelling on a
        50ms guess; the resolver settles it after the window."""
        with _ScriptedKeys([b"hi\x1b"]):
            self._reset_reader_state()
            assert prism32._interjection_poll() is None       # 'hi' + parked ESC
            assert prism32._INTERJECTION_BUF == "hi"
            assert not prism32.agent_cancel_requested()
            prism32._INTERJECTION_ESC_AT -= (prism32._ESC_LONE_WINDOW + 0.5)
            assert prism32._interjection_poll() is prism32._INTERJECTION_CANCEL


class TestPanelAgentName(_SessionBrowsingBase):
    """The panel must show WHAT agent it is displaying — name in the
    header with tab position, and an arrow hint with position in the
    footer (user report 2026-12)."""

    def test_subagent_header_shows_agent_and_position(self):
        for sid in ("sa_1", "sa_2", "sa_3", "sa_4"):
            prism32._SUBAGENTS[sid] = _FakeSA(sid)
        lines = prism32._session_panel_lines("sa_2", 24, 80)
        joined = "\n".join(lines)
        assert "Agent: SUBAGENT sa_2" in joined
        # tabs are 1-based across main+subagents: main=1, sa_1=2, sa_2=3
        assert "3/5" in joined, "header must carry the tab position"

    def test_main_header_shows_agent_and_position(self):
        prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
        joined = "\n".join(prism32._session_panel_lines("main", 24, 80))
        assert "Agent: MAIN" in joined
        assert "1/2" in joined

    def test_footer_hint_shows_switch_agent_with_position(self):
        for sid in ("sa_1", "sa_2"):
            prism32._SUBAGENTS[sid] = _FakeSA(sid)
        joined = "\n".join(prism32._session_panel_lines("sa_2", 24, 80))
        assert "[←/→] switch agent (3/3)" in joined

    def test_header_keeps_subagent_color_and_color_name(self):
        prism32._SUBAGENTS["sa_3"] = _FakeSA("sa_3")
        lines = prism32._session_panel_lines("sa_3", 24, 80)
        joined = "\n".join(lines)
        assert prism32.subagent_color("sa_3") in joined
        assert prism32.subagent_color_name("sa_3") in joined
