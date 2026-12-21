"""Hermetic parity tests for the browser-control plugins.

Story: /chrome (CDP) and /fox (Marionette) capability parity —

* the stdlib RFC 6455 WebSocket client exercised against a REAL local
  threaded echo server: handshake accept-key verification, client
  masking, frame round-trips (small + LARGE >64KB, fragmented both
  ways), ping/pong, close handshake;
* the CDP reader thread: JSON-RPC id correlation, event dispatch
  (download tracking via a fake event stream), command timeouts;
* attach-to-listing over a mock /json HTTP endpoint;
* indexed page state (/elements + click/type/describe/options/select
  BY INDEX, with dispatchMouseEvent at the resolved coordinates);
* dropdowns, findtext, history-based back, refresh, guarded tab
  close/new, downloads, clipboard;
* /fox additions: automation-profile prefs, poll-based downloads
  listing, indexed elements, options/select, clipboard;
* Python 3.7 syntax compliance for both plugin files.

Nothing here touches a real browser.
"""
import ast
import base64
import hashlib
import http.server
import json
import os
import queue
import re
import socket
import struct
import threading
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN_DIR = os.path.join(ROOT, "plugins")

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _load(name):
    import importlib.util
    path = os.path.join(PLUGIN_DIR, name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def chrome():
    return _load("chrome_browser")


@pytest.fixture(scope="module")
def fox():
    return _load("firefox_browser")


# ── A real threaded RFC 6455 echo server (stdlib only) ───────────────

class _SockReader:
    """Buffered exact-size reader over one blocking socket."""

    def __init__(self, sock, pre=b""):
        self.sock = sock
        self.buf = bytearray(pre)

    def read_exact(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise EOFError("socket closed")
            self.buf += chunk
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out


class EchoWSServer:
    """A REAL local WebSocket echo server on a thread: does the
    RFC 6455 handshake (computing Sec-WebSocket-Accept from the
    client's key — or a deliberately WRONG one), reassembles
    fragmented client messages, echoes them back (optionally
    fragmented too), records mask bits/frame shapes, can send a PING
    right after the handshake (the client must answer with a PONG
    carrying the same payload), and completes the close handshake.

    Uses the PLUGIN's own frame codec for its side of the wire, so a
    broken codec fails loudly in both directions."""

    def __init__(self, chrome, good_accept=True, echo_fragmented=False,
                 send_ping=False):
        self.chrome = chrome
        self.good_accept = good_accept
        self.echo_fragmented = echo_fragmented
        self.send_ping = send_ping
        self.client_keys = []       # Sec-WebSocket-Key values seen
        self.frames_seen = []       # (fin, opcode, masked, body_len)
        self.messages = []          # reassembled client messages
        self.pong_payloads = []
        self.close_received = threading.Event()
        self._shutdown = threading.Event()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def stop(self):
        self._shutdown.set()
        try:
            self.sock.close()
        except OSError:
            pass

    def _accept_loop(self):
        while not self._shutdown.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                break
            threading.Thread(target=self._serve, args=(conn,),
                              daemon=True).start()

    def _serve(self, conn):
        try:
            self._serve_conn(conn)
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _serve_conn(self, conn):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(4096)
            if not chunk:
                return
            data += chunk
        head, _, rest = data.partition(b"\r\n\r\n")
        key = ""
        for line in head.decode("latin-1").split("\r\n")[1:]:
            if line.lower().startswith("sec-websocket-key:"):
                key = line.split(":", 1)[1].strip()
        self.client_keys.append(key)
        accept = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if not self.good_accept:
            accept = base64.b64encode(b"definitely-not-it").decode("ascii")
        conn.sendall((
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode("ascii"))
        if self.send_ping:
            conn.sendall(self.chrome._encode_frame(0x9, b"srv-ping",
                                                   mask=False))
        reader = _SockReader(conn, rest)
        while True:
            fin, opcode, payload = self._read_frame(reader)
            if opcode == 0x8:                     # close handshake
                self.close_received.set()
                try:
                    conn.sendall(self.chrome._encode_frame(
                        0x8, payload, mask=False))
                except OSError:
                    pass
                return
            if opcode == 0x9:                     # client ping -> pong
                conn.sendall(self.chrome._encode_frame(0xA, payload,
                                                       mask=False))
                continue
            if opcode == 0xA:                     # client pong
                self.pong_payloads.append(payload)
                continue
            parts = [payload]
            while not fin:                        # continuation frames
                fin, opcode, payload = self._read_frame(reader)
                parts.append(payload)
            msg = b"".join(parts)
            self.messages.append(msg)
            if self.echo_fragmented and len(msg) > self.chrome._FRAGMENT_SIZE:
                off = 0
                first = True
                total = len(msg)
                while off < total:
                    chunk = msg[off:off + self.chrome._FRAGMENT_SIZE]
                    off += len(chunk)
                    op = 0x1 if first else 0x0
                    conn.sendall(self.chrome._encode_frame(
                        op, chunk, mask=False, fin=off >= total))
                    first = False
            else:
                conn.sendall(self.chrome._encode_frame(0x1, msg,
                                                       mask=False))

    def _read_frame(self, reader):
        head = reader.read_exact(2)
        b0, b1 = head[0], head[1]
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        ln = b1 & 0x7F
        if ln == 126:
            ln = struct.unpack(">H", reader.read_exact(2))[0]
        elif ln == 127:
            ln = struct.unpack(">Q", reader.read_exact(8))[0]
        mask_key = reader.read_exact(4) if masked else b""
        payload = reader.read_exact(ln)
        if masked:
            payload = bytes(b ^ mask_key[i % 4]
                             for i, b in enumerate(payload))
        self.frames_seen.append((fin, opcode, masked, ln))
        return fin, opcode, payload


class HTTPListingServer:
    """Threaded HTTP server mimicking Chrome's /json endpoints
    (/json/list + /json/version)."""

    def __init__(self, targets):
        self.targets = targets
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/json/list":
                    body = json.dumps(outer.targets).encode("utf-8")
                elif self.path == "/json/version":
                    body = json.dumps({
                        "Browser": "Chrome/125.0.0.0",
                        "webSocketDebuggerUrl": "ws://127.0.0.1:9/x",
                    }).encode("utf-8")
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0),
                                                   Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


class FakeCDPWS:
    """Thread-safe scripted transport for _CDP's reader thread:
    feed() enqueues incoming JSON; recv_text blocks like a socket;
    close() wakes the reader with an error. send_text records outgoing
    commands."""

    def __init__(self, incoming=()):
        self.q = queue.Queue()
        self.sent = []
        self._lock = threading.Lock()
        for msg in incoming:
            self.feed(msg)

    def feed(self, msg):
        self.q.put(msg if isinstance(msg, str) else json.dumps(msg))

    def send_text(self, s):
        with self._lock:
            self.sent.append(s)

    def recv_text(self):
        item = self.q.get()
        if item is None:
            raise EOFError("fake transport closed")
        return item

    def close(self):
        self.q.put(None)


def _threaded_cdp(chrome, incoming=()):
    """A _CDP with a REAL reader thread over a scripted transport."""
    cdp = object.__new__(chrome._CDP)
    cdp.ws = FakeCDPWS(incoming)
    cdp._next_id = 0
    cdp._cmd_timeout = 5
    chrome._CDP._start_reader(cdp)
    return cdp


def _js_router(handlers):
    """Mock chrome._js dispatching on ordered (marker, value) pairs;
    callable values receive the expression."""

    def router(expr, await_promise=False):
        for marker, value in handlers:
            if marker in expr:
                return value(expr) if callable(value) else value
        return None

    return router


# ── Task 1: the WebSocket client vs the real echo server ────────────

def test_ws_handshake_accept_key_and_small_roundtrip(chrome):
    srv = EchoWSServer(chrome)
    try:
        ws = chrome._WS(f"ws://127.0.0.1:{srv.port}/devtools/page/T1")
        try:
            for text in ("hello", "héllo — wörld ✓",
                         json.dumps({"id": 1, "method": "X"})):
                ws.send_text(text)
                assert ws.recv_text() == text
        finally:
            ws.close()
        assert srv.client_keys and len(srv.client_keys[0]) > 0
        assert srv.messages == [b"hello", "héllo — wörld ✓".encode("utf-8"),
                                json.dumps({"id": 1, "method": "X"})
                                .encode("utf-8")]
        # every client frame MUST be masked (RFC 6455 §5.3) — the
        # server verified it by unmasking with the frame's own key
        assert all(masked for _, _, masked, _ in srv.frames_seen)
        # small payloads went out as single FIN frames
        text_frames = [f for f in srv.frames_seen if f[1] == 0x1]
        assert len(text_frames) == 3 and all(f[0] for f in text_frames)
        assert srv.close_received.wait(5)
    finally:
        srv.stop()


def test_ws_handshake_rejects_bad_accept_key(chrome):
    srv = EchoWSServer(chrome, good_accept=False)
    try:
        with pytest.raises(chrome.ChromeError) as excinfo:
            chrome._WS(f"ws://127.0.0.1:{srv.port}/devtools/page/T2")
        assert "bad Sec-WebSocket-Accept" in str(excinfo.value)
    finally:
        srv.stop()


def test_ws_large_payload_fragmented_both_ways(chrome):
    srv = EchoWSServer(chrome, echo_fragmented=True)
    try:
        payload = ("x" * 100 + "é" * 100) * 400      # > 64KB as bytes
        assert len(payload.encode("utf-8")) > 65536
        ws = chrome._WS(f"ws://127.0.0.1:{srv.port}/devtools/page/T3")
        try:
            ws.send_text(payload)                    # client fragments
            assert ws.recv_text() == payload         # reassembles echo
        finally:
            ws.close()
        # the client-side fragmentation actually happened: several
        # frames for one message, continuation opcodes, FIN only on
        # the last, all masked
        msg_frames = [f for f in srv.frames_seen if f[1] in (0x1, 0x0)]
        assert len(msg_frames) >= 4
        assert any(f[1] == 0x0 for f in msg_frames)   # continuations
        assert any(not f[0] for f in msg_frames)      # non-final frags
        assert all(f[2] for f in msg_frames)          # masked
        assert srv.messages == [payload.encode("utf-8")]
    finally:
        srv.stop()


def test_ws_ping_pong_and_close_handshake(chrome):
    srv = EchoWSServer(chrome, send_ping=True)
    try:
        ws = chrome._WS(f"ws://127.0.0.1:{srv.port}/devtools/page/T4")
        try:
            # recv_text must answer the server's pending PING with a
            # PONG carrying the same payload, then return the echo
            ws.send_text("after-ping")
            assert ws.recv_text() == "after-ping"
        finally:
            ws.close()
        assert srv.pong_payloads == [b"srv-ping"]
        assert srv.close_received.wait(5)
    finally:
        srv.stop()


# ── Task 2: CDP reader thread — id correlation, events, timeouts ────

def test_cdp_reader_thread_id_correlation_and_events(chrome):
    cdp = _threaded_cdp(chrome, [
        {"method": "Page.loadEventFired", "params": {}},   # event
        {"method": "Network.requestWillBeSent", "params": {}},
        {"id": 99, "result": "stale"},                     # stale id
        {"id": 1, "result": {"value": 42}},
    ])
    try:
        assert cdp.cmd("Runtime.evaluate", {}) == {"value": 42}
        sent = json.loads(cdp.ws.sent[0])
        assert sent["id"] == 1
        assert sent["method"] == "Runtime.evaluate"
        assert sent["params"] == {}
        # the NEXT command gets id 2 even though a stale 99 passed by
        cdp.ws.feed({"id": 2, "result": {"ok": True}})
        assert cdp.cmd("Browser.getVersion", {}) == {"ok": True}
        assert json.loads(cdp.ws.sent[1])["id"] == 2
    finally:
        cdp.close()


def test_cdp_reader_thread_error_response_raises(chrome):
    cdp = _threaded_cdp(chrome, [{"id": 1, "error": {"message": "boom"}}])
    try:
        with pytest.raises(chrome.ChromeError) as excinfo:
            cdp.cmd("Target.createTarget", {"url": "about:blank"})
        assert "boom" in str(excinfo.value)
    finally:
        cdp.close()


def test_cdp_cmd_timeout_kills_the_connection(chrome):
    cdp = _threaded_cdp(chrome, [])          # nobody ever answers
    cdp._cmd_timeout = 0.5
    try:
        t0 = time.time()
        with pytest.raises(chrome.ChromeError) as excinfo:
            cdp.cmd("Page.navigate", {"url": "http://x.test"})
        assert "timed out" in str(excinfo.value)
        assert time.time() - t0 < 5
    finally:
        cdp.close()


def test_cdp_reader_survives_a_crashing_event_handler(chrome, monkeypatch):
    """A crashing event handler must NEVER kill the reader thread."""

    def boom(msg):
        raise RuntimeError("handler bug")

    monkeypatch.setattr(chrome, "_on_cdp_event", boom)
    cdp = _threaded_cdp(chrome, [
        {"method": "Browser.downloadWillBegin", "params": {"guid": "x"}},
        {"id": 1, "result": {"still": "alive"}},
    ])
    try:
        assert cdp.cmd("Runtime.evaluate", {}) == {"still": "alive"}
    finally:
        cdp.close()


def test_cdp_over_real_socket_with_reader_and_fragmentation(chrome):
    """The full production path: a real _CDP (handshake + daemon reader
    thread) against the real echo server. The echo of a command carries
    the same id, so cmd() resolves it; a >64KB command exercises
    send-side fragmentation over a real socket."""
    srv = EchoWSServer(chrome)
    try:
        cdp = chrome._CDP(f"ws://127.0.0.1:{srv.port}/devtools/page/REAL")
        try:
            assert cdp._replies is not None     # reader thread is live
            assert cdp.cmd("Browser.getVersion", {}) is None
            assert cdp.cmd("Runtime.evaluate",
                           {"expression": "x" * 70000}) is None
            deadline = time.time() + 5
            while time.time() < deadline:
                if any(len(m) > 70000 for m in srv.messages):
                    break
                time.sleep(0.05)
            assert any(len(m) > 70000 for m in srv.messages)
        finally:
            cdp.close()
        assert srv.close_received.wait(5)
    finally:
        srv.stop()


# ── Task 3: attach to a mock /json HTTP listing ──────────────────────

def test_attach_to_json_listing_picks_first_page_target(chrome, monkeypatch):
    ws_srv = EchoWSServer(chrome)
    http_srv = HTTPListingServer([
        {"id": "AAA", "type": "page", "title": "First",
         "url": "https://one.test",
         "webSocketDebuggerUrl":
             f"ws://127.0.0.1:{ws_srv.port}/devtools/page/AAA"},
        {"id": "BBB", "type": "service_worker", "title": "sw", "url": ""},
        {"id": "CCC", "type": "page", "title": "Second",
         "url": "https://two.test",
         "webSocketDebuggerUrl":
             f"ws://127.0.0.1:{ws_srv.port}/devtools/page/CCC"},
    ])
    monkeypatch.setattr(chrome, "_DL_BEHAVIOR_DONE", False)
    try:
        monkeypatch.setattr(chrome, "_default_port", lambda: http_srv.port)
        conn = chrome._connect()
        assert conn is chrome._CONN
        assert chrome._TARGET_ID == "AAA"      # FIRST page target
        # the connect also armed download tracking over the WS — the
        # echo server saw the Browser.setDownloadBehavior command
        deadline = time.time() + 5
        while time.time() < deadline:
            if any(b"Browser.setDownloadBehavior" in m for m in ws_srv.messages):
                break
            time.sleep(0.05)
        assert any(b"Browser.setDownloadBehavior" in m
                   for m in ws_srv.messages)
    finally:
        chrome._close_conn()
        http_srv.stop()
        ws_srv.stop()


# ── Task 4: launch arg construction (isolation flags) ─────────────────

def test_chrome_launch_argv_isolation_flags_and_ownership(chrome,
                                                           monkeypatch,
                                                           capsys):
    monkeypatch.setattr(chrome, "_print_status_body", lambda: None)
    monkeypatch.setattr(chrome, "_print_real_session_hint", lambda: None)
    monkeypatch.setattr(chrome, "_AUTOMATION_OWNED", False)

    def raise_err(*a, **k):
        raise chrome.ChromeError("not connected")

    monkeypatch.setattr(chrome, "_connect", raise_err)
    monkeypatch.setattr(chrome, "_chrome_running", lambda: False)
    captured = {}

    def fake_spawn(argv):
        captured["argv"] = argv
        return type("P", (), {"pid": 31, "poll": lambda self: None})()

    monkeypatch.setattr(chrome, "_spawn_chrome", fake_spawn)
    monkeypatch.setattr(chrome, "_wait_attach", lambda proc=None, **k: True)
    assert chrome._chrome_start("") is None
    argv = captured["argv"]
    # the spec'd launch shape: debug port + DEDICATED profile + own
    # window — never the operator's default profile
    assert "--remote-debugging-port=9222" in argv
    assert "--remote-allow-origins=*" in argv
    assert "--user-data-dir=" + chrome.AUTOMATION_USER_DATA in argv
    assert "--new-window" in argv
    assert not any(a.startswith("--headless") for a in argv)
    # we launched the automation window: its tabs are ours to close
    assert chrome._AUTOMATION_OWNED is True
    capsys.readouterr()


# ── Task 5: indexed page state (elements + click/type/describe N) ────

_ITEMS = [
    {"idx": 1, "tag": "a", "text": "Home", "role": "", "type": "",
     "value": "", "id": "", "name": "", "href": "https://x.test/"},
    {"idx": 2, "tag": "input", "text": "", "role": "", "type": "text",
     "value": "", "id": "q", "name": "q", "href": ""},
    {"idx": 3, "tag": "select", "text": "", "role": "", "type": "",
     "value": "", "id": "", "name": "country", "href": ""},
]


def test_chrome_elements_builds_numbered_table(chrome, capsys, monkeypatch):
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    monkeypatch.setattr(chrome, "_js", _js_router([
        (chrome._ELEMENTS_COLLECTOR_JS, ["https://page.test", _ITEMS]),
    ]))
    assert chrome._chrome_elements("") is None
    out = capsys.readouterr().out
    assert "3 interactive element(s)" in out
    assert "1. <a> Home" in out
    assert "2. <input[text]>" in out
    assert "3. <select>" in out
    assert "take the index" in out
    # the table is now session state for click/type/describe N
    assert chrome._ELEMENT_INDEX["items"] == _ITEMS
    assert chrome._ELEMENT_INDEX["url"] == "https://page.test"


def test_chrome_elements_filter_narrows(chrome, capsys, monkeypatch):
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    monkeypatch.setattr(chrome, "_js", _js_router([
        (chrome._ELEMENTS_COLLECTOR_JS, ["https://page.test", _ITEMS]),
    ]))
    assert chrome._chrome_elements("select") is None
    out = capsys.readouterr().out
    assert "1 of 3 match the filter" in out
    assert "<select>" in out
    assert "<a> Home" not in out


def test_chrome_click_by_index_dispatches_mouse_at_coords(chrome, capsys,
                                                           monkeypatch):
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    monkeypatch.setattr(chrome, "_ELEMENT_INDEX",
                        {"url": "u", "items": _ITEMS})
    monkeypatch.setattr(chrome, "_js", _js_router([
        ("scrollIntoView", [100.0, 200.0]),      # coords resolution
    ]))
    monkeypatch.setattr(chrome, "_page_title", lambda: "After")
    monkeypatch.setattr(chrome, "_page_url", lambda: "https://after.test")
    calls = []

    def fake_call(method, params=None):
        calls.append((method, params))
        return {}

    monkeypatch.setattr(chrome, "_call", fake_call)
    assert chrome._chrome_click("2") is None
    mice = [p for m, p in calls if m == "Input.dispatchMouseEvent"]
    assert len(mice) == 3                       # moved, pressed, released
    assert mice[0]["type"] == "mouseMoved"
    assert {"type": "mousePressed", "x": 100.0, "y": 200.0,
            "button": "left", "clickCount": 1} in mice
    assert {"type": "mouseReleased", "x": 100.0, "y": 200.0,
            "button": "left", "clickCount": 1} in mice
    out = capsys.readouterr().out
    assert "clicked element 2" in out
    assert "<input>" in out


def test_chrome_click_index_out_of_range_is_honest(chrome, capsys,
                                                   monkeypatch):
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    monkeypatch.setattr(chrome, "_ELEMENT_INDEX",
                        {"url": "u", "items": _ITEMS})
    calls = []
    monkeypatch.setattr(chrome, "_call",
                        lambda method, params=None: calls.append(
                            (method, params)) or {})
    assert chrome._chrome_click("9") is None
    assert "out of range" in capsys.readouterr().out
    assert not calls


def test_chrome_type_by_index_inserts_text(chrome, capsys, monkeypatch):
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    monkeypatch.setattr(chrome, "_ELEMENT_INDEX",
                        {"url": "u", "items": _ITEMS})
    monkeypatch.setattr(chrome, "_js", _js_router([
        ("el.focus()", True),                    # focus + clear
        ("value !== undefined", "typed!"),       # value read-back
    ]))
    calls = []
    monkeypatch.setattr(chrome, "_call",
                         lambda method, params=None: calls.append(
                             (method, params)) or {})
    assert chrome._chrome_type("2 hello world") is None
    assert ("Input.insertText", {"text": "hello world"}) in calls
    out = capsys.readouterr().out
    assert "typed into element 2" in out
    assert "typed!" in out


def test_chrome_describe_by_index(chrome, capsys, monkeypatch):
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    info = {"tag": "input", "id": "q", "text": "", "value": "abc",
            "attrs": {"id": "q", "name": "q", "type": "text"},
            "rect": [10, 20, 200, 30],
            "html": '<input id="q" name="q" type="text">'}
    monkeypatch.setattr(chrome, "_js", _js_router([
        ("outerHTML", info),
    ]))
    assert chrome._chrome_describe("2") is None
    out = capsys.readouterr().out
    assert "element 2 — <input>" in out
    assert "value: abc" in out
    assert "x=10 y=20 w=200 h=30" in out
    assert 'type=text' in out
    assert '<input id="q"' in out


# ── Task 6: dropdowns (options/select by index) ──────────────────────

_OPTS = [
    {"text": "Red", "value": "r", "selected": False},
    {"text": "Blue", "value": "b", "selected": True},
    {"text": "Green", "value": "g", "selected": False},
]


def test_chrome_options_lists_option_states(chrome, capsys, monkeypatch):
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    monkeypatch.setattr(chrome, "_js", _js_router([
        ("el.options.length", _OPTS),
    ]))
    assert chrome._chrome_options("3") is None
    out = capsys.readouterr().out
    assert "3 option(s) for element 3" in out
    assert "* 2. Blue" in out
    assert "[value: r]" in out


def test_chrome_select_by_index_fires_change_events(chrome, capsys,
                                                     monkeypatch):
    captured = []
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)

    def select_script(expr):
        captured.append(expr)
        return "Blue"

    monkeypatch.setattr(chrome, "_js", _js_router([
        ("hit.text", select_script),
    ]))
    assert chrome._chrome_select("3 Blue") is None
    assert captured, "the select script must run"
    assert "new Event('change'" in captured[0]
    assert "new Event('input'" in captured[0]
    out = capsys.readouterr().out
    assert "selected element 3 -> Blue" in out


def test_chrome_select_no_match_is_honest(chrome, capsys, monkeypatch):
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    monkeypatch.setattr(chrome, "_js", _js_router([
        ("hit.text", {"error": "no-match"}),
    ]))
    assert chrome._chrome_select("3 Purple") is None
    out = capsys.readouterr().out
    assert "no option of element 3 matches" in out
    assert "/chrome options 3" in out


def test_chrome_options_on_non_select_is_honest(chrome, capsys,
                                                 monkeypatch):
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    monkeypatch.setattr(chrome, "_js", _js_router([
        ("el.options.length", {"error": "not-select", "tag": "div"}),
    ]))
    assert chrome._chrome_options("1") is None
    assert "is a <div>" in capsys.readouterr().out


# ── Task 7: findtext ─────────────────────────────────────────────────

def test_chrome_findtext_scrolls_to_match_and_reports(chrome, capsys,
                                                      monkeypatch):
    captured = []
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)

    def find_script(expr):
        captured.append(expr)
        return {"count": 3, "text": "Welcome to the machine"}

    monkeypatch.setattr(chrome, "_js", _js_router([
        ("matches.sort", find_script),
    ]))
    assert chrome._chrome_findtext("Welcome") is None
    assert captured and "scrollIntoView" in captured[0]
    out = capsys.readouterr().out
    assert "3 match(es) for 'Welcome'" in out
    assert "scrolled to the first" in out
    assert "Welcome to the machine" in out


def test_chrome_findtext_not_found_is_honest(chrome, capsys, monkeypatch):
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    monkeypatch.setattr(chrome, "_js", _js_router([
        ("matches.sort", None),
    ]))
    assert chrome._chrome_findtext("absent-needle") is None
    assert "not found" in capsys.readouterr().out


# ── Task 8: back/refresh via the navigation history ──────────────────

def test_chrome_back_walks_navigation_history(chrome, capsys,
                                              monkeypatch):
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    monkeypatch.setattr(chrome, "_wait_load", lambda *a, **k: None)
    monkeypatch.setattr(chrome, "_page_url", lambda: "https://a.test/")
    monkeypatch.setattr(chrome, "_page_title", lambda: "A")
    calls = []

    def fake_call(method, params=None):
        calls.append((method, params))
        if method == "Page.getNavigationHistory":
            return {"entries": [{"entryId": 0, "url": "https://a.test/"},
                                {"entryId": 5, "url": "https://b.test/"}],
                    "currentIndex": 1}
        return {}

    monkeypatch.setattr(chrome, "_call", fake_call)
    assert chrome._chrome_back("") is None
    assert ("Page.getNavigationHistory", {}) in calls
    assert ("Page.navigateToHistoryEntry", {"entryId": 0}) in calls
    out = capsys.readouterr().out
    assert "back to entry 0 of 2" in out


def test_chrome_back_at_first_page_is_honest(chrome, capsys,
                                             monkeypatch):
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    monkeypatch.setattr(chrome, "_wait_load", lambda *a, **k: None)
    calls = []
    monkeypatch.setattr(chrome, "_call", lambda method, params=None:
                        calls.append((method, params))
                        or {"entries": [{"entryId": 0}],
                            "currentIndex": 0})
    assert chrome._chrome_back("") is None
    assert not any(m == "Page.navigateToHistoryEntry" for m, _ in calls)
    assert "no back history" in capsys.readouterr().out


def test_chrome_refresh_uses_page_reload(chrome, capsys, monkeypatch):
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    monkeypatch.setattr(chrome, "_wait_load", lambda *a, **k: None)
    monkeypatch.setattr(chrome, "_page_url", lambda: "https://a.test/")
    monkeypatch.setattr(chrome, "_page_title", lambda: "A")
    calls = []
    monkeypatch.setattr(chrome, "_call",
                        lambda method, params=None: calls.append(
                            (method, params)) or {})
    assert chrome._chrome_reload("") is None
    assert ("Page.reload", {}) in calls
    assert "reloaded — https://a.test/" in capsys.readouterr().out


# ── Task 9: tabs — new/switch/close with the safety guard ───────────

_TARGETS = [
    {"id": "AAA", "type": "page", "title": "Ours", "url": "https://one.test",
     "webSocketDebuggerUrl": "ws://127.0.0.1:9/devtools/page/AAA"},
    {"id": "BBB", "type": "page", "title": "Yours", "url": "https://two.test",
     "webSocketDebuggerUrl": "ws://127.0.0.1:9/devtools/page/BBB"},
]


def _tab_mocks(chrome, monkeypatch, calls):
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    monkeypatch.setattr(chrome, "_http_get_json",
                        lambda path, timeout=8: _TARGETS)
    monkeypatch.setattr(chrome, "_close_conn", lambda: None)
    connected = []
    monkeypatch.setattr(chrome, "_connect",
                        lambda tid=None: connected.append(tid) or None)
    monkeypatch.setattr(chrome, "_page_title", lambda: "Next")
    monkeypatch.setattr(chrome, "_page_url", lambda: "https://next.test")
    monkeypatch.setattr(chrome, "_call",
                        lambda method, params=None: calls.append(
                            (method, params))
                        or ({"targetId": "NEW1"}
                            if method == "Target.createTarget" else {}))
    return connected


def test_chrome_tab_new_creates_our_target(chrome, capsys, monkeypatch):
    calls = []
    connected = _tab_mocks(chrome, monkeypatch, calls)
    monkeypatch.setattr(chrome, "_OUR_TARGETS", set())
    monkeypatch.setattr(chrome, "_wait_load", lambda *a, **k: None)
    assert chrome._chrome_tab("new https://example.com") is None
    assert ("Target.createTarget",
            {"url": "https://example.com"}) in calls
    assert "NEW1" in chrome._OUR_TARGETS      # tracked as OURS
    assert connected == ["NEW1"]              # connection moved to it
    out = capsys.readouterr().out
    assert "new tab NEW1" in out


def test_chrome_tab_close_refuses_foreign_tabs(chrome, capsys,
                                               monkeypatch):
    calls = []
    _tab_mocks(chrome, monkeypatch, calls)
    monkeypatch.setattr(chrome, "_OUR_TARGETS", set())   # none ours
    monkeypatch.setattr(chrome, "_AUTOMATION_OWNED", False)
    assert chrome._chrome_tab_close("2") is None       # 'Yours' (BBB)
    assert not any(m == "Target.closeTarget" for m, _ in calls)
    out = capsys.readouterr().out
    assert "refusing to close tab 2" in out
    assert "--force" in out


def test_chrome_tab_close_allows_ours_and_force(chrome, capsys,
                                                monkeypatch):
    calls = []
    _tab_mocks(chrome, monkeypatch, calls)
    monkeypatch.setattr(chrome, "_OUR_TARGETS", {"AAA"})
    monkeypatch.setattr(chrome, "_AUTOMATION_OWNED", False)
    # ours (AAA, automation-created): closes without --force
    assert chrome._chrome_tab_close("1") is None
    assert ("Target.closeTarget", {"targetId": "AAA"}) in calls
    assert "closed tab 1" in capsys.readouterr().out
    # foreign (BBB) WITH the explicit --force opt-in: closes too
    calls.clear()
    assert chrome._chrome_tab_close("2 --force") is None
    assert ("Target.closeTarget", {"targetId": "BBB"}) in calls
    assert "closed tab 2" in capsys.readouterr().out


def test_chrome_tab_close_allows_any_tab_in_automation_window(chrome,
                                                               capsys,
                                                               monkeypatch):
    calls = []
    _tab_mocks(chrome, monkeypatch, calls)
    monkeypatch.setattr(chrome, "_OUR_TARGETS", set())
    monkeypatch.setattr(chrome, "_AUTOMATION_OWNED", True)
    assert chrome._chrome_tab_close("2") is None
    assert ("Target.closeTarget", {"targetId": "BBB"}) in calls


def test_chrome_tabs_marks_automation_tabs(chrome, capsys, monkeypatch):
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    monkeypatch.setattr(chrome, "_http_get_json",
                        lambda path, timeout=8: _TARGETS)
    monkeypatch.setattr(chrome, "_TARGET_ID", "AAA")
    monkeypatch.setattr(chrome, "_OUR_TARGETS", {"AAA"})
    monkeypatch.setattr(chrome, "_AUTOMATION_OWNED", False)
    assert chrome._chrome_tabs("") is None
    out = capsys.readouterr().out
    assert "2 tab(s)" in out
    assert "*+1." in out          # current AND automation-created
    assert " 2." in out           # foreign tab: no + marker


def test_chrome_status_reports_browser_version(chrome, capsys,
                                               monkeypatch):
    monkeypatch.setattr(chrome, "_CONN", object())
    monkeypatch.setattr(chrome, "_TARGET_ID", "T1")
    monkeypatch.setattr(chrome, "_print_status_body", lambda: None)
    monkeypatch.setattr(chrome, "_call", lambda method, params=None:
                        {"product": "Chrome/125.0.6778.85"})
    assert chrome._chrome_status("") is None
    out = capsys.readouterr().out
    assert "connected" in out
    assert "Chrome/125.0.6778.85" in out


# ── Task 10: download tracking (fake event stream) ───────────────────

def test_download_events_tracked_and_listed(chrome, capsys, monkeypatch):
    monkeypatch.setattr(chrome, "_DOWNLOADS", {})
    cdp = _threaded_cdp(chrome, [
        {"method": "Browser.downloadWillBegin", "params": {
            "guid": "guid-1234", "suggestedFilename": "report.pdf",
            "url": "https://x.test/report.pdf"}},
        {"method": "Browser.downloadProgress", "params": {
            "guid": "guid-1234", "totalBytes": 2048,
            "receivedBytes": 1024, "state": "inprogress"}},
        {"id": 1, "result": {}},
    ])
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    try:
        deadline = time.time() + 5
        while time.time() < deadline:
            entry = chrome._DOWNLOADS.get("guid-1234")
            if entry and entry.get("received") == 1024:
                break
            time.sleep(0.05)
        entry = chrome._DOWNLOADS["guid-1234"]
        assert entry["filename"] == "report.pdf"
        assert entry["url"] == "https://x.test/report.pdf"
        assert entry["total"] == 2048
        assert entry["state"] == "inprogress"
        assert chrome._chrome_downloads("") is None
        out = capsys.readouterr().out
        assert "report.pdf" in out
        assert "1024/2048 bytes" in out
        assert "https://x.test/report.pdf" in out
        assert "guid-12" in out
    finally:
        cdp.close()


def test_download_events_update_to_completed(chrome, monkeypatch):
    monkeypatch.setattr(chrome, "_DOWNLOADS", {})
    chrome._on_cdp_event({"method": "Browser.downloadWillBegin",
                          "params": {"guid": "g1",
                                     "suggestedFilename": "a.zip",
                                     "url": "https://x/a.zip"}})
    chrome._on_cdp_event({"method": "Browser.downloadProgress",
                         "params": {"guid": "g1", "receivedBytes": 10,
                                    "totalBytes": 10,
                                    "state": "completed"}})
    entry = chrome._DOWNLOADS["g1"]
    assert entry["state"] == "completed"
    assert entry["received"] == 10


def test_download_events_accept_legacy_page_names(chrome, monkeypatch):
    """Chrome moved the events between domains — both shapes must work."""
    monkeypatch.setattr(chrome, "_DOWNLOADS", {})
    chrome._on_cdp_event({"method": "Page.downloadWillBegin",
                          "params": {"guid": "g2",
                                     "suggestedFilename": "old.pdf"}})
    chrome._on_cdp_event({"method": "Page.downloadProgress",
                          "params": {"guid": "g2", "receivedBytes": 5,
                                     "state": "completed"}})
    d = chrome._DOWNLOADS["g2"]
    assert d["filename"] == "old.pdf"
    assert d["state"] == "completed"


def test_download_table_is_capped(chrome, monkeypatch):
    monkeypatch.setattr(chrome, "_DOWNLOADS", {})
    for i in range(120):
        chrome._on_cdp_event({"method": "Browser.downloadWillBegin",
                              "params": {"guid": f"g{i}",
                                         "suggestedFilename": f"f{i}"}})
    assert len(chrome._DOWNLOADS) <= chrome._MAX_DOWNLOADS


def test_chrome_downloads_empty_is_honest(chrome, capsys, monkeypatch):
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    monkeypatch.setattr(chrome, "_DOWNLOADS", {})
    assert chrome._chrome_downloads("") is None
    out = capsys.readouterr().out
    assert "no downloads tracked yet" in out
    assert chrome.DOWNLOAD_DIR in out


# ── Task 11: /chrome clip ────────────────────────────────────────────

def test_chrome_clip_set_and_get(chrome, capsys, monkeypatch):
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    seen = []

    def fake_js(expr, await_promise=False):
        seen.append((expr, await_promise))
        if "writeText" in expr:
            return None
        if "readText" in expr:
            return "copied text"
        if "location.origin" in expr:
            return "https://page.test"
        return None

    monkeypatch.setattr(chrome, "_js", fake_js)
    perms = []
    monkeypatch.setattr(chrome, "_call",
                        lambda method, params=None: perms.append(
                            (method, params)) or {})
    assert chrome._chrome_clip("set hello clipboard") is None
    assert ("Browser.grantPermissions", {
        "permissions": chrome._CLIP_PERMS,
        "origin": "https://page.test"}) in perms
    write = [e for e, ap in seen if "writeText" in e]
    assert write and "hello clipboard" in write[0]
    assert all(ap for e, ap in seen if "Text" in e)  # awaited promises
    assert "clipboard set (15 chars)" in capsys.readouterr().out
    assert chrome._chrome_clip("get") is None
    assert "copied text" in capsys.readouterr().out


def test_chrome_clip_degrades_honestly(chrome, capsys, monkeypatch):
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)

    def boom(expr, await_promise=False):
        if "readText" in expr:
            raise chrome.ChromeError("NotAllowedError")
        if "location.origin" in expr:
            return ""
        return None

    monkeypatch.setattr(chrome, "_js", boom)
    monkeypatch.setattr(chrome, "_call", lambda method, params=None: {})
    assert chrome._chrome_clip("get") is None
    out = capsys.readouterr().out
    assert "clipboard read failed" in out
    assert "security model" in out


# ── Task 12: /fox additions ──────────────────────────────────────────

def test_fox_automation_prefs_bundle_at_profile_creation(fox, tmp_path,
                                                          monkeypatch):
    dl = tmp_path / "downloads"
    monkeypatch.setattr(fox, "FOX_DOWNLOAD_DIR", str(dl))
    prof = tmp_path / "profile"
    fox._write_automation_prefs(str(prof), 2829)
    text = (prof / "user.js").read_text(encoding="utf-8")
    assert 'user_pref("marionette.port", 2829);' in text
    assert ('user_pref("browser.download.dir", '
            + json.dumps(str(dl)) + ');') in text
    assert 'user_pref("browser.download.folderList", 2);' in text
    assert 'user_pref("browser.download.useDownloadDir", true);' in text
    assert ('user_pref("browser.download.always_ask_before_handling_new_'
            'types", false);') in text
    assert 'user_pref("dom.events.testing.asyncClipboard", true);' in text
    assert ('user_pref("dom.events.asyncClipboard.clipboardData", '
            'true);') in text
    # idempotent rewrite: stale lines replaced, never duplicated
    fox._write_automation_prefs(str(prof), 2830)
    text = (prof / "user.js").read_text(encoding="utf-8")
    assert 'user_pref("marionette.port", 2830);' in text
    assert text.count("marionette.port") == 1
    assert text.count("browser.download.dir") == 1
    # an unrelated pre-existing pref survives the rewrite
    userjs = prof / "user.js"
    userjs.write_text(
        'user_pref("browser.shell.checkDefaultBrowser", false);\n'
        'user_pref("marionette.port", 9999);\n', encoding="utf-8")
    fox._write_automation_prefs(str(prof), 2828)
    text = userjs.read_text(encoding="utf-8")
    assert 'user_pref("marionette.port", 2828);' in text
    assert "9999" not in text
    assert "checkDefaultBrowser" in text


def test_fox_downloads_poll_listing(fox, tmp_path, capsys, monkeypatch):
    dl = tmp_path / "dl"
    dl.mkdir()
    (dl / "report.pdf").write_bytes(b"x" * 1234)
    (dl / "data.csv").write_bytes(b"y" * 57)
    (dl / "partial.bin.part").write_bytes(b"z" * 9)
    os.utime(dl / "report.pdf", (1000000000, 1000000000))
    os.utime(dl / "data.csv", (1000000200, 1000000200))
    os.utime(dl / "partial.bin.part", (1000000300, 1000000300))
    monkeypatch.setattr(fox, "FOX_DOWNLOAD_DIR", str(dl))
    monkeypatch.setattr(fox, "_require_conn", lambda: None)
    assert fox._fox_downloads("") is None
    out = capsys.readouterr().out
    assert "report.pdf" in out and "data.csv" in out
    assert "1,234" in out                       # size, grouped
    assert "still downloading" in out           # .part is honest
    assert "poll" in out.lower()   # documents the difference vs CDP
    # newest first
    assert out.index("partial.bin.part") < out.index("data.csv")
    assert out.index("data.csv") < out.index("report.pdf")


def test_fox_downloads_empty_is_honest(fox, tmp_path, capsys,
                                        monkeypatch):
    dl = tmp_path / "empty"
    dl.mkdir()
    monkeypatch.setattr(fox, "FOX_DOWNLOAD_DIR", str(dl))
    monkeypatch.setattr(fox, "_require_conn", lambda: None)
    assert fox._fox_downloads("") is None
    assert "no files yet" in capsys.readouterr().out


_FOX_ITEMS = [
    {"idx": 1, "tag": "a", "text": "Home", "role": "", "type": "",
     "value": "", "id": "", "name": "", "href": "https://x.test/"},
    {"idx": 2, "tag": "input", "text": "", "role": "", "type": "search",
     "value": "", "id": "q", "name": "q", "href": ""},
]


def test_fox_elements_and_click_by_index(fox, capsys, monkeypatch):
    monkeypatch.setattr(fox, "_require_conn", lambda: None)

    def fake_js(script, args=None):
        if script == fox._FOX_ELEMENTS_JS:
            return ["https://page.test", _FOX_ITEMS]
        return None

    monkeypatch.setattr(fox, "_js", fake_js)
    assert fox._fox_elements("") is None
    out = capsys.readouterr().out
    assert "2 interactive element(s)" in out
    assert "1. <a> Home" in out
    assert "2. <input[search]>" in out
    assert fox._FOX_ELEMENT_INDEX["items"] == _FOX_ITEMS
    # click by index: FindElement on the data attribute -> ElementClick
    calls = []

    def fake_call(name, params=None):
        calls.append((name, params))
        if name == "WebDriver:FindElement":
            return {fox.W3C_ELEM_KEY: "uuid-9"}
        return None

    monkeypatch.setattr(fox, "_call", fake_call)
    monkeypatch.setattr(fox, "_page_title", lambda: "After")
    monkeypatch.setattr(fox, "_page_url", lambda: "https://after.test")
    assert fox._fox_click("2") is None
    assert ("WebDriver:ElementClick", {"id": "uuid-9"}) in calls
    find = [p for n, p in calls if n == "WebDriver:FindElement"][0]
    assert find["using"] == "css selector"
    assert find["value"] == '[data-prism32-idx="2"]'
    out = capsys.readouterr().out
    assert "clicked element 2" in out


def test_fox_type_by_index_clears_then_sends_keys(fox, capsys,
                                                  monkeypatch):
    monkeypatch.setattr(fox, "_require_conn", lambda: None)
    monkeypatch.setattr(fox, "_FOX_ELEMENT_INDEX",
                        {"url": "u", "items": _FOX_ITEMS})
    calls = []

    def fake_call(name, params=None):
        calls.append((name, params))
        if name == "WebDriver:FindElement":
            return {fox.W3C_ELEM_KEY: "uuid-2"}
        return None

    monkeypatch.setattr(fox, "_call", fake_call)

    def fake_js(script, args=None):
        if "value !== undefined" in script:
            return "typed!"
        return None

    monkeypatch.setattr(fox, "_js", fake_js)
    assert fox._fox_type("2 hello fox") is None
    assert ("WebDriver:ElementClear", {"id": "uuid-2"}) in calls
    assert ("WebDriver:ElementSendKeys",
            {"id": "uuid-2", "text": "hello fox"}) in calls
    out = capsys.readouterr().out
    assert "typed into element 2" in out
    assert "typed!" in out


def test_fox_describe_by_index(fox, capsys, monkeypatch):
    monkeypatch.setattr(fox, "_require_conn", lambda: None)
    info = {"tag": "a", "id": "home", "text": "Home page",
            "value": None, "attrs": {"href": "/"},
            "rect": [0, 0, 80, 20], "html": '<a id="home" href="/">'}
    captured = []

    def fake_js(script, args=None):
        if "outerHTML" in script:
            captured.append((script, args))
            return info
        return None

    monkeypatch.setattr(fox, "_js", fake_js)
    assert fox._fox_describe("1") is None
    assert captured and captured[0][1] == ["1"]
    out = capsys.readouterr().out
    assert "element 1 — <a>" in out
    assert "Home page" in out
    assert "href=/" in out


def test_fox_options_and_select_by_index(fox, capsys, monkeypatch):
    monkeypatch.setattr(fox, "_require_conn", lambda: None)
    captured = []

    def fake_js(script, args=None):
        captured.append((script, args))
        if "hit.text" in script:          # the SELECT script (check first:
            return "Blue"                 # it also mentions options.length)
        if "el.options.length" in script:
            return [{"text": "Red", "value": "r", "selected": False},
                    {"text": "Blue", "value": "b", "selected": True}]
        return None

    monkeypatch.setattr(fox, "_js", fake_js)
    assert fox._fox_options("2") is None
    out = capsys.readouterr().out
    assert "2 option(s) for element 2" in out
    assert "* 2. Blue" in out
    assert "set one with: /fox select 2" in out
    assert fox._fox_select("2 Blue") is None
    selects = [(s, a) for s, a in captured if "hit.text" in s]
    assert selects and selects[0][1] == ["2", "Blue"]
    assert any("new Event('change'" in s for s, _ in selects)
    assert any("new Event('input'" in s for s, _ in selects)
    assert "selected element 2 -> Blue" in capsys.readouterr().out


def test_fox_options_on_non_select_is_honest(fox, capsys, monkeypatch):
    monkeypatch.setattr(fox, "_require_conn", lambda: None)
    monkeypatch.setattr(fox, "_js",
                        lambda script, args=None: {"error": "not-select",
                                                   "tag": "button"})
    assert fox._fox_options("1") is None
    assert "is a <button>" in capsys.readouterr().out


def test_fox_clip_get_and_set(fox, capsys, monkeypatch):
    monkeypatch.setattr(fox, "_require_conn", lambda: None)
    captured = []

    def fake_js(script, args=None):
        captured.append((script, args))
        if "readText" in script:
            return "copied text"
        return None

    monkeypatch.setattr(fox, "_js", fake_js)
    assert fox._fox_clip("get") is None
    assert "copied text" in capsys.readouterr().out
    assert fox._fox_clip("set hello clipboard") is None
    writes = [(s, a) for s, a in captured if "writeText" in s]
    assert writes and writes[0][1] == ["hello clipboard"]
    assert "clipboard set (15 chars)" in capsys.readouterr().out


def test_fox_clip_get_degrades_honestly(fox, capsys, monkeypatch):
    monkeypatch.setattr(fox, "_require_conn", lambda: None)

    def boom(script, args=None):
        raise fox.MarionetteError(
            "NotAllowedError: readPermissionDenied")

    monkeypatch.setattr(fox, "_js", boom)
    assert fox._fox_clip("get") is None
    out = capsys.readouterr().out
    assert "clipboard read refused" in out
    assert "asyncClipboard" in out       # honest pref explanation


# ── Task 13: subcommand surface + Python 3.7 syntax ──────────────────

def test_new_subcommands_wired(chrome, fox):
    for name in ("elements", "describe", "options", "select",
                 "downloads", "clip"):
        assert name in chrome._SUBCOMMANDS, f"/chrome {name} missing"
        assert name in fox._SUBCOMMANDS, f"/fox {name} missing"
    assert "findtext" in chrome._SUBCOMMANDS
    assert "refresh" in chrome._SUBCOMMANDS


def test_plugins_are_py37_syntax_clean():
    """No walrus (:=, 3.8), positional-only markers (3.8), match
    statements (3.10), or f-string '=' debug specifiers (3.8)."""
    for name in ("chrome_browser.py", "firefox_browser.py"):
        path = os.path.join(PLUGIN_DIR, name)
        with open(path, encoding="utf-8") as fh:
            src = fh.read()
        tree = ast.parse(src)
        bad = []
        for node in ast.walk(tree):
            if isinstance(node, ast.NamedExpr):
                bad.append(("walrus", node.lineno))
            if isinstance(node, getattr(ast, "PosOnlyArgs", ())):
                bad.append(("positional-only", getattr(node, "lineno", 0)))
            if isinstance(node, getattr(ast, "Match", ())):
                bad.append(("match", getattr(node, "lineno", 0)))
        assert not bad, f"{name} uses Python 3.8+ syntax: {bad}"
        assert not re.search(r"\{[a-zA-Z_][a-zA-Z0-9_.\[\]'\"]*=\}",
                             src), f"{name} uses an f-string '=' specifier"
