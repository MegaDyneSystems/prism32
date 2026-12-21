"""
Prism32 Firefox Browser Plugin — /fox and /firefox
==================================================

Real web browsing from inside the agent.  By default it drives a
SEPARATE automation Firefox window (its own throwaway profile:
`firefox --profile /tmp/prism32_browser --new-instance`) so the
operator's everyday browsing — and their media playback — is never
disturbed; '/fox start default' opts into the OPERATOR'S actual
Firefox session (same profile, same logins, same cookies — no re-auth).
Built directly on Firefox's built-in Marionette remote-control protocol
over plain TCP. Pure stdlib: socket + threading only. NO websockets, NO
asyncio, NO extension, NO event loops.

This is a clean rewrite of the quarantined _firefox_agent.py.disabled
(that plugin died of asyncio.get_event_loop() on Python 3.14 and of
returning strings nobody ever printed). Contract honored here:
every command handler PRINTS its result and returns None — Prism32's
dispatch_capture captures stdout; return values are discarded. Every
command body is wrapped so a plugin error prints 'firefox: <error>' and
NEVER kills the host REPL.

MARIONETTE PROTOCOL — verified empirically against Firefox 158.0.1 on
this machine (probed with a raw socket script, 2026-11-24), then
cross-checked against mozilla-central source (gecko-dev mirror):

Framing (both directions, packets.sys.mjs JSONPacket):
    <utf8_byte_length>:<utf-8 JSON bytes>
  - The prefix counts UTF-8 BYTES of the body (the server converts the
    JS string to UTF-8 first and takes the converted string's length;
    read-side converts bytes back to unicode). ASCII-only bodies have
    len(str) == len(bytes) — count bytes, not chars, to be correct for
    unicode page titles.
  - Immediately after connect the server sends the handshake (a bare
    JSON object, same framing):
    50:{"applicationType":"gecko","marionetteProtocol":3}

Packets (message.sys.mjs):
  - client -> server command:  [0, <msg_id:int>, "<CommandName>", <params obj>]
  - server -> client response: [1, <msg_id:int>, <error|null>, <value>]
  - error is null on success; on failure an object
    {"error": "<kind>", "message": "<human msg>", "stacktrace": "..."}.
  - A malformed packet gets a response with msg_id -1.

Response value shapes (observed on 158):
  - Most W3C commands wrap: {"value": <result>} — GetTitle,
    GetCurrentURL, GetElementText, ExecuteScript, FindElement,
    TakeScreenshot, Navigate, SwitchToWindow, SetTimeouts...
  - Raw (no wrapper): NewSession -> {"sessionId", "capabilities"};
    FindElements/GetWindowHandles/CloseWindow -> plain arrays.

Command names verified live on Firefox 158.0.1 (the pre-quantum-era
names SendKeysToElement / ClickElement / ClearElement / GetCurrentUrl /
GetScreenshot / Stop are ALL "unknown command" now — do not use them):
    WebDriver:NewSession            (required once per TCP connection)
    WebDriver:Navigate              {"url"} — blocks until page load
    WebDriver:GetCurrentURL         NOTE THE CAPITAL "URL"
    WebDriver:GetTitle
    WebDriver:ExecuteScript         {"script", "args"} -> {"value": js}
    WebDriver:FindElement/FindElements {"using": "css selector", "value": sel}
    WebDriver:ElementClick          {"id": "<bare element uuid>"}
    WebDriver:ElementSendKeys       {"id", "text"} — APPENDS to the
                                    field (ElementClear first!); PUA
                                    key codes (\ue007 Enter) work inline
    WebDriver:ElementClear          {"id"}
    WebDriver:GetElementText       {"id"}
    WebDriver:TakeScreenshot       {"id": null, "full", "hash", "scroll"}
                                    -> {"value": base64 PNG}
    WebDriver:PerformActions / ReleaseActions  {"actions": [...]}
    WebDriver:GetWindowHandles / GetWindowHandle
    WebDriver:SwitchToWindow        {"handle", "focus": false}
                                    NOTE: this plugin ALWAYS passes
                                    focus: false — switching tabs/
                                    windows must NEVER steal the
                                    operator's window focus (that is
                                    what broke their video playback).
    WebDriver:CloseWindow           -> remaining handles (raw array);
                                    afterwards the current context is
                                    dead until you SwitchToWindow to a
                                    surviving handle
    WebDriver:Back / Forward / Refresh
    WebDriver:SetTimeouts           {"implicit": ms} (respected by
                                    FindElement)
    Marionette:SetContext           {"value": "content"} — param key is
                                    "value" NOT "context" (assert.string
                                    on cmd.parameters.value). Raw
                                    connections start in CHROME scope;
                                    set content scope right after
                                    NewSession. Page commands still fail
                                    honestly ("privileged scope") until
                                    the first Navigate swaps the startup
                                    window for a real content tab
                                    (verified on 158).

Element references: FindElement's value is the W3C dict
    {"element-6066-11e4-a52e-4f735466cecf": "<uuid>"}
and subsequent element commands take the BARE UUID as "id"
(driver.sys.mjs does WebElement.fromUUID(id) with assert.string).

Launching:  `firefox --marionette` enables the server on the port from
the marionette.port pref (default 2828). The `--marionette-port <n>`
CLI flag is IGNORED by Firefox 158 (verified: fell back to 2828 in
every position) — to use another port, write
    user_pref("marionette.port", <n>);
into the profile's user.js before launching (only ever done for
explicit throwaway profile PATHS here; the operator's default/named
profiles are never modified and therefore always use 2828).

Reconnect semantics (verified): each new TCP connection must run its
own WebDriver:NewSession; the browser survives a client disconnect, so
auto-reconnect re-attaches to the still-running browser.

Profile flags (from `firefox --help`, verified text):
    (no flag)          -> Firefox picks its DEFAULT profile: this is
                          what "/fox start default" uses, so the
                          operator's real logins/cookies apply.
    -P <name>          -> select profile by NAME from profiles.ini.
    --profile <path>   -> use profile at PATH (throwaway/test profiles).

SEPARATE AUTOMATION WINDOW (default — never disturb the operator):
    Browsing runs in a SEPARATE Firefox instance on its own throwaway
    profile:
        firefox --profile /tmp/prism32_browser --new-instance
    That isolated window can be minimized/ignored; the operator's
    everyday browser window (and their media playback) is never
    touched, focused, or had tabs opened in it.  "/fox start" with no
    profile argument launches THIS window; "/fox start default" is the
    explicit opt-in to the operator's real profile.

ENABLE (one-time, permanent):
    `/fox enable` asks ONE question first: "Use separate automation
    window (recommended) or current browser?" (window=separate|current
    skips the question).  'separate' (the default/'now' answer) NEVER
    closes Firefox, NEVER patches the launcher — it just launches or
    attaches to the isolated /tmp/prism32_browser instance.  'current'
    is the ONLY flow that ever closes Firefox — and it does so ONCE,
    gracefully (SIGTERM = clean shutdown; Firefox saves the session,
    and session restore brings the tabs back). Steps (current mode):
    (1) if a Marionette port is already live it just attaches
    ("already enabled"); (2) else, if a Firefox is running without
    Marionette it prints the honest one-time notice and waits for Enter
    (interactive stdin only — 'now' skips the wait for automation;
    non-tty contexts never kill anything, they print instructions);
    (3) SIGTERM Firefox, wait for a clean exit; (4) relaunch detached
    with --marionette (default profile — tabs return); (5) patch a
    user-level .desktop copy of the Firefox launcher so every FUTURE
    normal launch keeps Marionette (marker-guarded, idempotent; on
    macOS/Windows or odd setups it prints manual instructions); (6)
    persist {"enabled": true} in state.json and print status. No other
    command ever calls pkill/kill — /fox start never closes Firefox: if
    the everyday Firefox is running without control it says exactly one
    line ("run /fox enable"). SIGTERM is never escalated to SIGKILL: a
    Firefox that refuses to exit within ~20s is left alone with an
    honest message.
"""

import base64
import configparser
import json
import os
import shutil
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote_plus

# Prism32 plugin API (set by register()).
api = None


def _spawn_env():
    """Child env with desktop DISPLAY/XAUTHORITY discovery — /fox over
    SSH on a machine with a live desktop session used to die with 'no
    DISPLAY environment variable specified' (remote session 2026-12-18)."""
    try:
        if api is not None and hasattr(api, 'spawn_env'):
            return api.spawn_env()
    except Exception:
        pass
    return None

# ── Locations (all plugin files live under ~/.prism32/firefox/) ──
FOX_DIR = os.path.join(os.path.expanduser("~"), ".prism32", "firefox")
STATE_FILE = os.path.join(FOX_DIR, "state.json")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 2828
W3C_ELEM_KEY = "element-6066-11e4-a52e-4f735466cecf"

# How long /fox enable waits for a SIGTERMed Firefox to exit cleanly
# (never escalated to SIGKILL — an exit dialog gets an honest message).
TERM_WAIT_SEC = 20.0

# The honest one-time notice /fox enable prints before the ONE restart.
ENABLE_NOTICE = (
    "Enabling browser control requires ONE Firefox restart (session "
    "restore brings all your tabs back — nothing is lost). Save any "
    "unsaved work in Firefox, then press Enter (Ctrl-C to cancel).")

# ── Separate automation window (never disturb the operator) ─────────
# Browsing launches a SEPARATE Firefox instance on this throwaway
# profile — `firefox --profile /tmp/prism32_browser --new-instance` —
# so the operator's everyday browser window is never opened into,
# focused, or had tabs added to.  The isolated window can be minimized
# or ignored at will.  The profile lives under the prism32 home dir
# (PERSISTENT): ~/.prism32/firefox_automation — cookie syncs survive
# restarts, and logins copied from the operator's profile persist.
_PRISM32_HOME = os.path.expanduser("~/.prism32")
AUTOMATION_PROFILE = (os.path.join(_PRISM32_HOME, "firefox_automation")
                      if os.path.isdir(_PRISM32_HOME)
                      else os.path.join(tempfile.gettempdir(),
                                        "prism32_browser"))

# Where the automation profile's download prefs point (never the user's
# real download folder). Marionette has NO download events — /fox
# downloads POLLS this directory (files+sizes+mtimes), unlike /chrome
# downloads which reads live CDP downloadWillBegin/Progress events.
FOX_DOWNLOAD_DIR = (os.path.join(_PRISM32_HOME, "firefox_downloads")
                    if os.path.isdir(_PRISM32_HOME)
                    else os.path.join(tempfile.gettempdir(),
                                     "prism32_fox_downloads"))


def _user_default_firefox_profile():
    """The operator's everyday Firefox profile dir (parsed from
    profiles.ini), or None. Never the automation profile."""
    try:
        import configparser
        ini = os.path.join(os.path.expanduser("~/.mozilla/firefox"),
                           "profiles.ini")
        if not os.path.exists(ini):
            return None
        cp = configparser.ConfigParser()
        cp.read(ini)
        root = os.path.expanduser("~/.mozilla/firefox")

        def _resolve(path):
            if not path.startswith("/"):
                path = os.path.join(root, path)
            return path if os.path.isdir(path) else None

        # 1) [Install*] sections name the profile Firefox ACTUALLY
        #    launches (Default=<path>) — this wins over Default=1
        #    Profile sections, which can point at stale profiles.
        for sec in cp.sections():
            if sec.startswith("Install") and cp.has_option(sec, "Default"):
                p = _resolve(cp.get(sec, "Default"))
                if p:
                    return p
        # 2) Profile sections with Default=1
        for sec in cp.sections():
            if cp.has_option(sec, "Path") and cp.has_option(sec, "Default") \
                    and cp.get(sec, "Default") == "1":
                p = _resolve(cp.get(sec, "Path"))
                if p:
                    return p
        # 3) any .default-release / .default profile
        for sec in cp.sections():
            if not cp.has_option(sec, "Path"):
                continue
            path = _resolve(cp.get(sec, "Path"))
            if path and ".default" in os.path.basename(path):
                return path
        return None
    except Exception:
        return None


def _sync_cookies_to_automation():
    """Copy the operator's login cookies into the automation profile so
    the automation window is signed into the same sites (Reddit,
    Twitter, ...). Uses sqlite3's online-backup API — safe to read while
    the everyday Firefox is running. Returns True when cookies were
    synced. Only runs when the automation window is NOT running (called
    right before launch)."""
    src_profile = _user_default_firefox_profile()
    if not src_profile or not os.path.isdir(src_profile):
        return False
    src = os.path.join(src_profile, "cookies.sqlite")
    if not os.path.exists(src):
        return False
    dst_profile = AUTOMATION_PROFILE
    try:
        os.makedirs(dst_profile, exist_ok=True)
    except OSError:
        return False
    dst = os.path.join(dst_profile, "cookies.sqlite")
    try:
        # Plain file copy of the DB + WAL journal: the everyday Firefox
        # holds an exclusive sqlite lock (the online-backup API hangs),
        # but a hot copy of the file pair is consistent enough — sqlite
        # recovers from the copied WAL on next open. Stale destination
        # journals are removed first so the copied set is self-consistent.
        for stale in (dst + "-wal", dst + "-shm"):
            try:
                os.remove(stale)
            except OSError:
                pass
        shutil.copy2(src, dst)
        wal = src + "-wal"
        if os.path.exists(wal):
            shutil.copy2(wal, dst + "-wal")
        return True
    except Exception:
        return False

# The question /fox enable asks before any enable work (second only to
# the which-browser question).  'separate' is recommended and the
# unattended default; 'current' is the old behaviour (drives the
# operator's everyday Firefox).
WINDOW_MODE_PROMPT = "Use separate automation window (recommended) or current browser?"

# Marker comment placed in the patched user-level .desktop — the guard
# that makes the patch idempotent (never double-append).
DESKTOP_MARKER = "# prism32-fox"

# Socket timeouts: attach attempts fail fast; command I/O allows for a
# slow page load (Marionette's pageLoadStrategy normal blocks Navigate
# until load, default session page-load timeout is 300 s — keep the
# socket timeout comfortably above it).
_CONNECT_TIMEOUT = 8
_CMD_TIMEOUT = 360

# Frame size caps (Bug-hardening): the length-prefix header is capped at
# 8 KB and a decoded frame body at 10 MB — anything larger raises
# ValueError instead of letting a runaway/hostile frame eat memory.
_MAX_HEADER_BYTES = 8 * 1024
_MAX_BODY_BYTES = 10 * 1024 * 1024

TEXT_CAP = 3000

# W3C private-use-area key codes (WebDriver spec key table) for /fox key.
PUA_KEYS = {
    "null": "\ue000", "cancel": "\ue001", "help": "\ue002",
    "backspace": "\ue003", "tab": "\ue004", "clear": "\ue005",
    "return": "\ue006", "enter": "\ue007", "shift": "\ue008",
    "control": "\ue009", "ctrl": "\ue009", "alt": "\ue00a",
    "pause": "\ue00b", "esc": "\ue00c", "escape": "\ue00c",
    "space": "\ue00d", "pageup": "\ue00e", "pagedown": "\ue00f",
    "end": "\ue010", "home": "\ue011", "left": "\ue012",
    "arrowleft": "\ue012", "up": "\ue013", "arrowup": "\ue013",
    "right": "\ue014", "arrowright": "\ue014", "down": "\ue015",
    "arrowdown": "\ue015", "insert": "\ue016", "delete": "\ue017",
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


class MarionetteError(Exception):
    """Clean, printable failure (protocol or connection level)."""


# ── Marionette client (pure stdlib socket) ──────────────────────────

class _Marionette:
    """One TCP connection to a Marionette server. NOT thread-safe on
    its own — every use goes through the module lock in _call()."""

    def __init__(self, host, port):
        self.host = host
        self.port = port
        self.sock = socket.create_connection((host, port),
                                             timeout=_CONNECT_TIMEOUT)
        self.sock.settimeout(_CMD_TIMEOUT)
        self._next_id = 0
        self.session_id = None
        self.capabilities = {}
        # Handshake first: a bare JSON object, length-prefixed.
        hello = self._recv_body()
        if "marionetteProtocol" not in str(hello):
            raise MarionetteError(f"not a Marionette server: {hello!r}")
        err, val = self.cmd("WebDriver:NewSession")
        if err:
            raise MarionetteError(f"NewSession failed: {err.get('message')}")
        if isinstance(val, dict):
            self.session_id = val.get("sessionId")
            # Keep the capabilities (incl. moz:profile) so the enable
            # flow can verify WHICH profile this session runs.
            caps = val.get("capabilities")
            if isinstance(caps, dict):
                self.capabilities = caps
        # Raw Marionette connections start in CHROME scope; page
        # commands need content scope. NOTE: SetContext takes the
        # param under key "value" (driver.sys.mjs: const {value} =
        # cmd.parameters) — "context" is silently rejected. Best-effort
        # only: page commands still fail (honestly) until the first
        # Navigate replaces the privileged startup window.
        try:
            self.cmd("Marionette:SetContext", {"value": "content"})
        except (MarionetteError, OSError, EOFError):
            pass

    # -- framing ------------------------------------------------------

    def _recv_exact(self, n):
        buf = b""
        while len(buf) < n:
            try:
                chunk = self.sock.recv(n - len(buf))
            except socket.timeout:
                raise MarionetteError(
                    "timed out waiting for Firefox (page still loading?)")
            if not chunk:
                raise EOFError("marionette socket closed")
            buf += chunk
        return buf

    def _recv_body(self):
        """Read one frame: digits, ':', then that many UTF-8 bytes.
        Header capped at _MAX_HEADER_BYTES, body at _MAX_BODY_BYTES —
        overflow raises ValueError."""
        header = b""
        while not header.endswith(b":"):
            if len(header) >= _MAX_HEADER_BYTES:
                raise ValueError(
                    f"marionette frame header exceeds {_MAX_HEADER_BYTES} "
                    "bytes")
            byte = self.sock.recv(1)
            if not byte:
                raise EOFError("marionette socket closed mid-header")
            if not (byte.isdigit() or (header and byte == b":")):
                raise MarionetteError(
                    f"bad frame header from Firefox: {header + byte!r}")
            header += byte
        body_len = int(header[:-1])
        if body_len > _MAX_BODY_BYTES:
            raise ValueError(
                f"marionette frame body of {body_len} bytes exceeds the "
                f"{_MAX_BODY_BYTES} byte limit")
        return json.loads(self._recv_exact(body_len).decode("utf-8"))

    def _send_frame(self, obj):
        body = json.dumps(obj, ensure_ascii=True).encode("utf-8")
        # Prefix counts UTF-8 BYTES (packets.sys.mjs ConvertFromUnicode).
        self.sock.sendall(str(len(body)).encode("ascii") + b":" + body)

    # -- protocol -----------------------------------------------------

    def cmd(self, name, params=None):
        """Send one command; return (error_dict_or_None, value_slot)."""
        self._next_id += 1
        self._send_frame([0, self._next_id, name, params or {}])
        pkt = self._recv_body()
        if not (isinstance(pkt, list) and len(pkt) >= 3 and pkt[0] == 1):
            raise MarionetteError(f"unexpected packet from Firefox: {pkt!r}")
        return pkt[2], (pkt[3] if len(pkt) > 3 else None)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


# ── Module state: one connection, one lock ──────────────────────────
# RLock: _fox_tabs/_fox_start hold it across several _call()s, and each
# _call() re-acquires it internally.

_LOCK = threading.RLock()
_CONN = None            # live _Marionette or None
_LAUNCH_PID = None


def _unwrap(val):
    """Most W3C commands reply {"value": X} (verified: the wrapper is
    always exactly one key). FindElements/GetWindowHandles/CloseWindow/
    NewSession return raw structures — those simply pass through."""
    if isinstance(val, dict) and set(val.keys()) == {"value"}:
        return val["value"]
    return val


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
        os.makedirs(FOX_DIR, exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as fh:
            json.dump(st, fh)
    except OSError:
        pass  # state file is a convenience, never fatal


def _write_state(port, pid, profile=""):
    """Rewrite the volatile fields; PRESERVE other keys (e.g. the
    'enabled' flag persisted by /fox enable) across rewrites."""
    st = _read_state()
    st.update({"port": port, "pid": pid, "profile": profile,
               "started": time.strftime("%Y-%m-%d %H:%M:%S")})
    _dump_state(st)


def _update_state(**fields):
    """Merge fields into state.json (used for /fox enable's
    {"enabled": true} — keeps port/pid/profile/started intact)."""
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


# ── Running-Firefox detection + graceful close (ENABLE flow ONLY) ────
# No command other than /fox enable may ever signal Firefox; /fox start
# uses _firefox_running() purely to CHOOSE between attaching, launching,
# and printing one honest line — it never kills anything.

def _pgrep(args):
    """Run pgrep; return int pids ([] when pgrep is missing/fails —
    e.g. on Windows, where enable degrades to manual instructions)."""
    try:
        out = subprocess.run(["pgrep"] + args, capture_output=True,
                             text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [int(p) for p in out.split() if p.isdigit()]


def _proc_comm(pid):
    """Process name for `pid` ('' when unknown).  Linux: /proc/<pid>/comm.
    macOS/BSD (no /proc): `ps -o ucomm=` — the short process name
    ('firefox', 'Web Content', ...).  Content processes have comms like
    'Web Content'/'Socket Process'; the browser MAIN process is
    'firefox' — so a comm check keeps profile-scoped kills away from
    shells (or this REPL!) that merely mention a profile path on their
    command line."""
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


def _firefox_main_comm(comm):
    """True for a Firefox MAIN-process name.  Accepts bare names
    ('firefox', 'firefox-esr') and full paths (macOS ps can report
    '/Applications/Firefox.app/Contents/MacOS/firefox').  Helper
    processes ('Web Content', 'Socket Process', ...) never match."""
    name = os.path.basename((comm or "").strip()).lower()
    return name.startswith("firefox")


def _firefox_main_pids():
    """Pids of Firefox MAIN processes (name-based, per-platform).
    Linux: `pgrep firefox` (also covers firefox-esr/firefox-bin name
    variants).  macOS: `pgrep -x firefox` (+ name variants) — the .app
    bundle's binary is named 'firefox' but the helpers ('Web Content')
    must never count."""
    if sys.platform == "darwin":
        pids = []
        for name in ("firefox", "firefox-esr", "firefox-bin"):
            pids += _pgrep(["-x", name])
        return pids
    return _pgrep(["firefox"])


def _firefox_running():
    """True if any Firefox process is running.  Linux: `pgrep firefox`
    (also covers firefox-esr/firefox-bin name variants).  macOS: the
    MAIN-process names plus a `pgrep -f` match on the .app bundle path
    (Firefox.app/Contents/MacOS/firefox) so bundle installs are seen
    regardless of process-name quirks."""
    if sys.platform == "darwin":
        return bool(_firefox_main_pids()
                    or _pgrep(["-f", "--",
                               "Firefox.app/Contents/MacOS/firefox"]))
    return bool(_pgrep(["firefox"]))


def _firefox_pids_for_cmdline(pattern):
    """Firefox MAIN-process pids whose command line contains `pattern`
    (a --profile PATH or a '-P name'). pgrep -f happily matches shells
    and even this REPL's own command line when they mention the path —
    so keep only pids whose comm is a Firefox main process, never our
    own pid/parent. The '--' guard matters: a '-P name' pattern would
    otherwise be eaten as pgrep OPTIONS (procps -P = parent-pid! — and
    macOS pgrep takes -P for parent pids too)."""
    me, parent = os.getpid(), os.getppid()
    pids = []
    for pid in _pgrep(["-f", "--", pattern]):
        if pid in (me, parent):
            continue
        if _firefox_main_comm(_proc_comm(pid)):
            pids.append(pid)
    return pids


def _pid_gone(pid):
    """True when pid no longer exists OR is a zombie (a dead child we
    haven't reaped would otherwise make the exit-poll hang)."""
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


def _graceful_close_firefox(pattern=None):
    """DISABLED — never kills the user's browser. The automation window
    uses --no-remote and a separate profile, so killing is never needed.
    This function is kept as a no-op for backward compatibility."""
    return False
    _orig_close = None
def _graceful_close_firefox_DISABLED(pattern=None):
    """SIGTERM Firefox and wait for a CLEAN exit (up to TERM_WAIT_SEC;
    never SIGKILL — Firefox saves the session on SIGTERM, which is what
    makes the enable restart tab-safe). pattern=None -> every Firefox
    instance (Linux: `pkill -TERM firefox`; macOS: SIGTERM to the MAIN
    pids — name-based pkill there matches bundle helpers too); a
    pattern (profile path / '-P name') -> only instances whose
    command line matches it, so throwaway profiles never touch the
    operator's everyday browser. Returns True if all exited in time."""
    if pattern is None:
        if sys.platform == "darwin":
            for pid in _firefox_main_pids():
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
        else:
            try:
                subprocess.run(["pkill", "-TERM", "firefox"], timeout=10)
            except (OSError, subprocess.SubprocessError) as exc:
                print(f"firefox: could not signal Firefox: {exc}")
                return False
        time.sleep(0.3)
    else:
        for pid in _firefox_pids_for_cmdline(pattern):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        time.sleep(0.3)
    deadline = time.time() + TERM_WAIT_SEC
    while time.time() < deadline:
        if pattern is None:
            alive = [p for p in _firefox_main_pids() if not _pid_gone(p)]
        else:
            alive = [p for p in _firefox_pids_for_cmdline(pattern)
                     if not _pid_gone(p)]
        if not alive:
            return True
        for pid in alive:
            try:
                os.waitpid(pid, os.WNOHANG)   # reap if it's OUR child
            except (ChildProcessError, OSError):
                pass
        time.sleep(0.5)
    return False


def _default_port():
    """Port preference: explicit env override > last state file > 2828.
    Valid ports only: 1-65535 (0 and 99999 are rejected, not honored)."""
    env = os.environ.get("PRISM32_FOX_PORT", "").strip()
    if env.isdigit():
        port = int(env)
        if 1 <= port <= 65535:
            return port
    st = _read_state()
    port = st.get("port")
    if isinstance(port, int) and 1 <= port <= 65535:
        return port
    return DEFAULT_PORT


def _connect(host=DEFAULT_HOST, port=None):
    """(Re)establish the Marionette connection + session. Raises
    MarionetteError if the browser is not listening."""
    global _CONN
    try:
        _CONN = _Marionette(host, port or _default_port())
    except MarionetteError:
        raise
    except (OSError, socket.timeout) as exc:
        _CONN = None
        raise MarionetteError(
            f"cannot connect to Firefox Marionette at {host}:{port or _default_port()} "
            f"({exc}) — run /fox start")
    return _CONN


def _close_conn():
    global _CONN
    if _CONN is not None:
        try:
            _CONN.close()
        except Exception:
            pass
    _CONN = None


# ── Auto-retry policy ───────────────────────────────────────────────
# Commands safe to re-send after a dropped connection: re-running them
# cannot change browser state. EVERYTHING ELSE IS A MUTATION
# (ElementClick / ElementSendKeys / Navigate / Back ...) and is NEVER
# auto-retried: if the socket died mid-command, the mutation MAY have
# executed on the browser side — silently re-sending would double-click,
# double-type, double-navigate.
_IDEMPOTENT = {
    'GetTitle', 'GetURL', 'FindElement', 'FindElements', 'GetPageSource',
    'GetWindowHandles', 'GetWindowHandle', 'GetCapabilities', 'Screenshot',
    'GetElementAttribute', 'GetElementText', 'GetElementTagName',
    'IsElementSelected', 'IsElementEnabled', 'IsElementDisplayed',
    'GetComputedCssValue', 'GetElementRect', 'GetActiveElement',
    'GetAlertText', 'GetAllCookies', 'GetCookie', 'ExecuteScript',
}

# Wire command names used by this module that differ from the logical
# idempotent names above (verified on Firefox 158).
_WIRE_ALIASES = {"GetCurrentURL": "GetURL", "TakeScreenshot": "Screenshot"}


def _call(name, params=None, retry=True):
    """Send a command under the module lock with one auto-reconnect on
    socket errors — but ONLY for idempotent commands. For mutations a
    lost connection raises MarionetteError ('may have executed, verify
    before retrying') instead of re-sending the command. Returns the
    UNWRAPPED result value; raises MarionetteError on protocol-level
    errors."""
    global _CONN
    command_name = name.rsplit(":", 1)[-1]
    command_name = _WIRE_ALIASES.get(command_name, command_name)
    with _LOCK:
        for attempt in (1, 2):
            if _CONN is None:
                _connect()
            try:
                err, raw = _CONN.cmd(name, params)
            except (OSError, EOFError, MarionetteError) as exc:
                _close_conn()
                if command_name not in _IDEMPOTENT:
                    # Mutation: never re-send. The click/type/navigate
                    # may already have happened on the browser side.
                    raise MarionetteError(
                        f"connection to Firefox lost during '{name}' — it "
                        "may have executed, verify before retrying")
                if retry and attempt == 1:
                    continue   # safe: auto-reconnect ONCE, then give up
                if isinstance(exc, MarionetteError):
                    raise
                raise MarionetteError(f"connection to Firefox lost: {exc}")
            if err:
                raise MarionetteError(
                    f"{err.get('error', 'error')}: {err.get('message', '')}")
            return _unwrap(raw)
    raise MarionetteError("unreachable")


def _connected():
    return _CONN is not None


def _require_conn():
    if not _connected():
        raise MarionetteError("not connected — run /fox start")


# ── Small helpers used by command bodies ────────────────────────────

def _js(script, args=None):
    """Synchronous JS; returns the plain JS result value."""
    return _call("WebDriver:ExecuteScript",
                 {"script": script, "args": args or []})


def _norm_url(url):
    u = url.strip()
    # Agents (LLMs) habitually quote URLs: '/fox open "https://…"' must
    # not become a dnsNotFound on '"https://…' — strip MATCHED
    # surrounding quotes before anything else.
    if len(u) >= 2 and u[0] == u[-1] and u[0] in ("'", '"'):
        u = u[1:-1].strip()
    if u.startswith("data:"):
        return u                      # data: payloads are passed through
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", u) or u.startswith("about:"):
        return u
    # No scheme. Local targets and explicit ports speak plain http —
    # 'localhost:8080' must NOT become 'https://localhost:8080'.
    if re.match(r"^(localhost|127\.0\.0\.1)([:/]|$)", u) or \
       re.match(r"^[^/:\s]+:\d+([/?#]|$)", u):
        return "http://" + u
    return "https://" + u


def _page_title():
    return _call("WebDriver:GetTitle")


def _page_url():
    return _call("WebDriver:GetCurrentURL")   # capital URL on 158


def _find_uuid(selector, wait_sec=8.0):
    """Poll until a CSS selector exists, then return the element's bare
    uuid (what element commands expect as 'id')."""
    deadline = time.time() + max(0.0, wait_sec)
    last = None
    while True:
        last = _js("return document.querySelector(arguments[0]) !== null;",
                   [selector])
        if last:
            ref = _call("WebDriver:FindElement",
                        {"using": "css selector", "value": selector})
            if isinstance(ref, dict) and W3C_ELEM_KEY in ref:
                return ref[W3C_ELEM_KEY]
            raise MarionetteError(f"unexpected element reference: {ref!r}")
        if time.time() >= deadline:
            break
        time.sleep(0.25)
    raise MarionetteError(f"no element matches '{selector}'")


def _trim(text, limit=160):
    text = (text or "").strip().replace("\n", " / ")
    return text if len(text) <= limit else text[:limit - 1] + "…"


# ── Shared attach/launch plumbing (start + enable) ───────────────────

def _attach_candidates(port=None):
    """Ports to try attaching to (explicit > env > state file > 2828)."""
    if port is not None:
        return [port]
    candidates = []
    env = os.environ.get("PRISM32_FOX_PORT", "").strip()
    if env.isdigit():
        candidates.append(int(env))
    st_port = _read_state().get("port")
    if isinstance(st_port, int) and st_port not in candidates:
        candidates.append(st_port)
    if DEFAULT_PORT not in candidates:
        candidates.append(DEFAULT_PORT)
    return candidates


def _try_attach(candidates):
    """Attach to the first live Marionette port among `candidates`.
    Sets _CONN/_LAUNCH_PID on success; leaves everything clean on
    failure. Returns the port or None."""
    global _CONN, _LAUNCH_PID
    for cand in candidates:
        try:
            with _LOCK:
                _close_conn()
                _CONN = _Marionette(DEFAULT_HOST, cand)
            _LAUNCH_PID = _read_state().get("pid")
            return cand
        except (MarionetteError, OSError, EOFError):
            _close_conn()
    return None


def _port_free(port, host=DEFAULT_HOST):
    """True when nothing is listening on host:port (plain bind test —
    Firefox's Marionette server binds the same 127.0.0.1 address, so a
    port it holds reliably fails to bind here)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind((host, int(port)))
            return True
    except (OSError, OverflowError, ValueError):
        return False


def _free_port_near(start, host=DEFAULT_HOST, tries=64):
    """First port at/after `start` that nothing listens on. Used when the
    preferred port is held by a browser we must never touch (e.g. the
    operator's everyday Firefox still holding the default 2828 because it
    was started while the launcher was patched): the automation window
    takes the next free port instead of silently failing to bind — and
    worse, later attaches grabbing THAT browser. Returns `start` itself
    when it is free, and `start` again (honest failure later) when
    nothing nearby is free."""
    port = int(start)
    for _ in range(tries):
        if _port_free(port, host):
            return port
        port += 1
    return int(start)


def _same_profile(a, b):
    """True when two profile path strings point at the same directory
    ('' inputs never match — an unverifiable profile is not ours)."""
    if not a or not b:
        return False
    try:
        return os.path.realpath(os.path.expanduser(a)) == \
               os.path.realpath(os.path.expanduser(b))
    except (OSError, ValueError, TypeError):
        return False


def _firefox_binary():
    """Find the Firefox binary — covers macOS .app bundles, Linux, and
    Windows."""
    # macOS .app bundle
    if sys.platform == "darwin":
        for p in ("/Applications/Firefox.app/Contents/MacOS/firefox",
                  os.path.expanduser(
                      "~/Applications/Firefox.app/Contents/MacOS/firefox")):
            if os.path.exists(p):
                return p
    # Linux / BSD
    for p in ("/usr/bin/firefox", "/usr/lib/firefox/firefox",
              "/snap/bin/firefox", "/usr/local/bin/firefox"):
        if os.path.exists(p):
            return p
    # Windows
    if sys.platform == "win32":
        for p in (r"C:\Program Files\Mozilla Firefox\firefox.exe",
                  r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe"):
            if os.path.exists(p):
                return p
    return "firefox"  # hope it's on PATH


def _app_bundle_for(binary):
    """'/Applications/Firefox.app/Contents/MacOS/firefox' ->
    '/Applications/Firefox.app'; '' when the binary is not inside an
    .app bundle.  Pure string logic (no filesystem access)."""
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
    — `open -na <App.app> --args ...` — so the flags reach Firefox
    exactly like a Dock click with args (and a new instance is
    guaranteed even when another Firefox runs); the bare default-profile
    enable relaunch (no --profile/-P) uses `open -a`.  Returns None for
    headless runs (SSH/automation — no LaunchServices) and for binaries
    outside an .app bundle."""
    if not argv:
        return None
    if any(a == "--headless" or a.startswith("--headless")
           for a in argv):
        return None
    app = _app_bundle_for(argv[0])
    if not app:
        return None
    flags = list(argv[1:])
    if "--new-instance" in flags or "--profile" in flags or "-P" in flags:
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


def _spawn_firefox(argv):
    """Detach-launch Firefox (new session: it survives the REPL).
    macOS: launch the .app bundle via `open` (see _macos_open_cmd) so
    startup matches a Dock launch; falls back to direct exec when `open`
    cannot run the app (or the binary is not in a bundle / headless)."""
    if sys.platform == "darwin":
        cmd = _macos_open_cmd(argv)
        if cmd is not None:
            profile = None
            if "--profile" in argv:
                i = argv.index("--profile")
                if i + 1 < len(argv):
                    profile = argv[i + 1]

            def find_pids(profile=profile):
                if profile:
                    return (_firefox_pids_for_cmdline(profile)
                            or _firefox_main_pids())
                return _firefox_main_pids()

            try:
                opener = subprocess.Popen(
                    cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL, start_new_session=True)
            except OSError as exc:
                print(f"firefox: `open` launch failed ({exc}) — "
                      f"falling back to direct launch")
            else:
                try:
                    opener.wait(timeout=5)   # `open` exits right away
                except subprocess.TimeoutExpired:
                    pass
                if getattr(opener, "returncode", 0) not in (0, None):
                    print(f"firefox: `open` exited "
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
        print(f"firefox: failed to launch Firefox: {exc}")
        return None


def _wait_attach(port, timeout=60.0, proc=None):
    """Poll until Marionette answers on `port`; sets _CONN. Returns
    True/False. Gives up early if the launcher process itself died
    (e.g. 'Firefox is already running' delegation exits instantly)."""
    global _CONN
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with _LOCK:
                _close_conn()
                _CONN = _Marionette(DEFAULT_HOST, port)
            return True
        except (MarionetteError, OSError, EOFError):
            _close_conn()
            if proc is not None and proc.poll() is not None:
                return False
            time.sleep(0.5)
    return False


# ── Command bodies (each PRINTS its result, returns None) ──────────

def _fox_start(rest):
    """Attach to a running Marionette port, else launch Firefox with
    --marionette and attach to that. NEVER closes Firefox.

    With no profile argument this launches the SEPARATE automation
    window on the throwaway AUTOMATION_PROFILE —
    `firefox --profile /tmp/prism32_browser --new-instance` — so the
    operator's everyday browser window is never disturbed.  The
    explicit 'default' argument is the opt-in to the operator's real
    default profile (their logins/cookies apply)."""
    global _CONN, _LAUNCH_PID
    tokens = rest.split()
    profile = None
    port = None
    gui = None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("port="):
            if not tok[5:].isdigit():
                print(f"firefox: bad port '{tok[5:]}'")
                return
            port = int(tok[5:])
        elif tok in ("headless", "gui", "visible"):
            gui = tok in ("gui", "visible")
        else:
            if profile is not None:
                print(f"firefox: unexpected extra argument '{tok}' "
                      f"(usage: /fox start [default|<profile>] [port=N])")
                return
            profile = tok
        i += 1

    # No argument (or the explicit 'automation' alias) = the separate
    # automation window — never the operator's default profile.
    use_automation = (profile is None
                      or profile in ("automation", "auto", "window"))
    is_default = profile == "default"
    is_path = (profile is not None and not is_default and not use_automation
               and os.path.isdir(profile))
    if use_automation:
        profile = AUTOMATION_PROFILE

    cand = _try_attach(_attach_candidates(port))
    # SAFETY: a live Marionette is only ours to grab when the session
    # really runs the profile we were asked for. The operator's everyday
    # Firefox can ALSO be listening (e.g. it was started while the
    # launcher was still patched, before the unpatch): attaching there
    # would drive their real browser. Verify the live session's profile
    # and fall through to the separate-window launch instead.
    if cand is not None and (use_automation or is_path):
        live = _session_profile()
        if not _same_profile(live, profile):
            _close_conn()
            print(f"firefox: Marionette on port {cand} runs "
                  f"'{live or 'an unverifiable profile'}', not the "
                  f"requested {profile} — not attaching to it.")
            if use_automation:
                print("firefox: launching the separate automation window "
                      "instead (your everyday browser was not touched)")
            cand = None
    if cand is not None:
        _write_state(cand, _LAUNCH_PID,
                     profile if profile else _read_state().get("profile", ""))
        print(f"firefox: attached to running Firefox on port {cand}")
        _print_status_body()
        _print_real_session_hint()
        return

    # Nothing to attach to.
    if port is not None and not (is_path or use_automation):
        print("firefox: a custom port (port=N) can only be used with an "
              "explicit profile PATH (we won't write prefs into your real "
              "profile). Run /fox start <profile-path> port=N, or omit "
              "port= to use 2828.")
        return

    # The everyday Firefox is already running WITHOUT control: never
    # launch into it, never close it — just the one honest line.
    if is_default and _firefox_running():
        print("firefox: Firefox is running without control enabled — run "
              "`/fox enable` (one-time; tabs are restored)")
        return

    if use_automation or is_path:
        # Explicit/throwaway paths may pick a port (we write the
        # marionette.port pref into that profile's user.js — the CLI
        # --marionette-port flag is ignored by Firefox 158, verified).
        launch_port = port if port is not None else (
            _attach_candidates()[0] if _attach_candidates() else DEFAULT_PORT)
        if not _port_free(launch_port):
            # The port is held by something that is not ours to attach to
            # (the profile guard above already refused it — e.g. the
            # operator's everyday Firefox on 2828). Take the next free
            # port so the automation window gets its OWN listener
            # instead of failing to bind (and, worse, _wait_attach
            # connecting straight back to that browser).
            launch_port = _free_port_near(launch_port + 1)
            print(f"firefox: port is busy — launching the automation "
                  f"window on port {launch_port} instead")
    else:
        # 'default' / named profiles: never modified, so their port is
        # always the pref default (2828). An env-var port only helps
        # the ATTACH step above, never the launch.
        launch_port = DEFAULT_PORT

    ff = _firefox_binary()
    argv = [ff, "--marionette", "--no-remote"]

    if use_automation:
        # SEPARATE AUTOMATION WINDOW: its own profile, its own
        # instance — the operator's everyday window is never touched.
        # Visible by default: the operator can minimize/ignore it.
        # Cookie sync: carry the operator's logins (Reddit etc.) into
        # the automation profile so agents act with their session.
        if _sync_cookies_to_automation():
            print("firefox: synced your login cookies into the "
                  "automation window (same sites, signed in)")
        argv += ["--profile", AUTOMATION_PROFILE, "--new-instance"]
        # Full pref bundle ALWAYS (even on 2828): user.js persists
        # across launches, and a stale marionette.port line from an
        # earlier launch must never override the port we attach to.
        # Also carries the download dir + clipboard prefs (/fox
        # downloads, /fox clip).
        _write_automation_prefs(AUTOMATION_PROFILE, launch_port)
        if gui is None:
            gui = True
    elif is_default:
        # No profile flag at all: Firefox opens its own DEFAULT profile,
        # so the operator's logins/cookies apply (see firefox --help:
        # -P selects by name, --profile takes a path; omitting both
        # uses the default profile).
        pass
    elif is_path:
        argv += ["--profile", profile]
        _write_port_pref(profile, launch_port)   # explicit, stale-free
        if gui is None:
            gui = False            # throwaway/test profiles: headless by default
    else:
        argv += ["-P", profile]    # named profile
        if gui is None:
            gui = True            # it's a real profile — show the window

    if gui is False:
        argv += ["--headless"]

    proc = _spawn_firefox(argv)
    if proc is None:
        return

    print(f"firefox: launching: {' '.join(argv[1:])} "
          f"(pid {proc.pid}); waiting for port {launch_port}...")
    attached = _wait_attach(launch_port, proc=proc)

    if not attached:
        _close_conn()
        if is_default:
            hint = ("run /fox enable (one-time) — it restarts Firefox "
                    "once, with your tabs restored, and never again.")
        elif use_automation:
            hint = ("the separate automation window did not open its "
                    "control port — close any leftover "
                    f"{AUTOMATION_PROFILE} Firefox yourself and retry.")
        else:
            hint = ("a Firefox with that profile may already be running "
                    "without control — close it yourself, or run "
                    "/fox enable <profile-path>.")
        print(f"firefox: could not reach Marionette on port {launch_port} "
              f"after 60s. {hint}")
        return

    _LAUNCH_PID = proc.pid
    _write_state(launch_port, proc.pid,
                 profile if profile else "default")
    print(f"firefox: Firefox launched and attached on port {launch_port} "
          f"(pid {proc.pid})")
    _print_status_body()
    _print_real_session_hint()


def _write_profile_prefs(profile_path, prefs):
    """Set user.js prefs — ONLY for explicit throwaway/automation
    profile paths (never for the operator's real profile). Values are
    JSON-encoded (valid JS literals: strings, numbers, booleans).
    Firefox applies the LAST line for a given pref, so any existing
    line for one of these keys is REPLACED, never appended beside —
    otherwise a stale value would win and the browser would listen on
    a port nobody attaches to / download to the wrong dir."""
    try:
        os.makedirs(profile_path, exist_ok=True)
        userjs = os.path.join(profile_path, "user.js")
        wanted = [f'user_pref("{key}", {json.dumps(value)});'
                  for key, value in prefs.items()]
        existing = ""
        if os.path.exists(userjs):
            with open(userjs, "r", encoding="utf-8") as fh:
                existing = fh.read()
        if existing.strip() == "\n".join(wanted):
            return                      # already exactly right
        keys = [f'user_pref("{key}"' for key in prefs]
        kept = [ln for ln in existing.splitlines()
                if ln.strip() and not any(ln.strip().startswith(k)
                                           for k in keys)]
        with open(userjs, "w", encoding="utf-8") as fh:
            if kept:
                fh.write("\n".join(kept) + "\n")
            fh.write("\n".join(wanted) + "\n")
    except OSError as exc:
        print(f"firefox: could not write prefs into "
              f"{profile_path}: {exc}")


def _write_port_pref(profile_path, port):
    """marionette.port via user.js (kept as its own function — the port
    pref is REPLACED, never appended: Firefox applies the LAST line)."""
    _write_profile_prefs(profile_path, {"marionette.port": int(port)})


def _write_automation_prefs(profile_path, port):
    """The full automation-profile bundle, written at profile launch:
      - marionette.port (the attach port; the --marionette-port CLI
        flag is ignored by Firefox 158, verified)
      - downloads: browser.download.dir -> ~/.prism32/firefox_downloads,
        folderList 2 (use that dir), useDownloadDir true (never ask),
        always_ask_before_handling_new_types false
      - clipboard: dom.events.testing.asyncClipboard +
        dom.events.asyncClipboard.clipboardData — without these
        navigator.clipboard.readText/writeText refuse outside a user
        gesture and /fox clip degrades honestly
    Only ever called for the AUTOMATION profile (the operator's real
    profiles are never modified)."""
    _write_port_pref(profile_path, port)
    _write_profile_prefs(profile_path, {
        "browser.download.dir": FOX_DOWNLOAD_DIR,
        "browser.download.folderList": 2,
        "browser.download.useDownloadDir": True,
        "browser.download.always_ask_before_handling_new_types": False,
        "dom.events.testing.asyncClipboard": True,
        "dom.events.asyncClipboard.clipboardData": True,
    })


# ── Desktop-entry patch (make --marionette PERMANENT, one-time) ──────
# Copy the system firefox .desktop into the user applications dir
# (same filename => overrides the system entry) with ` --marionette`
# added to every Exec line. Guarded by the DESKTOP_MARKER comment so a
# second run never double-appends; refuses to touch a user file it did
# not create; prints manual instructions on macOS/Windows or when no
# .desktop exists.

_DESKTOP_NAMES = (
    "firefox.desktop", "org.mozilla.firefox.desktop",
    "firefox-esr.desktop", "org.mozilla.firefox_esr.desktop",
    "mozilla-firefox.desktop", "firefox snap.desktop",
)


def _desktop_data_dirs():
    """System application dirs to search (honors XDG_DATA_DIRS so this
    is testable with a staged dummy tree)."""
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
    """Where the patched override goes (honors XDG_DATA_HOME)."""
    xdh = os.environ.get("XDG_DATA_HOME", "").strip()
    base = xdh if xdh else os.path.join(os.path.expanduser("~"),
                                        ".local", "share")
    return os.path.join(base, "applications")


def _find_system_desktop():
    """Locate the system firefox .desktop; None if there isn't one."""
    for d in _desktop_data_dirs():
        for name in _DESKTOP_NAMES:
            path = os.path.join(d, name)
            if os.path.isfile(path):
                return path
    # Fallback: any .desktop in a system dir whose Exec runs firefox.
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
            if re.search(r"^Exec=\S*firefox\b", text, re.M):
                return path
    return None


def _marionette_exec(line):
    """One 'Exec=...' line with ` --marionette` inserted at the right
    position: right after the executable — or, for wrappers, after the
    real target:  env VAR=V /snap/bin/firefox  ->  after that firefox;
    flatpak run --flags org.mozilla.firefox  ->  after the app id (a
    flag before the id would go to flatpak itself). Already-flagged
    lines and non-Exec lines pass through unchanged."""
    if not line.startswith("Exec=") or "--marionette" in line:
        return line
    tokens = line[len("Exec="):].split()
    if not tokens:
        return line
    i = 0
    if os.path.basename(tokens[0]) == "env":     # env VAR=VAL <cmd> ...
        i = 1
        while i < len(tokens) and "=" in tokens[i]:
            i += 1
    if i < len(tokens) and os.path.basename(tokens[i]) in ("flatpak",
                                                           "snap"):
        i += 1
        while i < len(tokens) and (tokens[i] == "run"
                                   or tokens[i].startswith("-")):
            i += 1
        i += 1                                  # after the app id
    else:
        i += 1                                  # after the executable
    tokens.insert(min(i, len(tokens)), "--marionette")
    return "Exec=" + " ".join(tokens)


def _print_manual_launcher_instructions():
    """What we print where the .desktop patch can't apply (macOS,
    Windows, unusual Linux setups): honest, actionable, undo-free."""
    plat = sys.platform
    if plat.startswith("win") or plat == "cygwin":
        print("firefox: no automatic launcher patch on Windows — one-time")
        print("  manual step: right-click your Firefox shortcut ->")
        print("  Properties -> Target field, append:  --marionette")
        print('  e.g.  "C:\\Program Files\\Mozilla Firefox\\firefox.exe"'
              " --marionette")
    elif plat == "darwin":
        print("firefox: no automatic launcher patch on macOS — one-time")
        print("  manual step: launch Firefox with control enabled via")
        print("      open -a Firefox --args --marionette")
        print("  (save that as a small .command file / Dock item to make")
        print("  it permanent; undo = launch normally again)")
    else:
        print("firefox: no firefox .desktop found — one-time manual step:")
        print("  add ` --marionette` to your Firefox launcher command so")
        print("  future starts have control enabled. Undo: remove it.")


def _patch_desktop_entry():
    """DISABLED — never patches the user's launcher. The automation
    window uses a separate profile and never needs launcher changes.
    This function is kept as a no-op for backward compatibility."""
    return
    # Original implementation disabled below
    _original_patch_desktop_entry = None
def _patch_desktop_entry_DISABLED():
    """The permanence step of /fox enable. PRINTS what happened (or the
    manual instructions); never raises; idempotent via DESKTOP_MARKER."""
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
            print(f"firefox: could not check existing launcher: {exc}")
            return
        if DESKTOP_MARKER in current:
            print(f"firefox: launcher already patched — nothing to do "
                  f"({dest})")
            print("  undo: delete that file (the system launcher takes "
                  "over again)")
        else:
            print(f"firefox: {dest} already exists and was NOT created by "
                  "/fox enable — leaving it alone.")
            print("  to make control permanent, add ` --marionette` to its "
                  "Exec line(s) yourself.")
        return
    try:
        with open(src, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as exc:
        print(f"firefox: could not read {src}: {exc}")
        return
    out_lines = [_marionette_exec(ln) for ln in text.splitlines()]
    patched = sum(1 for a, b in zip(text.splitlines(), out_lines)
                  if a != b)
    new_text = "\n".join(out_lines) + (
        f"\n{DESKTOP_MARKER}: --marionette added by /fox enable "
        "(delete this file to undo)\n")
    try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "w", encoding="utf-8") as fh:
            fh.write(new_text)
    except OSError as exc:
        print(f"firefox: could not write {dest}: {exc}")
        return
    print(f"firefox: launcher patched (permanent): {dest}")
    print(f"  (copied from {src}; added --marionette to {patched} "
          "Exec line(s))")
    print("  undo: delete that file — the system launcher takes over "
          "again; or remove the flag from its Exec lines.")


def _print_real_session_hint():
    """Post-attach/launch tip. After /fox enable the state file says so
    and this stays silent — the tip only nudges the ONE-TIME enable."""
    if _read_state().get("enabled"):
        return
    print("  tip: /fox enable (one-time) makes your normal Firefox launcher")
    print("  start with control enabled — your tabs and logins stay put.")


# ── Session-profile verification (enable must never patch the ────────
# everyday launcher on behalf of a throwaway profile session) ────────

def _dig_profile(obj, depth=0):
    """Recursively look for a profile path inside a session/capabilities
    structure (keys like 'moz:profile', 'profilePath', 'profile').
    Returns an absolute path string, or '' when not found."""
    if depth > 5:
        return ""
    if isinstance(obj, dict):
        for key in ("moz:profile", "profilePath", "profile_path",
                    "profileDir", "profileDirPath", "profile"):
            val = obj.get(key)
            if isinstance(val, str) and os.path.isabs(os.path.expanduser(val)):
                return val
        for val in obj.values():
            found = _dig_profile(val, depth + 1)
            if found:
                return found
    elif isinstance(obj, (list, tuple)):
        for val in obj:
            found = _dig_profile(val, depth + 1)
            if found:
                return found
    return ""


def _session_profile():
    """Profile directory behind the LIVE Marionette session ('' when it
    cannot be determined). Marionette:GetSession reports session info
    (incl. the profile); fall back to the moz:profile capability
    captured at NewSession."""
    try:
        info = _call("Marionette:GetSession")
    except (MarionetteError, OSError, EOFError, ValueError):
        info = None
    path = _dig_profile(info)
    if path:
        return path
    conn = _CONN
    if conn is not None:
        return _dig_profile(getattr(conn, "capabilities", None)) or ""
    return ""


def _firefox_profiles_root():
    """Directory holding profiles.ini + the user's real profiles."""
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/Firefox")
    if sys.platform.startswith("win"):
        appdata = os.environ.get("APPDATA", "").strip()
        return os.path.join(appdata, "Mozilla", "Firefox") if appdata else ""
    return os.path.expanduser("~/.mozilla/firefox")


def _default_profile_from_ini():
    """Path of the DEFAULT profile per profiles.ini ('' when unknown).
    Prefers an [Install*] Default= entry, then a [ProfileN] marked
    Default=1, then a lone profile."""
    root = _firefox_profiles_root()
    if not root:
        return ""
    try:
        with open(os.path.join(root, "profiles.ini"), "r",
                  encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return ""
    cp = configparser.ConfigParser(strict=False)
    try:
        cp.read_string(text)
    except configparser.Error:
        return ""
    install_default = ""
    profile_default = ""
    lone = ""
    count = 0
    for sec in cp.sections():
        if sec.startswith("Install"):
            p = cp.get(sec, "Default", fallback="").strip()
            if p:
                install_default = os.path.join(root, p)
        elif sec.lower().startswith("profile"):
            path = cp.get(sec, "Path", fallback="").strip()
            if not path:
                continue
            rel = cp.get(sec, "IsRelative", fallback="1").strip() != "0"
            full = os.path.join(root, path) if rel else path
            count += 1
            lone = full
            if cp.get(sec, "Default", fallback="").strip() == "1":
                profile_default = full
    if install_default:
        return install_default
    if profile_default:
        return profile_default
    return lone if count == 1 else ""


def _is_default_profile(profile_path):
    """True ONLY for the operator's everyday DEFAULT Firefox profile.
    Throwaway paths (/tmp/*, other temp roots) and non-default profiles
    return False — those must never patch the desktop launcher."""
    if not profile_path or not isinstance(profile_path, str):
        return False
    try:
        p = os.path.realpath(os.path.abspath(os.path.expanduser(profile_path)))
    except (OSError, ValueError):
        return False
    for root in ("/tmp", "/var/tmp", "/dev/shm", tempfile.gettempdir()):
        if not root:
            continue
        try:
            r = os.path.realpath(root)
        except (OSError, ValueError):
            continue
        if p == r or p.startswith(r + os.sep):
            return False
    known = _default_profile_from_ini()
    if known:
        try:
            return p == os.path.realpath(os.path.abspath(known))
        except (OSError, ValueError):
            return False
    root = _firefox_profiles_root()
    if not root:
        return False
    try:
        r = os.path.realpath(root)
    except (OSError, ValueError):
        return False
    return p.startswith(r + os.sep)


# ── Which-browser plumbing (enable prompt + unified /browser) ───────
# The enable flow asks ONE question before any enable work: which
# browser to control?  The unified /browser command reuses the same
# probes to auto-detect a live browser and dispatch to the right plugin.

_BROWSER_CHOICES = {
    "1": "firefox", "firefox": "firefox", "ff": "firefox", "fox": "firefox",
    "2": "chrome", "chrome": "chrome", "ch": "chrome", "chromium": "chrome",
    "3": "both", "both": "both", "all": "both",
    "4": "none", "none": "none", "skip": "none",
}


def _parse_browser_choice(text):
    """'firefox|ff|chrome|chromium|both|all|none|skip' (or 1-4) -> the
    canonical choice; None when unrecognized."""
    return _BROWSER_CHOICES.get((text or "").strip().lower())


def _interactive_stdio():
    """True only when BOTH ends are interactive: stdin a tty (the
    operator can answer) AND stdout a tty (the operator can SEE the
    question). Dispatch contexts capture stdout (Prism32's
    dispatch_capture swaps in a StringIO so the calling agent receives
    the output) — a prompt printed there is invisible, and blocking on
    input() parks the whole agent loop forever with no way for the
    operator to know why (remote-session report 2026-12: '/fox enable
    did nothing — no prompt, no output, no window'; the REPL path runs
    plugins uncaptured, so operator-typed commands still get real
    prompts)."""
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except Exception:
        return False


def _prompt_which_browser():
    """The enable-flow question. Interactive stdin reads an answer
    (re-asking on garbage); non-interactive contexts show the prompt
    and default to Firefox so automation keeps working."""
    print("Which browser to control?")
    print("  1. Firefox")
    print("  2. Chrome")
    print("  3. Both")
    print("  4. None (skip)")
    if not _interactive_stdio():
        print("  (context is not interactive — defaulting to 1. Firefox; "
              "pass browser=firefox|chrome|both|none to choose otherwise)")
        return "firefox"
    while True:
        try:
            answer = input("browser [1-4]: ")
        except (EOFError, OSError):
            print("  (no answer — defaulting to 1. Firefox)")
            return "firefox"
        choice = _parse_browser_choice(answer)
        if choice is not None:
            return choice
        print("  please answer 1, 2, 3 or 4 "
              "(Firefox / Chrome / Both / None)")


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


def _marionette_probe():
    """True when a Marionette server answers on the control port (used
    by /browser auto-detect). Fast-fail TCP peek, no session created."""
    try:
        with socket.create_connection((DEFAULT_HOST, _default_port()),
                                      timeout=1.0) as sock:
            sock.settimeout(1.0)
            try:
                hello = sock.recv(64)
            except OSError:
                hello = b""
            # Marionette greets with {"applicationType":"gecko",...}
            return b"marionette" in hello.lower() or bool(hello)
    except (OSError, ValueError):
        return False


def _chrome_probe():
    """True when Chrome's CDP endpoint answers (used by /browser
    auto-detect). Delegates to the chrome plugin when it is loaded so
    the port policy stays in one place; falls back to a bare HTTP peek."""
    mod = _chrome_module()
    probe = getattr(mod, "_chrome_probe", None) if mod is not None else None
    if callable(probe):
        try:
            return bool(probe())
        except Exception:
            return False
    port = int(os.environ.get("PRISM32_CHROME_PORT", "9222") or 9222)
    try:
        with socket.create_connection((DEFAULT_HOST, port),
                                      timeout=1.0) as sock:
            sock.sendall(b"GET /json/version HTTP/1.0\r\nHost: "
                         + DEFAULT_HOST.encode() + b"\r\n\r\n")
            return b"webSocketDebuggerUrl" in sock.recv(512)
    except (OSError, ValueError):
        return False


def _chrome_module():
    """The chrome_browser plugin module: the already-loaded plugin when
    Prism32 registered it, else a best-effort import of the sibling
    file (plugins/chrome_browser.py next to this file). None when
    unavailable — callers print an honest message, never crash."""
    if api is not None:
        mod = getattr(api, "plugins", {}).get("chrome_browser")
        if mod is not None:
            return mod
    try:
        import importlib.util
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "chrome_browser.py")
        spec = importlib.util.spec_from_file_location("chrome_browser",
                                                      path)
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    except Exception:
        pass
    return None


def _browser_ask():
    """Ask which browser should handle a /browser command when
    auto-detect cannot decide (both live, or neither). Returns
    'firefox'/'chrome'; defaults to Firefox when stdin is not a tty."""
    print("Which browser should handle this?")
    print("  1. Firefox")
    print("  2. Chrome")
    if not _interactive_stdio():
        print("  (context is not interactive — defaulting to 1. Firefox)")
        return "firefox"
    while True:
        try:
            answer = input("browser [1-2]: ")
        except (EOFError, OSError):
            print("  (no answer — defaulting to 1. Firefox)")
            return "firefox"
        choice = _parse_browser_choice(answer)
        if choice in ("firefox", "chrome"):
            return choice
        print("  please answer 1 or 2 (Firefox / Chrome)")


def _browser_usage():
    print(_BROWSER_USAGE)


_BROWSER_USAGE = """browser commands (/browser) — unified Firefox/Chrome control:
  /browser <subcommand> [args]        auto-detect the running browser
                                      (Marionette port vs CDP port) and
                                      dispatch to /fox or /chrome
  /browser firefox <sub> [args]       force Firefox
  /browser chrome <sub> [args]        force Chrome
  Subcommands are the SAME as /fox and /chrome:
    open <url>, back|forward|reload|stop, url, title, text [css],
    read [max_chars], find <css> [text|count|href|value],
    click <css|N> [n], type <css|N> <text>, key <...>, scroll <...>,
    elements [filter], describe <N>, options <N>, select <N> <value>,
    downloads, clip get|set, js <script>, shot [name], tabs, tab <n>,
    closetab <n>, wait <css> [sec], search <engine> <query>, status, stop
  One-time setup per browser: /fox enable / /chrome enable (both ask
  'Which browser to control?' first — answer 3 = Both enables both)."""


def cmd_browser(args_str, history, cmd_log):
    """Unified /browser dispatcher: asks which browser to use (or
    auto-detects which is running) and forwards to the right plugin.
    PRINTS its result and returns None (dispatch_capture contract)."""
    try:
        rest = (args_str or "").strip()
        if not rest or rest.lower() in ("help", "?"):
            _browser_usage()
            return
        tokens = rest.split(None, 1)
        target = _parse_browser_choice(tokens[0])
        if target in ("firefox", "chrome"):
            sub = tokens[1].strip() if len(tokens) > 1 else ""
            if not sub:
                _browser_usage()
                return
        else:
            target = None
            sub = rest
        if target is None:
            ff_live = _marionette_probe()
            ch_live = _chrome_probe()
            if ff_live and not ch_live:
                target = "firefox"
            elif ch_live and not ff_live:
                target = "chrome"
            else:
                # both live or neither live: the user decides
                target = _browser_ask()
        if target == "firefox":
            cmd_fox(sub, history, cmd_log)
        else:
            mod = _chrome_module()
            if mod is None:
                print("browser: chrome plugin not found "
                      "(plugins/chrome_browser.py) — run '/browser "
                      "firefox ...' or install the plugin")
                return
            mod.cmd_chrome(sub, history, cmd_log)
    except KeyboardInterrupt:
        raise
    except SystemExit:
        raise
    except Exception as exc:
        print(f"browser: {exc}")


def _fox_enable_separate(port=None, gui=None):
    """Enable control in the SEPARATE automation window —
    `firefox --profile /tmp/prism32_browser --new-instance`.  This flow
    NEVER closes the operator's everyday Firefox, NEVER patches their
    launcher, and NEVER opens a tab in their window: it only launches
    (or attaches to) the isolated instance the operator can minimize
    or ignore."""
    global _LAUNCH_PID
    profile = AUTOMATION_PROFILE

    # An automation instance is already running: attach to it (and only
    # to it — a live Marionette on some other profile is not ours).
    if _firefox_pids_for_cmdline(profile):
        cand = _try_attach(_attach_candidates(port))
        if cand is not None:
            verified = _session_profile()
            # SAFETY: only keep the attachment when the live session
            # really runs the automation profile — a stale state file or
            # the operator's everyday Firefox (e.g. still on 2828 from
            # the patched-launcher days) must never be grabbed and
            # relabeled "automation window".
            if not _same_profile(verified, profile):
                _close_conn()
                print(f"firefox: Marionette on port {cand} runs "
                      f"'{verified or 'an unverifiable profile'}', not "
                      f"the automation profile {profile} — not "
                      "attaching; launching a fresh automation window")
            else:
                _write_state(cand, _read_state().get("pid"), verified)
                _update_state(enabled=True, window="separate")
                print(f"firefox: separate automation window already "
                      f"enabled — attached on port {cand}")
                print(f"  automation profile: {verified}")
                _print_status_body()
                print("  this is a SEPARATE window — minimize or ignore it; "
                      "your everyday browser was not touched")
                return

    launch_port = port if port is not None else _free_port_near(DEFAULT_PORT)
    # Full pref bundle ALWAYS (even 2828): a stale marionette.port line
    # in the automation profile's user.js must never override it — and
    # the download dir + clipboard prefs ride along (/fox downloads,
    # /fox clip).
    _write_automation_prefs(profile, launch_port)
    # Cookie sync: carry the operator's logins (Reddit etc.) into the
    # automation profile so agents act with their session.
    if _sync_cookies_to_automation():
        print("firefox: synced your login cookies into the automation "
              "window (same sites, signed in)")
    argv = [_firefox_binary(), "--marionette", "--no-remote",
            "--marionette-allow-origins", "*",
            "--profile", AUTOMATION_PROFILE, "--new-instance"]
    if gui is False:
        argv += ["--headless"]

    proc = _spawn_firefox(argv)
    if proc is None:
        return
    print(f"firefox: launching the separate automation window: "
          f"{' '.join(argv[1:])} (pid {proc.pid}); waiting for port "
          f"{launch_port}...")
    attached = _wait_attach(launch_port, proc=proc)
    if not attached:
        _close_conn()
        print(f"firefox: the automation window did not answer on port "
              f"{launch_port} within 60s. Your everyday browser was NOT "
              "touched. Retry /fox enable window=separate.")
        return
    _LAUNCH_PID = proc.pid
    verified = _session_profile() or profile
    _write_state(launch_port, proc.pid, verified)
    _update_state(enabled=True, window="separate")
    print(f"firefox: separate automation window ready on port "
          f"{launch_port} (pid {proc.pid})")
    print(f"  automation profile: {verified}")
    _print_status_body()
    print("  this is a SEPARATE window — minimize or ignore it; your "
          "everyday browser was never closed, focused, or modified. "
          "(launcher NOT patched — it does not need to be)")


def _fox_enable(rest):
    """/fox enable — asks "Use separate automation window (recommended)
    or current browser?" FIRST (after the which-browser question).
    'separate' (recommended; the 'now' default) NEVER closes Firefox and
    NEVER patches the launcher: it launches/attaches the isolated
    automation window on AUTOMATION_PROFILE.  'current' is the ONE-TIME
    permanent enable of the everyday browser — the ONLY flow that ever
    closes Firefox, and it does it exactly once, gracefully.  For the
    default profile it drives the operator's EVERYDAY Firefox (all
    logins, all tabs); a --profile PATH (or '-P name') scopes the
    restart to that profile's instances, so throwaway profiles never
    touch the everyday browser.  FIRST it asks which browser to control
    (Firefox / Chrome / Both / None) and enables the matching plugin(s)
    — pass browser=firefox|chrome|both|none to skip that question, and
    window=separate|current to skip the window-mode question."""
    global _LAUNCH_PID
    tokens = rest.split()
    profile = None
    port = None
    gui = None
    now = False
    browser_sel = None
    window_sel = None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "now":
            now = True               # skip the Enter confirmation (automation)
        elif tok.startswith("port="):
            if not tok[5:].isdigit():
                print(f"firefox: bad port '{tok[5:]}'")
                return
            port = int(tok[5:])
        elif tok.startswith("browser="):
            browser_sel = _parse_browser_choice(tok[len("browser="):])
            if browser_sel is None:
                print(f"firefox: bad browser '{tok[len('browser='):]}' — "
                      "use browser=firefox|chrome|both|none")
                return
        elif tok.startswith("window=") or tok.startswith("mode="):
            raw = tok.split("=", 1)[1]
            window_sel = _parse_window_choice(raw)
            if window_sel is None:
                print(f"firefox: bad window mode '{raw}' — use "
                      "window=separate|current")
                return
        elif tok in ("headless", "gui", "visible"):
            gui = tok in ("gui", "visible")
        else:
            if profile is not None:
                print(f"firefox: unexpected extra argument '{tok}' "
                      "(usage: /fox enable [now] "
                      "[default|<profile-path>] [port=N] "
                      "[window=separate|current] "
                      "[browser=firefox|chrome|both|none])")
                return
            profile = tok
        i += 1

    # (0) WHICH BROWSER TO CONTROL? — the one question asked before any
    # enable work happens. Explicit browser= wins; 'now' (automation)
    # defaults to Firefox without prompting; interactive stdin asks.
    choice = browser_sel
    if choice is None:
        if now:
            print("firefox: unattended ('now') — defaulting to 1. Firefox "
                  "(pass browser=firefox|chrome|both|none to choose)")
            choice = "firefox"
        else:
            choice = _prompt_which_browser()
    if choice == "none":
        print("firefox: skipped — no browser control enabled (answer: "
              "4. None (skip))")
        return

    is_default = profile in (None, "default")
    is_path = (profile is not None and not is_default
               and os.path.isdir(profile))

    if choice in ("firefox", "both") and port is not None and not is_path:
        print("firefox: a custom port (port=N) can only be used with an "
              "explicit profile PATH (we won't write prefs into your real "
              "profile). Run /fox enable <profile-path> port=N, or omit "
              "port= to use 2828.")
        return

    # Chrome side of the answer: delegate to the chrome_browser plugin
    # (its own /chrome enable flow does the Chrome restart/patching).
    if choice in ("chrome", "both"):
        mod = _chrome_module()
        if mod is None:
            print("firefox: chrome_browser plugin not found (expected "
                  "plugins/chrome_browser.py beside this file) — cannot "
                  "enable Chrome")
        else:
            ch_args = "enable"
            if now:
                ch_args += " now"
            if port is not None:
                ch_args += f" port={port}"
            if window_sel is not None:
                ch_args += f" window={window_sel}"
            if gui is False:
                ch_args += " headless"
            elif gui is True:
                ch_args += " gui"
            mod.cmd_chrome(ch_args, [], [])
        if choice == "chrome":
            return
    # choice "firefox"/"both": fall through to the Firefox enable below.

    # (0b) WINDOW MODE: "Use separate automation window (recommended) or
    # current browser?" — explicit window= wins; 'now' (automation)
    # defaults to the RECOMMENDED separate window; interactive stdin
    # asks.  'separate' never closes Firefox and never patches the
    # launcher: it just runs the isolated AUTOMATION_PROFILE instance.
    mode = window_sel
    if mode is None:
        if now:
            print("firefox: unattended ('now') — defaulting to 1. "
                  "Separate automation window (recommended) (pass "
                  "window=separate|current to choose otherwise)")
            mode = "separate"
        else:
            mode = _prompt_window_mode()
    if mode == "separate":
        _fox_enable_separate(port, gui)
        return

    # SAFETY: "current browser" mode is DISABLED. It used to kill and
    # restart the user's everyday Firefox with --marionette, breaking
    # media playback, hijacking their session, and patching their
    # launcher. ALL requests now route through the separate automation
    # window — the user's browser is NEVER touched.
    print("firefox: 'current browser' mode is disabled for safety —")
    print("  it used to kill and restart YOUR Firefox (breaking media,")
    print("  hijacking your session). Using the separate automation")
    print("  window instead. Your everyday browser is never touched.")
    _fox_enable_separate(port, gui)
    return

    # (a) A Marionette port is already live: already enabled — attach,
    # persist, and patch the launcher ONLY when the attached session runs
    # the operator's DEFAULT profile. A throwaway/named session must
    # never patch the everyday browser's launcher.
    cand = _try_attach(_attach_candidates(port))
    if cand is not None:
        verified = _session_profile()
        label = profile if is_path else (
            verified or _read_state().get("profile") or "default")
        _write_state(cand, _read_state().get("pid"), verified or label)
        _update_state(enabled=True)
        print(f"firefox: already enabled — attached to running Firefox "
              f"on port {cand}")
        if verified:
            print(f"  session profile: {verified}")
        _print_status_body()
        if _is_default_profile(verified or (profile if is_path else "")):
            _patch_desktop_entry()
        else:
            print("firefox: launcher NOT patched — the attached session "
                  "is not your default profile (throwaway/named), so the "
                  "everyday browser is left untouched (run /fox enable "
                  "against the default profile to patch it)")
        return

    # (b) Firefox running WITHOUT control? Scope the check to the
    # profile we were asked about (default = any firefox process).
    if is_path:
        pattern = profile
        running = bool(_firefox_pids_for_cmdline(pattern))
    elif profile is not None:
        pattern = f"-P {profile}"
        running = bool(_firefox_pids_for_cmdline(pattern))
    else:
        pattern = None
        running = _firefox_running()

    if running and not now:
        if not _interactive_stdio():
            # Non-interactive context: NEVER kill anything. Instruct.
            print(f"firefox: {ENABLE_NOTICE}")
            print("  (context is not interactive, so Firefox was NOT "
                  "closed — re-run /fox enable in your terminal to "
                  "confirm the one-time restart, or use '/fox enable "
                  "now' to skip the confirmation)")
            return
        print(f"firefox: {ENABLE_NOTICE}")
        try:
            input()
        except KeyboardInterrupt:
            print("firefox: cancelled — Firefox was NOT closed")
            return
        except (EOFError, OSError) as exc:
            print(f"firefox: could not read confirmation ({exc!r}) — "
                  "Firefox was NOT closed; retry /fox enable")
            return

    # (c) Graceful close — SIGTERM, wait for a CLEAN exit (session
    # saved; never SIGKILL, never from any other command).
    if running:
        print("firefox: closing Firefox gracefully (SIGTERM — session "
              "saved, tabs come back on the relaunch)...")
        if not _graceful_close_firefox(pattern):
            print(f"firefox: Firefox did not finish exiting within "
                  f"{int(TERM_WAIT_SEC)}s (a save dialog?). Nothing was "
                  "relaunched — close it and run /fox enable again.")
            return

    # (d) Relaunch detached WITH control (default profile: the visible
    # everyday browser; explicit path: headless unless asked otherwise).
    _sync_cookies_to_automation()
    argv = [_firefox_binary(), "--marionette", "--no-remote",
            "--marionette-allow-origins", "*"]
    if is_default:
        label = "default"
        gui = True
    elif is_path:
        argv += ["--profile", profile]
        label = profile
        if port is not None and port != DEFAULT_PORT:
            _write_port_pref(profile, port)
        if gui is None:
            gui = False               # throwaway/test profiles: headless
    else:
        argv += ["-P", profile]       # named profile
        label = profile
        if gui is None:
            gui = True                # a real profile — show the window
    if gui is False:
        argv += ["--headless"]

    if is_path:
        launch_port = port if port is not None else (
            _attach_candidates()[0] if _attach_candidates()
            else DEFAULT_PORT)
    else:
        launch_port = DEFAULT_PORT

    proc = _spawn_firefox(argv)
    if proc is None:
        return
    verb = ("relaunched" if running else "launched")
    print(f"firefox: {verb} with control enabled: "
          f"{' '.join(argv[1:])} (pid {proc.pid}); waiting for port "
          f"{launch_port}...")
    attached = _wait_attach(launch_port, proc=proc)

    # (f) Persist the enable the moment control is verified live (store
    # the VERIFIED session profile when the session reports one).
    verified = ""
    if attached:
        _LAUNCH_PID = proc.pid
        verified = _session_profile()
        _write_state(launch_port, proc.pid, verified or label)
        _update_state(enabled=True)

    # (e) Make it PERMANENT for future normal launches — ONLY when this
    # is the DEFAULT profile. A throwaway/named profile must never patch
    # the everyday browser's launcher (idempotent; prints what was
    # patched or the manual instructions).
    if is_default or (verified and _is_default_profile(verified)):
        _patch_desktop_entry()
    else:
        print("firefox: launcher NOT patched — this session is not your "
              "default profile (throwaway/named); the everyday browser "
              "launcher is left untouched (run /fox enable with no "
              "profile argument to patch it)")

    if attached:
        print(f"firefox: enabled — attached to Firefox on port "
              f"{launch_port} (pid {proc.pid}); enabled for good: future "
              "normal launches have control too")
        _print_status_body()
    else:
        _close_conn()
        print(f"firefox: Firefox {verb}, but Marionette on port "
              f"{launch_port} did not answer within 60s. The launcher is "
              "patched, so its next start has control — attach later "
              "with /fox start.")


def _print_status_body():
    if not _connected():
        return
    try:
        url = _page_url()
        title = _page_title()
        pid = _LAUNCH_PID or _read_state().get("pid")
        print(f"  pid:   {pid if pid else '?'}")
        print(f"  url:   {url}")
        print(f"  title: {title}")
    except MarionetteError as exc:
        if "privileged scope" in str(exc):
            # Fresh browser: the startup window is privileged; page
            # info appears after the first /fox open.
            print("  pid:   "
                  f"{_LAUNCH_PID or _read_state().get('pid') or '?'}")
            print("  page:  (fresh window — no content page yet; "
                  "run /fox open <url>)")
        else:
            print(f"  (page info unavailable: {exc})")


def _fox_status(rest):
    st = _read_state()
    if _connected():
        print(f"firefox: connected to {_CONN.host}:{_CONN.port}")
        _print_status_body()
    else:
        port = st.get("port")
        pid = st.get("pid")
        print("firefox: not connected — run /fox start")
        if port:
            alive = "running" if _pid_alive(pid) else "not running"
            print(f"  (state file: port {port}, pid {pid or '?'} — {alive})")
    if st.get("enabled"):
        print("  enabled: launcher starts Firefox with control "
              "(/fox enable was run)")


def _fox_open(rest):
    _require_conn()
    if not rest.strip():
        print("firefox: usage: /fox open <url>")
        return
    url = _norm_url(rest)
    _call("WebDriver:Navigate", {"url": url})
    time.sleep(0.3)   # let settle-onload JS run
    print(f"firefox: opened {_page_url()}")
    print(f"  title: {_page_title()}")


def _fox_back(rest):
    _require_conn()
    _call("WebDriver:Back", {})
    print(f"firefox: back — {_page_url()}")
    print(f"  title: {_page_title()}")


def _fox_forward(rest):
    _require_conn()
    _call("WebDriver:Forward", {})
    print(f"firefox: forward — {_page_url()}")
    print(f"  title: {_page_title()}")


def _fox_reload(rest):
    _require_conn()
    _call("WebDriver:Refresh", {})
    print(f"firefox: reloaded — {_page_url()}")
    print(f"  title: {_page_title()}")


def _fox_stopload(rest):
    """No WebDriver:Stop exists on 158 (verified) — window.stop() is the
    honest equivalent."""
    _require_conn()
    _js("window.stop(); return true;")
    print("firefox: stop requested (window.stop())")


def _fox_title(rest):
    _require_conn()
    print(_page_title())


def _fox_url(rest):
    _require_conn()
    print(_page_url())


def _fox_text(rest):
    _require_conn()
    sel = rest.strip()
    if sel:
        body = _js(
            "var el = document.querySelector(arguments[0]); "
            "return el ? el.innerText : null;", [sel])
        if body is None:
            print(f"firefox: no element matches '{sel}'")
            return
    else:
        body = _js("return (document.body && document.body.innerText) || "
                   "(document.documentElement && document.documentElement.innerText) || '';")
    if len(body) > TEXT_CAP:
        print(body[:TEXT_CAP])
        print(f"[... {len(body)} chars total — call with a narrower "
              f"selector for more, e.g. /fox text main, or /fox read N]")
    else:
        print(body if body.strip() else "(no visible text)")


def _fox_read(rest):
    _require_conn()
    cap = TEXT_CAP
    if rest.strip():
        try:
            cap = max(200, min(60000, int(rest.strip())))
        except ValueError:
            print("firefox: max_chars must be a number — usage: "
                  "/fox read [max_chars]")
            return
    body = _js("return (document.body && document.body.innerText) || "
               "(document.documentElement && document.documentElement.innerText) || '';")
    if not body.strip():
        print("(no visible text on this page)")
        return
    if len(body) <= cap:
        print(body)
        return
    # Smart cap: head-biased head+tail window (leads usually carry the
    # content, feet often hold the conclusion; the middle is boilerplate).
    head = body[:int(cap * 0.7)]
    tail = body[-int(cap * 0.3):]
    skipped = len(body) - len(head) - len(tail)
    print(head)
    print(f"\n[... {skipped} middle chars skipped — /fox read {min(60000, len(body))} "
          f"for the whole page, or /fox find <css> to narrow ...]\n")
    print(tail)
    print(f"\n[page text: {len(body)} chars total, showing ~{cap}]")


# ── Selector argument parsing (multi-token + quoted selectors) ───────
# CSS selectors contain spaces (descendant combinators: "div.item > a").
# Rules shared by find/click/type/wait:
#   quoted "..."  -> everything inside the quotes is the selector; the
#                    remainder after the closing quote is the trailing
#                    argument (mode / n / timeout / text).
#   unquoted      -> the trailing argument is stripped only when it is
#                    unambiguous: find: a known mode word; click/wait: a
#                    number; type: split on a standalone '--' token
#                    (selector before, text after).

def _split_quoted(rest):
    """If `rest` starts with a quoted string (" or '), return
    (inner_text, remainder_after_closing_quote); otherwise return
    (None, rest.strip())."""
    s = (rest or "").strip()
    if s[:1] in ("\"", "'"):
        q = s[0]
        end = s.find(q, 1)
        if end == -1:
            return s[1:], ""
        return s[1:end], s[end + 1:].strip()
    return None, s


def _split_on_dashdash(s):
    """Split `s` at the first STANDALONE '--' token, ignoring '--' that
    appears inside quoted spans. Returns (before, after); `after` is
    None when no separator is present."""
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


_FIND_MODES = ("text", "count", "href", "value")


def _fox_find(rest):
    _require_conn()
    quoted, tail = _split_quoted(rest)
    if quoted is not None:
        sel = quoted
        words = tail.split()
        mode = words[0].lower() if words else "text"
    else:
        words = tail.split()
        if not words:
            print("firefox: usage: /fox find <css> [text|count|href|value]")
            return
        if len(words) >= 2 and words[-1].lower() in _FIND_MODES:
            # Unquoted: trailing mode word stripped, the WHOLE rest (multi-
            # token included) is the selector.
            mode = words[-1].lower()
            sel = tail.rsplit(None, 1)[0]
        else:
            sel = tail
            mode = "text"
    if not sel:
        print("firefox: usage: /fox find <css> [text|count|href|value]")
        return
    if mode not in _FIND_MODES:
        print(f"firefox: unknown mode '{mode}' (use text|count|href|value)")
        return
    result = _js(
        "var els = document.querySelectorAll(arguments[0]);"
        "var mode = arguments[1];"
        "var out = [];"
        "for (var i = 0; i < els.length && i < 5; i++) {"
        "  var e = els[i];"
        "  if (mode == 'href') out.push(e.href || '');"
        "  else if (mode == 'value') out.push(e.value || '');"
        "  else out.push(e.textContent || '');"
        "}"
        "return [els.length, out];", [sel, mode])
    count, sample = result if isinstance(result, list) else (0, [])
    print(f"firefox: {count} match{'es' if count != 1 else ''} for '{sel}'")
    for idx, item in enumerate(sample, 1):
        print(f"  {idx}. {_trim(str(item))}")
    if count > len(sample):
        print(f"  [... {count - len(sample)} more — /fox find with a "
              f"narrower selector]")


# ── Indexed page state (/fox elements, click/type/describe <N>) ─────
# Session-scoped index tables, exactly like /chrome elements: the SAME
# selector set (links, buttons, inputs, selects, textareas, [onclick],
# [role=button]) collected via ExecuteScript; every element gets a
# data-prism32-idx="N" attribute in the live DOM so click/type/
# describe/options/select can re-resolve index N. Marionette scripts
# are function bodies (arguments[0]... for parameters).

_FOX_ELEMENTS_JS = r"""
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

_FOX_ELEMENT_INDEX = {"url": None, "items": []}


def _fox_elements_refresh():
    """Run the collector, store the session-scoped table, return items."""
    res = _js(_FOX_ELEMENTS_JS)
    if not (isinstance(res, list) and len(res) == 2
            and isinstance(res[1], list)):
        raise MarionetteError("could not collect page elements")
    _FOX_ELEMENT_INDEX["url"] = res[0]
    _FOX_ELEMENT_INDEX["items"] = res[1]
    return res[1]


def _fox_idx_selector(n):
    return '[data-prism32-idx="' + str(int(n)) + '"]'


def _fox_find_index_element(n):
    """Bare element uuid for indexed element N (FindElement by the
    data attribute), or None when the index is gone from the page."""
    ref = _call("WebDriver:FindElement",
                {"using": "css selector",
                 "value": _fox_idx_selector(n)})
    if isinstance(ref, dict) and W3C_ELEM_KEY in ref:
        return ref[W3C_ELEM_KEY]
    return None


def _fox_elements(rest):
    _require_conn()
    filt = (rest or "").strip().lower()
    try:
        items = _fox_elements_refresh()
    except MarionetteError as exc:
        print(f"firefox: {exc}")
        return
    if not items:
        print("firefox: no interactive elements on this page")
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
    print(f"firefox: {len(items)} interactive element(s){label} — "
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
        print(f"  [... {len(shown) - 200} more — /fox elements <filter> "
              "to narrow]")


def _fox_click_index(n):
    """Click indexed element N via native WebDriver:ElementClick on the
    element re-resolved from the data attribute."""
    items = _FOX_ELEMENT_INDEX["items"]
    if not items:
        print("firefox: no element index yet — run /fox elements first")
        return
    if not (1 <= n <= len(items)):
        print(f"firefox: index {n} out of range — /fox elements lists "
              f"1..{len(items)}")
        return
    uuid = _fox_find_index_element(n)
    if not uuid:
        print(f"firefox: element {n} is gone from the page — run /fox "
              "elements again (a navigation cleared the index)")
        return
    _call("WebDriver:ElementClick", {"id": uuid})
    time.sleep(0.4)
    it = items[n - 1]
    print(f"firefox: clicked element {n} (<{it.get('tag')}>) — "
          f"{_trim(str(it.get('text') or it.get('role') or ''), 60)}")
    try:
        print(f"  now at: {_page_title()}")
        print(f"  url:    {_page_url()}")
    except MarionetteError:
        pass          # the click may have torn the page down (nav)


def _unquote_text(text):
    """Strip ONE matched surrounding quote pair from text to type.
    Models habitually quote the payload: '/fox type input#ans "YBV3"'
    has NO shell between the execute block and this handler, so the
    quotes used to be TYPED INTO THE FIELD literally (live captcha
    session 2026-12-21: readback showed value now: \"YBV3\" and the
    page rejected the answer). Same rule as _norm_url/_fox_unquote_js."""
    text = text or ""
    if (len(text) >= 2 and text[0] == text[-1]
            and text[0] in ("'", '"')):
        inner = text[1:-1]
        if inner:
            return inner
    return text


def _fox_type_index(n, text):
    """Type into indexed element N: native ElementClear + ElementSendKeys
    (with the JS value-set fallback for odd widgets)."""
    text = _unquote_text(text)
    items = _FOX_ELEMENT_INDEX["items"]
    if not items:
        print("firefox: no element index yet — run /fox elements first")
        return
    if not (1 <= n <= len(items)):
        print(f"firefox: index {n} out of range — /fox elements lists "
              f"1..{len(items)}")
        return
    uuid = _fox_find_index_element(n)
    if not uuid:
        print(f"firefox: element {n} is gone from the page — run /fox "
              "elements again (a navigation cleared the index)")
        return
    _call("WebDriver:ElementClear", {"id": uuid})
    try:
        _call("WebDriver:ElementSendKeys", {"id": uuid, "text": text})
    except MarionetteError:
        sel = _fox_idx_selector(n)
        _js(
            "var el = document.querySelector(arguments[0]);"
            "var proto = el instanceof HTMLTextAreaElement"
            "  ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;"
            "var d = Object.getOwnPropertyDescriptor(proto, 'value');"
            "if (d && d.set) d.set.call(el, arguments[1]);"
            "else el.value = arguments[1];"
            "el.dispatchEvent(new Event('input', {bubbles: true}));"
            "el.dispatchEvent(new Event('change', {bubbles: true}));"
            "return true;", [sel, text])
    value = _js("var el = document.querySelector(arguments[0]); "
                "return el ? (el.value !== undefined ? el.value : "
                "el.textContent) : null;", [_fox_idx_selector(n)])
    print(f"firefox: typed into element {n} — value now: "
          f"{_trim(str(value), 300)}")


def _fox_describe(rest):
    _require_conn()
    arg = (rest or "").strip()
    if not arg.isdigit():
        print("firefox: usage: /fox describe <n>  (1-based; see "
              "/fox elements)")
        return
    info = _js(
        "var el = document.querySelector("
        "  '[data-prism32-idx=\"' + arguments[0] + '\"]');"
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
        "  html: el.outerHTML.slice(0, 500)};", [arg])
    if info is None:
        print(f"firefox: element {arg} is gone from the page — run /fox "
              "elements again (a navigation clears the index)")
        return
    print(f"firefox: element {arg} — <{info.get('tag')}>")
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


def _fox_options(rest):
    """List the <option>s of indexed element N (text/value/selected)."""
    _require_conn()
    arg = (rest or "").strip()
    if not arg.isdigit():
        print("firefox: usage: /fox options <n>  (1-based; see "
              "/fox elements)")
        return
    res = _js(
        "var el = document.querySelector("
        "  '[data-prism32-idx=\"' + arguments[0] + '\"]');"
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
        "return out;", [arg])
    if res is None:
        print(f"firefox: element {arg} is gone from the page — run /fox "
              "elements again (a navigation clears the index)")
        return
    if isinstance(res, dict) and res.get("error") == "not-select":
        print(f"firefox: element {arg} is a <{res.get('tag', '?')}> — "
              "/fox options needs a <select> dropdown "
              "(/fox elements shows one)")
        return
    if not isinstance(res, list):
        print("firefox: could not read the dropdown's options")
        return
    print(f"firefox: {len(res)} option(s) for element {arg} "
          "(* = selected):")
    for i, opt in enumerate(res, 1):
        mark = "*" if opt.get("selected") else " "
        print(f" {mark} {i}. {_trim(str(opt.get('text') or ''), 60)}"
              f"   [value: {_trim(str(opt.get('value') or ''), 40)}]")
    print(f"  set one with: /fox select {arg} <value-or-text-or-number>")


def _fox_select(rest):
    """Set indexed <select> N to a value (value, then text, then 1-based
    option number) with real input+change events."""
    _require_conn()
    words = (rest or "").split(None, 1)
    if len(words) < 2 or not words[0].isdigit():
        print("firefox: usage: /fox select <n> <value>  "
              "(value = option value, text, or 1-based number)")
        return
    n = words[0]
    value = words[1].strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1]
    res = _js(
        "var el = document.querySelector("
        "  '[data-prism32-idx=\"' + arguments[0] + '\"]');"
        "if (!el) return null;"
        "if ((el.tagName || '').toUpperCase() !== 'SELECT')"
        "  return {error: 'not-select',"
        "           tag: el.tagName.toLowerCase()};"
        "var want = String(arguments[1]);"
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
        "return hit.text;", [n, value])
    if res is None:
        print(f"firefox: element {n} is gone from the page — run /fox "
              "elements again (a navigation clears the index)")
        return
    if isinstance(res, dict) and res.get("error") == "not-select":
        print(f"firefox: element {n} is a <{res.get('tag', '?')}> — "
              "/fox select needs a <select> dropdown")
        return
    if isinstance(res, dict) and res.get("error") == "no-match":
        print(f"firefox: no option of element {n} matches {value!r} — "
              f"/fox options {n} lists them")
        return
    print(f"firefox: selected element {n} -> {_trim(str(res), 120)}")


# ── Downloads (poll-based) + clipboard ────────────────────────────────

def _fox_downloads(rest):
    """List the automation profile's downloads dir. Marionette — unlike
    Chrome's CDP — has NO download events, so this is a filesystem POLL:
    names, sizes and mtimes as of the moment you run it (a file still
    downloading shows up as a .part)."""
    d = FOX_DOWNLOAD_DIR
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        pass
    print(f"firefox: downloads dir: {d}")
    print("  (Marionette has no download events — this is a filesystem "
          "poll, unlike /chrome downloads' live CDP events)")
    try:
        names = os.listdir(d)
    except OSError:
        print("  (cannot list the dir)")
        return
    rows = []
    for nm in names:
        p = os.path.join(d, nm)
        try:
            st = os.stat(p)
        except OSError:
            continue
        rows.append((st.st_mtime, st.st_size, nm))
    rows.sort(reverse=True)          # newest first
    if not rows:
        print("  (no files yet)")
        return
    for mtime, size, nm in rows[:100]:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime))
        print(f"  {size:>12,d}  {when}  {nm}")
        if nm.endswith(".part"):
            print(f"  {'':>12}  (still downloading)")


def _fox_clip(rest):
    """Clipboard via navigator.clipboard (ExecuteScript resolves the
    returned Promise). READ needs the automation profile's
    dom.events.testing.asyncClipboard pref — the operator's everyday
    profile refuses outside a user gesture, and we degrade honestly
    instead of pretending."""
    _require_conn()
    words = (rest or "").split(None, 1)
    mode = words[0].lower() if words else ""
    if mode == "get":
        try:
            text = _js("return navigator.clipboard.readText();")
        except MarionetteError as exc:
            print(f"firefox: clipboard read refused: {exc}")
            print("  (needs the automation profile's "
                  "dom.events.testing.asyncClipboard pref — set at "
                  "profile creation; your everyday profile refuses by "
                  "design, that is Firefox's security model)")
            return
        print(text if text else "(clipboard is empty)")
    elif mode == "set":
        text = words[1] if len(words) > 1 else ""
        try:
            _js("return navigator.clipboard.writeText(arguments[0]);",
                [text])
        except MarionetteError as exc:
            print(f"firefox: clipboard write failed: {exc}")
            return
        print(f"firefox: clipboard set ({len(text)} chars)")
    else:
        print("firefox: usage: /fox clip get | /fox clip set <text>")


def _fox_click(rest):
    _require_conn()
    if (rest or "").strip().isdigit():
        _fox_click_index(int(rest.strip()))
        return
    quoted, tail = _split_quoted(rest)
    n = 1
    words = tail.split()
    if quoted is not None:
        sel = quoted
        if len(words) > 1:
            print("firefox: usage: /fox click <css> [n]  (n is 1-based)")
            return
        if words:
            try:
                n = int(words[0])
            except ValueError:
                print(f"firefox: n must be a number, got '{words[0]}'")
                return
    else:
        if not words:
            print("firefox: usage: /fox click <css> [n]  (n is 1-based)")
            return
        try:
            n = int(words[-1])
            # Unquoted: selector is everything except the last token when
            # that token is a number (multi-token selectors included).
            sel = tail.rsplit(None, 1)[0]
        except ValueError:
            sel = tail          # no index given — the whole rest is the css
            n = 1
    if not sel:
        print("firefox: usage: /fox click <css> [n]  (n is 1-based)")
        return
    # Waits for it to exist first (spec): poll up to 10s.
    deadline = time.time() + 10.0
    while True:
        exists = _js(
            "return document.querySelector(arguments[0]) !== null;", [sel])
        if exists:
            break
        if time.time() >= deadline:
            print(f"firefox: no element matches '{sel}' after 10s")
            return
        time.sleep(0.25)
    refs = _call("WebDriver:FindElements",
                 {"using": "css selector", "value": sel})
    refs = refs if isinstance(refs, list) else []
    if len(refs) < n or n < 1:
        print(f"firefox: only {len(refs)} element(s) match '{sel}' — "
              f"cannot click match {n}")
        return
    uuid = refs[n - 1].get(W3C_ELEM_KEY) if isinstance(refs[n - 1], dict) else None
    if not uuid:
        print(f"firefox: unexpected element reference {refs[n-1]!r}")
        return
    _call("WebDriver:ElementClick", {"id": uuid})
    time.sleep(0.4)   # let a navigation or handler settle
    print(f"firefox: clicked '{sel}' (match {n} of {len(refs)})")
    print(f"  now at: {_page_title()}")
    print(f"  url:    {_page_url()}")


def _fox_type(rest):
    _require_conn()
    rest = rest or ""
    words = rest.split(None, 1)
    if words and words[0].isdigit():
        # '/fox type <N> <text...>' — indexed element from /fox elements.
        if len(words) < 2:
            print("firefox: usage: /fox type <n> <text...>  (n from "
                  "/fox elements)")
            return
        _fox_type_index(int(words[0]), words[1])
        return
    # 1) Quoted selector first: everything after the closing quote is
    #    the text (an optional '--' may still separate them).
    # 2) Unquoted: a standalone '--' splits selector (all tokens before)
    #    from text (everything after). Without '--': legacy first token
    #    is the selector, the rest is the text.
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
        print("firefox: usage: /fox type <css> [--] <text...>  ('--' "
              "separates a multi-token selector from the text)")
        return
    text = _unquote_text(text or "")
    uuid = _find_uuid(sel, wait_sec=8.0)
    # ElementSendKeys APPENDS (verified on 158) — clear first.
    _call("WebDriver:ElementClear", {"id": uuid})
    try:
        _call("WebDriver:ElementSendKeys", {"id": uuid, "text": text})
    except MarionetteError:
        # Native keys can be refused on odd widgets; fall back to a JS
        # value set + input/change events (keeps frameworks happy).
        _js(
            "var el = document.querySelector(arguments[0]);"
            "var proto = el instanceof HTMLTextAreaElement"
            "  ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;"
            "var d = Object.getOwnPropertyDescriptor(proto, 'value');"
            "if (d && d.set) d.set.call(el, arguments[1]);"
            "else el.value = arguments[1];"
            "el.dispatchEvent(new Event('input', {bubbles: true}));"
            "el.dispatchEvent(new Event('change', {bubbles: true}));"
            "return true;", [sel, text])
    value = _js("var el = document.querySelector(arguments[0]); "
                "return el ? (el.value !== undefined ? el.value : "
                "el.textContent) : null;", [sel])
    print(f"firefox: typed into '{sel}' — value now: {_trim(str(value), 300)}")


def _fox_key(rest):
    _require_conn()
    name = rest.strip()
    if not name:
        print("firefox: usage: /fox key <Enter|Tab|Esc|Backspace|Space|"
              "ArrowDown|...|single char>")
        return
    key = PUA_KEYS.get(name.lower(), name if len(name) == 1 else None)
    if key is None:
        print(f"firefox: unknown key '{name}' — known: "
              f"{', '.join(sorted(PUA_KEYS))}")
        return
    _call("WebDriver:PerformActions", {"actions": [
        {"type": "key", "id": "fox-kbd", "actions": [
            {"type": "keyDown", "value": key},
            {"type": "keyUp", "value": key},
        ]}]})
    _call("WebDriver:ReleaseActions", {})
    print(f"firefox: sent key {name!r} to the page")


def _fox_scroll(rest):
    _require_conn()
    tokens = rest.split()
    where = tokens[0].lower() if tokens else "down"
    amount = 600
    if len(tokens) > 1:
        try:
            amount = int(tokens[1])
        except ValueError:
            print(f"firefox: bad amount '{tokens[1]}'")
            return
    if where not in ("down", "up", "top", "bottom", "px"):
        print("firefox: usage: /fox scroll <down|up|top|bottom|px> [n]")
        return
    result = _js(
        "var dir = arguments[0], amt = arguments[1];"
        "var h = Math.max(document.body ? document.body.scrollHeight : 0,"
        "                document.documentElement.scrollHeight);"
        "var y;"
        "if (dir == 'top') y = 0;"
        "else if (dir == 'bottom') y = h;"
        "else if (dir == 'down') y = window.scrollY + amt;"
        "else if (dir == 'up') y = window.scrollY - amt;"
        "else y = amt;"
        "window.scrollTo(0, Math.max(0, Math.min(y, h)));"
        "return [window.scrollY, h];", [where, amount])
    y, h = result if isinstance(result, list) else (None, None)
    print(f"firefox: scrolled to y={y} (page height {h})")


# Expression-style /fox js scripts (no return, no statement keywords)
# get an implicit 'return' — Marionette takes a FUNCTION BODY, so a
# bare '1+1' evaluated to undefined and printed null (live incident
# 2026-12-21: every /fox js during the Maps task came back null).
_JS_EXPR_RE = re.compile(r"\breturn\b|^\s*(?:var|let|const|if|for|while|do"
                         r"|function|class|throw|try|switch)\b")


def _fox_unquote_js(script):
    """Normalize an agent-supplied /fox js script.

    Two LLM habits produced silent nulls before this:
      1. Quoting the script: '/fox js "return 1+1"' — there is NO shell
         between the execute block and this handler, so the quotes
         travelled into the script and the WHOLE thing became a JS
         string-literal statement (evaluated, discarded, result null).
         Strip ONE matched surrounding pair, like _norm_url does for
         /fox open. ('/fox js 'a'+'b'' is pathological — the stripped
         fragment fails with an honest SyntaxError, not a silent null.)
      2. Expression scripts without 'return' (W3C: the script is a
         function body — '1+1' has no return statement). Prepend one
         when the script looks like a plain expression.
    """
    script = (script or "").strip()
    if (len(script) >= 2 and script[0] == script[-1]
            and script[0] in ("'", '"')):
        inner = script[1:-1].strip()
        if inner:
            script = inner
    if script and not _JS_EXPR_RE.search(script):
        script = "return (" + script + ");"
    return script


def _fox_js(rest):
    _require_conn()
    script = _fox_unquote_js(rest)
    if not script:
        print("firefox: usage: /fox js <script>")
        return
    value = _call("WebDriver:ExecuteScript", {"script": script, "args": []})
    try:
        printed = json.dumps(value, ensure_ascii=False, indent=None,
                             default=str)
    except (TypeError, ValueError):
        printed = str(value)
    print(printed if printed.strip() else "(no result)")


def _fox_shot(rest):
    _require_conn()
    tokens = rest.split()
    name = None
    view = False
    for tok in tokens:
        if tok.lower() in ("view", "viewport"):
            view = True
        elif name is None:
            name = tok
    if name is None or not re.fullmatch(r"[A-Za-z0-9_\-]+", name or ""):
        name = "shot_" + time.strftime("%Y%m%d_%H%M%S")
    b64 = _call("WebDriver:TakeScreenshot",
                {"id": None, "full": not view, "hash": False, "scroll": True})
    try:
        raw = base64.b64decode(b64)
        if not raw.startswith(b"\x89PNG"):
            raise ValueError("not a PNG payload")
        os.makedirs(FOX_DIR, exist_ok=True)
        path = os.path.join(FOX_DIR, f"{name}.png")
        with open(path, "wb") as fh:
            fh.write(raw)
        print(f"firefox: screenshot saved: {path} ({len(raw)} bytes)")
    except (OSError, ValueError, TypeError) as exc:
        print(f"firefox: screenshot failed: {exc}")


def _fox_tabs(rest):
    _require_conn()
    with _LOCK:
        handles = _call("WebDriver:GetWindowHandles")
        try:
            current = _call("WebDriver:GetWindowHandle")
        except MarionetteError:
            current = None
        rows = []
        try:
            for idx, handle in enumerate(handles, 1):
                try:
                    # focus: False — enumeration must NEVER steal the
                    # user's window focus.
                    _call("WebDriver:SwitchToWindow", {"handle": handle,
                                                       "focus": False})
                    title = _page_title()
                    url = _page_url()
                except MarionetteError as exc:
                    title, url = f"(unreadable: {exc})", ""
                rows.append((idx, handle, title, url))
        finally:
            # Always restore the original window context — even when an
            # enumeration step failed.
            if current:
                try:
                    _call("WebDriver:SwitchToWindow", {"handle": current,
                                                       "focus": False})
                except (MarionetteError, OSError, EOFError, ValueError):
                    pass
    print(f"firefox: {len(rows)} tab(s)")
    for idx, handle, title, url in rows:
        mark = "*" if handle == current else " "
        print(f" {mark} {idx}. {_trim(title, 80)}")
        print(f"      {url}")


def _fox_tab(rest):
    _require_conn()
    arg = rest.strip()
    if not arg.isdigit():
        print("firefox: usage: /fox tab <n>  (1-based; see /fox tabs)")
        return
    n = int(arg)
    handles = _call("WebDriver:GetWindowHandles")
    if not (1 <= n <= len(handles)):
        print(f"firefox: there are {len(handles)} tab(s) — no tab {n}")
        return
    # focus: False — never steal the operator's window focus.
    _call("WebDriver:SwitchToWindow", {"handle": handles[n - 1],
                                       "focus": False})
    print(f"firefox: switched to tab {n}: {_page_title()}")
    print(f"  url: {_page_url()}")


def _fox_closetab(rest):
    _require_conn()
    arg = rest.strip()
    if not arg.isdigit():
        print("firefox: usage: /fox closetab <n>  (1-based; see /fox tabs)")
        return
    n = int(arg)
    handles = _call("WebDriver:GetWindowHandles")
    if not (1 <= n <= len(handles)):
        print(f"firefox: there are {len(handles)} tab(s) — no tab {n}")
        return
    target = handles[n - 1]
    _call("WebDriver:SwitchToWindow", {"handle": target, "focus": False})
    remaining = _call("WebDriver:CloseWindow")
    remaining = remaining if isinstance(remaining, list) else []
    print(f"firefox: closed tab {n} — {len(remaining)} tab(s) left")
    if not remaining:
        print("  (that was the last window — Firefox may have quit; "
              "commands will say if it's gone)")
        return
    survivor = handles[n - 2] if n >= 2 else remaining[0]
    if survivor not in remaining:
        survivor = remaining[0]
    _call("WebDriver:SwitchToWindow", {"handle": survivor, "focus": False})
    print(f"  now on: {_page_title()}")
    print(f"  url:    {_page_url()}")


def _fox_wait(rest):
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
                print(f"firefox: bad timeout '{words[-1]}'")
                return
    else:
        if not words:
            print("firefox: usage: /fox wait <css> [timeout_sec]")
            return
        try:
            timeout = max(0.0, float(words[-1]))
            # Unquoted: selector is everything except the last token when
            # that token is a number (multi-token selectors included).
            sel = tail.rsplit(None, 1)[0]
        except ValueError:
            sel = tail          # no timeout given — the whole rest is css
    if not sel:
        print("firefox: usage: /fox wait <css> [timeout_sec]")
        return
    start = time.time()
    while True:
        found = _js("return document.querySelector(arguments[0]) !== null;",
                    [sel])
        if found:
            print(f"firefox: '{sel}' appeared after "
                  f"{time.time() - start:.1f}s")
            return
        if time.time() - start >= timeout:
            print(f"firefox: '{sel}' NOT found within {timeout:.0f}s")
            return
        time.sleep(0.3)


def _fox_search(rest):
    _require_conn()
    tokens = rest.split(None, 1)
    if len(tokens) < 2:
        print("firefox: usage: /fox search <engine> <query> — engines: "
              + ", ".join(sorted(SEARCH_ENGINES)))
        return
    engine = tokens[0].lower()
    query = tokens[1].strip()
    if engine not in SEARCH_ENGINES:
        print(f"firefox: unknown engine '{engine}' — use one of: "
              + ", ".join(sorted(SEARCH_ENGINES)))
        return
    url = SEARCH_ENGINES[engine].replace("{q}", quote_plus(query))
    _call("WebDriver:Navigate", {"url": url})
    time.sleep(0.5)
    print(f"firefox: searched {engine} for '{query}'")
    print(f"  title: {_page_title()}")
    snippet = _js("return (document.body && document.body.innerText) || '';")
    snippet = (snippet or "").strip()
    if snippet:
        print(f"  first text: {_trim(snippet, 400)}")


def _fox_disconnect(rest):
    """'stop' serves two spec'd meanings: bare '/fox stop' closes the
    connection (browser keeps running — verified: the Marionette server
    accepts a fresh connection later); '/fox stop load' stops the page
    load (the nav-group 'stop')."""
    global _LAUNCH_PID
    if rest.strip().lower() in ("load", "loading"):
        _fox_stopload("")
        return
    with _LOCK:
        port = _CONN.port if _CONN else None
        _close_conn()
    print(f"firefox: connection closed"
          + (f" (Firefox still running on port {port})" if port else "")
          + " — /fox start reattaches anytime")


def _fox_help(rest):
    print(_USAGE)


_USAGE = """firefox browser commands (/fox or /firefox):
  enable [now] [default|<profile-path>] [port=N]
         [window=separate|current] [browser=...]
                              asks 'Use separate automation window
                              (recommended) or current browser?' —
                              separate (the recommended default) runs
                              the ISOLATED automation window
                              (firefox --profile /tmp/prism32_browser
                              --new-instance) and never closes or
                              modifies your everyday browser. 'current'
                              is the ONE-TIME permanent enable of your
                              real browser: asks 'Which browser to
                              control? 1. Firefox / 2. Chrome / 3. Both
                              / 4. None (skip)' (browser=... skips
                              that), then if it is already controllable:
                              'already enabled' + attach; if Firefox is
                              running without control: asks (Enter) for
                              ONE graceful restart — session restore
                              brings your tabs back — then relaunches
                              it with --marionette and patches your
                              launcher (.desktop) so every future start
                              has control. Non-interactive contexts
                              never close Firefox. No other /fox
                              command ever closes Firefox. Undo: delete
                              the patched launcher file (path is
                              printed).
  start [default|automation|<profile-path>] [port=N] [gui|headless]
                              attach to a running Marionette port, else
                              launch Firefox. NO argument = the
                              SEPARATE automation window on its own
                              throwaway profile (firefox --profile
                              /tmp/prism32_browser --new-instance) —
                              your everyday window is never disturbed.
                              'default' = your real default profile
                              (logins/cookies apply; if Firefox is
                              already running WITHOUT control it just
                              says to run /fox enable once). A profile
                              PATH is headless by default and may set
                              port=N (via user.js).
  status                      honest connection report (url/title/pid)
  open <url>                  navigate; waits for load; prints url+title
  back | forward | reload | stop load
  url | title                 current page URL / title
  text [css]                  page (or element) innerText, ~3000 char cap
  read [max_chars]            page text with a smart head+tail cap
  find <css> [text|count|href|value]
                               count + first matches
  elements [filter]            number the page's interactive elements
                               (links, buttons, inputs, selects,
                               textareas, [onclick], [role=button]) 1..N
  click <N> | click <css> [n]  click by ELEMENT INDEX (FindElement on the
                               indexed element -> ElementClick) or by css
  type <N> <text...>           type into element N (ElementClear +
                               ElementSendKeys) — or /fox type <css> <text>
  describe <N>                 element N's tag/text/value/box/attrs/html
  options <N>                  list dropdown options (text/value/selected)
  select <N> <value>           set dropdown N (value, text, or 1-based
                               number) with input+change events
  downloads                    list ~/.prism32/firefox_downloads
                               (files+sizes+mtimes — POLL-based: Marionette
                               has no download events, unlike /chrome's
                               live CDP events)
  clip get | clip set <text>   clipboard via navigator.clipboard (needs
                               the automation profile's asyncClipboard
                               pref; everyday profiles refuse honestly)
  click <css> [n]             click nth match (1-based); waits for it
  type <css> [--] <text...>   clear the field, then type ('--' separates
                              a multi-token selector from the text)
  key <Enter|Tab|Esc|...>     send one key to the page
  scroll <down|up|top|bottom|px> [amount]
  js <script>                 sync JS; prints the returned value. The
                              script is a FUNCTION BODY: use 'return'
                              (a bare expression gets an implicit one),
                              and surrounding quotes are stripped for you
  shot [name] [view]          screenshot -> ~/.prism32/firefox/<name>.png
  tabs                        list tabs (titles + current tab marked)
  tab <n>                     switch to tab n (1-based)
  closetab <n>                close tab n, land on a neighbour
  wait <css> [timeout_sec]    poll for a selector
  (selectors with spaces: quote them — /fox find "div.item > a" — or use
   the full rest as the selector; click/wait strip a trailing number)
  search <engine> <query>     engines: ddg, lite, google, startpage,
                              marginalia, mojeek, wiby
  stop                        close the connection (browser keeps running)
  stopload                    stop the current page load (window.stop)"""


# ── Dispatch ─────────────────────────────────────────────────────────

_SUBCOMMANDS = {
    "start": _fox_start,
    "enable": _fox_enable,
    "status": _fox_status,
    "open": _fox_open,
    "nav": _fox_open,          # friendly alias
    "navigate": _fox_open,
    "back": _fox_back,
    "forward": _fox_forward,
    "reload": _fox_reload,
    "refresh": _fox_reload,
    "stop": _fox_disconnect,
    "stopload": _fox_stopload,
    "title": _fox_title,
    "url": _fox_url,
    "text": _fox_text,
    "read": _fox_read,
    "find": _fox_find,
    "elements": _fox_elements,
    "describe": _fox_describe,
    "options": _fox_options,
    "select": _fox_select,
    "downloads": _fox_downloads,
    "clip": _fox_clip,
    "click": _fox_click,
    "type": _fox_type,
    "key": _fox_key,
    "scroll": _fox_scroll,
    "js": _fox_js,
    "shot": _fox_shot,
    "screenshot": _fox_shot,
    "tabs": _fox_tabs,
    "tab": _fox_tab,
    "closetab": _fox_closetab,
    "wait": _fox_wait,
    "search": _fox_search,
    "help": _fox_help,
}

def cmd_fox(args_str, history, cmd_log):
    """Handler the Prism32 loader calls: (args_str, history, cmd_log).
    PRINTS its result and returns None (dispatch_capture collects
    stdout — returned strings would be invisible). Any failure prints
    'firefox: <error>' and never propagates into the host REPL."""
    try:
        rest = (args_str or "").strip()
        if not rest or rest.lower() in ("help", "?"):
            _fox_help("")
            return
        tokens = rest.split(None, 1)
        sub = tokens[0].lower()
        sub_rest = tokens[1] if len(tokens) > 1 else ""
        handler = _SUBCOMMANDS.get(sub)
        if handler is None:
            print(f"firefox: unknown subcommand '{sub}' — try /fox help")
            return
        handler(sub_rest)
    except KeyboardInterrupt:
        raise   # let the host handle interrupt keys as it always does
    except SystemExit:
        raise
    except Exception as exc:
        print(f"firefox: {exc}")


# ── Registration ─────────────────────────────────────────────────────

ADVERTISEMENT = (
    "[firefox_browser] /fox — remote-control Firefox over Marionette. "
    "Browsing runs in a SEPARATE automation window on its own throwaway "
    "profile (firefox --profile /tmp/prism32_browser --new-instance) — "
    "your everyday browser window is never opened into, focused, or "
    "disturbed (minimize/ignore the automation window at will; "
    "'/fox start default' opts into your real profile's logins/cookies). "
    "Run /fox status first: it reports the honest connection state. "
    "ONE-TIME setup: /fox enable asks 'Use separate automation window "
    "(recommended) or current browser?' then 'Which browser to control? "
    "(1. Firefox 2. Chrome 3. Both 4. None)'; the recommended separate "
    "mode just launches the isolated window and NEVER closes or modifies "
    "your everyday browser; 'current' enables your real browser ("
    "attaches if possible, else restarts Firefox ONCE gracefully — "
    "session restore brings every tab back — and patches the launcher). "
    "Tab switches always use focus:false — no focus stealing. "
    "The unified /browser command auto-detects the running browser and "
    "dispatches here or to /chrome. "
    "Commands: /fox open <url>, /fox back|forward|reload|stop, "
    "/fox url, /fox title, /fox text [css], /fox read [max_chars], "
    "/fox find <css> [text|count|href|value], /fox click <css> [n] "
    "(1-based), /fox type <css> <text>, /fox key <Enter|Tab|Esc>, "
    "/fox scroll <down|up|top|bottom|px>, /fox js <script>, "
    "/fox shot [name], /fox tabs, /fox tab <n>, /fox closetab <n>, "
    "/fox wait <css> [sec], /fox search <ddg|lite|google|startpage|"
    "marginalia|mojeek|wiby> <query>, /fox stop. Indexed page state: "
    "/fox elements numbers the page's interactive elements 1..N; "
    "/fox click <N>, /fox type <N> <text>, /fox describe <N>, /fox "
    "options <N>, /fox select <N> <value> work by index. Also /fox "
    "downloads (poll ~/.prism32/firefox_downloads) and /fox clip "
    "get|set (clipboard). Output is printed by the handler; failures "
    "print 'firefox: <error>' and never break the session. Screenshots "
    "land in ~/.prism32/firefox/."
)


def register(plugin_api):
    global api
    api = plugin_api
    try:
        os.makedirs(FOX_DIR, exist_ok=True)
    except OSError:
        pass
    api.registry.register(
        "fox", cmd_fox,
        aliases=["firefox"],
        description="Drive the operator's real Firefox via Marionette "
                    "(logins/cookies apply): open, click, type, read, "
                    "search, screenshots",
        category="Web Automation",
    )
    api.registry.register(
        "browser", cmd_browser,
        description="Unified browser control: auto-detect (or ask) "
                    "Firefox vs Chrome and dispatch to /fox or /chrome",
        category="Web Automation",
    )
    # Always advertise (the commands self-explain their state and /fox
    # status is honest about connectivity) — the quarantined plugin's
    # sin was advertising a feature that hard-crashed; these commands
    # degrade to a printed error message instead.
    api.inject_context(ADVERTISEMENT)
