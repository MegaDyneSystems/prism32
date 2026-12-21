"""Hermetic unit tests for the browser-control plugins.

Story: unified browser control — plugins/chrome_browser.py (CDP over
WebSocket), plugins/firefox_browser.py (/browser dispatch + the
'Which browser to control?' enable prompt).

Nothing here touches a real browser: WebSocket framing and CDP
request/response matching are exercised through fake sockets, and the
command dispatchers through stub modules.  Handlers must PRINT results
and return None (Prism32 dispatch_capture contract).
"""
import base64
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
    # agents habitually quote URLs — matched quotes must be stripped
    # (unstripped they become a dnsNotFound on '"https://…')
    assert chrome._norm_url('"https://a.b/c"') == "https://a.b/c"
    assert chrome._norm_url("'example.com'") == "https://example.com"
    # unmatched quotes are not silently stripped (still scheme-prefixed)
    assert chrome._norm_url('"https://a.b/c') == 'https://"https://a.b/c'


def test_fox_norm_url_strips_agent_quotes(fox):
    assert fox._norm_url('"https://a.b/c"') == "https://a.b/c"
    assert fox._norm_url("'  https://a.b/c  '") == "https://a.b/c"
    assert fox._norm_url('"https://a.b/c') == 'https://"https://a.b/c'
    assert fox._norm_url("example.com") == "https://example.com"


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
    # Interactive Q&A now requires BOTH ends: stdin tty (operator can
    # answer) AND stdout tty (operator can see the question). A captured
    # stdout defaults instead of blocking — see the captured-stdout
    # tests below.
    monkeypatch.setattr(fox.sys, "stdin", FakeStdin(tty=True))
    monkeypatch.setattr(fox.sys, "stdout", type("TtyOut", (io.StringIO,),
                                                {"isatty": lambda self: True})())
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


def test_prompt_which_browser_captured_stdout_defaults(fox, monkeypatch):
    """Incident regression: stdin tty + captured stdout must NOT call
    input() — it defaults with an honest message instead of hanging."""
    monkeypatch.setattr(fox.sys, "stdin", FakeStdin(tty=True))
    monkeypatch.setattr(fox.sys, "stdout", io.StringIO())
    monkeypatch.setattr("builtins.input",
                        lambda *a: pytest.fail("input() must not be called"))
    assert fox._prompt_which_browser() == "firefox"


def test_prompt_window_mode_captured_stdout_defaults(fox, monkeypatch):
    monkeypatch.setattr(fox.sys, "stdin", FakeStdin(tty=True))
    monkeypatch.setattr(fox.sys, "stdout", io.StringIO())
    monkeypatch.setattr("builtins.input",
                        lambda *a: pytest.fail("input() must not be called"))
    assert fox._prompt_window_mode() == "separate"


def test_chrome_prompt_window_mode_captured_stdout_defaults(chrome, monkeypatch):
    monkeypatch.setattr(chrome.sys, "stdin", FakeStdin(tty=True))
    monkeypatch.setattr(chrome.sys, "stdout", io.StringIO())
    monkeypatch.setattr("builtins.input",
                        lambda *a: pytest.fail("input() must not be called"))
    assert chrome._prompt_window_mode() == "separate"


def test_interactive_stdio_requires_both_ends(fox, monkeypatch):
    monkeypatch.setattr(fox.sys, "stdin", FakeStdin(tty=True))
    monkeypatch.setattr(fox.sys, "stdout", io.StringIO())
    assert fox._interactive_stdio() is False
    monkeypatch.setattr(fox.sys, "stdout", FakeStdin(tty=True))
    assert fox._interactive_stdio() is True
    monkeypatch.setattr(fox.sys, "stdin", FakeStdin(tty=False))
    assert fox._interactive_stdio() is False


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


# ── Task 1 parity: chrome == fox capability gaps ─────────────────────

def test_chrome_key_map_covers_fox_pua_keys(chrome, fox):
    """Every key /fox key understands must work in /chrome key too."""
    fox_keys = set(fox.PUA_KEYS)
    chrome_keys = set(chrome.KEY_EVENTS)
    missing = fox_keys - chrome_keys
    assert not missing, f"/chrome key missing: {sorted(missing)}"


def test_chrome_hover_dispatches_mouse_moved(chrome, capsys, monkeypatch):
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    monkeypatch.setattr(chrome, "_wait_exists",
                        lambda sel, wait_sec=8.0: True)
    monkeypatch.setattr(chrome, "_js", lambda expr: 3)
    monkeypatch.setattr(chrome, "_element_center", lambda sel, n=1: (10.0, 20.0))
    calls = []
    monkeypatch.setattr(chrome, "_call",
                        lambda method, params=None: calls.append(
                            (method, params)) or {})
    assert chrome._chrome_hover("div.x 2") is None
    assert ("Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": 10.0, "y": 20.0,
             "button": "none", "buttons": 0}) in calls
    assert "hovered" in capsys.readouterr().out
    assert "hover" in chrome._SUBCOMMANDS


def test_chrome_shot_full_page_default_and_view_flag(chrome, tmp_path,
                                                     monkeypatch):
    png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nFAKE").decode()
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    monkeypatch.setattr(chrome, "CHROME_DIR", str(tmp_path))
    calls = []
    monkeypatch.setattr(
        chrome, "_call",
        lambda method, params=None: calls.append((method, params))
        or ({"cssContentSize": {"width": 800, "height": 2000}}
            if method == "Page.getLayoutMetrics" else {"data": png_b64}))
    assert chrome._chrome_shot("viewshot view") is None
    shot = [p for m, p in calls if m == "Page.captureScreenshot"]
    assert shot and "clip" not in shot[0]          # view = viewport only
    calls.clear()
    assert chrome._chrome_shot("fullshot") is None
    shot = [p for m, p in calls if m == "Page.captureScreenshot"]
    assert shot and shot[0].get("captureBeyondViewport") is True
    assert shot[0].get("clip", {}).get("height") == 2000  # full page default


def test_chrome_type_file_input_uploads_via_set_file_input_files(
        chrome, tmp_path, capsys, monkeypatch):
    img = tmp_path / "pic.png"
    img.write_bytes(b"\x89PNG")
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    monkeypatch.setattr(chrome, "_wait_exists",
                        lambda sel, wait_sec=8.0: True)
    monkeypatch.setattr(chrome, "_is_file_input", lambda sel: True)
    monkeypatch.setattr(chrome, "_dom_node_id", lambda sel: 7)
    monkeypatch.setattr(chrome, "_js",
                        lambda expr: "C:\\fakepath\\pic.png"
                        if "value" in expr else None)
    calls = []
    monkeypatch.setattr(chrome, "_call",
                        lambda method, params=None: calls.append(
                            (method, params)) or {})
    assert chrome._chrome_type("input.f -- " + str(img)) is None
    assert ("DOM.setFileInputFiles",
            {"files": [os.path.abspath(str(img))], "nodeId": 7}) in calls
    assert "uploaded" in capsys.readouterr().out


def test_chrome_find_supports_html_mode(chrome, capsys, monkeypatch):
    assert "html" in chrome._FIND_MODES
    monkeypatch.setattr(chrome, "_require_conn", lambda: None)
    monkeypatch.setattr(chrome, "_js", lambda expr: [2, ["<b>a</b>"]])
    assert chrome._chrome_find("p html") is None
    out = capsys.readouterr().out
    assert "<b>a</b>" in out and "2 matches" in out


# ── Separate automation window + no focus stealing (operator UX) ────

_WINDOW_MODE_PROMPT = ("Use separate automation window (recommended) "
                       "or current browser?")


def test_window_mode_prompt_text_present(fox, chrome):
    for name in ("firefox_browser.py", "chrome_browser.py"):
        src = open(os.path.join(PLUGIN_DIR, name), encoding="utf-8").read()
        assert _WINDOW_MODE_PROMPT in src, "%s must ask: %s" % (
            name, _WINDOW_MODE_PROMPT)
        assert "1. Separate automation window (recommended)" in src
        assert "2. Current browser" in src


def test_launch_commands_match_spec(fox, chrome):
    """Complaint 1's literal launch commands must be present."""
    fox_src = open(os.path.join(PLUGIN_DIR, "firefox_browser.py"),
                   encoding="utf-8").read()
    assert "/tmp/prism32_browser" in fox_src
    assert '"--profile"' in fox_src and '"--new-instance"' in fox_src
    ch_src = open(os.path.join(PLUGIN_DIR, "chrome_browser.py"),
                  encoding="utf-8").read()
    assert "--user-data-dir=/tmp/prism32_chrome" in ch_src
    assert '"--new-window"' in ch_src


def test_switch_to_window_never_steals_focus(fox, chrome):
    """Complaint 2: SwitchToWindow must ALWAYS be focus: false."""
    for name in ("firefox_browser.py", "chrome_browser.py"):
        src = open(os.path.join(PLUGIN_DIR, name), encoding="utf-8").read()
        assert '"focus": True' not in src, "%s steals focus" % name
        assert '"focus": true' not in src, "%s steals focus" % name
    fox_src = open(os.path.join(PLUGIN_DIR, "firefox_browser.py"),
                   encoding="utf-8").read()
    assert '"focus": False' in fox_src
    ch_src = open(os.path.join(PLUGIN_DIR, "chrome_browser.py"),
                  encoding="utf-8").read()
    assert '_call("Target.activateTarget"' not in ch_src, \
        "tab switches must not raise/focus the operator's window"


def test_prompt_window_mode_interactive(fox, monkeypatch):
    monkeypatch.setattr(fox.sys, "stdin", FakeStdin(tty=True))
    monkeypatch.setattr(fox.sys, "stdout", type("TtyOut", (io.StringIO,),
                                                {"isatty": lambda self: True})())
    answers = iter(["1"])
    monkeypatch.setattr("builtins.input", lambda *a: next(answers))
    assert fox._prompt_window_mode() == "separate"

    answers = iter(["2"])
    monkeypatch.setattr("builtins.input", lambda *a: next(answers))
    assert fox._prompt_window_mode() == "current"

    answers = iter(["bogus", "separate"])   # re-ask on garbage
    monkeypatch.setattr("builtins.input", lambda *a: next(answers))
    assert fox._prompt_window_mode() == "separate"


def test_prompt_window_mode_non_tty_defaults_separate(fox, monkeypatch,
                                                      capsys):
    monkeypatch.setattr(fox.sys, "stdin", FakeStdin(tty=False))
    assert fox._prompt_window_mode() == "separate"
    out = capsys.readouterr().out
    assert "Separate automation window (recommended)" in out
    assert "Current browser" in out


def test_fox_start_launches_separate_automation_window(fox, monkeypatch,
                                                        capsys):
    """No argument = the isolated window (firefox --profile
    /tmp/prism32_browser --new-instance), even when the everyday
    Firefox is running — it must never be launched into."""
    monkeypatch.setattr(fox, "_try_attach", lambda *a, **k: None)
    monkeypatch.setattr(fox, "_firefox_running", lambda: True)
    monkeypatch.setattr(fox, "_print_status_body", lambda: None)
    monkeypatch.setattr(fox, "_print_real_session_hint", lambda: None)
    monkeypatch.setattr(fox, "_write_port_pref",
                        lambda *a, **k: None)     # hermetic: no /tmp write
    captured = {}

    def fake_spawn(argv):
        captured["argv"] = argv
        return type("P", (), {"pid": 4242, "poll": lambda self: None})()

    monkeypatch.setattr(fox, "_spawn_firefox", fake_spawn)
    monkeypatch.setattr(fox, "_wait_attach", lambda port, proc=None, **k: True)
    assert fox._fox_start("") is None
    argv = captured["argv"]
    i = argv.index("--profile")
    assert argv[i + 1] == fox.AUTOMATION_PROFILE
    assert "--new-instance" in argv
    assert "--headless" not in argv          # visible: user can minimize it
    assert "--marionette" in argv


def test_fox_start_refuses_foreign_marionette(fox, monkeypatch, capsys):
    """/fox start with no args must NEVER attach to a live Marionette
    that runs a different profile — e.g. the operator's everyday Firefox
    still listening on 2828 (launched while the desktop launcher was
    patched). It must refuse, then launch the separate window."""
    monkeypatch.setattr(fox, "_try_attach", lambda *a, **k: 2828)
    monkeypatch.setattr(fox, "_session_profile",
                        lambda: "/home/op/.mozilla/firefox/abcd.default")
    monkeypatch.setattr(fox, "_close_conn", lambda: None)
    monkeypatch.setattr(fox, "_print_status_body", lambda: None)
    monkeypatch.setattr(fox, "_print_real_session_hint", lambda: None)
    monkeypatch.setattr(fox, "_write_port_pref", lambda *a, **k: None)
    captured = {}

    def fake_spawn(argv):
        captured["argv"] = argv
        return type("P", (), {"pid": 99, "poll": lambda self: None})()

    monkeypatch.setattr(fox, "_spawn_firefox", fake_spawn)
    monkeypatch.setattr(fox, "_wait_attach", lambda port, proc=None, **k: True)
    assert fox._fox_start("") is None
    out = capsys.readouterr().out
    assert "not attaching" in out
    assert "attached to running Firefox" not in out
    argv = captured["argv"]          # fell through to the separate window
    i = argv.index("--profile")
    assert argv[i + 1] == fox.AUTOMATION_PROFILE
    assert "--new-instance" in argv


def test_fox_start_attaches_to_live_automation_window(fox, monkeypatch,
                                                       capsys):
    """A live Marionette that DOES run the automation profile is ours:
    attach (no second window)."""
    monkeypatch.setattr(fox, "_try_attach", lambda *a, **k: 2829)
    monkeypatch.setattr(fox, "_session_profile",
                        lambda: fox.AUTOMATION_PROFILE)
    monkeypatch.setattr(fox, "_print_status_body", lambda: None)
    monkeypatch.setattr(fox, "_print_real_session_hint", lambda: None)
    monkeypatch.setattr(
        fox, "_spawn_firefox",
        lambda *a, **k: pytest.fail("already attached — must not relaunch"))
    assert fox._fox_start("") is None
    assert "attached to running Firefox on port 2829" in \
        capsys.readouterr().out


def test_fox_start_bumps_busy_port(fox, monkeypatch, capsys):
    """When the preferred port is held by a foreign listener (the
    profile guard refused it), the automation window must take the NEXT
    FREE port — never launch onto the busy one (it could not bind, and
    _wait_attach would reconnect to that foreign browser)."""
    monkeypatch.setattr(fox, "_try_attach", lambda *a, **k: None)
    monkeypatch.setattr(fox, "_attach_candidates", lambda port=None: [2828])
    monkeypatch.setattr(fox, "_port_free",
                        lambda port, host=None: port != 2828)
    monkeypatch.setattr(fox, "_print_status_body", lambda: None)
    monkeypatch.setattr(fox, "_print_real_session_hint", lambda: None)
    prefs = []
    monkeypatch.setattr(fox, "_write_port_pref",
                        lambda path, port: prefs.append((path, port)))
    captured = {}

    def fake_spawn(argv):
        captured["argv"] = argv
        return type("P", (), {"pid": 55, "poll": lambda self: None})()

    waited = {}
    monkeypatch.setattr(fox, "_spawn_firefox", fake_spawn)

    def fake_wait(port, proc=None, **k):
        waited["port"] = port
        return True

    monkeypatch.setattr(fox, "_wait_attach", fake_wait)
    assert fox._fox_start("") is None
    assert waited["port"] != 2828            # bumped off the busy port
    assert prefs and prefs[0][0] == fox.AUTOMATION_PROFILE
    assert prefs[0][1] == waited["port"]    # pref matches the attach port
    out = capsys.readouterr().out
    assert "busy" in out.lower()


def test_fox_start_default_opts_into_real_profile(fox, monkeypatch, capsys):
    """'default' is the explicit opt-in; with the everyday Firefox
    running without control it must refuse to launch into it."""
    monkeypatch.setattr(fox, "_try_attach", lambda *a, **k: None)
    monkeypatch.setattr(fox, "_firefox_running", lambda: True)
    monkeypatch.setattr(
        fox, "_spawn_firefox",
        lambda *a, **k: pytest.fail("must not launch into the everyday Firefox"))
    assert fox._fox_start("default") is None
    assert "enable" in capsys.readouterr().out.lower()


def test_fox_enable_separate_never_closes_firefox(fox, monkeypatch,
                                                  capsys):
    monkeypatch.setattr(
        fox, "_graceful_close_firefox",
        lambda *a, **k: pytest.fail("separate mode must never signal Firefox"))
    monkeypatch.setattr(
        fox, "_patch_desktop_entry",
        lambda *a, **k: pytest.fail("separate mode must never patch the launcher"))
    monkeypatch.setattr(fox, "_firefox_pids_for_cmdline", lambda pattern: [])
    monkeypatch.setattr(fox, "_session_profile", lambda: "")
    monkeypatch.setattr(fox, "_print_status_body", lambda: None)
    monkeypatch.setattr(fox, "_write_port_pref",
                        lambda *a, **k: None)     # hermetic: no /tmp write
    captured = {}

    def fake_spawn(argv):
        captured["argv"] = argv
        return type("P", (), {"pid": 7, "poll": lambda self: None})()

    monkeypatch.setattr(fox, "_spawn_firefox", fake_spawn)
    monkeypatch.setattr(fox, "_wait_attach", lambda port, proc=None, **k: True)
    assert fox._fox_enable("window=separate now") is None
    argv = captured["argv"]
    i = argv.index("--profile")
    assert argv[i + 1] == fox.AUTOMATION_PROFILE
    assert "--new-instance" in argv
    out = capsys.readouterr().out.lower()
    assert "separate" in out
    assert "not touched" in out or "never" in out


def test_fox_enable_separate_refuses_foreign_marionette(fox, monkeypatch,
                                                         capsys):
    """Even with an automation cmdline pid present, a live Marionette on
    a candidate port that runs a DIFFERENT profile (stale state file /
    the operator's everyday Firefox) must never be relabeled 'automation
    window' — launch fresh instead."""
    monkeypatch.setattr(fox, "_firefox_pids_for_cmdline",
                        lambda pattern: [1234])
    monkeypatch.setattr(fox, "_try_attach", lambda *a, **k: 2828)
    monkeypatch.setattr(fox, "_session_profile",
                        lambda: "/home/op/.mozilla/firefox/abcd.default")
    monkeypatch.setattr(fox, "_close_conn", lambda: None)
    monkeypatch.setattr(fox, "_print_status_body", lambda: None)
    monkeypatch.setattr(fox, "_write_port_pref",
                        lambda *a, **k: None)
    monkeypatch.setattr(
        fox, "_graceful_close_firefox",
        lambda *a, **k: pytest.fail("separate mode must never signal Firefox"))
    captured = {}

    def fake_spawn(argv):
        captured["argv"] = argv
        return type("P", (), {"pid": 8, "poll": lambda self: None})()

    monkeypatch.setattr(fox, "_spawn_firefox", fake_spawn)
    monkeypatch.setattr(fox, "_wait_attach", lambda port, proc=None, **k: True)
    assert fox._fox_enable("window=separate now") is None
    out = capsys.readouterr().out
    assert "not attaching" in out
    assert "already enabled" not in out
    argv = captured["argv"]          # fell through to a fresh launch
    i = argv.index("--profile")
    assert argv[i + 1] == fox.AUTOMATION_PROFILE


def test_write_port_pref_replaces_stale_lines(fox, tmp_path):
    """user.js persists across launches; a stale marionette.port line
    must be REPLACED (Firefox applies the LAST line), never appended
    beside — otherwise the browser listens on a port nobody attaches
    to."""
    prof = tmp_path / "throwaway"
    fox._write_port_pref(str(prof), 2829)
    fox._write_port_pref(str(prof), 2830)
    userjs = prof / "user.js"
    text = userjs.read_text(encoding="utf-8")
    assert 'user_pref("marionette.port", 2830);' in text
    assert "2829" not in text            # stale line replaced, not appended
    # an existing unrelated pref survives the rewrite
    userjs.write_text(
        'user_pref("browser.shell.checkDefaultBrowser", false);\n'
        'user_pref("marionette.port", 2829);\n', encoding="utf-8")
    fox._write_port_pref(str(prof), 2828)
    text = userjs.read_text(encoding="utf-8")
    assert 'user_pref("marionette.port", 2828);' in text
    assert "2829" not in text
    assert "checkDefaultBrowser" in text


def test_chrome_start_launches_separate_automation_window(chrome, monkeypatch,
                                                          capsys):
    monkeypatch.setattr(chrome, "_print_status_body", lambda: None)
    monkeypatch.setattr(chrome, "_print_real_session_hint", lambda: None)
    monkeypatch.setattr(chrome, "_chrome_running", lambda: True)

    def raise_err(*a, **k):
        raise chrome.ChromeError("not connected")

    monkeypatch.setattr(chrome, "_connect", raise_err)
    captured = {}

    def fake_spawn(argv):
        captured["argv"] = argv
        return type("P", (), {"pid": 9, "poll": lambda self: None})()

    monkeypatch.setattr(chrome, "_spawn_chrome", fake_spawn)
    monkeypatch.setattr(chrome, "_wait_attach", lambda proc=None, **k: True)
    assert chrome._chrome_start("") is None
    argv = captured["argv"]
    assert "--user-data-dir=" + chrome.AUTOMATION_USER_DATA in argv
    assert "--new-window" in argv
    assert "--headless" not in argv          # visible: user can minimize it
    assert any(a.startswith("--remote-debugging-port=") for a in argv)


def test_chrome_enable_separate_never_closes_chrome(chrome, monkeypatch,
                                                    capsys):
    monkeypatch.setattr(
        chrome, "_graceful_close_chrome",
        lambda *a, **k: pytest.fail("separate mode must never signal Chrome"))
    monkeypatch.setattr(
        chrome, "_patch_desktop_entry",
        lambda *a, **k: pytest.fail("separate mode must never patch the launcher"))
    monkeypatch.setattr(chrome, "_chrome_pids_for_cmdline", lambda pattern: [])
    captured = {}

    def fake_spawn(argv):
        captured["argv"] = argv
        return type("P", (), {"pid": 8, "poll": lambda self: None})()

    monkeypatch.setattr(chrome, "_spawn_chrome", fake_spawn)
    monkeypatch.setattr(chrome, "_wait_attach", lambda proc=None, **k: True)
    monkeypatch.setattr(chrome, "_print_status_body", lambda: None)
    assert chrome._chrome_enable("window=separate now") is None
    argv = captured["argv"]
    assert "--user-data-dir=" + chrome.AUTOMATION_USER_DATA in argv
    assert "--new-window" in argv
    out = capsys.readouterr().out.lower()
    assert "separate" in out
    assert "not touched" in out or "never" in out


# ── macOS support (Chrome + Firefox .app bundles, `open` launch) ────

def test_automation_dirs_use_tempfile_gettempdir(fox, chrome):
    """No hardcoded /tmp — the automation dirs live under ~/.prism32
    (persistent, so synced cookies/logins survive restarts), falling
    back to the platform temp root when ~/.prism32 is absent.

    Loads FRESH module copies instead of using the module-scoped fox/
    chrome fixtures: those load ONCE at the first test that requests
    them (sandbox ~/.prism32 often absent then — the constants capture
    the tempfile fallback), while later tests create ~/.prism32 in the
    sandbox via state-file writes.  Comparing cached constants against
    the live filesystem made this test order-dependent; fresh loads
    pin constant and filesystem to the same instant."""
    import tempfile
    fox_fresh = _load("firefox_browser")
    chrome_fresh = _load("chrome_browser")
    prism32 = os.path.expanduser("~/.prism32")
    if os.path.isdir(prism32):
        assert fox_fresh.AUTOMATION_PROFILE == os.path.join(
            prism32, "firefox_automation")
        assert chrome_fresh.AUTOMATION_USER_DATA == os.path.join(
            prism32, "chrome_automation")
    else:
        assert fox_fresh.AUTOMATION_PROFILE == os.path.join(
            tempfile.gettempdir(), "prism32_browser")
        assert chrome_fresh.AUTOMATION_USER_DATA == os.path.join(
            tempfile.gettempdir(), "prism32_chrome")


def test_macos_app_bundle_detection(fox, chrome):
    assert (fox._app_bundle_for(
        "/Applications/Firefox.app/Contents/MacOS/firefox")
        == "/Applications/Firefox.app")
    assert (fox._app_bundle_for(
        "/Users/apple/Applications/Firefox.app/Contents/MacOS/firefox")
        == "/Users/apple/Applications/Firefox.app")
    assert fox._app_bundle_for("/usr/local/bin/firefox") == ""
    assert fox._app_bundle_for("") == ""
    assert (chrome._app_bundle_for(
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        == "/Applications/Google Chrome.app")
    assert (chrome._app_bundle_for(
        "/Applications/Chromium.app/Contents/MacOS/Chromium")
        == "/Applications/Chromium.app")


def test_macos_open_cmd_firefox_shapes(fox):
    ff = "/Applications/Firefox.app/Contents/MacOS/firefox"
    # Separate automation window: open -na ... --args --profile ...
    # --new-instance --marionette
    cmd = fox._macos_open_cmd(
        [ff, "--marionette", "--profile", "/tmp/prism32_browser",
         "--new-instance"])
    assert cmd[:4] == ["open", "-na", "/Applications/Firefox.app", "--args"]
    assert cmd[4:] == ["--marionette", "--profile", "/tmp/prism32_browser",
                       "--new-instance"]
    # Enable (default profile): open -a ... --args --marionette
    cmd = fox._macos_open_cmd([ff, "--marionette"])
    assert cmd[:4] == ["open", "-a", "/Applications/Firefox.app", "--args"]
    assert cmd[4:] == ["--marionette"]
    # Enable with --profile still opens a NEW instance (args must reach
    # the app even when another Firefox is running).
    cmd = fox._macos_open_cmd([ff, "--marionette", "--profile", "/p"])
    assert cmd[:3] == ["open", "-na", "/Applications/Firefox.app"]
    # Headless runs and non-bundle binaries exec directly.
    assert fox._macos_open_cmd([ff, "--marionette", "--headless"]) is None
    assert fox._macos_open_cmd(["/usr/bin/firefox", "--marionette"]) is None
    assert fox._macos_open_cmd([]) is None


def test_macos_open_cmd_chrome_shapes(chrome):
    gb = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    # Separate automation window: open -na "Google Chrome" --args
    # --user-data-dir=... --new-window --remote-debugging-port=9222
    cmd = chrome._macos_open_cmd(
        [gb, "--remote-debugging-port=9222", "--remote-allow-origins=*",
         "--user-data-dir=/tmp/prism32_chrome", "--new-window"])
    assert cmd[:4] == ["open", "-na", "/Applications/Google Chrome.app",
                       "--args"]
    assert "--user-data-dir=/tmp/prism32_chrome" in cmd
    assert "--new-window" in cmd
    assert "--remote-debugging-port=9222" in cmd
    # Enable (default profile): open -a "Google Chrome" --args
    # --remote-debugging-port=9222
    cmd = chrome._macos_open_cmd(
        [gb, "--remote-debugging-port=9222", "--remote-allow-origins=*"])
    assert cmd[:4] == ["open", "-a", "/Applications/Google Chrome.app",
                       "--args"]
    # Headless runs exec directly.
    assert chrome._macos_open_cmd([gb, "--headless=new"]) is None


def test_macos_open_launch_handle_poll_semantics(fox):
    """".poll() must not report 'gone' before the browser appears —
    `open` exits immediately while the browser is still starting."""
    class Opener:
        pid = 111

        def poll(self):
            return 0          # `open` itself already exited

    pids = []
    handle = fox._OpenLaunchHandle(Opener(), lambda: list(pids))
    assert handle.poll() is None        # never seen: still starting
    pids.append(222)
    assert handle.poll() is None        # browser alive
    assert handle.pid == 222
    pids.clear()
    assert handle.poll() == 0           # seen it, now gone


def test_firefox_binary_finds_macos_app(fox, monkeypatch):
    monkeypatch.setattr(fox.sys, "platform", "darwin")
    target = "/Applications/Firefox.app/Contents/MacOS/firefox"
    real_exists = os.path.exists
    monkeypatch.setattr(fox.os.path, "exists",
                        lambda p: True if p == target else real_exists(p))
    assert fox._firefox_binary() == target


def test_chrome_binary_finds_macos_app(chrome, monkeypatch):
    monkeypatch.setattr(chrome.sys, "platform", "darwin")
    target = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    real_exists = os.path.exists
    monkeypatch.setattr(chrome.os.path, "exists",
                        lambda p: True if p == target else real_exists(p))
    assert chrome._chrome_binary() == target


def test_firefox_binary_finds_user_applications_app(fox, monkeypatch):
    monkeypatch.setattr(fox.sys, "platform", "darwin")
    target = os.path.expanduser(
        "~/Applications/Firefox.app/Contents/MacOS/firefox")
    real_exists = os.path.exists
    monkeypatch.setattr(fox.os.path, "exists",
                        lambda p: True if p == target else real_exists(p))
    assert fox._firefox_binary() == target


def test_proc_comm_falls_back_to_ps_without_proc(fox, chrome, monkeypatch):
    """macOS has no /proc — the ps fallback must still report the
    process name (profile-scoped kills depend on it)."""
    monkeypatch.setattr(
        "subprocess.run",
        lambda *a, **k: type("R", (), {"stdout": "firefox\n"})())
    assert fox._proc_comm(4194303) == "firefox"   # nonexistent pid
    monkeypatch.setattr(
        "subprocess.run",
        lambda *a, **k: type("R", (), {"stdout": "Google Chrome\n"})())
    assert chrome._proc_comm(4194303) == "Google Chrome"


def test_firefox_main_comm_rules(fox):
    assert fox._firefox_main_comm("firefox")
    assert fox._firefox_main_comm("firefox-esr")
    assert fox._firefox_main_comm(
        "/Applications/Firefox.app/Contents/MacOS/firefox")
    assert not fox._firefox_main_comm("Web Content")
    assert not fox._firefox_main_comm("Socket Process")
    assert not fox._firefox_main_comm("")


def test_chrome_main_comm_rules(chrome):
    assert chrome._chrome_main_comm("chrome")
    assert chrome._chrome_main_comm("chromium")
    assert chrome._chrome_main_comm("Google Chrome")
    assert chrome._chrome_main_comm(
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    assert not chrome._chrome_main_comm("Google Chrome Helper (Renderer)")
    assert not chrome._chrome_main_comm("Google Chrome Helper (GPU)")
    assert not chrome._chrome_main_comm("")


def test_firefox_running_uses_macos_pgrep(fox, monkeypatch):
    monkeypatch.setattr(fox.sys, "platform", "darwin")
    calls = []
    monkeypatch.setattr(fox, "_pgrep",
                        lambda args: calls.append(list(args)) or [])
    assert fox._firefox_running() is False
    assert ["-x", "firefox"] in calls
    assert ["-f", "--", "Firefox.app/Contents/MacOS/firefox"] in calls


def test_chrome_running_uses_macos_pgrep(chrome, monkeypatch):
    monkeypatch.setattr(chrome.sys, "platform", "darwin")
    calls = []
    monkeypatch.setattr(chrome, "_pgrep",
                        lambda args: calls.append(list(args)) or [])
    assert chrome._chrome_running() is False
    assert ["-x", "Google Chrome"] in calls
    assert ["-f", "--", "Google Chrome.app"] in calls


def test_macos_graceful_close_signals_main_pids(fox, chrome, monkeypatch):
    """SAFETY: _graceful_close_firefox/chrome are DISABLED — they must
    NEVER kill the user's browser. The automation window uses --no-remote
    and a separate profile, so killing is never needed. Verify they
    return False (disabled) and never send signals."""
    monkeypatch.setattr(fox.sys, "platform", "darwin")
    monkeypatch.setattr(fox, "_firefox_main_pids", lambda: [101, 102])
    monkeypatch.setattr(fox, "_pid_gone", lambda pid: True)
    killed = []
    monkeypatch.setattr(fox.os, "kill",
                        lambda pid, sig: killed.append((pid, sig)))
    # Disabled function returns False and never kills
    assert fox._graceful_close_firefox() is False
    assert killed == [], "disabled kill function must never signal"

    monkeypatch.setattr(chrome.sys, "platform", "darwin")
    monkeypatch.setattr(chrome, "_chrome_main_pids", lambda: [201])
    monkeypatch.setattr(chrome, "_pid_gone", lambda pid: True)
    killed = []
    monkeypatch.setattr(chrome.os, "kill",
                        lambda pid, sig: killed.append((pid, sig)))
    assert chrome._graceful_close_chrome() is False
    assert killed == [], "disabled kill function must never signal"


def test_macos_spawn_uses_open_and_falls_back(fox, monkeypatch):
    """darwin: _spawn_firefox routes through `open` for bundle binaries
    and returns the Popen-shaped handle; a broken `open` falls back to
    direct exec."""
    monkeypatch.setattr(fox.sys, "platform", "darwin")
    target = "/Applications/Firefox.app/Contents/MacOS/firefox"
    monkeypatch.setattr(fox, "_macos_open_cmd",
                        lambda argv: ["open", "-na", "X.app", "--args"]
                        + argv[1:])
    monkeypatch.setattr(fox, "_firefox_pids_for_cmdline", lambda p: [7])
    monkeypatch.setattr(fox, "_firefox_main_pids", lambda: [7])
    captured = {}

    class FakeProc:
        pid = 555
        returncode = 0

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

    def fake_popen(cmd, **kw):
        captured["cmd"] = list(cmd)
        return FakeProc()

    monkeypatch.setattr(fox.subprocess, "Popen", fake_popen)
    handle = fox._spawn_firefox([target, "--marionette"])
    assert captured["cmd"][0] == "open"
    assert handle is not None and handle.pid == 7

    # `open` broken (OSError) -> direct exec fallback, same argv.
    calls = []

    def flaky_popen(cmd, **kw):
        calls.append(list(cmd))
        if len(calls) == 1:
            raise OSError("no open")
        return FakeProc()

    monkeypatch.setattr(fox.subprocess, "Popen", flaky_popen)
    handle = fox._spawn_firefox([target, "--marionette"])
    assert handle is not None and isinstance(handle, FakeProc)
    assert calls[0][0] == "open" and calls[1][0] == target

    # `open` exits nonzero (e.g. no GUI session over SSH) -> direct exec.
    calls = []

    class BadOpen:
        pid = 1
        returncode = 1

        def wait(self, timeout=None):
            return 1

        def poll(self):
            return 1

    def flaky_popen2(cmd, **kw):
        calls.append(list(cmd))
        return BadOpen() if len(calls) == 1 else FakeProc()

    monkeypatch.setattr(fox.subprocess, "Popen", flaky_popen2)
    handle = fox._spawn_firefox([target, "--marionette"])
    assert handle is not None and isinstance(handle, FakeProc)
    assert calls[0][0] == "open" and calls[1][0] == target


def test_profiles_root_is_macos_aware(fox):
    real_platform = fox.sys.platform
    try:
        fox.sys.platform = "darwin"
        assert (fox._firefox_profiles_root()
                == os.path.expanduser("~/Library/Application Support/Firefox"))
    finally:
        fox.sys.platform = real_platform


# ── Runtime.evaluate grammar (function-body scripts need an IIFE) ───

def test_chrome_js_wrap_statement_style_scripts(chrome):
    """Runtime.evaluate takes an EXPRESSION — 'return …' at the top
    level is 'Illegal return statement'. Statement-style scripts must
    be IIFE-wrapped; plain expressions must stay untouched."""
    wrapped = chrome._js_wrap("return document.title;")
    assert wrapped.startswith("(function(){") and wrapped.endswith("})()")
    assert "return document.title;" in wrapped
    for stmt in ("var el = document.querySelector('x'); "
                 "return !!(el && el.type === 'file');",
                 "window.history.back(); return true;",
                 "let x = 1; return x;"):
        w = chrome._js_wrap(stmt)
        assert w.startswith("(function(){") and stmt in w
    # plain expressions pass through unchanged
    for expr in ("document.title", "location.href", "(() => 42)()"):
        assert chrome._js_wrap(expr) == expr
    assert chrome._js_wrap("") == ""


def test_chrome_js_evaluates_wrapped_expression(chrome, monkeypatch):
    seen = {}
    monkeypatch.setattr(
        chrome, "_call",
        lambda method, params=None: seen.update(method=method, params=params)
        or {"result": {"value": "Example Domain"}})
    assert chrome._js("return document.title;") == "Example Domain"
    assert seen["method"] == "Runtime.evaluate"
    assert (seen["params"]["expression"].startswith("(function(){")
            and "return document.title;" in seen["params"]["expression"])


# ── /fox js and /chrome js quote handling (live incident 2026-12-21) ─

def test_fox_js_unquote_strips_surrounding_quotes(fox):
    """'/fox js "return 1+1"' has NO shell between the execute block
    and the handler — the quotes used to travel into the script and the
    whole thing became a JS string-literal statement (evaluated,
    discarded, every result null). One matched pair is stripped."""
    assert fox._fox_unquote_js('"return 1+1"') == "return 1+1"
    assert fox._fox_unquote_js("'return document.title'") == \
        "return document.title"
    # unmatched quotes are NOT stripped; the implicit-return wrap still
    # applies (the browser answers with an honest SyntaxError, never a
    # silent null)
    assert fox._fox_unquote_js('"start only') == 'return ("start only);'


def test_fox_js_unquote_adds_implicit_return_for_expressions(fox):
    """Marionette ExecuteScript takes a FUNCTION BODY — '1+1' has no
    return statement and evaluated to null. Plain expressions get an
    implicit return; statement-style scripts are left alone."""
    assert fox._fox_unquote_js("1+1") == "return (1+1);"
    assert fox._fox_unquote_js("document.title") == \
        "return (document.title);"
    assert fox._fox_unquote_js("var x = 1; return x;") == \
        "var x = 1; return x;"
    # window.stop() is a plain expression call — wrapped, result null
    assert fox._fox_unquote_js("window.stop();") == "return (window.stop(););"
    # quoted expression: quotes stripped AND return added
    assert fox._fox_unquote_js('"1+1"') == "return (1+1);"


def test_chrome_js_unquote_strips_surrounding_quotes(chrome):
    assert chrome._chrome_unquote_js('"return document.title"') == \
        "return document.title"
    assert chrome._chrome_unquote_js("document.title") == "document.title"
    # pathological matched pairs degrade honestly (SyntaxError from the
    # browser, never a silent null)
    assert chrome._chrome_unquote_js("'a'+'b'") == "a'+'b"


# ── /fox type and /chrome type quote handling (captcha session) ─────

def test_fox_type_unquote_text(fox):
    """/fox type input#ans "YBV3" used to type the quotes INTO the
    field (no shell in the plugin path — live captcha session
    2026-12-21: value now: "YBV3"). One matched pair is stripped."""
    assert fox._unquote_text('"YBV3"') == "YBV3"
    assert fox._unquote_text("'hello world'") == "hello world"
    assert fox._unquote_text("plain text") == "plain text"
    assert fox._unquote_text('"unclosed') == '"unclosed'
    assert fox._unquote_text("") == ""
    # inner quotes survive
    assert fox._unquote_text('say "hi" now') == 'say "hi" now'


def test_chrome_type_unquote_text(chrome):
    assert chrome._unquote_text('"YBV3"') == "YBV3"
    assert chrome._unquote_text("plain") == "plain"
    # starts AND ends with the quote char -> stripped (documented
    # tradeoff; typing such a payload verbatim is vanishingly rare)
    assert chrome._unquote_text('"a" and "b"') == 'a" and "b'
    # inner quotes in normal positions survive
    assert chrome._unquote_text('say "hi" now') == 'say "hi" now'
