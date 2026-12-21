"""
Prism32 Chrome/Chromium Browser Plugin — /chrome and /chromium
==============================================================

Real web browsing from inside the agent.  By default it drives a
SEPARATE automation Chrome window (its own throwaway profile:
`chrome --user-data-dir=/tmp/prism32_chrome --new-window`) so the
operator's everyday browsing — and their media playback — is never
disturbed; an explicit user-data-dir=... (or window=current) opts into
another session: same profile, same logins, same cookies — no re-auth.
Built directly on the Chrome DevTools Protocol (CDP) over a
WebSocket, speaking the wire protocol with pure stdlib sockets — NO
websocket-client package, NO asyncio, NO event loops (one plain daemon
reader thread drains the socket: responses by id, events — e.g.
Browser.downloadWillBegin/Progress — into the download table). This
mirrors the firefox_browser plugin's architecture (command handlers
PRINT results and return None; a plugin error prints 'chrome: <error>'
and NEVER kills the host REPL).

CDP WIRE PROTOCOL
-----------------
Discovery (plain HTTP on the debugging port, default 9222):
    GET /json/version   -> browser-level info incl. webSocketDebuggerUrl
    GET /json/list      -> array of targets (tabs): {id, type, title, url,
                           webSocketDebuggerUrl}. type == "page" are tabs;
                           service_workers/extensions are NOT tabs.
    GET /json/activate/<id>   -> focus a tab
    GET /json/close/<id>      -> close a tab

Per-tab WebSocket (webSocketDebuggerUrl, e.g.
ws://127.0.0.1:9222/devtools/page/<id>) carries JSON messages:
    client -> server:  {"id": <int>, "method": "<Domain.method>",
                        "params": {...}}
    server -> client:  {"id": <int>, "result": {...}}      (success)
                       {"id": <int>, "error": {"message": ...}} (failure)
                       {"method": "<Event>", "params": {...}}   (event,
                       NO id — must be skipped while waiting for the
                       matching id; CDP floods events like
                       Page.loadEventFired / Network.requestWillBeSent).

WebSocket framing (RFC 6455): client frames MUST be masked; text frames
opcode 0x1, continuation 0x0 (FIN bit marks the last fragment), ping
0x9 must be answered with a pong 0xA echoing the payload, close 0x8
ends the connection. Payload length: 7-bit (<126), then 16-bit (126),
then 64-bit (127). The handshake is an HTTP GET with
Upgrade: websocket + Sec-WebSocket-Key, answered with 101 and
Sec-WebSocket-Accept = base64(SHA1(key + RFC-6455-GUID)).

COMMANDS USED (verified against Chrome's current protocol):
    Page.navigate           {"url"} -> {"frameId"}
    Page.reload / Page.stopLoading
    Page.captureScreenshot  {"format": "png"} -> {"data": base64 PNG}
    Runtime.evaluate        {"expression", "returnByValue": true}
                            -> {"result": {"type", "value"},
                                "exceptionDetails"?}
    DOM.enable / DOM.getDocument {"depth": 0} -> {"root": {"nodeId":...}}
    DOM.querySelector       {"nodeId", "selector"} -> {"nodeId"} (0 = none)
    DOM.getBoxModel         {"nodeId"} -> {"content": [x1,y1..x4,y4]}
    Input.dispatchMouseEvent{"type": mouseMoved|mousePressed|mouseReleased,
                             "x", "y", "button", "clickCount"}
    Input.insertText        {"text"} — types into the FOCUSED element
    Input.dispatchKeyEvent  {"type": rawKeyDown|keyUp|char, "key", "code",
                             "windowsVirtualKeyCode", "text"}
    DOM.setFileInputFiles   {"files": [abs paths], "nodeId"} — REAL file
                            upload into <input type=file> (fox parity)
    Target.createTarget {"url"} -> {"targetId"} — OUR tabs (tracked)
    Target.closeTarget  {"targetId"} — guarded close (tab close --force)
    Page.getNavigationHistory -> {entries, currentIndex};
    Page.navigateToHistoryEntry {"entryId"} — exact back/forward
    Browser.setDownloadBehavior {"behavior","downloadPath",
                            "eventsEnabled"} — downloads into
                            ~/.prism32/chrome_downloads + the
                            downloadWillBegin/Progress event stream
    Browser.grantPermissions {"permissions", "origin"?} — clipboard
                            (clipboardReadWrite/SanitizedWrite) for
                            /chrome clip
    Browser.getVersion    -> {"product", ...} (/chrome status)
    Target.activateTarget / Target.closeTarget (also via HTTP above)

ENABLE / COOKIES (mirrors the fox plugin's contract):
    `/chrome start` NEVER closes Chrome. It attaches to the user's
    RUNNING Chrome when its debugging port is live — that is how the
    operator's existing cookies/sessions apply (Chrome must have been
    launched with --remote-debugging-port=9222). If Chrome runs WITHOUT
    the debugging port, start prints one honest line: run /chrome
    enable.
    `/chrome enable` is the ONE-TIME permanent enable: if the port is
    live it just attaches ("already enabled"); else it asks (Enter) for
    ONE graceful restart (SIGTERM = clean shutdown; session restore
    brings the tabs back), relaunches Chrome with
    --remote-debugging-port=9222, and patches a user-level .desktop
    copy of the launcher so every FUTURE normal launch keeps the
    debugging port (marker-guarded, idempotent). No other command ever
    signals Chrome. NOTE: Chrome >= 136 refuses --remote-debugging-port
    on the DEFAULT user-data-dir (security hardening) — when the
    relaunch does not open the port, enable says so honestly and prints
    the manual alternative (--user-data-dir=<copy-of-profile>).
"""

import base64
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from urllib.parse import quote_plus, urlparse

# Prism32 plugin API (set by register()).
api = None


def _spawn_env():
    """Child env with desktop DISPLAY/XAUTHORITY discovery — /chrome over
    SSH on a machine with a live desktop session used to die with 'no
    DISPLAY environment variable specified' (remote session 2026-12-18)."""
    try:
        if api is not None and hasattr(api, 'spawn_env'):
            return api.spawn_env()
    except Exception:
        pass
    return None

# ── Locations (all plugin files live under ~/.prism32/chrome/) ──────
CHROME_DIR = os.path.join(os.path.expanduser("~"), ".prism32", "chrome")
STATE_FILE = os.path.join(CHROME_DIR, "state.json")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9222

# How long /chrome enable waits for a SIGTERMed Chrome to exit cleanly.
TERM_WAIT_SEC = 20.0

# The honest one-time notice /chrome enable prints before the ONE restart.
ENABLE_NOTICE = (
    "Enabling browser control requires ONE Chrome restart (session "
    "restore brings all your tabs back — nothing is lost). Save any "
    "unsaved work in Chrome, then press Enter (Ctrl-C to cancel).")

# ── Separate automation window (never disturb the operator) ─────────
# Browsing launches a SEPARATE Chrome instance on this throwaway
# user-data-dir — `chrome --user-data-dir=/tmp/prism32_chrome
# --new-window` — so the operator's everyday browser window is never
# opened into, focused, or had tabs added to.  The isolated window can
# be minimized or ignored at will.  (Also sidesteps Chrome >= 136
# refusing --remote-debugging-port on the DEFAULT user-data-dir.)
# The directory sits under the prism32 home dir (PERSISTENT):
# ~/.prism32/chrome_automation — cookie syncs survive restarts, and
# logins copied from the operator's profile persist.
AUTOMATION_USER_DATA = (
    os.path.join(os.path.expanduser("~/.prism32"), "chrome_automation")
    if os.path.isdir(os.path.expanduser("~/.prism32"))
    else os.path.join(tempfile.gettempdir(), "prism32_chrome"))

# Where Browser.setDownloadBehavior routes downloads (never the user's
# default download folder — the automation window must not mix with the
# operator's files).
DOWNLOAD_DIR = (
    os.path.join(os.path.expanduser("~/.prism32"), "chrome_downloads")
    if os.path.isdir(os.path.expanduser("~/.prism32"))
    else os.path.join(tempfile.gettempdir(), "prism32_chrome_downloads"))


def _user_chrome_cookie_db():
    """The operator's everyday Chrome cookies DB path, or None.
    Handles Linux + macOS layout (Network/Cookies newer, Cookies older)."""
    homes = [
        os.path.expanduser("~/.config/google-chrome"),
        os.path.expanduser("~/Library/Application Support/Google/Chrome"),
        os.path.expanduser("~/.config/chromium"),
    ]
    for root in homes:
        if not os.path.isdir(root):
            continue
        for profile in ("Default", "Profile 1"):
            for sub in ("Network/Cookies", "Cookies"):
                p = os.path.join(root, profile, sub)
                if os.path.exists(p):
                    return p
    return None


def _sync_cookies_to_automation():
    """Copy the operator's login cookies into the automation user-data-dir
    so the automation window is signed into the same sites. Plain file
    copy (the everyday browser holds an exclusive sqlite lock, so the
    online-backup API hangs; a hot copy of the DB + journal is
    consistent enough — sqlite recovers on next open).
    Only called right before launch (automation window not running)."""
    src = _user_chrome_cookie_db()
    if not src:
        return False
    # MIRROR THE SOURCE LAYOUT: the automation window runs the same
    # browser binary that owns `src`, so it expects its cookie DB at
    # the same sub-path — stock Chrome uses <profile>/Network/Cookies,
    # but some distro builds (Arch's chromium 158) still use
    # <profile>/Cookies.  Writing to the wrong one means the browser
    # never even opens the synced cookies.
    if os.path.basename(os.path.dirname(src)) == "Network":
        dst = os.path.join(AUTOMATION_USER_DATA, "Default", "Network",
                           "Cookies")
    else:
        dst = os.path.join(AUTOMATION_USER_DATA, "Default", "Cookies")
    try:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
    except OSError:
        return False
    try:
        for stale in (dst + "-wal", dst + "-shm", dst + "-journal"):
            try:
                os.remove(stale)
            except OSError:
                pass
        shutil.copy2(src, dst)
        for suffix in ("-wal", "-journal"):
            side = src + suffix
            if os.path.exists(side):
                try:
                    shutil.copy2(side, dst + suffix)
                except OSError:
                    pass
        return True
    except Exception:
        return False

# The question /chrome enable asks before any enable work.  'separate'
# is recommended and the unattended default; 'current' is the old
# behaviour (drives the operator's everyday Chrome).
WINDOW_MODE_PROMPT = "Use separate automation window (recommended) or current browser?"

# Marker comment in the patched user-level .desktop (idempotence guard).
DESKTOP_MARKER = "# prism32-chrome"

_CONNECT_TIMEOUT = 8
_CMD_TIMEOUT = 360

# Frame caps (Bug-hardening): an over-long header/body raises instead of
# eating memory.
_MAX_HEADER_BYTES = 8 * 1024
_MAX_BODY_BYTES = 10 * 1024 * 1024

TEXT_CAP = 3000

# Single-key events for /chrome key: name -> (key, code, vkcode, text).
KEY_EVENTS = {
    "enter": ("Enter", "Enter", 13, "\r"),
    "return": ("Enter", "Enter", 13, "\r"),
    "tab": ("Tab", "Tab", 9, ""),
    "esc": ("Escape", "Escape", 27, ""),
    "escape": ("Escape", "Escape", 27, ""),
    "backspace": ("Backspace", "Backspace", 8, ""),
    "space": (" ", "Space", 32, " "),
    "delete": ("Delete", "Delete", 46, ""),
    "home": ("Home", "Home", 36, ""),
    "end": ("End", "End", 35, ""),
    "pageup": ("PageUp", "PageUp", 33, ""),
    "pagedown": ("PageDown", "PageDown", 34, ""),
    "up": ("ArrowUp", "ArrowUp", 38, ""),
    "arrowup": ("ArrowUp", "ArrowUp", 38, ""),
    "down": ("ArrowDown", "ArrowDown", 40, ""),
    "arrowdown": ("ArrowDown", "ArrowDown", 40, ""),
    "left": ("ArrowLeft", "ArrowLeft", 37, ""),
    "arrowleft": ("ArrowLeft", "ArrowLeft", 37, ""),
    "right": ("ArrowRight", "ArrowRight", 39, ""),
    "arrowright": ("ArrowRight", "ArrowRight", 39, ""),
    # parity with fox PUA_KEYS (shift/ctrl/alt/insert/...)
    "shift": ("Shift", "ShiftLeft", 16, ""),
    "control": ("Control", "ControlLeft", 17, ""),
    "ctrl": ("Control", "ControlLeft", 17, ""),
    "alt": ("Alt", "AltLeft", 18, ""),
    "insert": ("Insert", "Insert", 45, ""),
    "pause": ("Pause", "Pause", 19, ""),
    "help": ("Help", "Help", 47, ""),
    "clear": ("Clear", "NumpadClear", 12, ""),
    "null": ("Unidentified", "", 0, ""),
    "cancel": ("Cancel", "", 3, ""),
}

SEARCH_ENGINES = {
    "ddg": "https://duckduckgo.com/?q={q}",
    "lite": "https://lite.duckduckgo.com/lite/?q={q}",
    "google": "https://www.google.com/search?q={q}",
    "startpage": "https://www.startpage.com/sp/search?query={q}",
    "marginalia": "https://old-search.marginalia.nu/search?query={q}",
    "mojeek": "https://www.mojeek.com/search?q={q}",
    "wiby": "https://wiby.com/?q={q}",
}

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

# Client->server messages larger than this are split into RFC 6455
# fragments (one text frame + continuation frames, FIN on the last).
# Chrome accepts fragmented CDP messages; large Runtime.evaluate
# scripts / DOM payloads no longer need a single giant frame.
_FRAGMENT_SIZE = 32768



class ChromeError(Exception):
    """Clean, printable failure (protocol or connection level)."""


# ── WebSocket framing (pure stdlib, RFC 6455) ───────────────────────

def _encode_frame(opcode, payload, mask=True, fin=True):
    """One WebSocket frame. Clients MUST mask (RFC 6455 §5.3). fin=False
    emits a non-final fragment (continuation frames follow)."""
    if not isinstance(payload, (bytes, bytearray)):
        raise TypeError("payload must be bytes")
    b0 = (0x80 if fin else 0x00) | (opcode & 0x0F)
    ln = len(payload)
    if ln < 126:
        header = bytes([b0, (0x80 if mask else 0x00) | ln])
    elif ln < 65536:
        header = bytes([b0, (0x80 if mask else 0x00) | 126]) \
            + struct.pack(">H", ln)
    else:
        header = bytes([b0, (0x80 if mask else 0x00) | 127]) \
            + struct.pack(">Q", ln)
    if not mask:
        return header + bytes(payload)
    key = os.urandom(4)
    masked = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
    return header + key + masked


def _decode_frame(data):
    """Parse ONE frame from a bytes buffer.
    Returns (fin, opcode, payload, consumed). Raises ChromeError on a
    truncated/hostile frame, ValueError when the body exceeds
    _MAX_BODY_BYTES."""
    if len(data) < 2:
        raise ChromeError("truncated websocket frame header")
    b0, b1 = data[0], data[1]
    fin = bool(b0 & 0x80)
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    ln = b1 & 0x7F
    off = 2
    if ln == 126:
        if len(data) < off + 2:
            raise ChromeError("truncated websocket frame length")
        ln = struct.unpack(">H", data[off:off + 2])[0]
        off += 2
    elif ln == 127:
        if len(data) < off + 8:
            raise ChromeError("truncated websocket frame length")
        ln = struct.unpack(">Q", data[off:off + 8])[0]
        off += 8
    if ln > _MAX_BODY_BYTES:
        raise ValueError(
            f"websocket frame body of {ln} bytes exceeds the "
            f"{_MAX_BODY_BYTES} byte limit")
    key = b""
    if masked:
        if len(data) < off + 4:
            raise ChromeError("truncated websocket mask key")
        key = data[off:off + 4]
        off += 4
    if len(data) < off + ln:
        raise ChromeError("truncated websocket frame payload")
    payload = bytes(data[off:off + ln])
    if masked:
        payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
    return fin, opcode, payload, off + ln


class _WS:
    """One RFC 6455 client connection to a CDP endpoint. Sends are
    serialized through _send_lock (the CDP reader thread answers pongs
    while the command thread sends); every recv goes through the CDP
    reader thread started by _CDP._start_reader()."""

    def __init__(self, url):
        parsed = urlparse(url)
        if parsed.scheme != "ws":
            raise ChromeError(f"not a ws:// URL: {url}")
        self.host = parsed.hostname or DEFAULT_HOST
        self.port = parsed.port or 80
        self.path = parsed.path or "/"
        self.sock = socket.create_connection((self.host, self.port),
                                             timeout=_CONNECT_TIMEOUT)
        self._buf = b""
        self.closed = False
        self._send_lock = threading.Lock()
        self._handshake()
        # After the handshake ALL reads happen on the CDP reader thread,
        # which blocks indefinitely — a stuck command is timed out by
        # _CDP.cmd's condition wait (which then closes this socket), not
        # by a per-recv socket timer that would kill an idle connection.
        self.sock.settimeout(None)

    # -- handshake ----------------------------------------------------

    def _handshake(self):
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            if len(buf) > _MAX_HEADER_BYTES:
                raise ChromeError("websocket handshake response too large")
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ChromeError(
                    "Chrome closed the socket during the websocket "
                    "handshake (is this really the CDP port?)")
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        self._buf = rest
        lines = head.decode("latin-1").split("\r\n")
        if " 101 " not in lines[0] and not lines[0].endswith(" 101"):
            raise ChromeError(
                f"websocket upgrade refused: {lines[0].strip()}")
        expect = base64.b64encode(
            hashlib.sha1((key + _WS_GUID).encode("ascii")).digest())
        accept = ""
        for ln in lines[1:]:
            if ln.lower().startswith("sec-websocket-accept:"):
                accept = ln.split(":", 1)[1].strip()
        if accept != expect.decode("ascii"):
            raise ChromeError("bad Sec-WebSocket-Accept from Chrome")

    # -- frame I/O ----------------------------------------------------

    def _recv_exact(self, n):
        while len(self._buf) < n:
            try:
                chunk = self.sock.recv(max(4096, n - len(self._buf)))
            except socket.timeout:
                raise ChromeError(
                    "timed out waiting for Chrome (page still loading?)")
            if not chunk:
                raise ChromeError("chrome websocket closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _recv_frame(self):
        head = self._recv_exact(2)
        b1 = head[1]
        ln = b1 & 0x7F
        extra = 2 if ln == 126 else (8 if ln == 127 else 0)
        if b1 & 0x80:
            extra += 4
        raw = head + self._recv_exact(extra)
        body_len = _decode_len(raw)
        raw += self._recv_exact(body_len)
        fin, opcode, payload, _ = _decode_frame(raw)
        return fin, opcode, payload

    def _send_raw(self, data):
        """sendall under the send lock (reader-thread pongs must never
        interleave with command-thread frames). Bare/test instances
        built via object.__new__ have no _send_lock — degrade to a
        plain sendall."""
        lock = getattr(self, "_send_lock", None)
        if lock is None:
            self.sock.sendall(data)
        else:
            with lock:
                self.sock.sendall(data)

    def send_text(self, text):
        """One text message, masked (RFC 6455 §5.3). Payloads larger
        than _FRAGMENT_SIZE are FRAGMENTED: a first text frame with
        FIN=0 followed by continuation frames (opcode 0x0), FIN set
        only on the last — receivers reassemble transparently."""
        payload = text.encode("utf-8")
        if len(payload) <= _FRAGMENT_SIZE:
            self._send_raw(_encode_frame(0x1, payload, mask=True))
            return
        off = 0
        first = True
        total = len(payload)
        while off < total:
            chunk = payload[off:off + _FRAGMENT_SIZE]
            off += len(chunk)
            opcode = 0x1 if first else 0x0
            self._send_raw(_encode_frame(opcode, chunk, mask=True,
                                         fin=off >= total))
            first = False

    def recv_text(self):
        """One complete text message (fragmentation + ping/pong handled).
        Raises ChromeError on close/EOF."""
        parts = []
        while True:
            if self.closed:
                raise ChromeError("chrome websocket closed")
            fin, opcode, payload = self._recv_frame()
            if opcode == 0x9:                      # ping -> pong
                self._send_raw(_encode_frame(0xA, payload, mask=True))
                continue
            if opcode == 0xA:                      # pong: ignore
                continue
            if opcode == 0x8:                      # close
                self.closed = True
                raise ChromeError("chrome websocket closed")
            if opcode in (0x1, 0x2, 0x0):
                parts.append(payload)
                if fin:
                    try:
                        return b"".join(parts).decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise ChromeError(f"bad UTF-8 from Chrome: {exc}")
            # unknown opcode: ignore per RFC 6455 §8.3 fallback

    def close(self):
        self.closed = True
        try:
            self._send_raw(_encode_frame(0x8, b"", mask=True))
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def _decode_len(raw):
    """Body length of an encoded frame (header only needed)."""
    b1 = raw[1]
    ln = b1 & 0x7F
    if ln == 126:
        return struct.unpack(">H", raw[2:4])[0]
    if ln == 127:
        return struct.unpack(">Q", raw[2:10])[0]
    return ln


# ── CDP request/response over one WebSocket ─────────────────────────

class _CDP:
    """One WebSocket to ONE tab target. A daemon READER THREAD drains
    the socket: responses (messages with an id) land in a reply table
    signalled through a Condition; events (no id) go to _dispatch_event
    (download tracking etc. — previously they were skipped, which made
    Browser.downloadWillBegin/Progress invisible). Methods are matched
    to replies by the integer id. Instances built via object.__new__
    (tests) fall back to the legacy inline loop, which dispatches
    events the same way."""

    def __init__(self, ws_url):
        self.ws = _WS(ws_url)
        self._next_id = 0
        self._cmd_timeout = _CMD_TIMEOUT
        self._start_reader()

    # -- reader thread ------------------------------------------------

    def _start_reader(self):
        self._cond = threading.Condition()
        self._replies = {}
        self._reader_error = None
        t = threading.Thread(target=self._reader_loop, daemon=True,
                             name="prism32-cdp-reader")
        t.start()

    def _reader_loop(self):
        try:
            while True:
                text = self.ws.recv_text()
                try:
                    msg = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "id" in msg:
                    with self._cond:
                        self._replies[msg["id"]] = msg
                        self._cond.notify_all()
                else:
                    self._dispatch_event(msg)
        except Exception as exc:               # socket closed/errored
            self._reader_error = exc
            try:
                with self._cond:
                    self._cond.notify_all()
            except Exception:
                pass

    def _dispatch_event(self, msg):
        """One CDP event (message without an id). Routed to the module
        event sink; a handler bug must NEVER kill the reader."""
        try:
            _on_cdp_event(msg)
        except Exception:
            pass

    # -- commands ------------------------------------------------------

    def cmd(self, method, params=None):
        """Send one CDP command, return its 'result' object. Events that
        race past the reply are consumed by the reader thread (or, in
        legacy inline mode, skipped here) — never confused with the
        response."""
        self._next_id += 1
        my_id = self._next_id
        self.ws.send_text(json.dumps(
            {"id": my_id, "method": method, "params": params or {}}))
        if getattr(self, "_replies", None) is None:
            return self._cmd_inline(method, my_id)
        deadline = time.time() + getattr(self, "_cmd_timeout",
                                         _CMD_TIMEOUT)
        with self._cond:
            while my_id not in self._replies:
                if self._reader_error is not None:
                    raise ChromeError(
                        f"chrome websocket closed while waiting for "
                        f"'{method}'")
                remaining = deadline - time.time()
                if remaining <= 0:
                    # Kill the socket (and with it the reader) so a
                    # stuck command cannot leak a blocked connection.
                    try:
                        self.ws.close()
                    except Exception:
                        pass
                    raise ChromeError(
                        f"timed out waiting for '{method}' "
                        "(page still loading?)")
                self._cond.wait(remaining)
            msg = self._replies.pop(my_id)
        if msg.get("error"):
            err = msg["error"]
            raise ChromeError(f"{err.get('message', err)!s}")
        return msg.get("result")

    def _cmd_inline(self, method, my_id):
        """Legacy mode (bare instances without a reader thread): poll
        recv_text right here, dispatch events, match the reply by id."""
        while True:
            msg = json.loads(self.ws.recv_text())
            if not isinstance(msg, dict):
                continue
            if "id" not in msg:
                self._dispatch_event(msg)      # event
                continue
            if msg.get("id") != my_id:
                continue                      # stale reply: skip
            if msg.get("error"):
                err = msg["error"]
                raise ChromeError(f"{err.get('message', err)!s}")
            return msg.get("result")

    def close(self):
        self.ws.close()


# ── Module state: one connection, one lock ──────────────────────────

_LOCK = threading.RLock()
_CONN = None            # live _CDP for the CURRENT tab, or None
_TARGET_ID = None       # id of the current tab target
_LAUNCH_PID = None
_OUR_TARGETS = set()    # target ids WE created via Target.createTarget
_AUTOMATION_OWNED = False  # we launched (or verified) OUR automation
                          # instance — its tabs are ours to close


# ── Download tracking (Browser.downloadWillBegin/Progress events) ───
# CDP pushes these as EVENTS on the page session's WebSocket; the reader
# thread routes them here. guids are unique per download; the table is
# capped so a long session cannot grow it without bound.

_MAX_DOWNLOADS = 100
_DOWNLOADS = {}          # guid -> {id, filename, url, received, total, state}


def _trim_downloads():
    """Keep at most _MAX_DOWNLOADS entries (drop oldest by insertion)."""
    while len(_DOWNLOADS) > _MAX_DOWNLOADS:
        del _DOWNLOADS[next(iter(_DOWNLOADS))]


def _new_download(guid):
    entry = {"id": guid, "filename": "", "url": "",
             "received": 0, "total": 0, "state": "inprogress"}
    _DOWNLOADS[guid] = entry
    _trim_downloads()
    return entry


def _on_cdp_event(msg):
    """Module event sink wired into _CDP._dispatch_event. Handles both
    the current Browser.download* and the legacy Page.download* names
    (Chrome moved the events between domains; both shapes are seen in
    the wild)."""
    method = msg.get("method") or ""
    params = msg.get("params") or {}
    if method.endswith("downloadWillBegin"):
        guid = params.get("guid")
        if not guid:
            return
        entry = _DOWNLOADS.get(guid) or _new_download(guid)
        if params.get("suggestedFilename"):
            entry["filename"] = params["suggestedFilename"]
        if params.get("url"):
            entry["url"] = params["url"]
    elif method.endswith("downloadProgress"):
        guid = params.get("guid")
        if not guid:
            return
        entry = _DOWNLOADS.get(guid) or _new_download(guid)
        entry["received"] = params.get("receivedBytes") or 0
        entry["total"] = params.get("totalBytes") or 0
        state = params.get("state")
        if state:
            entry["state"] = state


_DL_BEHAVIOR_DONE = False


def _ensure_download_behavior():
    """Best-effort, once per start: route downloads into DOWNLOAD_DIR
    and ask Chrome to emit downloadWillBegin/Progress events on this
    session (Browser.setDownloadBehavior). Some Chrome builds reject
    eventsEnabled (or the whole Browser-domain command) — degrade
    honestly: downloads then land wherever Chrome puts them and
    /chrome downloads shows the dir, not live events."""
    global _DL_BEHAVIOR_DONE
    if _DL_BEHAVIOR_DONE or _CONN is None:
        return
    _DL_BEHAVIOR_DONE = True
    for params in ({"behavior": "allow", "downloadPath": DOWNLOAD_DIR,
                    "eventsEnabled": True},
                   {"behavior": "allow", "downloadPath": DOWNLOAD_DIR}):
        try:
            _call("Browser.setDownloadBehavior", params)
            return
        except ChromeError:
            continue



# ── State file + probes ─────────────────────────────────────────────

def _read_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        if isinstance(st, dict):
            return st
    except (OSError, ValueError):
        pass
    return {}


def _dump_state(st):
    try:
        os.makedirs(CHROME_DIR, exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as fh:
            json.dump(st, fh)
    except OSError:
        pass


def _write_state(port, pid, user_data=""):
    st = _read_state()
    st.update({"port": port, "pid": pid, "user_data": user_data,
               "started": time.strftime("%Y-%m-%d %H:%M:%S")})
    _dump_state(st)


def _update_state(**fields):
    st = _read_state()
    st.update(fields)
    _dump_state(st)


def _pid_alive(pid):
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def _default_port():
    """Explicit env override > last state file > 9222 (valid ports only)."""
    env = os.environ.get("PRISM32_CHROME_PORT", "").strip()
    if env.isdigit():
        port = int(env)
        if 1 <= port <= 65535:
            return port
    st = _read_state()
    port = st.get("port")
    if isinstance(port, int) and 1 <= port <= 65535:
        return port
    return DEFAULT_PORT


def _chrome_probe():
    """True when a CDP endpoint answers on the debugging port (used by
    the unified /browser auto-detect). Fast fail."""
    url = f"http://{DEFAULT_HOST}:{_default_port()}/json/version"
    try:
        with urllib.request.urlopen(url, timeout=1.5) as resp:
            resp.read(256)
        return True
    except Exception:
        return False


# ── CDP HTTP endpoint helpers ───────────────────────────────────────

def _http_get_json(path, timeout=8):
    url = f"http://{DEFAULT_HOST}:{_default_port()}{path}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except (OSError, ValueError) as exc:
        raise ChromeError(
            f"cannot reach Chrome's debugging port at "
            f"{DEFAULT_HOST}:{_default_port()} ({exc}) — run /chrome start")


def _list_page_targets():
    """Tabs only: /json/list entries with type == 'page' (service
    workers and extensions are NOT tabs)."""
    data = _http_get_json("/json/list")
    if not isinstance(data, list):
        return []
    return [t for t in data
            if isinstance(t, dict) and t.get("type") == "page"]


# ── Connection plumbing ─────────────────────────────────────────────

def _connect(target_id=None):
    """(Re)establish the CDP connection to a tab. Prefers `target_id`,
    else the first page target. Raises ChromeError when not listening."""
    global _CONN, _TARGET_ID
    targets = _list_page_targets()
    if not targets:
        raise ChromeError(
            "Chrome is listening but has no page tabs — open a tab, or "
            "run /chrome open <url>")
    pick = None
    if target_id:
        for t in targets:
            if t.get("id") == target_id:
                pick = t
                break
        if pick is None:
            raise ChromeError(f"no tab with id {target_id}")
    else:
        pick = targets[0]
    try:
        _CONN = _CDP(pick["webSocketDebuggerUrl"])
    except (OSError, KeyError, socket.timeout) as exc:
        _CONN = None
        raise ChromeError(f"cannot open CDP websocket: {exc}")
    _TARGET_ID = pick.get("id")
    # Download tracking (best-effort — never blocks the attach).
    try:
        _ensure_download_behavior()
    except (ChromeError, OSError):
        pass
    return _CONN


def _close_conn():
    global _CONN, _TARGET_ID
    if _CONN is not None:
        try:
            _CONN.close()
        except Exception:
            pass
    _CONN = None
    _TARGET_ID = None


def _connected():
    return _CONN is not None


def _require_conn():
    if not _connected():
        raise ChromeError("not connected — run /chrome start")


# ── Auto-retry policy (mirrors the fox plugin) ──────────────────────
# Safe to re-send after a dropped connection: read-only commands.
# Everything else is a MUTATION and is NEVER auto-retried (a dropped
# socket may still have executed the click/type/navigate browser-side).
_IDEMPOTENT = {
    "Runtime.evaluate", "DOM.enable", "DOM.getDocument", "DOM.querySelector",
    "DOM.querySelectorAll", "DOM.getBoxModel", "Page.captureScreenshot",
    "Target.getTargetInfo", "Page.getNavigationHistory",
    "Browser.getVersion", "Browser.grantPermissions",
    "Browser.setDownloadBehavior",
}


def _call(method, params=None):
    """Send one CDP command under the module lock with one auto-reconnect
    for idempotent methods only. Returns the 'result' object."""
    global _CONN
    with _LOCK:
        for attempt in (1, 2):
            if _CONN is None:
                _connect()
            try:
                return _CONN.cmd(method, params)
            except (OSError, ChromeError) as exc:
                _close_conn()
                if method not in _IDEMPOTENT:
                    raise ChromeError(
                        f"connection to Chrome lost during '{method}' — it "
                        "may have executed, verify before retrying")
                if attempt == 1:
                    continue
                if isinstance(exc, ChromeError) and "lost during" not in str(exc):
                    raise
                raise ChromeError(f"connection to Chrome lost: {exc}")
    raise ChromeError("unreachable")


# Runtime.evaluate only accepts an EXPRESSION at the top level, but the
# scripts here are written function-body style ('var x = …; return x').
# Statement-style scripts are wrapped in an IIFE so `return` is legal.
_JS_STATEMENT_RE = re.compile(
    r"\breturn\b|^\s*(?:var|let|const|if|for|while|do|function)\b")


def _js_wrap(expression):
    """IIFE-wrap function-body style scripts; plain expressions pass
    through unchanged ('document.title' must keep working)."""
    expr = (expression or "").strip()
    if _JS_STATEMENT_RE.search(expr):
        return "(function(){\n" + expr + "\n})()"
    return expr


def _js(expression, await_promise=False):
    """Synchronous JS via Runtime.evaluate; returns the plain value.
    Accepts both function-body style ('return document.title') and a
    plain expression ('document.title'). await_promise=True resolves a
    returned Promise before answering (navigator.clipboard, fetch...)."""
    res = _call("Runtime.evaluate",
                {"expression": _js_wrap(expression), "returnByValue": True,
                 "awaitPromise": bool(await_promise)})
    if isinstance(res, dict) and res.get("exceptionDetails"):
        det = res["exceptionDetails"]
        text = det.get("text", "JS error")
        exc = det.get("exception", {})
        raise ChromeError(f"JS error: {exc.get('description') or text}")
    if isinstance(res, dict) and isinstance(res.get("result"), dict):
        return res["result"].get("value")
    return None


# ── Indexed page state (/chrome elements, click/type/describe <N>) ───
# The JS collector walks the SAME interactive selector set as /fox:
# links, buttons, inputs, selects, textareas, [onclick], [role=button].
# Every surviving element gets a data-prism32-idx="N" attribute IN THE
# LIVE DOM, so click/type/describe/options/select can re-resolve index
# N without fragile selector reconstruction. The table is page-scoped:
# a navigation invalidates it (the attribute is gone with the DOM) —
# handlers detect that and say to run /chrome elements again.

_ELEMENTS_COLLECTOR_JS = r"""
var sel = 'a[href], button, input, select, textarea, [onclick], [role="button"]';
var els = document.querySelectorAll(sel);
var out = [];
var idx = 0;
for (var i = 0; i < els.length; i++) {
  var el = els[i];
  var r = el.getBoundingClientRect();
  var st = window.getComputedStyle(el);
  if ((r.width <= 0 && r.height <= 0) || st.display === 'none'
      || st.visibility === 'hidden') { continue; }
  idx++;
  el.setAttribute('data-prism32-idx', String(idx));
  var txt = (el.innerText || el.value || el.getAttribute('aria-label')
             || el.getAttribute('title') || '')
            .replace(/\s+/g, ' ').trim();
  out.push({idx: idx, tag: el.tagName.toLowerCase(),
            text: txt.slice(0, 80),
            role: el.getAttribute('role') || '',
            type: (el.getAttribute('type') || '').toLowerCase(),
            value: (el.tagName === 'INPUT'
                    && (el.type || '').toLowerCase() === 'password')
                   ? '***' : (el.value || ''),
            id: el.id || '', name: el.getAttribute('name') || '',
            href: el.href || ''});
}
return [location.href, out];
"""

_ELEMENT_INDEX = {"url": None, "items": []}


def _elements_refresh():
    """Run the collector, store the table, return the items list."""
    res = _js(_ELEMENTS_COLLECTOR_JS)
    if not (isinstance(res, list) and len(res) == 2
            and isinstance(res[1], list)):
        raise ChromeError("could not collect page elements")
    _ELEMENT_INDEX["url"] = res[0]
    _ELEMENT_INDEX["items"] = res[1]
    return res[1]


def _idx_selector(n):
    """CSS selector for indexed element N (set by the collector)."""
    return '[data-prism32-idx="%d"]' % int(n)


def _element_index_coords(n):
    """Viewport center of indexed element N: scrollIntoView +
    getBoundingClientRect — Input.dispatchMouseEvent needs coords."""
    coords = _js(
        "var el = document.querySelector(" + json.dumps(_idx_selector(n))
        + ");"
        "if (!el) return null;"
        "el.scrollIntoView({block: 'center', inline: 'center'});"
        "var r = el.getBoundingClientRect();"
        "return [r.left + r.width / 2, r.top + r.height / 2];")
    if isinstance(coords, list) and len(coords) == 2:
        try:
            return (float(coords[0]), float(coords[1]))
        except (TypeError, ValueError):
            return None
    return None


def _describe_index_js(n):
    return ("var el = document.querySelector("
            + json.dumps(_idx_selector(n)) + ");"
            "if (!el) return null;"
            "var r = el.getBoundingClientRect();"
            "var attrs = {};"
            "for (var i = 0; i < el.attributes.length; i++) {"
            "  attrs[el.attributes[i].name] = el.attributes[i].value;"
            "}"
            "return {tag: el.tagName.toLowerCase(), id: el.id || '',"
            "  text: (el.innerText || '').replace(/\\s+/g, ' ').trim()"
            "    .slice(0, 300),"
            "  value: (el.value !== undefined ? String(el.value) : null),"
            "  attrs: attrs,"
            "  rect: [Math.round(r.left), Math.round(r.top),"
            "         Math.round(r.width), Math.round(r.height)],"
            "  html: el.outerHTML.slice(0, 500)};")


def _options_index_js(n):
    return ("var el = document.querySelector("
            + json.dumps(_idx_selector(n)) + ");"
            "if (!el) return null;"
            "if ((el.tagName || '').toUpperCase() !== 'SELECT')"
            "  return {error: 'not-select',"
            "           tag: el.tagName.toLowerCase()};"
            "var out = [];"
            "for (var i = 0; i < el.options.length; i++) {"
            "  out.push({text: el.options[i].text,"
            "            value: el.options[i].value,"
            "            selected: el.options[i].selected});"
            "}"
            "return out;")


def _select_index_js(n, value):
    return ("var el = document.querySelector("
            + json.dumps(_idx_selector(n)) + ");"
            "if (!el) return null;"
            "if ((el.tagName || '').toUpperCase() !== 'SELECT')"
            "  return {error: 'not-select',"
            "           tag: el.tagName.toLowerCase()};"
            "var want = " + json.dumps(value) + ";"
            "var hit = null;"
            "for (var i = 0; i < el.options.length; i++) {"
            "  if (el.options[i].value === want"
            "      || el.options[i].text === want) {"
            "    hit = el.options[i]; break;"
            "  }"
            "}"
            "if (!hit && /^\\d+$/.test(want)) {"
            "  var k = parseInt(want, 10);"
            "  if (k >= 1 && k <= el.options.length)"
            "    hit = el.options[k - 1];"
            "}"
            "if (!hit) return {error: 'no-match'};"
            "el.value = hit.value;"
            "el.dispatchEvent(new Event('input', {bubbles: true}));"
            "el.dispatchEvent(new Event('change', {bubbles: true}));"
            "return hit.text;")


# ── Small helpers used by command bodies ────────────────────────────

def _norm_url(url):
    u = url.strip()
    # Agents (LLMs) habitually quote URLs: '/chrome open "https://…"'
    # must not dnsNotFound on '"https://…' — strip MATCHED surrounding
    # quotes before anything else.
    if len(u) >= 2 and u[0] == u[-1] and u[0] in ("'", '"'):
        u = u[1:-1].strip()
    if u.startswith("data:"):
        return u
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", u) or u.startswith("about:"):
        return u
    if re.match(r"^(localhost|127\.0\.0\.1)([:/]|$)", u) or \
       re.match(r"^[^/:\s]+:\d+([/?#]|$)", u):
        return "http://" + u
    return "https://" + u


def _trim(text, limit=160):
    text = (text or "").strip().replace("\n", " / ")
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _page_title():
    return _js("return document.title;") or ""


def _page_url():
    return _js("return location.href;") or ""


# ── Selector argument parsing (same rules as the fox plugin) ────────

def _split_quoted(rest):
    s = (rest or "").strip()
    if s[:1] in ("\"", "'"):
        q = s[0]
        end = s.find(q, 1)
        if end == -1:
            return s[1:], ""
        return s[1:end], s[end + 1:].strip()
    return None, s


def _split_on_dashdash(s):
    in_q = None
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if in_q is not None:
            if ch == in_q:
                in_q = None
            i += 1
            continue
        if ch in "\"'":
            in_q = ch
            i += 1
            continue
        if ch == "-" and s.startswith("--", i):
            before_ok = (i == 0) or s[i - 1].isspace()
            after = i + 2
            after_ok = (after >= n) or s[after].isspace()
            if before_ok and after_ok:
                return s[:i], s[after:]
            i = after
            continue
        i += 1
    return s, None


# ── Element location (DOM.querySelector + JS fallback) ─────────────

def _dom_root_node():
    _call("DOM.enable", {})
    doc = _call("DOM.getDocument", {"depth": 0})
    return (doc or {}).get("root", {}).get("nodeId", 0)


def _dom_node_id(selector):
    """nodeId for the FIRST match of a CSS selector (0 when none)."""
    root = _dom_root_node()
    if not root:
        return 0
    res = _call("DOM.querySelector",
                {"nodeId": root, "selector": selector})
    return (res or {}).get("nodeId", 0) or 0


def _is_file_input(selector):
    """True when the first match of `selector` is an <input type=file>."""
    return bool(_js(
        "var el = document.querySelector(" + json.dumps(selector) + ");"
        "return !!(el && el.type === 'file');"))


def _upload_paths(text):
    """Existing file path(s) from the type text: the whole text first
    (paths may contain spaces), else whitespace/comma-split parts.
    Returns [] when nothing on disk matches."""
    text = (text or "").strip()
    if not text:
        return []
    if os.path.isfile(text):
        return [os.path.abspath(text)]
    parts = [p for p in re.split(r"[\s,]+", text) if p]
    if parts and all(os.path.isfile(p) for p in parts):
        return [os.path.abspath(p) for p in parts]
    return []


def _wait_exists(selector, wait_sec=8.0):
    deadline = time.time() + max(0.0, wait_sec)
    while True:
        found = _js(
            "return document.querySelector("
            + json.dumps(selector) + ") !== null;")
        if found:
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.25)


def _element_center(selector, n=1):
    """Viewport center of the nth match (1-based) via DOM box model;
    falls back to getBoundingClientRect JS. Returns (x, y) or None."""
    node = 0
    if n == 1:
        try:
            node = _dom_node_id(selector)
        except ChromeError:
            node = 0
    if node:
        try:
            box = _call("DOM.getBoxModel", {"nodeId": node})
            quad = (box or {}).get("content") or []
            if len(quad) == 8:
                xs = quad[0::2]
                ys = quad[1::2]
                return (sum(xs) / 4.0, sum(ys) / 4.0)
        except ChromeError:
            pass
    coords = _js(
        "var els = document.querySelectorAll("
        + json.dumps(selector) + ");"
        f"var e = els[{max(0, n - 1)}];"
        "if (!e) return null;"
        "e.scrollIntoView({block: 'center', inline: 'center'});"
        "var r = e.getBoundingClientRect();"
        "return [r.left + r.width / 2, r.top + r.height / 2];")
    if isinstance(coords, list) and len(coords) == 2:
        return (float(coords[0]), float(coords[1]))
    return None


# ── Running-Chrome detection + graceful close (ENABLE flow ONLY) ────

def _pgrep(args):
    try:
        out = subprocess.run(["pgrep"] + args, capture_output=True,
                             text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [int(p) for p in out.split() if p.isdigit()]


def _proc_comm(pid):
    """Process name for `pid` ('' when unknown).  Linux: /proc/<pid>/comm.
    macOS/BSD (no /proc): `ps -o ucomm=` — the short process name
    ('Google Chrome', 'Google Chrome Helper (Renderer)', ...)."""
    try:
        with open(f"/proc/{pid}/comm", "r", encoding="utf-8",
                  errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        pass
    try:
        out = subprocess.run(["ps", "-p", str(int(pid)), "-o", "ucomm="],
                             capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    return out.strip()


def _chrome_main_comm(comm):
    """True for a Chrome/Chromium MAIN-process name.  Linux comms are
    'chrome'/'chromium'; macOS's is 'Google Chrome'.  Helper processes
    ('Google Chrome Helper (Renderer)' etc., name possibly truncated by
    ps) must never match."""
    name = os.path.basename((comm or "").strip()).lower()
    if not name or "helper" in name or name.startswith("google chrome "):
        return False
    return (name.startswith("chrome") or name.startswith("chromium")
            or name.startswith("google-chrome") or name == "google chrome")


def _chrome_main_pids():
    """Pids of Chrome/Chromium MAIN processes (name-based, per-platform).
    Linux: `pgrep chrome|chromium`.  macOS: `pgrep -x "Google Chrome"` /
    `pgrep -x chromium` — helpers must never count."""
    if sys.platform == "darwin":
        pids = []
        for name in ("Google Chrome", "Chromium", "chromium"):
            pids += _pgrep(["-x", name])
        return pids
    return _pgrep(["chrome"]) + _pgrep(["chromium"])


def _chrome_running():
    """True if any Chrome/Chromium process is running.  Linux: pgrep by
    name.  macOS: the MAIN-process names plus a `pgrep -f` match on the
    .app bundle paths (Google Chrome.app / Chromium.app)."""
    if sys.platform == "darwin":
        return bool(_chrome_main_pids()
                    or _pgrep(["-f", "--", "Google Chrome.app"])
                    or _pgrep(["-f", "--", "Chromium.app"]))
    return bool(_pgrep(["chrome"]) or _pgrep(["chromium"]))


def _chrome_pids_for_cmdline(pattern):
    """Chrome MAIN-process pids whose command line contains `pattern`
    (e.g. a --user-data-dir path) — shells and this REPL mentioning the
    path are excluded via the comm check.  The '--' guard keeps a
    pattern that starts with '-' from being eaten as a pgrep option."""
    me, parent = os.getpid(), os.getppid()
    pids = []
    for pid in _pgrep(["-f", "--", pattern]):
        if pid in (me, parent):
            continue
        if _chrome_main_comm(_proc_comm(pid)):
            pids.append(pid)
    return pids


def _pid_gone(pid):
    """True when pid no longer exists OR is a zombie."""
    try:
        os.kill(pid, 0)
    except OSError:
        return True
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            stat = fh.read()
        tail = stat[stat.rindex(b")") + 2:]
        return tail.startswith(b"Z")
    except (OSError, ValueError):
        pass
    # macOS/BSD: no /proc — ps reports 'Z' (zombie) / 'X' (dead) while
    # the entry lingers.
    try:
        out = subprocess.run(["ps", "-p", str(int(pid)), "-o", "state="],
                             capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    state = out.strip()
    return state.startswith("Z") or state.startswith("X")


def _graceful_close_chrome(pattern=None):
    """DISABLED — never kills the user's browser. The automation window
    uses --user-data-dir and a separate profile, so killing is never
    needed. This function is kept as a no-op for backward compatibility."""
    return False
    _orig_close = None
def _graceful_close_chrome_DISABLED(pattern=None):
    """SIGTERM Chrome and wait for a CLEAN exit (never SIGKILL — Chrome
    saves the session on SIGTERM, which is what makes the enable restart
    tab-safe). pattern=None -> every Chrome/Chromium main process
    (Linux: `pkill -TERM chrome|chromium`; macOS: SIGTERM to the MAIN
    pids — name-based pkill there matches bundle helpers too); a
    pattern -> only matching instances. Returns True when all exited."""
    if pattern is None:
        if sys.platform == "darwin":
            for pid in _chrome_main_pids():
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
        else:
            ok = False
            for pat in ("chrome", "chromium"):
                try:
                    subprocess.run(["pkill", "-TERM", pat], timeout=10)
                    ok = True
                except (OSError, subprocess.SubprocessError) as exc:
                    print(f"chrome: could not signal {pat}: {exc}")
            if not ok:
                return False
        time.sleep(0.3)
    else:
        for pid in _chrome_pids_for_cmdline(pattern):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        time.sleep(0.3)
    deadline = time.time() + TERM_WAIT_SEC
    while time.time() < deadline:
        if pattern is None:
            alive = [p for p in _chrome_main_pids() if not _pid_gone(p)]
        else:
            alive = [p for p in _chrome_pids_for_cmdline(pattern)
                     if not _pid_gone(p)]
        if not alive:
            return True
        for pid in alive:
            try:
                os.waitpid(pid, os.WNOHANG)
            except (ChildProcessError, OSError):
                pass
        time.sleep(0.5)
    return False


def _chrome_binary():
    """Find the Chrome/Chromium binary — macOS .app bundles first, then
    Linux names on PATH, then Windows-ish fixed paths."""
    # macOS .app bundles
    if sys.platform == "darwin":
        for p in ("/Applications/Google Chrome.app/Contents/MacOS/"
                  "Google Chrome",
                  os.path.expanduser(
                      "~/Applications/Google Chrome.app/Contents/MacOS/"
                      "Google Chrome"),
                  "/Applications/Chromium.app/Contents/MacOS/Chromium",
                  os.path.expanduser(
                      "~/Applications/Chromium.app/Contents/MacOS/Chromium"),
                  "/Applications/Google Chrome Canary.app/Contents/MacOS/"
                  "Google Chrome Canary"):
            if os.path.exists(p):
                return p
    for name in ("google-chrome", "google-chrome-stable", "chromium",
                 "chromium-browser", "chrome"):
        path = shutil.which(name)
        if path:
            return path
    for path in ("/usr/bin/google-chrome", "/usr/bin/chromium",
                 "/Applications/Google Chrome.app/Contents/MacOS/"
                 "Google Chrome"):
        if os.path.exists(path):
            return path
    return "google-chrome"


def _app_bundle_for(binary):
    """'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome' ->
    '/Applications/Google Chrome.app'; '' when the binary is not inside
    an .app bundle.  Pure string logic (no filesystem access)."""
    if not binary:
        return ""
    parts = binary.split("/")
    for i, comp in enumerate(parts):
        if comp.endswith(".app"):
            return "/".join(parts[:i + 1])
    return ""


def _macos_open_cmd(argv):
    """macOS launch command for `argv`, or None when the binary must be
    exec'd directly.  A bundle binary is started through LaunchServices
    — `open -na <App.app> --args ...` — so the flags reach Chrome
    exactly like a Dock click with args (and a new instance is
    guaranteed even when another Chrome runs); the bare default-profile
    enable relaunch (no --user-data-dir) uses `open -a`.  Returns None
    for headless runs (SSH/automation — no LaunchServices) and for
    binaries outside an .app bundle."""
    if not argv:
        return None
    if any(a == "--headless" or a.startswith("--headless")
           for a in argv):
        return None
    app = _app_bundle_for(argv[0])
    if not app:
        return None
    flags = list(argv[1:])
    if ("--new-instance" in flags or "--new-window" in flags
            or any(a == "--user-data-dir" or a.startswith("--user-data-dir=")
                   for a in flags)):
        return ["open", "-na", app, "--args"] + flags
    return ["open", "-a", app, "--args"] + flags


class _OpenLaunchHandle:
    """Popen-shaped handle for a macOS `open` launch.  `open` exits
    immediately while the browser is still starting, so `.poll()` must
    NOT report 'gone' before the browser shows up — the attach loop's
    early-give-up check would otherwise abort a perfectly good launch.
    `.pid` is the browser's real main-process pid once one exists."""

    def __init__(self, opener, find_pids):
        self._opener = opener
        self._find_pids = find_pids
        self._seen = False

    @property
    def pid(self):
        pids = self._find_pids()
        if pids:
            self._seen = True
            return max(pids)
        return self._opener.pid if self._opener is not None else 0

    def poll(self):
        pids = self._find_pids()
        if pids:
            self._seen = True
            return None            # browser alive — keep waiting
        # Never seen it: still starting (give the attach loop its full
        # budget).  Seen it before and now gone: report the exit.
        return 0 if self._seen else None


def _spawn_chrome(argv):
    """Detach-launch Chrome (new session: it survives the REPL).
    macOS: launch the .app bundle via `open` (see _macos_open_cmd) so
    startup matches a Dock launch; falls back to direct exec when `open`
    cannot run the app (or the binary is not in a bundle / headless)."""
    if sys.platform == "darwin":
        cmd = _macos_open_cmd(argv)
        if cmd is not None:
            user_data = None
            for i, a in enumerate(argv):
                if a.startswith("--user-data-dir="):
                    user_data = a[len("--user-data-dir="):]
                elif a == "--user-data-dir" and i + 1 < len(argv):
                    user_data = argv[i + 1]

            def find_pids(user_data=user_data):
                if user_data:
                    return (_chrome_pids_for_cmdline(user_data)
                            or _chrome_main_pids())
                return _chrome_main_pids()

            try:
                opener = subprocess.Popen(
                    cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL, start_new_session=True)
            except OSError as exc:
                print(f"chrome: `open` launch failed ({exc}) — "
                      f"falling back to direct launch")
            else:
                try:
                    opener.wait(timeout=5)   # `open` exits right away
                except subprocess.TimeoutExpired:
                    pass
                if getattr(opener, "returncode", 0) not in (0, None):
                    print(f"chrome: `open` exited "
                          f"{opener.returncode} — falling back to "
                          f"direct launch")
                else:
                    return _OpenLaunchHandle(opener, find_pids)
    try:
        return subprocess.Popen(
            argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, start_new_session=True,
            env=_spawn_env())
    except OSError as exc:
        print(f"chrome: failed to launch Chrome: {exc}")
        return None


def _wait_attach(target_id=None, timeout=60.0, proc=None):
    """Poll until the CDP endpoint answers; sets _CONN. True/False."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with _LOCK:
                _close_conn()
                _connect(target_id)
            return True
        except (ChromeError, OSError):
            _close_conn()
            if proc is not None and proc.poll() is not None:
                return False
            time.sleep(0.5)
    return False


# ── Desktop-entry patch (make the debug port PERMANENT, one-time) ───

_DESKTOP_NAMES = (
    "google-chrome.desktop", "google-chrome-stable.desktop",
    "com.google.Chrome.desktop", "chromium.desktop",
    "chromium-browser.desktop", "org.chromium.Chromium.desktop",
)


def _desktop_data_dirs():
    dirs = []
    xdd = os.environ.get("XDG_DATA_DIRS", "")
    for d in (xdd.split(os.pathsep) if xdd else []):
        if d:
            dirs.append(os.path.join(d, "applications"))
    for d in ("/usr/local/share/applications", "/usr/share/applications"):
        if d not in dirs:
            dirs.append(d)
    return dirs


def _user_applications_dir():
    xdh = os.environ.get("XDG_DATA_HOME", "").strip()
    base = xdh if xdh else os.path.join(os.path.expanduser("~"),
                                        ".local", "share")
    return os.path.join(base, "applications")


def _find_system_desktop():
    for d in _desktop_data_dirs():
        for name in _DESKTOP_NAMES:
            path = os.path.join(d, name)
            if os.path.isfile(path):
                return path
    for d in _desktop_data_dirs():
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for name in names:
            if not name.endswith(".desktop"):
                continue
            path = os.path.join(d, name)
            try:
                with open(path, "r", encoding="utf-8",
                          errors="replace") as fh:
                    text = fh.read(200000)
            except OSError:
                continue
            if re.search(r"^Exec=\S*(chrome|chromium)\b", text, re.M):
                return path
    return None


def _debug_flag_exec(line):
    """One 'Exec=...' line with --remote-debugging-port=N inserted right
    after the executable (or wrapper target). Idempotent."""
    if not line.startswith("Exec=") or "--remote-debugging-port" in line:
        return line
    tokens = line[len("Exec="):].split()
    if not tokens:
        return line
    i = 0
    if os.path.basename(tokens[0]) == "env":
        i = 1
        while i < len(tokens) and "=" in tokens[i]:
            i += 1
    if i < len(tokens) and os.path.basename(tokens[i]) in ("flatpak",
                                                           "snap"):
        i += 1
        while i < len(tokens) and (tokens[i] == "run"
                                   or tokens[i].startswith("-")):
            i += 1
        i += 1
    else:
        i += 1
    tokens.insert(min(i, len(tokens)),
                  f"--remote-debugging-port={_default_port()}")
    return "Exec=" + " ".join(tokens)


def _print_manual_launcher_instructions():
    plat = sys.platform
    port = _default_port()
    if plat.startswith("win") or plat == "cygwin":
        print("chrome: no automatic launcher patch on Windows — one-time")
        print("  manual step: right-click your Chrome shortcut ->")
        print(f"  Properties -> Target, append:  --remote-debugging-port={port}")
    elif plat == "darwin":
        print("chrome: no automatic launcher patch on macOS — one-time")
        print("  manual step: launch Chrome with control enabled via")
        print(f'      open -a "Google Chrome" --args --remote-debugging-port={port}')
        print("  (save as a .command file / Dock item to make it permanent)")
    else:
        print("chrome: no chrome .desktop found — one-time manual step:")
        print(f"  add ` --remote-debugging-port={port}` to your Chrome")
        print("  launcher command so future starts have control enabled.")


def _patch_desktop_entry():
    """DISABLED — never patches the user's launcher. The automation
    window uses a separate user-data-dir and never needs launcher changes."""
    return
    _orig_patch = None
def _patch_desktop_entry_DISABLED():
    """Permanence step of /chrome enable. Prints what happened; never
    raises; idempotent via DESKTOP_MARKER."""
    if not sys.platform.startswith("linux"):
        _print_manual_launcher_instructions()
        return
    src = _find_system_desktop()
    if src is None:
        _print_manual_launcher_instructions()
        return
    dest = os.path.join(_user_applications_dir(), os.path.basename(src))
    if os.path.exists(dest):
        try:
            with open(dest, "r", encoding="utf-8", errors="replace") as fh:
                current = fh.read()
        except OSError as exc:
            print(f"chrome: could not check existing launcher: {exc}")
            return
        if DESKTOP_MARKER in current:
            print(f"chrome: launcher already patched — nothing to do "
                  f"({dest})")
            print("  undo: delete that file (the system launcher takes "
                  "over again)")
        else:
            print(f"chrome: {dest} already exists and was NOT created by "
                  "/chrome enable — leaving it alone.")
            print("  to make control permanent, add "
                  f"` --remote-debugging-port={_default_port()}` to its "
                  "Exec line(s) yourself.")
        return
    try:
        with open(src, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as exc:
        print(f"chrome: could not read {src}: {exc}")
        return
    out_lines = [_debug_flag_exec(ln) for ln in text.splitlines()]
    patched = sum(1 for a, b in zip(text.splitlines(), out_lines)
                  if a != b)
    new_text = "\n".join(out_lines) + (
        f"\n{DESKTOP_MARKER}: --remote-debugging-port added by /chrome "
        "enable (delete this file to undo)\n")
    try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "w", encoding="utf-8") as fh:
            fh.write(new_text)
    except OSError as exc:
        print(f"chrome: could not write {dest}: {exc}")
        return
    print(f"chrome: launcher patched (permanent): {dest}")
    print(f"  (copied from {src}; added the debugging flag to {patched} "
          "Exec line(s))")
    print("  undo: delete that file — the system launcher takes over "
          "again.")


def _print_real_session_hint():
    if _read_state().get("enabled"):
        return
    print("  tip: /chrome enable (one-time) makes your normal Chrome "
          "launcher start with control enabled — tabs and logins stay put.")


# ── Command bodies (each PRINTS its result, returns None) ──────────

# ── Window-mode plumbing (separate automation window vs current) ────

_WINDOW_CHOICES = {
    "1": "separate", "separate": "separate", "automation": "separate",
    "auto": "separate", "window": "separate", "new": "separate",
    "2": "current", "current": "current", "browser": "current",
    "default": "current", "user": "current", "main": "current",
}


def _parse_window_choice(text):
    """'separate|automation|window' (or 1) / 'current|browser' (or 2)
    -> the canonical mode; None when unrecognized."""
    return _WINDOW_CHOICES.get((text or "").strip().lower())


def _interactive_stdio():
    """True only when BOTH ends are interactive: stdin a tty (the
    operator can answer) AND stdout a tty (the operator can SEE the
    question). Dispatch contexts capture stdout (Prism32's
    dispatch_capture swaps in a StringIO) — a prompt printed there is
    invisible and input() hangs the agent loop forever (see the
    firefox plugin's twin helper for the 2026-12 incident)."""
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except Exception:
        return False


def _prompt_window_mode():
    """The enable-flow question: separate automation window (recommended)
    or the operator's current browser?  Interactive stdin reads an
    answer (re-asking on garbage); non-interactive contexts show the
    prompt and default to the RECOMMENDED separate window so the
    operator's everyday browsing is never disturbed."""
    print(WINDOW_MODE_PROMPT)
    print("  1. Separate automation window (recommended)")
    print("  2. Current browser")
    if not _interactive_stdio():
        print("  (context is not interactive — defaulting to 1. Separate "
              "automation window (recommended); pass "
              "window=separate|current to choose otherwise)")
        return "separate"
    while True:
        try:
            answer = input("window [1-2]: ")
        except (EOFError, OSError):
            print("  (no answer — defaulting to 1. Separate automation "
                  "window (recommended))")
            return "separate"
        choice = _parse_window_choice(answer)
        if choice is not None:
            return choice
        print("  please answer 1 or 2 (Separate automation window "
              "(recommended) / Current browser)")


def _chrome_start(rest):
    """Attach to a running CDP port, else launch Chrome with
    --remote-debugging-port. NEVER closes Chrome.

    With no user-data-dir argument this launches the SEPARATE
    automation window on the throwaway AUTOMATION_USER_DATA profile —
    `chrome --user-data-dir=/tmp/prism32_chrome --new-window` — so the
    operator's everyday browser window is never disturbed.  An explicit
    user-data-dir=<path> (or window=current) is the opt-in to driving
    another profile."""
    global _CONN, _LAUNCH_PID, _AUTOMATION_OWNED, _DL_BEHAVIOR_DONE
    tokens = rest.split()
    port = None
    user_data = None
    gui = None
    mode = None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("port="):
            if not tok[5:].isdigit():
                print(f"chrome: bad port '{tok[5:]}'")
                return
            port = int(tok[5:])
        elif tok.startswith("user-data-dir="):
            user_data = tok[len("user-data-dir="):]
        elif tok.startswith("window=") or tok.startswith("mode="):
            mode = _parse_window_choice(tok.split("=", 1)[1])
            if mode is None:
                print(f"chrome: bad window mode '{tok.split('=', 1)[1]}' — "
                      "use window=separate|current")
                return
        elif tok == "current":
            mode = "current"
        elif tok in ("separate", "automation", "auto"):
            mode = "separate"
        elif tok in ("headless", "gui", "visible"):
            gui = tok in ("gui", "visible")
        else:
            print(f"chrome: unexpected argument '{tok}' (usage: /chrome "
                  "start [port=N] [user-data-dir=<path>] "
                  "[window=separate|current] [gui|headless])")
            return
        i += 1

    # No user-data-dir (and no window=current) = the separate automation
    # window — never the operator's default profile.
    use_automation = user_data is None and mode != "current"
    if use_automation:
        user_data = AUTOMATION_USER_DATA

    # Fresh session: re-arm download tracking for whatever we attach to.
    _DL_BEHAVIOR_DONE = False

    with _LOCK:
        _close_conn()
        try:
            _connect()
            # Ownership: a live CDP is OURS to drive only when the
            # automation instance (its own user-data-dir) is the one
            # listening — that is what makes its tabs closable without
            # --force. A foreign Chrome (the operator's debug-port
            # Chrome) keeps its tabs protected.
            _AUTOMATION_OWNED = bool(
                use_automation
                and _chrome_pids_for_cmdline(AUTOMATION_USER_DATA))
            _write_state(_default_port(), _LAUNCH_PID
                         or _read_state().get("pid", ""),
                         user_data or _read_state().get("user_data", ""))
            print(f"chrome: attached to running Chrome on port "
                  f"{_default_port()}")
            _print_status_body()
            _print_real_session_hint()
            return
        except ChromeError:
            _close_conn()

    if not use_automation and _chrome_running():
        print("chrome: Chrome is running without the debugging port — "
              "run `/chrome enable` (one-time; tabs are restored)")
        return

    launch_port = port if port is not None else _default_port()
    argv = [_chrome_binary(), f"--remote-debugging-port={launch_port}",
            "--remote-allow-origins=*"]
    if use_automation:
        # SEPARATE AUTOMATION WINDOW: its own throwaway profile, its own
        # window — the operator's everyday Chrome is never touched.
        # --user-data-dir=... --new-window (also the documented
        # workaround for Chrome >= 136 blocking the debug port on the
        # DEFAULT user-data-dir). Cookie sync first: carry the
        # operator's logins (Reddit etc.) into the automation window.
        _sync_cookies_to_automation()
        argv += [f"--user-data-dir={AUTOMATION_USER_DATA}", "--new-window"]
    elif user_data:
        argv += [f"--user-data-dir={user_data}", "--new-window"]
    if gui is False:
        argv += ["--headless=new"]

    proc = _spawn_chrome(argv)
    if proc is None:
        return
    print(f"chrome: launching: {' '.join(argv[1:])} (pid {proc.pid}); "
          f"waiting for port {launch_port}...")
    if launch_port != _default_port():
        _update_state(port=launch_port)
    attached = _wait_attach(proc=proc)
    if not attached:
        _close_conn()
        print(f"chrome: could not reach the CDP port {launch_port} after "
              "60s. If this Chrome (>= 136) blocks --remote-debugging-port "
              "on the default profile, run /chrome enable for the honest "
              "manual steps.")
        return
    _LAUNCH_PID = proc.pid
    # we launched OUR isolated window (a custom user-data-dir or
    # window=current session is NOT ours: its tabs keep the guard)
    _AUTOMATION_OWNED = use_automation
    _write_state(launch_port, proc.pid,
                 user_data or _read_state().get("user_data", ""))
    print(f"chrome: Chrome launched and attached on port {launch_port} "
          f"(pid {proc.pid})")
    _print_status_body()
    _print_real_session_hint()


def _chrome_enable_separate(port=None, gui=None):
    """Enable control in the SEPARATE automation window —
    `chrome --user-data-dir=/tmp/prism32_chrome --new-window`.  This
    flow NEVER closes the operator's everyday Chrome, NEVER patches
    their launcher, and NEVER opens a tab in their window: it only
    launches (or attaches to) the isolated instance the operator can
    minimize or ignore."""
    global _LAUNCH_PID, _AUTOMATION_OWNED, _DL_BEHAVIOR_DONE
    user_data = AUTOMATION_USER_DATA
    _DL_BEHAVIOR_DONE = False

    # An automation instance is already running: attach to it (and only
    # to it — a live CDP on some other profile is not ours).
    if _chrome_pids_for_cmdline(user_data):
        with _LOCK:
            _close_conn()
            try:
                _connect()
                _AUTOMATION_OWNED = True
                _write_state(_default_port(),
                             _LAUNCH_PID or _read_state().get("pid"),
                             user_data)
                _update_state(enabled=True, window="separate")
                print(f"chrome: separate automation window already "
                      f"enabled — attached on port {_default_port()}")
                _print_status_body()
                print("  this is a SEPARATE window — minimize or ignore "
                      "it; your everyday Chrome was not touched")
                return
            except ChromeError:
                _close_conn()

    launch_port = port if port is not None else _default_port()
    # Cookie sync: carry the operator's logins into the automation window.
    if _sync_cookies_to_automation():
        print("chrome: synced your login cookies into the automation "
              "window (same sites, signed in)")
    argv = [_chrome_binary(), f"--remote-debugging-port={launch_port}",
            "--remote-allow-origins=*",
            f"--user-data-dir={AUTOMATION_USER_DATA}", "--new-window"]
    if gui is False:
        argv += ["--headless=new"]
    if launch_port != _default_port():
        _update_state(port=launch_port)

    proc = _spawn_chrome(argv)
    if proc is None:
        return
    print(f"chrome: launching the separate automation window: "
          f"{' '.join(argv[1:])} (pid {proc.pid}); waiting for port "
          f"{launch_port}...")
    attached = _wait_attach(proc=proc)
    if not attached:
        _close_conn()
        print(f"chrome: the automation window did not answer on port "
              f"{launch_port} within 60s. Your everyday Chrome was NOT "
              "touched. Retry /chrome enable window=separate.")
        return
    _LAUNCH_PID = proc.pid
    _AUTOMATION_OWNED = True
    _write_state(launch_port, proc.pid, user_data)
    _update_state(enabled=True, window="separate")
    print(f"chrome: separate automation window ready on port "
          f"{launch_port} (pid {proc.pid})")
    _print_status_body()
    print("  this is a SEPARATE window — minimize or ignore it; your "
          "everyday Chrome was never closed, focused, or modified. "
          "(launcher NOT patched — it does not need to be)")


def _chrome_enable(rest):
    """/chrome enable — asks "Use separate automation window
    (recommended) or current browser?" first (window=separate|current
    skips the question).  'separate' (recommended; the 'now' default)
    NEVER closes Chrome and NEVER patches the launcher: it launches/
    attaches the isolated automation window on AUTOMATION_USER_DATA.
    'current' is the ONE-TIME permanent enable of the everyday browser —
    the ONLY flow that ever closes Chrome, and it does it exactly once,
    gracefully."""
    global _LAUNCH_PID
    tokens = rest.split()
    port = None
    user_data = None
    gui = None
    now = False
    window_sel = None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "now":
            now = True
        elif tok.startswith("port="):
            if not tok[5:].isdigit():
                print(f"chrome: bad port '{tok[5:]}'")
                return
            port = int(tok[5:])
        elif tok.startswith("user-data-dir="):
            user_data = tok[len("user-data-dir="):]
        elif tok.startswith("window=") or tok.startswith("mode="):
            raw = tok.split("=", 1)[1]
            window_sel = _parse_window_choice(raw)
            if window_sel is None:
                print(f"chrome: bad window mode '{raw}' — use "
                      "window=separate|current")
                return
        elif tok in ("headless", "gui", "visible"):
            gui = tok in ("gui", "visible")
        else:
            print(f"chrome: unexpected argument '{tok}' (usage: /chrome "
                  "enable [now] [port=N] [user-data-dir=<path>] "
                  "[window=separate|current])")
            return
        i += 1

    # WINDOW MODE: "Use separate automation window (recommended) or
    # current browser?" — explicit window= wins; 'now' (automation)
    # defaults to the RECOMMENDED separate window; interactive stdin
    # asks.  'separate' never closes Chrome and never patches the
    # launcher: it just runs the isolated AUTOMATION_USER_DATA instance.
    mode = window_sel
    if mode is None:
        if now:
            print("chrome: unattended ('now') — defaulting to 1. "
                  "Separate automation window (recommended) (pass "
                  "window=separate|current to choose otherwise)")
            mode = "separate"
        else:
            mode = _prompt_window_mode()
    if mode == "separate":
        _chrome_enable_separate(port, gui)
        return

    # SAFETY: "current browser" mode is DISABLED. It used to kill and
    # restart the user's everyday Chrome, breaking media playback and
    # hijacking their session. ALL requests now route through the
    # separate automation window — the user's browser is NEVER touched.
    print("chrome: 'current browser' mode is disabled for safety —")
    print("  it used to kill and restart YOUR Chrome (breaking media,")
    print("  hijacking your session). Using the separate automation")
    print("  window instead. Your everyday browser is never touched.")
    _chrome_enable_separate(port, gui)
    return

    # (a) Already live? Attach + persist.
    with _LOCK:
        _close_conn()
        try:
            _connect()
            _write_state(_default_port(), _read_state().get("pid"),
                         user_data or _read_state().get("user_data", ""))
            _update_state(enabled=True)
            print(f"chrome: already enabled — attached to running Chrome "
                  f"on port {_default_port()}")
            _print_status_body()
            _patch_desktop_entry()
            return
        except ChromeError:
            _close_conn()

    # (b) Chrome running WITHOUT the debugging port: one honest restart.
    pattern = None
    if user_data:
        pattern = user_data
        running = bool(_chrome_pids_for_cmdline(pattern))
    else:
        running = _chrome_running()

    if running and not now:
        if not _interactive_stdio():
            print(f"chrome: {ENABLE_NOTICE}")
            print("  (context is not interactive, so Chrome was NOT "
                  "closed — re-run /chrome enable in your terminal to "
                  "confirm the one-time restart, or use '/chrome enable "
                  "now' to skip the confirmation)")
            return
        print(f"chrome: {ENABLE_NOTICE}")
        try:
            input()
        except KeyboardInterrupt:
            print("chrome: cancelled — Chrome was NOT closed")
            return
        except (EOFError, OSError) as exc:
            print(f"chrome: could not read confirmation ({exc!r}) — "
                  "Chrome was NOT closed; retry /chrome enable")
            return

    # (c) Graceful close (SIGTERM; never SIGKILL).
    if running:
        print("chrome: closing Chrome gracefully (SIGTERM — session "
              "saved, tabs come back on the relaunch)...")
        if not _graceful_close_chrome(pattern):
            print(f"chrome: Chrome did not finish exiting within "
                  f"{int(TERM_WAIT_SEC)}s (a save dialog?). Nothing was "
                  "relaunched — close it and run /chrome enable again.")
            return

    # (d) Relaunch detached WITH the debugging port.
    launch_port = port if port is not None else _default_port()
    argv = [_chrome_binary(), f"--remote-debugging-port={launch_port}",
            "--remote-allow-origins=*"]
    if user_data:
        argv += ["--user-data-dir", user_data]
    if gui is False:
        argv += ["--headless=new"]

    proc = _spawn_chrome(argv)
    if proc is None:
        return
    verb = ("relaunched" if running else "launched")
    print(f"chrome: {verb} with control enabled: {' '.join(argv[1:])} "
          f"(pid {proc.pid}); waiting for port {launch_port}...")
    if launch_port != _default_port():
        _update_state(port=launch_port)
    attached = _wait_attach(proc=proc)

    if attached:
        _LAUNCH_PID = proc.pid
        _write_state(launch_port, proc.pid,
                     user_data or _read_state().get("user_data", ""))
        _update_state(enabled=True)

    # (e) Permanence: patch the user-level launcher copy (idempotent).
    _patch_desktop_entry()

    if attached:
        print(f"chrome: enabled — attached to Chrome on port {launch_port} "
              f"(pid {proc.pid}); enabled for good: future normal launches "
              "have control too")
        _print_status_body()
    else:
        _close_conn()
        print(f"chrome: Chrome {verb}, but the CDP port {launch_port} did "
              "not answer within 60s. NOTE: Chrome >= 136 refuses "
              "--remote-debugging-port on the DEFAULT user-data-dir. "
              "Honest alternatives: (1) run Chrome with "
              "--user-data-dir=<copy of your profile> so cookies still "
              "apply, or (2) use /chrome start against a Chrome you "
              "launched yourself with the debugging port.")


def _print_status_body():
    if not _connected():
        return
    try:
        pid = _LAUNCH_PID or _read_state().get("pid")
        print(f"  pid:   {pid if pid else '?'}")
        print(f"  url:   {_page_url()}")
        print(f"  title: {_page_title()}")
    except ChromeError as exc:
        print(f"  (page info unavailable: {exc})")


def _chrome_status(rest):
    st = _read_state()
    if _connected():
        print(f"chrome: connected to {DEFAULT_HOST}:{_default_port()} "
              f"(tab {_TARGET_ID})")
        try:
            ver = _call("Browser.getVersion", {}) or {}
            if ver.get("product"):
                print(f"  browser: {ver['product']}")
        except ChromeError:
            pass                    # ancient builds: honest silence
        _print_status_body()
    else:
        port = st.get("port")
        pid = st.get("pid")
        if _chrome_probe():
            print(f"chrome: CDP port {port or _default_port()} is live but "
                  "not attached — run /chrome start")
        else:
            print("chrome: not connected — run /chrome start")
        if port:
            alive = "running" if _pid_alive(pid) else "not running"
            print(f"  (state file: port {port}, pid {pid or '?'} — {alive})")
    if st.get("enabled"):
        print("  enabled: launcher starts Chrome with control "
              "(/chrome enable was run)")


def _chrome_open(rest):
    _require_conn()
    if not rest.strip():
        print("chrome: usage: /chrome open <url>")
        return
    url = _norm_url(rest)
    _call("Page.navigate", {"url": url})
    _wait_load()
    print(f"chrome: opened {_page_url()}")
    print(f"  title: {_page_title()}")


def _wait_load(timeout=20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            state = _js("return document.readyState;")
        except ChromeError:
            return
        if state == "complete":
            return
        time.sleep(0.25)


def _chrome_back(rest):
    """Back via Page.getNavigationHistory -> Page.navigateToHistoryEntry
    (the CDP-native history walk: exact entry ids, no JS guessing).
    Falls back to window.history.back() on Chrome builds without the
    history commands."""
    _require_conn()
    try:
        hist = _call("Page.getNavigationHistory", {}) or {}
    except ChromeError:
        _js("window.history.back(); return true;")
        _wait_load()
        print(f"chrome: back — {_page_url()}")
        print(f"  title: {_page_title()}")
        return
    entries = hist.get("entries") or []
    cur = hist.get("currentIndex", 0)
    if not (isinstance(cur, int) and cur > 0 and entries):
        print("chrome: no back history — this is the first page in this "
              "tab")
        return
    prev = entries[cur - 1] or {}
    entry_id = prev.get("entryId")
    if entry_id is None:
        print("chrome: no back entry available")
        return
    _call("Page.navigateToHistoryEntry", {"entryId": entry_id})
    _wait_load()
    print(f"chrome: back to entry {cur - 1} of {len(entries)} — "
          f"{_page_url()}")
    print(f"  title: {_page_title()}")


def _chrome_forward(rest):
    """Forward via the same navigation history (entry cur+1), JS
    fallback."""
    _require_conn()
    try:
        hist = _call("Page.getNavigationHistory", {}) or {}
    except ChromeError:
        _js("window.history.forward(); return true;")
        _wait_load()
        print(f"chrome: forward — {_page_url()}")
        print(f"  title: {_page_title()}")
        return
    entries = hist.get("entries") or []
    cur = hist.get("currentIndex", 0)
    if not (isinstance(cur, int) and 0 <= cur < len(entries) - 1):
        print("chrome: no forward history — this is the newest page in "
              "this tab")
        return
    nxt = entries[cur + 1] or {}
    entry_id = nxt.get("entryId")
    if entry_id is None:
        print("chrome: no forward entry available")
        return
    _call("Page.navigateToHistoryEntry", {"entryId": entry_id})
    _wait_load()
    print(f"chrome: forward to entry {cur + 1} of {len(entries)} — "
          f"{_page_url()}")
    print(f"  title: {_page_title()}")


def _chrome_reload(rest):
    _require_conn()
    _call("Page.reload", {})
    _wait_load()
    print(f"chrome: reloaded — {_page_url()}")
    print(f"  title: {_page_title()}")


def _chrome_stopload(rest):
    _require_conn()
    try:
        _call("Page.stopLoading", {})
    except ChromeError:
        _js("window.stop(); return true;")
    print("chrome: stop requested")


def _chrome_title(rest):
    _require_conn()
    print(_page_title())


def _chrome_url(rest):
    _require_conn()
    print(_page_url())


def _chrome_text(rest):
    _require_conn()
    sel = rest.strip()
    if sel:
        body = _js(
            "var el = document.querySelector(" + json.dumps(sel) + "); "
            "return el ? el.innerText : null;")
        if body is None:
            print(f"chrome: no element matches '{sel}'")
            return
    else:
        body = _js("return (document.body && document.body.innerText) || "
                   "(document.documentElement && "
                   "document.documentElement.innerText) || '';")
    body = body or ""
    if len(body) > TEXT_CAP:
        print(body[:TEXT_CAP])
        print(f"[... {len(body)} chars total — call with a narrower "
              f"selector for more, e.g. /chrome text main, or /chrome "
              f"read N]")
    else:
        print(body if body.strip() else "(no visible text)")


def _chrome_read(rest):
    _require_conn()
    cap = TEXT_CAP
    if rest.strip():
        try:
            cap = max(200, min(60000, int(rest.strip())))
        except ValueError:
            print("chrome: max_chars must be a number — usage: "
                  "/chrome read [max_chars]")
            return
    body = _js("return (document.body && document.body.innerText) || "
               "(document.documentElement && "
               "document.documentElement.innerText) || '';") or ""
    if not body.strip():
        print("(no visible text on this page)")
        return
    if len(body) <= cap:
        print(body)
        return
    head = body[:int(cap * 0.7)]
    tail = body[-int(cap * 0.3):]
    skipped = len(body) - len(head) - len(tail)
    print(head)
    print(f"\n[... {skipped} middle chars skipped — /chrome read "
          f"{min(60000, len(body))} for the whole page, or /chrome find "
          f"<css> to narrow ...]\n")
    print(tail)
    print(f"\n[page text: {len(body)} chars total, showing ~{cap}]")


_FIND_MODES = ("text", "count", "href", "value", "html")


def _chrome_find(rest):
    _require_conn()
    quoted, tail = _split_quoted(rest)
    if quoted is not None:
        sel = quoted
        words = tail.split()
        mode = words[0].lower() if words else "text"
    else:
        words = tail.split()
        if not words:
            print("chrome: usage: /chrome find <css> "
                  "[text|count|href|value|html]")
            return
        if len(words) >= 2 and words[-1].lower() in _FIND_MODES:
            mode = words[-1].lower()
            sel = tail.rsplit(None, 1)[0]
        else:
            sel = tail
            mode = "text"
    if not sel:
        print("chrome: usage: /chrome find <css> "
              "[text|count|href|value|html]")
        return
    if mode not in _FIND_MODES:
        print(f"chrome: unknown mode '{mode}' (use text|count|href|value|html)")
        return
    result = _js(
        "var els = document.querySelectorAll(" + json.dumps(sel) + ");"
        "var mode = " + json.dumps(mode) + ";"
        "var out = [];"
        "for (var i = 0; i < els.length && i < 5; i++) {"
        "  var e = els[i];"
        "  if (mode == 'href') out.push(e.href || '');"
        "  else if (mode == 'value') out.push(e.value || '');"
        "  else if (mode == 'html') out.push(e.outerHTML || '');"
        "  else out.push(e.textContent || '');"
        "}"
        "return [els.length, out];")
    count, sample = (result if isinstance(result, (list, tuple))
                     and len(result) == 2 else (0, []))
    print(f"chrome: {count} match{'es' if count != 1 else ''} for '{sel}'")
    for idx, item in enumerate(sample, 1):
        print(f"  {idx}. {_trim(str(item))}")
    if count > len(sample):
        print(f"  [... {count - len(sample)} more — /chrome find with a "
              f"narrower selector]")


# ── Indexed-element commands (/chrome elements → click/type N) ──────

def _chrome_elements(rest):
    _require_conn()
    filt = (rest or "").strip().lower()
    try:
        items = _elements_refresh()
    except ChromeError as exc:
        print(f"chrome: {exc}")
        return
    if not items:
        print("chrome: no interactive elements on this page")
        return
    shown = items
    if filt:
        shown = [it for it in items
                 if filt in " ".join([
                     str(it.get("text") or ""), str(it.get("tag") or ""),
                     str(it.get("role") or ""), str(it.get("id") or ""),
                     str(it.get("value") or ""), str(it.get("name") or ""),
                 ]).lower()]
    label = f" matching '{filt}'" if filt else ""
    print(f"chrome: {len(items)} interactive element(s){label} — "
          "click/type/describe/options/select take the index")
    if filt and len(shown) < len(items):
        print(f"  ({len(shown)} of {len(items)} match the filter)")
    for it in shown[:200]:
        tag = str(it.get("tag") or "?")
        typ = str(it.get("type") or "")
        tagdisp = tag + (f"[{typ}]" if typ and tag in ("input", "button")
                         else "")
        role = str(it.get("role") or "")
        extra = f" role={role}" if role else ""
        print(f"  {it.get('idx', '?'):>4}. <{tagdisp}>{extra} "
              f"{_trim(str(it.get('text') or ''), 60)}")
    if len(shown) > 200:
        print(f"  [... {len(shown) - 200} more — /chrome elements <filter> "
              "to narrow]")


def _chrome_click_index(n):
    """Click indexed element N: resolve coords via getBoundingClientRect
    (after scrollIntoView) and dispatch REAL Input.dispatchMouseEvent
    mousePressed/mouseReleased — same trust level as /chrome click."""
    items = _ELEMENT_INDEX["items"]
    if not items:
        print("chrome: no element index yet — run /chrome elements first")
        return
    if not (1 <= n <= len(items)):
        print(f"chrome: index {n} out of range — /chrome elements lists "
              f"1..{len(items)}")
        return
    coords = _element_index_coords(n)
    if coords is None:
        print(f"chrome: element {n} is gone from the page — run /chrome "
              "elements again (a navigation cleared the index)")
        return
    x, y = coords
    _call("Input.dispatchMouseEvent",
          {"type": "mouseMoved", "x": x, "y": y, "button": "none"})
    _call("Input.dispatchMouseEvent",
          {"type": "mousePressed", "x": x, "y": y, "button": "left",
           "clickCount": 1})
    _call("Input.dispatchMouseEvent",
          {"type": "mouseReleased", "x": x, "y": y, "button": "left",
           "clickCount": 1})
    time.sleep(0.4)
    it = items[n - 1]
    print(f"chrome: clicked element {n} (<{it.get('tag')}>) — "
          f"{_trim(str(it.get('text') or it.get('role') or ''), 60)}")
    try:
        print(f"  now at: {_page_title()}")
        print(f"  url:    {_page_url()}")
    except ChromeError:
        pass          # the click may have torn the page down (nav)


def _unquote_text(text):
    """Strip ONE matched surrounding quote pair from text to type.
    Models habitually quote the payload: '/chrome type input#ans "YBV3"'
    has NO shell between the execute block and this handler, so the
    quotes used to be TYPED INTO THE FIELD literally (live captcha
    session 2026-12-21 — same fix as /fox type)."""
    text = text or ""
    if (len(text) >= 2 and text[0] == text[-1]
            and text[0] in ("'", '"')):
        inner = text[1:-1]
        if inner:
            return inner
    return text


def _chrome_type_index(n, text):
    """Type into indexed element N: focus + clear, then real
    Input.insertText (into the focused element), with the JS value-set
    fallback for odd widgets."""
    text = _unquote_text(text)
    items = _ELEMENT_INDEX["items"]
    if not items:
        print("chrome: no element index yet — run /chrome elements first")
        return
    if not (1 <= n <= len(items)):
        print(f"chrome: index {n} out of range — /chrome elements lists "
              f"1..{len(items)}")
        return
    ok = _js(
        "var el = document.querySelector(" + json.dumps(_idx_selector(n))
        + ");"
        "if (!el) return false;"
        "el.focus();"
        "if ('value' in el) {"
        "  el.value = '';"
        "  el.dispatchEvent(new Event('input', {bubbles: true}));"
        "}"
        "if (el.select) el.select();"
        "return true;")
    if not ok:
        print(f"chrome: element {n} is gone from the page — run /chrome "
              "elements again (a navigation cleared the index)")
        return
    try:
        _call("Input.insertText", {"text": text})
    except ChromeError:
        _js(
            "var el = document.querySelector("
            + json.dumps(_idx_selector(n)) + ");"
            "if (!el) return false;"
            "var proto = el instanceof HTMLTextAreaElement"
            "  ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;"
            "var d = Object.getOwnPropertyDescriptor(proto, 'value');"
            "if (d && d.set) d.set.call(el, " + json.dumps(text) + ");"
            "else el.value = " + json.dumps(text) + ";"
            "el.dispatchEvent(new Event('input', {bubbles: true}));"
            "el.dispatchEvent(new Event('change', {bubbles: true}));"
            "return true;")
    value = _js(
        "var el = document.querySelector(" + json.dumps(_idx_selector(n))
        + "); "
        "return el ? (el.value !== undefined ? el.value : "
        "el.textContent) : null;")
    print(f"chrome: typed into element {n} — value now: "
          f"{_trim(str(value), 300)}")


def _chrome_describe(rest):
    _require_conn()
    arg = (rest or "").strip()
    if not arg.isdigit():
        print("chrome: usage: /chrome describe <n>  (1-based; see "
              "/chrome elements)")
        return
    info = _js(_describe_index_js(int(arg)))
    if info is None:
        print(f"chrome: element {arg} is gone from the page — run /chrome "
              "elements again (a navigation clears the index)")
        return
    print(f"chrome: element {arg} — <{info.get('tag')}>")
    print(f"  text:  {_trim(str(info.get('text') or ''), 200)}")
    if info.get("value") is not None:
        print(f"  value: {_trim(str(info.get('value')), 200)}")
    rect = info.get("rect") or []
    if len(rect) == 4:
        print(f"  box:   x={rect[0]} y={rect[1]} "
              f"w={rect[2]} h={rect[3]} (viewport px)")
    attrs = info.get("attrs") or {}
    if attrs:
        keys = sorted(attrs)
        shown = ", ".join(f"{k}={_trim(str(attrs[k]), 40)}"
                          for k in keys[:12])
        print(f"  attrs: {shown}")
        if len(keys) > 12:
            print(f"         [... {len(keys) - 12} more]")
    html = (info.get("html") or "").strip()
    if html:
        print(f"  html:  {_trim(html, 240)}")


def _chrome_options(rest):
    """List the <option>s of indexed element N (text/value/selected)."""
    _require_conn()
    arg = (rest or "").strip()
    if not arg.isdigit():
        print("chrome: usage: /chrome options <n>  (1-based; see "
              "/chrome elements)")
        return
    res = _js(_options_index_js(int(arg)))
    if res is None:
        print(f"chrome: element {arg} is gone from the page — run /chrome "
              "elements again (a navigation clears the index)")
        return
    if isinstance(res, dict) and res.get("error") == "not-select":
        print(f"chrome: element {arg} is a <{res.get('tag', '?')}> — "
              "/chrome options needs a <select> dropdown "
              "(/chrome elements shows one)")
        return
    if not isinstance(res, list):
        print("chrome: could not read the dropdown's options")
        return
    print(f"chrome: {len(res)} option(s) for element {arg} "
          "(* = selected):")
    for i, opt in enumerate(res, 1):
        mark = "*" if opt.get("selected") else " "
        print(f" {mark} {i}. {_trim(str(opt.get('text') or ''), 60)}"
              f"   [value: {_trim(str(opt.get('value') or ''), 40)}]")
    print("  set one with: /chrome select "
          f"{arg} <value-or-text-or-number>")


def _chrome_select(rest):
    """Set indexed <select> N to a value (matched by value, then text,
    then 1-based option number) with real input+change events."""
    _require_conn()
    words = (rest or "").split(None, 1)
    if len(words) < 2 or not words[0].isdigit():
        print("chrome: usage: /chrome select <n> <value>  "
              "(value = option value, text, or 1-based number)")
        return
    n = int(words[0])
    value = words[1].strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1]
    res = _js(_select_index_js(n, value))
    if res is None:
        print(f"chrome: element {n} is gone from the page — run /chrome "
              "elements again (a navigation clears the index)")
        return
    if isinstance(res, dict) and res.get("error") == "not-select":
        print(f"chrome: element {n} is a <{res.get('tag', '?')}> — "
              "/chrome select needs a <select> dropdown")
        return
    if isinstance(res, dict) and res.get("error") == "no-match":
        print(f"chrome: no option of element {n} matches "
              f"{value!r} — /chrome options {n} lists them")
        return
    print(f"chrome: selected element {n} -> {_trim(str(res), 120)}")


def _chrome_findtext(rest):
    """Find visible text on the page: scroll the best (tightest) match
    into view and report it with the match count."""
    _require_conn()
    text = (rest or "").strip()
    if not text:
        print("chrome: usage: /chrome findtext <text>")
        return
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1]
    res = _js(
        "var needle = " + json.dumps(text) + ";"
        "var els = document.querySelectorAll("
        "'a, p, h1, h2, h3, h4, h5, h6, li, td, th, span, div, button, "
        "label, dt, dd, pre, code');"
        "var matches = [];"
        "for (var i = 0; i < els.length; i++) {"
        "  var el = els[i];"
        "  var t = el.textContent || '';"
        "  if (t.indexOf(needle) === -1) continue;"
        "  var r = el.getBoundingClientRect();"
        "  var st = window.getComputedStyle(el);"
        "  if ((r.width <= 0 && r.height <= 0) || st.display === 'none'"
        "      || st.visibility === 'hidden') continue;"
        "  matches.push(el);"
        "}"
        "if (!matches.length) return null;"
        "matches.sort(function (a, b) {"
        "  return (a.textContent || '').length"
        "         - (b.textContent || '').length; });"
        "var el = matches[0];"
        "el.scrollIntoView({block: 'center', inline: 'center'});"
        "return {count: matches.length,"
        "        text: (el.textContent || '').replace(/\\s+/g, ' ')"
        "          .trim().slice(0, 300)};")
    if not res:
        print(f"chrome: {text!r} not found on this page")
        return
    print(f"chrome: {res.get('count', 1)} match(es) for {text!r} — "
          "scrolled to the first (tightest) one")
    print(f"  text: {_trim(str(res.get('text') or ''), 200)}")


# ── Downloads / clipboard ────────────────────────────────────────────

def _chrome_downloads(rest):
    """List tracked downloads (Browser.downloadWillBegin/Progress events
    collected by the CDP reader thread)."""
    _require_conn()
    try:
        os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    except OSError:
        pass
    entries = list(_DOWNLOADS.values())
    if not entries:
        print(f"chrome: no downloads tracked yet — they land in "
              f"{DOWNLOAD_DIR}")
        print("  (events arrive while a page session is live; start a "
              "download and re-run)")
        return
    print(f"chrome: {len(entries)} download(s) — dir: {DOWNLOAD_DIR}")
    for d in entries[-20:]:
        total = d.get("total") or 0
        recv = d.get("received") or 0
        prog = (f"{recv}/{total} bytes" if total
                else f"{recv} bytes")
        print(f"  {str(d.get('id', '?'))[:8]}  "
              f"{str(d.get('state', '?')):<10} {prog:>16}  "
              f"{_trim(str(d.get('filename') or '?'), 56)}")
        if d.get("url"):
            print(f"          {d.get('url')}")


_CLIP_PERMS = ["clipboardReadWrite", "clipboardSanitizedWrite"]


def _grant_clipboard_permissions():
    """Browser.grantPermissions for the clipboard (origin-scoped when the
    page has a real origin, context-wide otherwise). Best-effort: a
    refusal degrades to the honest error from the clipboard call."""
    origin = None
    try:
        origin = _js("return location.origin || '';")
    except ChromeError:
        origin = None
    attempts = []
    if isinstance(origin, str) and origin not in ("", "null"):
        attempts.append({"permissions": list(_CLIP_PERMS),
                         "origin": origin})
    attempts.append({"permissions": list(_CLIP_PERMS)})
    for params in attempts:
        try:
            _call("Browser.grantPermissions", params)
            return True
        except ChromeError:
            continue
    return False


def _chrome_clip(rest):
    """Clipboard get/set via navigator.clipboard (Runtime.evaluate with
    awaitPromise) after Browser.grantPermissions."""
    _require_conn()
    words = (rest or "").split(None, 1)
    mode = words[0].lower() if words else ""
    if mode == "get":
        _grant_clipboard_permissions()
        try:
            text = _js("return navigator.clipboard.readText();", True)
        except ChromeError as exc:
            print(f"chrome: clipboard read failed: {exc}")
            print("  (locked-down profiles refuse this even with the "
                  "permission granted — that is Chrome's security model)")
            return
        print(text if text else "(clipboard is empty)")
    elif mode == "set":
        text = words[1] if len(words) > 1 else ""
        _grant_clipboard_permissions()
        try:
            _js("return navigator.clipboard.writeText("
                + json.dumps(text) + ");", True)
        except ChromeError as exc:
            print(f"chrome: clipboard write failed: {exc}")
            return
        print(f"chrome: clipboard set ({len(text)} chars)")
    else:
        print("chrome: usage: /chrome clip get | /chrome clip set <text>")


def _chrome_click(rest):
    _require_conn()
    if (rest or "").strip().isdigit():
        _chrome_click_index(int(rest.strip()))
        return
    quoted, tail = _split_quoted(rest)
    n = 1
    words = tail.split()
    if quoted is not None:
        sel = quoted
        if len(words) > 1:
            print("chrome: usage: /chrome click <css> [n]  (n is 1-based)")
            return
        if words:
            try:
                n = int(words[0])
            except ValueError:
                print(f"chrome: n must be a number, got '{words[0]}'")
                return
    else:
        if not words:
            print("chrome: usage: /chrome click <css> [n]  (n is 1-based)")
            return
        try:
            n = int(words[-1])
            sel = tail.rsplit(None, 1)[0]
        except ValueError:
            sel = tail
            n = 1
    if not sel:
        print("chrome: usage: /chrome click <css> [n]  (n is 1-based)")
        return
    if not _wait_exists(sel, wait_sec=10.0):
        print(f"chrome: no element matches '{sel}' after 10s")
        return
    count = _js("return document.querySelectorAll("
                + json.dumps(sel) + ").length;") or 0
    if count < n or n < 1:
        print(f"chrome: only {count} element(s) match '{sel}' — cannot "
              f"click match {n}")
        return
    center = _element_center(sel, n)
    if center is not None:
        x, y = center
        _call("Input.dispatchMouseEvent",
              {"type": "mouseMoved", "x": x, "y": y, "button": "none"})
        _call("Input.dispatchMouseEvent",
              {"type": "mousePressed", "x": x, "y": y, "button": "left",
               "clickCount": 1})
        _call("Input.dispatchMouseEvent",
              {"type": "mouseReleased", "x": x, "y": y, "button": "left",
               "clickCount": 1})
    else:
        # off-screen/zero-size element: honest JS click fallback
        _js("var els = document.querySelectorAll(" + json.dumps(sel) + ");"
            f"els[{n - 1}].click(); return true;")
    time.sleep(0.4)
    print(f"chrome: clicked '{sel}' (match {n} of {count})")
    print(f"  now at: {_page_title()}")
    print(f"  url:    {_page_url()}")


def _chrome_hover(rest):
    """hover <css> [n] — move the mouse over the nth match (1-based).
    Fires real CDP mouseMoved events at the element's box-model center
    (hover menus/tooltips react to these)."""
    _require_conn()
    quoted, tail = _split_quoted(rest)
    n = 1
    words = tail.split()
    if quoted is not None:
        sel = quoted
        if len(words) > 1:
            print("chrome: usage: /chrome hover <css> [n]  (n is 1-based)")
            return
        if words:
            try:
                n = int(words[0])
            except ValueError:
                print(f"chrome: n must be a number, got '{words[0]}'")
                return
    else:
        if not words:
            print("chrome: usage: /chrome hover <css> [n]  (n is 1-based)")
            return
        try:
            n = int(words[-1])
            sel = tail.rsplit(None, 1)[0]
        except ValueError:
            sel = tail
            n = 1
    if not sel:
        print("chrome: usage: /chrome hover <css> [n]  (n is 1-based)")
        return
    if not _wait_exists(sel, wait_sec=10.0):
        print(f"chrome: no element matches '{sel}' after 10s")
        return
    count = _js("return document.querySelectorAll("
                + json.dumps(sel) + ").length;") or 0
    if count < n or n < 1:
        print(f"chrome: only {count} element(s) match '{sel}' — cannot "
              f"hover match {n}")
        return
    center = _element_center(sel, n)
    if center is None:
        print(f"chrome: cannot locate match {n} of '{sel}' for hover")
        return
    x, y = center
    _call("Input.dispatchMouseEvent",
          {"type": "mouseMoved", "x": x, "y": y, "button": "none",
           "buttons": 0})
    print(f"chrome: hovered '{sel}' (match {n} of {count})")


def _chrome_type(rest):
    _require_conn()
    rest = rest or ""
    words = rest.split(None, 1)
    if words and words[0].isdigit():
        # '/chrome type <N> <text...>' — indexed element from /chrome
        # elements. Without text it is still an (invalid) indexed form.
        if len(words) < 2:
            print("chrome: usage: /chrome type <n> <text...>  (n from "
                  "/chrome elements)")
            return
        _chrome_type_index(int(words[0]), words[1])
        return
    sel = text = None
    quoted, tail = _split_quoted(rest)
    if quoted is not None:
        sel = quoted
        _before, after = _split_on_dashdash(tail)
        text = after.lstrip() if after is not None else tail
    else:
        before, after = _split_on_dashdash(rest)
        if after is not None:
            sel = before.strip()
            text = after.lstrip()
        else:
            words = rest.split(None, 1)
            if words:
                sel = words[0]
                text = words[1] if len(words) > 1 else ""
    if not sel:
        print("chrome: usage: /chrome type <css> [--] <text...>  ('--' "
              "separates a multi-token selector from the text)")
        return
    text = _unquote_text(text or "")
    if not _wait_exists(sel, wait_sec=8.0):
        print(f"chrome: no element matches '{sel}'")
        return
    # File inputs: native upload via DOM.setFileInputFiles (parity with
    # /fox type, where ElementSendKeys carries the real filesystem path).
    if _is_file_input(sel):
        paths = _upload_paths(text)
        if not paths:
            print(f"chrome: '{sel}' is a file input — give an existing "
                  f"file path: /chrome type {sel} -- /path/to/file")
            return
        node = _dom_node_id(sel)
        if not node:
            print(f"chrome: no element matches '{sel}'")
            return
        _call("DOM.setFileInputFiles", {"files": paths, "nodeId": node})
        value = _js("var el = document.querySelector(" + json.dumps(sel) + "); "
                    "return el ? el.value : null;")
        print(f"chrome: uploaded {len(paths)} file(s) into '{sel}' — "
              f"value now: {_trim(str(value), 300)}")
        return
    # Focus + clear (Input.insertText types into the FOCUSED element).
    ok = _js(
        "var el = document.querySelector(" + json.dumps(sel) + ");"
        "if (!el) return false;"
        "el.focus();"
        "if ('value' in el) {"
        "  el.value = '';"
        "  el.dispatchEvent(new Event('input', {bubbles: true}));"
        "}"
        "if (el.select) el.select();"
        "return true;")
    if not ok:
        print(f"chrome: no element matches '{sel}'")
        return
    try:
        _call("Input.insertText", {"text": text})
    except ChromeError:
        # native typing refused on odd widgets: JS fallback (honest)
        _js(
            "var el = document.querySelector(" + json.dumps(sel) + ");"
            "var proto = el instanceof HTMLTextAreaElement"
            "  ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;"
            "var d = Object.getOwnPropertyDescriptor(proto, 'value');"
            "if (d && d.set) d.set.call(el, " + json.dumps(text) + ");"
            "else el.value = " + json.dumps(text) + ";"
            "el.dispatchEvent(new Event('input', {bubbles: true}));"
            "el.dispatchEvent(new Event('change', {bubbles: true}));"
            "return true;")
    value = _js("var el = document.querySelector(" + json.dumps(sel) + "); "
                "return el ? (el.value !== undefined ? el.value : "
                "el.textContent) : null;")
    print(f"chrome: typed into '{sel}' — value now: "
          f"{_trim(str(value), 300)}")


def _chrome_key(rest):
    _require_conn()
    name = rest.strip()
    if not name:
        print("chrome: usage: /chrome key <Enter|Tab|Esc|Backspace|Space|"
              "ArrowDown|...|single char>")
        return
    ev = KEY_EVENTS.get(name.lower())
    if ev is not None:
        key, code, vk, text = ev
    elif len(name) == 1:
        key, code, vk, text = name, "", 0, name
    else:
        print(f"chrome: unknown key '{name}' — known: "
              f"{', '.join(sorted(KEY_EVENTS))}")
        return
    for typ in ("rawKeyDown", "keyUp"):
        params = {"type": typ, "key": key, "code": code,
                  "windowsVirtualKeyCode": vk}
        if text and typ == "rawKeyDown":
            params["text"] = text
        _call("Input.dispatchKeyEvent", params)
    print(f"chrome: sent key {name!r} to the page")


def _chrome_scroll(rest):
    _require_conn()
    tokens = rest.split()
    where = tokens[0].lower() if tokens else "down"
    amount = 600
    if len(tokens) > 1:
        try:
            amount = int(tokens[1])
        except ValueError:
            print(f"chrome: bad amount '{tokens[1]}'")
            return
    if where not in ("down", "up", "top", "bottom", "px"):
        print("chrome: usage: /chrome scroll <down|up|top|bottom|px> [n]")
        return
    result = _js(
        "var dir = " + json.dumps(where) + ", amt = " + str(amount) + ";"
        "var h = Math.max(document.body ? document.body.scrollHeight : 0,"
        "                document.documentElement.scrollHeight);"
        "var y;"
        "if (dir == 'top') y = 0;"
        "else if (dir == 'bottom') y = h;"
        "else if (dir == 'down') y = window.scrollY + amt;"
        "else if (dir == 'up') y = window.scrollY - amt;"
        "else y = amt;"
        "window.scrollTo(0, Math.max(0, Math.min(y, h)));"
        "return [window.scrollY, h];")
    y, h = result if isinstance(result, list) else (None, None)
    print(f"chrome: scrolled to y={y} (page height {h})")


def _chrome_unquote_js(script):
    """Strip ONE matched surrounding quote pair from a /chrome js
    script. There is NO shell between the execute block and this
    handler, so '/chrome js "return document.title"' kept its quotes
    and the whole thing became a JS string-literal expression —
    evaluated, discarded, printed null (same live incident as /fox js,
    2026-12-21). _js_wrap below then IIFE-wraps the unquoted body."""
    script = (script or "").strip()
    if (len(script) >= 2 and script[0] == script[-1]
            and script[0] in ("'", '"')):
        inner = script[1:-1].strip()
        if inner:
            script = inner
    return script


def _chrome_js(rest):
    _require_conn()
    script = _chrome_unquote_js(rest)
    if not script:
        print("chrome: usage: /chrome js <script>")
        return
    value = _js(script)
    try:
        printed = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        printed = str(value)
    print(printed if printed.strip() else "(no result)")


def _chrome_shot(rest):
    _require_conn()
    tokens = rest.split()
    name = None
    view = False
    for tok in tokens:
        if tok.lower() in ("view", "viewport"):
            view = True
        elif name is None and re.fullmatch(r"[A-Za-z0-9_\-]+", tok):
            name = tok
    if name is None:
        name = "shot_" + time.strftime("%Y%m%d_%H%M%S")
    if view:
        # viewport-only capture
        res = _call("Page.captureScreenshot", {"format": "png"})
    else:
        # full page by default (parity: /fox shot takes `full: not view`)
        params = {"format": "png", "captureBeyondViewport": True}
        try:
            metrics = _call("Page.getLayoutMetrics", {}) or {}
            size = (metrics.get("cssContentSize")
                    or metrics.get("contentSize") or {})
            if size.get("width") and size.get("height"):
                params["clip"] = {"x": 0, "y": 0,
                                  "width": float(size["width"]),
                                  "height": float(size["height"]),
                                  "scale": 1}
        except (ChromeError, TypeError, ValueError):
            pass
        res = _call("Page.captureScreenshot", params)
    b64 = (res or {}).get("data", "")
    try:
        raw = base64.b64decode(b64)
        if not raw.startswith(b"\x89PNG"):
            raise ValueError("not a PNG payload")
        os.makedirs(CHROME_DIR, exist_ok=True)
        path = os.path.join(CHROME_DIR, f"{name}.png")
        with open(path, "wb") as fh:
            fh.write(raw)
        print(f"chrome: screenshot saved: {path} ({len(raw)} bytes)")
    except (OSError, ValueError, TypeError) as exc:
        print(f"chrome: screenshot failed: {exc}")


def _chrome_tabs(rest):
    _require_conn()
    targets = _list_page_targets()
    current = _TARGET_ID
    print(f"chrome: {len(targets)} tab(s)")
    for idx, t in enumerate(targets, 1):
        mark = "*" if t.get("id") == current else " "
        ours = "+" if (t.get("id") in _OUR_TARGETS
                       or _AUTOMATION_OWNED) else " "
        print(f" {mark}{ours}{idx}. {_trim(t.get('title', ''), 80)}")
        print(f"      {t.get('url', '')}")
    print("  (* = current, + = automation-created/safe to close; "
          "'/chrome tab new <url>', '/chrome tab <n>', "
          "'/chrome tab close <n> [--force]')")


def _chrome_tab_new(url_text):
    """Open a new tab via Target.createTarget — always OURS (tracked in
    _OUR_TARGETS, so tab close may close it without --force)."""
    url = _norm_url(url_text) if url_text.strip() else "about:blank"
    res = _call("Target.createTarget", {"url": url})
    tid = (res or {}).get("targetId") or ""
    if not tid:
        print("chrome: tab was created but Chrome returned no targetId")
        return
    _OUR_TARGETS.add(tid)
    with _LOCK:
        _close_conn()
        try:
            _connect(tid)
        except ChromeError as exc:
            print(f"chrome: opened tab {tid} but could not attach: {exc}")
            return
    _wait_load(8.0)
    print(f"chrome: new tab {tid}")
    print(f"  url:   {_page_url()}")
    print(f"  title: {_page_title()}")


def _chrome_tab_close(rest):
    """Close tab N. SAFETY: only automation-created tabs (or any tab in
    OUR automation window) close without confirmation — a tab that may
    be YOURS needs the explicit --force opt-in. Never closes the whole
    browser."""
    tokens = (rest or "").split()
    force = any(t.lower() in ("--force", "force") for t in tokens)
    nums = [t for t in tokens if t.isdigit()]
    if len(nums) != 1:
        print("chrome: usage: /chrome tab close <n> [--force]  (1-based; "
              "see /chrome tabs)")
        return
    n = int(nums[0])
    targets = _list_page_targets()
    if not (1 <= n <= len(targets)):
        print(f"chrome: there are {len(targets)} tab(s) — no tab {n}")
        return
    target = targets[n - 1]
    tid = target.get("id")
    if not force and tid not in _OUR_TARGETS and not _AUTOMATION_OWNED:
        print(f"chrome: refusing to close tab {n} "
              f"({_trim(target.get('title', ''), 60)}) — it was not "
              "created by /chrome")
        print("  and may be one of YOUR tabs. To close it anyway, "
              "re-run with the explicit opt-in:")
        print(f"    /chrome tab close {n} --force")
        return
    _call("Target.closeTarget", {"targetId": tid})
    _OUR_TARGETS.discard(tid)
    remaining = [t for t in _list_page_targets() if t.get("id") != tid]
    print(f"chrome: closed tab {n} — {len(remaining)} tab(s) left")
    with _LOCK:
        _close_conn()
        if remaining:
            try:
                _connect(remaining[0].get("id"))
            except ChromeError:
                pass
    if remaining:
        print(f"  now on: {_page_title()}")
        print(f"  url:    {_page_url()}")
    else:
        print("  (that was the last tab — commands will say if Chrome "
              "is gone)")


def _chrome_tab(rest):
    """'new <url>' opens (ours); 'close <n> [--force]' closes (guarded);
    '<n>' re-attaches the connection to that tab — the CDP sense of
    activate: subsequent commands act on it. It does NOT raise the OS
    window (that would steal the operator's focus)."""
    _require_conn()
    tokens = (rest or "").split()
    if not tokens:
        print("chrome: usage: /chrome tab <n> | /chrome tab new <url> | "
              "/chrome tab close <n> [--force]")
        return
    if tokens[0].lower() in ("new", "open"):
        _chrome_tab_new(" ".join(tokens[1:]))
        return
    if tokens[0].lower() in ("close", "kill"):
        _chrome_tab_close(" ".join(tokens[1:]))
        return
    arg = tokens[0]
    if not arg.isdigit():
        print("chrome: usage: /chrome tab <n>  (1-based; see /chrome "
              "tabs)")
        return
    n = int(arg)
    targets = _list_page_targets()
    if not (1 <= n <= len(targets)):
        print(f"chrome: there are {len(targets)} tab(s) — no tab {n}")
        return
    target = targets[n - 1]
    with _LOCK:
        _close_conn()
        # NO window activation: re-attaching the connection must never
        # raise/focus the OS window (the operator's video playback
        # suffered for it). 'activate' = this tab now receives every
        # following /chrome command.
        _connect(target.get("id"))
    print(f"chrome: switched to tab {n}: {_page_title()}")
    print(f"  url: {_page_url()}")


def _chrome_closetab(rest):
    """Legacy alias — routed through the GUARDED close (safety: never
    close a tab that may be YOURS without --force)."""
    _require_conn()
    _chrome_tab_close(rest)


def _chrome_wait(rest):
    _require_conn()
    quoted, tail = _split_quoted(rest)
    timeout = 10.0
    words = tail.split()
    if quoted is not None:
        sel = quoted
        if words:
            try:
                timeout = max(0.0, float(words[-1]))
            except ValueError:
                print(f"chrome: bad timeout '{words[-1]}'")
                return
    else:
        if not words:
            print("chrome: usage: /chrome wait <css> [timeout_sec]")
            return
        try:
            timeout = max(0.0, float(words[-1]))
            sel = tail.rsplit(None, 1)[0]
        except ValueError:
            sel = tail
    if not sel:
        print("chrome: usage: /chrome wait <css> [timeout_sec]")
        return
    start = time.time()
    while True:
        found = _js("return document.querySelector("
                    + json.dumps(sel) + ") !== null;")
        if found:
            print(f"chrome: '{sel}' appeared after "
                  f"{time.time() - start:.1f}s")
            return
        if time.time() - start >= timeout:
            print(f"chrome: '{sel}' NOT found within {timeout:.0f}s")
            return
        time.sleep(0.3)


def _chrome_search(rest):
    _require_conn()
    tokens = rest.split(None, 1)
    if len(tokens) < 2:
        print("chrome: usage: /chrome search <engine> <query> — engines: "
              + ", ".join(sorted(SEARCH_ENGINES)))
        return
    engine = tokens[0].lower()
    query = tokens[1].strip()
    if engine not in SEARCH_ENGINES:
        print(f"chrome: unknown engine '{engine}' — use one of: "
              + ", ".join(sorted(SEARCH_ENGINES)))
        return
    url = SEARCH_ENGINES[engine].replace("{q}", quote_plus(query))
    _call("Page.navigate", {"url": url})
    _wait_load()
    print(f"chrome: searched {engine} for '{query}'")
    print(f"  title: {_page_title()}")
    snippet = (_js("return (document.body && document.body.innerText) "
                   "|| '';") or "").strip()
    if snippet:
        print(f"  first text: {_trim(snippet, 400)}")


def _chrome_disconnect(rest):
    """Bare '/chrome stop' closes the connection (browser keeps
    running); '/chrome stop load' stops the page load."""
    global _LAUNCH_PID
    if rest.strip().lower() in ("load", "loading"):
        _chrome_stopload("")
        return
    with _LOCK:
        port = _default_port() if _connected() else None
        _close_conn()
    print("chrome: connection closed"
          + (f" (Chrome still running on port {port})" if port else "")
          + " — /chrome start reattaches anytime")


def _chrome_help(rest):
    print(_USAGE)


_USAGE = """chrome browser commands (/chrome or /chromium):
  enable [now] [port=N] [user-data-dir=<path>]
         [window=separate|current]
                              asks 'Use separate automation window
                              (recommended) or current browser?' —
                              separate (the recommended default) runs
                              the ISOLATED automation window (chrome
                              --user-data-dir=/tmp/prism32_chrome
                              --new-window) and never closes or
                              modifies your everyday browser. 'current'
                              is the ONE-TIME permanent enable of your
                              real browser: if it is already
                              controllable: 'already enabled' + attach;
                              if Chrome is running without the
                              debugging port: asks (Enter) for ONE
                              graceful restart — session restore brings
                              your tabs back — then relaunches it with
                              --remote-debugging-port and patches your
                              launcher so every future start has
                              control. 'now' skips the Enter wait.
                              No other /chrome command ever closes
                              Chrome. NOTE: Chrome >= 136 blocks the
                              debugging port on the DEFAULT profile —
                              the separate window sidesteps this.
  start [port=N] [user-data-dir=<path>]
         [window=separate|current] [gui|headless]
                              attach to a running CDP port, else
                              launch Chrome. NO user-data-dir = the
                              SEPARATE automation window on its own
                              throwaway profile (chrome
                              --user-data-dir=/tmp/prism32_chrome
                              --new-window) — your everyday window is
                              never disturbed. window=current / an
                              explicit user-data-dir= opts into another
                              profile.
  status                      honest connection report (url/title/pid
                               + Browser.getVersion)
  open <url>                  navigate; waits for load; prints url+title
  back | forward | reload | stop load
                               back/forward walk Page.getNavigationHistory
                               (navigateToHistoryEntry); reload = Page.reload
  url | title                 current page URL / title
  text [css]                  page (or element) innerText, ~3000 char cap
  read [max_chars]            page text with a smart head+tail cap
  find <css> [text|count|href|value|html]
                               count + first matches
  findtext <text>             find visible text; scrolls to the match
  elements [filter]           number the page's interactive elements
                               (links, buttons, inputs, selects,
                               textareas, [onclick], [role=button]) 1..N
  click <N> | click <css> [n] click by ELEMENT INDEX (getBoundingClientRect
                               -> Input.dispatchMouseEvent) or by css
  type <N> <text...>          type into element N (focus+clear, then
                               Input.insertText) — or /chrome type <css>
  describe <N>                element N's tag/text/value/box/attrs/html
  options <N>                 list dropdown options (text/value/selected)
  select <N> <value>          set dropdown N (value, text, or 1-based
                               number) with input+change events
  downloads                   tracked downloads (Browser.downloadWillBegin/
                               Progress events) -> ~/.prism32/chrome_downloads
  clip get | clip set <text>  clipboard via navigator.clipboard
                               (Browser.grantPermissions)
  click <css> [n]             click nth match (1-based) via CDP mouse
                               events at the element's box-model center
  hover <css> [n]             move the mouse over the nth match (1-based)
                               — real CDP mouseMoved at its center (hover
                               menus/tooltips react)
  type <css> [--] <text...>   clear the field, then type (Input.insertText);
                               on <input type=file> the text is a file
                               path and uploads the real file
                               (DOM.setFileInputFiles)
  key <Enter|Tab|Esc|...>     send one key to the page
  scroll <down|up|top|bottom|px> [amount]
  js <script>                 sync JS; prints the returned value
  shot [name] [view]          screenshot -> ~/.prism32/chrome/<name>.png
                               (full page by default; 'view' = viewport only)
  tabs                        list tabs (current *, automation +)
  tab new <url>               open OUR tab (Target.createTarget) + attach
  tab <n>                     attach to tab n (1-based) — it becomes the
                               target of subsequent commands (no focus steal)
  tab close <n> [--force]     close tab n; only automation-created tabs
                               close without --force (never YOUR tabs)
  closetab <n> [--force]      legacy alias for 'tab close'
  wait <css> [timeout_sec]    poll for a selector
  help                        show this command list
  (selectors with spaces: quote them — /chrome find "div.item > a" — or
   use the full rest as the selector; click/wait strip a trailing number)
  search <engine> <query>     engines: ddg, lite, google, startpage,
                              marginalia, mojeek, wiby
  stop                        close the connection (Chrome keeps running)
  stopload                    stop the current page load"""


# ── Dispatch ─────────────────────────────────────────────────────────

_SUBCOMMANDS = {
    "start": _chrome_start,
    "enable": _chrome_enable,
    "status": _chrome_status,
    "open": _chrome_open,
    "nav": _chrome_open,
    "navigate": _chrome_open,
    "back": _chrome_back,
    "forward": _chrome_forward,
    "reload": _chrome_reload,
    "refresh": _chrome_reload,
    "stop": _chrome_disconnect,
    "stopload": _chrome_stopload,
    "title": _chrome_title,
    "url": _chrome_url,
    "text": _chrome_text,
    "read": _chrome_read,
    "find": _chrome_find,
    "findtext": _chrome_findtext,
    "elements": _chrome_elements,
    "describe": _chrome_describe,
    "options": _chrome_options,
    "select": _chrome_select,
    "downloads": _chrome_downloads,
    "clip": _chrome_clip,
    "click": _chrome_click,
    "hover": _chrome_hover,
    "type": _chrome_type,
    "key": _chrome_key,
    "scroll": _chrome_scroll,
    "js": _chrome_js,
    "shot": _chrome_shot,
    "screenshot": _chrome_shot,
    "tabs": _chrome_tabs,
    "tab": _chrome_tab,
    "closetab": _chrome_closetab,
    "wait": _chrome_wait,
    "search": _chrome_search,
    "help": _chrome_help,
}


def cmd_chrome(args_str, history, cmd_log):
    """Handler the Prism32 loader calls: (args_str, history, cmd_log).
    PRINTS its result and returns None. Any failure prints
    'chrome: <error>' and never propagates into the host REPL."""
    try:
        rest = (args_str or "").strip()
        if not rest or rest.lower() in ("help", "?"):
            _chrome_help("")
            return
        tokens = rest.split(None, 1)
        sub = tokens[0].lower()
        sub_rest = tokens[1] if len(tokens) > 1 else ""
        handler = _SUBCOMMANDS.get(sub)
        if handler is None:
            print(f"chrome: unknown subcommand '{sub}' — try /chrome help")
            return
        handler(sub_rest)
    except KeyboardInterrupt:
        raise
    except SystemExit:
        raise
    except Exception as exc:
        print(f"chrome: {exc}")


# ── Registration ─────────────────────────────────────────────────────

ADVERTISEMENT = (
    "[chrome_browser] /chrome — remote-control Chrome/Chromium over the "
    "DevTools Protocol. Browsing runs in a SEPARATE automation window "
    "on its own throwaway profile (chrome --user-data-dir=/tmp/"
    "prism32_chrome --new-window) — your everyday browser window is "
    "never opened into, focused, or disturbed (minimize/ignore the "
    "automation window at will; window=current / user-data-dir=... "
    "opts into another profile's logins/cookies). Run /chrome status "
    "first: it reports the honest connection state. ONE-TIME setup: "
    "/chrome enable asks 'Use separate automation window (recommended) "
    "or current browser?'; the recommended separate mode just launches "
    "the isolated window and NEVER closes or modifies your everyday "
    "browser; 'current' enables your real browser (attaches if "
    "possible, else restarts Chrome ONCE gracefully — session restore "
    "brings every tab back — and patches the launcher). Tab switches "
    "never steal focus. Commands mirror /fox: /chrome open "
    "<url>, /chrome back|forward|reload|stop, /chrome url, /chrome title, "
    "/chrome text [css], /chrome read [max_chars], /chrome find <css> "
    "[text|count|href|value|html], /chrome click <css> [n] (1-based), "
    "/chrome hover <css> [n], /chrome type <css> <text>, /chrome key <Enter|Tab|Esc>, "
    "/chrome scroll "
    "<down|up|top|bottom|px>, /chrome js <script>, /chrome shot [name], "
    "/chrome tabs, /chrome tab <n>, /chrome closetab <n>, /chrome wait "
    "<css> [sec], /chrome search <engine> <query>, /chrome stop. "
    "Indexed page state: /chrome elements numbers the page's interactive "
    "elements 1..N; /chrome click <N>, /chrome type <N> <text>, /chrome "
    "describe <N>, /chrome options <N>, /chrome select <N> <value> work "
    "by index. Also: /chrome findtext <text> (scroll to match), "
    "/chrome downloads (live CDP download events -> "
    "~/.prism32/chrome_downloads), /chrome clip get|set (clipboard). "
    "Output "
    "is printed by the handler; failures print 'chrome: <error>' and "
    "never break the session. Screenshots land in ~/.prism32/chrome/. "
    "The unified /browser command (firefox_browser plugin) auto-detects "
    "and dispatches to /fox or /chrome."
)


def register(plugin_api):
    global api
    api = plugin_api
    try:
        os.makedirs(CHROME_DIR, exist_ok=True)
    except OSError:
        pass
    api.registry.register(
        "chrome", cmd_chrome,
        aliases=["chromium"],
        description="Drive the operator's real Chrome via CDP "
                    "(logins/cookies apply): open, click, type, read, "
                    "search, screenshots",
        category="Web Automation",
    )
    api.inject_context(ADVERTISEMENT)
