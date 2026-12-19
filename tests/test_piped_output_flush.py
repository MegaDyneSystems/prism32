"""Piped-stdout buffering fix (live-monitor session 2026-12-18): with
stdout a PIPE (tee / nohup / systemd logs) Python block-buffers, so
tool-call boxes and status lines sat invisible in the 8KB buffer while a
long command ran — the log looked frozen though the agent was working.
main() now reconfigures line buffering; this test drives the REAL REPL
through a pipe and requires /help output to arrive while it is still
running (no exit, no 8KB accumulation)."""
import os
import select
import subprocess
import sys
import time

PRISM32_PATH = os.path.join(os.path.dirname(__file__), '..', 'prism32.py')


def _drain_until(proc, marker, deadline):
    """Read proc.stdout until `marker` bytes appear or deadline passes.
    Returns (got_bytes, saw_marker)."""
    got = b""
    while time.time() < deadline:
        if proc.poll() is not None:
            # flush remainder on pipe close
            more = proc.stdout.read() or b""
            return got + more, marker in (got + more)
        r, _, _ = select.select([proc.stdout], [], [], 0.5)
        if r:
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                continue
            got += chunk
            if marker in got:
                return got, True
    return got, marker in got


def test_piped_stdout_flushes_while_repl_runs(tmp_path):
    env = dict(os.environ)
    env["HOME"] = str(tmp_path)          # isolated ~/.prism32
    env.pop("XDG_DATA_HOME", None)
    # Seed a minimal provider so boot skips the first-time LAN auto-scan
    # (an empty HOME triggers a ~60s scan before the ready line).
    home = tmp_path / ".prism32"
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.json").write_text(
        '{"provider":"llamacpp","api_base":"http://127.0.0.1:9",'
        '"model":"test-model","stream":true}')
    proc = subprocess.Popen(
        [sys.executable, PRISM32_PATH],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, env=env)
    try:
        # 1. wait for the ready banner (line-buffered pipes emit it live)
        _got, ready = _drain_until(proc, b"Type /help for commands",
                                   time.time() + 25)
        assert ready, "startup banner never reached the pipe:\n" + \
            _got[-400:].decode("utf-8", "replace")

        # 2. /help — its listing contains '/resume', the banner does not
        proc.stdin.write(b"/help\n")
        proc.stdin.flush()
        _got2, saw = _drain_until(proc, b"/resume", time.time() + 12)
        assert proc.poll() is None, "REPL exited before delivering /help"
        assert saw, ("/help output never reached the pipe while the "
                     "REPL was still running (block-buffered stdout):\n"
                     + _got2[-400:].decode("utf-8", "replace"))
    finally:
        try:
            proc.stdin.write(b"/quit\n")
            proc.stdin.flush()
        except Exception:
            pass
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
