# Stream-line protection (live report 2026-12-21, v7.9.8): with several
# agents streaming at once, one stream's PARTIAL line (flushed live for
# the typing feel) was appended-to by the next writer — character-level
# mixing like 'Interesting.p — usbreset is saying..., buty` usi lsusb'.
# Fix: a global open-line flag; every locked writer (viz.status,
# tool_call/result, cmd_result, box, metrics, Step dividers, You: echo)
# closes the dangling line first — each rendered LINE belongs to exactly
# one writer.
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import prism32


def _reset():
    prism32._STREAM_LINE_OPEN["open"] = False
    prism32._STREAM_LINE_OPEN["color"] = ""


def test_close_open_stream_line_writes_newline(capsys):
    _reset()
    prism32._STREAM_LINE_OPEN["open"] = True
    with prism32.stdout_lock:
        prism32._close_open_stream_line()
    out = capsys.readouterr().out
    assert out.endswith("\n"), "must terminate the dangling line"
    assert prism32._STREAM_LINE_OPEN["open"] is False
    # idempotent: closing again writes nothing
    with prism32.stdout_lock:
        prism32._close_open_stream_line()
    assert capsys.readouterr().out == ""


def test_viz_status_closes_open_line(capsys):
    _reset()
    prism32._STREAM_LINE_OPEN["open"] = True
    prism32.viz.status("hello", "info")
    out = capsys.readouterr().out
    assert out.startswith("\n"), "status must start on a fresh line"
    assert "hello" in out
    assert prism32._STREAM_LINE_OPEN["open"] is False


def test_cmd_result_closes_open_line(capsys):
    _reset()
    prism32._STREAM_LINE_OPEN["open"] = True
    prism32.cmd_result("echo hi", "line1\nline2", True)
    out = capsys.readouterr().out
    assert out.startswith("\n"), "must close the dangling line first"
    first = [ln for ln in out.splitlines() if ln.strip()][0]
    assert "echo hi" in first, (
        "the command echo must open the line, not ride a partial: %r" % first)
    assert "line1" in out and "line2" in out


def test_box_closes_open_line(capsys):
    _reset()
    prism32._STREAM_LINE_OPEN["open"] = True
    prism32.box("TITLE", "content", "primary")
    out = capsys.readouterr().out
    assert out.startswith("\n"), "must close the dangling line first"
    first = [ln for ln in out.splitlines() if ln.strip()][0]
    assert "▛" in first, "box border must open its own line: %r" % first
    assert "TITLE" in out and "content" in out


def test_metrics_line_closes_open_line(capsys, monkeypatch):
    _reset()
    prism32._STREAM_LINE_OPEN["open"] = True
    with prism32._turn_metrics_lock:
        prism32._PENDING_TURN_METRICS = {
            "agent": "main",
            "line": prism32._turn_metrics_line(tokens=10, elapsed=1.0,
                                                ctx_tokens=100, tok_s=10.0),
        }
    prism32._print_pending_turn_metrics(expect_agent="main")
    out = capsys.readouterr().out
    assert out.startswith("\n"), "must close the dangling line first"
    first = [ln for ln in out.splitlines() if ln.strip()][0]
    assert "ctx" in first and "tok/s" in first
    assert prism32._STREAM_LINE_OPEN["open"] is False
