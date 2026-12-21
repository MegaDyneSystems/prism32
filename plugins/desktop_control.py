"""
Prism32 Desktop Control Plugin — /desktop
==========================================

Observe and control the operator's real desktop: screenshots, mouse,
keyboard, accessibility tree, and vision grounding — from execute
blocks, subagents, and mission shards alike.

Design contract (mirrors plugins/firefox_browser.py):
  * PURE STDLIB, Python 3.7+ (no walrus / match / pip deps). No
    import-time work beyond constants and lookup tables.
  * Detect-and-degrade: platform tools are probed at FIRST USE (cached
    ~60s), the plugin stays dormant when they are absent, and every
    error is reported inline as 'desktop: <error>' — a missing tool or
    a dead backend NEVER kills the host session.
  * Every command handler PRINTS its result and returns None
    (Prism32's dispatch_capture captures stdout; return values are
    discarded).

OBSERVATION GROUNDING (the safety rail for acting on a live desktop):
every successful observation (screenshot or a11y tree) mints a fresh
short state_id with a 30-second TTL.  ALL mutating actions (click /
move / drag / scroll / type / key / hotkey / hold / press / set_text /
set_value) must reference a live state_id via --state <id>.  Stale,
expired, or unknown ids are refused with
    "observation expired — re-observe with /desktop shot before acting"
so the agent can never act against an observation of a screen that has
since changed.  States live in THIS module (dict + timestamps + lock);
when the core's quantum context is trivially reachable (sys.modules),
a short summary is mirrored there under 'desktop_state_<id>' — the
core's quantum code is only ever READ, never modified (this is the
documented mirror point).

IDEMPOTENCY: actions accept --idem <uuid>; dispatched results are
cached per key (capped at 100 entries) and a retried request replays
the ORIGINAL result instead of double-dispatching.  Transactions derive
per-step keys (uuid5 of txn key + index + step text).

SUCCESSOR SCREENSHOT: after any mutating action succeeds, a successor
screenshot is captured automatically so the agent immediately sees the
effect (new path + new state_id).  When no capture backend exists it
is skipped with a one-line note, never an error.

BACKENDS (probed lazily, per platform):
  capture : Linux  grim (Wayland) -> gnome-screenshot -> scrot -> xwd
                   (xwd output is parsed in pure stdlib — struct
                   unpack of the XWD header — and re-encoded as PNG by
                   a minimal zlib/struct PNG encoder: IHDR/IDAT/IEND.
                   Works on bare X11 with zero image tooling.)
            macOS  screencapture
            Win    PowerShell System.Drawing CopyFromScreen
  input   : Linux  xdotool, else /dev/uinput via fcntl.ioctl +
                   struct-packed input_event writes (UI_DEV_SETUP +
                   UI_ABS_SETUP + a virtual abs-mouse/keyboard — works
                   on X11 AND Wayland; needs uinput perms)
            macOS  osascript 'tell application "System Events"'
            Win    ctypes SendInput (MOUSEINPUT / KEYBDINPUT)
  a11y    : gdbus (preferred) or busctl against org.a11y.atspi
            (AT-SPI2) for tree/find/press/set_text/set_value;
            degrades to vision grounding (/desktop parse + click)
  vision  : the configured provider (Config.API_BASE/API_KEY/MODEL)
            via an OpenAI-style /v1/chat/completions request with a
            data: image_url payload — the same request shape the core
            uses in ask_ai, rebuilt locally with urllib so the plugin
            stays decoupled from core internals.

Screenshots land in ~/.prism32/desktop/ with a JSON sidecar
(<path>.json: timestamp, size, source backend, state_id).
"""

import base64
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import zlib

# Prism32 plugin API (set by register()).
api = None

USAGE_CONTEXT = """Desktop control plugin (/desktop) — observe then act on the operator's real desktop:

OBSERVE (each returns a state_id valid 30s — mutating actions require --state <id>):
  /desktop status                      probe capture/input/a11y backends + permissions (table)
  /desktop shot [--path P]            screenshot to ~/.prism32/desktop/ (+ JSON sidecar);
                                       returns path, geometry, state_id
  /desktop tree [--depth N]           accessibility tree (AT-SPI; default depth 4) — nodes
                                       numbered [n] with role, name, [actions]; also state_id'd
  /desktop find <text>                case-insensitive search of the a11y tree; prints node
                                       indices for press/set_text/set_value
  /desktop parse [--state ID]         send the screenshot to the configured vision model;
                                       returns JSON elements with bounding boxes
                                       [{"element": ..., "text": ..., "bbox": [x1,y1,x2,y2]}]

ACT (all require --state <id> from a fresh observation; accept --idem <uuid> for
idempotent retries; a successor screenshot + new state_id is returned automatically):
  /desktop click X Y [--button left|right|middle] [--double] --state ID
  /desktop move X Y --state ID
  /desktop drag X1 Y1 X2 Y2 [--duration S] --state ID
  /desktop scroll AMOUNT [--up|--down] --state ID        (default direction: down)
  /desktop type TEXT --state ID
  /desktop key COMBO --state ID                          (e.g. 'ctrl+c', 'enter', 'alt+F4')
  /desktop hotkey CTRL SHIFT T --state ID                (space-separated combo)
  /desktop hold KEY --seconds S --state ID               (bounded key hold, hard cap 30s,
                                                         guaranteed release even on error)
  /desktop press <node-index> --state ID                 (AT-SPI action on a tree node)
  /desktop set_text <node-index> <text> --state ID
  /desktop set_value <node-index> <value> --state ID
  /desktop txn --state ID --steps "click 10 20; type hello; key enter" [--idem UUID]
                                       ordered batch of 1-20 actions against ONE observation;
                                       stops on first failure (later steps not_run);
                                       per-action idempotency keys derived automatically

RULES:
  * state_id expires after 30 seconds — re-observe (/desktop shot or /desktop tree) when
    actions are refused with 'observation expired'.
  * preflight refuses actions with an honest reason when no display is present or the
    coordinates are outside the screen bounds.
  * backends degrade honestly: missing tools are reported inline, never a crash.
    Linux input needs xdotool OR /dev/uinput write access; AT-SPI needs gdbus/busctl;
    when AT-SPI is absent, /desktop parse + coordinate clicks are the vision fallback.
"""

# ── Constants ────────────────────────────────────────────────────────

DESKTOP_DIR = os.path.join(os.path.expanduser("~"), ".prism32", "desktop")

STATE_TTL = 30.0              # seconds an observation state_id stays valid
IDEM_CACHE_MAX = 100          # cap for the idempotency result cache
MAX_HOLD_SEC = 30.0           # hard cap for /desktop hold
TREE_DEFAULT_DEPTH = 4        # a11y tree depth limit
TREE_MAX_NODES = 250          # a11y tree node cap (each node = 2-3 D-Bus calls)
TREE_BUDGET_SEC = 10.0        # total wall-clock budget for one tree walk
SHOT_MAX_BYTES = 15 * 1024 * 1024   # refuse to vision-parse gigantic captures

STATE_EXPIRED_MSG = ("observation expired — re-observe with /desktop "
                     "shot before acting")


class DesktopError(Exception):
    """Clean, printable failure (never crashes the session)."""


def _now():
    """Wall clock for state TTL bookkeeping (monkeypatched in tests)."""
    return time.time()


def _platform():
    if sys.platform.startswith("win") or sys.platform == "cygwin":
        return "win"
    if sys.platform == "darwin":
        return "mac"
    if os.name == "posix":
        return "linux"
    return "other"


# ── Observation state store (grounding) ───────────────────────────────
# state_id -> {"ts": float, "kind": "shot"|"tree", "data": {...}}.
# Kept in-plugin (dict + lock); mirrored into the core quantum context
# best-effort (READ-only access to the core — see _mirror_quantum).

_STATES = {}
_STATES_LOCK = threading.Lock()


def _mirror_quantum(state_id, summary):
    """Best-effort mirror of a state into the core's shared quantum
    context (subagents can then discover the freshest observation via
    /quantum desktop_state_<id>:).  The core store is only ever READ;
    when prism32 is not importable this is a no-op (documented)."""
    try:
        for name in ("prism32", "__main__"):
            mod = sys.modules.get(name)
            q = getattr(mod, "_quantum", None)
            if q is not None and hasattr(q, "put"):
                q.put("desktop_state_" + state_id, summary)
                return
    except Exception:
        pass


def _new_state(kind, data):
    """Mint a fresh observation state_id (uuid4 hex, short)."""
    sid = uuid.uuid4().hex[:12]
    now = _now()
    with _STATES_LOCK:
        # opportunistic purge: drop long-dead entries (4x TTL) so the
        # dict stays bounded in long sessions.
        for k in [k for k, v in _STATES.items()
                  if now - v["ts"] > STATE_TTL * 4]:
            del _STATES[k]
        _STATES[sid] = {"ts": now, "kind": kind, "data": data}
    try:
        _mirror_quantum(sid, "%s %s (valid %ds)" % (
            kind, json.dumps(data)[:160], int(STATE_TTL)))
    except Exception:
        pass
    return sid


def _get_state(state_id):
    """Live state dict for id, or None (unknown OR expired)."""
    if not state_id or not isinstance(state_id, str):
        return None
    with _STATES_LOCK:
        st = _STATES.get(state_id)
        if st is None:
            return None
        if _now() - st["ts"] > STATE_TTL:
            del _STATES[state_id]
            return None
        return st


def _latest_shot_state():
    """Newest live screenshot state (for /desktop parse with no --state).
    Returns (state_id, state_dict) or None."""
    with _STATES_LOCK:
        best = None
        for sid, st in _STATES.items():
            if st["kind"] != "shot":
                continue
            if _now() - st["ts"] > STATE_TTL:
                continue
            if best is None or st["ts"] > best[1]["ts"]:
                best = (sid, st)
        return best


# ── Idempotency cache ────────────────────────────────────────────────
# key -> cached result text.  Insertion-ordered dict (3.7+); the cap
# evicts the OLDEST entry first.

_IDEM_CACHE = {}
_IDEM_LOCK = threading.Lock()


def _idem_lookup(key):
    if not key:
        return None
    with _IDEM_LOCK:
        return _IDEM_CACHE.get(key)


def _idem_store(key, text):
    if not key:
        return
    with _IDEM_LOCK:
        _IDEM_CACHE[key] = text
        while len(_IDEM_CACHE) > IDEM_CACHE_MAX:
            oldest = next(iter(_IDEM_CACHE))
            del _IDEM_CACHE[oldest]


# ── Minimal PNG encoder (pure stdlib: struct + zlib) ─────────────────

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _png_chunk(tag, data):
    return (struct.pack(">I", len(data)) + tag + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))


def png_encode(width, height, rows, has_alpha=False):
    """Encode RGB(A) rows as a PNG (8-bit, filter None per scanline).
    rows: iterable of bytes — each row is width*3 (RGB) or width*4
    (RGBA) raw sample bytes, WITHOUT a filter byte (added here)."""
    color_type = 6 if has_alpha else 2
    raw = bytearray()
    for row in rows:
        raw.append(0)                       # filter type: None
        raw += bytes(row)
    ihdr = struct.pack(">IIBBBBB", int(width), int(height), 8,
                      color_type, 0, 0, 0)
    return (PNG_SIGNATURE
            + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", zlib.compress(bytes(raw), 6))
            + _png_chunk(b"IEND", b""))


def _png_dimensions(path):
    """(width, height) from a PNG's IHDR, or None when unparseable.
    Used to recover geometry from backends (screencapture/scrot/grim)
    that write PNGs without reporting size."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(33)
        if len(head) < 24 or head[:8] != PNG_SIGNATURE:
            return None
        if head[12:16] != b"IHDR":
            return None
        w, h = struct.unpack(">II", head[16:24])
        return (int(w), int(h)) if w > 0 and h > 0 else None
    except (OSError, struct.error):
        return None


# ── XWD parser (pure stdlib: struct unpack of the XWD header) ────────
# The on-disk XWD header is 25 big-endian 32-bit words (100 bytes),
# then a window name up to header_size, then ncolors 12-byte color
# entries, then ZPixmap pixel data laid out per byte_order/bpp/masks.

_XWD_HEADER_FMT = ">25I"
_XWD_HEADER_SIZE = struct.calcsize(_XWD_HEADER_FMT)   # 100


def parse_xwd(data):
    """Parse a ZPixmap XWD buffer -> (width, height, rows) where rows
    is a list of width*3 RGB bytes per scanline.  Raises ValueError
    with an honest reason for anything unsupported (XY formats,
    colormapped depths, truncation)."""
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError("xwd data must be bytes")
    if len(data) < _XWD_HEADER_SIZE:
        raise ValueError("truncated XWD file (no header)")
    h = struct.unpack(_XWD_HEADER_FMT, bytes(data[:_XWD_HEADER_SIZE]))
    (header_size, file_version, pixmap_format, pixmap_depth,
     pixmap_width, pixmap_height, xoffset, byte_order, bitmap_unit,
     bitmap_bit_order, bitmap_pad, bits_per_pixel, bytes_per_line,
     visual_class, red_mask, green_mask, blue_mask, bits_per_rgb,
     colormap_entries, ncolors, window_width, window_height,
     window_x, window_y, window_bdrwidth) = h
    if file_version != 7:
        raise ValueError("unsupported XWD file_version %d (expected 7)"
                         % file_version)
    if pixmap_format != 2:                     # 2 = ZPixmap
        raise ValueError("unsupported XWD pixmap_format %d (only "
                         "ZPixmap captures are supported)" % pixmap_format)
    if pixmap_depth <= 8 or ncolors:
        raise ValueError("colormapped XWD not supported (depth %d, "
                         "%d colors)" % (pixmap_depth, ncolors))
    if bits_per_pixel not in (24, 32):
        raise ValueError("unsupported XWD bits_per_pixel %d (need 24/32)"
                         % bits_per_pixel)
    if pixmap_width <= 0 or pixmap_height <= 0 or bytes_per_line <= 0:
        raise ValueError("degenerate XWD geometry %dx%d"
                         % (pixmap_width, pixmap_height))
    if header_size < _XWD_HEADER_SIZE:
        raise ValueError("bad XWD header_size %d" % header_size)
    data_start = header_size + ncolors * 12
    if len(data) < data_start + bytes_per_line * pixmap_height:
        raise ValueError("truncated XWD pixel data (%d bytes, need %d)"
                         % (len(data), data_start + bytes_per_line
                            * pixmap_height))
    if byte_order not in (0, 1):
        raise ValueError("bad XWD byte_order %d" % byte_order)
    bo = "little" if byte_order == 0 else "big"
    bpp = bits_per_pixel // 8

    def _shift(mask):
        s = 0
        while mask and not (mask & 1):
            mask >>= 1
            s += 1
        return s

    rs, gs, bs = _shift(red_mask), _shift(green_mask), _shift(blue_mask)
    px = bytes(data[data_start:])
    rows = []
    for y in range(pixmap_height):
        base = y * bytes_per_line
        row = bytearray()
        for x in range(pixmap_width):
            off = base + x * bpp
            pixel = int.from_bytes(px[off:off + bpp], bo)
            row.append((pixel & red_mask) >> rs)
            row.append((pixel & green_mask) >> gs)
            row.append((pixel & blue_mask) >> bs)
        rows.append(bytes(row))
    return pixmap_width, pixmap_height, rows


# ── Subprocess helper ────────────────────────────────────────────────

def _child_env():
    """Child env with desktop DISPLAY/XAUTHORITY discovery (the host
    PluginAPI.spawn_env handles SSH-into-a-desktop sessions)."""
    try:
        if api is not None and hasattr(api, "spawn_env"):
            return api.spawn_env()
    except Exception:
        pass
    return None


def _run(argv, timeout=20, check=True):
    """Run a tool; raise DesktopError on nonzero exit (check=True)."""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout, env=_child_env())
    except subprocess.TimeoutExpired:
        raise DesktopError("%s timed out after %ss" % (argv[0], timeout))
    except FileNotFoundError:
        raise DesktopError("%s not installed" % argv[0])
    if check and proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise DesktopError("%s exited %d: %s"
                           % (argv[0], proc.returncode, err[:200]))
    return proc


# ── Backend detection (first use, cached ~60s) ───────────────────────

_BACKENDS = None
_BACKENDS_TS = 0.0
_BACKENDS_LOCK = threading.Lock()


def _uinput_writable():
    try:
        return (os.path.exists("/dev/uinput")
                and os.access("/dev/uinput", os.W_OK))
    except OSError:
        return False


def _x_sockets():
    """X11 socket files in /tmp/.X11-unix (display-present probe)."""
    try:
        return [e for e in os.listdir("/tmp/.X11-unix")
                if e.startswith("X")]
    except OSError:
        return []


def _detect_backends(force=False):
    """Probe platform tools ONCE (cached 60s). Returns a dict; never
    raises — absent tools simply report False."""
    global _BACKENDS, _BACKENDS_TS
    with _BACKENDS_LOCK:
        if (_BACKENDS is not None and not force
                and _now() - _BACKENDS_TS < 60.0):
            return _BACKENDS
        plat = _platform()
        b = {"platform": plat}
        if plat == "linux":
            b["xdotool"] = bool(shutil.which("xdotool"))
            b["uinput"] = _uinput_writable()
            for tool in ("grim", "gnome-screenshot", "scrot", "xwd",
                         "xrandr"):
                b[tool] = bool(shutil.which(tool))
            b["display"] = bool(os.environ.get("DISPLAY")
                                or os.environ.get("WAYLAND_DISPLAY"))
            b["x_sockets"] = bool(_x_sockets())
            b["atspi"] = bool(shutil.which("gdbus")
                              or shutil.which("busctl"))
            b["dbus_session"] = bool(
                os.environ.get("DBUS_SESSION_BUS_ADDRESS")
                or os.path.exists("/run/user/%d/bus" % os.getuid()))
        elif plat == "mac":
            b["screencapture"] = bool(shutil.which("screencapture"))
            b["osascript"] = bool(shutil.which("osascript"))
        elif plat == "win":
            try:
                import ctypes
                b["user32"] = hasattr(ctypes, "windll")
            except ImportError:
                b["user32"] = False
        _BACKENDS = b
        _BACKENDS_TS = _now()
        return b


def _reset_detection():
    """Forget the cached backend probe (tests + /desktop status)."""
    global _BACKENDS, _BACKENDS_TS
    with _BACKENDS_LOCK:
        _BACKENDS = None
        _BACKENDS_TS = 0.0


# ── Capture backends ─────────────────────────────────────────────────

def _cap_grim(path):
    _run(["grim", path], timeout=30)
    return None                          # dims read back from the PNG


def _cap_gnome_screenshot(path):
    _run(["gnome-screenshot", "-f", path], timeout=30)
    return None


def _cap_scrot(path):
    _run(["scrot", path], timeout=30)
    return None


def _cap_xwd(path):
    """Bare-X11 fallback: `xwd -root`, then decode the XWD header in
    pure stdlib and re-encode as PNG with png_encode().  No image
    tooling needed beyond xwd itself (part of base X11)."""
    raw = path + ".xwd"
    try:
        _run(["xwd", "-root", "-silent", "-out", raw], timeout=30)
        with open(raw, "rb") as fh:
            data = fh.read()
    finally:
        try:
            os.remove(raw)
        except OSError:
            pass
    w, h, rows = parse_xwd(data)
    with open(path, "wb") as fh:
        fh.write(png_encode(w, h, rows))
    return (w, h)


def _cap_screencapture(path):
    _run(["screencapture", "-x", path], timeout=30)
    return None


def _cap_win_powershell(path):
    """Windows capture via PowerShell System.Drawing CopyFromScreen
    (the 'PowerShell/ctypes BitBlt' path; dimensions come back from
    the PNG IHDR)."""
    ps_path = path.replace("'", "''")
    ps = ("Add-Type -AssemblyName System.Windows.Forms,System.Drawing;"
          "$b=[System.Windows.Forms.SystemInformation]::VirtualScreen;"
          "$bmp=New-Object System.Drawing.Bitmap $b.Width,$b.Height;"
          "$g=[System.Drawing.Graphics]::FromImage($bmp);"
          "$g.CopyFromScreen($b.X,$b.Y,0,0,$bmp.Size);"
          "$g.Dispose(); $bmp.Save('%s'); $bmp.Dispose()" % ps_path)
    _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
         timeout=60)
    return None


def _capture_backends():
    """Ordered (callable, name) pairs of available capture backends."""
    b = _detect_backends()
    plat = b["platform"]
    out = []
    if plat == "linux":
        # grim only under Wayland; on X11 it just fails — probe order
        # per spec: grim (Wayland) -> gnome-screenshot -> scrot -> xwd.
        if b.get("grim") and os.environ.get("WAYLAND_DISPLAY"):
            out.append((_cap_grim, "grim"))
        if b.get("gnome-screenshot"):
            out.append((_cap_gnome_screenshot, "gnome-screenshot"))
        if b.get("scrot"):
            out.append((_cap_scrot, "scrot"))
        if b.get("xwd"):
            out.append((_cap_xwd, "xwd"))
    elif plat == "mac":
        if b.get("screencapture"):
            out.append((_cap_screencapture, "screencapture"))
    elif plat == "win":
        out.append((_cap_win_powershell, "powershell"))
    return out


def _default_shot_path():
    name = "shot-%s-%s.png" % (time.strftime("%Y%m%d-%H%M%S"),
                               uuid.uuid4().hex[:4])
    return os.path.join(DESKTOP_DIR, name)


def _capture(path):
    """Try capture backends in order.  Returns
    {"path", "w", "h", "backend"} or raises DesktopError."""
    errs = []
    for fn, name in _capture_backends():
        try:
            wh = fn(path)
            if not os.path.isfile(path) or os.path.getsize(path) == 0:
                raise DesktopError("wrote no file")
            dims = wh or _png_dimensions(path)
            w, h = dims if dims else (0, 0)
            return {"path": path, "w": w, "h": h, "backend": name}
        except Exception as exc:               # per-backend degrade
            errs.append("%s: %s" % (name, exc))
            try:
                os.remove(path)
            except OSError:
                pass
    detail = "; ".join(errs) if errs else "no capture backend present"
    raise DesktopError("screenshot failed — %s" % detail)


def _write_sidecar(res, state_id):
    """JSON sidecar next to the screenshot: timestamp, size, backend."""
    try:
        side = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "size": [res["w"], res["h"]],
                "source_backend": res["backend"],
                "state_id": state_id}
        with open(res["path"] + ".json", "w", encoding="utf-8") as fh:
            json.dump(side, fh, indent=1)
    except OSError:
        pass                                  # sidecar is a convenience


def _observe_shot(path=None):
    """Capture + sidecar + state.  Returns (state_id, res dict)."""
    path = path or _default_shot_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    except OSError:
        pass
    res = _capture(path)
    sid = _new_state("shot", res)
    _write_sidecar(res, sid)
    return sid, res


def _successor_shot():
    """Post-mutation screenshot; None (with a printed note by the
    caller) when no capture backend exists."""
    try:
        return _observe_shot()
    except DesktopError:
        return None


# ── Screen size (preflight bounds) ───────────────────────────────────

_SCREEN_CACHE = (0.0, None)
_SCREEN_LOCK = threading.Lock()


def _screen_size_xwd():
    """Header-only xwd probe: read the first 100 bytes of `xwd -root`
    output, then kill the dump — geometry without the megabytes."""
    try:
        proc = subprocess.Popen(["xwd", "-root", "-silent"],
                                stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL,
                                env=_child_env())
    except (OSError, ValueError):
        return None
    try:
        try:
            head = proc.stdout.read(_XWD_HEADER_SIZE)
        finally:
            try:
                proc.kill()
            except OSError:
                pass
            proc.wait()
    except OSError:
        return None
    finally:
        try:
            proc.stdout.close()
        except OSError:
            pass
    try:
        h = struct.unpack(_XWD_HEADER_FMT, head)
        w, ht = h[4], h[5]
        if w > 0 and ht > 0:
            return (int(w), int(ht))
    except (struct.error, IndexError):
        pass
    return None


def _screen_size_xrandr():
    proc = _run(["xrandr", "--current"], timeout=10, check=False)
    if proc.returncode != 0:
        return None
    best = None
    for line in proc.stdout.splitlines():
        m = re.search(r"(\d+)x(\d+)\s+\d+\.\d+", line)
        if m:
            if "*" in line:                   # current mode wins
                return (int(m.group(1)), int(m.group(2)))
            if best is None:
                best = (int(m.group(1)), int(m.group(2)))
    return best


def _screen_size_macos():
    """(w, h) via a cached screencapture probe, or None.

    macOS has no cheap xrandr equivalent: osascript needs Automation
    permissions (System Events hangs headless over ssh), and
    system_profiler takes seconds. But the capture backend itself
    (screencapture) is always present when /desktop works at all, and
    a full-screen capture's PNG header IS the screen size. One shot
    every 60s (shared _SCREEN_CACHE), ~150ms on a real desktop — this
    un-skips the click bounds check on macOS (v7.10.5 platform pass:
    '/desktop status' used to report 'screen size: unknown')."""
    try:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            path = tf.name
        try:
            subprocess.run(["screencapture", "-x", path],
                           timeout=10, capture_output=True)
            with open(path, "rb") as f:
                head = f.read(33)
            if head[:8] == b"\x89PNG\r\n\x1a\n" and len(head) >= 24:
                w = struct.unpack(">I", head[16:20])[0]
                h = struct.unpack(">I", head[20:24])[0]
                if w > 0 and h > 0:
                    return (int(w), int(h))
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
    except Exception:
        pass
    return None

def _screen_size():
    """(w, h) or None.  Linux: xrandr parse, else xwd header probe;
    Windows: ctypes GetSystemMetrics; macOS: not cheaply knowable
    (bounds check is skipped there — documented honestly)."""
    global _SCREEN_CACHE
    with _SCREEN_LOCK:
        ts, val = _SCREEN_CACHE
        if val is not None and _now() - ts < 60.0:
            return val
        plat = _platform()
        val = None
        if plat == "linux":
            if _detect_backends().get("xrandr"):
                val = _screen_size_xrandr()
            if val is None and _detect_backends().get("xwd"):
                val = _screen_size_xwd()
        elif plat == "win":
            try:
                import ctypes
                user32 = ctypes.windll.user32
                w = user32.GetSystemMetrics(0)
                h = user32.GetSystemMetrics(1)
                if w > 0 and h > 0:
                    val = (int(w), int(h))
            except Exception:
                val = None
        elif plat == "mac":
            if _detect_backends().get("screencapture"):
                val = _screen_size_macos()
        _SCREEN_CACHE = (_now(), val)
        return val


def _reset_screen_cache():
    """Forget the cached screen size (tests)."""
    global _SCREEN_CACHE
    with _SCREEN_LOCK:
        _SCREEN_CACHE = (0.0, None)


# ── Preflight ────────────────────────────────────────────────────────

def _display_present():
    plat = _platform()
    if plat != "linux":
        return True                       # mac/win: GUI session assumed
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        return True
    if _x_sockets():
        return True
    env = _child_env()                    # SSH DISPLAY discovery
    if env and (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
        return True
    return False


def _preflight(coords=None):
    """(ok, reason).  Display presence + coordinate bounds (bounds are
    checked when the screen size is knowable; macOS bounds are skipped
    with the size unknown — the backend errors honestly instead)."""
    if not _display_present():
        return False, ("no display detected (DISPLAY/WAYLAND_DISPLAY "
                       "unset, no X socket)")
    if coords:
        size = _screen_size()
        if size:
            w, h = size
            for x, y in coords:
                if not (0 <= x < w and 0 <= y < h):
                    return False, ("coordinate (%d,%d) outside screen "
                                  "bounds %dx%d" % (x, y, w, h))
    return True, ""


def _active_window_note():
    """Cheap focus check (xdotool only): names the focused window in
    click results so the agent can verify the target."""
    try:
        if not shutil.which("xdotool"):
            return ""
        proc = _run(["xdotool", "getactivewindow", "getwindowname"],
                    timeout=5, check=False)
        if proc.returncode == 0:
            name = proc.stdout.strip()
            if name:
                return " (focused window: %s)" % name[:80]
    except DesktopError:
        pass
    return ""


# ── Key parsing (combos, modifiers, per-platform names) ───────────────

_MOD_CANON = {"ctrl": "ctrl", "control": "ctrl",
              "shift": "shift",
              "alt": "alt", "option": "alt",
              "super": "super", "win": "super", "meta": "super",
              "cmd": "super", "command": "super"}


def _parse_key_combo(text):
    """'ctrl+shift+t' -> ('t', ['ctrl', 'shift']).  Raises
    DesktopError on unknown modifiers / empty combos."""
    parts = [p.strip().lower() for p in (text or "").replace("-", "+")
             .split("+") if p.strip()]
    if not parts:
        raise DesktopError("no key given")
    key = parts[-1]
    mods = []
    for m in parts[:-1]:
        canon = _MOD_CANON.get(m)
        if canon is None:
            raise DesktopError("unknown modifier '%s' (use "
                               "ctrl/shift/alt/super)" % m)
        if canon not in mods:
            mods.append(canon)
    return key, mods


# Linux uinput key codes (include/linux/input-event-codes.h — stable ABI)
_UKEY = {
    "esc": 1, "escape": 1, "1": 2, "2": 3, "3": 4, "4": 5, "5": 6,
    "6": 7, "7": 8, "8": 9, "9": 10, "0": 11, "-": 12, "=": 13,
    "backspace": 14, "tab": 15,
    "q": 16, "w": 17, "e": 18, "r": 19, "t": 20, "y": 21, "u": 22,
    "i": 23, "o": 24, "p": 25, "[": 26, "]": 27,
    "enter": 28, "return": 28, "\n": 28,
    "ctrl": 29, "a": 30, "s": 31, "d": 32, "f": 33, "g": 34, "h": 35,
    "j": 36, "k": 37, "l": 38, ";": 39, "'": 40, "`": 41,
    "shift": 42, "\\": 43, "z": 44, "x": 45, "c": 46, "v": 47,
    "b": 48, "n": 49, "m": 50, ",": 51, ".": 52, "/": 53,
    "alt": 56, "space": 57, " ": 57,
    "f1": 59, "f2": 60, "f3": 61, "f4": 62, "f5": 63, "f6": 64,
    "f7": 65, "f8": 66, "f9": 67, "f10": 68, "f11": 69, "f12": 70,
    "home": 102, "up": 103, "pageup": 104, "left": 105, "right": 106,
    "end": 107, "down": 108, "pagedown": 109, "insert": 110,
    "delete": 111, "super": 125, "win": 125, "meta": 125,
}

# chars that need Shift + <key> for uinput typing
_UKEY_SHIFTED = {
    "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6",
    "&": "7", "*": "8", "(": "9", ")": "0", "_": "-", "+": "=",
    "{": "[", "}": "]", ":": ";", '"': "'", "~": "`", "|": "\\",
    "<": ",", ">": ".", "?": "/",
}

# xdotool keysym names
_XDTOOL_KEY = {
    "esc": "Escape", "escape": "Escape", "enter": "Return",
    "return": "Return", "space": "space", "backspace": "BackSpace",
    "tab": "Tab", "insert": "Insert", "home": "Home", "end": "End",
    "pageup": "Prior", "pagedown": "Next", "up": "Up", "down": "Down",
    "left": "Left", "right": "Right", "delete": "Delete",
    "ctrl": "ctrl", "alt": "alt", "shift": "shift",
    "super": "super", "win": "super", "meta": "super",
}

# macOS virtual key codes (HIToolbox Events.h — stable)
_MAC_KEYCODE = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7,
    "c": 8, "v": 9, "b": 11, "q": 12, "w": 13, "e": 14, "r": 15,
    "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22,
    "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28, "0": 29,
    "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35,
    "enter": 36, "return": 36, "l": 37, "j": 38, "'": 39, "k": 40,
    ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45, "m": 46, ".": 47,
    "tab": 48, " ": 49, "space": 49, "`": 50, "delete": 51,
    "esc": 53, "escape": 53, "cmd": 55, "super": 55, "win": 55,
    "meta": 55, "shift": 56, "alt": 58, "option": 58, "ctrl": 59,
    "left": 123, "right": 124, "down": 125, "up": 126,
    "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97,
    "f7": 98, "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111,
}

_MAC_MOD = {"ctrl": "control down", "shift": "shift down",
            "alt": "option down", "super": "command down"}

_MAC_KEY_NAME = {"ctrl": "control", "alt": "option", "super": "command",
                 "win": "command", "meta": "command", "enter": "return",
                 "esc": "escape", "return": "return", "space": "space",
                 "shift": "shift"}

# Windows virtual-key codes (winuser.h — stable)
_WIN_VK = {
    "ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12,
    "super": 0x5B, "win": 0x5B, "meta": 0x5B,
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B,
    "escape": 0x1B, "space": 0x20, "backspace": 0x08, "delete": 0x2E,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "-": 0xBD, "=": 0xBB, ",": 0xBC, ".": 0xBE, "/": 0xBF,
    "`": 0xC0, ";": 0xBA, "'": 0xDE, "[": 0xDB, "]": 0xDD, "\\": 0xDC,
}

for _i in range(1, 13):                      # F1..F12
    _WIN_VK["f%d" % _i] = 0x70 + _i - 1
    _XDTOOL_KEY.setdefault("f%d" % _i, "F%d" % _i)
for _ch in "abcdefghijklmnopqrstuvwxyz":
    _WIN_VK[_ch] = ord(_ch.upper())
for _ch in "0123456789":
    _WIN_VK[_ch] = ord(_ch)
del _i, _ch

MOUSE_BUTTONS = {"left": 1, "middle": 2, "right": 3}


def _xdtool_keyname(key):
    if key in _XDTOOL_KEY:
        return _XDTOOL_KEY[key]
    if len(key) == 1:
        return key
    raise DesktopError("unknown key '%s'" % key)


def _drag_sleep(backend, x1, y1, x2, y2, duration, mover):
    """Interpolate a drag across `duration` seconds (capped 10s) so
    real drag targets (sliders, selection handles) follow the
    pointer.  Release is the CALLER's finally responsibility."""
    duration = max(0.0, min(10.0, duration))
    if duration <= 0:
        mover(x2, y2)
        return
    steps = 10
    for i in range(1, steps + 1):
        a = i / float(steps)
        mover(int(x1 + (x2 - x1) * a), int(y1 + (y2 - y1) * a))
        time.sleep(duration / float(steps))


# ── Input backends ────────────────────────────────────────────────────

class _XdotoolInput(object):
    """Linux (X11): drive the pointer/keyboard via xdotool."""
    name = "xdotool"

    def _xd(self, *args):
        _run(["xdotool"] + [str(a) for a in args], timeout=15)

    def move(self, x, y):
        self._xd("mousemove", x, y)

    def click(self, x, y, button="left", double=False):
        btn = MOUSE_BUTTONS[button]
        self._xd("mousemove", x, y)
        if double:
            self._xd("click", "--repeat", "2", "--delay", "120", btn)
        else:
            self._xd("click", btn)

    def drag(self, x1, y1, x2, y2, duration):
        self._xd("mousemove", x1, y1)
        self._xd("mousedown", "1")
        try:
            _drag_sleep(self, x1, y1, x2, y2, duration,
                        lambda a, b: self._xd("mousemove", a, b))
        finally:
            self._xd("mouseup", "1")

    def scroll(self, amount, up):
        self._xd("click", "--repeat", int(amount), 4 if up else 5)

    def type_text(self, text):
        self._xd("type", "--", text)

    def tap_key(self, key, mods):
        parts = [_xdtool_keyname(m) for m in mods]
        parts.append(_xdtool_keyname(key))
        self._xd("key", "+".join(parts))

    def key_down(self, key, mods):
        for m in mods:
            self._xd("keydown", _xdtool_keyname(m))
        self._xd("keydown", _xdtool_keyname(key))

    def key_up(self, key, mods):
        self._xd("keyup", _xdtool_keyname(key))
        for m in reversed(mods):
            self._xd("keyup", _xdtool_keyname(m))


# /dev/uinput constants (Linux UAPI — stable ABI)
_UINPUT_DEV = "/dev/uinput"
UI_DEV_SETUP = 0x405C5503      # _IOW('U', 3, struct uinput_setup)     (92 B)
UI_ABS_SETUP = 0x40145504      # _IOW('U', 4, struct uinput_abs_setup) (20 B)
UI_SET_EVBIT = 0x40045564      # _IOW('U', 100, int)
UI_SET_KEYBIT = 0x40045565     # _IOW('U', 101, int)
UI_SET_ABSBIT = 0x40045567     # _IOW('U', 103, int)
UI_DEV_CREATE = 0x5501        # _IO('U', 1)
UI_DEV_DESTROY = 0x5502       # _IO('U', 2)
EV_SYN, EV_KEY, EV_REL, EV_ABS = 0x00, 0x01, 0x02, 0x03
SYN_REPORT, ABS_X, ABS_Y = 0, 0, 1
REL_WHEEL = 8
BTN_LEFT, BTN_RIGHT, BTN_MIDDLE = 0x110, 0x111, 0x112
_UINPUT_MAX_COORD = 32767     # virtual abs-mouse range (0..32767)
BUS_VIRTUAL = 6


def _input_event(type_, code, value):
    """One struct input_event.  Native layout ('@llHHi' = 24 bytes on
    LP64, 16 on 32-bit) matches the kernel's expectation for native
    userspace; on exotic 32-bit+new-kernel mixes a write error surfaces
    honestly (detect-and-degrade) instead of corrupting input."""
    t = time.time()
    sec = int(t)
    usec = int((t - sec) * 1e6)
    return struct.pack("@llHHi", sec, usec, type_, code, value)


class _UinputInput(object):
    """Linux (X11 AND Wayland): a virtual abs-mouse/keyboard device
    created on /dev/uinput via fcntl.ioctl + struct-packed
    input_event writes.  Needs write access to /dev/uinput (uaccess
    or a udev rule)."""
    name = "uinput"

    def __init__(self):
        import fcntl
        self._fcntl = fcntl
        try:
            self.fd = os.open(_UINPUT_DEV, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as exc:
            raise DesktopError("cannot open /dev/uinput: %s (needs "
                               "uinput permissions)" % exc)
        try:
            fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_KEY)
            fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_ABS)
            fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_REL)
            for btn in (BTN_LEFT, BTN_RIGHT, BTN_MIDDLE):
                fcntl.ioctl(self.fd, UI_SET_KEYBIT, btn)
            for code in range(1, 120):        # keys + mods + arrows
                fcntl.ioctl(self.fd, UI_SET_KEYBIT, code)
            fcntl.ioctl(self.fd, UI_SET_RELBIT, REL_WHEEL)
            for axis in (ABS_X, ABS_Y):
                fcntl.ioctl(self.fd, UI_SET_ABSBIT, axis)
                fcntl.ioctl(self.fd, UI_ABS_SETUP,
                            struct.pack("@Hhhiii", axis, 0,
                                        _UINPUT_MAX_COORD, 0, 0, 0))
            setup = struct.pack("@HHHH80sI", BUS_VIRTUAL, 1, 1, 1,
                                b"prism32-desktop", 0)
            fcntl.ioctl(self.fd, UI_DEV_SETUP, setup)
            fcntl.ioctl(self.fd, UI_DEV_CREATE, 0)
        except OSError as exc:
            self.destroy()
            raise DesktopError("uinput device setup failed: %s" % exc)
        time.sleep(0.15)                      # let X/Wayland register it

    # -- low-level ---------------------------------------------------

    def _write(self, type_, code, value):
        os.write(self.fd, _input_event(type_, code, value))

    def _syn(self):
        self._write(EV_SYN, SYN_REPORT, 0)

    def _btn(self, code, down):
        self._write(EV_KEY, code, 1 if down else 0)
        self._syn()

    def _abs(self, x, y):
        size = _screen_size()
        if not size:
            raise DesktopError("screen size unknown — cannot scale "
                               "uinput coordinates (install xrandr or "
                               "xwd)")
        sx = int(round(float(x) / max(1, size[0]) * _UINPUT_MAX_COORD))
        sy = int(round(float(y) / max(1, size[1]) * _UINPUT_MAX_COORD))
        self._write(EV_ABS, ABS_X, max(0, min(_UINPUT_MAX_COORD, sx)))
        self._write(EV_ABS, ABS_Y, max(0, min(_UINPUT_MAX_COORD, sy)))
        self._syn()

    def _keycode(self, key):
        code = _UKEY.get(key)
        if code is None and len(key) == 1 and key.isalpha():
            code = _UKEY.get(key.lower())
        if code is None:
            raise DesktopError("unknown key '%s'" % key)
        return code

    def _char(self, ch):
        """ASCII char -> (uinput keycode, needs_shift)."""
        low = ch.lower()
        if low in _UKEY:
            return _UKEY[low], ch.isupper()
        if ch in _UKEY_SHIFTED:
            return _UKEY[_UKEY_SHIFTED[ch]], True
        return None, False

    # -- backend API ---------------------------------------------------

    def move(self, x, y):
        self._abs(x, y)

    def click(self, x, y, button="left", double=False):
        code = {"left": BTN_LEFT, "middle": BTN_MIDDLE,
                "right": BTN_RIGHT}[button]
        self._abs(x, y)
        self._btn(code, True)
        self._btn(code, False)
        if double:
            time.sleep(0.08)
            self._btn(code, True)
            self._btn(code, False)

    def drag(self, x1, y1, x2, y2, duration):
        self._abs(x1, y1)
        self._btn(BTN_LEFT, True)
        try:
            _drag_sleep(self, x1, y1, x2, y2, duration, self._abs)
        finally:
            self._btn(BTN_LEFT, False)

    def scroll(self, amount, up):
        self._write(EV_REL, REL_WHEEL,
                    int(amount) if up else -int(amount))
        self._syn()

    def type_text(self, text):
        for ch in text:
            if ch == "\n":
                self.tap_key("enter", [])
                continue
            key, needs_shift = self._char(ch)
            if key is None:
                raise DesktopError("cannot type character %r via "
                                   "uinput" % ch)
            if needs_shift:
                self._btn(_UKEY["shift"], True)
            self._btn(key, True)
            self._btn(key, False)
            if needs_shift:
                self._btn(_UKEY["shift"], False)

    def tap_key(self, key, mods):
        codes = [self._keycode(m) for m in mods]
        for c in codes:
            self._btn(c, True)
        k = self._keycode(key)
        self._btn(k, True)
        self._btn(k, False)
        for c in reversed(codes):
            self._btn(c, False)

    def key_down(self, key, mods):
        for m in mods:
            self._btn(self._keycode(m), True)
        self._btn(self._keycode(key), True)

    def key_up(self, key, mods):
        self._btn(self._keycode(key), False)
        for m in reversed(mods):
            self._btn(self._keycode(m), False)

    def destroy(self):
        fd = getattr(self, "fd", None)
        if fd is None:
            return
        try:
            self._fcntl.ioctl(fd, UI_DEV_DESTROY, 0)
        except (OSError, AttributeError):
            pass
        try:
            os.close(fd)
        except OSError:
            pass
        self.fd = None


_UINPUT_INSTANCE = None
_UINPUT_LOCK = threading.Lock()


def _get_uinput():
    """Cached shared uinput device (destroyed by on_shutdown)."""
    global _UINPUT_INSTANCE
    with _UINPUT_LOCK:
        if _UINPUT_INSTANCE is not None \
                and _UINPUT_INSTANCE.fd is not None:
            return _UINPUT_INSTANCE
        _UINPUT_INSTANCE = _UinputInput()
        return _UINPUT_INSTANCE


class _MacOsascriptInput(object):
    """macOS: System Events via osascript (click/scroll/keys only —
    bare pointer moves and drags are not exposed to AppleScript; the
    commands fail honestly when asked)."""
    name = "osascript"

    def _osa(self, src):
        _run(["osascript", "-e", src], timeout=15)

    @staticmethod
    def _q(text):
        return text.replace("\\", "\\\\").replace('"', '\\"')

    def move(self, x, y):
        raise DesktopError("mouse move without click is not supported "
                           "via osascript (use /desktop click)")

    def click(self, x, y, button="left", double=False):
        if button != "left":
            raise DesktopError("osascript can only click the LEFT "
                               "mouse button (System Events)")
        src = ('tell application "System Events" to click at {%d, %d}'
               % (int(x), int(y)))
        self._osa(src)
        if double:
            time.sleep(0.1)
            self._osa(src)

    def drag(self, x1, y1, x2, y2, duration):
        raise DesktopError("drag is not supported via osascript (no "
                           "pointer-move AppleScript API)")

    def scroll(self, amount, up):
        word = "up" if up else "down"
        self._osa('tell application "System Events" to scroll %s %d'
                  % (word, int(amount)))

    def type_text(self, text):
        self._osa('tell application "System Events" to keystroke "%s"'
                  % self._q(text))

    def _code(self, key):
        code = _MAC_KEYCODE.get(key)
        if code is None and len(key) == 1 and key.isalpha():
            code = _MAC_KEYCODE.get(key.lower())
        if code is None:
            raise DesktopError("no macOS key code for '%s'" % key)
        return code

    def tap_key(self, key, mods):
        src = ('tell application "System Events" to key code %d'
               % self._code(key))
        if mods:
            src += " using {%s}" % ", ".join(_MAC_MOD[m] for m in mods)
        self._osa(src)

    def key_down(self, key, mods):
        for m in mods:
            self._osa('tell application "System Events" to key down "%s"'
                      % _MAC_KEY_NAME.get(m, m))
        self._osa('tell application "System Events" to key down "%s"'
                  % _MAC_KEY_NAME.get(key, key))

    def key_up(self, key, mods):
        self._osa('tell application "System Events" to key up "%s"'
                  % _MAC_KEY_NAME.get(key, key))
        for m in reversed(mods):
            self._osa('tell application "System Events" to key up "%s"'
                      % _MAC_KEY_NAME.get(m, m))


class _WinCtypesInput(object):
    """Windows: SendInput with MOUSEINPUT/KEYBDINPUT structures via
    ctypes (lazy import — only constructed on win32)."""
    name = "sendinput"

    INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
    MOUSEEVENTF_MOVE, MOUSEEVENTF_ABSOLUTE = 0x0001, 0x8000
    MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
    MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
    MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP = 0x0020, 0x0040
    MOUSEEVENTF_WHEEL = 0x0800
    KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x0002, 0x0004
    WHEEL_DELTA = 120

    def __init__(self):
        import ctypes
        self.ct = ctypes

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long),
                        ("mouseData", ctypes.c_ulong),
                        ("dwFlags", ctypes.c_ulong),
                        ("time", ctypes.c_ulong),
                        ("dwExtraInfo",
                         ctypes.POINTER(ctypes.c_ulong))]

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [("wVk", ctypes.c_ushort),
                        ("wScan", ctypes.c_ushort),
                        ("dwFlags", ctypes.c_ulong),
                        ("time", ctypes.c_ulong),
                        ("dwExtraInfo",
                         ctypes.POINTER(ctypes.c_ulong))]

        class _U(ctypes.Union):
            _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]

        class INPUT(ctypes.Structure):
            _anonymous_ = ("u",)
            _fields_ = [("type", ctypes.c_ulong), ("u", _U)]

        self.MOUSEINPUT, self.KEYBDINPUT, self.INPUT = (MOUSEINPUT,
                                                        KEYBDINPUT, INPUT)
        try:
            self.user32 = ctypes.windll.user32
        except AttributeError:
            raise DesktopError("ctypes.windll unavailable — not on "
                               "Windows?")

    def _send(self, inp):
        self.user32.SendInput(1, self.ct.byref(inp),
                              self.ct.sizeof(self.INPUT))

    def _mouse(self, flags, dx=0, dy=0, data=0):
        inp = self.INPUT(self.INPUT_MOUSE)
        inp.mi = self.MOUSEINPUT(dx, dy, data, flags, 0, None)
        self._send(inp)

    def _btn_flags(self, button):
        return {"left": (self.MOUSEEVENTF_LEFTDOWN,
                         self.MOUSEEVENTF_LEFTUP),
                "right": (self.MOUSEEVENTF_RIGHTDOWN,
                          self.MOUSEEVENTF_RIGHTUP),
                "middle": (self.MOUSEEVENTF_MIDDLEDOWN,
                           self.MOUSEEVENTF_MIDDLEUP)}[button]

    def move(self, x, y):
        self.user32.SetCursorPos(int(x), int(y))

    def click(self, x, y, button="left", double=False):
        self.move(x, y)
        down, up = self._btn_flags(button)
        self._mouse(down)
        self._mouse(up)
        if double:
            time.sleep(0.08)
            self._mouse(down)
            self._mouse(up)

    def drag(self, x1, y1, x2, y2, duration):
        down, up = self._btn_flags("left")
        self.move(x1, y1)
        self._mouse(down)
        try:
            _drag_sleep(self, x1, y1, x2, y2, duration, self.move)
        finally:
            self._mouse(up)

    def scroll(self, amount, up):
        data = int(amount) * self.WHEEL_DELTA * (1 if up else -1)
        self._mouse(self.MOUSEEVENTF_WHEEL, data=data)

    def type_text(self, text):
        for ch in text:
            self._key_unicode(ch, True)
            self._key_unicode(ch, False)

    def _key_unicode(self, ch, down):
        flags = self.KEYEVENTF_UNICODE
        if not down:
            flags |= self.KEYEVENTF_KEYUP
        inp = self.INPUT(self.INPUT_KEYBOARD)
        inp.ki = self.KEYBDINPUT(0, ord(ch), flags, 0, None)
        self._send(inp)

    def _vk(self, key):
        code = _WIN_VK.get(key)
        if code is None and len(key) == 1 and key.isalpha():
            code = _WIN_VK.get(key.lower())
        if code is None:
            raise DesktopError("no Windows virtual key for '%s'" % key)
        return code

    def _key_vk(self, vk, down):
        flags = 0 if down else self.KEYEVENTF_KEYUP
        inp = self.INPUT(self.INPUT_KEYBOARD)
        inp.ki = self.KEYBDINPUT(vk, 0, flags, 0, None)
        self._send(inp)

    def tap_key(self, key, mods):
        vks = [self._vk(m) for m in mods]
        for v in vks:
            self._key_vk(v, True)
        k = self._vk(key)
        self._key_vk(k, True)
        self._key_vk(k, False)
        for v in reversed(vks):
            self._key_vk(v, False)

    def key_down(self, key, mods):
        for m in mods:
            self._key_vk(self._vk(m), True)
        self._key_vk(self._vk(key), True)

    def key_up(self, key, mods):
        self._key_vk(self._vk(key), False)
        for m in reversed(mods):
            self._key_vk(self._vk(m), False)


def _get_input():
    """(backend_or_None, reason). Probes the platform chain lazily;
    construction failures degrade honestly."""
    plat = _platform()
    b = _detect_backends()
    if plat == "linux":
        if b.get("xdotool"):
            try:
                return _XdotoolInput(), ""
            except DesktopError as exc:
                return None, str(exc)
        if b.get("uinput"):
            try:
                return _get_uinput(), ""
            except DesktopError as exc:
                return None, ("uinput failed: %s (install xdotool?)"
                               % exc)
        return None, ("no input backend available (install xdotool or "
                      "enable /dev/uinput)")
    if plat == "mac":
        if b.get("osascript"):
            return _MacOsascriptInput(), ""
        return None, ("no input backend available (osascript missing — "
                      "is this a GUI session?)")
    if plat == "win":
        try:
            return _WinCtypesInput(), ""
        except DesktopError as exc:
            return None, str(exc)
    return None, "unsupported platform for input injection"


# ── AT-SPI accessibility (D-Bus shell-out: gdbus or busctl) ──────────
# Node references are (bus_name, object_path) pairs.  The tree walker
# below is depth-limited, node-capped, and time-budgeted so a huge
# tree can never wedge the session.

_ATSPI_ROOT = ("org.a11y.atspi.Registry",
               "/org/a11y/atspi/accessible/root")
_IFACE_ACCESSIBLE = "org.a11y.atspi.Accessible"
_IFACE_ACTION = "org.a11y.atspi.Action"
_IFACE_EDITABLE = "org.a11y.atspi.EditableText"
_IFACE_VALUE = "org.a11y.atspi.Value"

# type-decoration words the pretty-printers may prefix values with
# (gdbus: 'uint32 2' — busctl: 'u 2' / '@a(so) ...')
_DBUS_TYPE_WORDS = frozenset(
    "u i x t n q y b d s o g h v a".split()
    + ["uint32", "int32", "int64", "uint64", "int16", "uint16",
       "byte", "boolean", "double", "string", "objectpath",
       "signature", "handle", "nothing"])


def _dbus_parse(text):
    """Parse one gdbus/busctl reply value into Python
    (tuples/lists/strings/numbers/bools/None).  Raises ValueError on
    malformed input — callers degrade honestly."""
    pos = [0]
    s = text.strip()

    def skip():
        while pos[0] < len(s) and (s[pos[0]].isspace() or s[pos[0]] == ","):
            pos[0] += 1

    def parse_value():
        skip()
        if pos[0] >= len(s):
            raise ValueError("unexpected end of reply")
        ch = s[pos[0]]
        if ch in "([":
            close = ")" if ch == "(" else "]"
            pos[0] += 1
            items = []
            skip()
            while pos[0] < len(s) and s[pos[0]] != close:
                items.append(parse_value())
                skip()
            if pos[0] >= len(s):
                raise ValueError("unterminated container in reply")
            pos[0] += 1                     # consume close
            return tuple(items) if close == ")" else items
        if ch in "'\"":
            return parse_string()
        # bareword / number / type prefix
        start = pos[0]
        while pos[0] < len(s) and not s[pos[0]].isspace() \
                and s[pos[0]] not in "(),[]'\"":
            pos[0] += 1
        word = s[start:pos[0]]
        if not word:
            raise ValueError("empty token in reply at %d" % start)
        if word.startswith("@"):             # busctl '@a(so)' prefix
            # skip the parenthesized signature, parse the value itself
            if pos[0] < len(s) and s[pos[0]] == "(":
                depth = 0
                while pos[0] < len(s):
                    if s[pos[0]] == "(":
                        depth += 1
                    elif s[pos[0]] == ")":
                        depth -= 1
                        if depth == 0:
                            pos[0] += 1
                            break
                    pos[0] += 1
            return parse_value()
        if word == "true":
            return True
        if word == "false":
            return False
        if word == "nothing":
            return None
        if word in _DBUS_TYPE_WORDS:
            return parse_value()             # decoration — skip it
        try:
            return int(word)
        except ValueError:
            pass
        try:
            return float(word)
        except ValueError:
            pass
        return word                          # bareword string (busctl)

    def parse_string():
        q = s[pos[0]]
        pos[0] += 1
        out = []
        while pos[0] < len(s):
            c = s[pos[0]]
            if c == "\\" and pos[0] + 1 < len(s):
                out.append(s[pos[0] + 1])
                pos[0] += 2
                continue
            if c == q:
                pos[0] += 1
                return "".join(out)
            out.append(c)
            pos[0] += 1
        raise ValueError("unterminated string in reply")

    val = parse_value()
    skip()
    return val


def _dbus_tool():
    for tool in ("gdbus", "busctl"):
        if shutil.which(tool):
            return tool
    return None


def _dbus_call(bus, path, iface, method, sig="", args=()):
    """One D-Bus method call via gdbus (preferred) or busctl.
    Returns the parsed reply value; raises DesktopError on failure."""
    tool = _dbus_tool()
    if tool == "gdbus":
        argv = (["gdbus", "call", "--session", "--dest", bus,
                 "--object-path", path,
                 "--method", "%s.%s" % (iface, method)]
                + [str(a) for a in args])
    elif tool == "busctl":
        argv = ["busctl", "--user", "call", bus, path, iface, method]
        if sig:
            argv.append(sig)
            argv.extend(str(a) for a in args)
    else:
        raise DesktopError("neither gdbus nor busctl is installed — "
                           "AT-SPI unavailable")
    proc = _run(argv, timeout=12, check=False)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise DesktopError("%s %s failed: %s"
                           % (tool, method, err[:200]))
    return _dbus_parse(proc.stdout)


def _norm_child(val):
    """GetChildAtIndex reply -> (bus, path) or None."""
    v = val
    if isinstance(v, tuple) and len(v) == 1 and isinstance(v[0], tuple):
        v = v[0]
    if (isinstance(v, tuple) and len(v) == 2
            and all(isinstance(e, str) for e in v)):
        return (v[0], v[1])
    return None


def _atspi_children(bus, path):
    """Child (bus, path) references of an accessible node."""
    count = _dbus_call(bus, path, _IFACE_ACCESSIBLE, "GetChildCount")
    if not isinstance(count, int):
        return []
    out = []
    for i in range(int(count)):
        child = _norm_child(
            _dbus_call(bus, path, _IFACE_ACCESSIBLE, "GetChildAtIndex",
                       "i", (i,)))
        if child:
            out.append(child)
    return out


def _atspi_node_info(bus, path):
    """role/name/actions for one accessible node (best-effort each)."""
    role, name, actions = "", "", []
    try:
        role = str(_dbus_call(bus, path, _IFACE_ACCESSIBLE,
                               "GetRoleName"))
    except DesktopError:
        pass
    try:
        name = str(_dbus_call(bus, path, _IFACE_ACCESSIBLE, "GetName"))
    except DesktopError:
        pass
    try:
        res = _dbus_call(bus, path, _IFACE_ACTION, "GetActions")
        if isinstance(res, (list, tuple)):
            for entry in res:
                if isinstance(entry, (list, tuple)) and entry \
                        and isinstance(entry[0], str):
                    actions.append(entry[0])
    except DesktopError:
        pass
    return role, name, actions


_LAST_TREE = None
_TREE_LOCK = threading.Lock()


def _atspi_snapshot(depth=None):
    """Breadth-first AT-SPI tree walk (depth/node/time capped).
    Stores the flattened snapshot in _LAST_TREE (state_id'd, TTL) and
    returns (state_id, nodes)."""
    global _LAST_TREE
    depth = TREE_DEFAULT_DEPTH if depth is None else depth
    depth = max(1, min(10, int(depth)))
    # registry probe: distinguish "empty tree" (apps not registered)
    # from "bus not answering" (accessibility not enabled) — the
    # latter surfaces honestly instead of an empty tree.
    try:
        _dbus_call(_ATSPI_ROOT[0], _ATSPI_ROOT[1], _IFACE_ACCESSIBLE,
                   "GetRoleName")
    except DesktopError as exc:
        raise DesktopError(
            "AT-SPI registry did not answer (%s) — enable "
            "accessibility (GNOME: gsettings set org.gnome.desktop."
            "interface toolkit-accessibility true) or use the vision "
            "fallback (/desktop shot + /desktop parse)" % exc)
    t0 = time.monotonic()
    nodes = []
    queue = [(_ATSPI_ROOT, 0)]
    truncated = False
    while queue:
        if (len(nodes) >= TREE_MAX_NODES
                or time.monotonic() - t0 > TREE_BUDGET_SEC):
            truncated = True
            break
        (bus, path), d = queue.pop(0)
        try:
            role, name, actions = _atspi_node_info(bus, path)
        except DesktopError:
            continue
        nodes.append({"bus": bus, "path": path, "role": role,
                      "name": name, "actions": actions, "depth": d})
        if d < depth:
            try:
                for child in _atspi_children(bus, path):
                    queue.append((child, d + 1))
            except DesktopError:
                continue
    sid = _new_state("tree", {"nodes": len(nodes), "depth": depth})
    _LAST_TREE = {"state_id": sid, "ts": _now(), "nodes": nodes,
                  "truncated": truncated}
    return sid, nodes


def _tree_fresh():
    """(state_id, tree) when the last snapshot is still live, else
    (None, None)."""
    with _TREE_LOCK:
        t = _LAST_TREE
        if t is None or _now() - t["ts"] > STATE_TTL:
            return None, None
        return t["state_id"], t


def _ensure_tree():
    """Fresh tree: reuse the live snapshot or take a new one."""
    sid, tree = _tree_fresh()
    if tree is not None:
        return sid, tree
    return _atspi_snapshot()


def _node_by_index(idx):
    """Node dict from the live tree for [idx] (None when stale/oob)."""
    sid, tree = _tree_fresh()
    if tree is None:
        return None, None
    try:
        return tree["nodes"][int(idx)], sid
    except (ValueError, IndexError):
        return None, sid


def _atspi_no_backend_msg():
    return ("AT-SPI unavailable (needs gdbus or busctl and a desktop "
            "with accessibility enabled, e.g. GNOME: gsettings set "
            "org.gnome.desktop.interface toolkit-accessibility true). "
            "Vision fallback: /desktop shot + /desktop parse, then "
            "/desktop click X Y --state <id>")


# ── Vision grounding (configured provider, OpenAI-style request) ─────

VISION_PROMPT = (
    "You see a screenshot of a computer desktop. List every UI element "
    "you can identify as a JSON array, in this exact format:\n"
    '[{"element": "<widget type>", "text": "<visible label>", '
    '"bbox": [x1, y1, x2, y2]}]\n'
    "bbox values are pixel coordinates (top-left origin). Include "
    "buttons, inputs, menus, links, and windows. Reply with ONLY the "
    "JSON array — no prose, no code fences.")


def _chat_url(base):
    """Mirror of the core's ask_ai URL building: normalize the base,
    append the OpenAI-style chat endpoint (Gemini's compat surface has
    no extra /v1)."""
    b = (base or "").strip().rstrip("/")
    if not b:
        return "http://127.0.0.1:8080/v1/chat/completions"
    if b.lower().endswith("/v1"):
        b = b[:-3].rstrip("/")
    if b.lower().endswith("/v1beta/openai"):
        return b + "/chat/completions"
    return b + "/v1/chat/completions"


def _vision_request(image_b64, prompt):
    """POST the screenshot (base64 data URL) to the configured
    provider's chat endpoint and return the reply text.  Uses the
    same request shape as the core's ask_ai (Bearer auth, OpenAI-style
    messages with image_url content), rebuilt locally with urllib."""
    if api is None:
        raise DesktopError("plugin not registered — no provider "
                           "config available")
    cfg = getattr(api, "config", None)
    if cfg is None:
        raise DesktopError("no provider config available")
    base = getattr(cfg, "API_BASE", "") or ""
    key = getattr(cfg, "API_KEY", "") or ""
    model = getattr(cfg, "MODEL", "") or ""
    if not base or not model:
        raise DesktopError("no provider configured — set one with "
                           "/provider first")
    payload = {
        "model": model,
        "stream": False,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url",
                 "image_url": {"url": "data:image/png;base64,"
                                     + image_b64}},
            ],
        }],
        "max_tokens": 4096,
    }
    headers = {"Content-Type": "application/json",
               "User-Agent": "Prism32-desktop-plugin"}
    if isinstance(key, str) and key.strip():
        headers["Authorization"] = "Bearer %s" % key.strip()
    if "openrouter" in base.lower():
        headers["HTTP-Referer"] = ("https://github.com/MegaDyneSystems/"
                                   "prism32")
        headers["X-Title"] = "Prism32"
    req = urllib.request.Request(
        _chat_url(base), data=json.dumps(payload).encode("utf-8"),
        headers=headers, method="POST")
    timeout = 180
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
        body = resp.read()
    except urllib.error.URLError as exc:
        # honor a VERIFY_SSL=off config the same way the core does
        if getattr(cfg, "VERIFY_SSL", True) is False \
                and "SSL" in str(exc):
            import ssl
            ctx = ssl._create_unverified_context()
            resp = urllib.request.urlopen(req, timeout=timeout,
                                          context=ctx)
            body = resp.read()
        else:
            raise DesktopError("vision request failed: %s" % exc)
    except (OSError, ValueError) as exc:
        raise DesktopError("vision request failed: %s" % exc)
    try:
        data = json.loads(body.decode("utf-8", "replace"))
        content = data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise DesktopError("unparseable provider reply: %s" % exc)
    if not isinstance(content, str):
        raise DesktopError("provider returned no text content")
    return content


def _extract_elements(reply):
    """Model reply -> (elements_or_None, ok).  Valid elements are dicts
    with a 4-number bbox; anything else degrades to raw text."""
    text = (reply or "").strip()
    if not text:
        return None, False
    candidates = []
    whole = text
    if whole.startswith("```"):
        # strip code fences if present
        whole = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", whole).strip()
    candidates.append(whole)
    i, j = whole.find("["), whole.rfind("]")
    if i != -1 and j > i:
        candidates.insert(0, whole[i:j + 1])
    for cand in candidates:
        try:
            val = json.loads(cand)
        except ValueError:
            continue
        if isinstance(val, list):
            out = []
            for el in val:
                if not isinstance(el, dict):
                    continue
                bbox = el.get("bbox")
                if (not isinstance(bbox, (list, tuple))
                        or len(bbox) != 4
                        or not all(isinstance(v, (int, float))
                                   for v in bbox)):
                    continue
                out.append({"element": str(el.get("element", "")),
                            "text": str(el.get("text", "")),
                            "bbox": list(bbox)})
            if val and out:
                return out, True
            if not val:
                return [], True            # empty array is valid JSON
    return None, False


# ── Option parsing ────────────────────────────────────────────────────

def _parse_opts(tokens, bool_flags=(), val_flags=()):
    """Split tokens into (positionals, opts).  Unknown --flags raise
    DesktopError (honest usage errors)."""
    pos, opts = [], {}
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t.startswith("--") and len(t) > 2:
            name = t[2:].lower()
            if name in bool_flags:
                opts[name] = True
            elif name in val_flags:
                if i + 1 >= len(tokens):
                    raise DesktopError("--%s needs a value" % name)
                opts[name] = tokens[i + 1]
                i += 1
            else:
                raise DesktopError("unknown option --%s" % name)
        else:
            pos.append(t)
        i += 1
    return pos, opts


_MUT_FLAGS = ("state", "idem")           # every mutating action takes


def _parse_mut_opts(tokens, bool_flags=(), val_flags=()):
    val = tuple(val_flags) + _MUT_FLAGS
    return _parse_opts(tokens, bool_flags, val)


def _int_pos(pos, n, usage):
    """First n positionals as ints (honest usage errors)."""
    if len(pos) < n:
        raise DesktopError("usage: %s" % usage)
    try:
        vals = [int(p) for p in pos[:n]]
    except ValueError:
        raise DesktopError("coordinates must be integers — usage: %s"
                           % usage)
    return vals


# ── Mutation dispatcher (grounding + idempotency + preflight + ────────
# backend dispatch + successor screenshot)

def _coord_list(verb, pos, usage):
    """Coordinate pairs for bounds preflight per verb."""
    if verb in ("click", "move"):
        x, y = _int_pos(pos, 2, usage)
        return [(x, y)]
    if verb == "drag":
        x1, y1, x2, y2 = _int_pos(pos, 4, usage)
        return [(x1, y1), (x2, y2)]
    return []


def _verb_click(inp, pos, opts, usage):
    x, y = _int_pos(pos, 2, usage)
    button = opts.get("button", "left").lower()
    if button not in MOUSE_BUTTONS:
        raise DesktopError("button must be left|right|middle")
    double = bool(opts.get("double"))
    inp.click(x, y, button, double)
    return ("click %s%s at (%d,%d)%s"
             % (button, " x2" if double else "", x, y,
                _active_window_note()))


def _verb_move(inp, pos, opts, usage):
    x, y = _int_pos(pos, 2, usage)
    inp.move(x, y)
    return "move to (%d,%d)" % (x, y)


def _verb_drag(inp, pos, opts, usage):
    x1, y1, x2, y2 = _int_pos(pos, 4, usage)
    try:
        duration = float(opts.get("duration", "0.3"))
    except ValueError:
        raise DesktopError("--duration must be a number of seconds")
    duration = max(0.0, min(10.0, duration))
    inp.drag(x1, y1, x2, y2, duration)
    return ("drag (%d,%d) -> (%d,%d) over %.2fs"
            % (x1, y1, x2, y2, duration))


def _verb_scroll(inp, pos, opts, usage):
    if not pos:
        raise DesktopError("usage: %s" % usage)
    try:
        amount = int(pos[0])
    except ValueError:
        raise DesktopError("scroll amount must be an integer")
    amount = max(1, min(50, amount))
    up = bool(opts.get("up")) or opts.get("direction", "down") == "up"
    inp.scroll(amount, up)
    return "scroll %s x%d" % ("up" if up else "down", amount)


def _verb_type(inp, pos, opts, usage):
    text = " ".join(pos)
    if not text:
        raise DesktopError("no text given — usage: %s" % usage)
    inp.type_text(text)
    return "typed %d chars" % len(text)


def _verb_key(inp, pos, opts, usage):
    if not pos:
        raise DesktopError("no key given — usage: %s" % usage)
    key, mods = _parse_key_combo(pos[0])
    inp.tap_key(key, mods)
    return ("key %s" % "+".join(mods + [key]))


def _verb_hotkey(inp, pos, opts, usage):
    if len(pos) < 2:
        raise DesktopError("usage: /desktop hotkey CTRL SHIFT T "
                           "--state ID")
    key, mods = _parse_key_combo("+".join(pos))
    inp.tap_key(key, mods)
    return ("hotkey %s" % "+".join(mods + [key]))


def _hold_sleep(seconds):
    """Bounded hold loop in small increments so interrupts surface
    fast; exceptions propagate (release happens in the caller's
    finally)."""
    end = time.monotonic() + seconds
    while True:
        remaining = end - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.05, remaining))


def _verb_hold(inp, pos, opts, usage):
    if not pos:
        raise DesktopError("no key given — usage: %s" % usage)
    key, mods = _parse_key_combo(pos[0])
    try:
        seconds = float(opts.get("seconds", "1"))
    except ValueError:
        raise DesktopError("--seconds must be a number")
    seconds = max(0.0, min(MAX_HOLD_SEC, seconds))   # hard cap 30s
    # GUARANTEED release: key_up runs in finally even when the sleep
    # loop raises (error, interrupt, user Escape killing the command).
    inp.key_down(key, mods)
    try:
        _hold_sleep(seconds)
    finally:
        inp.key_up(key, mods)
    return "held %s for %.2fs (released)" % ("+".join(mods + [key]),
                                             seconds)


_VERB_FNS = {
    "click": _verb_click,
    "move": _verb_move,
    "drag": _verb_drag,
    "scroll": _verb_scroll,
    "type": _verb_type,
    "key": _verb_key,
    "hotkey": _verb_hotkey,
    "hold": _verb_hold,
}

_VERB_USAGE = {
    "click": "/desktop click X Y [--button left|right|middle] "
             "[--double] --state ID",
    "move": "/desktop move X Y --state ID",
    "drag": "/desktop drag X1 Y1 X2 Y2 [--duration S] --state ID",
    "scroll": "/desktop scroll AMOUNT [--up|--down] --state ID",
    "type": "/desktop type TEXT --state ID",
    "key": "/desktop key COMBO --state ID (e.g. ctrl+c)",
    "hotkey": "/desktop hotkey CTRL SHIFT T --state ID",
    "hold": "/desktop hold KEY --seconds S --state ID",
}


def _mutate(verb, pos, opts, state_id=None, idem_key=None,
            dispatcher=None):
    """Shared mutation pipeline.  Returns (status, text) with status
    in ("dispatched", "refused", "replayed"); PRINTS NOTHING (callers
    print).  Steps: idem replay -> grounding (state TTL) -> preflight
    -> backend dispatch (input backend, or `dispatcher` for AT-SPI
    node actions) -> successor screenshot -> idem store."""
    usage = _VERB_USAGE.get(verb, verb)
    label = " ".join([verb] + list(pos))
    if idem_key is None:
        idem_key = opts.get("idem")       # --idem from any caller path
    if idem_key:
        cached = _idem_lookup(idem_key)
        if cached is not None:
            return "replayed", cached
    sid = state_id or opts.get("state")
    if not sid:
        return ("refused",
                "desktop: no observation referenced — take one with "
                "/desktop shot (or /desktop tree), then pass --state "
                "<id>")
    if _get_state(sid) is None:
        return "refused", "desktop: %s" % STATE_EXPIRED_MSG
    try:
        coords = _coord_list(verb, pos, usage)
    except DesktopError as exc:
        return "refused", "desktop: %s" % exc
    ok, why = _preflight(coords)
    if not ok:
        return "refused", "desktop: preflight failed — %s" % why
    if dispatcher is not None:
        try:
            msg = dispatcher()
        except DesktopError as exc:
            return "refused", "desktop: %s" % exc
        backend = "atspi"
    else:
        inp, reason = _get_input()
        if inp is None:
            return "refused", "desktop: %s" % reason
        try:
            msg = _VERB_FNS[verb](inp, pos, opts, usage)
        except DesktopError as exc:
            return "refused", "desktop: %s" % exc
        except (OSError, ValueError) as exc:
            return "refused", "desktop: %s failed: %s" % (verb, exc)
        backend = inp.name
    lines = ["desktop: %s dispatched via %s — %s" % (label, backend,
                                                     msg)]
    succ = _successor_shot()
    if succ is not None:
        sid2, res = succ
        lines.append("  successor: %s (%dx%d) — state %s (next "
                     "actions: --state %s)"
                     % (res["path"], res["w"], res["h"], sid2, sid2))
    else:
        lines.append("  (successor screenshot skipped — no capture "
                     "backend)")
    text = "\n".join(lines)
    if idem_key:
        _idem_store(idem_key, text)
    return "dispatched", text


# ── Command bodies (each PRINTS its result, returns None) ────────────

def _cmd_status(rest):
    b = _detect_backends(force=True)
    plat = b["platform"]
    print("desktop: backend probe (platform: %s)" % plat)
    rows = []

    def row(name, avail, note):
        rows.append((name, "yes" if avail else "no", note))

    if plat == "linux":
        row("/dev/uinput", b.get("uinput"),
            "write access for pure-stdlib input injection"
            if b.get("uinput") else "absent or not writable (uaccess/"
                                    "udev rule needed)")
        row("xdotool", b.get("xdotool"),
            "X11 input backend" if b.get("xdotool")
            else "not on PATH")
        row("grim", b.get("grim"),
            "Wayland capture" if b.get("grim") else "not on PATH")
        row("gnome-screenshot", b.get("gnome-screenshot"),
            "GNOME capture" if b.get("gnome-screenshot")
            else "not on PATH")
        row("scrot", b.get("scrot"),
            "X11 capture" if b.get("scrot") else "not on PATH")
        row("xwd", b.get("xwd"),
            "bare-X11 capture (pure-stdlib decode+PNG encode)"
            if b.get("xwd") else "not on PATH")
        row("xrandr", b.get("xrandr"),
            "screen size query" if b.get("xrandr") else "not on PATH")
        row("DISPLAY/WAYLAND_DISPLAY", b.get("display"),
            "display env present" if b.get("display")
            else "unset%s" % (" — X sockets found"
                              if b.get("x_sockets") else ""))
        row("AT-SPI (gdbus/busctl)", b.get("atspi"),
            "accessibility tree" if b.get("atspi") else "not on PATH")
        row("D-Bus session", b.get("dbus_session"),
            "session bus reachable" if b.get("dbus_session")
            else "no session bus detected")
    elif plat == "mac":
        row("screencapture", b.get("screencapture"),
            "macOS capture" if b.get("screencapture") else "not on PATH")
        row("osascript", b.get("osascript"),
            "System Events input" if b.get("osascript")
            else "not on PATH")
    elif plat == "win":
        row("user32 (ctypes)", b.get("user32"),
            "SendInput/metrics available" if b.get("user32")
            else "ctypes.windll unavailable")
    else:
        print("  unsupported platform '%s' — no backends probed"
              % plat)
        return
    if plat != "mac":
        rows.append(("screencapture (macOS)", "n/a",
                     "not on macOS" if plat != "mac" else ""))
        rows.append(("osascript (macOS)", "n/a",
                     "not on macOS" if plat != "mac" else ""))
    if plat != "win":
        rows.append(("user32 (Windows)", "n/a",
                     "not on Windows" if plat != "win" else ""))
    print("  %-26s %-5s %s" % ("backend", "avail", "notes"))
    for name, avail, note in rows:
        print("  %-26s %-5s %s" % (name, avail, note))
    # chosen backends + screen size
    caps = _capture_backends()
    print("  capture chain: %s"
          % (" -> ".join(n for _, n in caps) if caps
             else "(none — screenshots unavailable)"))
    inp, reason = _get_input()
    print("  input backend: %s" % (inp.name if inp else reason))
    size = _screen_size()
    print("  screen size: %s"
          % ("%dx%d" % size if size else "unknown (bounds check "
                                          "skipped)"))
    if plat == "linux" and not b.get("atspi"):
        print("  note: %s" % _atspi_no_backend_msg())


def _cmd_shot(rest):
    pos, opts = _parse_opts(rest.split(), val_flags=("path",))
    path = opts.get("path")
    if path and not path.endswith(".png"):
        path += ".png"
    sid, res = _observe_shot(path)
    print("desktop: shot saved %s" % res["path"])
    print("  geometry: %dx%d   backend: %s" % (res["w"], res["h"],
                                               res["backend"]))
    print("  sidecar: %s.json" % res["path"])
    print("  state: %s (valid %ds — pass --state %s to act)"
          % (sid, int(STATE_TTL), sid))


def _print_mut(verb, rest, bool_flags=(), val_flags=()):
    pos, opts = _parse_mut_opts(rest.split(), bool_flags, val_flags)
    idem = opts.pop("idem", None)
    status, text = _mutate(verb, pos, opts, idem_key=idem)
    print(text)
    if status == "replayed":
        print("  (idempotent replay of the original result)")


def _cmd_click(rest):
    _print_mut("click", rest, bool_flags=("double",),
               val_flags=("button",))


def _cmd_move(rest):
    _print_mut("move", rest)


def _cmd_drag(rest):
    _print_mut("drag", rest, val_flags=("duration",))


def _cmd_scroll(rest):
    _print_mut("scroll", rest, bool_flags=("up", "down"),
               val_flags=("direction",))


def _cmd_type(rest):
    _print_mut("type", rest)


def _cmd_key(rest):
    _print_mut("key", rest)


def _cmd_hotkey(rest):
    _print_mut("hotkey", rest)


def _cmd_hold(rest):
    _print_mut("hold", rest, val_flags=("seconds",))


def _cmd_parse(rest):
    pos, opts = _parse_opts(rest.split(), val_flags=("state",))
    sid = opts.get("state")
    if sid:
        st = _get_state(sid)
        if st is None:
            print("desktop: %s" % STATE_EXPIRED_MSG)
            return
    else:
        latest = _latest_shot_state()
        if latest is not None:
            sid, st = latest
        else:
            # no live observation — take a fresh one
            try:
                sid, res = _observe_shot()
                st = _get_state(sid)
                print("desktop: took a fresh shot first (%dx%d)"
                      % (res["w"], res["h"]))
            except DesktopError as exc:
                print("desktop: %s" % exc)
                return
    if st is None or st["kind"] != "shot":
        print("desktop: state %s is not a screenshot — use /desktop "
              "shot first" % sid)
        return
    path = st["data"].get("path", "")
    try:
        with open(path, "rb") as fh:
            png = fh.read(SHOT_MAX_BYTES + 1)
    except OSError as exc:
        print("desktop: cannot read screenshot %s: %s" % (path, exc))
        return
    if len(png) > SHOT_MAX_BYTES:
        print("desktop: screenshot exceeds %d bytes — re-capture at "
              "a lower resolution" % SHOT_MAX_BYTES)
        return
    b64 = base64.b64encode(png).decode("ascii")
    try:
        reply = _vision_request(b64, VISION_PROMPT)
    except DesktopError as exc:
        print("desktop: %s" % exc)
        return
    elements, ok = _extract_elements(reply)
    if ok:
        print("desktop: %d element(s) from state %s:"
              % (len(elements), sid))
        for el in elements:
            print("  %s" % json.dumps(el))
        print("  act on a bbox center: /desktop click X Y --state %s"
              % sid)
    else:
        print("desktop: vision reply was not valid JSON (raw text "
              "below)")
        print(reply[:3000])
        print("  note: re-run /desktop parse, or ground manually "
              "from the screenshot")


def _print_tree(nodes, truncated):
    for i, n in enumerate(nodes):
        indent = "  " * n["depth"]
        acts = ("  [actions: %s]" % ", ".join(n["actions"])
                if n["actions"] else "")
        role = n["role"] or "(no role)"
        name = (' "%s"' % n["name"][:60]) if n["name"] else ""
        print("%s[%d] %s%s%s" % (indent, i, role, name, acts))
    if truncated:
        print("  (tree truncated at %d nodes / %.0fs budget)"
              % (TREE_MAX_NODES, TREE_BUDGET_SEC))


def _cmd_tree(rest):
    pos, opts = _parse_opts(rest.split(), val_flags=("depth",))
    depth = None
    if opts.get("depth"):
        try:
            depth = int(opts["depth"])
        except ValueError:
            print("desktop: --depth must be an integer")
            return
    if _dbus_tool() is None:
        print("desktop: %s" % _atspi_no_backend_msg())
        return
    try:
        sid, nodes = _atspi_snapshot(depth)
    except DesktopError as exc:
        print("desktop: %s" % exc)
        if "accessibility" not in str(exc):   # specific advice wins
            print("  %s" % _atspi_no_backend_msg())
        return
    print("desktop: a11y tree — %d node(s), state %s (valid %ds)"
          % (len(nodes), sid, int(STATE_TTL)))
    _print_tree(nodes, _LAST_TREE.get("truncated", False)
                if _LAST_TREE else False)
    print("  find text: /desktop find <text>   act on nodes: "
          "/desktop press <n> --state %s" % sid)


def _cmd_find(rest):
    text = rest.strip()
    if not text:
        print("desktop: usage: /desktop find <text>")
        return
    if _dbus_tool() is None:
        print("desktop: %s" % _atspi_no_backend_msg())
        return
    try:
        sid, tree = _ensure_tree()
    except DesktopError as exc:
        print("desktop: %s" % exc)
        return
    needle = text.lower()
    matches = [i for i, n in enumerate(tree["nodes"])
               if needle in ("%s %s" % (n["name"], n["role"])).lower()]
    print("desktop: %d match(es) for %r (tree state %s)"
          % (len(matches), text, sid))
    for i in matches:
        n = tree["nodes"][i]
        acts = ("  [actions: %s]" % ", ".join(n["actions"])
                if n["actions"] else "")
        print("  [%d] %s \"%s\"%s" % (i, n["role"], n["name"][:60],
                                      acts))
    if matches:
        print("  act: /desktop press <n> --state %s (or set_text / "
              "set_value)" % sid)


def _node_action(rest, action):
    """Shared body for press/set_text/set_value (AT-SPI node
    actions routed through the mutation pipeline)."""
    val_flags = ("state", "idem")
    pos, opts = _parse_opts(rest.split(), val_flags=val_flags)
    if not pos or not pos[0].isdigit():
        print("desktop: usage: /desktop %s <node-index> [...] "
              "--state ID" % action)
        return
    idx = int(pos[0])
    node, tree_sid = _node_by_index(idx)
    if node is None:
        if tree_sid is None:
            print("desktop: %s" % STATE_EXPIRED_MSG)
        else:
            print("desktop: node index %d not in the live tree — "
                  "re-run /desktop tree" % idx)
        return
    # grounding: the tree snapshot's state must be live (and any
    # explicit --state must agree with it)
    explicit = opts.get("state")
    if explicit and explicit != tree_sid:
        print("desktop: %s" % STATE_EXPIRED_MSG)
        return
    bus, path = node["bus"], node["path"]

    def _do_press():
        if not node["actions"]:
            raise DesktopError("node [%d] (%s %r) exposes no AT-SPI "
                               "actions" % (idx, node["role"],
                                            node["name"]))
        _dbus_call(bus, path, _IFACE_ACTION, "DoAction", "i", (0,))
        return "DoAction(%s) on [%d] %s %r" % (
            node["actions"][0], idx, node["role"], node["name"])

    def _do_set_text():
        text = " ".join(pos[1:])
        if not text:
            raise DesktopError("no text given — usage: /desktop "
                              "set_text <n> <text>")
        _dbus_call(bus, path, _IFACE_EDITABLE, "SetTextContents",
                   "s", (text,))
        return "set_text on [%d] %s %r" % (idx, node["role"],
                                           node["name"])

    def _do_set_value():
        if len(pos) < 2:
            raise DesktopError("no value given — usage: /desktop "
                               "set_value <n> <value>")
        try:
            value = float(pos[1])
        except ValueError:
            raise DesktopError("value must be numeric")
        try:
            _dbus_call(bus, path, _IFACE_VALUE, "SetValue", "d",
                       (value,))
            how = "SetValue"
        except DesktopError:
            _dbus_call(bus, path, _IFACE_VALUE, "SetCurrentValue",
                       "d", (value,))
            how = "SetCurrentValue"
        return "%s(%g) on [%d] %s %r" % (how, value, idx,
                                          node["role"], node["name"])

    dispatcher = {"press": _do_press, "set_text": _do_set_text,
                  "set_value": _do_set_value}[action]
    status, text = _mutate(action, pos, opts, state_id=tree_sid,
                          idem_key=opts.get("idem"),
                          dispatcher=dispatcher)
    print(text)
    if status == "replayed":
        print("  (idempotent replay of the original result)")


def _cmd_press(rest):
    _node_action(rest, "press")


def _cmd_set_text(rest):
    _node_action(rest, "set_text")


def _cmd_set_value(rest):
    _node_action(rest, "set_value")


# ── Transactions ─────────────────────────────────────────────────────

TXN_MAX_STEPS = 20
_TXN_ACTS = frozenset(_VERB_FNS)


def _cmd_txn(rest):
    """Ordered batch of 1-20 actions against ONE observation.
    --steps "click 10 20; type hello; key enter" (semicolon
    separated; quoting optional when --steps is last).  Stops on the
    first failure; remaining steps are marked not_run.  Per-action
    idempotency keys are derived (uuid5) from the txn --idem (or the
    state) + step index + step text, so a retried txn replays the
    ORIGINAL per-action results instead of double-dispatching."""
    steps_text = None
    m = (re.search(r'--steps\s+"([^"]*)"', rest)
         or re.search(r"--steps\s+'([^']*)'", rest))
    if m:
        steps_text = m.group(1)
        rest = (rest[:m.start()] + rest[m.end():]).strip()
    else:
        m = re.search(r"--steps\s+(.+)$", rest, re.S)
        if m:
            steps_text = m.group(1)
            rest = (rest[:m.start()] + rest[m.end():]).strip()
    pos, opts = _parse_opts(rest.split(), val_flags=("state", "idem"))
    sid = opts.get("state")
    idem = opts.get("idem")
    if not steps_text or not sid:
        print("desktop: usage: /desktop txn --state ID --steps "
              "\"click 10 20; type hello; key enter\" [--idem UUID]")
        return
    if _get_state(sid) is None:
        print("desktop: %s" % STATE_EXPIRED_MSG)
        return
    steps = [s.strip() for s in steps_text.split(";") if s.strip()]
    if not (1 <= len(steps) <= TXN_MAX_STEPS):
        print("desktop: txn needs 1-%d steps, got %d"
              % (TXN_MAX_STEPS, len(steps)))
        return
    # whole-txn replay shortcut
    if idem:
        cached = _idem_lookup("txn:" + idem)
        if cached is not None:
            print(cached)
            print("  (idempotent replay of the original txn result)")
            return
    base = idem or ("state:" + sid)
    results = []                       # (step, status, first line)
    statuses = {"dispatched": 0, "replayed": 0, "refused": 0,
                "not_run": 0}
    for i, step in enumerate(steps):
        try:
            tokens = step.split()
            verb = tokens[0].lower()
            if verb not in _TXN_ACTS:
                results.append((step, "refused",
                                "not a txn action (%s)" % verb))
                statuses["refused"] += 1
                break
            step_pos, step_opts = _parse_mut_opts(tokens[1:])
            # steps ALWAYS run against the txn's single observation
            step_opts.pop("state", None)
            step_opts.pop("idem", None)
            derived = str(uuid.uuid5(uuid.NAMESPACE_URL,
                                     "prism32-desktop-txn:%s:%d:%s"
                                     % (base, i, step)))
            status, text = _mutate(verb, step_pos, step_opts,
                                  state_id=sid, idem_key=derived)
        except DesktopError as exc:
            status, text = "refused", "desktop: %s" % exc
        first = text.splitlines()[0] if text else ""
        results.append((step, status, first))
        statuses[status] = statuses.get(status, 0) + 1
        if status == "refused":
            break
    # unexecuted tail
    run_count = len(results)
    for step in steps[run_count:]:
        results.append((step, "not_run", "skipped (earlier step "
                                         "failed)"))
        statuses["not_run"] += 1
    print("desktop: txn against state %s — %d step(s): dispatched=%d "
          "replayed=%d refused=%d not_run=%d"
          % (sid, len(steps), statuses["dispatched"],
             statuses["replayed"], statuses["refused"],
             statuses["not_run"]))
    for i, (step, status, first) in enumerate(results, 1):
        print("  %d. [%s] %s" % (i, status, step))
        if first:
            print("       %s" % first)
    if statuses["refused"]:
        print("  stopped at first failure — re-observe (/desktop "
              "shot) and re-run the remaining steps as a new txn")
    if idem:
        summary = ("desktop: txn (idem %s) — dispatched=%d "
                    "replayed=%d refused=%d not_run=%d"
                    % (idem, statuses["dispatched"],
                       statuses["replayed"], statuses["refused"],
                       statuses["not_run"]))
        _idem_store("txn:" + idem, summary)


# ── Usage + dispatcher ───────────────────────────────────────────────

_SHORT_USAGE = """desktop commands (/desktop <sub> [...]):
  status                      probe capture/input/a11y backends (table)
  shot [--path P]             screenshot + state_id (valid 30s)
  tree [--depth N]            AT-SPI accessibility tree (state_id'd)
  find <text>                 search the tree; prints node indices
  parse [--state ID]          vision-parse the screenshot (bboxes)
  click X Y [--button B] [--double] --state ID
  move X Y --state ID
  drag X1 Y1 X2 Y2 [--duration S] --state ID
  scroll AMOUNT [--up|--down] --state ID
  type TEXT --state ID
  key COMBO --state ID        (e.g. ctrl+c)
  hotkey CTRL SHIFT T --state ID
  hold KEY --seconds S --state ID   (cap 30s, guaranteed release)
  press <n> | set_text <n> <text> | set_value <n> <value>   --state ID
  txn --state ID --steps "click 10 20; type hi; key enter" [--idem U]
Mutating actions require a fresh --state <id> (30s TTL); all accept
--idem <uuid> for idempotent retries. Full rules: /desktop help."""

_SUBCOMMANDS = {
    "status": _cmd_status,
    "shot": _cmd_shot, "screenshot": _cmd_shot,
    "click": _cmd_click,
    "move": _cmd_move,
    "drag": _cmd_drag,
    "scroll": _cmd_scroll,
    "type": _cmd_type,
    "key": _cmd_key,
    "hotkey": _cmd_hotkey,
    "hold": _cmd_hold,
    "parse": _cmd_parse,
    "tree": _cmd_tree,
    "find": _cmd_find,
    "press": _cmd_press,
    "set_text": _cmd_set_text, "settext": _cmd_set_text,
    "set_value": _cmd_set_value, "setvalue": _cmd_set_value,
    "txn": _cmd_txn,
}


def _usage(rest=""):
    print(USAGE_CONTEXT)


def cmd_desktop(args_str, history, cmd_log):
    """/desktop dispatcher.  PRINTS results and returns None; every
    failure surfaces as 'desktop: <error>' — never a session
    crash."""
    try:
        rest = (args_str or "").strip()
        if not rest or rest.lower() in ("help", "?"):
            _usage()
            return
        tokens = rest.split(None, 1)
        sub = tokens[0].lower()
        handler = _SUBCOMMANDS.get(sub)
        if handler is None:
            print("desktop: unknown subcommand '%s' — try /desktop "
                  "help" % sub)
            print(_SHORT_USAGE)
            return
        handler(tokens[1] if len(tokens) > 1 else "")
    except KeyboardInterrupt:
        raise    # let the host handle interrupt keys as it always does
    except SystemExit:
        raise
    except Exception as exc:
        print("desktop: %s" % exc)


# ── Registration ─────────────────────────────────────────────────────

ADVERTISEMENT = (
    "[desktop_control] /desktop — observe then act on the operator's "
    "desktop: /desktop shot (screenshot + state_id), /desktop tree "
    "(AT-SPI), /desktop parse (vision grounding), and grounded input "
    "actions (click/move/drag/scroll/type/key/hotkey/hold + node "
    "actions press/set_text/set_value + batch txn).  OBSERVE THEN ACT: "
    "every mutating action must reference a fresh --state <id> (30s "
    "TTL) from /desktop shot or /desktop tree — expired observations "
    "are refused with 'observation expired'.  Preflight refuses "
    "actions with no display or out-of-bounds coordinates.  Backends "
    "degrade honestly per platform (xdotool or /dev/uinput; grim/"
    "gnome-screenshot/scrot/xwd; osascript; SendInput; gdbus/busctl "
    "AT-SPI) and a pure-stdlib xwd->PNG fallback works on bare X11.  "
    "Successor screenshots follow every dispatched action.  "
    "/desktop status reports the whole matrix."
)


def register(plugin_api):
    global api
    api = plugin_api
    try:
        os.makedirs(DESKTOP_DIR, exist_ok=True)
    except OSError:
        pass
    plugin_api.registry.register(
        "desktop", cmd_desktop,
        aliases=["desk"],
        description="Control the operator's desktop: screenshots, "
                    "mouse/keyboard, a11y tree, vision grounding "
                    "(observation state_id + 30s TTL safety rail)",
        category="Desktop Automation",
    )
    plugin_api.inject_context(ADVERTISEMENT)


def on_boot(plugin_api):
    plugin_api.inject_context(USAGE_CONTEXT)


def on_shutdown(plugin_api=None):
    """Release the shared uinput device (guaranteed cleanup)."""
    global _UINPUT_INSTANCE
    with _UINPUT_LOCK:
        dev = _UINPUT_INSTANCE
        _UINPUT_INSTANCE = None
    if dev is not None:
        try:
            dev.destroy()
        except Exception:
            pass
