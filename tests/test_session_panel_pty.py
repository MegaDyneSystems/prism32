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


LIVE_CHILD = r'''
import sys, time
sys.path.insert(0, sys.argv[1])
import prism32

class FakeSA:
    def __init__(self, sid):
        self.id = sid
        self.task = "live probe task"
        self.done = False
        self.result = None
        self.error = None
        self._step = 3
        self.max_steps = 9
        self._history = [
            {"role": "user", "content": "Task: live probe task"},
            {"role": "assistant", "content": "working the shard"},
        ]
        self._last_cmd_snippet = "grep -r todo ."

for _sid in ("sa_8", "sa_9"):
    prism32._SUBAGENTS[_sid] = FakeSA(_sid)
prism32._VIEWED_SESSION = "main"
prism32._interjection_start()
if not prism32._INTERJECTION_ACTIVE:
    sys.stdout.write("MARKER no-reader\n")
    sys.stdout.flush()
    sys.exit(1)
prism32.clear_agent_cancel()
sys.stdout.write("READY\n")
sys.stdout.flush()

def _poll_until(cond, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        prism32._interjection_poll()
        if cond():
            return True
        time.sleep(0.02)
    return False

# 1) arrows navigate the panel while the reader owns the keyboard.
if not _poll_until(lambda: prism32._VIEWED_SESSION == "sa_8"):
    sys.stdout.write("MARKER live fail=no-nav\n"); sys.stdout.flush(); sys.exit(1)

# 2) phase transition like a turn boundary: reader down + up again with
#    arrow bytes queued at teardown — the drain must discard them (no
#    echo, no navigation, no junk in the next session).
time.sleep(0.05)
prism32._interjection_stop()
prism32._interjection_start()
time.sleep(0.05)
# 3) the viewed agent streams a model turn: rich format in its color,
#    metrics line at the end of the message.
def _sse(*lines):
    def _gen():
        for i, ln in enumerate(lines):
            if i:                          # realistic inter-chunk pacing so
                time.sleep(0.08)           # the first-token window is real
            yield (ln + "\n").encode()
    return _gen()
prism32.stream_response(
    _sse('data: {"choices":[{"delta":{"content":"shard result: all tests green"}}]}',
         'data: {"choices":[],"usage":{"prompt_tokens":8400,"completion_tokens":41}}',
         'data: [DONE]'),
    agent_id="sa_8",
    messages=[{"role": "system", "content": "s" * 3000},
             {"role": "user", "content": "go"}])
prism32._print_pending_turn_metrics(expect_agent="sa_8")

# 4) the agent "does something": it finishes — the view must STICK.
prism32._SUBAGENTS["sa_8"].done = True
prism32._SUBAGENTS["sa_8"].result = "[SUBAGENT] finished the live probe"
prism32.build_status_bar()       # status-bar render fired
_view_stuck = prism32.viewed_session()

# 5) navigation is still the operator's: Left goes back to main.
prism32._interjection_stop()
sys.stdout.write("\nMARKER live viewed=" + _view_stuck
                 + " buf=" + repr(prism32._INTERJECTION_BUF) + "\n")
sys.stdout.flush()
sys.exit(0)
'''


DRAIN_CHILD = r'''
import sys, time
sys.path.insert(0, sys.argv[1])
import prism32

class FakeSA:
    def __init__(self, sid):
        self.id = sid
        self.task = "drain probe"
        self.done = False
        self.result = None
        self.error = None
        self._step = 1
        self.max_steps = 2
        self._history = [{"role": "assistant", "content": "x"}]
        self._last_cmd_snippet = ""

for _sid in ("sa_8", "sa_9"):
    prism32._SUBAGENTS[_sid] = FakeSA(_sid)
prism32._VIEWED_SESSION = "sa_8"    # mid-ring position
prism32._interjection_start()
if not prism32._INTERJECTION_ACTIVE:
    sys.stdout.write("MARKER no-reader\n")
    sys.stdout.flush()
    sys.exit(1)
prism32.clear_agent_cancel()
sys.stdout.write("READY\n")
sys.stdout.flush()
# The master now writes Left arrows; they queue in cbreak (echo OFF).
time.sleep(0.6)
# Teardown with bytes queued: the drain must discard them BEFORE the
# terminal returns to cooked mode — they may never echo, never navigate,
# never leak into the next reader session as junk.
prism32._interjection_stop()
time.sleep(0.3)                    # the cooked-mode gap between phases
prism32._interjection_start()
time.sleep(0.1)
prism32._interjection_poll()       # one pass over whatever survived
_view_after = prism32._VIEWED_SESSION
_buf_after = prism32._INTERJECTION_BUF
prism32._interjection_stop()
sys.stdout.write("MARKER drain viewed=" + _view_after
                 + " buf=" + repr(_buf_after) + "\n")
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


def _spawn(mode="arrow", child=CHILD):
    master, slave = pty.openpty()
    out_master, out_slave = pty.openpty()
    env = dict(os.environ)
    env["TERM"] = "xterm-256color"
    env.pop("NO_COLOR", None)
    env["COLUMNS"] = "80"
    env["LINES"] = "24"
    env["HOME"] = tempfile.mkdtemp(prefix="prism32-pty-")
    proc = subprocess.Popen(
        [sys.executable, "-c", child, REPO, mode],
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
    """SSH-style split arrival: ESC byte first, the [C tail 120ms later
    (past the old 50ms guess, inside the deferral window). Right arrow —
    Left from tab 1 is a no-op now (no wrap; main is reached by going
    all the way left)."""
    master, out_master, proc = _spawn()
    try:
        deadline = time.time() + 30
        buf = _read_until(out_master, b"READY", deadline)
        assert b"READY" in buf, "child never reached the raw key reader"
        os.write(master, b"\x1b")    # byte 1 of the Right arrow...
        time.sleep(0.12)             # ...tail 120ms behind (SSH jitter)
        os.write(master, b"[C")      # bytes 2-3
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


def test_teardown_drains_queued_arrows_over_pty():
    """Bug 1 core: arrow bytes queued at a reader phase transition must
    be DRAINED at teardown — never echoed as ^[[D in the cooked gap,
    never navigating the next reader session, never typed as junk."""
    master, out_master, proc = _spawn(child=DRAIN_CHILD)
    try:
        deadline = time.time() + 30
        buf = _read_until(out_master, b"READY", deadline)
        assert b"READY" in buf, "child never reached the raw key reader"
        os.write(master, b"\x1b[D")     # Left arrow queues while cbreak
        os.write(master, b"\x1b[D")     # ...and a second one
        buf += _read_until(out_master, b"MARKER", deadline)
        out = buf.decode("utf-8", "replace")
        # The queued arrows must NOT have echoed anywhere.
        assert "^[[D" not in out and "\x1b[D" not in out, \
            "queued arrow bytes echoed at the phase transition"
        # And they must not have navigated (view was sa_8; Left would have
        # moved it to main) or leaked into the buffer as junk.
        assert "MARKER drain viewed=sa_8" in out, \
            f"drained arrows navigated the next reader session ({out[-200:]})"
        assert "buf=''" in out, "drained arrow bytes typed as junk"
    finally:
        _teardown(master, out_master, proc)


def test_live_swarm_view_over_pty():
    """Live-swarm scenario (user report 2026-12): arrows navigate the
    panel during a swarm, the viewed subagent's model turn streams in
    the SAME rich format in its palette color with a metrics line at the
    end, the view STICKS when the agent finishes, and no raw ^[[D/^[[C
    sequences ever echo to the terminal."""
    master, out_master, proc = _spawn(child=LIVE_CHILD)
    try:
        deadline = time.time() + 40
        buf = _read_until(out_master, b"READY", deadline)
        assert b"READY" in buf, "child never reached the raw key reader"
        os.write(master, b"\x1b[C")     # Right: main -> sa_8
        buf += _read_until(out_master, b"MARKER", deadline)
        out = buf.decode("utf-8", "replace")
        # Bug 1: no literal arrow bytes anywhere in the captured output.
        assert "^[[D" not in out and "^[[C" not in out, \
            "raw arrow sequences leaked into the terminal output"
        assert "\x1b[D" not in out and "\x1b[C" not in out, \
            "raw arrow bytes leaked into the terminal output"
        # Bug 3: the view stayed on the SUBAGENT through its output and
        # completion events.
        assert "MARKER live viewed=sa_8" in out, \
            f"view did not stick to the subagent ({out[-300:]})"
        assert "buf=''" in out
        # Bug 2: rich format in the agent's palette color.
        color = prism32._SUBAGENT_COLOR_PALETTE[0]   # first registered subagent
        assert color in out, "subagent live text missing its palette color"
        assert "<sa_8>:" in out, "subagent live view missing the rich prefix"
        assert "shard result: all tests green" in out, "streamed text missing"
        # Bug 5: the metrics line after the turn (distinct dim line).
        assert "\u27e8" in out, "metrics line missing after the turn"
        assert "tok/s" in out, "metrics line missing token speed"
        assert "ctx 8.4k" in out, "metrics line missing context size"
    finally:
        _teardown(master, out_master, proc)
