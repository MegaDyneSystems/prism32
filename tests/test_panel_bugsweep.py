"""Regression tests for the live-swarm panel/view/render bugsweep
(user report 2026-12, v7.9.6 working tree — no version bump).

Covers:
  Bug 1  raw input paths: every path uses the shared CSI-aware reader,
         echo stays off, reader teardown drains pending keystrokes and
         the orphan-tail grace spans reader restarts (no ^[[D leaks).
  Bug 2  subagent live view: the SAME rich renderer as the main agent
         with subagent_color() substituted; main format unchanged.
  Bug 3  viewed_session is STICKY — output/step/completion events never
         reset the panel to MAIN.
  Bug 4  no Escape-to-main-view binding anywhere (Escape = cancel only),
         footer hint has no Esc mention.
  Bug 5  per-turn metrics line ⟨ ctx · tok/s · s ⟩ in a dim color,
         recorded for main AND subagents, persisted in the session JSON,
         shown in the summarized panel.
"""
import io
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import prism32


class _FakeSA:
    def __init__(self, sid="sa_1", done=False):
        self.id = sid
        self.task = "fake task"
        self.done = done
        self.result = None
        self.error = None
        self._step = 4
        self.max_steps = 200
        self._history = [{"role": "assistant", "content": "checking the logs"}]
        self._last_cmd_snippet = "tail -n 50 /var/log/syslog"


@pytest.fixture
def swarm_env():
    """Registered subagents + clean view/reader/metrics state."""
    saved_subs = dict(prism32._SUBAGENTS)
    saved_viewed = prism32._VIEWED_SESSION
    saved_metrics = list(prism32._TURN_METRICS_LOG)
    saved_pending = prism32._PENDING_TURN_METRICS
    prism32._SUBAGENTS.clear()
    prism32._SUBAGENTS["sa_1"] = _FakeSA("sa_1")
    prism32._SUBAGENTS["sa_2"] = _FakeSA("sa_2")
    prism32._VIEWED_SESSION = "main"
    prism32._TURN_METRICS_LOG.clear()
    prism32._PENDING_TURN_METRICS = None
    prism32.clear_agent_cancel()
    yield prism32
    prism32._SUBAGENTS.clear()
    prism32._SUBAGENTS.update(saved_subs)
    prism32._VIEWED_SESSION = saved_viewed
    prism32._TURN_METRICS_LOG[:] = saved_metrics
    prism32._PENDING_TURN_METRICS = saved_pending
    prism32.clear_agent_cancel()


def _fake_sse(*lines):
    return iter([(ln + "\n").encode() for ln in lines])


# ══════════════════════════════════════════════════════════════════
# Bug 1 — raw input paths: echo off, shared CSI parser, teardown drain
# ══════════════════════════════════════════════════════════════════

class TestRawInputPaths:
    def _patch_stdin(self, monkeypatch, chunks):
        """Fake select/os.read/sys.stdin so the reader sees `chunks` in
        order (like _ScriptedKeys in test_session_browsing)."""
        state = {"i": 0}

        class FakeSelect:
            @staticmethod
            def select(r, w, x, timeout):
                if state["i"] < len(chunks) and timeout == 0:
                    return ([0], [], [])
                return ([], [], [])

        class FakeStdin:
            def fileno(self):
                return 0

        monkeypatch.setattr(prism32, "select", FakeSelect)
        monkeypatch.setattr(os, "read", lambda fd, size: (
            chunks[state["i"]] if state["i"] < len(chunks) and (state.__setitem__("i", state["i"]) or True)
            else b""))
        monkeypatch.setattr(sys, "stdin", FakeStdin())
        return state

    def test_drain_raw_stdin_discards_queued_arrow_bytes(self, monkeypatch):
        """The teardown drain must consume every queued chunk (arrows
        pressed at the transition instant) and stop when the queue is
        empty — those bytes may never reach the cooked-mode gap."""
        reads = []

        class FakeSelect:
            @staticmethod
            def select(r, w, x, timeout):
                return ([0], [], []) if len(reads) < 2 else ([], [], [])

        class FakeStdin:
            def fileno(self):
                return 0

        def fake_read(fd, size):
            reads.append(1)
            return b"\x1b[D" if len(reads) == 1 else b"\x1b[C"

        monkeypatch.setattr(prism32, "select", FakeSelect)
        monkeypatch.setattr(os, "read", fake_read)
        monkeypatch.setattr(sys, "stdin", FakeStdin())
        prism32._drain_raw_stdin()
        assert len(reads) == 2, "drain stopped before the queue emptied"

    def test_drain_stops_when_queue_empty(self, monkeypatch):
        class FakeSelect:
            @staticmethod
            def select(r, w, x, timeout):
                return ([], [], [])

        class FakeStdin:
            def fileno(self):
                return 0

        called = []
        monkeypatch.setattr(prism32, "select", FakeSelect)
        monkeypatch.setattr(os, "read", lambda fd, size: called.append(1) or b"")
        monkeypatch.setattr(sys, "stdin", FakeStdin())
        prism32._drain_raw_stdin()
        assert called == [], "drain read past an empty queue"

    def test_interjection_stop_drains_when_it_owned_the_terminal(self, monkeypatch):
        """A REAL reader teardown (saved termios present) must run the
        drain before restoring cooked mode."""
        drained = []
        monkeypatch.setattr(prism32, "_drain_raw_stdin", lambda *a, **k: drained.append(1))
        monkeypatch.setattr(prism32, "_SAVED_TERMIOS", object())
        prism32._INTERJECTION_ACTIVE = True
        prism32._INTERJECTION_DEPTH = 1
        try:
            prism32._interjection_stop()
        finally:
            prism32._INTERJECTION_ACTIVE = False
            prism32._INTERJECTION_DEPTH = 0
        assert drained == [1], "teardown did not drain pending keystrokes"

    def test_orphan_tail_grace_spans_reader_restart(self, swarm_env, monkeypatch):
        """A lone ESC resolved just before teardown keeps its grace into
        the NEXT reader session: the late [D tail of that arrow must be
        swallowed there — never typed as junk, never navigating."""
        saved = prism32._INTERJECTION_ESC_RESOLVED_AT
        try:
            # Simulate: ESC resolved 0.1s ago (inside _ESC_TAIL_GRACE),
            # reader torn down and restarted, then the late tail arrives.
            prism32._INTERJECTION_ESC_RESOLVED_AT = time.monotonic() - 0.1
            prism32._interjection_start()
            prism32._interjection_stop()
            assert prism32._INTERJECTION_ESC_RESOLVED_AT != 0.0, \
                "resolve timestamp must survive teardown for the grace"
            assert (time.monotonic() - prism32._INTERJECTION_ESC_RESOLVED_AT
                    <= prism32._ESC_TAIL_GRACE)
            # Restart the reader; the remnant [D arrives as first chunk.
            prism32._INTERJECTION_ACTIVE = True
            self._patch_stdin(monkeypatch, [b"[D"])
            prism32._INTERJECTION_BUF = ""
            prism32._INTERJECTION_ESCAPE = False
            assert prism32._interjection_poll() is None
            assert prism32._INTERJECTION_BUF == "", \
                "remnant tail typed as junk after reader restart"
        finally:
            prism32._INTERJECTION_ESC_RESOLVED_AT = saved
            self._patch_stdin(monkeypatch, [])

    def test_swarm_prompt_uses_the_shared_csi_reader(self, swarm_env, monkeypatch):
        """_read_input_raw_while_swarm (the raw swarm prompt) drives the
        SAME CSI-aware parser (_interjection_poll) — never a cooked/echo
        path of its own."""
        calls = []

        def fake_poll():
            calls.append(1)
            return "typed line"

        monkeypatch.setattr(prism32, "_interjection_poll", fake_poll)
        out = prism32._read_input_raw_while_swarm()
        assert out == "typed line"
        assert calls, "raw swarm prompt did not poll the shared CSI reader"

    def test_pause_gate_uses_the_shared_csi_reader(self, swarm_env, monkeypatch):
        """The Ctrl+P pause gate polls the same reader while frozen."""
        monkeypatch.setattr(prism32, "_can_cancel_foreground_input", lambda: True)
        prism32.request_agent_pause()
        polls = []

        def fake_poll():
            polls.append(1)
            return prism32._INTERJECTION_CANCEL

        real_poll = prism32._interjection_poll
        monkeypatch.setattr(prism32, "_interjection_poll", fake_poll)
        try:
            prism32._pause_gate(is_main=True)
        finally:
            monkeypatch.setattr(prism32, "_interjection_poll", real_poll)
            prism32.clear_agent_pause()
            prism32.clear_agent_cancel()
        assert polls, "pause gate did not poll the shared CSI reader"

    def test_interruptible_sleep_uses_the_shared_csi_reader(self, swarm_env, monkeypatch):
        monkeypatch.setattr(prism32, "_can_cancel_foreground_input", lambda: True)
        polls = []

        def fake_poll():
            polls.append(1)
            return prism32._INTERJECTION_CANCEL

        real_poll = prism32._interjection_poll
        monkeypatch.setattr(prism32, "_interjection_poll", fake_poll)
        # pytest's stdin is not a tty, so _interjection_start() cannot
        # activate the real reader — simulate an already-live reader.
        prism32._INTERJECTION_ACTIVE = True
        try:
            prism32._interruptible_sleep(5)
        finally:
            prism32._INTERJECTION_ACTIVE = False
            monkeypatch.setattr(prism32, "_interjection_poll", real_poll)
            prism32.clear_agent_cancel()
        assert polls, "interruptible sleep did not poll the shared CSI reader"

    def test_stream_response_polls_reader_only_from_main_thread(self, monkeypatch):
        """Subagent streams (non-main threads) must never race the main
        reader's poll state — stream_response guards its poll with
        _can_cancel_foreground_input (main-thread + tty)."""
        prism32._INTERJECTION_ACTIVE = True
        polls = []

        def fake_poll():
            polls.append(1)
            return None

        real_poll = prism32._interjection_poll
        real_can = prism32._can_cancel_foreground_input
        monkeypatch.setattr(prism32, "_interjection_poll", fake_poll)
        # Not the main thread and/or not a tty → no polling.
        monkeypatch.setattr(prism32, "_can_cancel_foreground_input", lambda: False)
        try:
            prism32.stream_response(
                _fake_sse('data: {"choices":[{"delta":{"content":"hi"}}]}',
                          'data: [DONE]'))
            assert polls == [], "non-main thread polled the shared reader"
            # Main thread + tty → polls flow.
            monkeypatch.setattr(prism32, "_can_cancel_foreground_input", lambda: True)
            prism32.stream_response(
                _fake_sse('data: {"choices":[{"delta":{"content":"hi"}}]}',
                          'data: [DONE]'))
            assert polls, "main thread did not poll the shared reader"
        finally:
            monkeypatch.setattr(prism32, "_interjection_poll", real_poll)
            monkeypatch.setattr(prism32, "_can_cancel_foreground_input", real_can)
            prism32._INTERJECTION_ACTIVE = False

    def test_run_cancelable_blocking_teardown_survives_worker_start_failure(self, monkeypatch):
        """Reader leak fix: if Thread()/start() raises inside
        run_cancelable_blocking, the finally must still tear the reader
        down (the old unprotected region left it ACTIVE in cbreak
        forever — dead keys)."""
        real_thread = prism32.threading.Thread

        class ExplodingThread:
            def __init__(self, *a, **k):
                raise RuntimeError("cannot start new thread")

        monkeypatch.setattr(prism32.threading, "Thread", ExplodingThread)
        prism32._INTERJECTION_ACTIVE = False
        prism32._INTERJECTION_DEPTH = 0
        try:
            with pytest.raises(RuntimeError):
                prism32.run_cancelable_blocking(lambda: 1)
            assert not prism32._INTERJECTION_ACTIVE, \
                "reader leaked ACTIVE after a worker-start failure"
            assert prism32._INTERJECTION_DEPTH == 0
        finally:
            monkeypatch.setattr(prism32.threading, "Thread", real_thread)


# ══════════════════════════════════════════════════════════════════
# Bug 2 — subagent live view: rich renderer + agent color passthrough
# ══════════════════════════════════════════════════════════════════

class TestSubagentLiveView:
    def test_stream_prefix_and_text_use_subagent_color(self, swarm_env, capsys):
        color = prism32.subagent_color("sa_1")
        assert color, "expected a palette color for a registered subagent"
        prism32.stream_response(
            _fake_sse('data: {"choices":[{"delta":{"content":"deploying the fix now"}}]}',
                      'data: [DONE]'),
            agent_id="sa_1")
        out = capsys.readouterr().out
        assert f"<sa_1>:" in out, "subagent prefix must name the agent"
        assert color in out, "subagent live text missing its palette color"

    def test_main_agent_rich_format_unchanged(self, swarm_env, capsys):
        """agent_id=None keeps the exact current main-agent render: the
        <AGENT_NAME>: prefix and theme colors, no subagent palette."""
        for sid in ("sa_1", "sa_2"):
            assert prism32.subagent_color(sid) not in capsys.readouterr().out
        prism32.stream_response(
            _fake_sse('data: {"choices":[{"delta":{"content":"main agent text"}}]}',
                      'data: [DONE]'))
        out = capsys.readouterr().out
        assert f"<{prism32.Config.AGENT_NAME}>:" in out
        for sid in ("sa_1", "sa_2"):
            assert prism32.subagent_color(sid) not in out, \
                "main render must not use subagent palette colors"

    def test_reasoning_streams_dim_in_subagent_view(self, swarm_env, capsys):
        prism32.stream_response(
            _fake_sse('data: {"choices":[{"delta":{"reasoning":"thinking hard"}}]}',
                      'data: {"choices":[{"delta":{"content":"answer"}}]}',
                      'data: [DONE]'),
            agent_id="sa_1")
        out = capsys.readouterr().out
        assert "<sa_1>:" in out

    def test_ask_ai_forwards_agent_id_to_stream_renderer(self, swarm_env, monkeypatch):
        seen = {}

        def fake_stream(resp, cancel_event=None, agent_id=None, messages=None, model=None):
            seen["agent_id"] = agent_id
            seen["messages"] = messages
            seen["model"] = model
            return "ok"

        real = prism32.stream_response
        monkeypatch.setattr(prism32, "stream_response", fake_stream)

        class _Resp(io.BytesIO):
            pass

        class _Ctx:
            def __enter__(self):
                return _Resp()

            def __exit__(self, *a):
                return False

        monkeypatch.setattr(prism32, "urlopen_with_ssl",
                            lambda req, timeout: _Ctx())
        try:
            prism32.ask_ai([{"role": "user", "content": "hi"}],
                           stream=True, agent_id="sa_9",
                           api_base="http://x", api_key="k", model="zzz")
        finally:
            monkeypatch.setattr(prism32, "stream_response", real)
        assert seen.get("agent_id") == "sa_9"
        assert seen.get("model") == "zzz"

    def test_cmd_result_recolor_for_subagent(self, capsys):
        color = prism32._SUBAGENT_COLOR_PALETTE[3]
        prism32.cmd_result("echo hi", "hi", True, color=color)
        out = capsys.readouterr().out
        assert color in out
        assert "echo hi" in out

    def test_cmd_result_failure_keeps_err_color(self, capsys):
        saved = prism32._ANSI_ENABLED
        prism32._ANSI_ENABLED = True
        try:
            t = prism32.T()
            assert t["err"], "theme must expose err color under ANSI"
            prism32.cmd_result("false", "boom", False,
                               color=prism32._SUBAGENT_COLOR_PALETTE[0])
            out = capsys.readouterr().out
            assert t["err"] in out, "failures keep the universal err color"
        finally:
            prism32._ANSI_ENABLED = saved

    def test_subagent_banner_uses_agent_color(self, swarm_env, capsys):
        color = prism32.subagent_color("sa_1")
        sa = _FakeSA("sa_1")
        prism32._SUBAGENTS["sa_1"] = sa
        # simulate the run_async spawn banner colors via _session helpers:
        # the banner function itself needs threads; assert the color the
        # live view builder assigns instead.
        lines = prism32._session_panel_lines("sa_1", 24, 80)
        assert color in "\n".join(lines)

    def test_colors_stay_stable_when_a_sibling_finishes(self, swarm_env):
        """Ring includes finished agents → palette indexes (and colors)
        do not shift when one subagent completes mid-browse."""
        before = prism32.subagent_color("sa_2")
        prism32._SUBAGENTS["sa_1"].done = True
        assert prism32.subagent_color("sa_2") == before, \
            "agent color shifted when a sibling finished"


class TestSubagentRunLoopRender:
    """End-to-end _run_loop drives: the subagent live view renders like
    the main agent in its palette color (Bug 2)."""

    def _stub_registry(self, monkeypatch):
        snapshot = {k: dict(v) for k, v in prism32.PROVIDER_REGISTRY.items()}
        orig = (prism32.Config.PROVIDER, prism32.Config.MODEL,
                prism32.Config.API_KEY, prism32.Config.API_BASE)
        prism32.PROVIDER_REGISTRY.clear()
        prism32.PROVIDER_REGISTRY["p1"] = {
            "api_base": "http://p1.example/v1", "model": "m",
            "default_key": "sk-1", "name": "P1"}
        prism32.Config.PROVIDER = "p1"
        prism32.Config.MODEL = "m"
        prism32.Config.API_KEY = "sk-1"
        prism32.Config.API_BASE = "http://p1.example/v1"
        monkeypatch.setattr(prism32, "check_endpoint_reachable",
                            lambda *a, **k: (True, ""))
        return snapshot, orig

    def _restore(self, snapshot, orig):
        prism32.PROVIDER_REGISTRY.clear()
        prism32.PROVIDER_REGISTRY.update(snapshot)
        (prism32.Config.PROVIDER, prism32.Config.MODEL,
         prism32.Config.API_KEY, prism32.Config.API_BASE) = orig

    def test_run_loop_streams_with_agent_id_and_colored_step_line(
            self, monkeypatch, capsys):
        snapshot, orig = self._stub_registry(monkeypatch)
        saved_stream = prism32.Config.STREAM
        try:
            prism32.Config.STREAM = True
            seen = {}

            def fake_ask_ai(messages, stream=None, api_base=None, **k):
                seen["agent_id"] = k.get("agent_id")
                seen["stream"] = stream
                return "task complete: fixed"

            monkeypatch.setattr(prism32, "ask_ai", fake_ask_ai)
            sa = prism32.SubAgent("t", max_steps=2, provider="p1")
            sa._run_loop()
            assert seen["agent_id"] == sa.id, \
                "subagent model turn must carry agent_id to the renderer"
            out = capsys.readouterr().out
            color = prism32.subagent_color(sa.id)
            assert color in out, "step line missing the agent color"
            assert f"[{sa.id}] Step 1/" in out
        finally:
            prism32.Config.STREAM = saved_stream
            self._restore(snapshot, orig)

    def test_run_loop_nonstream_renders_rich_one_shot(self, monkeypatch, capsys):
        """/stream off: the response still renders as <sa_N>: text in the
        agent's color (never the old dim 200-char preview)."""
        snapshot, orig = self._stub_registry(monkeypatch)
        saved_stream = prism32.Config.STREAM
        try:
            prism32.Config.STREAM = False
            monkeypatch.setattr(prism32, "ask_ai",
                                lambda *a, **k: "final answer: the audit passed")
            sa = prism32.SubAgent("t", max_steps=2, provider="p1")
            sa._run_loop()
            out = capsys.readouterr().out
            assert f"<{sa.id}>:" in out, "non-stream render missing the prefix"
            assert "the audit passed" in out, "non-stream render truncated the text"
            color = prism32.subagent_color(sa.id)
            assert color in out
        finally:
            prism32.Config.STREAM = saved_stream
            self._restore(snapshot, orig)


# ══════════════════════════════════════════════════════════════════
# Bug 3 — viewed_session is STICKY across output/state events
# ══════════════════════════════════════════════════════════════════

class TestStickyView:
    def test_view_survives_step_and_output_events(self, swarm_env):
        assert prism32.cycle_viewed_session(1) == "sa_1"
        sa = prism32._SUBAGENTS["sa_1"]
        # The agent "does something": steps advance, output/history grows,
        # status bar + footer + panel redraw fire.
        for i in range(5):
            sa._step += 1
            sa._history.append({"role": "user", "content": f"Executed: ls {i}"})
            prism32.build_status_bar()
            prism32.viewed_session_snippet()
        assert prism32.viewed_session() == "sa_1", \
            "view reset to main while the agent worked"

    def test_view_survives_completion_event(self, swarm_env):
        assert prism32.cycle_viewed_session(1) == "sa_1"
        sa = prism32._SUBAGENTS["sa_1"]
        sa.done = True
        sa.result = "[SUBAGENT] finished the audit"
        prism32.build_status_bar()          # status-bar render (was the reset vector)
        prism32.draw_session_panel()        # full panel redraw
        assert prism32.viewed_session() == "sa_1", \
            "view snapped back to main on completion"

    def test_view_survives_new_sibling_spawning(self, swarm_env):
        assert prism32.cycle_viewed_session(1) == "sa_1"
        prism32._SUBAGENTS["sa_3"] = _FakeSA("sa_3")
        assert prism32.viewed_session() == "sa_1"
        assert prism32.cycle_viewed_session(1) == "sa_2", \
            "cycle order must be stable across spawns"

    def test_view_falls_back_only_when_reaped(self, swarm_env):
        assert prism32.cycle_viewed_session(1) == "sa_1"
        prism32._SUBAGENTS["sa_1"].done = True
        assert prism32.viewed_session() == "sa_1"
        prism32._SUBAGENTS.pop("sa_1")
        assert prism32.viewed_session() == "main", \
            "view must fall back once the session is truly gone"

    def test_done_panel_renders_result(self, swarm_env):
        sa = prism32._SUBAGENTS["sa_2"]
        sa.done = True
        sa.result = "[SUBAGENT] all shards collected"
        lines = prism32._session_panel_lines("sa_2", 24, 80)
        joined = "\n".join(lines)
        assert "DONE" in joined
        assert "all shards collected" in joined


# ══════════════════════════════════════════════════════════════════
# Bug 4 — no Escape-to-main-view binding anywhere
# ══════════════════════════════════════════════════════════════════

class TestNoEscapeViewBinding:
    def test_escape_action_cancels_from_any_view(self, swarm_env):
        for view in ("main", "sa_1", "sa_2"):
            prism32._VIEWED_SESSION = view
            prism32.clear_agent_cancel()
            out = prism32._escape_key_action()
            assert out is prism32._INTERJECTION_CANCEL
            assert prism32.agent_cancel_requested()
            assert prism32._VIEWED_SESSION == view, \
                "Escape changed the viewed session"

    def test_footer_hint_has_no_escape_binding(self, swarm_env):
        for sid in ("main", "sa_1"):
            joined = "\n".join(prism32._session_panel_lines(sid, 24, 80))
            assert "[←/→] switch agent" in joined
            assert "Esc" not in joined, "footer hint still advertises Esc-to-main"

    def test_left_at_main_is_noop_no_wrap(self, swarm_env):
        assert prism32.cycle_viewed_session(-1) is None
        assert prism32.viewed_session() == "main"


# ══════════════════════════════════════════════════════════════════
# Bug 5 — per-turn metrics line
# ══════════════════════════════════════════════════════════════════

class TestTurnMetrics:
    def setup_method(self):
        self._saved_log = list(prism32._TURN_METRICS_LOG)
        self._saved_pending = prism32._PENDING_TURN_METRICS
        prism32._TURN_METRICS_LOG.clear()
        prism32._PENDING_TURN_METRICS = None

    def teardown_method(self):
        prism32._TURN_METRICS_LOG[:] = self._saved_log
        prism32._PENDING_TURN_METRICS = self._saved_pending

    def test_line_format_matches_spec(self):
        line = prism32._turn_metrics_line(183, 6.8, 12400, 32000, 18.3)
        assert line == "\u27e8 ctx 12.4k/32k \u00b7 18.3 tok/s \u00b7 6.8s \u27e9"

    def test_line_omits_unknown_max(self):
        line = prism32._turn_metrics_line(100, 2.0, 5000, None, 50.0)
        assert "/32k" not in line and "32k" not in line
        assert "5.0k" in line

    def test_record_queues_and_stores(self):
        line = prism32._record_turn_metrics(agent="sa_1", tokens=183,
                                            elapsed=6.8, ctx_tokens=12400,
                                            ctx_max=32000)
        assert "tok/s" in line
        assert prism32._PENDING_TURN_METRICS["agent"] == "sa_1"
        assert prism32._PENDING_TURN_METRICS["line"] == line
        entry = prism32._TURN_METRICS_LOG[-1]
        assert entry["agent"] == "sa_1"
        assert entry["tokens"] == 183
        assert entry["elapsed"] == 6.8
        assert abs(entry["tok_s"] - 26.9) < 0.2

    def test_print_pending_only_for_matching_agent(self, capsys):
        prism32._record_turn_metrics(agent="sa_1", tokens=10, elapsed=2.0)
        prism32._print_pending_turn_metrics(expect_agent="main")
        assert capsys.readouterr().out == "", \
            "a subagent's metrics printed on the main agent's message"
        prism32._record_turn_metrics(agent="sa_1", tokens=10, elapsed=2.0)
        prism32._print_pending_turn_metrics(expect_agent="sa_1")
        out = capsys.readouterr().out
        assert "tok/s" in out
        assert prism32._PENDING_TURN_METRICS is None, "pending not cleared"

    def test_print_pending_uses_dim_color(self, capsys):
        saved = prism32._ANSI_ENABLED
        prism32._ANSI_ENABLED = True
        try:
            prism32._record_turn_metrics(agent="main", tokens=10, elapsed=2.0)
            prism32._print_pending_turn_metrics(expect_agent="main")
            out = capsys.readouterr().out
            assert prism32.T()["dim"] in out, "metrics line not in dim color"
        finally:
            prism32._ANSI_ENABLED = saved

    def test_stream_response_records_metrics_with_usage(self, swarm_env, capsys):
        prism32.stream_response(
            _fake_sse(
                'data: {"choices":[{"delta":{"content":"hello world, this is a streamed turn"}}]}',
                'data: {"choices":[],"usage":{"prompt_tokens":12400,"completion_tokens":183}}',
                'data: [DONE]'),
            agent_id="sa_1")
        capsys.readouterr()
        assert prism32._PENDING_TURN_METRICS is not None
        assert prism32._PENDING_TURN_METRICS["agent"] == "sa_1"
        assert "ctx 12.4k" in prism32._PENDING_TURN_METRICS["line"], \
            "reported usage prompt_tokens must feed the ctx estimate"
        entry = prism32._TURN_METRICS_LOG[-1]
        assert entry["tokens"] == 183
        assert entry["agent"] == "sa_1"

    def test_stream_response_estimates_tokens_without_usage(self, swarm_env, capsys):
        content_line = ('data: {"choices":[{"delta":{"content":"'
                        + 'x' * 400 + '"}}]}')
        prism32.stream_response(
            _fake_sse(content_line, 'data: [DONE]'),
            agent_id="sa_1",
            messages=[{"role": "system", "content": "s" * 2000}])
        capsys.readouterr()
        entry = prism32._TURN_METRICS_LOG[-1]
        assert entry["tokens"] == 100          # 400 chars / 4
        assert entry["ctx_tokens"] == 500       # 2000 chars / 4

    def test_no_metrics_on_error_or_empty(self, swarm_env):
        prism32.stream_response(_fake_sse('data: [DONE]'))
        assert prism32._PENDING_TURN_METRICS is None
        assert prism32._TURN_METRICS_LOG == []

    def test_model_max_context_known_vs_unknown(self):
        assert prism32._model_max_context("glm-5.3-flex") == 1048576
        assert prism32._model_max_context("totally-unknown-model") is None

    def test_session_json_round_trips_metrics(self, tmp_path, monkeypatch):
        monkeypatch.setattr(prism32.Config, "SESSION_DIR", str(tmp_path))
        prism32._record_turn_metrics(agent="main", tokens=50, elapsed=5.0)
        sid = prism32.save_session("metrics_probe",
                                   [{"role": "system", "content": "s"},
                                    {"role": "user", "content": "hi"}], [])
        data = prism32.load_session("metrics_probe")
        assert data["turn_metrics"] and data["turn_metrics"][-1]["tokens"] == 50
        # /load restores the history for resumed sessions.
        prism32._TURN_METRICS_LOG.clear()
        prism32.cmd_session_load("metrics_probe")
        assert prism32._TURN_METRICS_LOG[-1]["tokens"] == 50

    def test_summarized_panel_shows_metrics_line(self, swarm_env):
        prism32._record_turn_metrics(agent="sa_1", tokens=183, elapsed=6.8,
                                     ctx_tokens=12400, ctx_max=32000)
        joined = "\n".join(prism32._session_panel_lines("sa_1", 24, 80))
        assert "tok/s" in joined, "summarized panel missing the metrics line"
        assert "last assistant message" in joined

    def test_main_panel_shows_metrics_line(self, swarm_env):
        prism32._record_turn_metrics(agent="main", tokens=90, elapsed=9.0)
        joined = "\n".join(prism32._session_panel_lines("main", 24, 80))
        assert "tok/s" in joined
