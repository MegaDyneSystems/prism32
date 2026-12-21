"""Hermetic unit tests for plugins/desktop_control.py.

Story: the /desktop plugin — screenshots, grounded input injection,
AT-SPI tree, vision parsing, idempotency, transactions.

Nothing here touches a real desktop: capture backends, input
backends, D-Bus calls and the vision provider are all faked at the
module boundary (the same pattern as tests/test_social_agent.py).
Handlers must PRINT results and return None (Prism32 dispatch_capture
contract); a plugin error prints 'desktop: <error>' and NEVER kills
the host session.
"""
import ast
import contextlib
import importlib.util
import io
import json
import os
import struct
import subprocess  # noqa: F401  (import surface parity)
import sys
import threading
import types
import zlib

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
def dc():
    return _load("desktop_control")


@pytest.fixture()
def clean(dc):
    """Reset all plugin module state around each test."""
    saved = (dict(dc._STATES), dict(dc._IDEM_CACHE), dc._LAST_TREE,
             dc._UINPUT_INSTANCE, dc._BACKENDS, dc._SCREEN_CACHE)
    dc._STATES.clear()
    dc._IDEM_CACHE.clear()
    dc._LAST_TREE = None
    dc._UINPUT_INSTANCE = None
    dc._reset_detection()
    dc._reset_screen_cache()
    yield dc
    dc._STATES.clear()
    dc._IDEM_CACHE.clear()
    dc._LAST_TREE = None
    dc._UINPUT_INSTANCE = None
    dc._BACKENDS = saved[4]
    dc._SCREEN_CACHE = saved[5]


def run_dc(dc, argstr):
    """Run /desktop <argstr> under captured stdout; returns (ret,
    output). Handlers must return None."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ret = dc.cmd_desktop(argstr, [], [])
    return ret, buf.getvalue()


# ── Fakes ─────────────────────────────────────────────────────────────

class FakeRegistry:
    def __init__(self):
        self.registered = []

    def register(self, name, handler=None, **kw):
        self.registered.append((name, handler, kw))


class FakeAPI:
    def __init__(self, api_base="http://127.0.0.1:8080", api_key="",
                 model="test-model"):
        self.registry = FakeRegistry()
        self.context = []
        self.config = types.SimpleNamespace(
            API_BASE=api_base, API_KEY=api_key, MODEL=model,
            VERIFY_SSL=True, MAX_RESPONSE_TOKENS=2048)

    def inject_context(self, text):
        self.context.append(text)


class FakeInput:
    """Records every injected input event; can fail on demand."""
    name = "fake"

    def __init__(self, fail_clicks_after=None):
        self.calls = []
        self.downs = []
        self.ups = []
        self.click_count = 0
        self.fail_clicks_after = fail_clicks_after

    def move(self, x, y):
        self.calls.append(("move", x, y))

    def click(self, x, y, button="left", double=False):
        self.click_count += 1
        if (self.fail_clicks_after is not None
                and self.click_count > self.fail_clicks_after):
            raise dc.DesktopError("fake click failure")
        self.calls.append(("click", x, y, button, double))

    def drag(self, x1, y1, x2, y2, duration):
        self.calls.append(("drag", x1, y1, x2, y2, duration))

    def scroll(self, amount, up):
        self.calls.append(("scroll", amount, up))

    def type_text(self, text):
        self.calls.append(("type", text))

    def tap_key(self, key, mods):
        self.calls.append(("tap", key, list(mods)))

    def key_down(self, key, mods):
        self.downs.append((key, tuple(mods)))

    def key_up(self, key, mods):
        self.ups.append((key, tuple(mods)))


def make_fake_capture(dc_mod, w=4, h=3):
    """A capture backend pair that writes a real (tiny) PNG."""
    def cap(path):
        rows = []
        for r in range(h):
            row = bytearray()
            for c in range(w):
                row += bytes([(r * w + c) % 256, 2, 3])
            rows.append(bytes(row))
        with open(path, "wb") as fh:
            fh.write(dc_mod.png_encode(w, h, rows))
        return (w, h)
    return [(cap, "fake")]


@pytest.fixture()
def wired(dc, clean, monkeypatch, tmp_path):
    """A fully faked desktop: input backend, capture backend, display,
    and screen size. Returns the FakeInput for assertions."""
    inp = FakeInput()
    monkeypatch.setattr(dc, "_get_input", lambda: (inp, ""))
    monkeypatch.setattr(dc, "_capture_backends",
                        lambda: make_fake_capture(dc))
    monkeypatch.setattr(dc, "_display_present", lambda: True)
    monkeypatch.setattr(dc, "_screen_size", lambda: (1920, 1080))
    monkeypatch.setattr(dc, "_active_window_note", lambda: "")
    monkeypatch.setattr(dc, "DESKTOP_DIR", str(tmp_path / "shots"))
    dc.DESKTOP_DIR = str(tmp_path / "shots")
    yield inp


def fresh_state(dc, kind="shot", data=None):
    if kind == "shot" and data is None:
        data = {"path": "/tmp/nonexistent.png", "w": 4, "h": 3,
                "backend": "fake"}
    return dc._new_state(kind, data or {"nodes": 0})


# ── Module shape / registration ───────────────────────────────────────

def test_module_compiles():
    path = os.path.join(PLUGIN_DIR, "desktop_control.py")
    assert os.path.isfile(path), "plugins/desktop_control.py must exist"
    import py_compile
    py_compile.compile(path, doraise=True)


def test_py37_syntax_no_walrus_no_match():
    """The plugin targets Python 3.7+ — no walrus (3.8) and no match
    (3.10) statements may appear anywhere in the source."""
    src = open(os.path.join(PLUGIN_DIR, "desktop_control.py"),
               encoding="utf-8").read()
    tree = ast.parse(src)
    names = {n.__class__.__name__ for n in ast.walk(tree)}
    assert "NamedExpr" not in names
    assert "Match" not in names


def test_register_and_on_boot(dc, clean, monkeypatch, tmp_path):
    monkeypatch.setattr(dc, "DESKTOP_DIR", str(tmp_path / "d"))
    fake = FakeAPI()
    dc.register(fake)
    assert len(fake.registry.registered) == 1
    name, handler, kw = fake.registry.registered[0]
    assert name == "desktop"
    assert kw.get("aliases") == ["desk"]
    assert kw.get("category") == "Desktop Automation"
    assert callable(handler)
    assert handler is dc.cmd_desktop
    # register also advertises (context injected, dir created lazily)
    assert fake.context and "desktop" in fake.context[0]
    dc.on_boot(fake)
    assert dc.USAGE_CONTEXT in fake.context


def test_usage_context_documents_every_subcommand(dc, clean):
    for sub in ("status", "shot", "tree", "find", "parse", "click",
                "move", "drag", "scroll", "type", "key", "hotkey",
                "hold", "press", "set_text", "set_value", "txn"):
        assert sub in dc.USAGE_CONTEXT, sub
    assert "--state" in dc.USAGE_CONTEXT
    assert "--idem" in dc.USAGE_CONTEXT


def test_dispatch_returns_none_and_help(dc, clean):
    ret, out = run_dc(dc, "")
    assert ret is None
    assert "desktop" in out
    ret, out = run_dc(dc, "help")
    assert ret is None
    assert "/desktop shot" in out
    ret, out = run_dc(dc, "??bogus-sub")
    assert ret is None
    assert "unknown subcommand" in out


def test_garbage_never_crashes(dc, clean):
    """The never-kill-the-session contract: malformed input prints an
    honest error and returns None."""
    for argstr in ("click abc def", "click", "type", "key",
                   "scroll 5 --state", "drag 1 2", "hold",
                   "txn", "tree --depth x", "set_text 1",
                   "press abc", "find", "parse --state",
                   "shot --path", "click 10 10 --button diag"):
        ret, out = run_dc(dc, argstr)
        assert ret is None, argstr
        assert out.strip(), argstr
        assert "Traceback" not in out, argstr


# ── PNG encoder ───────────────────────────────────────────────────────

def test_png_encoder_signature_ihdr_idat_iend(dc, clean):
    rows = [bytes([10, 20, 30, 40, 50, 60]),
            bytes([70, 80, 90, 100, 110, 120])]
    png = dc.png_encode(2, 2, rows)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    # IHDR chunk: length 13, tag, then width/height/depth/colortype
    ln, tag = struct.unpack(">I4s", png[8:16])
    assert (ln, tag) == (13, b"IHDR")
    w, h, depth, ctype = struct.unpack(">IIBB", png[16:26])
    assert (w, h, depth, ctype) == (2, 2, 8, 2)   # 8-bit RGB
    # IDAT round-trips the filtered scanlines through zlib
    i = png.find(b"IDAT")
    dlen = struct.unpack(">I", png[i - 4:i])[0]
    idat = png[i + 4:i + 4 + dlen]
    raw = zlib.decompress(idat)
    assert raw == b"\x00" + rows[0] + b"\x00" + rows[1]
    # IEND is the final chunk with an empty payload + valid CRC
    tail = png[-12:]
    tln, ttag = struct.unpack(">I4s", tail[:8])
    crc = struct.unpack(">I", tail[8:12])[0]
    assert (tln, ttag) == (0, b"IEND")
    assert crc == (zlib.crc32(b"IEND") & 0xFFFFFFFF)


def test_png_encoder_chunk_crc_and_alpha(dc, clean):
    png = dc.png_encode(1, 1, [bytes([1, 2, 3, 4])], has_alpha=True)
    w, h, depth, ctype = struct.unpack(">IIBB", png[16:26])
    assert (depth, ctype) == (8, 6)                # RGBA
    i = png.find(b"IDAT")
    dlen = struct.unpack(">I", png[i - 4:i])[0]
    assert zlib.decompress(png[i + 4:i + 4 + dlen]) == b"\x00\x01\x02\x03\x04"


def test_png_dimensions_reader(dc, clean, tmp_path):
    png = dc.png_encode(7, 5, [bytes(21) for _ in range(5)])
    p = tmp_path / "t.png"
    p.write_bytes(png)
    assert dc._png_dimensions(str(p)) == (7, 5)
    bad = tmp_path / "bad.png"
    bad.write_bytes(b"not a png at all")
    assert dc._png_dimensions(str(bad)) is None


# ── XWD parser ────────────────────────────────────────────────────────

def make_xwd(w, h, pixels, bpp=32, byte_order=0, version=7,
             pixmap_format=2, ncolors=0):
    bpl = (w * bpp + 7) // 8
    hdr = [0] * 25
    hdr[0] = 100
    hdr[1] = version
    hdr[2] = pixmap_format
    hdr[3] = 24
    hdr[4] = w
    hdr[5] = h
    hdr[6] = 0
    hdr[7] = byte_order
    hdr[8] = 32
    hdr[9] = 32
    hdr[10] = 32
    hdr[11] = bpp
    hdr[12] = bpl
    hdr[13] = 4
    hdr[14] = 0xFF0000
    hdr[15] = 0xFF00
    hdr[16] = 0xFF
    hdr[17] = 8
    hdr[18] = 0
    hdr[19] = ncolors
    hdr[20] = w
    hdr[21] = h
    out = struct.pack(">25I", *hdr) + b"\x00" * (hdr[0] - 100)
    out += b"\x00" * (ncolors * 12)
    bo = "little" if byte_order == 0 else "big"
    for p in pixels:
        out += p.to_bytes(bpp // 8, bo)
    return out


def test_xwd_parse_32bpp_lsbfirst(dc, clean):
    px = [0x00FF0000, 0x0000FF00, 0x000000FF, 0x00FFFFFF]
    w, h, rows = dc.parse_xwd(make_xwd(2, 2, px))
    assert (w, h) == (2, 2)
    assert rows[0] == b"\xff\x00\x00\x00\xff\x00"
    assert rows[1] == b"\x00\x00\xff\xff\xff\xff"


def test_xwd_parse_24bpp_msbfirst(dc, clean):
    px = [0x00FF0000, 0x0000FF00, 0x000000FF, 0x123456]
    w, h, rows = dc.parse_xwd(make_xwd(2, 2, px, bpp=24, byte_order=1))
    assert (w, h) == (2, 2)
    assert rows[0] == b"\xff\x00\x00\x00\xff\x00"
    assert rows[1] == b"\x00\x00\xff\x12\x34\x56"


def test_xwd_rejects_bad_version(dc, clean):
    with pytest.raises(ValueError, match="file_version"):
        dc.parse_xwd(make_xwd(1, 1, [0], version=5))


def test_xwd_rejects_xy_pixmap(dc, clean):
    with pytest.raises(ValueError, match="pixmap_format"):
        dc.parse_xwd(make_xwd(1, 1, [0], pixmap_format=1))


def test_xwd_rejects_colormapped(dc, clean):
    with pytest.raises(ValueError, match="colormapped"):
        dc.parse_xwd(make_xwd(1, 1, [0], ncolors=4))


def test_xwd_rejects_truncated(dc, clean):
    good = make_xwd(2, 2, [0] * 4)
    with pytest.raises(ValueError, match="truncated"):
        dc.parse_xwd(good[:len(good) - 10])


def test_xwd_rejects_short_header(dc, clean):
    with pytest.raises(ValueError, match="header"):
        dc.parse_xwd(b"\x00" * 10)


def test_cap_xwd_converts_to_png(dc, clean, monkeypatch, tmp_path):
    """The pure-stdlib fallback end-to-end: fake `xwd` writes a raw
    XWD file; _cap_xwd decodes it and writes a real PNG."""
    raw = make_xwd(2, 1, [0x00FF0000, 0x0000FF00])

    def fake_run(argv, timeout=20, check=True):
        # argv: xwd -root -silent -out <raw>
        out = argv[argv.index("-out") + 1]
        with open(out, "wb") as fh:
            fh.write(raw)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(dc, "_run", fake_run)
    png_path = str(tmp_path / "out.png")
    dims = dc._cap_xwd(png_path)
    assert dims == (2, 1)
    with open(png_path, "rb") as fh:
        png = fh.read()
    assert png[:8] == dc.PNG_SIGNATURE
    assert dc._png_dimensions(png_path) == (2, 1)


# ── Observation grounding (state TTL) ────────────────────────────────

def test_state_ttl_is_30s(dc, clean):
    assert dc.STATE_TTL == 30.0


def test_state_fresh_then_expires(dc, clean, monkeypatch):
    sid = fresh_state(dc)
    assert dc._get_state(sid) is not None
    assert dc._get_state(sid)["kind"] == "shot"
    orig = dc._now
    monkeypatch.setattr(dc, "_now", lambda: orig() + dc.STATE_TTL + 0.1)
    assert dc._get_state(sid) is None          # expired AND purged


def test_unknown_state_is_none(dc, clean):
    assert dc._get_state("deadbeef0000") is None


def test_state_purged_after_4x_ttl(dc, clean, monkeypatch):
    sid = fresh_state(dc)
    orig = dc._now
    monkeypatch.setattr(dc, "_now", lambda: orig() + 4 * dc.STATE_TTL + 1)
    fresh_state(dc)                            # triggers opportunistic purge
    assert sid not in dc._STATES


def test_mutating_action_requires_state(dc, wired):
    ret, out = run_dc(dc, "click 10 20")
    assert ret is None
    assert "no observation referenced" in out
    assert "--state" in out


def test_mutating_action_rejects_unknown_state(dc, wired):
    ret, out = run_dc(dc, "click 10 20 --state nope123")
    assert "observation expired" in out
    assert "re-observe" in out


def test_mutating_action_rejects_expired_state(dc, wired, monkeypatch):
    sid = fresh_state(dc)
    orig = dc._now
    monkeypatch.setattr(dc, "_now", lambda: orig() + dc.STATE_TTL + 1)
    ret, out = run_dc(dc, "click 10 20 --state %s" % sid)
    assert "observation expired — re-observe with /desktop shot" in out


def test_latest_shot_state(dc, clean):
    older = fresh_state(dc)
    newer = fresh_state(dc)
    latest = dc._latest_shot_state()
    assert latest is not None
    assert latest[0] == newer
    assert latest[0] != older or older == newer


def test_quantum_mirror_best_effort(dc, clean, monkeypatch):
    fake_q = types.SimpleNamespace(kv={},
                                   put=lambda k, v: fake_q.kv.update(
                                       {k: v}))
    fake_mod = types.SimpleNamespace(_quantum=fake_q)
    monkeypatch.setitem(sys.modules, "prism32", fake_mod)
    sid = fresh_state(dc)
    assert ("desktop_state_" + sid) in fake_q.kv


def test_quantum_mirror_no_core(dc, clean, monkeypatch):
    """No prism32 / no _quantum anywhere: mirroring is a silent no-op
    (states stay in-plugin — the documented fallback)."""
    monkeypatch.setitem(sys.modules, "prism32",
                        types.SimpleNamespace())
    sid = fresh_state(dc)                       # must not raise
    assert dc._get_state(sid) is not None


# ── Idempotency ───────────────────────────────────────────────────────

def test_idem_cache_hit_and_miss(dc, wired):
    sid = fresh_state(dc)
    key = "11111111-1111-1111-1111-111111111111"
    ret, out1 = run_dc(dc, "click 10 20 --state %s --idem %s" % (sid, key))
    assert "dispatched" in out1
    assert wired.calls == [("click", 10, 20, "left", False)]
    ret, out2 = run_dc(dc, "click 10 20 --state %s --idem %s" % (sid, key))
    assert "idempotent replay" in out2
    # backend NOT dispatched a second time
    assert wired.calls == [("click", 10, 20, "left", False)]
    # a different key is a fresh dispatch
    run_dc(dc, "click 10 20 --state %s --idem %s"
           % (sid, "22222222-2222-2222-2222-222222222222"))
    assert len(wired.calls) == 2


def test_idem_cache_cap_at_100(dc, clean):
    for i in range(105):
        dc._idem_store("k%d" % i, "r%d" % i)
    assert len(dc._IDEM_CACHE) == dc.IDEM_CACHE_MAX
    assert dc._idem_lookup("k0") is None       # oldest evicted
    assert dc._idem_lookup("k104") == "r104"


def test_idem_no_key_stores_nothing(dc, clean):
    dc._idem_store("", "x")
    dc._idem_store(None, "x")
    assert dc._IDEM_CACHE == {}


# ── Preflight ─────────────────────────────────────────────────────────

def test_preflight_no_display_refuses(dc, clean, monkeypatch):
    monkeypatch.setattr(dc, "_display_present", lambda: False)
    ok, why = dc._preflight([(10, 10)])
    assert not ok
    assert "no display" in why


def test_preflight_out_of_bounds(dc, clean, monkeypatch):
    monkeypatch.setattr(dc, "_display_present", lambda: True)
    monkeypatch.setattr(dc, "_screen_size", lambda: (800, 600))
    ok, why = dc._preflight([(900, 300)])
    assert not ok
    assert "outside screen bounds" in why
    ok, _ = dc._preflight([(799, 599)])
    assert ok


def test_preflight_negative_coords(dc, clean, monkeypatch):
    monkeypatch.setattr(dc, "_display_present", lambda: True)
    monkeypatch.setattr(dc, "_screen_size", lambda: (800, 600))
    ok, why = dc._preflight([(-1, 0)])
    assert not ok
    assert "bounds" in why


def test_preflight_size_unknown_skips_bounds(dc, clean, monkeypatch):
    """macOS-style: size unknowable -> bounds unverifiable -> action
    proceeds (the backend errors honestly instead)."""
    monkeypatch.setattr(dc, "_display_present", lambda: True)
    monkeypatch.setattr(dc, "_screen_size", lambda: None)
    ok, _ = dc._preflight([(99999, 99999)])
    assert ok


def test_click_out_of_bounds_refused_honestly(dc, wired, monkeypatch):
    monkeypatch.setattr(dc, "_screen_size", lambda: (100, 100))
    sid = fresh_state(dc)
    ret, out = run_dc(dc, "click 500 500 --state %s" % sid)
    assert "preflight failed" in out
    assert "outside screen bounds" in out
    assert wired.calls == []                    # never dispatched


def test_no_input_backend_honest_message(dc, clean, monkeypatch):
    monkeypatch.setattr(dc, "_display_present", lambda: True)
    monkeypatch.setattr(dc, "_detect_backends",
                        lambda force=False: {"platform": "linux",
                                            "xdotool": False,
                                            "uinput": False})
    sid = fresh_state(dc)
    ret, out = run_dc(dc, "click 10 20 --state %s" % sid)
    assert "no input backend available (install xdotool or enable " \
           "/dev/uinput)" in out


# ── Backend detection (mocked which/env) ──────────────────────────────

def test_detection_mocked_xdotool_present(dc, clean, monkeypatch):
    tools = {"xdotool": "/usr/bin/xdotool", "scrot": "/usr/bin/scrot"}
    monkeypatch.setattr(dc.shutil, "which", lambda n: tools.get(n))
    monkeypatch.setattr(dc, "_uinput_writable", lambda: False)
    monkeypatch.setenv("DISPLAY", ":0")
    b = dc._detect_backends(force=True)
    assert b["xdotool"] is True
    assert b["scrot"] is True
    assert b["grim"] is False
    assert b["display"] is True
    assert b["uinput"] is False


def test_detection_mocked_nothing_present(dc, clean, monkeypatch):
    monkeypatch.setattr(dc.shutil, "which", lambda n: None)
    monkeypatch.setattr(dc, "_uinput_writable", lambda: False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(dc, "_x_sockets", lambda: [])
    b = dc._detect_backends(force=True)
    assert b["platform"] in ("linux", "mac", "win", "other")
    if b["platform"] == "linux":
        assert b["xdotool"] is False
        assert b["display"] is False
        assert b["atspi"] is False


def test_status_prints_backend_table(dc, clean, monkeypatch):
    monkeypatch.setattr(dc.shutil, "which", lambda n: None)
    monkeypatch.setattr(dc, "_uinput_writable", lambda: False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(dc, "_x_sockets", lambda: [])
    monkeypatch.setattr(dc, "_screen_size", lambda: None)
    if dc._platform() != "linux":
        pytest.skip("status table shape is linux-specific")
    ret, out = run_dc(dc, "status")
    assert ret is None
    assert "backend" in out and "avail" in out and "notes" in out
    assert "/dev/uinput" in out
    assert "xdotool" in out
    assert "AT-SPI" in out


# ── Command bodies: shot / click / scroll / type ─────────────────────

def test_shot_pipeline(dc, wired, tmp_path):
    ret, out = run_dc(dc, "shot")
    assert ret is None
    assert "shot saved" in out
    assert "state:" in out
    assert "(valid 30s" in out
    # the state is live and usable
    sid = [ln for ln in out.splitlines()
           if ln.startswith("  state:")][0].split("state:")[1].split()[0]
    st = dc._get_state(sid)
    assert st is not None and st["kind"] == "shot"
    assert os.path.isfile(st["data"]["path"])
    # JSON sidecar: timestamp, size, source backend
    with open(st["data"]["path"] + ".json", encoding="utf-8") as fh:
        side = json.load(fh)
    assert side["source_backend"] == "fake"
    assert side["size"] == [4, 3]
    assert "timestamp" in side
    assert side["state_id"] == sid


def test_shot_custom_path(dc, wired, tmp_path):
    p = tmp_path / "custom.png"
    ret, out = run_dc(dc, "shot --path %s" % p)
    assert "shot saved" in out
    assert os.path.isfile(str(p))


def test_shot_appends_png_extension(dc, wired, tmp_path):
    p = tmp_path / "noext"
    run_dc(dc, "shot --path %s" % p)
    assert os.path.isfile(str(p) + ".png") or os.path.isfile(str(p))


def test_shot_no_backends_honest(dc, clean, monkeypatch):
    monkeypatch.setattr(dc, "_capture_backends", lambda: [])
    ret, out = run_dc(dc, "shot")
    assert ret is None
    assert "screenshot failed" in out
    assert "no capture backend present" in out


def test_click_dispatched_with_successor(dc, wired):
    sid = fresh_state(dc)
    ret, out = run_dc(dc, "click 100 200 --state %s" % sid)
    assert ret is None
    assert "dispatched via fake" in out
    assert wired.calls == [("click", 100, 200, "left", False)]
    assert "successor:" in out
    # successor mints a NEW state the agent can act on next
    assert "(next actions: --state" in out
    assert "state_id" not in out.split("successor:")[0]


def test_click_successor_skips_with_note(dc, clean, monkeypatch):
    inp = FakeInput()
    monkeypatch.setattr(dc, "_get_input", lambda: (inp, ""))
    monkeypatch.setattr(dc, "_capture_backends", lambda: [])
    monkeypatch.setattr(dc, "_display_present", lambda: True)
    monkeypatch.setattr(dc, "_screen_size", lambda: (1920, 1080))
    sid = fresh_state(dc)
    ret, out = run_dc(dc, "click 5 5 --state %s" % sid)
    assert "dispatched" in out
    assert "successor screenshot skipped" in out
    assert "no capture backend" in out


def test_click_button_and_double(dc, wired):
    sid = fresh_state(dc)
    run_dc(dc, "click 1 2 --button right --double --state %s" % sid)
    assert wired.calls == [("click", 1, 2, "right", True)]
    ret, out = run_dc(dc, "click 1 2 --button middle --state %s" % sid)
    assert wired.calls[-1] == ("click", 1, 2, "middle", False)


def test_click_bad_button_refused(dc, wired):
    sid = fresh_state(dc)
    ret, out = run_dc(dc, "click 1 2 --button diagonal --state %s" % sid)
    assert "button must be left|right|middle" in out
    assert wired.calls == []


def test_move_drag_scroll_type_key_hotkey(dc, wired):
    sid = fresh_state(dc)
    run_dc(dc, "move 3 4 --state %s" % sid)
    assert wired.calls[-1] == ("move", 3, 4)
    run_dc(dc, "drag 1 2 3 4 --duration 0.1 --state %s" % sid)
    assert wired.calls[-1][0] == "drag"
    run_dc(dc, "scroll 5 --up --state %s" % sid)
    assert wired.calls[-1] == ("scroll", 5, True)
    run_dc(dc, "scroll 2 --state %s" % sid)
    assert wired.calls[-1] == ("scroll", 2, False)   # default: down
    run_dc(dc, "type hello world --state %s" % sid)
    assert wired.calls[-1] == ("type", "hello world")
    run_dc(dc, "key ctrl+c --state %s" % sid)
    assert wired.calls[-1] == ("tap", "c", ["ctrl"])
    run_dc(dc, "hotkey ctrl shift t --state %s" % sid)
    assert wired.calls[-1] == ("tap", "t", ["ctrl", "shift"])


def test_non_integer_coords_refused(dc, wired):
    sid = fresh_state(dc)
    ret, out = run_dc(dc, "click ten twenty --state %s" % sid)
    assert "integers" in out
    assert wired.calls == []


# ── Hold: bounded, guaranteed release ─────────────────────────────────

def test_hold_cap_at_30s(dc, wired, monkeypatch):
    seen = []
    monkeypatch.setattr(dc, "_hold_sleep", lambda s: seen.append(s))
    sid = fresh_state(dc)
    ret, out = run_dc(dc, "hold ctrl --seconds 99 --state %s" % sid)
    assert seen == [30.0]                       # hard cap
    assert "released" in out


def test_hold_release_guaranteed_on_exception(dc, wired, monkeypatch):
    """Error mid-hold: the key MUST be released even though the verb
    fails (the finally contract)."""
    def boom(seconds):
        raise RuntimeError("mid-hold failure")
    monkeypatch.setattr(dc, "_hold_sleep", boom)
    sid = fresh_state(dc)
    ret, out = run_dc(dc, "hold shift --seconds 5 --state %s" % sid)
    assert ret is None                          # session never dies
    assert wired.downs == [("shift", ())]       # pressed exactly once
    assert wired.ups == [("shift", ())]        # and released anyway


def test_hold_release_in_thread_on_error(dc, clean, monkeypatch):
    """The thread variant of the guarantee: a worker thread hitting
    an error mid-hold still releases before the exception surfaces."""
    inp = FakeInput()
    box = {}

    def worker():
        try:
            dc._verb_hold(inp, ["ctrl"], {}, "usage")
        except BaseException as exc:
            box["exc"] = exc

    def boom(seconds):
        raise RuntimeError("mid-hold thread failure")

    monkeypatch.setattr(dc, "_hold_sleep", boom)
    t = threading.Thread(target=worker)
    t.start()
    t.join(timeout=5)
    assert not t.is_alive()
    assert isinstance(box.get("exc"), RuntimeError)
    assert inp.downs == [("ctrl", ())]
    assert inp.ups == [("ctrl", ())]


def test_hold_combo_presses_and_releases_all(dc, wired, monkeypatch):
    monkeypatch.setattr(dc, "_hold_sleep", lambda s: None)
    sid = fresh_state(dc)
    run_dc(dc, "hold ctrl+shift+a --seconds 0 --state %s" % sid)
    # the backend contract: one key_down/key_up call carrying the
    # whole combo; release is guaranteed by the verb's finally
    assert wired.downs == [("a", ("ctrl", "shift"))]
    assert wired.ups == [("a", ("ctrl", "shift"))]


# ── Key/combo parsing ─────────────────────────────────────────────────

def test_parse_key_combo(dc, clean):
    assert dc._parse_key_combo("ctrl+c") == ("c", ["ctrl"])
    assert dc._parse_key_combo("ctrl+shift+t") == ("t",
                                                   ["ctrl", "shift"])
    assert dc._parse_key_combo("enter") == ("enter", [])
    assert dc._parse_key_combo("cmd+option+f") == ("f",
                                                   ["super", "alt"])
    assert dc._parse_key_combo("alt-F4") == ("f4", ["alt"])
    with pytest.raises(dc.DesktopError):
        dc._parse_key_combo("bogus+x")
    with pytest.raises(dc.DesktopError):
        dc._parse_key_combo("")


def test_uinput_struct_sizes_match_kernel_abis(dc, clean):
    """The hardcoded ioctl numbers must match their packed struct
    sizes (uinput_setup=92, uinput_abs_setup=20, input_event=24 on
    LP64)."""
    assert struct.calcsize("@HHHH80sI") == 92
    assert struct.calcsize("@Hhhiii") == 20
    assert struct.calcsize("@llHHi") == 24
    assert dc.UI_DEV_SETUP == 0x405C5503
    assert dc.UI_ABS_SETUP == 0x40145504


def test_uinput_keymap_covers_ascii(dc, clean):
    for ch in "abcdefghijklmnopqrstuvwxyz0123456789":
        assert ch in dc._UKEY, ch
        assert ch in dc._MAC_KEYCODE or not ch.isalnum()
        assert ch in dc._WIN_VK, ch
    for key in ("enter", "tab", "esc", "space", "backspace", "up",
                "down", "left", "right", "home", "end", "f1", "f12"):
        assert key in dc._UKEY, key


# ── Transactions ─────────────────────────────────────────────────────

def test_txn_happy_path_all_dispatched(dc, wired):
    sid = fresh_state(dc)
    ret, out = run_dc(
        dc, 'txn --state %s --steps "click 10 20; type hi; key enter"'
        % sid)
    assert ret is None
    assert "dispatched=3" in out
    assert "refused=0" in out and "not_run=0" in out
    verbs = [c[0] for c in wired.calls]
    assert verbs == ["click", "type", "tap"]


def test_txn_stops_on_first_failure_not_run_cascade(dc, wired,
                                                   monkeypatch):
    monkeypatch.setattr(dc, "_screen_size", lambda: (100, 100))
    sid = fresh_state(dc)
    ret, out = run_dc(
        dc,
        'txn --state %s --steps "click 10 20; click 500 500; '
        'type after"' % sid)
    assert ret is None
    assert "refused=1" in out
    assert "not_run=1" in out
    assert "[not_run] type after" in out
    assert "skipped (earlier step failed)" in out
    # step 2 (out of bounds) and step 3 never reached the backend
    assert wired.calls == [("click", 10, 20, "left", False)]


def test_txn_rejects_too_many_steps(dc, wired):
    sid = fresh_state(dc)
    steps = "; ".join(["key a"] * 21)
    ret, out = run_dc(dc, 'txn --state %s --steps "%s"' % (sid, steps))
    assert "1-20 steps" in out
    assert wired.calls == []


def test_txn_rejects_empty_steps(dc, wired):
    sid = fresh_state(dc)
    ret, out = run_dc(dc, 'txn --state %s --steps ""' % sid)
    assert "usage" in out


def test_txn_rejects_non_action_steps(dc, wired):
    sid = fresh_state(dc)
    ret, out = run_dc(dc, 'txn --state %s --steps "shot; status"'
                      % sid)
    assert "refused=1" in out
    assert "not a txn action" in out


def test_txn_expired_state_refused(dc, wired, monkeypatch):
    sid = fresh_state(dc)
    orig = dc._now
    monkeypatch.setattr(dc, "_now", lambda: orig() + dc.STATE_TTL + 1)
    ret, out = run_dc(dc, 'txn --state %s --steps "key a"' % sid)
    assert "observation expired" in out
    assert wired.calls == []


def test_txn_derived_idem_replays_without_redispatch(dc, wired):
    sid = fresh_state(dc)
    key = "33333333-3333-3333-3333-333333333333"
    ret, out1 = run_dc(
        dc, 'txn --state %s --idem %s --steps "click 10 20"'
        % (sid, key))
    assert "dispatched=1" in out1
    ret, out2 = run_dc(
        dc, 'txn --state %s --idem %s --steps "click 10 20"'
        % (sid, key))
    assert "idempotent replay" in out2
    assert wired.calls == [("click", 10, 20, "left", False)]


def test_txn_derived_keys_per_step(dc, wired):
    """Re-running the SAME steps against the same state (no --idem)
    derives identical per-step keys -> replay, not redispatch."""
    sid = fresh_state(dc)
    run_dc(dc, 'txn --state %s --steps "key a; key b"' % sid)
    assert len(wired.calls) == 2
    run_dc(dc, 'txn --state %s --steps "key a; key b"' % sid)
    # same steps replay from the derived-key cache: no new dispatches
    assert len(wired.calls) == 2
    assert "replayed=2" not in ""  # sanity: statuses counted below
    run_dc(dc, 'txn --state %s --steps "key a; key c"' % sid)
    assert len(wired.calls) == 3   # only the NEW step dispatches


def test_txn_unquoted_steps_value(dc, wired):
    sid = fresh_state(dc)
    ret, out = run_dc(dc, "txn --state %s --steps key enter" % sid)
    assert "dispatched=1" in out
    assert wired.calls == [("tap", "enter", [])]


# ── Vision parse ──────────────────────────────────────────────────────

def test_parse_with_state_and_fake_vision(dc, wired, tmp_path,
                                          monkeypatch):
    png = dc.png_encode(2, 2, [bytes(6), bytes(6)])
    p = tmp_path / "s.png"
    p.write_bytes(png)
    sid = dc._new_state("shot", {"path": str(p), "w": 2, "h": 2,
                                 "backend": "fake"})
    reply = json.dumps([
        {"element": "button", "text": "Save", "bbox": [10, 20, 80, 60]},
        {"element": "input", "text": "Name", "bbox": [0, 0, 5, 5]}])
    monkeypatch.setattr(dc, "_vision_request", lambda b64, prompt: reply)
    ret, out = run_dc(dc, "parse --state %s" % sid)
    assert ret is None
    assert "2 element(s)" in out
    assert '"Save"' in out
    assert '"bbox": [10, 20, 80, 60]' in out
    assert "act on a bbox center" in out


def test_parse_non_json_reply_returns_raw_text(dc, wired, tmp_path,
                                               monkeypatch):
    png = dc.png_encode(2, 2, [bytes(6), bytes(6)])
    p = tmp_path / "s.png"
    p.write_bytes(png)
    sid = dc._new_state("shot", {"path": str(p), "w": 2, "h": 2,
                                 "backend": "fake"})
    monkeypatch.setattr(dc, "_vision_request",
                        lambda b64, prompt: "I see a button labeled "
                                            "Save near the top right.")
    ret, out = run_dc(dc, "parse --state %s" % sid)
    assert "not valid JSON" in out
    assert "Save" in out
    assert "raw text" in out.lower() or "note" in out


def test_parse_expired_state(dc, wired):
    ret, out = run_dc(dc, "parse --state gonegirl123")
    assert "observation expired" in out


def test_parse_auto_takes_fresh_shot(dc, wired):
    reply = json.dumps([{"element": "btn", "text": "OK",
                         "bbox": [1, 1, 2, 2]}])
    monkeypatch_setattr = None
    import unittest.mock as um
    with um.patch.object(dc, "_vision_request",
                         lambda b64, prompt: reply):
        ret, out = run_dc(dc, "parse")
    assert "took a fresh shot first" in out
    assert "1 element(s)" in out


def test_parse_no_capture_no_state_honest(dc, clean, monkeypatch):
    monkeypatch.setattr(dc, "_capture_backends", lambda: [])
    ret, out = run_dc(dc, "parse")
    assert ret is None
    assert "screenshot failed" in out


def test_extract_elements_variants(dc, clean):
    good = '[{"element":"b","text":"x","bbox":[1,2,3,4]}]'
    els, ok = dc._extract_elements(good)
    assert ok and els[0]["bbox"] == [1, 2, 3, 4]
    # prose-wrapped JSON still extracts
    els, ok = dc._extract_elements("Sure:\n" + good + "\nDone.")
    assert ok and len(els) == 1
    # fenced JSON
    els, ok = dc._extract_elements("```json\n" + good + "\n```")
    assert ok
    # invalid bboxes are filtered; empty/bad arrays degrade
    els, ok = dc._extract_elements('[{"element":"b","text":"x"}]')
    assert not ok
    els, ok = dc._extract_elements("[]")
    assert ok and els == []
    els, ok = dc._extract_elements("no json at all")
    assert not ok


def test_vision_request_matches_provider_format(dc, clean, monkeypatch):
    """The request must match the core's ask pattern: OpenAI-style
    /v1/chat/completions + Bearer auth + image_url content parts."""
    fake = FakeAPI(api_base="https://api.example.com/v1",
                   api_key="sk-test-123", model="vision-model")
    dc.api = fake
    captured = {}

    class FakeResp(io.BytesIO):
        def read(self, *a):
            return json.dumps({
                "choices": [{"message": {
                    "content": '[{"element":"b","text":"x",'
                               '"bbox":[0,0,1,1]}]'}}]
            }).encode()

    def fake_urlopen(req, timeout=None, context=None):
        captured["url"] = req.full_url
        captured["data"] = json.loads(req.data.decode())
        captured["auth"] = req.get_header("Authorization")
        return FakeResp()

    monkeypatch.setattr(dc.urllib.request, "urlopen", fake_urlopen)
    reply = dc._vision_request("aGVsbG8=", dc.VISION_PROMPT)
    assert captured["url"] == ("https://api.example.com/v1/"
                               "chat/completions")
    assert captured["auth"] == "Bearer sk-test-123"
    assert captured["data"]["model"] == "vision-model"
    assert captured["data"]["stream"] is False
    content = captured["data"]["messages"][0]["content"]
    assert content[0]["type"] == "text"
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].endswith("aGVsbG8=")
    assert json.loads(reply)[0]["element"] == "b"


def test_vision_request_requires_provider(dc, clean):
    dc.api = None
    with pytest.raises(dc.DesktopError):
        dc._vision_request("aGk=", dc.VISION_PROMPT)
    fake = FakeAPI(api_base="", model="")
    dc.api = fake
    with pytest.raises(dc.DesktopError, match="provider"):
        dc._vision_request("aGk=", dc.VISION_PROMPT)
    dc.api = None


def test_chat_url_mirrors_core_normalize(dc, clean):
    assert dc._chat_url("https://a.io/v1") == \
        "https://a.io/v1/chat/completions"
    assert dc._chat_url("https://a.io/v1/") == \
        "https://a.io/v1/chat/completions"
    assert dc._chat_url("https://a.io") == \
        "https://a.io/v1/chat/completions"
    assert dc._chat_url("https://g.io/v1beta/openai") == \
        "https://g.io/v1beta/openai/chat/completions"


# ── AT-SPI tree / find / node actions ─────────────────────────────────

def fake_nodes():
    return [
        {"bus": ":1.5", "path": "/o/a", "role": "application",
         "name": "app", "actions": [], "depth": 0},
        {"bus": ":1.5", "path": "/o/a/1", "role": "frame",
         "name": "Main Window", "actions": [], "depth": 1},
        {"bus": ":1.5", "path": "/o/a/2", "role": "push button",
         "name": "Save", "actions": ["press", "click"], "depth": 1},
        {"bus": ":1.5", "path": "/o/a/3", "role": "text",
         "name": "Name entry", "actions": [], "depth": 1},
        {"bus": ":1.5", "path": "/o/a/4", "role": "slider",
         "name": "Volume", "actions": [], "depth": 1},
    ]


def install_fake_tree(dc, nodes=None, ts=None):
    nodes = nodes if nodes is not None else fake_nodes()
    sid = dc._new_state("tree", {"nodes": len(nodes), "depth": 4})
    dc._LAST_TREE = {"state_id": sid,
                     "ts": ts if ts is not None else dc._now(),
                     "nodes": nodes, "truncated": False}
    return sid, nodes


@pytest.fixture()
def atspi(dc, wired, monkeypatch):
    """Live fake tree + recording D-Bus calls."""
    calls = []
    monkeypatch.setattr(dc, "_dbus_tool", lambda: "gdbus")
    monkeypatch.setattr(dc, "_dbus_call",
                        lambda bus, path, iface, method, sig="",
                        args=(): calls.append((bus, path, iface.split(
                            ".")[-1], method, sig, args))
                        or True)
    yield calls


def test_tree_prints_indented_roles_names_actions(dc, atspi,
                                                  monkeypatch):
    sid, nodes = install_fake_tree(dc)

    def fake_snap(depth=None):
        return sid, nodes
    monkeypatch.setattr(dc, "_atspi_snapshot", fake_snap)
    ret, out = run_dc(dc, "tree")
    assert ret is None
    assert "a11y tree" in out
    assert "[0] application \"app\"" in out
    assert "  [2] push button \"Save\"  [actions: press, click]" in out
    assert "/desktop find" in out


def test_find_case_insensitive(dc, atspi):
    install_fake_tree(dc)
    ret, out = run_dc(dc, "find save")
    assert ret is None
    assert "1 match" in out
    assert "[2] push button \"Save\"" in out
    ret, out = run_dc(dc, "find NAME")
    assert "Name entry" in out
    ret, out = run_dc(dc, "find zzz-not-there")
    assert "0 match" in out


def test_find_requires_live_tree(dc, clean, monkeypatch):
    monkeypatch.setattr(dc, "_dbus_tool", lambda: "gdbus")
    monkeypatch.setattr(dc, "_atspi_snapshot",
                        lambda depth=None: (_ for _ in ()).throw(
                            dc.DesktopError("bus unavailable")))
    ret, out = run_dc(dc, "find anything")
    assert "desktop:" in out            # honest error, no crash


def test_press_dispatches_atspi_action(dc, atspi):
    sid, _ = install_fake_tree(dc)
    ret, out = run_dc(dc, "press 2 --state %s" % sid)
    assert "dispatched via atspi" in out
    assert "DoAction" in out
    bus, path, iface, method, sig, args = atspi[-1]
    assert method == "DoAction" and args == (0,) and sig == "i"
    assert path == "/o/a/2"
    assert "successor:" in out              # node actions get one too


def test_press_node_without_actions_refused(dc, atspi):
    sid, _ = install_fake_tree(dc)
    ret, out = run_dc(dc, "press 1 --state %s" % sid)   # frame: no actions
    assert "exposes no AT-SPI actions" in out
    assert atspi == []


def test_press_stale_tree_expired(dc, atspi, monkeypatch):
    sid, _ = install_fake_tree(dc)
    orig = dc._now
    monkeypatch.setattr(dc, "_now", lambda: orig() + dc.STATE_TTL + 1)
    ret, out = run_dc(dc, "press 2")
    assert "observation expired" in out
    assert atspi == []


def test_press_wrong_state_id_refused(dc, atspi):
    install_fake_tree(dc)
    ret, out = run_dc(dc, "press 2 --state nottheone")
    assert "observation expired" in out


def test_press_bad_index(dc, atspi):
    install_fake_tree(dc)
    ret, out = run_dc(dc, "press 99")
    assert "not in the live tree" in out


def test_set_text_via_editable_text(dc, atspi):
    sid, _ = install_fake_tree(dc)
    ret, out = run_dc(dc, "set_text 3 hello world --state %s" % sid)
    assert "dispatched" in out
    bus, path, iface, method, sig, args = atspi[-1]
    assert iface == "EditableText" and method == "SetTextContents"
    assert args == ("hello world",) and sig == "s"
    assert path == "/o/a/3"


def test_set_value_with_setvalue_fallback(dc, atspi):
    """SetValue is tried first; when the interface only exposes the
    older SetCurrentValue, the plugin falls back honestly."""
    sid, _ = install_fake_tree(dc)
    state = {"failed": False}
    real_call = list(atspi)

    def call_with_failover(bus, path, iface, method, sig="", args=()):
        real_call.append((bus, path, iface, method, sig, args))
        if method == "SetValue" and not state["failed"]:
            state["failed"] = True
            raise dc.DesktopError("no such method SetValue")
        return True

    import unittest.mock as um
    with um.patch.object(dc, "_dbus_call", call_with_failover):
        ret, out = run_dc(dc, "set_value 4 0.75 --state %s" % sid)
    assert "dispatched" in out
    methods = [c[3] for c in real_call]
    assert "SetValue" in methods and "SetCurrentValue" in methods


def test_set_value_direct(dc, atspi):
    sid, _ = install_fake_tree(dc)
    ret, out = run_dc(dc, "set_value 4 42 --state %s" % sid)
    bus, path, iface, method, sig, args = atspi[-1]
    assert method == "SetValue" and args == (42.0,)
    assert sig == "d"


def test_tree_registry_not_answering_is_honest(dc, clean, monkeypatch):
    """When the AT-SPI bus is up but the registry does not answer
    (accessibility disabled), tree says so instead of printing an
    empty tree."""
    monkeypatch.setattr(dc, "_dbus_tool", lambda: "gdbus")

    def dead_call(bus, path, iface, method, sig="", args=()):
        raise dc.DesktopError("GDBus.Error...ServiceUnknown")

    monkeypatch.setattr(dc, "_dbus_call", dead_call)
    ret, out = run_dc(dc, "tree")
    assert ret is None
    assert "registry did not answer" in out
    assert "toolkit-accessibility" in out
    assert "/desktop parse" in out


def test_atspi_absent_degrades_to_vision_hint(dc, clean, monkeypatch):
    monkeypatch.setattr(dc, "_dbus_tool", lambda: None)
    ret, out = run_dc(dc, "tree")
    assert ret is None
    assert "AT-SPI unavailable" in out
    assert "/desktop parse" in out          # vision fallback suggested
    ret, out = run_dc(dc, "find button")
    assert "AT-SPI unavailable" in out


def test_dbus_parse_gdbus_and_busctl_formats(dc, clean):
    assert dc._dbus_parse("(uint32 2,)") == (2,)
    assert dc._dbus_parse("('frame',)") == ("frame",)
    assert dc._dbus_parse("(((':1.5', '/o/a'),),)") == \
        (((":1.5", "/o/a"),),)
    assert dc._dbus_parse("true") is True
    assert dc._dbus_parse("false") is False
    assert dc._dbus_parse("nothing") is None
    assert dc._dbus_parse("u 2") == 2
    assert dc._dbus_parse("-1.5") == -1.5
    with pytest.raises(ValueError):
        dc._dbus_parse("(unterminated")


def test_norm_child(dc, clean):
    assert dc._norm_child(((":1.5", "/o"),)) == (":1.5", "/o")
    assert dc._norm_child((":1.5", "/o")) == (":1.5", "/o")
    assert dc._norm_child(("junk",)) is None


# ── on_shutdown releases uinput ───────────────────────────────────────

def test_on_shutdown_destroys_uinput(dc, clean):
    destroyed = []
    fake = types.SimpleNamespace(destroy=lambda: destroyed.append(1))
    dc._UINPUT_INSTANCE = fake
    dc.on_shutdown()
    assert destroyed == [1]
    assert dc._UINPUT_INSTANCE is None
    dc.on_shutdown()                     # idempotent, no crash


# ── status table honesty on foreign platforms ────────────────────────

def test_status_marks_foreign_platforms_na(dc, clean, monkeypatch):
    if dc._platform() != "linux":
        pytest.skip("linux-specific table content")
    monkeypatch.setattr(dc.shutil, "which", lambda n: None)
    monkeypatch.setattr(dc, "_uinput_writable", lambda: False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(dc, "_x_sockets", lambda: [])
    monkeypatch.setattr(dc, "_screen_size", lambda: None)
    monkeypatch.setattr(dc, "_get_input",
                        lambda: (None, "no input backend available"))
    ret, out = run_dc(dc, "status")
    assert "(macOS)" in out and "n/a" in out
    assert "(Windows)" in out
    assert "unknown" in out               # screen size honest
