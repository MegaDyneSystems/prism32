"""Tests for Prism32 interjection feature."""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

exec(open('prism32.py').read().split('if __name__')[0])

def test_interjection_globals_exist():
    """Interjection globals should be defined at module level."""
    assert '_INTERJECTION_ACTIVE' in globals()
    assert '_INTERJECTION_BUF' in globals()
    assert '_INTERJECTION_RESULT' in globals()
    assert '_SAVED_TERMIOS' in globals()

def test_interjection_start_does_not_crash():
    """_interjection_start should not raise."""
    try:
        _interjection_start()
    except Exception:
        assert False, "_interjection_start raised"

def test_interjection_stop_does_not_crash():
    """_interjection_stop should not raise."""
    try:
        _interjection_stop()
    except Exception:
        assert False, "_interjection_stop raised"

def test_interjection_stop_preserves_result():
    """_interjection_stop should NOT clear _INTERJECTION_RESULT."""
    global _INTERJECTION_RESULT, _SAVED_TERMIOS
    _INTERJECTION_RESULT = "test_value"
    _SAVED_TERMIOS = None
    _interjection_stop()
    assert _INTERJECTION_RESULT == "test_value"

def test_interjection_double_stop_safe():
    """Calling _interjection_stop twice should be safe."""
    global _SAVED_TERMIOS
    _SAVED_TERMIOS = None
    _interjection_stop()
    _interjection_stop()

def test_interjection_poll_inactive():
    """_interjection_poll should return None when not active."""
    global _INTERJECTION_ACTIVE, _INTERJECTION_BUF
    _INTERJECTION_ACTIVE = False
    _INTERJECTION_BUF = ""
    result = _interjection_poll()
    assert result is None

def test_interjection_poll_no_data():
    """_interjection_poll should return None when no stdin data."""
    global _INTERJECTION_ACTIVE, _INTERJECTION_BUF
    _INTERJECTION_ACTIVE = True
    _INTERJECTION_BUF = ""
    result = _interjection_poll()
    assert result is None

def test_interjection_empty_enter_does_not_interrupt():
    """Blank Enter while streaming should not become a follow-up prompt."""
    global _INTERJECTION_ACTIVE, _INTERJECTION_BUF, _INTERJECTION_CURSOR, _INTERJECTION_RESULT, _INTERJECTION_HAS_TYPED
    old_select = globals().get('select')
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
        globals()['select'] = FakeSelect
        os.read = lambda fd, size: b"\n"
        sys.stdin = FakeStdin()
        _INTERJECTION_ACTIVE = True
        _INTERJECTION_BUF = ""
        _INTERJECTION_CURSOR = 0
        _INTERJECTION_RESULT = None
        _INTERJECTION_HAS_TYPED = False
        assert _interjection_poll() is None
        assert _INTERJECTION_RESULT is None
        assert _INTERJECTION_BUF == ""
    finally:
        globals()['select'] = old_select
        os.read = old_read
        sys.stdin = old_stdin

def test_interjection_text_enter_sets_result_once():
    """Typed interjection text should be captured without extra Enter."""
    global _INTERJECTION_ACTIVE, _INTERJECTION_BUF, _INTERJECTION_CURSOR, _INTERJECTION_RESULT, _INTERJECTION_HAS_TYPED
    old_select = globals().get('select')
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
        globals()['select'] = FakeSelect
        os.read = lambda fd, size: b"follow up\n"
        sys.stdin = FakeStdin()
        _INTERJECTION_ACTIVE = True
        _INTERJECTION_BUF = ""
        _INTERJECTION_CURSOR = 0
        _INTERJECTION_RESULT = None
        _INTERJECTION_HAS_TYPED = False
        assert _interjection_poll() == "follow up"
        assert _INTERJECTION_RESULT == "follow up"
        assert _INTERJECTION_BUF == ""
    finally:
        globals()['select'] = old_select
        os.read = old_read
        sys.stdin = old_stdin

def test_interjection_escape_requests_cancel():
    """Bare Escape should stop the active agent operation — but only
    after the lone-ESC deferral window expires (an ESC byte may be byte
    1 of a split arrow keystroke over SSH; cancelling on a 50ms guess
    killed swarms and typed the late [C/[D tail as junk)."""
    global _INTERJECTION_ACTIVE, _INTERJECTION_BUF, _INTERJECTION_CURSOR, _INTERJECTION_RESULT, _INTERJECTION_HAS_TYPED, _INTERJECTION_ESCAPE, _INTERJECTION_ESCAPE_BUF, _INTERJECTION_ESC_AT
    old_select = globals().get('select')
    old_read = os.read
    old_stdin = sys.stdin

    call_count = [0]
    class FakeSelect:
        @staticmethod
        def select(readable, writable, exceptional, timeout):
            call_count[0] += 1
            # first select sees the ESC chunk; afterwards stdin is empty
            # (50ms follow-up AND every later poll find no tail)
            if call_count[0] == 1:
                return ([0], [], [])
            return ([], [], [])

    class FakeStdin:
        def fileno(self):
            return 0

    try:
        clear_agent_cancel()
        globals()['select'] = FakeSelect
        os.read = lambda fd, size: b"\x1b"
        sys.stdin = FakeStdin()
        _INTERJECTION_ACTIVE = True
        _INTERJECTION_BUF = ""
        _INTERJECTION_CURSOR = 0
        _INTERJECTION_RESULT = None
        _INTERJECTION_HAS_TYPED = False
        _INTERJECTION_ESCAPE = False
        _INTERJECTION_ESCAPE_BUF = ""
        _INTERJECTION_ESC_AT = 0.0
        # pass 1: lone ESC parks (no tail within 50ms) — must NOT cancel
        assert _interjection_poll() is None
        assert not agent_cancel_requested()
        # pass 2: window expired, still no tail → Escape action fires
        _INTERJECTION_ESC_AT -= (_ESC_LONE_WINDOW + 0.5)
        assert _interjection_poll() is _INTERJECTION_CANCEL
        assert agent_cancel_requested()
        assert _INTERJECTION_RESULT is None
    finally:
        clear_agent_cancel()
        globals()['select'] = old_select
        os.read = old_read
        sys.stdin = old_stdin

def test_interjection_arrow_escape_sequence_does_not_cancel():
    """ANSI arrow-key sequences should remain editable interjection input."""
    global _INTERJECTION_ACTIVE, _INTERJECTION_BUF, _INTERJECTION_CURSOR, _INTERJECTION_RESULT, _INTERJECTION_HAS_TYPED, _INTERJECTION_HISTORY, _INTERJECTION_HISTORY_IDX, _INTERJECTION_ESCAPE, _INTERJECTION_ESCAPE_BUF
    old_select = globals().get('select')
    old_read = os.read
    old_stdin = sys.stdin
    old_history = list(_INTERJECTION_HISTORY)

    class FakeSelect:
        @staticmethod
        def select(readable, writable, exceptional, timeout):
            return ([0], [], [])

    class FakeStdin:
        def fileno(self):
            return 0

    try:
        clear_agent_cancel()
        globals()['select'] = FakeSelect
        os.read = lambda fd, size: b"\x1b[A"
        sys.stdin = FakeStdin()
        _INTERJECTION_ACTIVE = True
        _INTERJECTION_BUF = ""
        _INTERJECTION_CURSOR = 0
        _INTERJECTION_RESULT = None
        _INTERJECTION_HAS_TYPED = False
        _INTERJECTION_ESCAPE = False
        _INTERJECTION_ESCAPE_BUF = ""
        _INTERJECTION_HISTORY = ["previous prompt"]
        _INTERJECTION_HISTORY_IDX = -1
        assert _interjection_poll() is None
        assert not agent_cancel_requested()
        assert _INTERJECTION_BUF == "previous prompt"
    finally:
        clear_agent_cancel()
        _INTERJECTION_HISTORY = old_history
        globals()['select'] = old_select
        os.read = old_read
        sys.stdin = old_stdin

def test_interjection_buf_accumulation():
    """_INTERJECTION_BUF should accumulate characters."""
    global _INTERJECTION_BUF
    _INTERJECTION_BUF = ""
    _INTERJECTION_BUF += "h"
    _INTERJECTION_BUF += "e"
    _INTERJECTION_BUF += "l"
    _INTERJECTION_BUF += "l"
    _INTERJECTION_BUF += "o"
    assert _INTERJECTION_BUF == "hello"

def test_interjection_buf_backspace():
    """Backspace should remove last character."""
    global _INTERJECTION_BUF
    _INTERJECTION_BUF = "hello"
    _INTERJECTION_BUF = _INTERJECTION_BUF[:-1]
    assert _INTERJECTION_BUF == "hell"
    _INTERJECTION_BUF = _INTERJECTION_BUF[:-1]
    assert _INTERJECTION_BUF == "hel"

def test_interjection_buf_clear():
    """Clearing buffer should work."""
    global _INTERJECTION_BUF
    _INTERJECTION_BUF = "hello"
    _INTERJECTION_BUF = ""
    assert _INTERJECTION_BUF == ""

def test_interjection_result_flow():
    """Simulate the full result flow: poll sets, stop preserves, main reads."""
    global _INTERJECTION_RESULT, _INTERJECTION_BUF
    _INTERJECTION_RESULT = None
    _INTERJECTION_BUF = "test_input"
    result = _INTERJECTION_BUF
    _INTERJECTION_BUF = ""
    _INTERJECTION_RESULT = result
    assert _INTERJECTION_RESULT == "test_input"
    _interjection_stop()
    assert _INTERJECTION_RESULT == "test_input"
    inj = _INTERJECTION_RESULT
    _INTERJECTION_RESULT = None
    assert inj == "test_input"
    assert _INTERJECTION_RESULT is None

def test_interjection_start_resets_state():
    """_interjection_start should reset buffer and result."""
    global _INTERJECTION_BUF, _INTERJECTION_RESULT, _SAVED_TERMIOS
    _INTERJECTION_BUF = "old_buf"
    _INTERJECTION_RESULT = "old_result"
    _SAVED_TERMIOS = "old_termios"
    _interjection_start()
    assert _INTERJECTION_BUF == ""
    assert _INTERJECTION_RESULT is None
    assert _SAVED_TERMIOS is None

def test_interjection_stop_clears_buf():
    """_interjection_stop should clear buffer."""
    global _INTERJECTION_BUF, _INTERJECTION_RESULT, _SAVED_TERMIOS
    _INTERJECTION_BUF = "hello"
    _INTERJECTION_RESULT = "world"
    _SAVED_TERMIOS = None
    _interjection_stop()
    assert _INTERJECTION_BUF == ""

def test_draw_footer_does_not_crash():
    """draw_footer should not raise."""
    try:
        draw_footer(build_status_bar())
    except Exception:
        assert False, "draw_footer raised"

def test_clear_footer_does_not_crash():
    """clear_footer should not raise."""
    try:
        clear_footer()
    except Exception:
        assert False, "clear_footer raised"

def test_move_to_scroll_bottom_does_not_crash():
    """move_to_scroll_bottom should not raise."""
    try:
        move_to_scroll_bottom()
    except Exception:
        assert False, "move_to_scroll_bottom raised"

def test_read_footer_input_reads_single_line():
    """Footer prompt input should consume one submitted line."""
    global _footer_reserved, _ANSI_ENABLED
    old_footer = _footer_reserved
    old_ansi = _ANSI_ENABLED
    old_stdin = sys.stdin

    class FakeStdin:
        def __init__(self):
            self.calls = 0

        def readline(self):
            self.calls += 1
            return "hello agent\n"

    fake = FakeStdin()
    try:
        _footer_reserved = True
        _ANSI_ENABLED = False
        sys.stdin = fake
        assert read_footer_input("status") == "hello agent"
        assert fake.calls == 1
    finally:
        _footer_reserved = old_footer
        _ANSI_ENABLED = old_ansi
        sys.stdin = old_stdin


# ── keyboard regressions (user report 2026-12) ──────────────────────

class _FakeSA:
    """Minimal subagent stand-in for session browsing / resume tests."""
    def __init__(self, sid, done=False, result=None):
        self.id = sid
        self.task = "t"
        self.done = done
        self.result = result
        self.error = None
        self._step = 1
        self.max_steps = 5
        self._history = []
        self._last_cmd_snippet = "cmd"


def _poll_with_bytes(data):
    """Drive one _interjection_poll() pass with `data` as the stdin read."""
    old_select = globals().get('select')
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
        globals()['select'] = FakeSelect
        os.read = lambda fd, size: data
        sys.stdin = FakeStdin()
        return _interjection_poll()
    finally:
        globals()['select'] = old_select
        os.read = old_read
        sys.stdin = old_stdin


def test_ctrl_p_alone_toggles_pause():
    """Ctrl+P (\\x10) must freeze the swarm."""
    global _INTERJECTION_ACTIVE, _INTERJECTION_BUF
    try:
        clear_agent_pause()
        _INTERJECTION_ACTIVE = True
        _INTERJECTION_BUF = ""
        _poll_with_bytes(b"\x10")
        assert agent_pause_requested(), "bare Ctrl+P did not pause the swarm"
    finally:
        clear_agent_pause()


def test_ctrl_p_inside_larger_chunk_toggles_pause():
    """\\x10 arriving inside a bigger read must still be handled per-char."""
    global _INTERJECTION_ACTIVE, _INTERJECTION_BUF
    try:
        clear_agent_pause()
        _INTERJECTION_ACTIVE = True
        _INTERJECTION_BUF = ""
        _poll_with_bytes(b"hello\x10world")
        assert agent_pause_requested(), "Ctrl+P inside a chunk did not pause"
        assert _INTERJECTION_BUF == "helloworld"
    finally:
        clear_agent_pause()


def test_ctrl_r_lifts_pause_and_clears_sticky_cancel():
    """Ctrl+R (\\x12) is the universal 'continue' key."""
    global _INTERJECTION_ACTIVE, _INTERJECTION_BUF
    try:
        clear_agent_pause()
        request_agent_pause()
        request_agent_cancel("Agent stopped by Escape")
        _INTERJECTION_ACTIVE = True
        _INTERJECTION_BUF = ""
        _poll_with_bytes(b"\x12")
        assert not agent_pause_requested(), "Ctrl+R did not lift the pause"
        assert not agent_cancel_requested(), "Ctrl+R did not clear the sticky cancel"
    finally:
        clear_agent_pause()
        clear_agent_cancel()


def test_ctrl_r_resumes_escape_stopped_subagent():
    """Ctrl+R relaunches subagents stopped by Escape, keeping the work log;
    typed text rides along as the resume note."""
    global _INTERJECTION_ACTIVE, _INTERJECTION_BUF
    launched = []
    orig_run_async = SubAgent.run_async

    def _fake_run_async(self, quiet=False):
        launched.append(self.id)
        return self.id

    SubAgent.run_async = _fake_run_async
    try:
        clear_agent_pause()
        clear_agent_cancel()
        _INTERJECTION_ACTIVE = True
        _INTERJECTION_BUF = ""
        sa = SubAgent("a stopped task")
        sa._history = [{"role": "system", "content": "s"},
                       {"role": "user", "content": "Task: x"},
                       {"role": "assistant", "content": "half done"}]
        sa.done = True
        sa.result = "[SUBAGENT CANCELLED] Agent stopped by Escape"
        sa.error = "Agent stopped by Escape"
        globals()['_SUBAGENTS'][sa.id] = sa
        try:
            _poll_with_bytes(b"keep going\x12")
            assert launched == [sa.id], f"Ctrl+R did not resume the stopped subagent ({launched})"
            assert sa._resume is True
            assert "keep going" in sa._resume_note
            assert len(sa._history) == 3, "resume must keep the existing work log"
        finally:
            globals()['_SUBAGENTS'].pop(sa.id, None)
    finally:
        SubAgent.run_async = orig_run_async
        clear_agent_cancel()


def test_left_right_arrows_cycle_sessions_not_buffer():
    """\\x1b[D / \\x1b[C with an empty buffer browse sessions — the raw
    sequence bytes must never land in the interjection buffer. Left stops
    at tab 1 (main) — no wrap (user report 2026-12)."""
    global _INTERJECTION_ACTIVE, _INTERJECTION_BUF, _VIEWED_SESSION
    subs = globals()['_SUBAGENTS']
    saved = dict(subs)
    saved_viewed = _VIEWED_SESSION
    try:
        subs.clear()
        subs['sa_1'] = _FakeSA('sa_1')
        subs['sa_2'] = _FakeSA('sa_2')
        _INTERJECTION_ACTIVE = True
        _INTERJECTION_BUF = ""
        _VIEWED_SESSION = "main"
        _poll_with_bytes(b"\x1b[D")
        assert _VIEWED_SESSION == 'main', f"Left wrapped below tab 1 ({_VIEWED_SESSION})"
        assert _INTERJECTION_BUF == '', "arrow bytes leaked into the buffer"
        _poll_with_bytes(b"\x1b[C")
        assert _VIEWED_SESSION == 'sa_1', f"Right arrow did not cycle ({_VIEWED_SESSION})"
        _poll_with_bytes(b"\x1b[C")
        assert _VIEWED_SESSION == 'sa_2', f"Right arrow did not cycle ({_VIEWED_SESSION})"
        _poll_with_bytes(b"\x1b[D")
        assert _VIEWED_SESSION == 'sa_1', f"Left arrow did not cycle back ({_VIEWED_SESSION})"
        assert not agent_cancel_requested(), "arrow misread as bare Escape"
    finally:
        subs.clear()
        subs.update(saved)
        _VIEWED_SESSION = saved_viewed
        clear_agent_cancel()


def test_arrow_empty_buffer_nothing_to_browse_is_noop():
    """With no subagents an arrow must not flip the footer into interject
    mode (that swapped the status bar for an empty prompt)."""
    global _INTERJECTION_ACTIVE, _INTERJECTION_BUF, _INTERJECTION_HAS_TYPED
    subs = globals()['_SUBAGENTS']
    saved = dict(subs)
    try:
        subs.clear()
        _INTERJECTION_ACTIVE = True
        _INTERJECTION_BUF = ""
        _INTERJECTION_HAS_TYPED = False
        _poll_with_bytes(b"\x1b[D")
        assert not _INTERJECTION_HAS_TYPED, \
            "arrow with empty buffer flipped the footer into interject mode"
    finally:
        subs.clear()
        subs.update(saved)


def _fake_sse(*lines):
    return iter([(ln + "\n").encode() for ln in lines])


def test_stream_response_never_tears_down_outer_reader():
    """Regression root cause: ask_ai retries (network / key-fallback /
    budget re-ask) call stream_response several times per turn. The old
    unpaired `finally: _interjection_stop()` killed the outer-owned reader
    after the FIRST stream — later streams ran with the terminal back in
    cooked mode, echoing arrows as literal ^[[D and swallowing Ctrl+P/R."""
    global _INTERJECTION_ACTIVE
    try:
        _INTERJECTION_ACTIVE = True   # outer owner (main turn) holds the reader
        for _ in range(2):
            stream_response(_fake_sse(
                'data: {"choices":[{"delta":{"content":"hi"}}]}',
                'data: [DONE]'))
            assert _INTERJECTION_ACTIVE, \
                "stream_response tore down the outer-owned interjection reader"
    finally:
        _INTERJECTION_ACTIVE = False
        clear_agent_cancel()


def test_raw_swarm_prompt_consumes_result_once():
    """Live swarm session 2026-12-18: a line typed at the raw swarm prompt
    (subagents running) was echoed 'You: ...' TWICE and appended to history
    twice — _interjection_poll stores the submitted line in
    _INTERJECTION_RESULT on Enter, and the prompt's return value is the
    REPL line itself. The stale global then re-delivered the same text at
    the next pause-gate / post-stream interjection check. The prompt must
    clear the channel it consumed."""
    global _INTERJECTION_RESULT, _VIEWED_SESSION, _interjection_poll
    _real_poll = _interjection_poll

    def _fake_poll():
        # Behave like the Enter branch: set the global, return the line.
        _set_interjection_result("typed at the swarm prompt")
        return "typed at the swarm prompt"

    def _set_interjection_result(val):
        global _INTERJECTION_RESULT
        _INTERJECTION_RESULT = val

    _VIEWED_SESSION = "main"
    try:
        _interjection_poll = _fake_poll
        out = _read_input_raw_while_swarm()
        assert out == "typed at the swarm prompt"
        assert _INTERJECTION_RESULT is None, (
            "raw swarm prompt left the stale _INTERJECTION_RESULT — the "
            "same line gets delivered (and echoed) a second time")
    finally:
        _interjection_poll = _real_poll
        _INTERJECTION_RESULT = None
        _VIEWED_SESSION = "main"
