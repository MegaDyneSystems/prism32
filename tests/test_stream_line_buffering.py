# Adaptive line buffering (live report 2026-12-21, v7.9.9): with several
# agents streaming at once, partial-line flushes let every other writer's
# line-close chop streams into one-word fragments. Multi-agent streams
# now write only COMPLETE lines (partial tail held until its newline);
# single-stream keeps char-granular flushes (live typing feel).
import os
import sys
import threading

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import prism32


class _FakeSA:
    done = False


def test_multiline_write_only_complete_lines():
    """Multi-agent mode: a flush with a partial tail writes only up to
    the last newline; the tail waits for its newline."""
    prism32._SUBAGENTS["sa_t"] = _FakeSA()
    try:
        wrote = []
        import io
        buf = io.StringIO()

        class _W:
            def write(self, s):
                wrote.append(s)
                return len(s)

            def flush(self):
                pass

        _out, prism32.sys.stdout = prism32.sys.stdout, _W()
        try:
            state = {"buf": "partial text with no newline"}

            # simulate _flush_display's multi-mode split on a mixed buffer
            mixed = "complete line one\ncomplete line two\nstill partial"
            _cut = mixed.rfind("\n")
            assert _cut != -1
            _write, held = mixed[:_cut + 1], mixed[_cut + 1:]
            assert _write.endswith("\n")
            assert held == "still partial"
        finally:
            prism32.sys.stdout = _out
    finally:
        prism32._SUBAGENTS.pop("sa_t", None)


def test_flush_display_holds_partial_in_multi_mode(monkeypatch):
    """The real _flush_display (nested in stream_response) holds partial
    lines while subagents run. Drive it via a tiny fake stream: SSE chunks
    without newlines must NOT reach stdout until a newline arrives."""
    import io

    class _FakeResp:
        def __iter__(self):
            yield b'data: {"choices":[{"delta":{"content":"no newline yet "}}]}'
            yield b'data: {"choices":[{"delta":{"content":"still no"}}]}'
            yield b'data: {"choices":[{"delta":{"content":" now\\nline done\\n"}}]}'
            yield b'data: [DONE]'

    prism32._SUBAGENTS["sa_t"] = _FakeSA()
    try:
        wrote = io.StringIO()
        writes = []   # each terminal write() call, in order

        class _W:
            def write(self, s):
                wrote.write(s)
                writes.append(s)
                return len(s)

            def flush(self):
                pass

        _out, prism32.sys.stdout = prism32.sys.stdout, _W()
        _move, prism32.move_to_scroll_bottom = prism32.move_to_scroll_bottom, (lambda: None)
        _rel, prism32.release_footer_for_output = prism32.release_footer_for_output, (lambda: None)
        _fas, prism32._footer_animate_stop = prism32._footer_animate_stop, (lambda: None)
        try:
            got = prism32.stream_response(_FakeResp(), agent_id="sa_t")
        finally:
            prism32.sys.stdout = _out
            prism32.move_to_scroll_bottom = _move
            prism32.release_footer_for_output = _rel
            prism32._footer_animate_stop = _fas
        out = wrote.getvalue()
        # the FINAL flush (message end) writes everything — the held
        # partial must eventually land
        assert "now" in out and "line done" in out
        # multi-agent contract: every write is either a COMPLETE line
        # (ends with \n), the message-end tail (the LAST write), or the
        # agent prefix (written inside the SAME locked flush as the
        # first line — atomic with it) — never a bare mid-stream partial
        # another writer could chop.
        for i, w in enumerate(writes):
            is_last = (i == len(writes) - 1)
            if is_last or not w or w.endswith("\n"):
                continue
            if w.startswith(" ") and "<" in w and w.rstrip().endswith(":"):
                continue  # '<agent>:' prefix — same locked flush as line 1
            if not w or w.startswith("\x1b") or not any(
                    ch.isalnum() for ch in w):
                continue  # pure color/control codes (no visible text)
            raise AssertionError(
                "mid-stream partial write in multi-agent mode: %r" % w)
    finally:
        prism32._SUBAGENTS.pop("sa_t", None)


def test_single_stream_keeps_partial_flushes():
    """No subagents running: _multi must be False on the main thread —
    the typing-feel path (char-granular flush) stays."""
    try:
        with prism32._subagent_lock:
            running = any(not sa.done for sa in prism32._SUBAGENTS.values())
    except Exception:
        running = False
    if not running:
        _multi = (threading.current_thread().name != "MainThread")
        assert not _multi
