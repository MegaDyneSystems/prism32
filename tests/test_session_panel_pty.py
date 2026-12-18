"""Full-panel session switch over a real pty (user report 2026-12).

Left/Right must CLEAR and redraw the whole terminal as the viewed
session's output/context — a tmux-style window flip, not a status-bar
tag. The child process runs with a real pty on stdin AND stdout so the
ANSI path (clear screen + subagent_color palette codes) is fully live;
the test types a Right arrow on the master and asserts the captured
panel output contains the session-colored header naming the agent.

The split-arrival test writes the keystroke's bytes separately
(ESC now, the [D tail 120ms later) — how SSH actually delivers an
arrow over a jittery link. The reader must park the ESC, complete the
sequence from the late tail and switch the panel; it must never treat
byte 1 as a lone Escape (that cancelled swarms and typed the tail into
the interjection buffer as junk — user report 2026-12).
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
prism32.clear_agent_cancel()
sys.stdout.write("READY\n")
sys.stdout.flush()
mode = sys.argv[2] if len(sys.argv) > 2 else "arrow"
deadline = time.time() + 15
while time.time() < deadline:
    prism32._interjection_poll()
    if mode == "arrow" and prism32._VIEWED_SESSION == "sa_9":
        break
    if mode == "escape" and prism32.agent_cancel_requested():
        break
    time.sleep(0.02)
prism32._interjection_stop()
sys.stdout.write("MARKER " + mode + " viewed=" + prism32._VIEWED_SESSION
                 + " cancel=" + str(prism32.agent_cancel_requested()) + "\n")
sys.stdout.flush()
sys.exit(0)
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


def _spawn(mode="arrow"):
    master, slave = pty.openpty()
    out_master, out_slave = pty.openpty()
    env = dict(os.environ)
    env["TERM"] = "xterm-256color"
    env.pop("NO_COLOR", None)
    env["COLUMNS"] = "80"
    env["LINES"] = "24"
    env["HOME"] = tempfile.mkdtemp(prefix="prism32-pty-")
    proc = subprocess.Popen(
        [sys.executable, "-c", CHILD, REPO, mode],
        stdin=slave, stdout=out_slave,
        stderr=subprocess.PIPE, env=env, cwd=REPO,
    )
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


def test_full_panel_switch_over_pty():
    master, out_master, proc = _spawn()
    try:
        deadline = time.time() + 30
        buf = _read_until(out_master, b"READY", deadline)
        assert b"READY" in buf, "child never reached the raw key reader"
        os.write(master, b"\x1b[C")   # Right arrow → cycle to sa_9
        buf += _read_until(out_master, b"MARKER", deadline)
        out = buf.decode("utf-8", "replace")
        assert "MARKER arrow viewed=sa_9" in out, f"panel never switched ({out[-200:]})"
        # the whole terminal was cleared for the switch...
        assert "\x1b[2J" in out, "panel switch must clear the whole terminal"
        # ...and the header carries the session's assigned color
        color = prism32._SUBAGENT_COLOR_PALETTE[0]  # first active subagent
        assert color in out, "panel header missing the session color"
        assert "SUBAGENT" in out and "sa_9" in out
        # the panel names WHAT agent it is displaying, with tab position
        assert "Agent: SUBAGENT sa_9" in out
        assert "2/2" in out, "header must show the tab position"
        assert "switch agent (2/2)" in out
        # session content + colored prompt line
        assert "pty probe task" in out
        assert "sa_9 \u25b6" in out
    finally:
        _teardown(master, out_master, proc)


def test_split_arrow_switches_panel_over_pty():
    """SSH-style split arrival: ESC byte first, the [D tail 120ms later
    (past the old 50ms guess, inside the deferral window)."""
    master, out_master, proc = _spawn()
    try:
        deadline = time.time() + 30
        buf = _read_until(out_master, b"READY", deadline)
        assert b"READY" in buf, "child never reached the raw key reader"
        os.write(master, b"\x1b")    # byte 1 of the Left arrow...
        time.sleep(0.12)             # ...tail 120ms behind (SSH jitter)
        os.write(master, b"[D")      # bytes 2-3
        buf += _read_until(out_master, b"MARKER", deadline)
        out = buf.decode("utf-8", "replace")
        assert "MARKER arrow viewed=sa_9" in out, \
            f"split arrow never switched the panel ({out[-200:]})"
        assert "cancel=False" in out, "split arrow's ESC byte cancelled the swarm"
        assert "Agent: SUBAGENT sa_9" in out, "switched panel must name the agent"
    finally:
        _teardown(master, out_master, proc)


def test_lone_escape_still_cancels_over_pty():
    """A genuinely lone ESC resolves after the deferral window and still
    cancels from the main view."""
    master, out_master, proc = _spawn(mode="escape")
    try:
        deadline = time.time() + 30
        buf = _read_until(out_master, b"READY", deadline)
        assert b"READY" in buf, "child never reached the raw key reader"
        os.write(master, b"\x1b")   # lone Escape, no tail ever follows
        buf += _read_until(out_master, b"MARKER", deadline)
        out = buf.decode("utf-8", "replace")
        assert "MARKER escape" in out, f"escape never resolved ({out[-200:]})"
        assert "cancel=True" in out, "lone ESC must still cancel from the main view"
    finally:
        _teardown(master, out_master, proc)
