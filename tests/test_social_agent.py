"""Hermetic unit tests for plugins/social_agent.py.

Story: GENERIC web automation framework — /web (open, find, click,
type, select, check, submit, read, extract, fill, upload, screenshot,
tabs, wait, js, search, monitor).  Works on ANY website: no
site-specific commands, no hardcoded site selectors.

Nothing here touches a real browser or network: browser connections
are mocked at the bridge level (navigate / eval_body / screenshot /
set_file / tabs), and the command surface is exercised through stub
plugin APIs.  Handlers must PRINT results and return None (Prism32
dispatch_capture contract).
"""
import importlib.util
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
def sa():
    return _load("social_agent")


class FakeRegistry:
    def __init__(self):
        self.registered = []

    def register(self, name, handler=None, **kw):
        self.registered.append((name, handler, kw))

    def get(self, name):
        for n, h, kw in self.registered:
            if n == name:
                return type("Cmd", (), {"name": n, "handler": h, **kw})()
        return None


class FakeAPI:
    def __init__(self):
        self.registry = FakeRegistry()
        self.context = []

    def inject_context(self, text):
        self.context.append(text)


class FakeBridge:
    """Mock browser connection: records calls, scripts results."""

    name = "fake"

    def __init__(self, results=None):
        self.navigations = []
        self.bodies = []
        self.shots = []
        self.files = []
        self._results = list(results or [])
        self.tab_rows = [{"title": "One", "url": "https://one.test",
                          "current": True},
                         {"title": "Two", "url": "https://two.test",
                          "current": False}]

    def navigate(self, url):
        self.navigations.append(url)
        return url

    def eval_body(self, body):
        self.bodies.append(body)
        if self._results:
            return self._results.pop(0)
        return {}

    def screenshot(self, path):
        self.shots.append(path)
        return path

    def set_file(self, selector, path):
        self.files.append((selector, path))
        return {"ok": True, "path": path, "size": 5}

    def tabs(self):
        return list(self.tab_rows)


@pytest.fixture()
def bridge(sa, monkeypatch):
    fb = FakeBridge()
    monkeypatch.setattr(sa, "_get_bridge", lambda prefer=None: fb)
    return fb


# ── T1: module exists and compiles ──────────────────────────────────

def test_web_module_exists_and_compiles():
    path = os.path.join(PLUGIN_DIR, "social_agent.py")
    assert os.path.isfile(path), "plugins/social_agent.py must exist"
    import py_compile
    py_compile.compile(path, doraise=True)


# ── Registration (generic /web only — no site-specific commands) ────

def test_register_declares_web_only(sa):
    api = FakeAPI()
    sa.register(api)
    names = [n for n, _, _ in api.registry.registered]
    assert names == ["web"], "only the generic /web command may register"
    handlers = {n: h for n, h, _ in api.registry.registered}
    assert handlers["web"] is sa.cmd_web
    for _, _, kw in api.registry.registered:
        assert kw.get("description"), "registered commands need descriptions"


def test_register_advertises_generic_capability(sa):
    api = FakeAPI()
    sa.register(api)
    assert api.context, "plugin must inject usage context at register()"
    blob = " ".join(api.context).lower()
    assert "/web" in blob
    assert "/reddit" not in blob and "/twitter" not in blob


def test_no_site_specific_functions_or_selectors(sa):
    """Complaint 3: the site-specific framework is GONE."""
    for gone in ("cmd_reddit", "cmd_twitter", "reddit_search",
                 "twitter_search", "reddit_post", "twitter_post"):
        assert not hasattr(sa, gone), "%s must be removed" % gone
    src = open(os.path.join(PLUGIN_DIR, "social_agent.py"),
               encoding="utf-8").read().lower()
    assert "reddit.com" not in src and "x.com/" not in src
    assert "tweetbutton" not in src and "post-title" not in src


def test_on_boot_reasserts_web_command(sa):
    """web_scraper.py also claims the 'web' alias (loads later,
    alphabetically).  on_boot must re-assert /web so the generic web
    subcommands survive plugin load order."""
    api = FakeAPI()
    sa.register(api)
    api2 = FakeAPI()
    if hasattr(sa, "on_boot"):
        sa.on_boot(api2)
        names = [n for n, _, _ in api2.registry.registered]
        assert "web" in names


# ── Handler contract + help ─────────────────────────────────────────

def test_handler_contract_prints_and_returns_none(sa, capsys):
    assert sa.cmd_web("", [], []) is None
    out = capsys.readouterr().out
    assert out.strip(), "cmd_web with no args must print usage"
    assert sa.cmd_web("frobnicate", [], []) is None
    out = capsys.readouterr().out
    assert "unknown" in out.lower() or "usage" in out.lower()


def test_help_lists_spec_command_surface(sa, capsys):
    sa.cmd_web("help", [], [])
    help_out = capsys.readouterr().out.lower()
    for token in ("open", "find", "click", "type", "submit", "read",
                  "extract", "fill", "upload", "screenshot", "tabs",
                  "wait", "js", "search", "monitor"):
        assert token in help_out, "/web help must document '%s'" % token


def test_errors_print_and_never_raise(sa, capsys, monkeypatch):
    """A dead/missing browser must degrade to a printed error."""
    def boom(prefer=None):
        raise sa.SocialError(
            "no controllable browser found - run /fox start or /chrome start")

    monkeypatch.setattr(sa, "_get_bridge", boom)
    for call in ("open https://x.test", "click h1", "type h1 hi",
                 "read", "js return 1", "search hi",
                 "extract https://x.test h1", "fill https://x.test f=1",
                 "upload input.f /tmp/x", "submit form", "tabs"):
        assert sa.cmd_web(call, [], []) is None
        out = capsys.readouterr().out
        assert out.lower().startswith("web:"), out


def test_cmd_web_delegates_bare_url_to_scrape(sa, capsys, monkeypatch):
    """Unknown subcommands fall through to /scrape when web_scraper is
    loaded (graceful merge)."""
    seen = []
    api = FakeAPI()

    def scrape_handler(self, rest, h, c):
        seen.append(rest)

    api.registry.register("scrape", scrape_handler)
    monkeypatch.setattr(sa, "api", api)
    assert sa.cmd_web("https://example.com/page", [], []) is None
    assert seen == ["https://example.com/page"]


# ── Argument parsing ────────────────────────────────────────────────

def test_parse_fields_key_values(sa):
    fields = sa.parse_fields(["name=Ada", "email=a@b.c", "bio=hello world"])
    assert fields == {"name": "Ada", "email": "a@b.c", "bio": "hello world"}
    # values may themselves contain '='
    assert sa.parse_fields(["q=a=b"]) == {"q": "a=b"}
    with pytest.raises(sa.SocialError):
        sa.parse_fields(["novalue"])


def test_parse_web_fill(sa):
    args = sa.parse_web_fill("https://x.test/f name=Ada email=a@b.c")
    assert args["url"] == "https://x.test/f"
    assert args["fields"] == {"name": "Ada", "email": "a@b.c"}
    with pytest.raises(sa.SocialError):
        sa.parse_web_fill("name=Ada")


def test_parse_web_extract(sa):
    args = sa.parse_web_extract("https://x.test h1.title")
    assert args == {"url": "https://x.test", "selector": "h1.title",
                    "attr": None}
    args = sa.parse_web_extract("https://x.test a.link href")
    assert args["attr"] == "href"
    with pytest.raises(sa.SocialError):
        sa.parse_web_extract("only-url-no-selector")


def test_parse_web_monitor(sa):
    args = sa.parse_web_monitor("https://x.test .price 30")
    assert args["url"] == "https://x.test"
    assert args["selector"] == ".price"
    assert args["interval"] == 30.0
    args = sa.parse_web_monitor("https://x.test .price")
    assert args["interval"] >= 5.0   # sane default
    with pytest.raises(sa.SocialError):
        sa.parse_web_monitor("https://x.test")


def test_parse_web_screenshot_optional_path(sa):
    args = sa.parse_web_screenshot("")
    assert args == {"url": None, "path": None}
    args = sa.parse_web_screenshot("/tmp/s.png")
    assert args == {"url": None, "path": "/tmp/s.png"}
    args = sa.parse_web_screenshot("https://x.test /tmp/s.png")
    assert args == {"url": "https://x.test", "path": "/tmp/s.png"}
    args = sa.parse_web_screenshot("https://x.test")
    assert args == {"url": "https://x.test", "path": None}


def test_parse_web_type_quoted_selector_and_plain(sa):
    args = sa.parse_web_type("input.q hello world")
    assert args == {"selector": "input.q", "text": "hello world"}
    args = sa.parse_web_type('"div.note textarea" -- multi word text')
    assert args["selector"] == "div.note textarea"
    assert args["text"] == "multi word text"
    with pytest.raises(sa.SocialError):
        sa.parse_web_type("")


def test_parse_web_find_action(sa):
    args = sa.parse_web_find("a.link href")
    assert args == {"selector": "a.link", "action": "href"}
    args = sa.parse_web_find("div.item")
    assert args == {"selector": "div.item", "action": "count"}
    args = sa.parse_web_find('"div.item > a" click')
    assert args == {"selector": "div.item > a", "action": "click"}
    with pytest.raises(sa.SocialError):
        sa.parse_web_find("")


# ── Core commands (mock browser connection) ─────────────────────────

def test_web_open_navigates_and_prints_title(bridge, sa, capsys):
    bridge._results.append({"url": "https://x.test/", "title": "X Test"})
    assert sa.cmd_web("open https://x.test", [], []) is None
    assert bridge.navigations == ["https://x.test"]
    out = capsys.readouterr().out
    assert "opened" in out and "X Test" in out


def test_web_find_count_and_text(bridge, sa, capsys):
    bridge._results.append({"count": 3, "items": ["A", "B"],
                            "exists": True, "clicked": None})
    assert sa.cmd_web("find div.item", [], []) is None
    out = capsys.readouterr().out
    assert "3 match" in out and "A" in out and "B" in out
    bridge._results.append({"count": 1, "items": ["href1"],
                            "exists": True, "clicked": None})
    assert sa.cmd_web("find a.link href", [], []) is None
    assert "href1" in capsys.readouterr().out


def test_web_find_unknown_action_errors(sa):
    """The primitive rejects unknown actions; the command layer treats
    an unrecognized trailing word as part of the selector."""
    with pytest.raises(sa.SocialError):
        sa.find_elements("div", "frobnicate")


def test_web_click_clicks_first_match(bridge, sa, capsys):
    bridge._results.append({"clicked": "button.go", "index": 1, "total": 2,
                            "tag": "button", "text": "Go"})
    assert sa.cmd_web("click button.go", [], []) is None
    assert "clicked" in "".join(bridge.bodies)
    assert "clicked" in capsys.readouterr().out.lower()


def test_web_type_types_into_any_input(bridge, sa, capsys):
    bridge._results.append({"set": "input.q", "value": "hello world",
                            "tag": "input"})
    assert sa.cmd_web("type input.q hello world", [], []) is None
    script = "".join(bridge.bodies)
    assert "hello world" in script and "input.q" in script
    assert "hello world" in capsys.readouterr().out


def test_web_select_selects_option(bridge, sa, capsys):
    bridge._results.append({"selected": "select#country", "value": "de",
                            "text": "Germany"})
    assert sa.cmd_web("select select#country Germany", [], []) is None
    script = "".join(bridge.bodies)
    assert "Germany" in script and "selectedIndex" in script
    assert "Germany" in capsys.readouterr().out


def test_web_check_toggles_checkbox(bridge, sa, capsys):
    bridge._results.append({"checked": "#agree", "value": True,
                            "type": "checkbox"})
    assert sa.cmd_web("check #agree on", [], []) is None
    script = "".join(bridge.bodies)
    assert "checkbox" in script
    assert "checked" in capsys.readouterr().out.lower()


def test_web_submit_submits_any_form(bridge, sa, capsys):
    bridge._results.append({"submitted": True, "via": "requestSubmit",
                            "form": "login"})
    assert sa.cmd_web("submit form#login", [], []) is None
    script = "".join(bridge.bodies)
    assert "requestSubmit" in script
    assert "submitted" in capsys.readouterr().out.lower()


def test_web_read_page_and_element(bridge, sa, capsys):
    bridge._results.append({"text": "page body text", "count": 1})
    assert sa.cmd_web("read", [], []) is None
    assert "page body text" in capsys.readouterr().out
    bridge._results.append({"text": "elem text", "count": 1})
    assert sa.cmd_web("read h1", [], []) is None
    assert "elem text" in capsys.readouterr().out


def test_web_extract(bridge, sa, capsys):
    bridge._results.append({"items": ["One", "Two"]})
    assert sa.cmd_web("extract https://x.test h2", [], []) is None
    assert bridge.navigations[0] == "https://x.test"
    out = capsys.readouterr().out
    assert "One" in out and "Two" in out


def test_web_fill_fills_and_submits(bridge, sa, capsys):
    bridge._results.append({"filled": ["name", "email"],
                            "missing": ["nope"], "file": []})
    bridge._results.append({"clicked": "input[type=\"submit\"]"})
    assert sa.cmd_web("fill https://x.test/f name=Ada email=a@b.c nope=z",
                      [], []) is None
    script = "".join(bridge.bodies)
    assert "name" in script and "Ada" in script
    assert "email" in script and "a@b.c" in script
    out = capsys.readouterr().out.lower()
    assert "name" in out and "nope" in out     # filled + missing reported


def test_web_upload_sets_file_input(bridge, sa, monkeypatch, capsys):
    monkeypatch.setattr(sa, "_is_file", lambda p: p == "/tmp/doc.pdf")
    assert sa.cmd_web("upload input[type=file] /tmp/doc.pdf", [], []) is None
    assert bridge.files and bridge.files[0][1] == "/tmp/doc.pdf"
    assert "uploaded" in capsys.readouterr().out.lower()


def test_web_screenshot_current_page(bridge, sa, capsys):
    assert sa.cmd_web("screenshot /tmp/shot.png", [], []) is None
    assert bridge.navigations == []        # current page — no navigation
    assert bridge.shots == ["/tmp/shot.png"]
    assert "screenshot saved" in capsys.readouterr().out


def test_web_tabs_lists_tabs(bridge, sa, capsys):
    assert sa.cmd_web("tabs", [], []) is None
    out = capsys.readouterr().out
    assert "2 tab(s)" in out and "One" in out and "Two" in out
    assert "* 1." in out                    # current tab marked


def test_web_wait_found_and_not_found(sa, monkeypatch):
    fb = FakeBridge(results=[False, True])
    monkeypatch.setattr(sa, "_get_bridge", lambda prefer=None: fb)
    res = sa.wait_for(".item", 5.0)
    assert res["found"] is True
    fb2 = FakeBridge(results=[False, False, False, False])
    monkeypatch.setattr(sa, "_get_bridge", lambda prefer=None: fb2)
    res = sa.wait_for(".never", 0.2)
    assert res["found"] is False


def test_web_js_executes(bridge, sa, capsys):
    bridge._results.append({"answer": 42})
    assert sa.cmd_web("js return {answer: 42}", [], []) is None
    assert "answer" in "".join(bridge.bodies)
    assert "42" in capsys.readouterr().out


def test_web_search_auto_detects_search_box(bridge, sa, capsys):
    bridge._results.append({"searched": True,
                            "box": "input[type=\"search\"]",
                            "query": "prisms",
                            "submitted": "enter"})
    bridge._results.append({"url": "https://site.test/search?q=prisms",
                            "title": "Results"})
    assert sa.cmd_web("search prisms", [], []) is None
    script = "".join(bridge.bodies)
    # generic detection — no site names anywhere
    assert "input[type=" in script and "searchbox" in script
    assert "prisms" in script
    out = capsys.readouterr().out.lower()
    assert "searched" in out


def test_web_monitor_start_and_stop(bridge, sa, capsys):
    bridge._results.append({"count": 1, "text": "a"})   # baseline snapshot
    assert sa.cmd_web("monitor https://x.test .item 3600", [], []) is None
    assert "monitor" in capsys.readouterr().out.lower()
    names = list(getattr(sa, "_MONITORS", {}))
    assert names, "monitor must be registered in _MONITORS"
    assert sa.cmd_web("monitor stop", [], []) is None
    assert not getattr(sa, "_MONITORS", {})


def test_monitor_check_detects_change(sa):
    snaps = [{"count": 1, "text": "before"},
             {"count": 1, "text": "after"}]
    fb = FakeBridge(results=list(snaps))
    mon = sa._Monitor("t", "https://x.test", ".item", 3600.0,
                      lambda: fb)
    first = mon.check()
    second = mon.check()
    assert first[0] in ("baseline", "same")
    assert second[0] == "changed"
    assert second[1]["text"] == "after"
    mon.stop()


# ── Generic form filler / primitives API ────────────────────────────

def test_fill_form_returns_report(sa, monkeypatch):
    fb = FakeBridge(results=[{"filled": ["name"], "missing": ["gone"],
                              "file": []},
                             {"clicked": "button[type=\"submit\"]"}])
    monkeypatch.setattr(sa, "_get_bridge", lambda prefer=None: fb)
    report = sa.fill_form("https://x.test/f", {"name": "Ada", "gone": "?"},
                          submit=True)
    assert report["filled"] == ["name"]
    assert report["missing"] == ["gone"]
    assert fb.navigations == ["https://x.test/f"]


def test_fill_form_handles_file_upload(sa, monkeypatch, tmp_path):
    img = tmp_path / "pic.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")
    fb = FakeBridge(results=[{"filled": [], "missing": [],
                              "file": ["avatar"]},
                             {"clicked": "button[type=\"submit\"]"}])
    monkeypatch.setattr(sa, "_get_bridge", lambda prefer=None: fb)
    report = sa.fill_form("https://x.test/f",
                          {"avatar": str(img)}, submit=False)
    assert report["file"] == ["avatar"]
    assert fb.files and fb.files[0][1] == str(img)
    assert not any("submit" in b for b in fb.bodies)  # submit=False


def test_fill_form_requires_fields(sa):
    with pytest.raises(sa.SocialError):
        sa.fill_form("https://x.test", {})


def test_smart_form_detection_covers_name_label_aria_class(sa):
    """Auto-detect fields by name, placeholder, label, aria-label and
    CSS class — the spec'd generic lookup chain."""
    body = sa._js_fill_fields({"x": "1"})
    for token in ('[name="', "[placeholder=", "[aria-label=",
                  "label", "classList", "htmlFor"):
        assert token in body, "form detection must try %s" % token


def test_element_primitives_embed_arguments_safely(sa):
    # json-embedding: quotes are escaped, unicode is \u-escaped
    assert 'div \\"quoted\\"' in sa._js_click('div "quoted"')
    assert "he\\u00e9" in sa._js_type("input", "he\u00e9")
    assert "var want = false;" in sa._js_check("#x", False)
    assert "outerHTML" in sa._js_find("p", "html")


def test_open_click_type_submit_require_arguments(sa):
    with pytest.raises(sa.SocialError):
        sa.open_url("")
    with pytest.raises(sa.SocialError):
        sa.click_element("")
    with pytest.raises(sa.SocialError):
        sa.type_text("", "x")
    with pytest.raises(sa.SocialError):
        sa.submit_form("")
    with pytest.raises(sa.SocialError):
        sa.upload_file("", "/tmp/x")
    with pytest.raises(sa.SocialError):
        sa.run_js("")
    with pytest.raises(sa.SocialError):
        sa.site_search("")


def test_click_element_raises_when_no_match(sa, monkeypatch):
    fb = FakeBridge(results=[{"clicked": None, "error": "no element matches"}])
    monkeypatch.setattr(sa, "_get_bridge", lambda prefer=None: fb)
    with pytest.raises(sa.SocialError):
        sa.click_element(".missing")


def test_upload_file_missing_path_raises(sa, monkeypatch):
    fb = FakeBridge()
    monkeypatch.setattr(sa, "_get_bridge", lambda prefer=None: fb)
    with pytest.raises(sa.SocialError):
        sa.upload_file("input.f", "/definitely/not/a/file")


# ── Browser detection + bridge contracts ────────────────────────────

def test_detect_browser_ports(sa, monkeypatch):
    """firefox only when a PROFILE-VERIFIED controllable Firefox is up
    (a bare Marionette listener may be the operator's everyday browser
    — never claim it); chrome via the CDP port; else None."""
    monkeypatch.setattr(sa, "_firefox_controllable", lambda: True)
    monkeypatch.setattr(sa, "_port_open",
                        lambda host, port, timeout=0.4: port == 9222)
    assert sa.detect_browser() == "firefox"
    monkeypatch.setattr(sa, "_firefox_controllable", lambda: False)
    assert sa.detect_browser() == "chrome"
    monkeypatch.setattr(sa, "_port_open",
                        lambda host, port, timeout=0.4: False)
    assert sa.detect_browser() is None


class _FakeFoxMod:
    """Minimal firefox_browser surface for _firefox_controllable."""
    AUTOMATION_PROFILE = "/tmp/prism32_browser"

    def __init__(self, state, capabilities):
        self._state = state
        self.caps = capabilities

    def _read_state(self):
        return self._state

    def _default_port(self):
        return self._state.get("port", 2828)

    class _Conn:
        def __init__(self, caps):
            self.capabilities = caps

        def close(self):
            pass

    def _Marionette(self, host, port):
        return self._Conn(self.caps)

    @staticmethod
    def _dig_profile(caps):
        return caps.get("moz:profile", "")

    @staticmethod
    def _is_default_profile(path):
        return path == "/home/op/.mozilla/firefox/abcd.default"


def test_firefox_controllable_rejects_bare_everyday_listener(sa, monkeypatch):
    """A live Marionette on the default port with NO recorded session is
    the operator's everyday browser (e.g. still on 2828 from the
    patched-launcher days) — must NOT be claimed as controllable."""
    fake = _FakeFoxMod(state={}, capabilities={
        "moz:profile": "/home/op/.mozilla/firefox/abcd.default"})
    monkeypatch.setattr(sa, "_load_sibling", lambda name: fake)
    monkeypatch.setattr(sa, "_port_open",
                        lambda host, port, timeout=0.4: True)
    assert sa._firefox_controllable() is False


def test_firefox_controllable_accepts_automation_window(sa, monkeypatch):
    fake = _FakeFoxMod(state={"port": 2829, "profile": "/tmp/prism32_browser"},
                       capabilities={"moz:profile": "/tmp/prism32_browser"})
    monkeypatch.setattr(sa, "_load_sibling", lambda name: fake)
    monkeypatch.setattr(sa, "_port_open",
                        lambda host, port, timeout=0.4: True)
    assert sa._firefox_controllable() is True


def test_firefox_controllable_accepts_default_opt_in(sa, monkeypatch):
    """/fox start default records the opt-in: the everyday profile is
    then (and only then) controllable."""
    fake = _FakeFoxMod(state={"port": 2828, "profile": "default"},
                       capabilities={
                           "moz:profile":
                               "/home/op/.mozilla/firefox/abcd.default"})
    monkeypatch.setattr(sa, "_load_sibling", lambda name: fake)
    monkeypatch.setattr(sa, "_port_open",
                        lambda host, port, timeout=0.4: True)
    assert sa._firefox_controllable() is True


def test_firefox_controllable_rejects_mismatched_recording(sa, monkeypatch):
    """State records the automation window but a DIFFERENT browser
    answers (stale port): refuse — never drive an unidentified browser."""
    fake = _FakeFoxMod(state={"port": 2828, "profile": "/tmp/prism32_browser"},
                       capabilities={
                           "moz:profile":
                               "/home/op/.mozilla/firefox/abcd.default"})
    monkeypatch.setattr(sa, "_load_sibling", lambda name: fake)
    monkeypatch.setattr(sa, "_port_open",
                        lambda host, port, timeout=0.4: True)
    assert sa._firefox_controllable() is False


def test_firefox_controllable_no_listener(sa, monkeypatch):
    fake = _FakeFoxMod(state={"port": 2829},
                       capabilities={"moz:profile": "/tmp/prism32_browser"})
    monkeypatch.setattr(sa, "_load_sibling", lambda name: fake)
    monkeypatch.setattr(sa, "_port_open",
                        lambda host, port, timeout=0.4: False)
    assert sa._firefox_controllable() is False


def test_bridge_wrappers_use_execute_script_contracts(sa, monkeypatch):
    """FoxBridge.eval_body -> WebDriver:ExecuteScript (return-wrapped);
    ChromeBridge.eval_body -> Runtime.evaluate via chrome_browser._js,
    which natively accepts function-body style ('var x = ...; return x')
    and wraps it exactly once (_js_wrap).  The bridge must NOT pre-wrap:
    that made _js_wrap wrap the IIFE a second time and the outer
    wrapper dropped the value (every /web find/read returned None)."""
    calls = []

    class FoxMod:
        @staticmethod
        def _js(script, args=None):
            calls.append(("fox", script))
            return {"ok": True}

    class ChromeMod:
        @staticmethod
        def _js(expression):
            calls.append(("chrome", expression))
            return {"ok": True}

    fox = sa._FoxBridge(FoxMod)
    assert fox.eval_body("return 1;") == {"ok": True}
    assert "return (function(){" in calls[-1][1]
    chrome = sa._ChromeBridge(ChromeMod)
    assert chrome.eval_body("return 1;") == {"ok": True}
    # The body reaches chrome_browser._js UNWRAPPED — _js_wrap there
    # handles the statement-style wrapping itself, exactly once.
    assert calls[-1] == ("chrome", "return 1;")


def test_fox_bridge_tabs_never_steal_focus(sa):
    """Tab enumeration must pass focus: False to SwitchToWindow — the
    operator's window focus is sacred (their media playback)."""
    calls = []

    class FoxMod:
        @staticmethod
        def _call(name, params=None):
            calls.append((name, params))
            if name == "WebDriver:GetWindowHandles":
                return ["h1", "h2"]
            if name == "WebDriver:GetWindowHandle":
                return "h1"
            return {"value": None}

        @staticmethod
        def _page_title():
            return "T"

        @staticmethod
        def _page_url():
            return "u"

    rows = sa._FoxBridge(FoxMod).tabs()
    switches = [p for n, p in calls
                if n == "WebDriver:SwitchToWindow"]
    assert switches, "tabs must switch to enumerate"
    assert all(p.get("focus") is False for p in switches), \
        "SwitchToWindow must always use focus: False"
    assert len(rows) == 2 and rows[0]["current"] is True


def test_js_search_detection_is_site_agnostic(sa):
    body = sa._js_search("hello")
    for token in ('input[type="search"]', "searchbox",
                  "aria-label", "placeholder", "requestSubmit"):
        assert token in body, "search detection must cover %s" % token
    assert "reddit" not in body.lower() and "twitter" not in body.lower()
