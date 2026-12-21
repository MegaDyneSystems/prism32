"""Checklist picker over a real pty — split-byte keys, one redraw per
key event, chunked arrival (live report 2026-12-21: "the [X] box select
screen is super buggy for /swarm and it repeats over and over").

The child runs checklist_pick with a real pty on stdin AND stdout so the
raw-tty reader and the in-place ANSI redraw path are fully live. The
tests type keystrokes on the master — clean arrows, arrows SPLIT across
writes (the SSH delivery shape: ESC now, the [B tail 120ms later),
whole chunks, modifier sequences — and assert:

  - a split arrow NAVIGATES (never cancels the picker on a 50ms guess);
  - exactly ONE redraw per key EVENT (a 3-byte arrow is one event; the
    old byte-at-a-time reader re-rendered per byte and typed sequence
    parameters as junk keys);
  - unknown sequences/bursts consume whole and draw nothing;
  - a genuinely lone ESC still cancels, after the deferral window;
  - tall blocks window to the terminal instead of scroll-spamming;
  - the shared _RawKeyReader (used by the picker) completes sequences,
    parks lone ESCs and swallows orphan tails — pipe-driven unit tests.
"""
import os
import pty
import re
import select
import subprocess
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import prism32  # noqa: E402

CHILD = r'''
import sys
sys.path.insert(0, sys.argv[1])
import prism32

n = int(sys.argv[2])
multi = sys.argv[3] == "multi"
rows = [{"label": "prov%d" % i, "mid": "model%d" % i,
         "right": "127.0.0.1:%d" % (8000 + i)} for i in range(1, n + 1)]
sys.stdout.write("READY\n")
sys.stdout.flush()
ok, sel = prism32.checklist_pick("Select subagent models:", rows, multi=multi)
sys.stdout.write("\nRESULT ok=%s sel=%s\n" % (ok, sel))
sys.stdout.flush()
'''


def _read_until(fd, marker, deadline):
    buf = b""
    while marker not in buf and time.time() < deadline:
        r, _, _ = select.select([fd], [], [], 0.5)
        if r:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
    return buf


def _spawn(nrows=8, lines=24, multi=True):
    master, slave = pty.openpty()
    out_master, out_slave = pty.openpty()
    env = dict(os.environ)
    env["TERM"] = "xterm-256color"
    env.pop("NO_COLOR", None)
    env["COLUMNS"] = "80"
    env["LINES"] = str(lines)
    env["HOME"] = tempfile.mkdtemp(prefix="prism32-picker-pty-")
    proc = subprocess.Popen(
        [sys.executable, "-c", CHILD, REPO, str(nrows),
         "multi" if multi else "radio"],
        stdin=slave, stdout=out_slave, stderr=subprocess.PIPE, env=env, cwd=REPO)
    os.close(slave)
    os.close(out_slave)
    return master, out_master, proc


def _teardown(master, out_master, proc):
    for fd in (master, out_master):
        try:
            os.close(fd)
        except OSError:
            pass
    proc.kill()
    try:
        proc.wait(timeout=10)
    except Exception:
        pass


def _run_picker(keys, nrows=8, lines=24, multi=True, settle=0.4):
    """Spawn the picker, feed `keys` (list of (bytes, pause-after)),
    return (decoded_output, result_line_or_None)."""
    master, out_master, proc = _spawn(nrows, lines, multi)
    try:
        deadline = time.time() + 30
        buf = _read_until(out_master, b"READY", deadline)
        assert b"READY" in buf, "child never started"
        time.sleep(settle)                      # let the first draw land
        for data, pause in keys:
            os.write(master, data)
            if pause:
                time.sleep(pause)
        buf += _read_until(out_master, b"RESULT", deadline)
        time.sleep(0.2)
        r, _, _ = select.select([out_master], [], [], 0.4)
        while r:
            try:
                chunk = os.read(out_master, 4096)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            r, _, _ = select.select([out_master], [], [], 0.3)
        out = buf.decode("utf-8", "replace")
        result = [ln for ln in out.splitlines() if "RESULT" in ln]
        return out, (result[-1] if result else "")
    finally:
        _teardown(master, out_master, proc)


def _titles(out):
    return out.count("Select subagent models:")


def _result_ok(result):
    return "ok=True" in result


def test_split_arrow_navigates_not_cancels():
    """THE live bug: an arrow split across reads (SSH jitter — byte 1
    now, the tail 150ms later, past any 50ms guess) must complete from
    the late tail and move the cursor, never resolve as Escape."""
    # radio mode: 2 downs + space moves the single [X] to row 2
    out, result = _run_picker([
        (b"\x1b", 0.15), (b"[B", 0.2),          # split arrow 1 (down)
        (b"\x1b", 0.15), (b"[B", 0.2),          # split arrow 2 (down)
        (b" ", 0.2), (b"\r", 0.0),
    ], multi=False)
    assert _result_ok(result), f"split arrow cancelled the picker ({result})"
    assert "sel=[2]" in result, f"split arrows did not navigate ({result})"


def test_clean_arrows_one_redraw_per_event():
    """5 clean down arrows = initial draw + 5 redraws, exactly. The old
    reader re-rendered per key-BYTE (one arrow = 3 bytes = 3 renders)."""
    keys = [(b"\x1b[B", 0.25) for _ in range(5)] + [(b"\r", 0.0)]
    out, result = _run_picker(keys)
    assert _result_ok(result)
    assert _titles(out) == 6, \
        f"expected 6 renders (1 initial + 5 events), got {_titles(out)}"


def test_chunked_keys_process_all():
    """A whole keystroke burst in ONE write: every key is an event, none
    re-processed, none dropped (2 downs + space unchecks row 2)."""
    out, result = _run_picker([(b"\x1b[B\x1b[B \r", 0.0)])
    assert _result_ok(result)
    assert "sel=[0, 1, 3, 4, 5, 6, 7]" in result, \
        f"chunked keys mis-processed ({result})"
    assert _titles(out) == 4      # initial + down + down + space


def test_modifier_sequence_is_one_event():
    """Ctrl+Down (\x1b[1;5B — 6 bytes) is ONE down event: one redraw, one
    row of movement. The old reader typed the sequence parameters as
    junk keys ('1', ';', '5') — 4 renders and a phantom digit-jump."""
    out, result = _run_picker([(b"\x1b[1;5B", 0.25), (b"\r", 0.0)])
    assert _result_ok(result)
    assert _titles(out) == 2, \
        f"ctrl+arrow caused {_titles(out) - 1} redraws (must be exactly 1)"
    # cursor moved exactly one row (radio pick lands on row 1)
    out2, result2 = _run_picker([(b"\x1b[1;5B", 0.25), (b" ", 0.2), (b"\r", 0.0)],
                                multi=False)
    assert "sel=[1]" in result2, f"ctrl+arrow moved more than one row ({result2})"


def test_unknown_burst_no_redraw_storm():
    """Unbound printable keys ('zzz') draw NOTHING — the old loop
    re-rendered the full screen for every unknown key byte."""
    out, result = _run_picker([(b"zzz", 0.25), (b"\r", 0.0)])
    assert _result_ok(result)
    assert _titles(out) == 1, \
        f"unknown keys re-rendered the screen {_titles(out) - 1} times"


def test_lone_esc_cancels_after_window():
    """A genuinely lone ESC (no tail ever) resolves after the deferral
    window and cancels — the picker must not hang on it either."""
    master, out_master, proc = _spawn()
    try:
        deadline = time.time() + 30
        buf = _read_until(out_master, b"READY", deadline)
        assert b"READY" in buf
        time.sleep(0.4)
        t0 = time.time()
        os.write(master, b"\x1b")
        buf += _read_until(out_master, b"RESULT", deadline)
        dt = time.time() - t0
        out = buf.decode("utf-8", "replace")
        assert "RESULT" in out, "picker never resolved the lone ESC"
        assert "ok=False" in out, "lone ESC must cancel"
        assert dt < 2.0, f"lone ESC took {dt:.2f}s to resolve (window is 0.30s)"
    finally:
        _teardown(master, out_master, proc)


def test_tall_block_windows_no_scroll_spam():
    """30 rows on a 12-line terminal: the block windows down (never
    taller than the screen), redraws stay IN PLACE (cursor-up escapes,
    not appended duplicates)."""
    keys = [(b"\x1b[B", 0.15) for _ in range(4)] + [(b"\r", 0.0)]
    out, result = _run_picker(keys, nrows=30, lines=12)
    assert _result_ok(result)
    assert _titles(out) == 5, \
        f"expected 5 renders (1 initial + 4 events), got {_titles(out)}"
    assert re.search(r"\x1b\[\d+A", out), \
        "no in-place redraws — tall block is appending/scrolling instead"
    assert "of 30" in out, "long list must render the window hint"


def test_resize_falls_back_to_fresh_draw():
    """tmux/SSH resize mid-picker: the next draw appends fresh (never
    mis-redraws over the wrong rows) and the picker stays functional."""
    master, out_master, proc = _spawn()
    try:
        import fcntl
        import struct
        import termios
        deadline = time.time() + 30
        buf = _read_until(out_master, b"READY", deadline)
        assert b"READY" in buf
        time.sleep(0.3)
        os.write(master, b"\x1b[B")           # one down, normal redraw
        time.sleep(0.3)
        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 14, 80, 0, 0))
        time.sleep(0.2)
        os.write(master, b"\x1b[B\x1b[B")     # keys after the resize
        time.sleep(0.3)
        os.write(master, b"\r")
        buf += _read_until(out_master, b"RESULT", deadline)
        out = buf.decode("utf-8", "replace")
        assert "RESULT" in out and "ok=True" in out, "picker broke after resize"
        assert _titles(out) == 4, \
            f"expected 4 renders (1 + down + 2 post-resize), got {_titles(out)}"
    finally:
        _teardown(master, out_master, proc)


def test_orphan_tail_does_not_leak_after_cancel():
    """After a lone ESC cancelled (resolved via the window), a LATE tail
    arriving behind it must be swallowed — never re-open the picker and
    never leak as junk keys into the next prompt."""
    master, out_master, proc = _spawn()
    try:
        deadline = time.time() + 30
        buf = _read_until(out_master, b"READY", deadline)
        assert b"READY" in buf
        time.sleep(0.4)
        os.write(master, b"\x1b")             # lone ESC → cancels
        time.sleep(0.5)                        # past the resolve + grace
        os.write(master, b"[B")               # the orphan tail arrives late
        buf += _read_until(out_master, b"RESULT", deadline)
        time.sleep(0.3)
        out = buf.decode("utf-8", "replace")
        assert "ok=False" in out, "lone ESC must cancel"
        # the late tail bytes must never echo into the cooked prompt
        assert "[B" not in out.split("RESULT")[-1], \
            "orphan arrow tail leaked into the post-picker output"
    finally:
        _teardown(master, out_master, proc)


# ── _RawKeyReader unit tests (pipe-driven — no pty needed) ───────────

class _PipeKeys:
    """os.pipe stand-in for a raw tty fd: the reader's os.read/select
    calls work unchanged on a pipe."""

    def __init__(self):
        self.r, self.w = os.pipe()

    def feed(self, data, delay=0.0):
        if delay:
            time.sleep(delay)
        os.write(self.w, data)

    def events(self, reader, n, timeout=3.0):
        got = []
        deadline = time.time() + timeout
        while len(got) < n and time.time() < deadline:
            try:
                k = reader.next_key()
            except EOFError:
                break
            if k is not None:
                got.append(k)
        return got


def test_raw_reader_split_arrow_completes():
    pk = _PipeKeys()
    reader = prism32._RawKeyReader(pk.r)
    try:
        import threading
        threading.Thread(target=lambda: pk.feed(b"\x1b", 0.0), daemon=True).start()
        # tail 150ms later — inside the 300ms deferral window
        threading.Thread(target=lambda: (time.sleep(0.15), pk.feed(b"[B")),
                         daemon=True).start()
        assert pk.events(reader, 1) == ["down"]
    finally:
        os.close(pk.r)
        os.close(pk.w)


def test_raw_reader_lone_esc_resolves_once():
    pk = _PipeKeys()
    reader = prism32._RawKeyReader(pk.r)
    try:
        import threading
        threading.Thread(target=lambda: pk.feed(b"\x1b"), daemon=True).start()
        t0 = time.time()
        assert pk.events(reader, 1) == ["esc"]
        assert time.time() - t0 < 1.0      # window is 0.30s
    finally:
        os.close(pk.r)
        os.close(pk.w)


def test_raw_reader_modifier_seq_single_event():
    pk = _PipeKeys()
    reader = prism32._RawKeyReader(pk.r)
    try:
        pk.feed(b"\x1b[1;5B")              # ctrl+down: 6 bytes, 1 event
        pk.feed(b"\x1b[3~")                 # Del: unknown, no event
        pk.feed(b"a")                       # printable
        evs = pk.events(reader, 2)
        assert evs == ["down", "a"], evs
    finally:
        os.close(pk.r)
        os.close(pk.w)


def test_raw_reader_chunk_of_keys():
    pk = _PipeKeys()
    reader = prism32._RawKeyReader(pk.r)
    try:
        pk.feed(b"\x1b[B\x1b[B \r")
        evs = pk.events(reader, 4)
        assert evs == ["down", "down", "space", "enter"], evs
    finally:
        os.close(pk.r)
        os.close(pk.w)


def test_raw_reader_orphan_tail_swallowed():
    """A resolved lone ESC chased by its late tail: the tail is eaten
    (the keystroke was settled as Escape), the next REAL key passes."""
    pk = _PipeKeys()
    reader = prism32._RawKeyReader(pk.r)
    try:
        import threading
        threading.Thread(target=lambda: pk.feed(b"\x1b"), daemon=True).start()
        assert pk.events(reader, 1) == ["esc"]
        pk.feed(b"[B")                      # the orphan tail
        pk.feed(b"n")                       # a real key behind it
        evs = pk.events(reader, 1)
        assert evs == ["n"], evs
    finally:
        os.close(pk.r)
        os.close(pk.w)
