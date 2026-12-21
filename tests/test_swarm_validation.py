"""Swarm endpoint validation + pool-routing fixes (remote incident 2026-12-18).

labcomputer21 ran a netshare web app (Flask on :8443 via cloudflared) plus
neighbor boxes serving Next.js, Nextcloud and an "AI Application Builder
API" on ports the LAN scanners treat as AI-server ports. Every one of
them joined the swarm as a dead worker, and config.json's persisted
subagent_provider/subagent_model pinned all subagents to one box so the
pool never routed. Covered here:

- _validate_ai_endpoint: OpenAI data[].id, llama.cpp/koboldcpp
  models[].name, HTML → False, empty catalog → False, dead port → False
- _filter_ai_endpoints: honest skip notes, model id attached
- /swarm merge: scanned endpoint without /v1/models is skipped + noted
- /swarm clears the single subagent slot so the pool actually routes
- /swarm summary matches what Config holds after setup
- _swarm_usable_providers(verify=True): dead configured provider skipped
  with a note; verify=False is the fast no-HTTP path
- _iter_resp_lines_cancelable: Escape lands while the server stalls
  (the "ended with escape but got stuck" hang), lines still flow when
  data arrives, reader exceptions re-raise on the consumer
"""
import http.server
import os
import shutil
import socket
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import prism32
from prism32 import (
    Config,
    PROVIDER_REGISTRY,
    _filter_ai_endpoints,
    _iter_resp_lines_cancelable,
    _swarm_usable_providers,
    _validate_ai_endpoint,
    cmd_swarm,
)


class ScriptedInput:
    def __init__(self, answers):
        self._it = iter(answers)
        self.seen = []

    def __call__(self, prompt=""):
        ans = next(self._it)
        self.seen.append((prompt, ans))
        return ans


class _Env:
    """Hermetic sandbox: tmp config file, snapshotted registry + Config."""

    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="prism32_swval_")
        self._cfg = Config.CONFIG_FILE
        Config.CONFIG_FILE = os.path.join(self.tmp, "config.json")
        self._registry = {k: dict(v) for k, v in PROVIDER_REGISTRY.items()}
        self._state = (
            Config.PROVIDER, Config.MODEL, Config.API_BASE, Config.API_KEY,
            Config.SUBAGENT_MODEL, Config.SUBAGENT_PROVIDER,
            list(Config.SUBAGENT_FALLBACKS or []),
        )
        PROVIDER_REGISTRY.clear()

    def close(self):
        (Config.CONFIG_FILE,) = (self._cfg,)
        PROVIDER_REGISTRY.clear()
        PROVIDER_REGISTRY.update(self._registry)
        (Config.PROVIDER, Config.MODEL, Config.API_BASE, Config.API_KEY,
         Config.SUBAGENT_MODEL, Config.SUBAGENT_PROVIDER, _fb) = self._state
        Config.SUBAGENT_FALLBACKS = _fb
        shutil.rmtree(self.tmp, ignore_errors=True)


# ── local HTTP fixtures ────────────────────────────────────────────

class _Handler(http.server.BaseHTTPRequestHandler):
    """Serves whatever body/mode the launching test stuffed on the class."""
    body = b""
    mode = "models"      # "models" | "html" | "empty" | "notfound"

    def do_GET(self):
        if self.mode == "notfound":
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type",
                         "text/html" if self.mode == "html" else "application/json")
        self.end_headers()
        self.wfile.write(type(self).body)

    def log_message(self, *a):
        pass


def _serve(handler_cls):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, srv.server_address[1]


def _closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ── _validate_ai_endpoint ──────────────────────────────────────────

def test_validate_accepts_openai_models_shape():
    class H(_Handler):
        body = b'{"data": [{"id": "qwen3-7b"}, {"id": "qwen3-14b"}]}'
    srv, port = _serve(H)
    try:
        ok, info = _validate_ai_endpoint(f"http://127.0.0.1:{port}/v1")
        assert ok, info
        assert info == "qwen3-7b"
    finally:
        srv.shutdown()


def test_validate_accepts_llamacpp_legacy_models_shape():
    # llama.cpp / koboldcpp serve {"models":[{"name": ...}]} — verified
    # live on the lab LAN (192.168.0.121:8080, 192.168.0.95:8090)
    class H(_Handler):
        body = (b'{"models": [{"name": "Qwen4-35B-A3B", "model": "Qwen4-35B-A3B",'
                b' "type": "model"}]}')
    srv, port = _serve(H)
    try:
        ok, info = _validate_ai_endpoint(f"http://127.0.0.1:{port}/v1")
        assert ok, info
        assert info == "Qwen4-35B-A3B"
    finally:
        srv.shutdown()


def test_validate_rejects_html_web_app():
    class H(_Handler):
        mode = "html"
        body = (b'<!DOCTYPE html><html><head><title>Netshare Cloud</title>'
                b'</head><body>web app, not AI</body></html>')
    srv, port = _serve(H)
    try:
        ok, info = _validate_ai_endpoint(f"http://127.0.0.1:{port}/v1")
        assert not ok
        assert "no /v1/models" in info
    finally:
        srv.shutdown()


def test_validate_rejects_empty_model_catalog():
    # e.g. vLLM swagger UI returning {"data": [], "object": "list"}
    class H(_Handler):
        body = b'{"data": [], "object": "list"}'
    srv, port = _serve(H)
    try:
        ok, info = _validate_ai_endpoint(f"http://127.0.0.1:{port}/v1")
        assert not ok
        assert "empty model list" in info
    finally:
        srv.shutdown()


def test_validate_rejects_404():
    class H(_Handler):
        mode = "notfound"
    srv, port = _serve(H)
    try:
        ok, info = _validate_ai_endpoint(f"http://127.0.0.1:{port}/v1")
        assert not ok
        assert "no /v1/models" in info
    finally:
        srv.shutdown()


def test_validate_rejects_dead_port():
    ok, info = _validate_ai_endpoint(f"http://127.0.0.1:{_closed_port()}/v1")
    assert not ok
    assert "no /v1/models" in info


# ── _filter_ai_endpoints (scan-level gate) ─────────────────────────

def test_filter_ai_endpoints_prints_honest_skips(capsys):
    class AI(_Handler):
        body = b'{"data": [{"id": "m-1"}]}'
    class WebApp(_Handler):
        mode = "html"
        body = b"<html>netshare</html>"
    ai_srv, ai_port = _serve(AI)
    web_srv, web_port = _serve(WebApp)
    try:
        detected = [
            {"suggest": "llamacpp-1", "label": "real box",
             "api_base": f"http://127.0.0.1:{ai_port}/v1"},
            {"suggest": "localai-2", "label": "web app",
             "api_base": f"http://127.0.0.1:{web_port}/v1"},
        ]
        kept = _filter_ai_endpoints(detected)
        assert len(kept) == 1
        assert kept[0]["api_base"] == f"http://127.0.0.1:{ai_port}/v1"
        # the fetched first model rides along — no second fetch needed
        assert kept[0]["model"] == "m-1"
        out = capsys.readouterr().out
        assert "skipped 127.0.0.1:%d" % web_port in out
        assert "not an AI server" in out
        assert "no /v1/models" in out
        # the AI endpoint is NOT mentioned as skipped
        assert "127.0.0.1:%d" % ai_port not in out
    finally:
        ai_srv.shutdown()
        web_srv.shutdown()


# ── /swarm merge gate ──────────────────────────────────────────────

def test_swarm_skips_scanned_non_ai_endpoint(capsys):
    """A scanned endpoint whose /v1/models is empty (web app on an AI
    port) is skipped with a note instead of joining the swarm."""
    env = _Env()
    try:
        Config.PROVIDER = ""
        Config.SUBAGENT_PROVIDER = "old-pin"
        Config.SUBAGENT_MODEL = "old-model.gguf"

        def _scan():
            return [
                {"suggest": "real-1", "label": "real AI box",
                 "api_base": "http://192.168.1.10:8080/v1"},
                {"suggest": "webapp-2", "label": "netshare web app",
                 "api_base": "http://192.168.1.11:5000/v1"},
            ]

        def _models(base):
            # the web app returns no models; the real box does
            return [] if ":5000" in base else ["qwen3-7b"]

        members = cmd_swarm("", input_fn=ScriptedInput(["", ""]),
                            scan_fn=_scan, models_fn=_models)
        assert members == ["real-1"]
        assert "webapp-2" not in PROVIDER_REGISTRY
        assert "real-1" in PROVIDER_REGISTRY
        out = capsys.readouterr().out
        assert "skipped 192.168.1.11:5000" in out
        assert "not an AI server" in out
    finally:
        env.close()


def test_swarm_clears_single_subagent_slot(capsys):
    """The pool must actually route: /swarm drops the persisted
    subagent_provider/subagent_model pin (remote incident 2026-12-18 —
    every subagent of a 20-provider swarm silently used koboldcpp-95
    because the old single slot won)."""
    env = _Env()
    try:
        Config.PROVIDER = ""
        Config.SUBAGENT_PROVIDER = "koboldcpp-95"
        Config.SUBAGENT_MODEL = "/models/Qwen4-35B-A3B-UD-IQ3_XXS.gguf"

        def _scan():
            return [
                {"suggest": "llamacpp-42", "label": "box",
                 "api_base": "http://192.168.1.42:8080/v1"},
                {"suggest": "ollama-7", "label": "box",
                 "api_base": "http://192.168.1.7:11434/v1"},
            ]

        members = cmd_swarm("", input_fn=ScriptedInput(["", ""]),
                            scan_fn=_scan, models_fn=lambda b: ["m-a", "m-b"])
        assert members == ["llamacpp-42", "ollama-7"]
        assert Config.SUBAGENT_FALLBACKS == ["ollama-7"]
        assert Config.SUBAGENT_PROVIDER == ""
        assert Config.SUBAGENT_MODEL == ""
        out = capsys.readouterr().out
        assert "cleared the single subagent slot" in out
        # and the note names where subagents start now
        assert "llamacpp-42" in out
    finally:
        env.close()


def test_swarm_summary_matches_config(capsys):
    """The printed lineup must equal what Config actually holds after
    setup — /swarm status re-derives from Config and must agree."""
    env = _Env()
    try:
        Config.PROVIDER = ""

        def _scan():
            return [
                {"suggest": "a-1", "label": "a", "api_base": "http://192.168.1.10:8080/v1"},
                {"suggest": "b-2", "label": "b", "api_base": "http://192.168.1.11:8080/v1"},
                {"suggest": "c-3", "label": "c", "api_base": "http://192.168.1.12:8080/v1"},
            ]

        members = cmd_swarm("", input_fn=ScriptedInput(["2 space", "", ""]),
                            scan_fn=_scan, models_fn=lambda b: ["m"])
        assert members[0] == "b-2"
        # what was printed...
        out = capsys.readouterr().out
        assert "failover:" in out
        # ...matches what Config holds...
        assert Config.PROVIDER == "b-2"
        assert Config.SUBAGENT_FALLBACKS == ["a-1", "c-3"]
        # ...and matches a fresh /swarm status readback
        status_members = cmd_swarm("status")
        assert status_members == members
        assert status_members == [Config.PROVIDER] + Config.SUBAGENT_FALLBACKS
    finally:
        env.close()


# ── _swarm_usable_providers verification ───────────────────────────

def test_usable_providers_verify_skips_dead(monkeypatch, capsys):
    """verify=True (the /swarm merge default): a configured provider
    whose endpoint no longer answers /v1/models is skipped with a note —
    the honest cleanup of stale config.json entries."""
    env = _Env()
    try:
        # live-but-not-AI server (HTML) and a dead port: both must fail
        class WebApp(_Handler):
            mode = "html"
            body = b"<html>app</html>"
        web_srv, web_port = _serve(WebApp)
        try:
            _reg = PROVIDER_REGISTRY
            _reg["stale-webapp"] = {"api_base": f"http://127.0.0.1:{web_port}/v1",
                                    "model": "m"}
            Config.set_provider_entry("stale-webapp",
                                      api_base=f"http://127.0.0.1:{web_port}/v1",
                                      model="m")
            _reg["dead-port"] = {"api_base": f"http://127.0.0.1:{_closed_port()}/v1",
                                 "model": "m"}
            Config.set_provider_entry("dead-port",
                                      api_base=f"http://127.0.0.1:{_closed_port()}/v1",
                                      model="m")
            _reg["alive"] = {"api_base": "http://alive.example/v1", "model": "m"}
            Config.set_provider_entry("alive", api_base="http://alive.example/v1",
                                      model="m")
            # stub only the survivor (alive.example resolves nowhere);
            # the other two must fail against the REAL validator
            real_validate = _validate_ai_endpoint

            def _stub(base, key="", timeout=4):
                if "alive" in base:
                    return True, "m"
                return real_validate(base, key, timeout=timeout)

            monkeypatch.setattr(prism32, "_validate_ai_endpoint", _stub)
            got = _swarm_usable_providers(verify=True)
            assert got == ["alive"]
            out = capsys.readouterr().out
            assert "skipped stale-webapp" in out
            assert "skipped dead-port" in out
            assert "not an AI server" in out
        finally:
            web_srv.shutdown()
        # verify=False: the fast no-HTTP path keeps every candidate
        got_fast = _swarm_usable_providers(verify=False)
        assert sorted(got_fast) == ["alive", "dead-port", "stale-webapp"]
    finally:
        env.close()


def test_usable_providers_keeps_failing_active_with_warning(monkeypatch, capsys):
    """The ACTIVE provider is never dropped (operator's explicit pick)
    but a failed check prints a warning."""
    env = _Env()
    try:
        class WebApp(_Handler):
            mode = "html"
            body = b"<html>app</html>"
        web_srv, web_port = _serve(WebApp)
        try:
            PROVIDER_REGISTRY["main-dead"] = {
                "api_base": f"http://127.0.0.1:{web_port}/v1", "model": "m"}
            Config.set_provider_entry("main-dead",
                                      api_base=f"http://127.0.0.1:{web_port}/v1",
                                      model="m")
            Config.PROVIDER = "main-dead"
            got = _swarm_usable_providers(verify=True)
            assert got == ["main-dead"]
            out = capsys.readouterr().out
            assert "main provider main-dead failed its AI check" in out
        finally:
            web_srv.shutdown()
    finally:
        env.close()


# ── _iter_resp_lines_cancelable (escape-stuck fix) ──────────────────

def _blocking_line_iter(lines, stall_after=None, stall_event=None):
    """Fake SSE response: yields lines; after `stall_after` lines it
    blocks until stall_event is set (a wedged server mid-stream)."""
    it = iter(lines)
    sent = 0
    while True:
        if stall_after is not None and sent >= stall_after:
            if stall_event is not None:
                stall_event.wait(timeout=30)
            return
        try:
            ln = next(it)
        except StopIteration:
            return
        sent += 1
        yield ln


def test_stream_lines_flow_normally():
    lines = [b"data: {\"a\": 1}\n", b"data: {\"b\": 2}\n", b"data: [DONE]\n"]
    got = list(_iter_resp_lines_cancelable(iter(lines)))
    assert got == lines


def test_stream_escape_lands_while_server_stalled():
    """The 2026-12-18 hang: server stalls mid-stream, user presses
    Escape. The iterator must stop within ~1s even though the reader
    thread is blocked on the wedged response."""
    stall = threading.Event()
    resp = _blocking_line_iter([b"data: {\"x\": 1}\n"], stall_after=1,
                               stall_event=stall)
    prism32.clear_agent_cancel()
    try:
        got = []
        t0 = time.monotonic()

        def _consume():
            for line in _iter_resp_lines_cancelable(resp):
                got.append(line)

        th = threading.Thread(target=_consume, daemon=True)
        th.start()
        # let the first line through, then the reader blocks on the stall
        deadline = time.monotonic() + 5
        while len(got) < 1 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert got == [b"data: {\"x\": 1}\n"]
        # "press Escape" — set the cancel flag while the reader is blocked
        prism32.request_agent_cancel()
        th.join(timeout=2)
        assert not th.is_alive(), "iterator must stop on Escape while stalled"
        assert time.monotonic() - t0 < 2
    finally:
        stall.set()          # release the reader thread whatever happens
        prism32.clear_agent_cancel()


def test_stream_cancel_event_stops_iteration():
    """Subagent-style cancel: an explicit cancel_event (not the global
    flag) stops the consumer while the response is silent."""
    stall = threading.Event()
    resp = _blocking_line_iter([], stall_after=0, stall_event=stall)
    ev = threading.Event()
    prism32.clear_agent_cancel()
    try:
        t0 = time.monotonic()

        def _consume():
            for _ in _iter_resp_lines_cancelable(resp, cancel_event=ev):
                pass

        th = threading.Thread(target=_consume, daemon=True)
        th.start()
        ev.set()
        th.join(timeout=2)
        assert not th.is_alive(), "cancel_event must stop a silent stream"
        assert time.monotonic() - t0 < 2
    finally:
        stall.set()
        prism32.clear_agent_cancel()


def test_stream_reader_exceptions_reraise_on_consumer():
    """A network error mid-stream must reach ask_ai's retry logic, not
    look like a clean (truncated) response."""
    def _exploding():
        yield b"data: {\"x\": 1}\n"
        raise OSError("connection reset by peer")
    prism32.clear_agent_cancel()
    try:
        got = []
        try:
            for line in _iter_resp_lines_cancelable(_exploding()):
                got.append(line)
            raised = None
        except OSError as e:
            raised = e
        assert got == [b"data: {\"x\": 1}\n"]
        assert raised is not None and "connection reset" in str(raised)
    finally:
        prism32.clear_agent_cancel()


# ── wiring guards (source contracts) ────────────────────────────────

def test_sam_pool_selector_clears_slot_and_wires_fallbacks():
    """The /sam picker (cmd_sam) must drop the single subagent slot AND
    register the pool — the mirror of what /swarm does now."""
    import inspect
    src = inspect.getsource(prism32.cmd_sam)
    assert "Config.SUBAGENT_FALLBACKS = _pool" in src
    assert 'Config.SUBAGENT_MODEL = ""' in src
    assert 'Config.SUBAGENT_PROVIDER = ""' in src
    # and main() still dispatches /sam to it
    msrc = inspect.getsource(prism32.main)
    assert "cmd_sam(args_str)" in msrc


def test_swarm_wiring_clears_slot_guard():
    """/swarm's own wiring must call the slot clearer (regression guard
    for the 2026-12-18 pin bug)."""
    import inspect
    src = inspect.getsource(prism32.cmd_swarm)
    assert "_clear_subagent_slot_for_pool()" in src
    src_add = inspect.getsource(prism32._swarm_add)
    assert "_clear_subagent_slot_for_pool()" in src_add
    src_main = inspect.getsource(prism32._swarm_set_main)
    assert "_clear_subagent_slot_for_pool()" in src_main
