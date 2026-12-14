"""Hermetic unit tests for the browser-control plugins.

Story: unified browser control — plugins/chrome_browser.py (CDP over
WebSocket), plugins/firefox_browser.py (/browser dispatch + the
'Which browser to control?' enable prompt).

Nothing here touches a real browser: WebSocket framing and CDP
request/response matching are exercised through fake sockets, and the
command dispatchers through stub modules.  Handlers must PRINT results
and return None (Prism32 dispatch_capture contract).
"""
import importlib.util
import io
import json
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN_DIR = os.path.join(ROOT, "plugins")


def _load(name):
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


class FakeSock:
    """Byte-pipe stand-in for a socket: scripted recv queue, captures
    sendall.  recv() returning b'' mimics EOF."""

    def __init__(self, incoming=b""):
        self.incoming = bytearray(incoming)
        self.sent = bytearray()
        self.timeout = None

    def recv(self, n):
        if not self.incoming:
            return b""
        chunk = bytes(self.incoming[:n])
        del self.incoming[:n]
        return chunk

    def sendall(self, data):
        self.sent += data

    def settimeout(self, t):
        self.timeout = t

    def close(self):
        pass


class FakeWS:
    """Scripted CDP transport: queue of incoming JSON strings, captures
    outgoing JSON strings."""

    def __init__(self, incoming):
        self.incoming = list(incoming)
        self.sent = []

    def send_text(self, s):
        self.sent.append(s)

    def recv_text(self):
        return self.incoming.pop(0)

    def close(self):
        pass


def _bare_ws(chrome, sock):
    """A _WS instance wired to a FakeSock without any network."""
    ws = object.__new__(chrome._WS)
    ws.sock = sock
    ws._buf = b""
    ws.closed = False
    return ws


def _bare_cdp(chrome, ws):
    cdp = object.__new__(chrome._CDP)
    cdp.ws = ws
    cdp._next_id = 0
    return cdp


# ── Task 1: chrome_browser plugin ────────────────────────────────────

def test_chrome_module_exists_and_compiles():
    path = os.path.join(PLUGIN_DIR, "chrome_browser.py")
    assert os.path.isfile(path), "plugins/chrome_browser.py must exist"
    import py_compile
    py_compile.compile(path, doraise=True)


def test_chrome_norm_url(chrome):
    assert chrome._norm_url("example.com") == "https://example.com"
    assert chrome._norm_url("localhost:8080/x") == "http://localhost:8080/x"
    assert chrome._norm_url("127.0.0.1:9222") == "http://127.0.0.1:9222"
    assert chrome._norm_url("http://a.b/c") == "http://a.b/c"
    assert chrome._norm_url("data:text/html,hi") == "data:text/html,hi"
    assert chrome._norm_url("about:blank") == "about:blank"


def test_ws_frame_roundtrip_unicode(chrome):
    text = "héllo — wörld ✓"
    raw = chrome._encode_frame(0x1, text.encode("utf-8"), mask=True)
    fin, opcode, payload, consumed = chrome._decode_frame(raw)
    assert (fin, opcode) == (True, 0x1)
    assert payload.decode("utf-8") == text
    assert consumed == len(raw)


def test_ws_frame_large_payload_len_encoding(chrome):
    payload = b"x" * 70000        # forces the 8-byte extended length
    raw = chrome._encode_frame(0x2, payload, mask=True)
    fin, opcode, got, consumed = chrome._decode_frame(raw)
    assert (fin, opcode) == (True, 0x2)
    assert got == payload
    assert consumed == len(raw)


def test_ws_recv_text_handles_ping_and_fragments(chrome):
    sock = FakeSock(
        chrome._encode_frame(0x9, b"ping!", mask=False)      # ping
        + chrome._encode_frame(0x1, b"hel", mask=False, fin=False)  # frag 1
        + chrome._encode_frame(0x0, b"lo", mask=False)       # frag 2 (FIN)
    )
    ws = _bare_ws(chrome, sock)
    assert ws.recv_text() == "hello"
    # the ping must be answered with a pong carrying the same payload
    fin, opcode, payload, _ = chrome._decode_frame(bytes(sock.sent))
    assert (fin, opcode) == (True, 0xA)
    assert payload == b"ping!"


def test_ws_recv_text_eof_raises(chrome):
    ws = _bare_ws(chrome, FakeSock(b""))
    with pytest.raises(chrome.ChromeError):
        ws.recv_text()


def test_cdp_cmd_matches_response_by_id(chrome):
    ws = FakeWS([
        json.dumps({"method": "Page.loadEventFired", "params": {}}),  # event: ignored
        json.dumps({"id": 1, "result": {"ok": 42}}),
    ])
    cdp = _bare_cdp(chrome, ws)
    assert cdp.cmd("Page.navigate", {"url": "x"}) == {"ok": 42}
    sent = json.loads(ws.sent[0])
    assert sent["method"] == "Page.navigate"
    assert sent["params"] == {"url": "x"}
    assert sent["id"] == 1


def test_cdp_cmd_error_raises_chrome_error(chrome):
    ws = FakeWS([json.dumps({"id": 1, "error": {"message": "boom"}})])
    cdp = _bare_cdp(chrome, ws)
    with pytest.raises(chrome.ChromeError) as excinfo:
        cdp.cmd("Runtime.evaluate", {})
    assert "boom" in str(excinfo.value)


def test_chrome_subcommand_surface_matches_story(chrome):
    required = ["open", "read", "find", "click", "type", "tabs", "shot",
                "enable", "start", "status", "title", "url", "text",
                "back", "forward", "reload", "key", "scroll", "js",
                "tab", "closetab", "wait", "search", "stop", "help"]
    for name in required:
        assert name in chrome._SUBCOMMANDS, f"/chrome {name} missing"


def test_chrome_register_advertises_chrome_commands(chrome):
    registered = []

    class FakeRegistry:
        def register(self, name, handler=None, **kw):
            registered.append((name, handler, kw))

    class FakeAPI:
        registry = FakeRegistry()

        def inject_context(self, text):
            pass

    chrome.register(FakeAPI())
    names = [n for n, _, _ in registered]
    assert "chrome" in names
    handler = [h for n, h, _ in registered if n == "chrome"][0]
    assert handler is chrome.cmd_chrome


def test_chrome_handler_contract_prints_and_returns_none(chrome, capsys):
    assert chrome.cmd_chrome("", [], []) is None
    out = capsys.readouterr().out
    assert "chrome" in out.lower() and "help" in out.lower()

    assert chrome.cmd_chrome("frobnicate", [], []) is None
    out = capsys.readouterr().out
    assert "unknown subcommand" in out

    # no connection -> honest one-line error, never an exception
    assert chrome.cmd_chrome("title", [], []) is None
    out = capsys.readouterr().out
    assert out.startswith("chrome:")


def test_chrome_selector_parsing_helpers(chrome):
    assert chrome._split_quoted('"div.item > a" text') == ("div.item > a", "text")
    assert chrome._split_quoted("div.item > a") == (None, "div.item > a")
    before, after = chrome._split_on_dashdash("input.q -- hello world")
    assert (before.strip(), after.strip()) == ("input.q", "hello world")
    assert chrome._split_on_dashdash("a-b --x") == ("a-b --x", None)


def test_chrome_tabs_uses_json_list(chrome, capsys, monkeypatch):
    targets = [
        {"id": "AAA", "type": "page", "title": "One", "url": "https://one.test",
         "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/AAA"},
        {"id": "BBB", "type": "service_worker", "title": "sw", "url": ""},
        {"id": "CCC", "type": "page", "title": "Two", "url": "https://two.test",
         "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/CCC"},
    ]
    monkeypatch.setattr(chrome, "_http_get_json", lambda path, timeout=8: targets)
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    monkeypatch.setattr(chrome, "_TARGET_ID", "CCC")
    assert chrome._chrome_tabs("") is None
    out = capsys.readouterr().out
    assert "2 tab(s)" in out
    assert "One" in out and "Two" in out
    assert "sw" not in out           # service workers are not tabs
    assert "* 2." in out             # current tab marked (index 2 = CCC)


# ── Task 2: unified /browser command ─────────────────────────────────

def test_browser_registered_by_firefox_plugin(fox):
    registered = []

    class FakeRegistry:
        def register(self, name, handler=None, **kw):
            registered.append(name)

    class FakeAPI:
        registry = FakeRegistry()

        def inject_context(self, text):
            pass

    fox.register(FakeAPI())
    assert "browser" in registered
    assert "fox" in registered


def test_browser_usage_without_args(fox, capsys):
    assert fox.cmd_browser("", [], []) is None
    out = capsys.readouterr().out
    assert "/browser" in out


def test_browser_explicit_target_dispatches(fox, monkeypatch):
    calls = []
    monkeypatch.setattr(fox, "cmd_fox",
                        lambda rest, h, c: calls.append(("fox", rest)))
    monkeypatch.setattr(
        fox, "_chrome_module",
        lambda: type("M", (), {"cmd_chrome":
                               lambda self=None, rest="", h=None, c=None:
                               calls.append(("chrome", rest))})())
    assert fox.cmd_browser("firefox open https://x.test", [], []) is None
    assert fox.cmd_browser("chrome read", [], []) is None
    assert calls == [("fox", "open https://x.test"), ("chrome", "read")]


def test_browser_autodetect_single_running(fox, monkeypatch):
    calls = []
    monkeypatch.setattr(fox, "_marionette_probe", lambda: True)
    monkeypatch.setattr(fox, "_chrome_probe", lambda: False)
    monkeypatch.setattr(
        fox, "_browser_ask",
        lambda: pytest.fail("must not ask when exactly one browser is live"))
    monkeypatch.setattr(fox, "cmd_fox",
                        lambda rest, h, c: calls.append(rest))
    fox.cmd_browser("status", [], [])
    assert calls == ["status"]


def test_browser_asks_when_both_running(fox, monkeypatch):
    calls = []
    monkeypatch.setattr(fox, "_marionette_probe", lambda: True)
    monkeypatch.setattr(fox, "_chrome_probe", lambda: True)
    monkeypatch.setattr(fox, "_browser_ask", lambda: "chrome")
    monkeypatch.setattr(
        fox, "_chrome_module",
        lambda: type("M", (), {"cmd_chrome":
                               lambda self=None, rest="", h=None, c=None:
                               calls.append(rest)})())
    fox.cmd_browser("tabs", [], [])
    assert calls == ["tabs"]


# ── Task 3: enable-flow browser prompt ───────────────────────────────

_ENABLE_PROMPT = "Which browser to control?"


def test_enable_prompt_text_present(fox):
    src = open(os.path.join(PLUGIN_DIR, "firefox_browser.py"),
               encoding="utf-8").read()
    assert _ENABLE_PROMPT in src
    assert "1. Firefox" in src and "2. Chrome" in src
    assert "3. Both" in src and "4. None (skip)" in src


class FakeStdin:
    def __init__(self, tty=True):
        self._tty = tty

    def isatty(self):
        return self._tty


def test_prompt_which_browser_interactive(fox, monkeypatch):
    monkeypatch.setattr(fox.sys, "stdin", FakeStdin(tty=True))
    answers = iter(["2"])
    monkeypatch.setattr("builtins.input", lambda *a: next(answers))
    assert fox._prompt_which_browser() == "chrome"

    answers = iter(["4"])
    monkeypatch.setattr("builtins.input", lambda *a: next(answers))
    assert fox._prompt_which_browser() == "none"

    answers = iter(["bogus", "3"])       # re-ask on invalid, then Both
    monkeypatch.setattr("builtins.input", lambda *a: next(answers))
    assert fox._prompt_which_browser() == "both"


def test_prompt_which_browser_non_tty_defaults_firefox(fox, monkeypatch, capsys):
    monkeypatch.setattr(fox.sys, "stdin", FakeStdin(tty=False))
    assert fox._prompt_which_browser() == "firefox"
    assert "None (skip)" in capsys.readouterr().out   # prompt is shown


def test_fox_enable_browser_none_skips_everything(fox, monkeypatch, capsys):
    monkeypatch.setattr(fox, "_graceful_close_firefox",
                        lambda *a, **k: pytest.fail("must not signal Firefox"))
    monkeypatch.setattr(fox, "_spawn_firefox",
                        lambda *a, **k: pytest.fail("must not launch Firefox"))
    assert fox._fox_enable("browser=none now") is None
    out = capsys.readouterr().out
    assert "skipped" in out.lower()


def test_fox_enable_browser_chrome_delegates_only(fox, monkeypatch, capsys):
    delegated = []
    monkeypatch.setattr(
        fox, "_chrome_module",
        lambda: type("M", (), {"cmd_chrome":
                               lambda self=None, rest="", h=None, c=None:
                               delegated.append(rest)})())
    monkeypatch.setattr(fox, "_spawn_firefox",
                        lambda *a, **k: pytest.fail("must not launch Firefox"))
    monkeypatch.setattr(fox, "_graceful_close_firefox",
                        lambda *a, **k: pytest.fail("must not signal Firefox"))
    assert fox._fox_enable("browser=chrome now") is None
    assert delegated and delegated[0].startswith("enable")
