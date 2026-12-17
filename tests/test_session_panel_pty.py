"""Full-panel session switch over a real pty (user report 2026-12).

Left/Right must CLEAR and redraw the whole terminal as the viewed
session's output/context — a tmux-style window flip, not a status-bar
tag. The child process runs with a real pty on stdin AND stdout so the
ANSI path (clear screen + subagent_color palette codes) is fully live;
the test types a Right arrow on the master and asserts the captured
panel output contains the session-colored header.
"""
import os
import pty
import select
import subprocess
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import prism32  # noqa: E402  (palette codes asserted below)

CHILD = r'''
import sys, time
sys.path.insert(0, sys.argv[1])
import prism32

class FakeSA:
    def __init__(self, sid):
        self.id = sid
        self.task = "pty probe task"
        self.done = False
        self.result = None
        self.error = None
        self._step = 3
        self.max_steps = 9
        self._history = [
            {"role": "user", "content": "Task: pty probe task"},
            {"role": "assistant", "content": "checking the logs now"},
            {"role": "user", "content": "Executed: tail probe\nResult: all clear"},
        ]
        self._last_cmd_snippet = "tail probe"

prism32._SUBAGENTS["sa_9"] = FakeSA("sa_9")
prism32._VIEWED_SESSION = "main"
prism32._interjection_start()
if not prism32._INTERJECTION_ACTIVE:
    sys.stdout.write("MARKER no-reader\n")
    sys.stdout.flush()
    sys.exit(1)
sys.stdout.write("READY\n")
sys.stdout.flush()
deadline = time.time() + 15
while time.time() < deadline:
    prism32._interjection_poll()
    if prism32._VIEWED_SESSION == "sa_9":
        break
    time.sleep(0.02)
prism32._interjection_stop()
sys.stdout.write("MARKER " + prism32._VIEWED_SESSION + "\n")
sys.stdout.flush()
sys.exit(0 if prism32._VIEWED_SESSION == "sa_9" else 1)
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


def test_full_panel_switch_over_pty():
    master, slave = pty.openpty()
    out_master, out_slave = pty.openpty()
    env = dict(os.environ)
    env["TERM"] = "xterm-256color"
    env.pop("NO_COLOR", None)
    env["COLUMNS"] = "80"
    env["LINES"] = "24"
    env["HOME"] = tempfile.mkdtemp(prefix="prism32-pty-")
    proc = subprocess.Popen(
        [sys.executable, "-c", CHILD, REPO],
        stdin=slave, stdout=out_slave,
        stderr=subprocess.PIPE, env=env, cwd=REPO,
    )
    os.close(slave)
    os.close(out_slave)
    try:
        deadline = time.time() + 30
        buf = _read_until(out_master, b"READY", deadline)
        assert b"READY" in buf, "child never reached the raw key reader"
        os.write(master, b"\x1b[C")   # Right arrow → cycle to sa_9
        buf += _read_until(out_master, b"MARKER", deadline)
        out = buf.decode("utf-8", "replace")
        assert "MARKER sa_9" in out, f"panel never switched ({out[-200:]})"
        # the whole terminal was cleared for the switch...
        assert "\x1b[2J" in out, "panel switch must clear the whole terminal"
        # ...and the header carries the session's assigned color
        color = prism32._SUBAGENT_COLOR_PALETTE[0]  # first active subagent
        assert color in out, "panel header missing the session color"
        assert "SUBAGENT" in out and "sa_9" in out
        # session content + colored prompt line
        assert "pty probe task" in out
        assert "sa_9 \u25b6" in out
    finally:
        try:
            os.close(master)
        except OSError:
            pass
        try:
            os.close(out_master)
        except OSError:
            pass
        proc.kill()
        try:
            proc.wait(timeout=10)
        except Exception:
            pass
