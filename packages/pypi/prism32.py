#!/usr/bin/env python3
"""
Prism32 v7.10.0 - MegaDyne Systems Terminal Agent
Orange phosphor vibes. Pure terminal energy.
"""
import urllib.request
import urllib.error
import urllib.parse
try:
    import ssl
except ImportError:  # Some minimal/embedded builds lack ssl
    ssl = None
import json
import sys
import os
import subprocess
import time
import socket
import shutil
import re
import shlex
import signal
import argparse
import textwrap
import difflib
from datetime import datetime
import platform
import atexit
import math
import base64
import threading
stdout_lock = threading.RLock()
import queue
import hashlib
import importlib.util
try:
    import pty
except ImportError:
    pty = None
try:
    import select
except ImportError:
    select = None
try:
    import readline
except ImportError:
    pass

# Multi-line paste (GNU readline >= 8.1): enable-bracketed-paste makes the
# terminal wrap pasted text in ESC[200~...ESC[201~, so readline inserts
# pasted newlines literally instead of submitting on the first one. Only a
# real Enter key submits. No-op on older readlines/libedit — behavior there
# is unchanged (paste submits per line, as before).
try:
    readline.parse_and_bind("set enable-bracketed-paste on")
except Exception:
    pass

# Ctrl+P at the idle prompt = swarm pause. Readline owns the keyboard there,
# so the raw-mode interjection handler can't see the key — bind it to submit
# /pause instead. (Up-arrow still does history.) No-op on libedit/older
# readlines; /pause and /unpause always work typed manually.
try:
    readline.parse_and_bind('"\\C-p": "/pause\\n"')
except Exception:
    pass

# ── Low-RAM Detection ───────────────────────────────────────
_LOW_RAM = False
try:
    with open('/proc/meminfo', 'r') as f:
        for line in f:
            if line.startswith('MemTotal:'):
                total_kb = int(line.split()[1])
                _LOW_RAM = total_kb < 65536  # < 64MB
                break
except Exception:
    pass

_CMD_RESULT_CAP = 500 if _LOW_RAM else 1500

# ── Plugin & Extension System ──────────────────────────────

class Command:
    """A registered command with metadata."""
    def __init__(self, name, handler, *, aliases=None, description="", category="", hidden=False):
        self.name = name
        self.handler = handler
        self.aliases = list(aliases) if aliases else []
        self.description = description
        self.category = category
        self.hidden = hidden

    def all_names(self):
        return [self.name] + self.aliases

class CommandRegistry:
    """Registry of commands (built-in + plugins)."""
    def __init__(self):
        self._cmds = {}

    def register(self, name, handler=None, **kwargs):
        if handler is None:
            return lambda h: self.register(name, h, **kwargs)
        cmd = Command(name, handler, **kwargs) if not isinstance(handler, Command) else handler
        self._cmds[cmd.name] = cmd
        for alias in cmd.aliases:
            self._cmds[alias] = cmd
        return cmd

    def get(self, name):
        return self._cmds.get(name)

    def all(self):
        seen = set()
        for cmd in self._cmds.values():
            if id(cmd) not in seen:
                seen.add(id(cmd))
                yield cmd

    def names(self):
        return {cmd.name for cmd in self.all()} | {a for cmd in self.all() for a in cmd.aliases}

    def dispatch(self, name, args_str, history, cmd_log):
        cmd = self.get(name)
        if cmd:
            cmd.handler(args_str, history, cmd_log)
            return True
        return False

    def dispatch_capture(self, name, args_str, history=None, cmd_log=None):
        """Dispatch a command and return its output as a string (for AI use).
        history/cmd_log pass the caller's real conversation/command state to
        the handler (the /extend contract promises (args_str, history,
        cmd_log)); None keeps the old throwaway-empty-list behavior for
        external API callers."""
        import builtins
        import io
        cmd = self.get(name)
        if not cmd:
            return None
        if history is None:
            history = []
        if cmd_log is None:
            cmd_log = []
        # Serialize the stdout swap: two concurrent captures (subagent
        # threads) used to restore each other's stdout and corrupt both
        # results. Foreign prints during the window are cosmetic noise;
        # breaking capture for subagents would be worse.
        with _DISPATCH_CAPTURE_LOCK:
            old_stdout = sys.stdout
            captured = io.StringIO()
            sys.stdout = captured
            # A captured dispatch is non-interactive BY CONSTRUCTION: the
            # prompt text lands in the StringIO (invisible to the
            # operator) while input() blocks the calling loop forever.
            # Remote incident 2026-12: an agent's ```execute /fox enable```
            # parked the whole session in input() — "no prompt, no
            # output, no window", Escape dead (reader stopped, terminal
            # cooked), session log truncated mid-command. Disable input()
            # for the window; plugins with EOFError handling (the
            # browser prompts) degrade to their documented defaults, and
            # a plugin that crashes is reported as a failed command
            # instead of hanging the loop. The REPL dispatch path
            # (registry.dispatch) is uncaptured, so operator-typed
            # commands keep their real prompts.
            real_input = builtins.input
            def _no_input(prompt=""):
                raise EOFError("input() is disabled during captured "
                               "plugin dispatch — the operator cannot "
                               "see the prompt (print instructions or "
                               "accept an argument instead)")
            builtins.input = _no_input
            try:
                cmd.handler(args_str, history, cmd_log)
                result = captured.getvalue()
            finally:
                sys.stdout = old_stdout
                builtins.input = real_input
        return result

registry = CommandRegistry()
_DISPATCH_CAPTURE_LOCK = threading.Lock()

# ── Provider Registry (extensible) ─────────────────────────
PROVIDER_REGISTRY = {}

def register_provider(provider_id, **config):
    PROVIDER_REGISTRY[provider_id] = dict(config)
    return config

# ── Theme Registry (extensible) ─────────────────────────────
THEME_REGISTRY = {}

def register_theme(name, **colors):
    THEME_REGISTRY[name] = dict(colors)
    return colors

# ── Home Directory Resolution ───────────────────────────────
_PRISM32_VOLUME1 = "/volume1"   # Synology DSM persistent volume (tests monkeypatch this)

def _prism32_home_candidates():
    """Ordered runtime-dir candidates, most-preferred first.

    Ladder (must stay in sync with install.sh's _resolve_runtime_base):
      1. ~/.prism32                        — the normal case
      2. $XDG_DATA_HOME/prism32            — if XDG_DATA_HOME is set
      3. /volume1/homes/<user>/.prism32    — Synology DSM: /var/services/homes
                                             dangles (homes service off) but
                                             /volume1/homes/<user> is the real,
                                             persistent, exec-capable home
      4. /volume1/<user>/.prism32          — secondary DSM location
      5. /tmp/prism32                      — volatile last resort (DSM /tmp is
                                             noexec AND wiped on reboot)
    """
    cands = []
    home = os.path.expanduser("~")
    if home and os.path.isabs(home):
        cands.append(os.path.join(home, ".prism32"))
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg and os.path.isabs(xdg):
        cands.append(os.path.join(xdg, "prism32"))
    if os.path.isdir(_PRISM32_VOLUME1):
        try:
            import pwd
            uname = pwd.getpwuid(os.getuid()).pw_name
            if uname:
                cands.append(os.path.join(_PRISM32_VOLUME1, "homes", uname, ".prism32"))
                cands.append(os.path.join(_PRISM32_VOLUME1, uname, ".prism32"))
        except (ImportError, KeyError, OSError):
            pass
    return cands

def _resolve_prism32_home():
    """Resolve the prism32 base directory. Falls back through persistent
    locations (XDG, Synology DSM volume homes) before the volatile /tmp/prism32
    — a reboot must never wipe sessions/config (DSM /tmp is tmpfs)."""
    def _usable(path):
        try:
            os.makedirs(path, exist_ok=True)
            probe = os.path.join(path, ".write_test")
            with open(probe, "w") as f:
                f.write("ok")
            os.remove(probe)
            return True
        except (OSError, PermissionError, FileNotFoundError):
            return False

    for cand in _prism32_home_candidates():
        if _usable(cand):
            return cand
    import tempfile
    fallback = os.path.join(tempfile.gettempdir(), "prism32")
    try:
        os.makedirs(fallback, exist_ok=True)
    except OSError:
        pass
    return fallback

_PRISM32_HOME = _resolve_prism32_home()

# ── Plugin Loader ──────────────────────────────────────────
PLUGIN_DIR = os.path.join(_PRISM32_HOME, "plugins")
_PLUGINS = {}


class PluginAPI:
    """API object passed to plugins for accessing agent internals."""
    def __init__(self, plugin_name):
        self.name = plugin_name
        self._timers = []
        self._running = True
        self.registry = registry
        self.register_provider = register_provider
        self.register_theme = register_theme
        self.plugins = _PLUGINS

    @property
    def config(self):
        return Config

    @property
    def memory(self):
        return get_mem_cache()

    @property
    def history(self):
        return _PluginHooks._history if hasattr(_PluginHooks, '_history') else []

    def inject_context(self, text):
        """Add text to the AI system prompt context."""
        _PluginHooks._extra_context.append(text)

    def schedule(self, interval_sec, callback):
        """Schedule a callback to run every interval_sec seconds."""
        self._scheduled_interval = interval_sec
        for old_t in self._timers:
            old_t.cancel()
        t = threading.Timer(interval_sec, self._run_scheduled, [callback])
        t.daemon = True
        self._timers = [t]
        t.start()
        return t

    def _run_scheduled(self, callback):
        if not self._running:
            return
        try:
            callback(self)
        except Exception as e:
            with stdout_lock:
                print(f"  [plugin:{self.name}] timer error: {e}")
        if self._running:
            interval = getattr(self, '_scheduled_interval', 60)
            t = threading.Timer(interval, self._run_scheduled, [callback])
            t.daemon = True
            self._timers = [t]
            t.start()

    def spawn_env(self):
        """Full child-process environment for plugin subprocess launches
        (browser binaries, GUI tools): os.environ + $ROOT_PASS (when
        configured) + desktop DISPLAY/XAUTHORITY discovery so /fox and
        /chrome work over SSH on machines with a live desktop session
        (remote incident 2026-12-18: 'no DISPLAY environment variable
        specified')."""
        env = dict(os.environ)
        if not Platform.WINDOWS:
            if Config.ROOT_PASS:
                env['ROOT_PASS'] = Config.ROOT_PASS
            try:
                env.update(_discover_display_env())
            except Exception:
                pass
        return env

    def http_get(self, url, headers=None, timeout=10):
        import urllib.request
        h = dict(PRISM32_DEFAULT_HEADERS)
        if headers:
            h.update(headers)
        req = urllib.request.Request(url, headers=h)
        try:
            with urlopen_with_ssl(req, timeout=timeout) as r:
                return r.read().decode('utf-8', errors='replace')
        except Exception as e:
            return f"Error: {e}"

    def http_post(self, url, data=None, headers=None, timeout=10):
        import urllib.request
        import json as _j
        if isinstance(data, dict):
            data_bytes = _j.dumps(data).encode()
        elif isinstance(data, str):
            data_bytes = data.encode()
        elif isinstance(data, (bytes, bytearray)):
            data_bytes = bytes(data)
        else:
            data_bytes = _j.dumps(data).encode() if data is not None else b""
        h = {"Content-Type": "application/json"}
        h.update(PRISM32_DEFAULT_HEADERS)
        if headers:
            h.update(headers)
        req = urllib.request.Request(url, data=data_bytes, headers=h, method='POST')
        try:
            with urlopen_with_ssl(req, timeout=timeout) as r:
                return r.read().decode('utf-8', errors='replace')
        except Exception as e:
            return f"Error: {e}"

    def log(self, msg):
        with stdout_lock:
            print(f"  [plugin:{self.name}] {msg}")
            sys.stdout.flush()

    def stop(self):
        self._running = False
        for t in self._timers:
            t.cancel()


class _PluginHooks:
    """Internal hook dispatcher. Plugins define methods, we call them."""
    _extra_context = []
    _history = []
    _boot_callbacks = []
    _message_callbacks = []
    _response_callbacks = []
    _command_callbacks = []
    _shutdown_callbacks = []
    _tick_callbacks = []
    _tick_thread = None

    @classmethod
    def register_plugin(cls, mod, api):
        if hasattr(mod, 'on_boot'):
            cls._boot_callbacks.append((mod.on_boot, api))
        if hasattr(mod, 'on_message'):
            cls._message_callbacks.append((mod.on_message, api))
        if hasattr(mod, 'on_response'):
            cls._response_callbacks.append((mod.on_response, api))
        if hasattr(mod, 'on_command'):
            cls._command_callbacks.append((mod.on_command, api))
        if hasattr(mod, 'on_shutdown'):
            cls._shutdown_callbacks.append((mod.on_shutdown, api))
        if hasattr(mod, 'on_tick'):
            cls._tick_callbacks.append((mod.on_tick, api))

    @classmethod
    def fire_boot(cls):
        for cb, api in cls._boot_callbacks:
            try:
                cb(api)
            except Exception as e:
                with stdout_lock:
                    print(f"  [plugin] on_boot error: {e}")

    @classmethod
    def fire_message(cls, user_input):
        for cb, api in cls._message_callbacks:
            try:
                cb(api, user_input)
            except Exception as e:
                with stdout_lock:
                    print(f"  [plugin] on_message error: {e}")

    @classmethod
    def fire_response(cls, response):
        for cb, api in cls._response_callbacks:
            try:
                cb(api, response)
            except Exception as e:
                with stdout_lock:
                    print(f"  [plugin] on_response error: {e}")

    @classmethod
    def fire_command(cls, cmd_name, args, result):
        for cb, api in cls._command_callbacks:
            try:
                cb(api, cmd_name, args, result)
            except Exception as e:
                with stdout_lock:
                    print(f"  [plugin] on_command error: {e}")

    @classmethod
    def fire_shutdown(cls):
        for cb, api in cls._shutdown_callbacks:
            try:
                cb(api)
            except Exception:
                pass
        for api_name in list(_PLUGINS.keys()):
            api = _plugin_apis.get(api_name)
            if api and hasattr(api, 'stop'):
                try:
                    api.stop()
                except Exception:
                    pass

    @classmethod
    def start_tick(cls, interval=5):
        if not cls._tick_callbacks:
            return
        def _tick_loop():
            while not _shutdown_flag:
                time.sleep(interval)
                for cb, api in cls._tick_callbacks:
                    try:
                        cb(api)
                    except Exception:
                        pass
        cls._tick_thread = threading.Thread(target=_tick_loop, daemon=True)
        cls._tick_thread.start()

_plugin_apis = {}
_PluginAPI_placeholder = object()

def _load_plugin_file(mod_path, mod_name=None, quiet=False):
    """Load one plugin file and register its commands/hooks."""
    mod_name = mod_name or os.path.splitext(os.path.basename(mod_path))[0]
    if mod_name in _PLUGINS:
        return True, f"Already loaded: {mod_name}"
    try:
        import py_compile  # lazy: shaves ~10ms off every boot (audit 2026-11)
        py_compile.compile(mod_path, doraise=True)
    except py_compile.PyCompileError as e:
        msg = f"Syntax error in plugin file {mod_path}: {e}"
        if not quiet:
            print(f"  [plugin] {msg}")
        return False, msg
    try:
        spec = importlib.util.spec_from_file_location(mod_name, mod_path)
        if not spec or not spec.loader:
            return False, f"Could not create plugin spec: {mod_path}"
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        api = PluginAPI(mod_name)
        _plugin_apis[mod_name] = api
        if hasattr(mod, "register"):
            mod.register(api)
        _PluginHooks.register_plugin(mod, api)
        _PLUGINS[mod_name] = mod
        if not quiet:
            print(f"  [plugin] Loaded: {mod_name}")
        return True, f"Loaded: {mod_name}"
    except Exception as e:
        if not quiet:
            print(f"  [plugin] Error loading {mod_name}: {e}")
        return False, f"Error loading {mod_name}: {e}"

def load_plugins():
    """Load external command plugins from ~/.prism32/plugins/.
    Uses importlib.util to load from file path (no sys.path manipulation needed)."""
    if _LOW_RAM:
        return
    global PLUGIN_DIR
    if not os.path.isdir(PLUGIN_DIR):
        try:
            os.makedirs(PLUGIN_DIR, exist_ok=True)
            return
        except OSError:
            return
    try:
        for f in sorted(os.listdir(PLUGIN_DIR)):
            if f.endswith(".py") and not f.startswith("_"):
                mod_path = os.path.join(PLUGIN_DIR, f)
                _load_plugin_file(mod_path, mod_name=f[:-3])
    except OSError:
        pass

# ── Self-Evolving Memory System ─────────────────────────────
# Small persistent file (~/.prism32/memory.json) that tracks
# usage patterns, errors, and preferences to improve over time.

MEMORY_FILE = os.path.join(_PRISM32_HOME, "memory.json")
STARTUP_MEMORY_FILE = os.path.join(_PRISM32_HOME, "startup_memory.md")
SOUL_FILE = os.path.join(_PRISM32_HOME, "soul.md")
PROMPTSHARD_FILE = os.path.join(_PRISM32_HOME, "promptshard.md")
HARNESS_FILE = os.path.join(_PRISM32_HOME, "harnesses.json")
_HARNESS_SCAN_RUNNING = False  # background harness scan in flight
EVOLVE_DIR = os.path.join(_PRISM32_HOME, "evolve")
EVOLVE_DOC_FILE = os.path.join(EVOLVE_DIR, "evolve.md")
EVOLVE_TOOL_FILE = os.path.join(EVOLVE_DIR, "tools.json")
EVOLVE_BASELINE_DIR = os.path.join(EVOLVE_DIR, "baseline")
EVOLVE_BASELINE_FILE = os.path.join(EVOLVE_BASELINE_DIR, "prism32.py")
EVOLVE_BASELINE_CONFIG_FILE = os.path.join(EVOLVE_BASELINE_DIR, "config.default.json")
EVOLVE_TEMP_PLUGIN_DIR = os.path.join(EVOLVE_DIR, "tmp_plugins")

# Secrets vault: stored separately from promptshard to prevent injection
SECRETS_FILE = os.path.join(_PRISM32_HOME, ".secrets.json")

_MEMORY_DIRTY = False
_MEMORY_FLUSH_COUNTER = 0
_LAST_INTERJECT = ""
_CURRENT_SESSION_ID = None
_MAIN_CMD_LOG = []  # main-loop cmd_log reference for the timed autosaver
_EVOLVE_MODE = False

# ── Interjection state ────────────────────────────────────────
_INTERJECTION_ACTIVE = False
_INTERJECTION_BUF = ""
_INTERJECTION_CURSOR = 0
_INTERJECTION_RESULT = None
_SAVED_TERMIOS = None
_INTERJECTION_HAS_TYPED = False
_INTERJECTION_ESCAPE = False
_INTERJECTION_ESCAPE_BUF = ""
_INTERJECTION_HISTORY = []
_INTERJECTION_HISTORY_IDX = -1
_INTERJECTION_SAVED_BUF = ""
# ── Lone-Escape deferral (user report 2026-12: "left/right tabs to view
# subagent windows don't work over SSH") ─────────────────────────────
# An arrow key sends 3 bytes (\x1b [ D). Over SSH those bytes can arrive
# split across reads, so the first read delivers a lone \x1b that looks
# exactly like a standalone Escape press. Resolving it after a 50ms guess
# fired spurious cancels and typed the late [C/[D tail into the interject
# buffer as junk (which permanently disabled arrow browsing, since
# arrows edit the buffer once it is non-empty). Instead, a possibly-lone
# ESC is parked for this window; any tail arriving inside it completes as
# a sequence, and only a truly tail-less ESC resolves to the Escape
# action. tmux's escape-time default is 500ms, vim's ttimeoutlen 100ms —
# 300ms sits between and still feels instant for a deliberate ESC press.
_INTERJECTION_ESC_AT = 0.0           # monotonic time a pending lone ESC was seen
_INTERJECTION_ESC_RESOLVED_AT = 0.0  # when a pending ESC was resolved (tail grace)
_ESC_LONE_WINDOW = 0.30             # seconds to wait for a sequence tail
_ESC_TAIL_GRACE = 1.0                # swallow orphan tails this long after resolve
# A complete CSI/SS3 tail ([D, [C, [3~, OD, …) at the start of a chunk and
# followed by end-of-chunk or another ESC — the remnant of a split
# keystroke whose leading ESC was already resolved as lone. Swallowed so
# it is never typed as junk; it must not navigate (the keystroke was
# already settled as an Escape).
_CSI_TAIL_RE = re.compile(
    rb'^\[[0-9;:<=>?]*[\x40-\x7e](?=\x1b|$)|^O[\x40-\x7e](?=\x1b|$)')
_INTERJECTION_CANCEL = object()
AGENT_CANCELLED_RESPONSE = "[CANCELLED] Agent stopped by Escape"
RESPONSE_BUDGET_EXHAUSTED = "[BUDGET EXHAUSTED] reasoning consumed the entire response budget before any content was produced"
_AGENT_CANCEL_REQUESTED = False
_AGENT_CANCEL_REASON = ""

# ── Footer animator state ─────────────────────────────────────
_AGENT_BUSY = False
_AGENT_STATE = "idle"
_FOOTER_ANIMATOR = None
_FOOTER_FRAME = 0
_FOOTER_HISTORY_REF = None
_FOOTER_TOOL_NAME = ""
# Stable ref to the main conversation history for the session panel
# (Left/Right full-panel switch: the main view redraws this history).
_MAIN_HISTORY_REF = None

# ── Session cost tracking ────────────────────────────────────
_SESSION_INPUT_TOKENS = 0
_SESSION_OUTPUT_TOKENS = 0
_SESSION_COST = 0.0
# _track_usage runs from every subagent thread — the += accumulators
# must be atomic or parallel subagents lose updates and /cost undercounts.
_usage_lock = threading.Lock()
# Prompt-cache tracking (across providers: OpenAI auto-cache, DeepSeek cache
# hits, Anthropic cache reads/creation). These let /cost show cache savings.
_SESSION_CACHE_HIT_TOKENS = 0        # tokens served from cache (cache reads)
_SESSION_CACHE_CREATION_TOKENS = 0    # tokens written to cache (Anthropic only)
_SESSION_CACHE_SAVINGS = 0.0          # money saved vs. full-price input billing

# ── Per-turn metrics (user request 2026-12) ─────────────────────────
# "show context size and token speed of models at bottom of message in
# different color" — after each completed agent message (main AND
# subagents) a dim metrics line renders:
#     ⟨ ctx 12.4k/32k · 18.3 tok/s · 6.8s ⟩
# ctx = the conversation tokens of the request (reported usage, else
# chars/4 estimate of the payload), /max = the model's known window
# (omitted when unknown). tok/s = tokens from FIRST TOKEN to end of
# stream. Everything is also appended to _TURN_METRICS_LOG and persisted
# in the session JSON so resumed sessions keep the history.
_TURN_METRICS_LOG = []
_turn_metrics_lock = threading.Lock()
# The metrics line queued by the last completed model call, printed by
# the agent loop right after the message render ("at end of agent
# message"). Agent-tagged so a plugin's internal model call can never be
# mis-attributed to the main agent's next message.
_PENDING_TURN_METRICS = None

def _fmt_tokens_compact(n):
    """12400 -> '12.4k', 980 -> '980'."""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return "?"
    if n >= 1000:
        return f"{n / 1000.0:.1f}k"
    return str(n)

def _turn_metrics_line(tokens=None, elapsed=None, ctx_tokens=None,
                       ctx_max=None, tok_s=None):
    """Render '⟨ ctx 12.4k/32k · 18.3 tok/s · 6.8s ⟩' (parts omitted when
    unknown)."""
    bits = []
    if ctx_tokens:
        ctx_txt = _fmt_tokens_compact(ctx_tokens)
        if ctx_max:
            try:
                ctx_max = int(ctx_max)
                ctx_txt += "/" + (f"{ctx_max // 1000}k" if ctx_max >= 1000
                                  else str(ctx_max))
            except (TypeError, ValueError):
                pass
        bits.append(f"ctx {ctx_txt}")
    if tok_s is not None:
        try:
            bits.append(f"{float(tok_s):.1f} tok/s")
        except (TypeError, ValueError):
            pass
    if elapsed is not None:
        try:
            bits.append(f"{float(elapsed):.1f}s")
        except (TypeError, ValueError):
            pass
    if not bits:
        return ""
    return "\u27e8 " + " \u00b7 ".join(bits) + " \u27e9"

def _record_turn_metrics(agent="main", tokens=0, elapsed=None,
                         ctx_tokens=None, ctx_max=None):
    """Store one completed turn's metrics and queue the rendered line for
    the caller to print at the end of the agent message. Returns the
    plain-text line ('' when nothing measurable)."""
    global _PENDING_TURN_METRICS
    tok_s = None
    try:
        elapsed = float(elapsed) if elapsed is not None else None
    except (TypeError, ValueError):
        elapsed = None
    if tokens and elapsed and elapsed > 0.05:
        tok_s = tokens / elapsed
    line = _turn_metrics_line(tokens, elapsed, ctx_tokens, ctx_max, tok_s)
    entry = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "agent": agent or "main",
        "tokens": int(tokens or 0),
        "elapsed": round(elapsed, 2) if elapsed is not None else None,
        "tok_s": round(tok_s, 1) if tok_s is not None else None,
        "ctx_tokens": int(ctx_tokens) if ctx_tokens else None,
        "ctx_max": int(ctx_max) if ctx_max else None,
    }
    with _turn_metrics_lock:
        _TURN_METRICS_LOG.append(entry)
        del _TURN_METRICS_LOG[:-500]
        if line:
            _PENDING_TURN_METRICS = {"agent": entry["agent"], "line": line}
    return line

def _print_pending_turn_metrics(expect_agent="main"):
    """Print (and clear) the metrics line queued by the last completed
    model call — rendered right after the message display so it sits at
    the bottom of the agent's message, in a dim color distinct from the
    message text. Only prints when the queued metrics belong to
    `expect_agent` (a plugin's internal call is never mis-attributed)."""
    global _PENDING_TURN_METRICS
    with _turn_metrics_lock:
        pending = _PENDING_TURN_METRICS
        _PENDING_TURN_METRICS = None
    if not pending or pending.get("agent") != expect_agent:
        return
    t = T()
    dim = t.get("dim", "")
    with stdout_lock:
        _close_open_stream_line()
        print(f" {dim}{pending['line']}{RST}")

def _last_metrics_line_for(agent="main"):
    """The agent's most recent metrics entry re-rendered as a line ('' when
    none) — used by the summarized session panel."""
    with _turn_metrics_lock:
        for entry in reversed(_TURN_METRICS_LOG):
            if entry.get("agent") == agent:
                return _turn_metrics_line(
                    entry.get("tokens"), entry.get("elapsed"),
                    entry.get("ctx_tokens"), entry.get("ctx_max"),
                    entry.get("tok_s"))
    return ""

def _model_max_context(model_name=None):
    """The model's advertised max context window when known, else None.
    Unlike Config.resolve_context_window (which applies a 20% safety
    headroom for trimming budgets), this is the raw display value for
    the metrics line's /max suffix."""
    model = (model_name or Config.MODEL or "")
    ml = model.lower()
    try:
        for pattern, window in sorted(Config.MODEL_CONTEXT_MAP.items(),
                                      key=lambda x: -len(x[0])):
            if pattern in ml:
                if Config.MAX_CONTEXT_TOKENS > 0:
                    return min(Config.MAX_CONTEXT_TOKENS, int(window))
                return int(window)
    except Exception:
        pass
    if Config.MAX_CONTEXT_TOKENS > 0:
        return Config.MAX_CONTEXT_TOKENS
    return None

def _estimate_messages_tokens(messages):
    """chars/4 estimate of a message payload's token count (fallback when
    the endpoint reports no usage — 'only best-effort')."""
    total = 0
    for m in (messages or []):
        try:
            c = m.get("content", "")
            if isinstance(c, list):
                c = " ".join(str(p.get("text", "")) if isinstance(p, dict)
                             else str(p) for p in c)
            elif not isinstance(c, str):
                c = str(c)
            total += len(c)
        except Exception:
            continue
    return total // 4


# Pricing: per 1K tokens (input, output). 0 = free/unknown.
# These are hardcoded fallbacks — overridden at runtime by _API_PRICING_CACHE
# which is populated from the provider's /models endpoint.
_MODEL_PRICING = {
    # OpenAI
    "gpt-4o": (0.0025, 0.01), "gpt-4o-mini": (0.00015, 0.0006),
    "gpt-4-turbo": (0.01, 0.03), "gpt-4": (0.03, 0.06),
    "gpt-3.5-turbo": (0.0005, 0.0015),
    "o1": (0.015, 0.06), "o1-mini": (0.003, 0.012), "o3-mini": (0.0011, 0.0044),
    # OpenAI current gen (Nov 2026; verified via public gateway catalogs)
    "gpt-5.5": (0.005, 0.03), "gpt-5.5-pro": (0.03, 0.18),
    "gpt-5.4-mini": (0.00075, 0.0045),
    # Anthropic
    "claude-sonnet-4-20250514": (0.003, 0.015),
    "claude-3-5-sonnet-20241022": (0.003, 0.015),
    "claude-3-opus-20240229": (0.015, 0.075),
    "claude-3-haiku-20240307": (0.00025, 0.00125),
    # Anthropic current gen (Nov 2026; verified via public gateway catalogs)
    "claude-sonnet-5-5": (0.002, 0.01), "claude-sonnet-5": (0.002, 0.01),
    "claude-haiku-5-5": (0.0001, 0.0005),
    "claude-opus-5-5": (0.004, 0.02),
    # Groq
    "llama-3.3-70b-versatile": (0.00059, 0.00079),
    "llama-3.1-70b-versatile": (0.00059, 0.00079),
    "mixtral-8x7b-32768": (0.00024, 0.00024),
    # Groq llama-4 class (host-rate estimate; same lowercase key also covers
    # Together's meta-llama/Llama-4-Scout-17B-16E-Instruct cheap default)
    "meta-llama/llama-4-maverick-17b-128e-instruct": (0.00027, 0.00085),
    "meta-llama/llama-4-scout-17b-16e-instruct": (0.00011, 0.00034),
    # Together AI
    "meta-llama/Llama-3.3-70b": (0.00088, 0.00088),
    "meta-llama/Llama-3-70b-chat-hf": (0.00088, 0.00088),
    "meta-llama/Llama-3-70b": (0.00088, 0.00088),
    "deepseek-ai/deepseek-v4": (0.00027, 0.0011),
    # DeepSeek official (V-class lineage estimate; -flash verified via catalogs)
    "deepseek-v4.1": (0.00027, 0.0011), "deepseek-v4.1-flash": (0.00015, 0.0006),
    # Neuralwatt (fallbacks — actual pricing fetched from API at startup)
    "glm-5.2": (0.00145, 0.0045), "glm-5.2-fast": (0.00145, 0.0045),
    "glm-5.3": (0.00145, 0.0045), "glm-5.3-flash": (0.00015, 0.0005),
    "kimi-k2.6": (0.00069, 0.00322), "kimi-k2.6-fast": (0.00069, 0.00322),
    "kimi-k2.7-code": (0.00095, 0.004),
    "qwen3.5-397b": (0.00069, 0.00414), "qwen3.5-397b-fast": (0.00069, 0.00414),
    "qwen3.6-35b": (0.00029, 0.00115), "qwen3.6-35b-fast": (0.00029, 0.00115),
    # 2026 current-gen cloud defaults (verified via public catalogs where the
    # provider publishes prices; class-lineage estimates otherwise — real
    # pricing still gets fetched from keyed providers' /models endpoints)
    "grok-4.7": (0.002, 0.006),
    "mistral-large-4": (0.0007, 0.0021),
    "command-a-03-2025": (0.0025, 0.01),
    "sonar-pro": (0.003, 0.015),
    "kimi-k3": (0.0002, 0.016),
    "llama4-maverick": (0.00027, 0.00085),
    "deepseek-ai/deepseek-v4.1-flash": (0.00014, 0.00042),
    # OpenRouter fallback
    "deepseek/deepseek-v4-flash": (0.00009, 0.00018),
    "openai/gpt-4o": (0.0025, 0.01),
}

# Runtime cache: model_id -> (input_per_1k, output_per_1k)
# Populated by _fetch_api_pricing() from the provider's /models endpoint.
_API_PRICING_CACHE = {}

def _fetch_api_pricing():
    """Fetch real pricing from provider's /models endpoint.
    Only fetches if the current model isn't in the hardcoded table,
    so boot isn't slowed down for known models."""
    global _API_PRICING_CACHE
    if _API_PRICING_CACHE:
        return  # already fetched
    if not Config.API_KEY or not Config.API_BASE:
        return
    if any(k in (Config.PROVIDER or "").lower() for k in ("local", "ollama")):
        return
    # Skip API fetch if the current model is already in the hardcoded table
    model_lower = (Config.MODEL or "").lower()
    if model_lower in _MODEL_PRICING:
        return  # hardcoded price is accurate, no need to hit the API
    try:
        # normalize + /v1/models: every other code path builds the models
        # URL this way — a bare base without /v1 used to 404 here and
        # silently fall back to hardcoded pricing.
        url = normalize_api_base(Config.API_BASE) + "/v1/models"
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {str(Config.API_KEY).strip()}",
            **PRISM32_DEFAULT_HEADERS,
        })
        ctx = create_ssl_context()
        if ctx is not None:
            with urlopen_with_ssl(req, timeout=10, context=ctx) as r:
                data = json.loads(r.read())
        else:
            with urlopen_with_ssl(req, timeout=10) as r:
                data = json.loads(r.read())
        models = data.get("data", [])
        for m in models:
            mid = (m.get("id") or "").lower()
            if not mid:
                continue
            meta = m.get("metadata") or {}
            pricing = meta.get("pricing") or {}
            p_in = pricing.get("input_per_million")
            p_out = pricing.get("output_per_million")
            if p_in is not None and p_out is not None:
                # Convert per-million to per-1K
                _API_PRICING_CACHE[mid] = (float(p_in) / 1000.0, float(p_out) / 1000.0)
        # Also try OpenRouter-style pricing (prompt/completion as strings per token)
        if not _API_PRICING_CACHE:
            for m in models:
                mid = (m.get("id") or "").lower()
                if not mid:
                    continue
                pricing = m.get("pricing") or {}
                p_in = pricing.get("prompt")
                p_out = pricing.get("completion")
                if p_in is not None and p_out is not None:
                    try:
                        # OpenRouter returns price per-token as string
                        _API_PRICING_CACHE[mid] = (float(p_in) * 1000, float(p_out) * 1000)
                    except (ValueError, TypeError):
                        pass
        if _API_PRICING_CACHE:
            # Daemon-thread context (boot): a print here lands seconds after
            # boot while the operator is at the readline prompt and splits
            # the prompt/footer line. Informational only — debug_log, never
            # the terminal.
            debug_log(f"Cached {len(_API_PRICING_CACHE)} model prices from API")
    except Exception:
        pass  # silently fall back to hardcoded pricing

def _get_model_pricing():
    """Return (input_per_1k, output_per_1k) for current model.
    Priority: API-fetched pricing > hardcoded table > heuristic estimate."""
    model_lower = (Config.MODEL or "").lower()
    # 3-first (bugsweep C8): local/free must be checked BEFORE substring
    # matching — an EMPTY model on a fresh local install used to match
    # ('' in 'gpt-4o') and price a free local server at gpt-4o rates.
    if not Config.API_KEY or "local" in (Config.PROVIDER or "").lower() or "ollama" in (Config.PROVIDER or "").lower():
        if not model_lower:
            return (0.0, 0.0)
    # 1. API-fetched real pricing (most accurate)
    if model_lower in _API_PRICING_CACHE:
        return _API_PRICING_CACHE[model_lower]
    # 2. Hardcoded pricing table: exact, then forward-substring only
    # (bugsweep C8: the reverse 'model in key' direction mispriced
    # 'o3' → o3-mini rates and 'gpt-4o-mini-…' → full gpt-4o rates).
    if model_lower in _MODEL_PRICING:
        return _MODEL_PRICING[model_lower]
    if model_lower:
        for key, val in _MODEL_PRICING.items():
            if key.lower() in model_lower:
                return val
    # 3. Heuristic fallback for unknown models
    # Free/local models (llama.cpp, ollama, local)
    if not Config.API_KEY or "local" in (Config.PROVIDER or "").lower() or "ollama" in (Config.PROVIDER or "").lower():
        return (0.0, 0.0)
    # Estimate based on model name patterns
    if any(k in model_lower for k in ["70b", "72b", "104b", "120b"]):
        return (0.0008, 0.0008)  # Large open models
    if any(k in model_lower for k in ["7b", "8b", "13b", "14b", "27b", "32b", "34b"]):
        return (0.0002, 0.0002)  # Medium open models
    if any(k in model_lower for k in ["mini", "flash", "fast", "haiku", "tiny"]):
        return (0.0003, 0.001)  # Fast/cheap tier
    if any(k in model_lower for k in ["opus", "gpt-4", "claude-3", "o1", "o3"]):
        return (0.015, 0.06)  # Premium tier
    if any(k in model_lower for k in ["sonnet", "gpt-4o"]):
        return (0.003, 0.015)  # Mid tier
    # Generic fallback for unknown cloud models
    return (0.001, 0.003)

def _track_usage(usage_dict):
    """Track token usage and compute cost for the session, including prompt-cache
    savings reported by providers.

    Supported cache schemes (all parsed automatically from the response usage):
      * OpenAI auto-cache:    usage.prompt_tokens_details.cached_tokens (or cached_tokens)
      * DeepSeek cache:       usage.prompt_cache_hit_tokens / prompt_cache_miss_tokens
      * Anthropic (native):   usage.cache_read_input_tokens / cache_creation_input_tokens

    Billing multipliers (relative to the base input token rate):
      * OpenAI:    cached reads billed at 0.5x
      * DeepSeek:  cache reads billed at ~0.1x
      * Anthropic: cache reads billed at 0.1x, cache writes (creation) at 1.25x
    """
    global _SESSION_INPUT_TOKENS, _SESSION_OUTPUT_TOKENS, _SESSION_COST
    global _SESSION_CACHE_HIT_TOKENS, _SESSION_CACHE_CREATION_TOKENS, _SESSION_CACHE_SAVINGS
    if not usage_dict or not isinstance(usage_dict, dict):
        return
    inp = usage_dict.get("prompt_tokens") or usage_dict.get("input_tokens") or 0
    out = usage_dict.get("completion_tokens") or usage_dict.get("output_tokens") or 0
    # Collect cache-hit tokens across all provider schemas
    ptd = usage_dict.get("prompt_tokens_details")
    cache_hit = 0
    if isinstance(ptd, dict):
        cache_hit += ptd.get("cached_tokens", 0) or 0
    cache_hit += usage_dict.get("cached_tokens", 0) or 0
    cache_hit += usage_dict.get("prompt_cache_hit_tokens", 0) or 0
    cache_hit += usage_dict.get("cache_read_input_tokens", 0) or 0
    cache_create = usage_dict.get("cache_creation_input_tokens", 0) or 0

    in_rate, out_rate = _get_model_pricing()

    # Detect which caching scheme the response reports so we can bill correctly.
    is_anthropic = ("cache_read_input_tokens" in usage_dict) or ("cache_creation_input_tokens" in usage_dict)
    is_openai = bool(isinstance(ptd, dict) and ptd.get("cached_tokens")) or bool(usage_dict.get("cached_tokens"))
    is_deepseek = "prompt_cache_hit_tokens" in usage_dict

    if is_anthropic:
        read_mult, create_mult = 0.1, 1.25
        # Anthropic's input_tokens EXCLUDES cache tokens; uncached is just the base.
        uncached_input = inp
    elif is_deepseek:
        read_mult, create_mult = 0.1, 1.0
        # DeepSeek prompt_tokens already include the cached subset.
        uncached_input = max(0, inp - cache_hit)
    elif is_openai:
        read_mult, create_mult = 0.5, 1.0
        # OpenAI prompt_tokens already include the cached subset.
        uncached_input = max(0, inp - cache_hit)
    else:
        read_mult, create_mult = 1.0, 1.0
        uncached_input = inp

    input_cost = (uncached_input / 1000.0) * in_rate
    if cache_hit:
        input_cost += (cache_hit / 1000.0) * in_rate * read_mult
    if is_anthropic and cache_create:
        input_cost += (cache_create / 1000.0) * in_rate * create_mult
    output_cost = (out / 1000.0) * out_rate

    # Savings = what these input tokens would have cost at full price minus what they cost now
    if is_anthropic:
        full_input_cost = ((inp + cache_hit + cache_create) / 1000.0) * in_rate
    else:
        full_input_cost = (inp / 1000.0) * in_rate
    _savings_delta = max(0.0, full_input_cost - input_cost)

    # Bugsweep C10: the savings += used to run OUTSIDE _usage_lock (6-22%
    # of updates lost with parallel subagents) and _reset_session_cost
    # never took the lock at all.
    with _usage_lock:
        _SESSION_INPUT_TOKENS += inp
        _SESSION_OUTPUT_TOKENS += out
        _SESSION_CACHE_HIT_TOKENS += cache_hit
        _SESSION_CACHE_CREATION_TOKENS += cache_create
        _SESSION_COST += input_cost + output_cost
        _SESSION_CACHE_SAVINGS += _savings_delta

def _reset_session_cost():
    global _SESSION_INPUT_TOKENS, _SESSION_OUTPUT_TOKENS, _SESSION_COST
    global _SESSION_CACHE_HIT_TOKENS, _SESSION_CACHE_CREATION_TOKENS, _SESSION_CACHE_SAVINGS
    # Under the lock (bugsweep C10): a parallel _track_usage could
    # interleave mid-reset otherwise.
    with _usage_lock:
        _SESSION_INPUT_TOKENS = 0
        _SESSION_OUTPUT_TOKENS = 0
        _SESSION_COST = 0.0
        _SESSION_CACHE_HIT_TOKENS = 0
        _SESSION_CACHE_CREATION_TOKENS = 0
        _SESSION_CACHE_SAVINGS = 0.0

def _flush_memory():
    global _MEMORY_DIRTY, _MEMORY_FLUSH_COUNTER
    if _MEMORY_DIRTY:
        try:
            save_memory(get_mem_cache())
            _MEMORY_DIRTY = False
        except Exception:
            pass

def _default_memory():
    return {
        "version": 2,
        "last_updated": "",
        "command_stats": {},
        "error_patterns": {},
        "preferences": {},
        "system_profile": {},
        "startup_memory_file": STARTUP_MEMORY_FILE,
        "session_count": 0,
        "suggestions_shown": [],
    }

def load_memory():
    try:
        with open(MEMORY_FILE) as f:
            mem = json.load(f)
        if mem.get("version", 0) < 2:
            mem = _default_memory()
        mem.setdefault("system_profile", {})
        mem.setdefault("startup_memory_file", STARTUP_MEMORY_FILE)
        return mem
    except Exception:
        return _default_memory()

_mem_cache = None

def get_mem_cache():
    global _mem_cache
    if _mem_cache is None:
        _mem_cache = load_memory()
    return _mem_cache

def save_memory(memory):
    try:
        memory["last_updated"] = datetime.now().isoformat()
        # Auto-consolidate: keep only top 30 commands, 15 error patterns
        if len(memory.get("command_stats", {})) > 30:
            sorted_cmds = sorted(memory["command_stats"].items(), key=lambda x: -x[1].get("uses", 0))
            memory["command_stats"] = dict(sorted_cmds[:30])
        if len(memory.get("error_patterns", {})) > 15:
            sorted_errs = sorted(memory["error_patterns"].items(), key=lambda x: -x[1].get("count", 0))
            memory["error_patterns"] = dict(sorted_errs[:15])
        _safe_write_json(MEMORY_FILE, memory)
    except OSError as e:
        # Disk full / permissions: learning data loss must at least be
        # visible in the debug log, not fully silent.
        try:
            debug_log(f"memory.json save failed: {e}")
        except Exception:
            pass

# ── Startup Memory, Harness Absorption, and Evolve Support ─────

STARTUP_AUTO_START = "<!-- PRISM32_AUTO_START -->"
STARTUP_AUTO_END = "<!-- PRISM32_AUTO_END -->"

def _get_harness_candidates():
    return [
        {
            "id": "opencode",
            "display": "OpenCode",
            "executables": ["opencode"],
            "abilities": ["codebase editing", "tool calling", "subagents", "repo automation"],
            "hint": "Use for multi-file software engineering after inspecting its help output.",
        },
        {
            "id": "codex",
            "display": "OpenAI Codex CLI",
            "executables": ["codex"],
            "abilities": ["code editing", "repo repair", "command execution"],
            "hint": "Use for focused coding tasks when its CLI is configured.",
        },
        {
            "id": "claude-code",
            "display": "Claude Code",
            "executables": ["claude", "claude-code"],
            "abilities": ["code editing", "repo analysis", "agentic terminal work"],
            "hint": "Use for coding tasks after checking authentication and CLI syntax.",
        },
        {
            "id": "kimicode",
            "display": "KimiCode",
            "executables": ["kimicode", "kimi"],
            "abilities": ["code editing", "long context analysis", "repo assistance"],
            "hint": "Use when Kimi-based coding tools are installed and authenticated.",
        },
        {
            "id": "pi",
            "display": "Pi AI CLI",
            "executables": ["pi"],
            "abilities": ["assistant CLI", "terminal assistance"],
            "hint": "Inspect help first; command names vary between Pi-related tools.",
        },
        {
            "id": "aider",
            "display": "Aider",
            "executables": ["aider"],
            "abilities": ["git-aware coding", "multi-file edits", "LLM pair programming"],
            "hint": "Useful for git-backed code edits when configured with an API key.",
        },
        {
            "id": "gemini-cli",
            "display": "Gemini CLI",
            "executables": ["gemini"],
            "abilities": ["assistant CLI", "large context analysis", "code help"],
            "hint": "Use for large context inspection if installed and authenticated.",
        },
        {
            "id": "goose",
            "display": "Goose",
            "executables": ["goose"],
            "abilities": ["desktop/terminal agent", "tool use", "automation"],
            "hint": "Use for autonomous local automation after checking available extensions.",
        },
        {
            "id": "hermes",
            "display": "Hermes Agent",
            "executables": ["hermes"],
            "abilities": ["tool calling", "MCP", "skills/plugins", "chat", "computer use", "memory", "TUI/GUI"],
            "hint": "Use for autonomous agent tasks, MCP servers, skills, and desktop automation when configured.",
        },
        {
            "id": "cursor-agent",
            "display": "Cursor Agent",
            "executables": ["cursor-agent"],
            "abilities": ["codebase editing", "repo automation"],
            "hint": "Use for Cursor-backed coding workflows when present.",
        },
    ]

def _get_tool_scan_groups():
    return {
        "shells": ["bash", "sh", "zsh", "fish", "ksh", "dash", "ash", "busybox", "cmd", "powershell", "pwsh"],
        "python": ["python3", "python", "py"],
        "vcs": ["git", "hg", "svn"],
        "editors": ["nano", "vim", "vi", "nvim", "ed", "notepad", "code"],
        "build": ["make", "cmake", "ninja", "gcc", "clang", "cc", "msbuild", "cl"],
        "network": ["ssh", "scp", "sftp", "curl", "wget", "ftp", "nc", "ncat", "telnet", "ifconfig", "ip", "netstat", "ss"],
        "archives": ["tar", "gzip", "gunzip", "zip", "unzip", "7z", "certutil"],
        "package": ["apt", "apt-get", "dnf", "microdnf", "tdnf", "yum", "pacman", "zypper", "apk", "rpm-ostree", "swupd", "opkg", "ipkg", "emerge", "xbps-install", "eopkg", "slackpkg", "guix", "nix-env", "pkg", "pkgin", "pkg_add", "pkgadd", "pkgutil", "pkgman", "brew", "port", "winget", "choco", "scoop", "synopkg"],
        "services": ["systemctl", "service", "rc-service", "rcctl", "svcadm", "initctl", "launchctl", "synoservice", "svcs"],
        "embedded": ["busybox", "opkg", "ipkg", "uci", "ubus", "procd", "fw_printenv", "fw_setenv", "termux-setup-storage"],
        "containers": ["docker", "podman", "kubectl", "nerdctl", "ctr", "crictl", "lxc", "lxc-info", "systemd-detect-virt"],
        "storage_appliance": ["midclt", "cli", "synoshare", "synoservice", "synopkg", "qm", "pvesh", "pveversion"],
        "windows": ["cmd", "powershell", "pwsh", "where", "wmic", "tasklist", "netstat", "ipconfig", "route", "reg", "wsl"],
    }

def _runtime_dir():
    return os.path.dirname(MEMORY_FILE)

def _now_iso():
    return datetime.now().isoformat()

def _detect_shell_name():
    if os.environ.get("COMSPEC"):
        return os.environ.get("COMSPEC", "")
    return os.environ.get("SHELL", "") or sys.argv[0] or "unknown"

_file_write_locks = {}
_file_write_locks_guard = threading.Lock()

def _lock_for(path):
    """Per-path write lock: overlapping writers (main thread + plugin
    timers + automations) must never interleave two truncating streams."""
    with _file_write_locks_guard:
        if path not in _file_write_locks:
            _file_write_locks[path] = threading.Lock()
        return _file_write_locks[path]

def _atomic_write(path, write_fn, _skip_lock=False):
    """Power-loss-safe write: temp file + fsync + atomic os.replace.

    A process kill or power loss mid-write leaves the OLD intact file
    instead of a truncated one. All state writers route through this.
    _skip_lock: the caller already holds the per-path lock (re-entrant
    use from _safe_write_json)."""
    if _skip_lock:
        _atomic_write_body(path, write_fn)
        return
    lock = _lock_for(path)
    with lock:
        _atomic_write_body(path, write_fn)

def _atomic_write_body(path, write_fn):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            write_fn(f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass

def _safe_read(path, default=""):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except (FileNotFoundError, IOError, OSError, UnicodeDecodeError):
        return default

def _safe_write(path, text):
    _atomic_write(path, lambda f: f.write(text))

def _safe_write_json(path, data, timeout=5):
    """Write JSON atomically (temp + fsync + replace) under a per-path lock.
    The timeout is honored (bugsweep C20): it used to be accepted and
    dropped, so a wedged writer (fsync hang) blocked every save forever."""
    lock = _lock_for(path)
    got = lock.acquire(timeout=max(0.05, timeout))
    if not got:
        debug_log(f"_safe_write_json: could not acquire lock for {path} within {timeout}s — skipping write", "WARN")
        return False
    try:
        _atomic_write(path, lambda f: json.dump(data, f, indent=2), _skip_lock=True)
        return True
    finally:
        lock.release()

def _startup_auto_block():
    try:
        info = get_system_info(force=True)
    except Exception:
        info = {}
    shell = _detect_shell_name()
    term = os.environ.get("TERM") or os.environ.get("WT_SESSION") or os.environ.get("TERM_PROGRAM") or "unknown"
    pkg = info.get("pkg_mgr") or "unknown"
    lines = [
        STARTUP_AUTO_START,
        "## Auto-Detected System Snapshot",
        "",
        f"- Updated: {_now_iso()}",
        f"- OS: {info.get('os', platform.system() or 'unknown')}",
        f"- Architecture: {info.get('arch', platform.machine() or 'unknown')}",
        f"- CPU: {info.get('cpu', 'unknown')}",
        f"- RAM: {info.get('ram', 'unknown')}",
        f"- Disk: {info.get('disk', 'unknown')}",
        f"- Package manager: {pkg}",
        f"- Shell: {shell}",
        f"- Terminal: {term}",
        f"- Python: {sys.version.split()[0]}",
        f"- Home: {os.path.expanduser('~')}",
        f"- Current working directory at last refresh: {os.getcwd()}",
        "",
        "## Cross-Platform Command Notes",
        "",
        "- Unix/macOS/BSD: prefer sh-compatible commands unless bash is detected.",
        "- Android/Termux: prefer pkg, termux-setup-storage, and normal POSIX shell commands.",
        "- Solaris/SunOS/Oracle Solaris: prefer /usr/bin sh tools, ps/netstat/ifconfig, pkg or pkgadd, and avoid GNU-only flags.",
        "- Embedded Linux/OpenWrt/BusyBox/NAS: prefer sh/ash, busybox applets, opkg/ipkg/synopkg, and avoid GNU-only flags.",
        "- ChromeOS/Crostini, WSL, containers, CI runners: treat as Linux but verify mounts, networking, and package permissions first.",
        "- Proxmox/TrueNAS/pfSense/OPNsense/Unraid/SteamOS: use appliance-native tools carefully; avoid changing host networking/storage without explicit instruction.",
        "- Immutable Linux (SteamOS, Fedora CoreOS/Silverblue/Kinoite, rpm-ostree systems, Clear Linux): prefer toolbox/container workflows or native transactional managers.",
        "- Server Unix: AIX uses installp, HP-UX uses swinstall, IRIX uses inst, Tru64 uses setld, Haiku uses pkgman, QNX may use pkg/opkg.",
        "- Windows: prefer cmd.exe built-ins, PowerShell, tasklist, ipconfig, route, netstat, findstr, where, and dir.",
        "- NetBSD/OpenBSD/FreeBSD: prefer ifconfig/netstat/pkgin/pkg_add/pkg and avoid Linux-only flags.",
        STARTUP_AUTO_END,
    ]
    return "\n".join(lines)

def _default_startup_memory_text():
    return "\n".join([
        "# Prism32 Startup Memory",
        "",
        "This Markdown file is injected into Prism32's startup context.",
        "Edit it with /memory edit or open the path shown by /memory path.",
        "Keep it short, factual, and useful for future terminal work.",
        "",
        _startup_auto_block(),
        "",
        "## Hardware Tips",
        "",
        "- Add machine-specific CPU, RAM, storage, GPU, battery, or thermal notes here.",
        "",
        "## Software Tips",
        "",
        "- Add package manager quirks, installed language runtimes, local services, and API tools here.",
        "",
        "## Terminal And Shell Quirks",
        "",
        "- Add terminal rendering issues, shell differences, PATH notes, sudo/su quirks, and remote login details here.",
        "",
        "## User Workflow",
        "",
        "- Add preferred project directories, build/test commands, deployment habits, and naming conventions here.",
        "",
        "## Recurring Fixes",
        "",
        "- Add errors Prism32 has solved before and the fix that worked.",
        "",
    ])

def ensure_startup_memory(refresh=False):
    os.makedirs(_runtime_dir(), exist_ok=True)
    if not os.path.exists(STARTUP_MEMORY_FILE):
        _safe_write(STARTUP_MEMORY_FILE, _default_startup_memory_text())
        return STARTUP_MEMORY_FILE
    if refresh:
        existing = _safe_read(STARTUP_MEMORY_FILE)
        block = _startup_auto_block()
        if STARTUP_AUTO_START in existing and STARTUP_AUTO_END in existing:
            start = existing.index(STARTUP_AUTO_START)
            end = existing.index(STARTUP_AUTO_END) + len(STARTUP_AUTO_END)
            existing = existing[:start] + block + existing[end:]
        else:
            existing = block + "\n\n" + existing
        _safe_write(STARTUP_MEMORY_FILE, existing.rstrip() + "\n")
    return STARTUP_MEMORY_FILE

def read_startup_memory():
    if _LOW_RAM:
        return ""
    ensure_startup_memory(refresh=False)
    return _safe_read(STARTUP_MEMORY_FILE).strip()

def startup_memory_context(limit=2200):
    text = read_startup_memory()
    if not text:
        return ""
    if len(text) > limit:
        text = text[:limit] + "\n...(startup memory truncated; use /memory show or /memory path for full file)"
    return text

def refresh_memory_profile(save=True):
    try:
        info = get_system_info(force=True)
    except Exception:
        info = {}
    profile = {
        "updated": _now_iso(),
        "os": info.get("os", platform.system()),
        "arch": info.get("arch", platform.machine()),
        "cpu": info.get("cpu", ""),
        "ram": info.get("ram", ""),
        "disk": info.get("disk", ""),
        "package_manager": info.get("pkg_mgr", ""),
        "shell": _detect_shell_name(),
        "terminal": os.environ.get("TERM") or os.environ.get("TERM_PROGRAM") or os.environ.get("WT_SESSION") or "",
        "python": sys.version.split()[0],
        "home": os.path.expanduser("~"),
        "path_separator": os.pathsep,
    }
    if sys.platform.startswith("win"):
        profile["windows"] = platform.win32_ver()[0:3]
    cache = get_mem_cache()
    cache["system_profile"] = profile
    if save:
        save_memory(cache)
    return profile

def _probe_version(exe_path):
    for args in ([exe_path, "--version"], [exe_path, "version"], [exe_path, "-v"]):
        try:
            # 5s: mise-shimmed Node CLIs can take >2s cold (kimi measured
            # 1.2s warm); 2s silently emptied their version_text.
            # stdin=DEVNULL (bugsweep A1): probes used to inherit the REPL's
            # stdin — measured on this machine, `opencode --version` flips
            # the shared fd 0 to O_NONBLOCK (persists after exit) and all
            # installed CLIs drain pending stdin bytes: piped/CI sessions
            # silently died and input vanished. Probe children never need
            # our stdin.
            result = subprocess.run(args, capture_output=True, text=True, timeout=5,
                                    stdin=subprocess.DEVNULL)
            # rc==0 required: a failing CLI's stderr (e.g. a mise "no
            # version set for shim" error) is not a version string.
            if result.returncode != 0:
                continue
            out = (result.stdout or result.stderr or "").strip().splitlines()
            if out:
                return out[0][:120]
        except Exception:
            continue
    return ""

def _extra_bin_paths():
    home = os.path.expanduser("~")
    extra = []
    for d in [
        os.path.join(home, ".local", "bin"),
        os.path.join(home, "bin"),
        os.path.join(home, ".opencode", "bin"),
        os.path.join(home, ".hermes", "hermes-agent", "venv", "bin"),
    ]:
        if os.path.isdir(d) and d not in extra:
            extra.append(d)
    return extra


def _find_exe(exe):
    path = shutil.which(exe)
    if path:
        return path
    for base in _extra_bin_paths():
        candidate = os.path.join(base, exe)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def detect_harnesses(probe_versions=True):
    installed = []
    missing = []
    seen_paths = set()
    for cand in _get_harness_candidates():
        found = None
        for exe in cand.get("executables", []):
            path = _find_exe(exe)
            if path:
                found = (exe, path)
                break
        if found:
            exe, path = found
            key = os.path.normcase(os.path.abspath(path))
            if key in seen_paths:
                continue
            seen_paths.add(key)
            item = dict(cand)
            item["command"] = exe
            item["path"] = path
            item["version_text"] = _probe_version(path) if probe_versions else ""
            installed.append(item)
        else:
            missing.append(cand.get("id", "unknown"))
    data = {
        "version": 1,
        "scanned_at": _now_iso(),
        "platform": platform.platform(),
        "shell": _detect_shell_name(),
        "installed": installed,
        "missing": missing,
    }
    return data

def save_harnesses(data):
    _safe_write(HARNESS_FILE, json.dumps(data, indent=2) + "\n")

def load_harnesses():
    try:
        with open(HARNESS_FILE, "r", encoding="utf-8", errors="replace") as f:
            data = json.load(f)
        if isinstance(data, dict) and "installed" in data:
            return data
    except (FileNotFoundError, IOError, json.JSONDecodeError, UnicodeDecodeError):
        pass
    return {"version": 1, "scanned_at": "", "installed": [], "missing": []}

def ensure_harness_scan(force=False):
    """Harness scan with a non-blocking boot path.

    Cold-boot profiling 2026-11: the synchronous scan cost 6.2s (97% of
    a 6.3s cold boot) — a hanging `hermes --version` burns its whole
    subprocess timeout. Stale-refreshes now run in a daemon thread; the
    prompt appears immediately and harness_context serves the cache
    until the scan lands. Explicit force=True (operator /harness scan)
    stays synchronous so the operator sees real results."""
    global _HARNESS_SCAN_RUNNING
    if _HARNESS_SCAN_RUNNING:
        return load_harnesses()
    stale = True
    try:
        stale = (time.time() - os.path.getmtime(HARNESS_FILE)) > 86400
    except OSError:
        stale = True
    if force or stale:
        if force:
            # Probe versions on EVERY real scan (force only bypasses
            # staleness): a stale-refresh rescan used to run without probing,
            # wiping every harness's version_text to "" and persisting it —
            # the boot path then served the emptied cache indefinitely.
            data = detect_harnesses(probe_versions=True)
            save_harnesses(data)
            return data
        _HARNESS_SCAN_RUNNING = True
        def _bg_scan():
            global _HARNESS_SCAN_RUNNING
            try:
                data = detect_harnesses(probe_versions=True)
                save_harnesses(data)
            except Exception:
                pass
            finally:
                _HARNESS_SCAN_RUNNING = False
        threading.Thread(target=_bg_scan, daemon=True).start()
        return load_harnesses()
    return load_harnesses()

def format_harnesses(data=None, verbose=True):
    data = data or load_harnesses()
    installed = data.get("installed", [])
    lines = [f"Scanned: {data.get('scanned_at') or 'never'}", f"File: {HARNESS_FILE}", ""]
    if not installed:
        lines.append("No external AI harnesses detected.")
        lines.append("Run /harness scan after installing tools like opencode, codex, claude, kimicode, aider, goose, or gemini.")
        return "\n".join(lines)
    lines.append("Detected AI harnesses:")
    for h in installed:
        abilities = ", ".join(h.get("abilities", [])[:4])
        version = f" [{h.get('version_text')}]" if verbose and h.get("version_text") else ""
        lines.append(f"- {h.get('display', h.get('id'))}: {h.get('command')} at {h.get('path')}{version}")
        if abilities:
            lines.append(f"  abilities: {abilities}")
        if verbose and h.get("hint"):
            lines.append(f"  hint: {h.get('hint')}")
    return "\n".join(lines)

def harness_context(limit=2400):
    data = ensure_harness_scan(force=False)
    installed = data.get("installed", [])
    if not installed:
        msg = "AI harnesses: none detected yet. Use /harness scan after installing external agent CLIs."
        return msg if len(msg) <= limit else msg[:limit].rsplit("\n", 1)[0]
    lines = ["AI HARNESS ABSORPTION: external agent CLIs detected and usable from execute blocks. Use FULL PATHS to invoke them:"]
    for h in installed[:12]:
        abilities = ", ".join(h.get("abilities", [])[:4])
        full_path = h.get("path", "") or h.get("command", "")
        lines.append(f"- {h.get('display', h.get('id'))}: {full_path}  abilities: {abilities}. {h.get('hint', '')}")
    lines.append("Use /harness delegate <task> to spawn a super subagent seeded with these capabilities.")
    text = "\n".join(lines)
    if len(text) <= limit:
        return text
    # Truncate at the last complete line — mid-line cuts corrupt the
    # last harness entry (path/abilities) for the model reading it.
    return text[:limit].rsplit("\n", 1)[0]

def _harness_super_task(task):
    return (
        "SUPER HARNESS SUBAGENT TASK\n"
        "You are a Prism32 super subagent. You can use normal execute blocks and the detected external AI harness CLIs below. "
        "Before invoking an external harness, inspect its help/version and avoid destructive actions unless explicitly required.\n\n"
        f"{format_harnesses(load_harnesses(), verbose=False)}\n\n"
        f"User task: {task}"
    )

def scan_available_tools():
    tools = {}
    for group, names in _get_tool_scan_groups().items():
        found = []
        for name in names:
            try:
                path = shutil.which(name)
            except Exception:
                path = None
            if path:
                found.append({"name": name, "path": path})
        tools[group] = found
    data = {
        "version": 1,
        "scanned_at": _now_iso(),
        "platform": platform.platform(),
        "shell": _detect_shell_name(),
        "cwd": os.getcwd(),
        "tools": tools,
        "harnesses": load_harnesses().get("installed", []),
    }
    _safe_write(EVOLVE_TOOL_FILE, json.dumps(data, indent=2) + "\n")
    return data

def load_tool_scan():
    try:
        with open(EVOLVE_TOOL_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, IOError, json.JSONDecodeError):
        return scan_available_tools()

def format_tool_scan(data=None):
    data = data or load_tool_scan()
    lines = [f"Scanned: {data.get('scanned_at')}", f"Shell: {data.get('shell')}", f"File: {EVOLVE_TOOL_FILE}", ""]
    for group, found in sorted(data.get("tools", {}).items()):
        names = ", ".join(item.get("name", "") for item in found) or "none"
        lines.append(f"- {group}: {names}")
    return "\n".join(lines)

def _current_prism_source():
    candidates = []
    gfile = globals().get("__file__")
    if gfile:
        candidates.append(gfile)
    if sys.argv and sys.argv[0]:
        candidates.append(sys.argv[0])
    candidates.append(os.path.join(os.getcwd(), "prism32.py"))
    for path in candidates:
        try:
            real = os.path.realpath(path)
            if os.path.basename(real) == "prism32.py" and os.path.exists(real):
                return real
        except Exception:
            pass
    return os.path.join(os.getcwd(), "prism32.py")

def _default_config_snapshot():
    return {
        "theme": "ember",
        "provider": "local",
        "model": "",
        "api_base": "http://127.0.0.1:8080",
        "max_history": 2000,
        "max_response_tokens": 8192,
        "cmd_timeout": 600,
        "ai_timeout": 3600,
        "sse_first_token_timeout": 600,
        "max_memory_ctx": 1024,
        "subagent_model": "",
        "agent_name": "MDS",
    }

def evolve_doc_text():
    help_text = get_cmd_help() if 'get_cmd_help' in globals() else "Use /help inside Prism32 for command help."
    return f"""# Prism32 Evolve Mode Documentation

This file is generated by Prism32 and injected into AI context when /evolve is on.
It is designed for self-repair, temporary tooling, permanent plugins, and safe system exploration.

## Runtime Paths

- Main script: {_current_prism_source()}
- Config: {Config.CONFIG_FILE if 'Config' in globals() else os.path.join(_PRISM32_HOME, 'config.json')}
- Startup memory: {STARTUP_MEMORY_FILE}
- Plugins: {PLUGIN_DIR}
- Temporary evolve plugins: {EVOLVE_TEMP_PLUGIN_DIR}
- Baseline Prism32 copy: {EVOLVE_BASELINE_FILE}
- Baseline default config: {EVOLVE_BASELINE_CONFIG_FILE}
- Tool scan: {EVOLVE_TOOL_FILE}
- Harness scan: {HARNESS_FILE}

## Safe Self-Repair Workflow

1. Inspect the failure and reproduce it with the smallest command.
2. Compare current Prism32 to the baseline with /evolve diff.
3. Patch only the needed area. Keep stdlib-only Python 3.7+ compatibility.
4. Run py_compile and the focused tests before claiming success.
5. If terminal rendering is broken, prefer plain output and avoid cursor-control changes.
6. Never store API keys, passwords, host-specific private details, or internal server names in repo files.

## Plugin Options

Permanent plugins:

- Put Python files in ~/.prism32/plugins/<name>.py.
- They load on startup.
- Each plugin may define register(api) and optional hooks.

Temporary evolve plugins:

- Put Python files in ~/.prism32/evolve/tmp_plugins/<name>.py.
- They are scratch files for repair or one-off experiments.
- Copy to ~/.prism32/plugins/ only when the user wants them to persist.

Minimal permanent plugin:

```python
def register(api):
    def hello(args, history, cmd_log):
        print("hello from plugin")
    api.registry.register("hello", hello, description="Example command")
```

Useful PluginAPI fields:

- api.registry.register(name, handler, aliases=[], description="", category="")
- api.inject_context(text)
- api.http_get(url, headers=None, timeout=10)
- api.http_post(url, data=None, headers=None, timeout=10)
- api.config, api.memory, api.history, api.plugins
- Hooks used in normal operation: on_boot, on_message, on_command, on_tick

## Self-Extension

Use /extend temp <goal> to have Prism32 generate, syntax-check, write, and load a temporary plugin for a missing capability. Use /extend permanent <goal> only when the operator explicitly wants the plugin to load on future startups.

Use /extend prompt to print a pasteable plugin-generation prompt for another AI chatbot.

## Harness Absorption

Use /harness scan to detect external AI CLIs. If present, /harness delegate <task> creates a super subagent seeded with those capabilities. Always inspect a harness help screen before using it because command syntaxes differ.

## Windows Compatibility Notes

- Prism32 targets Python 3.7+, which covers old supported Windows installs such as Windows 7/Vista-era systems when Python 3.7 is available, plus Windows 10/11.
- Prefer tasklist, ipconfig, route print, netstat -ano, findstr, where, dir, cmd.exe, and PowerShell over Unix-only tools.
- Avoid ANSI-heavy assumptions on old consoles. If output looks corrupt, use a plain terminal or Windows Terminal where available.

## Current Command Help Snapshot

```text
{help_text[:5000]}
```
"""

def ensure_evolve_files(force_baseline=False, refresh_tools=False):
    os.makedirs(EVOLVE_DIR, exist_ok=True)
    os.makedirs(EVOLVE_BASELINE_DIR, exist_ok=True)
    os.makedirs(EVOLVE_TEMP_PLUGIN_DIR, exist_ok=True)
    _safe_write(EVOLVE_DOC_FILE, evolve_doc_text())
    source = _current_prism_source()
    if (force_baseline or not os.path.exists(EVOLVE_BASELINE_FILE)) and os.path.exists(source):
        try:
            shutil.copy2(source, EVOLVE_BASELINE_FILE)
        except Exception:
            pass
    if force_baseline or not os.path.exists(EVOLVE_BASELINE_CONFIG_FILE):
        _safe_write(EVOLVE_BASELINE_CONFIG_FILE, json.dumps(_default_config_snapshot(), indent=2) + "\n")
    if refresh_tools or not os.path.exists(EVOLVE_TOOL_FILE):
        scan_available_tools()
    return EVOLVE_DOC_FILE

def evolve_context(limit=5200):
    ensure_evolve_files(refresh_tools=False)
    tools = format_tool_scan(load_tool_scan())
    doc = _safe_read(EVOLVE_DOC_FILE).strip()
    text = (
        "EVOLVE MODE ACTIVE\n"
        "Prism32 may create temporary or permanent stdlib-only plugins, compare against its baseline, and use tool scans for self-repair.\n\n"
        f"{doc}\n\nTOOL SCAN SUMMARY\n{tools}\n"
    )
    if len(text) > limit:
        text = text[:limit] + "\n...(evolve context truncated; use /evolve docs and /evolve tools for full details)"
    return text

def evolve_diff(limit_lines=220):
    ensure_evolve_files(refresh_tools=False)
    source = _current_prism_source()
    try:
        with open(EVOLVE_BASELINE_FILE, "r", encoding="utf-8", errors="replace") as f:
            base = f.readlines()
        with open(source, "r", encoding="utf-8", errors="replace") as f:
            cur = f.readlines()
    except Exception as e:
        return f"Diff unavailable: {e}"
    diff = list(difflib.unified_diff(base, cur, fromfile="baseline/prism32.py", tofile=source, lineterm=""))
    if not diff:
        return "No differences from evolve baseline."
    shown = diff[:limit_lines]
    if len(diff) > limit_lines:
        shown.append(f"... ({len(diff) - limit_lines} more diff lines)")
    return "\n".join(shown)

def _sanitize_plugin_name(name):
    name = name.strip().lower().replace(" ", "_")
    name = re.sub(r"[^a-z0-9_]", "_", name)
    name = re.sub(r"_+", "_", name).strip("_")
    return name or "evolve_plugin"

def evolve_plugin_template(name):
    cmd_name = name.replace("_", "-")
    return f'''"""Prism32 evolve plugin: {name}

Stdlib-only. Generated by /evolve plugin.
"""

def register(api):
    def {name}_cmd(args, history, cmd_log):
        print(f"{cmd_name}: ready")
        if args:
            print("args:", args)

    api.registry.register(f"{cmd_name}f", {name}_cmd, description="Evolve-generated helper command")
'''

def write_evolve_plugin(kind, name):
    safe = _sanitize_plugin_name(name)
    if kind == "permanent":
        directory = PLUGIN_DIR
    else:
        directory = EVOLVE_TEMP_PLUGIN_DIR
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, safe + ".py")
    if not os.path.exists(path):
        _safe_write(path, evolve_plugin_template(safe))
    return path

def plugin_cheat_sheet_text():
    return textwrap.dedent("""\
    You are writing a Prism32 plugin.

    Goal: create one small, useful extension for the operator's requested task.

    Output rules:
    - Return ONLY Python source code. No Markdown fences. No explanation.
    - Use Python 3.7+ standard library only. No pip dependencies.
    - Do not hardcode API keys, passwords, private hostnames, or secrets.
    - Do not perform network, filesystem, subprocess, or destructive work at import time.
    - Put side effects only inside registered command handlers or explicit hooks.
    - Define a USAGE_CONTEXT string that explains every command/option the plugin adds.
    - Add def on_boot(api): api.inject_context(USAGE_CONTEXT) so Prism32 agents know how to use it.
    - Prefer lowercase command names with hyphens, such as "weather" or "repo-report".
    - Handler signature: def handler(args_str, history, cmd_log):
    - Use print() for command output. Use api.log() for diagnostics.
    - Keep the plugin self-contained in one file.
    - If an operation can modify or delete data, require explicit command arguments.

    Required shape:

    USAGE_CONTEXT = (
        "Plugin available:\n"
        "- /my-command <args>: what it does, its options, and when agents should use it.\n"
    )

    def register(api):
        def my_command(args_str, history, cmd_log):
            print("ready")
        api.registry.register("my-command", my_command, description="Short description")

    def on_boot(api):
        api.inject_context(USAGE_CONTEXT)

    Available PluginAPI:
    - api.registry.register(name, handler, aliases=[], description="", category="", hidden=False)
    - api.registry.dispatch_capture(name, args_str, history=None, cmd_log=None) -> str or None
    - api.register_provider(id, **config)
    - api.register_theme(name, **colors)
    - api.config: runtime config class
    - api.memory: memory dict
    - api.history: current session history
    - api.inject_context(text): add context to future AI prompts
    - api.schedule(interval_sec, callback): run periodic callback
    - api.http_get(url, headers=None, timeout=10) -> str
    - api.http_post(url, data=None, headers=None, timeout=10) -> str
    - api.log(text): diagnostic output
    - api.plugins: loaded plugin modules

    Optional hooks:
    - def on_boot(api): called after startup initialization
    - def on_message(api, text): called for operator input
    - def on_command(api, name, args, result): called for slash commands; result is currently None
    - def on_tick(api): called about every 5 seconds while Prism32 is running

    Good plugin ideas:
    - add a focused slash command for a repeated workflow
    - parse and summarize local files
    - call a simple HTTP API with api.http_get()
    - inject task-specific context with api.inject_context()
    - add a provider or theme
    - create a report generator, log parser, release checklist, inventory scanner, or API helper
    """).strip()

def _extension_plugin_name(goal):
    words = re.findall(r"[a-zA-Z0-9]+", goal.lower())[:6]
    base = "_".join(words) or "extension"
    digest = hashlib.sha256(goal.encode("utf-8", errors="replace")).hexdigest()[:8]
    return _sanitize_plugin_name(f"auto_{base}_{digest}")[:64]

def _extract_python_source(text):
    text = (text or "").strip()
    if not text:
        return ""
    fenced = re.search(r"```(?:python|py)\s*\n(.*?)```", text, flags=re.IGNORECASE | re.DOTALL)
    if not fenced:
        fenced = re.search(r"```\s*\n(.*?)```", text, flags=re.DOTALL)
    if fenced:
        text = fenced.group(1).strip()
    # Some models still prefix a short sentence before code. Keep from the first
    # import or function definition if that makes the response look like source.
    markers = [m.start() for m in re.finditer(r"(?m)^(import |from |def |class )", text)]
    if markers and markers[0] > 0:
        text = text[markers[0]:].strip()
    return text.rstrip() + "\n" if text else ""

def _validate_plugin_source(source, path):
    if not source.strip():
        return "Model returned no Python source."
    if not re.search(r"def\s+register\s*\(", source):
        return "Plugin must define register(api)."
    try:
        compile(source, path, "exec")
    except SyntaxError as e:
        return f"Syntax error on line {e.lineno}: {e.msg}"
    except Exception as e:
        return f"Compile failed: {e}"
    return None

def _extend_plugin_prompt(goal, safe_name, cmd_name, kind):
    return [
        {"role": "system", "content": plugin_cheat_sheet_text()},
        {"role": "user", "content": textwrap.dedent(f"""\
        Create a Prism32 plugin for this goal:
        {goal}

        Plugin file basename: {safe_name}
        Suggested primary slash command: /{cmd_name}
        Persistence mode: {kind}

        Make it useful immediately after loading. Register at least one command.
        Return only Python source code.
        """).strip()},
    ]

def _extend_result_rebuild_context(history):
    if history:
        try:
            history[0] = {"role": "system", "content": SYSTEM_PROMPT + "\n" + build_context()}
        except Exception:
            pass

def extend_with_plugin(args_str, history=None):
    raw = (args_str or "").strip()
    if not raw:
        return (
            "Usage:\n"
            "  /extend <goal>                  Generate/load a temporary plugin\n"
            "  /extend temp <goal>             Generate/load a temporary plugin\n"
            "  /extend permanent <goal>        Generate/load a persistent plugin\n"
            "  /extend load <path>             Load an existing plugin file\n"
            "  /extend prompt                  Show pasteable plugin prompt"
        )

    head, _, rest = raw.partition(" ")
    head_l = head.lower()
    if head_l in ("prompt", "cheat", "cheatsheet", "cheat-sheet"):
        return plugin_cheat_sheet_text()

    if head_l in ("load", "reload"):
        path = os.path.expanduser(rest.strip())
        if not path:
            return "Usage: /extend load <path>"
        if not os.path.isfile(path):
            return f"[EXTEND FAILED] Plugin file not found: {path}"
        before = registry.names()
        safe_name = _sanitize_plugin_name(os.path.splitext(os.path.basename(path))[0])
        ok, msg = _load_plugin_file(path, mod_name=safe_name, quiet=True)
        if not ok:
            return f"[EXTEND FAILED] {msg}"
        _extend_result_rebuild_context(history)
        new_cmds = sorted(registry.names() - before)
        commands = ", ".join("/" + c for c in new_cmds) or "(no new commands registered)"
        return f"[EXTENSION LOADED]\nPlugin: {path}\nCommands: {commands}"

    if head_l in ("permanent", "perm", "persist", "persistent", "save"):
        kind = "permanent"
        goal = rest.strip()
    elif head_l in ("temp", "temporary", "scratch"):
        kind = "temp"
        goal = rest.strip()
    else:
        kind = "temp"
        goal = raw
    if not goal:
        return f"Usage: /extend {kind} <goal>"

    ensure_evolve_files(refresh_tools=False)
    safe_name = _extension_plugin_name(goal)
    cmd_name = safe_name.replace("_", "-")
    directory = PLUGIN_DIR if kind == "permanent" else EVOLVE_TEMP_PLUGIN_DIR
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, safe_name + ".py")

    messages = _extend_plugin_prompt(goal, safe_name, cmd_name, kind)
    response = ask_ai_cancelable(messages, history=history)
    if response == AGENT_CANCELLED_RESPONSE or agent_cancel_requested():
        return AGENT_CANCELLED_RESPONSE

    source = _extract_python_source(response)
    err = _validate_plugin_source(source, path)
    if err:
        failed_path = os.path.join(EVOLVE_TEMP_PLUGIN_DIR, safe_name + ".failed.txt")
        _safe_write(failed_path, response or "")
        return f"[EXTEND FAILED] {err}\nRaw model response saved: {failed_path}"

    _safe_write(path, source)
    before = registry.names()
    ok, msg = _load_plugin_file(path, mod_name=safe_name, quiet=True)
    if not ok:
        return f"[EXTEND FAILED] {msg}\nPlugin source saved: {path}"
    _extend_result_rebuild_context(history)
    new_cmds = sorted(registry.names() - before)
    commands = ", ".join("/" + c for c in new_cmds) or "(no new commands registered)"
    lifetime = "loads on startup" if kind == "permanent" else "loaded for this Prism32 process"
    return (
        "[EXTENSION LOADED]\n"
        f"Mode: {kind} ({lifetime})\n"
        f"Goal: {goal}\n"
        f"Plugin: {path}\n"
        f"Commands: {commands}"
    )

# ── Soul (persistent custom rules) ────────────────────────────

def read_soul():
    """Read the soul.md file. Returns empty string if not found."""
    if _LOW_RAM:
        return ""
    try:
        with open(SOUL_FILE, 'r', encoding='utf-8', errors='replace') as f:
            return f.read().strip()
    except (FileNotFoundError, IOError, UnicodeDecodeError):
        return ""

def write_soul(text):
    """Write text to soul.md file."""
    os.makedirs(os.path.dirname(SOUL_FILE), exist_ok=True)
    with open(SOUL_FILE, 'w', encoding='utf-8') as f:
        f.write(text.strip() + "\n")

# ── Secrets Vault ─────────────────────────────────────────
def _secrets_load():
    """Load secrets vault. Returns dict."""
    try:
        with open(SECRETS_FILE, "r", encoding="utf-8", errors="replace") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
        return {}

def _secrets_save(secrets):
    """Save secrets vault."""
    os.makedirs(os.path.dirname(SECRETS_FILE), exist_ok=True)
    with open(SECRETS_FILE, 'w') as f:
        json.dump(secrets, f, indent=2)

# ── Promptshard System ────────────────────────────────────
# promptshard.md is a modular job assignment format.
# Each shard defines: objective, agent type, model caps, tools,
# skills, environment, domain prompt, secrets, and status.
# The captain agent reads shards and delegates to subagent teams.

def _get_promptshard_defaults():
    return """# promptshard: root
## objective: main session objective
## agent: captain
## model_capabilities: chat
## tools: bash, git, python3
## skills: 
## environment: terminal session
## prompt: |-
You are the captain agent coordinating specialized agent teams. Delegate tasks using /delegate or /spawn with quantum context syncing.
## secrets_requested: 
## status: active
## parent: 
"""

def read_promptshard():
    """Read promptshard.md. Returns parsed dict or defaults."""
    try:
        with open(PROMPTSHARD_FILE, 'r', encoding='utf-8', errors='replace') as f:
            raw = f.read()
    except (FileNotFoundError, IOError, UnicodeDecodeError):
        raw = _get_promptshard_defaults()
        os.makedirs(os.path.dirname(PROMPTSHARD_FILE), exist_ok=True)
        with open(PROMPTSHARD_FILE, 'w', encoding='utf-8') as f:
            f.write(raw)

    shard = {"raw": raw, "id": "root", "objective": "",
             "agent": "captain", "model_capabilities": "chat",
             "tools": "", "skills": "", "environment": "",
             "prompt": "", "secrets_requested": "",
             "status": "active", "parent": ""}
    for line in raw.split('\n'):
        if line.startswith('# promptshard:'):
            shard["id"] = line.split(':', 1)[1].strip()
        elif line.startswith('## objective:'):
            shard["objective"] = line.split(':', 1)[1].strip()
        elif line.startswith('## agent:'):
            shard["agent"] = line.split(':', 1)[1].strip()
        elif line.startswith('## model_capabilities:'):
            shard["model_capabilities"] = line.split(':', 1)[1].strip()
        elif line.startswith('## tools:'):
            shard["tools"] = line.split(':', 1)[1].strip()
        elif line.startswith('## skills:'):
            shard["skills"] = line.split(':', 1)[1].strip()
        elif line.startswith('## environment:'):
            shard["environment"] = line.split(':', 1)[1].strip()
        elif line.startswith('## prompt: |-'):
            shard["prompt"] = ""  # multi-line follows
        elif line.startswith('## secrets_requested:'):
            shard["secrets_requested"] = line.split(':', 1)[1].strip()
        elif line.startswith('## status:'):
            shard["status"] = line.split(':', 1)[1].strip()
        elif line.startswith('## parent:'):
            shard["parent"] = line.split(':', 1)[1].strip()
        elif shard["prompt"] is not None and not line.startswith('#') and not line.startswith('##'):
            if line.strip():
                if shard["prompt"] == "":
                    shard["prompt"] = line.strip()
                else:
                    shard["prompt"] += "\n" + line.strip()
    shard["prompt"] = shard["prompt"].rstrip('\n')
    return shard

def write_promptshard(shard):
    """Write a promptshard dict back to file."""
    lines = [f"# promptshard: {shard.get('id', 'root')}",
             f"## objective: {shard.get('objective', '')}",
             f"## agent: {shard.get('agent', 'captain')}",
             f"## model_capabilities: {shard.get('model_capabilities', 'chat')}",
             f"## tools: {shard.get('tools', '')}",
             f"## skills: {shard.get('skills', '')}",
             f"## environment: {shard.get('environment', '')}",
             "## prompt: |-",
             shard.get('prompt', ''),
             f"## secrets_requested: {shard.get('secrets_requested', '')}",
             f"## status: {shard.get('status', 'active')}",
             f"## parent: {shard.get('parent', '')}",
             ""]
    text = "\n".join(lines)
    os.makedirs(os.path.dirname(PROMPTSHARD_FILE), exist_ok=True)
    with open(PROMPTSHARD_FILE, 'w', encoding='utf-8') as f:
        f.write(text)
    return shard

def shard_approve_secrets(shard, secrets):
    """Approve secrets for a shard. Stores in vault, injects into quantum."""
    vault = _secrets_load()
    vault[shard['id']] = secrets
    _secrets_save(vault)
    for k, v in secrets.items():
        _quantum.put(f"secret:{shard['id']}:{k}", v)

def shard_spawn_agent(shard):
    """Spawn a subagent from a promptshard definition."""
    if shard.get('status') in ('completed', 'expired'):
        return None
    task = f"{shard.get('objective', '')}\n\n{shard.get('prompt', '')}"
    model = shard.get('model_capabilities', '')
    # Pick a subagent model based on capabilities
    model_name = Config.SUBAGENT_MODEL or Config.MODEL
    caps = model.lower()
    if 'vision' in caps or 'image' in caps:
        pass  # Use current model (likely supports vision)
    sa = SubAgent(task, model=model_name, max_steps=Config.GOAL_MAX_STEPS)
    # Store shard context in quantum for this agent
    _quantum.put(f"shard:{sa.id}:id", shard['id'])
    _quantum.put(f"shard:{sa.id}:objective", shard['objective'])
    _quantum.put(f"shard:{sa.id}:tools", shard['tools'])
    _quantum.put(f"shard:{sa.id}:skills", shard['skills'])
    _quantum.put(f"shard:{sa.id}:environment", shard['environment'])
    # Mark status
    shard['status'] = 'active'
    write_promptshard(shard)
    sa.run_async()
    return sa

def shard_mark_complete(shard_id, result=""):
    """Mark a promptshard as completed."""
    shard = read_promptshard()
    if shard.get('id') == shard_id:
        shard['status'] = 'completed'
        write_promptshard(shard)
    _quantum.put(f"shard:{shard_id}:result", result)
    _quantum.put(f"shard:{shard_id}:status", "completed")

# ── File-Cabinet Long-Term Memory (6,000 files) ─────────────
LONGTERM_DIR = os.path.join(_PRISM32_HOME, "longterm")
LONGTERM_INDEX_FILE = os.path.join(LONGTERM_DIR, "index.json")
LONGTERM_MAX = 6000
_ltm_lock = threading.Lock()

def _default_ltm_index():
    return {"next_id": 1, "memories": {}}

def _load_ltm_index():
    try:
        with open(LONGTERM_INDEX_FILE) as f:
            idx = json.load(f)
        if "next_id" not in idx or "memories" not in idx:
            return _default_ltm_index()
        return idx
    except (FileNotFoundError, json.JSONDecodeError):
        return _default_ltm_index()
    except OSError:
        # PermissionError/IsADirectoryError etc. — the narrow pair above
        # let these propagate and crash the whole REPL from /remember.
        return _default_ltm_index()

def _save_ltm_index(idx):
    os.makedirs(LONGTERM_DIR, exist_ok=True)
    try:
        with open(LONGTERM_INDEX_FILE, 'w') as f:
            json.dump(idx, f)
        return True
    except OSError as e:
        # NEVER swallow silently: an unpersisted next_id reuses memory
        # ids and silently overwrites stored memories on the next store.
        try:
            viz.status(f"Memory index save failed ({e}) — ids may collide; "
                       f"check {LONGTERM_DIR} permissions", "error")
        except Exception:
            pass
        return False

def _ltm_path(mem_id):
    return os.path.join(LONGTERM_DIR, f"mem_{mem_id:07d}.json")

def ltm_store(content, source="user", tags=None, summary=None):
    with _ltm_lock:
        idx = _load_ltm_index()
        mid = idx["next_id"]
        idx["next_id"] = mid + 1
        now = datetime.now().isoformat()
        tags = tags or []
        summary = summary or (content[:120] + "..." if len(content) > 120 else content)
        entry = {
            "id": mid,
            "timestamp": now,
            "source": source,
            "summary": summary,
            "tags": tags,
        }
        idx["memories"][str(mid)] = entry
        # Prune oldest if over max
        memories = idx["memories"]
        while len(memories) > LONGTERM_MAX:
            oldest = min(memories.items(), key=lambda kv: kv[1].get("timestamp", ""))
            del memories[oldest[0]]
            try:
                os.remove(_ltm_path(int(oldest[0])))
            except OSError:
                pass
        _save_ltm_index(idx)
        # Write content file
        content_entry = {
            "id": mid,
            "timestamp": now,
            "content": content,
            "tags": tags,
        }
        os.makedirs(LONGTERM_DIR, exist_ok=True)
        with open(_ltm_path(mid), 'w') as f:
            json.dump(content_entry, f)
        return mid

def ltm_search(query, top_k=8):
    idx = _load_ltm_index()
    memories = idx.get("memories", {})
    query_lower = query.lower()
    scored = []
    for mid, entry in memories.items():
        score = 0
        if query_lower in entry.get("summary", "").lower():
            score += 3
        if query_lower in entry.get("tags", []):
            score += 2
        if query_lower in entry.get("source", "").lower():
            score += 1
        if score > 0:
            scored.append((score, mid, entry))
    scored.sort(key=lambda x: -x[0])
    results = []
    for score, mid, entry in scored[:top_k]:
        try:
            with open(_ltm_path(int(mid))) as f:
                content_entry = json.load(f)
            results.append({
                "id": mid,
                "score": score,
                "summary": entry.get("summary", ""),
                "timestamp": entry.get("timestamp", ""),
                "source": entry.get("source", ""),
                "content": content_entry.get("content", "")[:500],
            })
        except (FileNotFoundError, json.JSONDecodeError):
            pass
    return results

def ltm_list(limit=20):
    idx = _load_ltm_index()
    memories = idx.get("memories", {})
    sorted_mems = sorted(memories.items(), key=lambda kv: kv[1].get("timestamp", ""), reverse=True)
    results = []
    for mid, entry in sorted_mems[:limit]:
        try:
            with open(_ltm_path(int(mid))) as f:
                content_entry = json.load(f)
            results.append({
                "id": mid,
                "summary": entry.get("summary", ""),
                "timestamp": entry.get("timestamp", ""),
                "source": entry.get("source", ""),
                "content": content_entry.get("content", "")[:200],
            })
        except (FileNotFoundError, json.JSONDecodeError):
            pass
    return results

def ltm_delete(mid):
    with _ltm_lock:
        idx = _load_ltm_index()
        if str(mid) in idx["memories"]:
            del idx["memories"][str(mid)]
            _save_ltm_index(idx)
            try:
                os.remove(_ltm_path(mid))
            except OSError:
                pass
            return True
        return False

# ── Skill System (repeatable workflows/automations) ──────────
SKILLS_DIR = os.path.join(_PRISM32_HOME, "skills")
AUTOMATIONS_DIR = os.path.join(_PRISM32_HOME, "automations")

_AUTOMATION_SCHEDULER_RUNNING = False

def _skill_path(name):
    safe_name = re.sub(r'[^a-zA-Z0-9_\-]', '_', name)
    return os.path.join(SKILLS_DIR, f"{safe_name}.json")

def skill_save(name, description, instructions, workflow=None, tags=None, source_session=""):
    os.makedirs(SKILLS_DIR, exist_ok=True)
    if not name.isalnum() and not name.replace("-", "").replace("_", "").isalnum():
        name = name.strip().lower().replace(" ", "-")
    path = _skill_path(name)
    skill = {
        "name": name,
        "version": 1,
        "description": description,
        "tags": tags or [],
        "instructions": instructions,
        "workflow": workflow or [],
        "created": datetime.now().isoformat(),
        "source_session": source_session,
    }
    with open(path, 'w') as f:
        json.dump(skill, f, indent=2)
    return name

def skill_load(name):
    path = _skill_path(name)
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None

def skill_list():
    os.makedirs(SKILLS_DIR, exist_ok=True)
    skills = []
    for fname in sorted(os.listdir(SKILLS_DIR)):
        if fname.endswith(".json"):
            try:
                with open(os.path.join(SKILLS_DIR, fname)) as f:
                    skill = json.load(f)
                skills.append(skill)
            except Exception:
                pass
    return skills

def skill_delete(name):
    path = _skill_path(name)
    if os.path.exists(path):
        os.remove(path)
        return True
    return False

def skill_inject(name):
    skill = skill_load(name)
    if not skill:
        return False
    instr = skill.get("instructions", "")
    workflow = skill.get("workflow", [])
    wf_text = ""
    if workflow:
        wf_text = "\nWorkflow steps:\n" + "\n".join(f"  {s['step']}. {s['action']}" for s in workflow)
    text = f"\n--- SKILL ACTIVE: {name} ---\n{skill.get('description', '')}\n{instr}{wf_text}\n---"
    marker = f"--- SKILL ACTIVE: {name} ---"
    for i, c in enumerate(_PluginHooks._extra_context):
        if marker in c:
            _PluginHooks._extra_context[i] = text
            return True
    _PluginHooks._extra_context.append(text)
    return True

def _prompt_skill_wizard():
    t = T()
    print(f"\n  {t['bright']}SKILL CREATION WIZARD{RST}")
    print(f"  {t['dim']}I will guide you through turning a workflow into a reusable skill.{RST}\n")
    try:
        name = input(rl_prompt(f"  {t['primary']}Skill name{RST} (e.g. install-nginx): ")).strip()
        if not name: return None
        name = name.lower().replace(" ", "-")
        desc = input(rl_prompt(f"  {t['primary']}Description{RST}: ")).strip()
        if not desc: desc = name
        print(f"\n  {t['dim']}Now describe the instructions for this skill: (end with empty line){RST}")
        lines = []
        while True:
            line = input(f"  {t['primary']}>{RST} ")
            if not line: break
            lines.append(line)
        instructions = "\n".join(lines)
        tags_raw = input(f"  {t['primary']}Tags{RST} (comma-separated, optional): ").strip()
        tags = [t.strip() for t in tags_raw.split(",")] if tags_raw else []
        print(f"\n  {t['dim']}Add workflow steps? (commands to run automatically){RST}")
        workflow = []
        step_num = 1
        if input(f"  Add step {step_num}? (Y/n): ").strip().lower() not in ("n", "no"):
            while True:
                action = input(f"  {t['primary']}Step {step_num} description{RST}: ").strip()
                if not action: break
                cmd = input(f"  {t['primary']}Command{RST} (leave empty if manual): ").strip()
                workflow.append({"step": step_num, "action": action, "command": cmd or None})
                step_num += 1
                if input("  Add another? (Y/n): ").strip().lower() in ("n", "no"):
                    break
        final_name = skill_save(name, desc, instructions, workflow, tags)
        print(f"\n  {t['ok']}Skill f'{final_name}' saved!{RST}")
        print(f"  Load it anytime with:  {t['bright']}/skill-load {final_name}{RST}\n")
        return final_name
    except (KeyboardInterrupt, EOFError):
        print(f"\n  {t['warn']}Cancelled.{RST}")
        return None

# ── Automation System (scheduled / one-shot tasks) ────────────
_AUTO_LOCK = threading.Lock()

def _auto_path(aid):
    return os.path.join(AUTOMATIONS_DIR, f"{aid}.json")

def _auto_generate_id(description):
    h = hashlib.sha256((description + str(time.time())).encode()).hexdigest()[:8]
    return f"auto_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{h}"

def _auto_default(description, task, auto_type, interval=None, due_at=None, sched_desc=None):
    now = datetime.now()
    nxt = None
    if due_at:
        nxt = due_at
    elif auto_type == "scheduled" and interval:
        nxt = (now.timestamp() + interval * 60)
    return {
        "id": _auto_generate_id(description),
        "type": auto_type,
        "description": description,
        "task": task,
        "sched_desc": sched_desc,
        "interval_minutes": interval,
        "due_at": due_at,
        "next_run": nxt,
        "last_run": None,
        "last_result": None,
        "last_success": None,
        "status": "active",
        "run_count": 0,
        "created_at": now.isoformat(),
        "history": [],
    }

def automation_save(auto):
    os.makedirs(AUTOMATIONS_DIR, exist_ok=True)
    with _AUTO_LOCK:
        with open(_auto_path(auto["id"]), "w") as f:
            json.dump(auto, f, indent=2)

def automation_load(aid):
    try:
        with open(_auto_path(aid)) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None

def automation_list():
    os.makedirs(AUTOMATIONS_DIR, exist_ok=True)
    results = []
    for fname in sorted(os.listdir(AUTOMATIONS_DIR)):
        if not fname.endswith(".json"):
            continue
        try:
            with open(os.path.join(AUTOMATIONS_DIR, fname)) as f:
                results.append(json.load(f))
        except (json.JSONDecodeError, OSError):
            continue
    return results

def automation_delete(aid):
    path = _auto_path(aid)
    if os.path.exists(path):
        os.remove(path)
        return True
    return False

def _extract_schedule_text(text):
    """Extract schedule portion from a natural language string by searching for known patterns."""
    t = text.strip().lower()
    
    # Try to find "every <daypart>" pattern
    for phrase in ["every morning", "every afternoon", "every evening", "every night", "every midnight",
                    "every hour", "hourly", "every monday", "every tuesday", "every wednesday",
                    "every thursday", "every friday", "every saturday", "every sunday"]:
        if phrase in t:
            return phrase
    
    # Try to find "every X minutes/hours/days" pattern
    m = re.search(r'every\s+\d+\s+(min|minute|minutes|hour|hours|day|days)\b', t)
    if m:
        return m.group(0)
    
    # Try to find "in X minutes/hours/days" pattern
    m = re.search(r'in\s+\d+\s+(min|minute|minutes|hour|hours|day|days)\b', t)
    if m:
        return m.group(0)
    
    # Try "tomorrow" or "tomorrow at..."
    m = re.search(r'tomorrow(?:\s+at\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?)?', t)
    if m:
        return m.group(0)
    
    # Try "now", "immediately", "asap"
    if t.endswith("now") or t.endswith("immediately") or t.endswith("asap"):
        return "now"
    
    return t

def _parse_schedule_text(text):
    """Parse natural language schedule into (auto_type, interval_minutes, due_timestamp, description)."""
    text = text.strip().lower()
    now = time.time()
    
    # "every X minutes" / "every X hours" / "every X days"
    m = re.match(r'every\s+(\d+)\s+(min|minute|minutes|hour|hours|day|days)\s*$', text)
    if m:
        num = int(m.group(1))
        unit = m.group(2)
        if unit.startswith("min"):
            return ("scheduled", num, None, text)
        elif unit.startswith("hour"):
            return ("scheduled", num * 60, None, text)
        else:
            return ("scheduled", num * 1440, None, text)
    
    # "every morning" → daily at 7:00
    if text == "every morning":
        _today_midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        nxt = _today_midnight.timestamp() + 25200  # today 07:00
        if nxt <= now:
            nxt += 86400
        return ("scheduled", 1440, nxt, "daily at 7:00 AM")
    
    # "every afternoon" → daily at 13:00
    if text == "every afternoon":
        _today_midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        nxt = _today_midnight.timestamp() + 46800
        if nxt <= now:
            nxt += 86400
        return ("scheduled", 1440, nxt, "daily at 1:00 PM")
    
    # "every evening" → daily at 18:00
    if text == "every evening":
        _today_midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        nxt = _today_midnight.timestamp() + 64800
        if nxt <= now:
            nxt += 86400
        return ("scheduled", 1440, nxt, "daily at 6:00 PM")
    
    # "every night" / "every midnight" → daily at 0:00
    if text in ("every night", "every midnight"):
        _today_midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        nxt = _today_midnight.timestamp()
        if nxt <= now:
            nxt += 86400
        return ("scheduled", 1440, nxt, "daily at midnight")
    
    # "every hour" / "hourly"
    if text in ("every hour", "hourly"):
        nxt = int(now) - int(now) % 3600 + 3600
        return ("scheduled", 60, nxt, "every hour")
    
    # "every <weekday>" → weekly
    day_names = {"monday":0,"tuesday":1,"wednesday":2,"thursday":3,"friday":4,"saturday":5,"sunday":6}
    m = re.match(r'every\s+(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\s*$', text)
    if m:
        target_wd = day_names[m.group(1)]
        _today_midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        current_wd = _today_midnight.weekday()
        days_ahead = (target_wd - current_wd) % 7
        if days_ahead == 0:
            days_ahead = 7
        nxt = _today_midnight.timestamp() + days_ahead * 86400 + 32400  # 9:00 AM
        return ("scheduled", 10080, nxt, f"weekly on {m.group(1).title()} at 9:00 AM")
    
    # "in X minutes" / "in X hours" / "in X days"
    m = re.match(r'in\s+(\d+)\s+(min|minute|minutes|hour|hours|day|days)\s*$', text)
    if m:
        num = int(m.group(1))
        unit = m.group(2)
        if unit.startswith("min"):
            return ("oneshot", None, now + num * 60, text)
        elif unit.startswith("hour"):
            return ("oneshot", None, now + num * 3600, text)
        else:
            return ("oneshot", None, now + num * 86400, text)
    
    # "tomorrow" / "tomorrow at <time>"
    m = re.match(r'tomorrow(?:\s+at\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?)?', text)
    if m:
        _today_midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        tomorrow = _today_midnight.timestamp() + 86400
        if m.group(1):
            hour = int(m.group(1))
            minute = int(m.group(2) or 0)
            if m.group(3) == "pm" and hour < 12:
                hour += 12
            if m.group(3) == "am" and hour == 12:
                hour = 0
            nxt = tomorrow + hour * 3600 + minute * 60
        else:
            nxt = tomorrow + 32400  # default 9:00 AM
        return ("oneshot", None, nxt, text)
    
    # "now" → immediate one-shot
    if text in ("now", "immediately", "asap"):
        return ("oneshot", None, now, "immediately")
    
    return None

def automation_parse_nl(user_text):
    """Parse natural language into automation fields using a compact AI call."""
    sys_msg = {"role": "system", "content": (
        "You extract automation parameters from user requests. "
        "Return ONLY valid JSON with these fields: "
        '{"type":"scheduled"|"oneshot", "description":"...", "task":"...", '
        '"schedule_text":"..."}. '
        "Examples:\n"
        '- "check my email every morning" → {"type":"scheduled", '
        '"description":"Check email daily", "task":"Check email and report new messages", '
        '"schedule_text":"every morning"}\n'
        '- "write a report with CNN top stories in 3 days" → {"type":"oneshot", '
        '"description":"Write CNN report", "task":"Scrape CNN top stories and write a report", '
        '"schedule_text":"in 3 days"}\n'
        "- Extract the actionable task clearly. Keep descriptions short."
    )}
    usr_msg = {"role": "user", "content": user_text}
    t = T()
    saved_stream = Config.STREAM
    Config.STREAM = False
    try:
        resp = ask_ai([sys_msg, usr_msg], stream=False)
    finally:
        Config.STREAM = saved_stream
    if not resp or resp.startswith("["):
        return None
    json_match = re.search(r'\{.*\}', resp, re.DOTALL)
    if not json_match:
        return None
    try:
        parsed = json.loads(json_match.group(0))
    except json.JSONDecodeError:
        return None
    return parsed

def automation_create_from_nl(user_text):
    """Full workflow: parse NL, resolve schedule, create automation."""
    parsed = automation_parse_nl(user_text)
    
    if parsed:
        auto_type = parsed.get("type", "oneshot")
        description = parsed.get("description", user_text[:80])
        task = parsed.get("task", user_text)
        schedule_text = parsed.get("schedule_text", "")
    else:
        auto_type = "oneshot"
        description = user_text[:80]
        task = user_text
        schedule_text = user_text
    
    # Try to match schedule_text against rule-based patterns
    result = _parse_schedule_text(schedule_text)
    
    if not result and not parsed:
        # Fallback: try to find a schedule pattern within the full text
        schedule_text = _extract_schedule_text(user_text)
        result = _parse_schedule_text(schedule_text)
    
    if result:
        ptype, interval, due_ts, sched_desc = result
    elif auto_type == "scheduled":
        # No rule matched, but the AI said "scheduled" — honor it with a
        # default daily interval (86400 s = 1440 min) instead of silently
        # downgrading to a one-shot.
        ptype, interval, due_ts = "scheduled", 86400 // 60, time.time() + 86400
        sched_desc = schedule_text or "daily"
    else:
        # Default: one-shot, 24h from now
        ptype, interval, due_ts = "oneshot", None, time.time() + 86400
        sched_desc = schedule_text
    
    auto = _auto_default(description, task, ptype, interval, due_ts, sched_desc)
    automation_save(auto)
    return auto

def _automation_next_run(auto):
    """Calculate and update next_run for a scheduled automation."""
    if auto["status"] != "active":
        return None
    if auto["type"] == "oneshot" and auto["run_count"] > 0:
        auto["status"] = "completed"
        automation_save(auto)
        return None
    if auto["type"] == "scheduled" and auto.get("interval_minutes"):
        auto["next_run"] = time.time() + auto["interval_minutes"] * 60
        automation_save(auto)
        return auto["next_run"]
    return None

def automation_execute(auto_id):
    """Execute an automation task. Called from scheduler thread."""
    auto = automation_load(auto_id)
    if not auto or auto["status"] != "active":
        return
    
    # Scheduler/timer-thread context: a print here fires while the operator
    # may be idle at the readline prompt and splits the prompt line (same
    # garble class as the boot pricing message). /automation run already
    # announced the run on the main thread; the record (last_run/last_result)
    # and debug.log keep the audit trail.
    debug_log(f"[AUTO] Executing: {auto['description']}")
    
    sa = SubAgent(auto["task"], max_steps=Config.GOAL_MAX_STEPS)
    sa.run()
    
    auto = automation_load(auto_id)
    if not auto:
        return
    auto["last_run"] = time.time()
    auto["last_result"] = (sa.result or "")[:500]
    # A subagent that ended by ASKING A QUESTION is not a success — the old
    # check recorded it as one and oneshot automations silently 'completed'
    # (timers audit 2026-11).
    _needs_input = str(sa.result or "").startswith("[SUBAGENT NEEDS INPUT]")
    auto["last_success"] = sa.result is not None and not _needs_input
    if _needs_input:
        debug_log(f"[AUTO] {auto['description']} ended needing input — recorded as not-successful", "WARN")
    auto["run_count"] = auto.get("run_count", 0) + 1
    history_entry = {
        "timestamp": datetime.now().isoformat(),
        "success": sa.result is not None and not _needs_input,
        "snippet": (sa.result or "")[:200],
    }
    auto.setdefault("history", []).append(history_entry)
    if len(auto["history"]) > 100:
        auto["history"] = auto["history"][-100:]
    if auto["type"] == "oneshot":
        auto["status"] = "completed"
    _automation_next_run(auto)
    automation_save(auto)
    
    if sa.result:
        debug_log(f"[AUTO] Completed: {auto['description']}")
    else:
        debug_log(f"[AUTO] Failed: {auto['description']}", "WARN")

def _automation_scheduler_loop():
    """Daemon thread: check for due automations every 30s + cleanup."""
    global _AUTOMATION_SCHEDULER_RUNNING
    _AUTOMATION_SCHEDULER_RUNNING = True
    while not _shutdown_flag:
        time.sleep(30)
        if _shutdown_flag:
            break
        try:
            all_autos = automation_list()
            now_ts = time.time()
            for auto in all_autos:
                if auto.get("status") != "active":
                    continue
                nxt = auto.get("next_run")
                if nxt and nxt <= now_ts:
                    automation_execute(auto["id"])
        except Exception:
            pass
        try:
            _cleanup_subagents()
        except Exception:
            pass
        try:
            _cleanup_bg_jobs()
        except Exception:
            pass
    _AUTOMATION_SCHEDULER_RUNNING = False

def _cleanup_subagents():
    """Remove old completed subagents from _SUBAGENTS to prevent memory leak.

    Window was 300s while the observed main-agent poll cadence was 480s —
    finished results were reaped before anyone collected them (forensics:
    'No subagent with id' / 'No subagents.'). Results are now published to
    quantum on completion, so 3600s only bounds the _SUBAGENTS registry."""
    now = time.time()
    stale_ids = []
    with _subagent_lock:
        for sid, sa in _SUBAGENTS.items():
            if sa.done and getattr(sa, '_cleanup_time', 0) and now - sa._cleanup_time > 3600:
                if sa._thread is None or not sa._thread.is_alive():
                    stale_ids.append(sid)
    with _subagent_lock:
        for sid in stale_ids:
            _SUBAGENTS.pop(sid, None)

def learn_command(cmd_name, success=True, duration=0):
    global _MEMORY_DIRTY, _MEMORY_FLUSH_COUNTER
    stats = get_mem_cache().setdefault("command_stats", {})
    entry = stats.setdefault(cmd_name, {"uses": 0, "failures": 0, "total_time": 0})
    entry["uses"] += 1
    if not success:
        entry["failures"] += 1
    entry["total_time"] += duration
    _MEMORY_DIRTY = True
    _MEMORY_FLUSH_COUNTER += 1
    _flush_memory()
    _MEMORY_FLUSH_COUNTER = 0

def learn_error(error_msg, context=""):
    global _MEMORY_DIRTY, _MEMORY_FLUSH_COUNTER
    patterns = get_mem_cache().setdefault("error_patterns", {})
    fp = error_msg[:80] if error_msg else "unknown"
    entry = patterns.setdefault(fp, {"count": 0, "contexts": [], "fixed": False})
    entry["count"] += 1
    if context and len(entry["contexts"]) < 5:
        entry["contexts"].append(context[:120])
    _MEMORY_DIRTY = True
    _MEMORY_FLUSH_COUNTER += 1
    _flush_memory()
    _MEMORY_FLUSH_COUNTER = 0

def learn_session(history_len, cmd_count, goal_mode=False):
    global _MEMORY_DIRTY, _MEMORY_FLUSH_COUNTER
    cache = get_mem_cache()
    cache["session_count"] = cache.get("session_count", 0) + 1
    cache["last_session"] = {
        "time": datetime.now().isoformat(),
        "messages": history_len,
        "commands": cmd_count,
        "goal": goal_mode
    }
    _MEMORY_DIRTY = True
    _MEMORY_FLUSH_COUNTER += 1
    _flush_memory()
    _MEMORY_FLUSH_COUNTER = 0

def get_memory_suggestions():
    mem = load_memory()
    hints = []
    for cmd, data in mem.get("command_stats", {}).items():
        f = data.get("failures", 0)
        if f > 3:
            hints.append(f"f'{cmd}' has {f} failures -- check config or retry logic")
    for err, data in mem.get("error_patterns", {}).items():
        c = data.get("count", 0)
        if c > 2 and not data.get("fixed"):
            hints.append(f"Recurring error ({c}x): {err[:50]}")
    return hints

def memory_context():
    mem = get_mem_cache()
    parts = []
    # System context
    info = get_system_info()
    parts.append(f"{info.get('os', '')[:12]} {info.get('arch', '')}")
    parts.append(f"{info.get('cpu', '')[:20]}")
    parts.append(f"ram:{info.get('ram', '')}mb")
    parts.append(f"disk:{info.get('disk', '')[:10]}")
    parts.append(f"ip:{info.get('ip', '')}")
    parts.append(f"cwd:{os.getcwd()}")
    parts.append(f"user:{os.getenv('USER') or os.getenv('USERNAME') or '?'}")
    profile = mem.get("system_profile", {})
    if profile:
        if profile.get("shell"):
            parts.append(f"shell:{os.path.basename(profile.get('shell', ''))[:16]}")
        if profile.get("package_manager"):
            parts.append(f"pkg:{profile.get('package_manager')}")
        if profile.get("terminal"):
            parts.append(f"term:{str(profile.get('terminal'))[:16]}")
    from datetime import datetime
    parts.append(f"time:{datetime.now().strftime('%H:%M')}")
    # Learned patterns (snapshot before iterating: learn_error() on other
    # threads can insert keys mid-iteration → RuntimeError killed subagents)
    stats = mem.get("command_stats", {})
    if stats:
        top_list = [(n, d) for n, d in list(stats.items()) if isinstance(d, dict)]
        top = sorted(top_list, key=lambda x: -x[1].get("uses", 0))[:3]
        parts.append("top:" + ",".join(f"{n}({d.get('uses', 0)})" for n, d in top))
    errors = mem.get("error_patterns", {})
    bad = {k: v for k, v in list(errors.items()) if isinstance(v, dict) and v.get("count", 0) > 1}
    if bad:
        worst = max(bad.items(), key=lambda x: x[1].get("count", 0))
        parts.append(f"err_rep:{worst[1].get('count', 0)}x")
    sess = mem.get("session_count", 0)
    if sess:
        parts.append(f"sessions:{sess}")
    try:
        hdata = load_harnesses()
        if hdata.get("installed"):
            parts.append("harness:" + ",".join(h.get("id", "?") for h in hdata.get("installed", [])[:3]))
    except Exception:
        pass
    result = " [" + " | ".join(parts) + "]" if parts else ""
    limit = getattr(Config, "MAX_MEMORY_CTX", 1024)
    if limit <= 0:
        return ""
    return result[:limit]

# Resilient shutdown
def _cleanup():
    global _shutdown_flag
    _shutdown_flag = True
    try:
        _PluginHooks.fire_shutdown()
    except Exception:
        pass
    _flush_memory()
    if ansi_enabled():
        print("\r" + SHOW + RST, end="", flush=True)
atexit.register(_cleanup)

# Persistent shell teardown: the shell is ours — it dies with the
# session (/exit, EOF, SIGTERM, any interpreter exit).
def _pshell_atexit():
    try:
        _pshell_shutdown()
    except Exception:
        pass
atexit.register(_pshell_atexit)

_shutdown_flag = False
def _do_git_update(project_dir=None):
    t = T()
    home = os.path.expanduser("~")
    clone_dir = os.path.join(home, "prism32")

    # Check that git is available
    git_bin = shutil.which("git") if hasattr(shutil, 'which') else None
    if not git_bin:
        print(f"  {t['err']}git not found. Install: apt install git / brew install git / pkg install git{RST}")
        return False

    if project_dir and not os.path.isdir(project_dir):
        # A typo'd /update <dir> used to raise FileNotFoundError from
        # subprocess.run(cwd=...) and kill the whole REPL.
        print(f"  {t['err']}Directory not found: {project_dir}{RST}")
        return False

    if not project_dir:
        runtime_py = os.path.join(home, ".prism32", "prism32.py")
        if os.path.exists(runtime_py):
            project_dir = os.path.dirname(os.path.realpath(runtime_py))
        else:
            project_dir = clone_dir

    # Check if project_dir is actually a git repo
    git_check = subprocess.run([git_bin, "rev-parse", "--git-dir"], capture_output=True, text=True, cwd=project_dir)

    if git_check.returncode != 0:
        if os.path.isdir(os.path.join(clone_dir, ".git")):
            project_dir = clone_dir
        else:
            print(f"  {t['warn']}No git repo found. Cloning from GitHub...{RST}")
            if os.path.isdir(clone_dir) and not os.path.isdir(os.path.join(clone_dir, ".git")):
                try:
                    shutil.rmtree(clone_dir)
                except Exception:
                    print(f"  {t['err']}Cannot remove stale {clone_dir}. Remove manually.{RST}")
                    return False
            clone = subprocess.run(
                [git_bin, "clone", "https://github.com/MegaDyneSystems/prism32.git", clone_dir],
                capture_output=True, text=True
            )
            if clone.returncode != 0:
                print(f"  {t['err']}Clone failed:{RST}\n  {clone.stderr[:300]}")
                return False
            project_dir = clone_dir

    print(f"  {t['bright']}Updating Prism32...{RST}")
    fetch = subprocess.run([git_bin, "fetch", "origin"], capture_output=True, text=True, cwd=project_dir)
    if fetch.returncode != 0:
        # Offline: a plain reset --hard origin/main would "succeed" against
        # the stale local ref and report an update at the old version.
        print(f"  {t['err']}git fetch failed (offline?):{RST}\n  {fetch.stderr[:300]}")
        return False

    status = subprocess.run([git_bin, "status", "--porcelain"], capture_output=True, text=True, cwd=project_dir)
    has_local_changes = bool(status.stdout.strip())

    if has_local_changes:
        print(f"  {t['warn']}Local changes detected, stashing...{RST}")
        subprocess.run([git_bin, "stash"], capture_output=True, text=True, cwd=project_dir)

    reset = subprocess.run([git_bin, "reset", "--hard", "origin/main"], capture_output=True, text=True, cwd=project_dir)
    if reset.returncode != 0:
        pull = subprocess.run([git_bin, "pull", "origin", "main"], capture_output=True, text=True, cwd=project_dir)
        if pull.returncode != 0:
            print(f"  {t['err']}Update failed:{RST}\n  {pull.stderr[:300]}")
            return

    log = subprocess.run([git_bin, "log", "--oneline", "-3"], capture_output=True, text=True, cwd=project_dir)
    if log.stdout.strip():
        print(f"  {t['dim']}Latest commits:{RST}")
        for line in log.stdout.strip().split('\n')[:3]:
            print(f"  {t['dim']}  {line}{RST}")

    # Run the appropriate installer for this platform
    install_sh = os.path.join(project_dir, "install.sh")
    install_ps1 = os.path.join(project_dir, "install.ps1")
    openwrt_sh = os.path.join(project_dir, "openwrt-install.sh")

    if sys.platform == 'win32':
        if os.path.exists(install_ps1):
            result = subprocess.run(
                ["powershell", "-ExecutionPolicy", "Bypass", "-File", install_ps1, "-y"],
                capture_output=True, text=True, cwd=project_dir,
                stdin=subprocess.DEVNULL, timeout=120
            )
        else:
            target = os.path.join(home, ".prism32")
            os.makedirs(target, exist_ok=True)
            shutil.copy2(os.path.join(project_dir, "prism32.py"), os.path.join(target, "prism32.py"))
            result = subprocess.CompletedProcess(args=[], returncode=0, stdout="Direct copy", stderr="")
    elif not os.path.exists(install_sh) and os.path.exists(openwrt_sh):
        result = subprocess.run(["sh", openwrt_sh, "-y"], capture_output=True, text=True, cwd=project_dir,
                                stdin=subprocess.DEVNULL, timeout=120)
    elif os.path.exists(install_sh):
        shell_bin = shutil.which("bash") or shutil.which("sh") or "sh"
        result = subprocess.run([shell_bin, install_sh, "-y"], capture_output=True, text=True, cwd=project_dir,
                                stdin=subprocess.DEVNULL, timeout=120)
    else:
        print(f"  {t['warn']}No installer found. Direct copying prism32.py.{RST}")
        target = os.path.join(home, ".prism32")
        os.makedirs(target, exist_ok=True)
        shutil.copy2(os.path.join(project_dir, "prism32.py"), os.path.join(target, "prism32.py"))
        result = subprocess.CompletedProcess(args=[], returncode=0, stdout="Direct copy", stderr="")

    if result.returncode == 0:
        runtime_py = os.path.join(home, ".prism32", "prism32.py")
        if os.path.exists(runtime_py):
            try:
                ver_check = subprocess.run(
                    [sys.executable, runtime_py, "--version"],
                    capture_output=True, text=True, timeout=10
                )
                ver = ver_check.stdout.strip() if ver_check.returncode == 0 else "updated"
            except Exception:
                ver = "updated"
        else:
            ver = "updated"
        print(f"\n  {t['ok']}Update complete! Version: {ver}{RST}")
        return True
    else:
        # install.sh prints its diagnostics to stdout — stderr alone was
        # always empty, so failures showed as a bare "Install failed:".
        _diag = (result.stderr or "").strip()[-500:]
        _out = (result.stdout or "").strip()[-500:]
        print(f"  {t['err']}Install failed (exit {result.returncode}):{RST}")
        if _out:
            print(f"  {t['dim']}{_out}{RST}")
        if _diag:
            print(f"  {t['dim']}{_diag}{RST}")
        return False

def _hot_reload_argv(runtime_py, session_id, passthrough):
    """Build the re-exec argv for a hot update: interpreter, fresh runtime,
    the original CLI flags (so --api-key/--model etc. keep applying), and a
    trailing --resume-session so the conversation survives the swap.
    Any prior --resume-session pair is stripped first."""
    argv = [sys.executable, runtime_py]
    skip_value = False
    for a in passthrough:
        if skip_value:
            skip_value = False
            continue
        if a == '--resume-session':
            skip_value = True
            continue
        argv.append(a)
    if session_id:
        argv += ['--resume-session', session_id]
    return argv

def _hot_reload():
    """Apply a freshly installed update immediately: save the session and
    replace the running process (os.execv) against the new prism32.py.
    --resume-session restores the conversation, so the update lands without
    a manual restart. Falls back to a restart hint on any failure so an
    update can never wedge the REPL."""
    try:
        if Platform.WINDOWS:
            print(f"  {T()['dim']}Restart prism32 to use the new version.{RST}")
            return False
        try:
            reset_scroll_region()
        except Exception:
            pass
        try:
            _footer_animate_stop()
        except Exception:
            pass
        runtime_py = os.path.join(_resolve_prism32_home(), "prism32.py")
        if not os.path.isfile(runtime_py):
            runtime_py = os.path.realpath(__file__)
        sid = _CURRENT_SESSION_ID
        print(f"  {T()['bright']}Applying update now (session resumes automatically)...{RST}")
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(sys.executable,
                 _hot_reload_argv(runtime_py, sid, sys.argv[1:]))
    except Exception as e:
        print(f"  {T()['warn']}Hot apply failed ({e}) — restart prism32 to use the new version.{RST}")
        return False
    return True

def _handle_sigterm(sig, frame):
    global _shutdown_flag
    _shutdown_flag = True
    # Ctrl-C (SIGINT) used to be a SILENT UNSAVED exit — no message, no
    # session save, mid-turn work gone (bugsweep A2: 3/3 pty repros lost
    # the turn with no STOPPED box, no 'Shutting down', sessions/ empty).
    # Best-effort save; no stdout writes here (races SpinnerThread).
    if sig == getattr(signal, 'SIGINT', None):
        try:
            hist = getattr(_PluginHooks, '_history', None)
            if hist and any(isinstance(m, dict) and m.get("role") != "system" for m in hist):
                save_current_session(hist, list(_MAIN_CMD_LOG))
        except Exception:
            pass
    # Do NOT write to stdout here -- can race with SpinnerThread
    sys.exit(0)

if hasattr(signal, 'SIGTERM'):
    signal.signal(signal.SIGTERM, _handle_sigterm)
signal.signal(signal.SIGINT, _handle_sigterm)
if hasattr(signal, 'SIGHUP'):
    signal.signal(signal.SIGHUP, _handle_sigterm)

# ── Platform Detection ──────────────────────────────────────────

_legacy_plat = sys.platform.lower()
class Platform:
    """Cross-platform detection and compatibility."""

    LINUX = _legacy_plat.startswith("linux") or _legacy_plat == "android"
    MACOS = _legacy_plat == 'darwin'
    WINDOWS = _legacy_plat == 'win32'
    BSD = 'bsd' in _legacy_plat or _legacy_plat.startswith('netbsd') or _legacy_plat.startswith('dragonfly')
    IRIX = _legacy_plat.startswith('irix')
    HPUX = _legacy_plat.startswith('hp-ux') or _legacy_plat.startswith('hpux')
    AIX = _legacy_plat.startswith('aix')
    SOLARIS = _legacy_plat.startswith('sunos')  # sunos5 = Solaris 10+
    TRU64 = _legacy_plat.startswith('osf1')     # Tru64 / Digital UNIX
    HAIKU = _legacy_plat.startswith('haiku')
    QNX = _legacy_plat.startswith('nto') or _legacy_plat.startswith('qnx')
    MINIX = _legacy_plat.startswith('minix')
    CYGWIN = _legacy_plat.startswith('cygwin')
    MSYS = _legacy_plat.startswith('msys') or _legacy_plat.startswith('mingw')
    ZOS = _legacy_plat.startswith('zos')
    IBM_I = _legacy_plat.startswith('os400') or _legacy_plat.startswith('as400')
    OPENVMS = 'openvms' in _legacy_plat or _legacy_plat.startswith('vms')
    TERMUX = LINUX and (os.environ.get('TERMUX_VERSION', '') != '' or os.path.isdir('/data/data/com.termux'))
    ANDROID = TERMUX or os.environ.get('ANDROID_ROOT', '') != ''

    @staticmethod
    def _read_key_value_file(path):
        data = {}
        try:
            with open(path) as f:
                for line in f:
                    if '=' in line:
                        key, val = line.split('=', 1)
                        data[key.strip()] = val.strip().strip('"')
        except Exception:
            pass
        return data

    @staticmethod
    def _linux_release_name():
        data = Platform._read_key_value_file('/etc/os-release')
        return data.get('PRETTY_NAME') or data.get('NAME') or ""

    @staticmethod
    def is_wsl():
        if os.environ.get('WSL_DISTRO_NAME') or os.environ.get('WSL_INTEROP'):
            return True
        try:
            with open('/proc/version') as f:
                return 'microsoft' in f.read().lower()
        except Exception:
            return False

    @staticmethod
    def is_container():
        if os.environ.get('container') or os.path.exists('/.dockerenv') or os.path.exists('/run/.containerenv'):
            return True
        try:
            with open('/proc/1/cgroup') as f:
                text = f.read().lower()
            return any(x in text for x in ('docker', 'kubepods', 'containerd', 'podman', 'lxc'))
        except Exception:
            return False

    @staticmethod
    def _linux_special_name():
        # os-release ID map first (Tizen, webOS, SteamOS, HA OS, Lakka, Maemo, etc.)
        osr = Platform._read_key_value_file('/etc/os-release')
        rid = (osr.get('ID') or '').lower()
        os_id_map = {
            'tizen': 'Tizen',
            'webos': 'webOS',
            'steam': 'SteamOS',
            'hassos': 'Home Assistant OS',
            'lakka': 'Lakka',
            'maemo': 'Maemo',
            'buildroot': 'Buildroot Linux',
            'clear-linux-os': 'Clear Linux',
            'asteroidos': 'AsteroidOS (smartwatch)',
            'amigos': 'Amazfit (AmiGo OS)',
            'zepp': 'Amazfit (Zepp OS)',
            'remarkable': 'reMarkable tablet',
            'castos': 'Google Cast OS (Nest)',
            'wago-pfc': 'WAGO PFC (industrial PLC)',
        }
        if rid in os_id_map:
            pretty = osr.get('PRETTY_NAME', '')
            return pretty if pretty else os_id_map[rid]

        checks = [
            ('/etc/unraid-version', 'Unraid'),
            ('/etc/truenas-release', 'TrueNAS SCALE'),
            ('/etc/ix-release', 'TrueNAS SCALE'),
            ('/etc/openwrt_release', 'OpenWrt'),
            ('/etc/dogtag', ''),
            ('/etc/palm', 'webOS (Palm)'),
            ('/etc/armbian-release', ''),
            ('/etc/os-release', ''),
        ]
        for path, name in checks:
            if name and os.path.exists(path):
                return name
        if os.path.exists('/etc/pve') or shutil.which('pveversion'):
            return 'Proxmox VE'
        if os.path.exists('/mnt/chromeos') or os.path.exists('/dev/.cros_milestone'):
            return 'ChromeOS/Crostini'
        return ""

    @staticmethod
    def _read_devicetree_model():
        """Read /proc/device-tree/model or /sys/firmware/devicetree/base/model."""
        for path in ('/proc/device-tree/model', '/sys/firmware/devicetree/base/model'):
            try:
                with open(path, 'rb') as f:
                    val = f.read().split(b'\x00')[0].decode('utf-8', errors='replace').strip()
                    if val:
                        return val
            except (IOError, OSError):
                pass
        return ""

    @staticmethod
    def _read_devicetree_compatible():
        """Return list of compatible strings from DeviceTree."""
        for path in ('/proc/device-tree/compatible', '/sys/firmware/devicetree/base/compatible'):
            try:
                with open(path, 'rb') as f:
                    return [s.decode('utf-8', errors='replace') for s in f.read().split(b'\x00') if s]
            except (IOError, OSError):
                pass
        return []

    @staticmethod
    def _read_cpuinfo_field(field_name):
        """Read a single field from /proc/cpuinfo (case-insensitive)."""
        try:
            with open('/proc/cpuinfo') as f:
                fl = field_name.lower()
                for line in f:
                    if ':' not in line:
                        continue
                    key, _, val = line.partition(':')
                    if key.strip().lower() == fl:
                        return val.strip()
        except (IOError, OSError):
            pass
        return ""

    @staticmethod
    def _read_cpuinfo_all():
        """Return dict of all fields from /proc/cpuinfo (first occurrence)."""
        result = {}
        try:
            with open('/proc/cpuinfo') as f:
                for line in f:
                    if ':' not in line:
                        continue
                    key, _, val = line.partition(':')
                    key = key.strip()
                    val = val.strip()
                    if val and key not in result:
                        result[key] = val
        except (IOError, OSError):
            pass
        return result

    @staticmethod
    def _getprop(prop):
        """Read Android system property via getprop."""
        try:
            result = subprocess.run(['getprop', prop], capture_output=True, text=True, timeout=3)
            return result.stdout.strip()
        except Exception:
            return ""

    @staticmethod
    def device_model():
        """Best-effort hardware device identification across all platforms.
        Returns device name string (e.g. 'Raspberry Pi 4 B', 'Steam Deck', 'Chromecast')
        or empty string if not identifiable."""
        # 1. DeviceTree model (most ARM SBCs, modern Linux)
        dt_model = Platform._read_devicetree_model()
        if dt_model:
            return dt_model
        # 2. /proc/cpuinfo Hardware field (older ARM, Kindle, etc.)
        hw = Platform._read_cpuinfo_field('Hardware')
        if hw:
            return hw
        # 3. OpenWrt /tmp/sysinfo/model_name
        for p in ('/tmp/sysinfo/model_name', '/tmp/sysinfo/board_name'):
            try:
                with open(p) as f:
                    v = f.read().strip()
                    if v:
                        return v
            except (IOError, OSError):
                pass
        # 4. DMI sysfs (Steam Deck, Tesla, etc.)
        for p in ('/sys/class/dmi/id/product_name', '/sys/class/dmi/id/board_name'):
            try:
                with open(p) as f:
                    v = f.read().strip()
                    if v and v.lower() not in ('to be filled by o.e.m.', 'none', 'default string', ''):
                        return v
            except (IOError, OSError):
                pass
        # 5. /proc/hardware Model: line (Linux/m68k — Amiga, Atari, X68000)
        try:
            with open('/proc/hardware') as f:
                for line in f:
                    if line.startswith('Model:'):
                        return line.split(':', 1)[1].strip()
        except (IOError, OSError):
            pass
        return ""

    @staticmethod
    def _detect_android_device():
        """Detect specific Android device (Chromecast, Fire TV, Android TV, Wear OS, Switch, etc.)
        Returns (device_name, form_factor) or ("", "")."""
        manufacturer = Platform._getprop('ro.product.manufacturer')
        brand = Platform._getprop('ro.product.brand')
        model = Platform._getprop('ro.product.model')
        device = Platform._getprop('ro.product.device')
        # ro.build.characteristics is multi-value (e.g. "nosdcard,watch")
        characteristics = Platform._getprop('ro.build.characteristics')
        characteristic = Platform._getprop('ro.build.characteristic')
        ui_mode = Platform._getprop('ro.product.ui')
        fireos = Platform._getprop('ro.build.version.fireos')
        # Form factor: check both single and multi-value characteristic props
        char_list = set()
        if characteristic:
            char_list.add(characteristic)
        if characteristics:
            char_list.update(c.strip() for c in characteristics.split(','))
        if ui_mode == 'watch' or 'watch' in char_list:
            form = "watch"
        elif 'tv' in char_list or characteristic == 'tv':
            form = "TV"
        elif 'tablet' in char_list or characteristic == 'tablet':
            form = "tablet"
        else:
            form = ""
        # Fire OS / Amazon device detection
        if fireos or brand == 'Amazon' or manufacturer == 'Amazon':
            kindle = 'Kindle' if form == 'tablet' else 'Fire TV'
            return f"Amazon {kindle} ({model})", form
        # Chromecast with Google TV
        if manufacturer == 'Google' and 'Chromecast' in model:
            return f"Chromecast ({device})", form
        # Nintendo Switch (Switchroot LineageOS)
        if manufacturer == 'Nintendo' or device in ('nx', 'icosa'):
            return f"Nintendo Switch ({device})", form
        # Wear OS / Android Wear smartwatch
        if form == 'watch':
            return f"Wear OS smartwatch ({model})", form
        # Android TV (generic)
        if form == 'tv':
            return f"Android TV ({model})", form
        # Onyx Boox e-reader
        if brand == 'ONYX' or manufacturer == 'ONYX':
            return f"Onyx Boox e-reader ({model})", form
        # Generic Android device (phone, car stereo, etc.)
        if model or device:
            label = model or device
            return f"Android ({label})", form
        return "", ""

    @staticmethod
    def _detect_linux_console():
        """Detect game consoles running Linux (PS2, PS3, Wii, GameCube, Xbox, Dreamcast, etc.)
        Returns device name or empty string."""
        # PowerPC Linux: /proc/cpuinfo 'platform:' line → PS3, Wii, GameCube, PowerMac
        platform_line = Platform._read_cpuinfo_field('platform')
        if platform_line:
            plat = platform_line.lower()
            if 'ps3' in plat:
                cpu = Platform._read_cpuinfo_field('cpu')
                if 'cell' in cpu.lower():
                    return "Sony PlayStation 3 (Cell, OtherOS Linux)"
                return "Sony PlayStation 3 (Linux)"
            if 'wii' in plat:
                return "Nintendo Wii (Wii Linux)"
            if 'gekko' in plat or 'gamecube' in plat:
                return "Nintendo GameCube (GameCube Linux)"
            if 'powermac' in plat or 'powerle' in plat:
                return None  # Not a console — fall through
        # PS2: R5900 cpu
        cpu = Platform._read_cpuinfo_field('cpu')
        if cpu and 'R5900' in cpu:
            return "Sony PlayStation 2 (PS2 Linux)"
        # Dreamcast: SH-4 / SH7750
        machine = (platform.machine() or '').lower()
        if machine in ('sh4', 'superh') or 'SH7750' in cpu:
            return "Sega Dreamcast (LinuxDC)"
        # Original Xbox Linux: /proc/version contains "Xbox"
        try:
            with open('/proc/version') as f:
                ver = f.read()
                if 'Xbox' in ver or 'Microsoft Xbox' in ver:
                    return "Microsoft Xbox (Xbox Linux)"
        except (IOError, OSError):
            pass
        # Nintendo 3DS: device-tree compatible contains 'nintendo,ctr'
        for c in Platform._read_devicetree_compatible():
            if c.startswith('nintendo,'):
                dev = c.split(',', 1)[1]
                return f"Nintendo {dev} (Linux)"
        # Linux/m68k: Amiga, Atari, X68000 via /proc/hardware Model:
        try:
            with open('/proc/hardware') as f:
                for line in f:
                    if line.startswith('Model:'):
                        model = line.split(':', 1)[1].strip()
                        ml = model.lower()
                        if 'amiga' in ml:
                            return f"Commodore Amiga ({model})"
                        if 'atari' in ml:
                            return f"Atari ST/TT/Falcon ({model})"
                        if 'x68000' in ml:
                            return f"Sharp X68000 ({model})"
                        return model
        except (IOError, OSError):
            pass
        return ""

    @staticmethod
    def _detect_sbc():
        """Detect single-board computers (Raspberry Pi, BeagleBone, Pine64, Odroid, etc.)
        Returns device name or empty string."""
        # DeviceTree compatible strings (modern kernel — most SBCs)
        compat = Platform._read_devicetree_compatible()
        sbc_compat_map = {
            'raspberrypi,': 'Raspberry Pi',
            'ti,am335x': 'TI AM335x (BeagleBone-class)',
            'ti,am572x': 'TI AM572x (BeagleBone AI)',
            'ti,am57': 'TI AM57xx (BeagleBone AI)',
            'pine64,': 'Pine64',
            'hardkernel,odroid': 'Hardkernel Odroid',
            'xunlong,orangepi': 'Orange Pi',
            'bananapi,': 'Banana Pi',
            'friendlyarm,nanopi': 'NanoPi',
            'olimex,': 'OLinuXino',
            'gumstix,': 'Gumstix',
            'nextthing,': 'NextThing Chip',
            'nextthing,gr8': 'NextThing Chip (GR8)',
            'openmoko,': 'OpenMoko',
            'asus,rk3288-tinker': 'ASUS Tinker Board',
            'intel,edison': 'Intel Edison',
            'intel,galileo': 'Intel Galileo',
            'hisilicon,hi6220-hikey': 'HiKey 620 (96Boards)',
            'hisilicon,hi3660-hikey960': 'HiKey 960 (96Boards)',
            'img,ci20': 'MIPS Creator CI20',
            'nvidia,tegra': 'NVIDIA Tegra',
            'allwinner,sun': 'Allwinner SoC',
            'rockchip,rk': 'Rockchip SoC',
            'samsung,s3c': 'Samsung S3C SoC (GamePark)',
            'marvell,mmp2': 'Marvell MMP2 (OLPC XO-1.75)',
            'marvell,': 'Marvell SoC',
            'fsl,imx': 'Freescale i.MX SoC',
            'freescale,imx': 'Freescale i.MX SoC',
            'brcm,bcm': 'Broadcom SoC',
            'geforce,': 'NVIDIA GeForce (Tegra)',
            'radxa,': 'Radxa SBC',
            'radxa,rock': 'Radxa Rock',
            'radxa,zero': 'Radxa Zero',
            'khadas,vim': 'Khadas VIM',
            'libretech,': 'Libre Computer Board',
            'libretech,cc': 'Libre Computer Le Potato',
            'libretech,renegade': 'Libre Computer Renegade',
            'firefly,': 'Firefly SBC',
            'cz.nic,turris': 'Turris router',
            'altr,socfpga': 'MiSTer FPGA (Altera SoC)',
            'remarkable,': 'reMarkable tablet',
            'kobo,': 'Kobo e-reader',
            'sinovoip,bpi': 'Banana Pi',
            'wago,': 'WAGO PFC',
            'mediatek,': 'MediaTek SoC',
            'amlogic,': 'Amlogic SoC',
            'sinovoip,': 'Banana Pi',
            'lemaker,': 'LeMaker SBC',
            'garmin,': 'Garmin device',
            'xisemo,': 'Xisemo SBC',
        }
        for c in compat:
            cl = c.lower()
            for prefix, label in sbc_compat_map.items():
                if cl.startswith(prefix):
                    # Refine Raspberry Pi model from the compatible string
                    if prefix == 'raspberrypi,':
                        tag = c.split(',', 1)[1] if ',' in c else ''
                        pi_map = {
                            'model-b': 'Pi 1 B', '2-model-b': 'Pi 2 B',
                            '3-model-b': 'Pi 3 B', '3-model-b-plus': 'Pi 3 B+',
                            '4-model-b': 'Pi 4 B', '5-model-b': 'Pi 5',
                            'model-zero': 'Pi Zero', 'model-zero-w': 'Pi Zero W',
                            'model-zero-2-w': 'Pi Zero 2 W',
                            'compute-module-4': 'Pi CM4',
                            'compute-module-5': 'Pi CM5',
                            'model-a': 'Pi 1 A', 'model-a-plus': 'Pi 1 A+',
                            'model-b-plus': 'Pi 1 B+',
                            '400': 'Pi 400',
                        }
                        return pi_map.get(tag, label)
                    return label
        # BeagleBoard /etc/dogtag file
        if os.path.exists('/etc/dogtag'):
            try:
                with open('/etc/dogtag') as f:
                    return f.readline().strip()
            except (IOError, OSError):
                pass
        # Odroid /proc/cpuinfo Hardware (older kernels)
        hw = Platform._read_cpuinfo_field('Hardware')
        if hw:
            hw_lower = hw.lower()
            if 'odroid' in hw_lower:
                return f"Hardkernel {hw}"
            if hw in ('Gumstix Pepper', 'Gumstix Overo', 'Gumstix DuoVerde'):
                return hw
            if 'am33xx' in hw_lower:
                return "TI AM335x (BeagleBone-class)"
        # BeagleBone DeviceTree model
        dt_model = Platform._read_devicetree_model()
        if dt_model:
            dl = dt_model.lower()
            if 'beaglebone' in dl or 'beagleboard' in dl:
                return dt_model
            if 'odroid' in dl:
                return dt_model
            if 'pandora' in dl:
                return f"OpenPandora ({dt_model})"
        # PogoPlug / SheevaPlug / GuruPlug via /proc/cpuinfo Hardware
        plug_map = {
            'Marvell SheevaPlug Reference Board': 'SheevaPlug',
            'Marvell Guruplug Reference Board': 'GuruPlug',
            'Globalscale Technologies GuruPlug': 'GuruPlug',
            'DreamPlug': 'DreamPlug',
            'D-Link DNS-323': 'D-Link DNS-323 NAS',
            'SqueezeOS': 'Squeezebox (SqueezeOS)',
            'Chumby': 'Chumby',
            'Nokia 770': 'Nokia 770',
            'Nokia N800': 'Nokia N800',
            'Nokia N810': 'Nokia N810',
            'GTA01': 'OpenMoko Neo 1973',
            'GTA02': 'OpenMoko FreeRunner',
            'YOPY': 'Yopy PDA',
            'PMA400': 'Archos PMA400',
            'GP2X': 'GamePark GP2X',
            'Caanoo': 'GamePark Caanoo',
            'Sharp-C700': 'Sharp Zaurus',
            'Sharp Zaurus': 'Sharp Zaurus',
        }
        if hw in plug_map:
            return plug_map[hw]
        # Sony Reader detection
        if os.path.exists('/etc/sony') or 'Sony PRS-T' in (Platform._read_cpuinfo_field('Hardware') or ''):
            return "Sony Reader (PRS)"
        return ""

    @staticmethod
    def _detect_appliance():
        """Detect appliance / IoT devices (NAS, smart TV, e-reader, smart home hub, router, etc.)
        Returns device name or empty string."""
        # Synology DSM
        if os.path.exists('/etc/synoinfo.conf') or os.path.exists('/etc.defaults/synoinfo.conf'):
            return "Synology DSM (NAS)"
        # QNAP QTS
        if os.path.exists('/etc/config/uLinux.conf') or os.path.exists('/etc/qnap_config'):
            return "QNAP QTS (NAS)"
        # ReadyNAS
        if os.path.exists('/etc/readynas'):
            return "Netgear ReadyNAS"
        # WD My Cloud NAS
        if os.path.exists('/etc/NAS_CFG') or os.path.exists('/etc/version') and os.path.exists('/CacheVolume'):
            return "WD My Cloud (NAS)"
        # Network printers (embedded Linux on enterprise/home printers)
        printer_checks = [
            ('/etc/hp-version', '/opt/hp/', 'HP printer (embedded Linux)'),
            ('/etc/brother-version', '/opt/brother/', 'Brother printer (embedded Linux)'),
            ('/etc/epson-version', '/opt/epson/', 'Epson printer (embedded Linux)'),
            ('/etc/canon-version', '/opt/canon/', 'Canon printer (embedded Linux)'),
            ('/etc/lexmark-version', '/usr/local/lexmark/', 'Lexmark printer (embedded Linux)'),
            ('/etc/xerox-version', '/opt/xerox/', 'Xerox printer (embedded Linux)'),
            ('/etc/samsung-version', '/opt/samsung/', 'Samsung printer (embedded Linux)'),
            ('/etc/ricoh-version', '/opt/ricoh/', 'Ricoh printer (embedded Linux)'),
            ('/etc/konicaminolta-version', '/opt/konica/', 'Konica Minolta printer (embedded Linux)'),
            ('/etc/kyocera-version', '/opt/kyocera/', 'Kyocera printer (embedded Linux)'),
            ('/etc/sharp-version', '/opt/sharp/', 'Sharp printer (embedded Linux)'),
            ('/etc/zebra-version', '/opt/zebra/', 'Zebra label printer (embedded Linux)'),
        ]
        for ver_file, vendor_dir, label in printer_checks:
            if os.path.exists(ver_file) or os.path.isdir(vendor_dir):
                return label
        # Kindle (jailbroken)
        if (os.path.exists('/usr/bin/lipc-get') or os.path.exists('/etc/prettyversion.txt') or
                os.path.exists('/etc/kdb.src')):
            return "Amazon Kindle"
        # Kobo e-reader
        if os.path.exists('/etc/kobo-version') or os.path.exists('/mnt/onboard/.kobo/version'):
            return "Kobo e-reader"
        # Chumby
        if os.path.exists('/etc/chumbyver'):
            return "Chumby"
        # Samsung Orsay TV (SamyGO)
        if os.path.exists('/mtd_rwarea/SamyGO.txt') or os.path.exists('/dtv/'):
            return "Samsung Orsay TV (SamyGO)"
        # Homebridge
        if os.path.exists('/var/lib/homebridge/'):
            return "Homebridge hub"
        # Turris router
        if os.path.exists('/etc/turris-version'):
            return "Turris router"
        # Fritz!Box router
        if os.path.exists('/proc/sys/urlader/environment'):
            return "AVM Fritz!Box router"
        # Mikrotik RouterOS
        if os.path.isdir('/sys/firmware/mikrotik'):
            return "Mikrotik RouterOS"
        # WAGO PFC industrial PLC
        if os.path.exists('/etc/specific'):
            return "WAGO PFC (industrial PLC)"
        # Robot vacuums (rooted — embedded Linux)
        if os.path.exists('/etc/irobot_version') or os.path.exists('/usr/bin/bba-server'):
            return "iRobot Roomba (rooted Linux)"
        if os.path.isdir('/etc/roborock/') or os.path.exists('/etc/roborock_version'):
            return "Roborock vacuum (rooted Linux)"
        if os.path.isdir('/usr/ecovacs/') or os.path.exists('/etc/ecovacs_version'):
            return "Ecovacs Deebot (rooted Linux)"
        if os.path.exists('/etc/vorwerk-version') or os.path.exists('/etc/vorwerk_version'):
            return "Vorwerk VR200/VR220 (rooted Linux)"
        if os.path.exists('/etc/dreame_release') or os.path.isdir('/data/miio/'):
            return "Dreame vacuum (rooted Linux)"
        # Tesla MCU
        if os.path.isdir('/usr/tesla/') or os.path.isdir('/persist/'):
            try:
                with open('/etc/version') as f:
                    return f"Tesla MCU ({f.readline().strip()})"
            except (IOError, OSError):
                return "Tesla MCU"
        # Steam Deck
        dmi_vendor = ""
        try:
            with open('/sys/class/dmi/id/sys_vendor') as f:
                dmi_vendor = f.read().strip()
        except (IOError, OSError):
            pass
        if dmi_vendor == 'Valve':
            try:
                with open('/sys/class/dmi/id/product_name') as f:
                    pn = f.read().strip()
                    if pn == 'Jupiter':
                        return "Steam Deck (LCD)"
                    if pn == 'Galileo':
                        return "Steam Deck (OLED)"
                    return f"Valve {pn}"
            except (IOError, OSError):
                pass
        return ""

    @staticmethod
    def detect_device():
        """Master device detection combining all signals.
        Returns a device name string (or empty if not detected)."""
        # env override
        env_dev = os.environ.get('PRISM32_DEVICE', '').strip()
        env_dev = env_dev.replace('\n', ' ').replace('\r', '').replace('\x1b', '')
        if env_dev:
            return env_dev[:80]
        # Android-specific (Chromecast, Fire TV, Switch, etc.)
        if Platform.ANDROID:
            dev, form = Platform._detect_android_device()
            if dev:
                return dev
        # Game consoles
        console = Platform._detect_linux_console()
        if console:
            return console
        # SBCs
        sbc = Platform._detect_sbc()
        if sbc:
            return sbc
        # Appliances / IoT
        appliance = Platform._detect_appliance()
        if appliance:
            return appliance
        # Catch-all: device_model() (DT model, cpuinfo Hardware, OpenWrt sysinfo, DMI product, /proc/hardware Model)
        return Platform.device_model()

    @staticmethod
    def get_windows_name():
        """Return a friendly Windows version name without requiring new APIs."""
        try:
            release, version, csd, ptype = platform.win32_ver()
            build = 0
            parts = (version or "").split('.')
            if len(parts) >= 3:
                build = int(parts[2])
            if release == "10" and build >= 22000:
                return "Windows 11"
            if release:
                return f"Windows {release}"
        except Exception:
            pass
        return "Windows"

    @staticmethod
    def get_system():
        """Get the operating system name."""
        # MicroPython / CircuitPython early exit (no Prism32 support)
        impl = getattr(sys, 'implementation', None)
        if impl and getattr(impl, 'name', '') in ('micropython', 'circuitpython'):
            impl_name = {'micropython': 'MicroPython', 'circuitpython': 'CircuitPython'}.get(impl.name, impl.name)
            return f"{impl_name} (no CPython — Prism32 requires CPython 3.7+)"
        if sys.platform in ('symbian', 's60'):
            return "Symbian S60 (PyS60 — Prism32 not supported)"
        if sys.platform.startswith('wince') or (sys.platform == 'win32' and getattr(os, 'name', '') == 'ce'):
            return "Windows CE (Prism32 not supported)"
        # QNX / BlackBerry
        if Platform.QNX:
            if os.path.exists('/base/usr/bin/python') or os.path.exists('/pps'):
                return "BlackBerry 10 (QNX)"
            return "QNX Neutrino"
        if Platform.TERMUX:
            dev = Platform.detect_device()
            if dev and 'Android' not in dev:
                return f"Android/Termux on {dev}"
            return "Android (Termux)"
        if Platform.ANDROID and not Platform.TERMUX:
            return "Android"
        if Platform.MACOS:
            # Apple TV (jailbroken, runs macOS/Darwin)
            try:
                import plistlib
                sv_path = '/System/Library/CoreServices/SystemVersion.plist'
                if os.path.exists(sv_path):
                    with open(sv_path, 'rb') as f:
                        pl = plistlib.load(f)
                    pname = pl.get('ProductName', '')
                    if 'Apple TV' in pname or 'AppleTV' in pname:
                        ver = pl.get('ProductVersion', '')
                        return f"Apple TV {ver}" if ver else "Apple TV"
            except Exception:
                pass
            return "macOS"
        if Platform.IRIX:
            return "IRIX"
        if Platform.HPUX:
            return "HP-UX"
        if Platform.AIX:
            return "AIX"
        if Platform.SOLARIS:
            try:
                with open('/etc/release') as f:
                    first = f.readline().strip()
                    if first:
                        return first
            except Exception:
                pass
            try:
                result = subprocess.run(['uname', '-sr'], capture_output=True, text=True)
                if result.returncode == 0 and result.stdout.strip():
                    return result.stdout.strip()
            except Exception:
                pass
            return "Solaris/SunOS"
        if Platform.TRU64:
            return "Tru64"
        if Platform.HAIKU:
            return "Haiku"
        if Platform.MINIX:
            return "MINIX"
        if Platform.CYGWIN:
            return "Cygwin"
        if Platform.MSYS:
            return "MSYS2/MinGW"
        if Platform.ZOS:
            return "IBM z/OS"
        if Platform.IBM_I:
            return "IBM i PASE"
        if Platform.OPENVMS:
            return "OpenVMS"
        if Platform.LINUX:
            # Detect PlayStation 4/5 Orbis (FreeBSD-based — sys.platform starts with 'freebsd' on Orbis
            # BUT Platform.LINUX is set on Orbis/FreeBSD userspace if running Linux compat layer)
            # Actually Orbis is detected as BSD, not Linux. We'll handle it in BSD branch.
            # Linux: detect specific device (Steam Deck, RPi, Wii, PS3-Linux, Switch, etc.)
            detected_device = Platform.detect_device()
            special = Platform._linux_special_name()
            base = special or Platform._linux_release_name()
            for rel in ('/etc/redhat-release', '/etc/SuSE-release',
                        '/etc/slackware-version', '/etc/gentoo-release'):
                try:
                    with open(rel) as f:
                        base = base or f.readline().strip()
                except Exception:
                    pass
            try:
                result = subprocess.run(['uname', '-sr'], capture_output=True, text=True)
                if result.returncode == 0 and not base:
                    base = result.stdout.strip()
            except Exception:
                pass
            base = base or "Linux"
            # Append detected device
            if detected_device and detected_device not in base:
                base = f"{base} on {detected_device}"
            tags = []
            if Platform.is_wsl():
                tags.append("WSL")
            if Platform.is_container():
                tags.append("container")
            if os.path.exists('/.flatpak-info'):
                tags.append("Flatpak sandbox")
            return base + (" (" + ", ".join(tags) + ")" if tags else "")
        if Platform.WINDOWS:
            # Detect Xbox Dev Mode via WinRT/registry — best-effort, requires PowerShell
            try:
                result = subprocess.run(
                    ['powershell', '-NoProfile', '-Command',
                     '(Get-CimInstance Win32_ComputerSystem).Model'],
                    capture_output=True, text=True, timeout=5,
                    stdin=subprocess.DEVNULL)
                if result.returncode == 0:
                    model = result.stdout.strip()
                    if 'Xbox' in model or 'Xbox' in result.stdout:
                        return "Xbox Dev Mode (Windows UWP)"
            except Exception:
                pass
            return Platform.get_windows_name()
        if Platform.BSD:
            # PlayStation 4/5 Orbis OS (FreeBSD-derived)
            try:
                result = subprocess.run(['uname', '-r'], capture_output=True, text=True, timeout=3)
                if 'orbis' in result.stdout.lower():
                    return "Sony PlayStation 4/5 (Orbis OS, jailbroken)"
            except Exception:
                pass
            for path in ('/etc/version', '/etc/platform', '/conf/base/etc/version'):
                try:
                    with open(path) as f:
                        val = f.readline().strip()
                    low = val.lower()
                    if 'pfsense' in low:
                        return 'pfSense'
                    if 'opnsense' in low:
                        return 'OPNsense'
                    if 'truenas' in low or 'freenas' in low:
                        return val
                except Exception:
                    pass
            if os.path.exists('/etc/rc.freenas'):
                return 'TrueNAS/FreeNAS'
            return platform.system()
        return platform.system()

    @staticmethod
    def get_arch():
        """Get system architecture, with custom chip override support.

        Resolution order:
        1. PRISM32_ARCH environment variable (manual override)
        2. Exact match in built-in arch_map
        3. Prefix match in built-in arch_map
        4. Config.CUSTOM_ARCH_MAP (user-defined patterns, supports * wildcard)
        5. platform.machine() raw value
        """
        override = os.environ.get('PRISM32_ARCH', '')
        if override:
            return override

        machine = platform.machine()
        arch_map = {
            'x86_64': 'x86_64',
            'AMD64': 'x86_64',
            'amd64': 'x86_64',
            'i386': 'i686',
            'i486': 'i686',
            'i586': 'i686',
            'i686': 'i686',
            'i86pc': 'Solaris x86',
            'aarch64': 'ARM64',
            'aarch64_be': 'ARM64 BE',
            'arm64': 'ARM64',
            'armv8l': 'ARMv8',
            'armv8': 'ARMv8',
            'armv7l': 'ARMv7',
            'armv7': 'ARMv7',
            'armv7a': 'ARMv7',
            'armhf': 'ARM hard-float',
            'armv6l': 'ARMv6',
            'armv6': 'ARMv6',
            'armv5tel': 'ARMv5TE',
            'armel': 'ARM soft-float',
            'arm': 'ARM',
            'loongarch64': 'LoongArch 64',
            'loong64': 'LoongArch 64',
            'riscv64': 'RISC-V 64',
            'riscv32': 'RISC-V 32',
            'riscv': 'RISC-V',
            'ppc': 'PowerPC',
            'ppc64': 'PowerPC 64',
            'ppc64le': 'PowerPC 64 LE',
            'powerpc': 'PowerPC',
            'powerpc64': 'PowerPC 64',
            'mips': 'MIPS',
            'mips64': 'MIPS64',
            'mips64el': 'MIPS64 LE',
            'mipsel': 'MIPS LE',
            'mipsisa32r2el': 'MIPS32r2 LE',
            'mipsisa32r6el': 'MIPS32r6 LE',
            'mipsisa64r6el': 'MIPS64r6 LE',
            'sparc': 'SPARC',
            'sparc64': 'SPARC 64',
            'sparcv9': 'SPARC 64',
            'sun4u': 'SPARC 64',
            'sun4v': 'SPARC 64',
            'sun4us': 'SPARC 64',
            'sun4m': 'SPARC',
            'sun4d': 'SPARC',
            'sun4': 'SPARC',
            's390': 'S/390',
            's390x': 'S/390x',
            'zarch': 'IBM Z',
            'alpha': 'Alpha',
            'hppa': 'PA-RISC',
            'parisc': 'PA-RISC',
            'ia64': 'Itanium',
            'rs6000': 'POWER',
            'power': 'POWER',
            'powerpcspe': 'PowerPC SPE',
            'pmac': 'PowerPC',
            'e2k': 'Elbrus',
            'vax': 'VAX',
            'IP': 'MIPS',  # SGI IP* (IP27, IP30, IP35)
        }

        # 1. Exact match
        result = arch_map.get(machine)
        if result:
            return result

        # 2. Prefix match for entries that are prefixes of the machine string
        for pattern, label in sorted(arch_map.items(), key=lambda x: -len(x[0])):
            if machine.startswith(pattern):
                return label

        # 3. Custom user-defined arch map (supports * wildcard)
        machine_lower = machine.lower()
        for pattern, label in Config.CUSTOM_ARCH_MAP.items():
            pat = pattern.lower()
            if '*' in pat:
                prefix, suffix = pat.split('*', 1)
                if machine_lower.startswith(prefix) and machine_lower.endswith(suffix):
                    return label
            elif machine_lower == pat or machine.startswith(pattern):
                return label

        return machine

    @staticmethod
    def _run_cmd(args):
        try:
            # stdin=DEVNULL: CLI probes must never touch the REPL's stdin
            # (bugsweep A1 — fd-0 poisoning / input theft).
            result = subprocess.run(args, capture_output=True, text=True, timeout=5,
                                    stdin=subprocess.DEVNULL)
            return result.stdout.strip()
        except Exception:
            return ""

    _SYSCTL_EXE = None

    @staticmethod
    def _find_sysctl():
        """Locate sysctl. On NetBSD it lives in /sbin, which is absent from
        non-login PATHs (ssh one-shots, cron) — probe absolute paths too."""
        if Platform._SYSCTL_EXE is not None:
            return Platform._SYSCTL_EXE
        for cand in ('sysctl', '/sbin/sysctl', '/usr/sbin/sysctl'):
            if shutil.which(cand):
                Platform._SYSCTL_EXE = cand
                return cand
        Platform._SYSCTL_EXE = ''
        return ''

    @staticmethod
    def _sysctl(key):
        exe = Platform._find_sysctl()
        if not exe:
            return ''
        return Platform._run_cmd([exe, '-n', key])

    @staticmethod
    def _humanize_arch(machine):
        """Humanize a platform.machine() string for fallback CPU display."""
        if not machine:
            return None
        m = machine.lower()
        label_map = {
            'x86_64': 'x86_64', 'amd64': 'x86_64',
            'i386': 'x86', 'i486': 'x86', 'i586': 'x86', 'i686': 'x86',
            'aarch64': 'ARM64', 'arm64': 'ARM64',
            'armv8l': 'ARMv8', 'armv8': 'ARMv8',
            'armv7l': 'ARMv7', 'armv7': 'ARMv7',
            'armv6l': 'ARMv6', 'armv6': 'ARMv6',
            'armv5tel': 'ARMv5TE', 'armv5': 'ARMv5',
            'arm': 'ARM',
            'mips': 'MIPS', 'mipsel': 'MIPS (LE)',
            'mips64': 'MIPS64', 'mips64el': 'MIPS64 (LE)',
            'mipsisa32r2el': 'MIPS32r2 (LE)',
            'mipsisa32r6el': 'MIPS32r6 (LE)',
            'mipsisa64r6el': 'MIPS64r6 (LE)',
            'ppc': 'PowerPC', 'ppc64': 'PowerPC 64',
            'ppc64le': 'PowerPC 64 LE',
            'powerpc': 'PowerPC', 'powerpc64': 'PowerPC 64',
            'powerpcspe': 'PowerPC SPE',
            'riscv32': 'RISC-V 32', 'riscv64': 'RISC-V 64', 'riscv': 'RISC-V',
            'sparc': 'SPARC', 'sparc64': 'SPARC 64', 'sparcv9': 'SPARC 64',
            'sun4u': 'SPARC 64', 'sun4v': 'SPARC 64',
            's390': 'IBM S/390', 's390x': 'IBM Z', 'zarch': 'IBM Z',
            'alpha': 'Alpha',
            'hppa': 'PA-RISC', 'parisc': 'PA-RISC',
            'ia64': 'Itanium',
            'loongarch64': 'LoongArch 64', 'loong64': 'LoongArch 64',
            'e2k': 'Elbrus', 'vax': 'VAX',
        }
        if m in label_map:
            return label_map[m]
        for k, v in sorted(label_map.items(), key=lambda x: -len(x[0])):
            if m.startswith(k):
                return v
        return machine

    @staticmethod
    def _get_cpu_linux():
        """Get CPU model on Linux across all architectures.

        /proc/cpuinfo field name varies by family:
        - x86, ARM (most): 'model name'
        - MIPS: 'cpu model' + 'system type' (SoC)
        - PowerPC: 'cpu' (+ 'clock')
        - Android/some ARM: 'Hardware'
        - SPARC (Linux): 'CPU' (capitalized)
        - s390x: 'vendor_id'
        - RISC-V: 'uarch' + 'isa' (no 'model name')
        """
        all_fields = {}
        try:
            with open('/proc/cpuinfo') as f:
                for line in f:
                    if ':' not in line:
                        continue
                    key, _, val = line.partition(':')
                    key = key.strip()
                    val = val.strip()
                    if val and key not in all_fields:
                        all_fields[key] = val
        except (IOError, OSError):
            pass

        # Priority 1: 'model name' (x86, ARM)
        model = all_fields.get('model name')
        if model:
            return model

        # Priority 2: MIPS — 'cpu model' (+ 'system type' for SoC context)
        cpu_model = all_fields.get('cpu model')
        system_type = all_fields.get('system type')
        if cpu_model:
            if system_type:
                return f"{cpu_model} ({system_type})"
            return cpu_model

        # Priority 3: Android/some ARM — 'Hardware' field
        hardware = all_fields.get('Hardware')
        if hardware:
            return hardware

        # Priority 4: PowerPC — 'cpu' (optionally with 'clock')
        cpu = all_fields.get('cpu')
        if cpu:
            clock = all_fields.get('clock')
            if clock:
                return f"{cpu} @ {clock}"
            return cpu

        # Priority 5: SPARC Linux — 'CPU' (capitalized on Linux/sparc)
        sparc_cpu = all_fields.get('CPU')
        if sparc_cpu:
            return sparc_cpu

        # Priority 6: s390x — 'vendor_id'
        vendor = all_fields.get('vendor_id')
        if vendor:
            nprocs = all_fields.get('# processors') or all_fields.get('processors')
            if nprocs:
                return f"{vendor} ({nprocs} CPUs)"
            return vendor

        # Priority 7: RISC-V — 'uarch' or 'isa'
        uarch = all_fields.get('uarch')
        isa = all_fields.get('isa')
        if uarch:
            if isa:
                return f"{uarch} (ISA: {isa})"
            return uarch
        if isa:
            return f"RISC-V ({isa})"

        # Priority 8: 'Processor' (older ARMs, BeagleBone etc.)
        proc_field = all_fields.get('Processor')
        if proc_field and not proc_field.isdigit():
            return proc_field

        # Priority 9: OpenWrt embedded — /tmp/sysinfo/model_name (rare)
        try:
            with open('/tmp/sysinfo/model_name') as f:
                val = f.read().strip()
                if val:
                    return val
        except (IOError, OSError):
            pass

        # Priority 10: platform.processor() if non-empty and non-numeric
        proc = platform.processor()
        if proc and proc.strip() and not proc.strip().isdigit():
            return proc.strip()

        # Priority 11: humanized platform.machine()
        humanized = Platform._humanize_arch(platform.machine())
        if humanized:
            return humanized

        return "Unknown CPU"

    @staticmethod
    def get_cpu():
        """Get CPU model name."""
        try:
            if Platform.LINUX:
                return Platform._get_cpu_linux()
            elif Platform.MACOS:
                cpu = Platform._sysctl('machdep.cpu.brand_string')
                if not cpu:
                    cpu = Platform._sysctl('hw.model')
                return cpu or "Unknown CPU"
            elif Platform.WINDOWS:
                result = Platform._run_cmd(['powershell', '-NoProfile', '-Command',
                    '(Get-CimInstance Win32_Processor).Name'])
                if result and result.strip():
                    return result.strip()
                result = Platform._run_cmd(['wmic', 'cpu', 'get', 'name'])
                lines = result.strip().split('\n')
                if len(lines) > 1:
                    return lines[1].strip()
                return "Unknown CPU"
            elif Platform.BSD:
                # sysctl can be unreachable (NetBSD /sbin off-PATH) — fall
                # through to the humanized-arch ladder instead of giving up
                return (Platform._sysctl('hw.model')
                        or Platform._humanize_arch(platform.machine())
                        or "Unknown CPU")
            elif Platform.AIX:
                out = Platform._run_cmd(['prtconf'])
                for line in out.split('\n'):
                    if 'Processor Type' in line or 'Number Of Processors' in line:
                        return line.split(':')[-1].strip()
                return Platform._run_cmd(['lsattr', '-El', 'proc0', '-a', 'type']) or "Unknown CPU"
            elif Platform.HPUX:
                out = Platform._run_cmd(['machinfo'])
                for line in out.split('\n'):
                    if ('processor' in line.lower() and 'Intel' in line) or 'model' in line.lower():
                        return line.strip()
                return Platform._run_cmd(['ioscan', '-kfC', 'processor']) or "Unknown CPU"
            elif Platform.SOLARIS:
                out = Platform._run_cmd(['psrinfo', '-v'])
                for line in out.split('\n'):
                    if 'processor' in line.lower() and 'operates' in line.lower():
                        return line.strip()
                return Platform._run_cmd(['isainfo', '-v']) or "Unknown CPU"
            elif Platform.IRIX:
                out = Platform._run_cmd(['hinv'])
                for line in out.split('\n'):
                    if 'CPU' in line or 'Processor' in line or 'MIPS' in line:
                        return line.strip()
                return "Unknown CPU"
            elif Platform.TRU64:
                out = Platform._run_cmd(['sizer', '-v'])
                if out:
                    return out
                return Platform._run_cmd(['psrinfo']) or "Unknown CPU"
        except Exception:
            pass
        proc = platform.processor()
        if proc and proc.strip() and not proc.strip().isdigit():
            return proc.strip()
        humanized = Platform._humanize_arch(platform.machine())
        return humanized or "Unknown CPU"

    @staticmethod
    def get_ram():
        """Get total RAM in MB."""
        try:
            if Platform.LINUX:
                with open('/proc/meminfo') as f:
                    total = int(f.readline().split()[1])
                    return total // 1024
            elif Platform.MACOS:
                return int(Platform._sysctl('hw.memsize') or '0') // (1024 * 1024)
            elif Platform.WINDOWS:
                result = Platform._run_cmd(['powershell', '-NoProfile', '-Command',
                    '(Get-CimInstance Win32_OperatingSystem).TotalVisibleMemorySize'])
                if result and result.strip().isdigit():
                    return int(result.strip()) // 1024
                result = Platform._run_cmd(['wmic', 'OS', 'get', 'TotalVisibleMemorySize'])
                lines = result.strip().split('\n')
                if len(lines) > 1 and lines[1].strip().isdigit():
                    return int(lines[1].strip()) // 1024
            elif Platform.BSD:
                return int(Platform._sysctl('hw.physmem') or '0') // (1024 * 1024)
            elif Platform.AIX:
                out = Platform._run_cmd(['prtconf'])
                for line in out.split('\n'):
                    if 'Memory' in line or 'Good Size' in line:
                        parts = line.split()
                        for p in parts:
                            try:
                                return int(p)
                            except ValueError:
                                continue
                return 0
            elif Platform.HPUX:
                out = Platform._run_cmd(['machinfo'])
                for line in out.split('\n'):
                    if 'Memory' in line or 'RAM' in line or 'Physical' in line:
                        parts = line.split()
                        for i, p in enumerate(parts):
                            if p == 'MB':
                                return int(parts[i-1])
                            if p == 'GB':
                                return int(float(parts[i-1]) * 1024)
                return 0
            elif Platform.SOLARIS:
                out = Platform._run_cmd(['prtconf'])
                for line in out.split('\n'):
                    if 'Memory' in line or 'memory' in line:
                        parts = line.split()
                        for i, p in enumerate(parts):
                            if p in ('MB', 'megabytes'):
                                return int(parts[i-1])
                            if p in ('GB', 'gigabytes'):
                                return int(float(parts[i-1]) * 1024)
                return 0
            elif Platform.IRIX:
                out = Platform._run_cmd(['hinv'])
                for line in out.split('\n'):
                    if 'Memory' in line or 'Main memory' in line:
                        parts = line.split()
                        for i, p in enumerate(parts):
                            if p == 'MB':
                                return int(parts[i-1])
                            if p == 'GB':
                                return int(float(parts[i-1]) * 1024)
                return 0
            elif Platform.TRU64:
                out = Platform._run_cmd(['uerf', '-r', '300'])
                if not out:
                    out = Platform._run_cmd(['vmstat', '-P'])
                return 0
        except Exception:
            pass
        return 0

    @staticmethod
    def get_uptime():
        """Get system uptime as string."""
        try:
            secs = 0
            if Platform.LINUX:
                try:
                    with open('/proc/uptime') as f:
                        secs = float(f.read().split()[0])
                except (PermissionError, OSError):
                    # /proc/uptime not readable (Android/Termux, some containers)
                    out = Platform._run_cmd(['uptime'])
                    if out:
                        import re
                        m = re.search(r'up\s+(\d+)\s+days?,\s+(\d+):(\d+)', out)
                        if m:
                            return f"{m.group(1)}d {m.group(2)}h"
                        m = re.search(r'up\s+(\d+):(\d+)', out)
                        if m:
                            return f"0d {m.group(1)}h"
                        m = re.search(r'up\s+(\d+)\s*min', out)
                        if m:
                            return "0d 0h"
                    return "N/A"
            elif Platform.MACOS or Platform.BSD:
                import re, time
                result = Platform._sysctl('kern.boottime')
                # FreeBSD/macOS print a struct { sec = 1697..., ... };
                # NetBSD prints a bare epoch (1790833533)
                m = re.search(r'sec\s*=\s*(\d+)', result)
                if m:
                    boot_time = int(m.group(1))
                else:
                    m = re.fullmatch(r'\s*(\d+)\s*', result)
                    if not m:
                        return "N/A"
                    boot_time = int(m.group(1))
                secs = time.time() - boot_time
            elif Platform.AIX:
                import re
                out = Platform._run_cmd(['uptime'])
                m = re.search(r'up\s+(\d+)\s+days?,\s+(\d+):(\d+)', out)
                if m:
                    return f"{m.group(1)}d {m.group(2)}h"
                m = re.search(r'up\s+(\d+)\s+days?', out)
                if m:
                    return f"{m.group(1)}d 0h"
                m = re.search(r'up\s+(\d+):(\d+)', out)
                if m:
                    return f"0d {m.group(1)}h"
                return "N/A"
            elif Platform.HPUX:
                import re
                out = Platform._run_cmd(['uptime'])
                m = re.search(r'up\s+(\d+)\s+days?', out)
                if m:
                    return f"{m.group(1)}d 0h"
                m = re.search(r'up\s+(\d+):(\d+)', out)
                if m:
                    return f"0d {m.group(1)}h"
                return "N/A"
            elif Platform.SOLARIS:
                import re
                out = Platform._run_cmd(['prtconf', '-v'])
                out2 = Platform._run_cmd(['kstat', '-p', 'unix:0:system_misc:boot_time'])
                if out2:
                    try:
                        boot_time = int(out2.split()[-1])
                        import time
                        secs = time.time() - boot_time
                    except (ValueError, IndexError):
                        out = Platform._run_cmd(['uptime'])
                        m = re.search(r'up\s+(\d+)\s+days?', out)
                        if m:
                            return f"{m.group(1)}d 0h"
                        return "N/A"
                else:
                    return "N/A"
            elif Platform.IRIX:
                import re
                out = Platform._run_cmd(['uptime'])
                m = re.search(r'up\s+(\d+)\s+days?', out)
                if m:
                    return f"{m.group(1)}d 0h"
                return "N/A"
            elif Platform.TRU64:
                import re
                out = Platform._run_cmd(['uptime'])
                m = re.search(r'up\s+(\d+)\s+days?', out)
                if m:
                    return f"{m.group(1)}d 0h"
                return "N/A"
            elif Platform.WINDOWS:
                out = Platform._run_cmd(['powershell', '-NoProfile', '-Command',
                    '[math]::Round((Get-CimInstance Win32_OperatingSystem).LastBootUpTime - (Get-Date)).TotalSeconds * -1'])
                if out and out.strip().replace('.', '').isdigit():
                    secs = float(out.strip())
                else:
                    out = Platform._run_cmd(['wmic', 'os', 'get', 'lastbootuptime', '/value'])
                    for line in out.split('\n'):
                        if line.lower().startswith('lastbootuptime='):
                            stamp = line.split('=', 1)[1].strip()[:14]
                            try:
                                boot = datetime.strptime(stamp, '%Y%m%d%H%M%S')
                                secs = (datetime.now() - boot).total_seconds()
                                break
                            except Exception:
                                return "N/A"
                    else:
                        return "N/A"
            else:
                return "N/A"

            days = int(secs // 86400)
            hours = int((secs % 86400) // 3600)
            return f"{days}d {hours}h"
        except Exception:
            return "N/A"

    @staticmethod
    def get_package_manager():
        """Detect available package manager (OS-aware)."""
        plat = sys.platform.lower()

        if Platform.TERMUX:
            check_order = [
                ('pkg', 'termux-pkg'), ('apt', 'apt'), ('apt-get', 'apt'),
            ]
        elif plat == 'darwin':
            check_order = [
                ('brew', 'brew'), ('port', 'macports'),
                ('pkgin', 'pkgin'), ('pkg_add', 'pkg_add'), ('pkg', 'pkg'),
            ]
        elif 'bsd' in plat:
            check_order = [
                ('pkgin', 'pkgin'), ('pkg_add', 'pkg_add'), ('pkg', 'pkg'),
                ('brew', 'brew'), ('port', 'macports'),
            ]
        elif 'linux' in plat:
            check_order = [
                ('apt', 'apt'), ('apt-get', 'apt'), ('dnf', 'dnf'), ('microdnf', 'microdnf'), ('tdnf', 'tdnf'), ('yum', 'yum'),
                ('pacman', 'pacman'), ('zypper', 'zypper'), ('apk', 'apk'),
                ('rpm-ostree', 'rpm-ostree'), ('swupd', 'swupd'),
                ('opkg', 'opkg'), ('ipkg', 'ipkg'), ('emerge', 'emerge'),
                ('xbps-install', 'xbps'), ('eopkg', 'eopkg'), ('slackpkg', 'slackpkg'),
                ('pkgtool', 'pkgtool'), ('guix', 'guix'), ('nix-env', 'nix'),
                ('snap', 'snap'), ('flatpak', 'flatpak'), ('synopkg', 'synopkg'),
                ('brew', 'brew'), ('port', 'macports'),
                ('pkgin', 'pkgin'), ('pkg_add', 'pkg_add'), ('pkg', 'pkg'),
            ]
        elif 'win32' in plat:
            check_order = [
                ('winget', 'winget'), ('choco', 'chocolatey'), ('scoop', 'scoop'),
            ]
        elif 'hp-ux' in plat or 'hpux' in plat:
            check_order = [
                ('swinstall', 'swinstall'), ('swlist', 'swinstall'),
            ]
        elif plat.startswith('aix'):
            check_order = [
                ('installp', 'installp'), ('yum', 'yum'), ('rpm', 'rpm'),
            ]
        elif plat.startswith('sunos'):
            check_order = [
                ('pkg', 'solaris-pkg'), ('pkgin', 'pkgin'), ('pkgadd', 'pkgadd'), ('pkgutil', 'pkgutil'), ('pkgrm', 'pkgadd'),
            ]
        elif Platform.HAIKU:
            check_order = [
                ('pkgman', 'pkgman'),
            ]
        elif Platform.QNX:
            check_order = [
                ('pkg', 'qnx-pkg'), ('opkg', 'opkg'),
            ]
        elif Platform.CYGWIN:
            check_order = [
                ('apt-cyg', 'apt-cyg'), ('setup-x86_64', 'cygwin-setup'), ('setup-x86', 'cygwin-setup'),
            ]
        elif Platform.MSYS:
            check_order = [
                ('pacman', 'pacman'),
            ]
        elif plat.startswith('irix'):
            check_order = [
                ('inst', 'inst'), ('versions', 'inst'),
            ]
        elif plat.startswith('osf1'):
            check_order = [
                ('setld', 'setld'), ('dpkg', 'dpkg'), ('rpm', 'rpm'),
            ]
        else:
            check_order = [
                ('brew', 'brew'), ('port', 'macports'),
                ('apt', 'apt'), ('apt-get', 'apt'), ('dnf', 'dnf'), ('microdnf', 'microdnf'), ('tdnf', 'tdnf'), ('yum', 'yum'),
                ('pacman', 'pacman'), ('zypper', 'zypper'), ('apk', 'apk'), ('rpm-ostree', 'rpm-ostree'), ('swupd', 'swupd'), ('opkg', 'opkg'), ('ipkg', 'ipkg'),
                ('emerge', 'emerge'), ('xbps-install', 'xbps'), ('eopkg', 'eopkg'), ('slackpkg', 'slackpkg'),
                ('guix', 'guix'), ('nix-env', 'nix'), ('snap', 'snap'), ('flatpak', 'flatpak'),
                ('pkgin', 'pkgin'), ('pkg_add', 'pkg_add'), ('pkg', 'pkg'),
                ('swinstall', 'swinstall'), ('inst', 'inst'), ('setld', 'setld'),
                ('installp', 'installp'), ('pkgadd', 'pkgadd'), ('pkgman', 'pkgman'), ('pkgutil', 'pkgutil'),
            ]

        for cmd_name, name in check_order:
            try:
                if shutil.which(cmd_name):
                    return name
            except Exception:
                pass

        return None

    @staticmethod
    def get_install_command(package):
        """Get the install command for the detected package manager."""
        pm = Platform.get_package_manager()

        commands = {
            'apt': f'sudo apt-get install -y {package}',
            'dnf': f'sudo dnf install -y {package}',
            'microdnf': f'sudo microdnf install -y {package}',
            'tdnf': f'sudo tdnf install -y {package}',
            'yum': f'sudo yum install -y {package}',
            'pacman': f'sudo pacman -S --noconfirm {package}',
            'zypper': f'sudo zypper install -y {package}',
            'apk': f'sudo apk add {package}',
            'rpm-ostree': f'sudo rpm-ostree install {package} && systemctl reboot',
            'swupd': f'sudo swupd bundle-add {package}',
            'termux-pkg': f'pkg install -y {package}',
            'opkg': f'opkg install {package}',
            'ipkg': f'ipkg install {package}',
            'emerge': f'sudo emerge {package}',
            'xbps': f'sudo xbps-install -S {package}',
            'eopkg': f'sudo eopkg install -y {package}',
            'slackpkg': f'sudo slackpkg install {package}',
            'pkgtool': f'sudo pkgtool # install {package} manually',
            'guix': f'guix install {package}',
            'nix': f'nix-env -iA {package}',
            'snap': f'sudo snap install {package}',
            'flatpak': f'flatpak install -y flathub {package}',
            'brew': f'brew install {package}',
            'macports': f'sudo port install {package}',
            'pkgin': f'sudo pkgin install {package}',
            'pkg_add': f'sudo pkg_add {package}',
            'pkg': f'sudo pkg install -y {package}',
            'pkgman': f'pkgman install {package}',
            'qnx-pkg': f'pkg install {package}',
            'winget': f'winget install {package}',
            'chocolatey': f'choco install {package}',
            'scoop': f'scoop install {package}',
            'swinstall': f'sudo swinstall -x mount_all=false {package}',
            'inst': f'sudo inst -f {package}',
            'setld': f'sudo setld -l {package}',
            'installp': f'sudo installp -acgXd . {package}',
            'solaris-pkg': f'sudo pkg install {package}',
            'pkgutil': f'sudo pkgutil -i {package}',
            'pkgadd': f'sudo pkgadd -d . {package}',
            'apt-cyg': f'apt-cyg install {package}',
            'cygwin-setup': f'setup-x86_64 -q -P {package}',
            'synopkg': f'synopkg # install {package} from Package Center or Entware',
        }

        return commands.get(pm, f'echo f"Install {package} using your package manager"')

    @staticmethod
    def get_ip():
        """Get a best-effort primary IPv4 address without platform tools."""
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect(("8.8.8.8", 80))
                ip = s.getsockname()[0]
            finally:
                s.close()
            return ip
        except Exception:
            try:
                return socket.gethostbyname(socket.gethostname())
            except Exception:
                return "N/A"

    @staticmethod
    def get_network_command():
        """Get the appropriate network command."""
        if Platform.WINDOWS:
            return "ipconfig"
        if Platform.LINUX:
            return "ip"
        return "ifconfig"

    @staticmethod
    def is_root():
        """Check if running as root."""
        if Platform.WINDOWS:
            import ctypes
            return ctypes.windll.shell32.IsUserAnAdmin() != 0
        return os.geteuid() == 0

# ── Config ───────────────────────────────────────────────────

def _registry_update_mem(name, api_base=None, model=None, api_key=None):
    """Update PROVIDER_REGISTRY in memory only (quarantine fallback)."""
    if not name:
        return
    if name not in PROVIDER_REGISTRY:
        PROVIDER_REGISTRY[name] = {}
    row = PROVIDER_REGISTRY[name]
    if api_base:
        row["api_base"] = api_base
    if model:
        row["model"] = model
    if api_key:
        _set_row_keys(row, api_key)
    row.setdefault("name", name.replace("_", " ").title())


# ── Multi-key provider fallback (Feature 1) ─────────────────────
# A provider's `api_key` config value may be a single string (classic) OR
# a list of strings — the fallback chain. When a request hits 429 (rate
# limit) / 402 (payment required) and more keys are configured, ask_ai
# retries with the next key (/provider key <name> add <key> appends one).

def _as_key_list(v):
    """Normalize an api_key config value to a list of non-empty keys."""
    if v is None:
        return []
    if isinstance(v, str):
        vals = [v]
    elif isinstance(v, (list, tuple)):
        vals = list(v)
    else:
        vals = [v]
    out = []
    for k in vals:
        k = k.strip() if isinstance(k, str) else str(k or "").strip()
        if k and k not in out:
            out.append(k)
    return out


def _store_key_value(keys):
    """Persist shape for a key chain: a plain string for 0/1 keys (back-compat
    with every existing reader of api_key), a list only when true fallbacks
    exist."""
    keys = _as_key_list(keys)
    if not keys:
        return ""
    if len(keys) == 1:
        return keys[0]
    return list(keys)


def _row_key_list(row):
    """Key chain for a PROVIDER_REGISTRY row. `api_keys` is the canonical
    multi-key field; `default_key` (string, or a list from older shapes) is
    the primary key kept for legacy readers."""
    if not row:
        return []
    keys = _as_key_list(row.get("api_keys"))
    for k in _as_key_list(row.get("default_key")):
        if k not in keys:
            keys.append(k)
    return keys


def _set_row_keys(row, keys):
    """Write a key chain into a registry row: default_key = primary (str),
    api_keys = full list only when there are fallbacks."""
    keys = _as_key_list(keys)
    if not keys:
        row.pop("default_key", None)
        row.pop("api_keys", None)
        return
    row["default_key"] = keys[0]
    if len(keys) > 1:
        row["api_keys"] = list(keys)
    else:
        row.pop("api_keys", None)


def key_fallback_chain(primary, provider=None):
    """Ordered API-key fallback chain for one request: the key in use leads,
    then any additional keys configured for the same provider (used by
    ask_ai to rotate on 429/402)."""
    primary = primary.strip() if isinstance(primary, str) else ""
    keys = []

    def _add(k):
        k = k.strip() if isinstance(k, str) else ""
        if k and k not in keys:
            keys.append(k)

    found = False
    if provider and provider in PROVIDER_REGISTRY:
        rk = _row_key_list(PROVIDER_REGISTRY.get(provider))
        if rk:
            for k in rk:
                _add(k)
            found = True
    if not found and primary:
        for row in PROVIDER_REGISTRY.values():
            rk = _row_key_list(row)
            if primary in rk:
                for k in rk:
                    _add(k)
                found = True
                break
    if not found and primary and primary == (Config.API_KEY or "").strip():
        for k in _as_key_list(getattr(Config, "API_KEYS", [])):
            _add(k)
    _add(primary)
    if primary and primary in keys:
        keys = keys[keys.index(primary):]  # unused fallbacks trail the key in use
    return keys


def _tolerant_int(val, fallback):
    """int() that survives None/str/float junk — a single bad field in
    config.json must never abort loading of every remaining field."""
    try:
        return int(val)
    except (TypeError, ValueError):
        return fallback


# ── Credential hardening (libsecret via secret-tool) ─────────
# /provider key <name> <key> --secure keeps real keys OUT of
# config.json: the file stores only the marker "secret-tool:<name>",
# and the request path resolves the marker through libsecret at use
# time (cached per session). Degrades cleanly when secret-tool is
# missing: the plain config.json store (chmod 0600) is used instead.

SECRET_TOOL_MARKER = "secret-tool:"
_subprocess_run = subprocess.run   # test seam (fake secret-tool backends)
_SECRET_TOOL_BIN = None            # detected once: path str, or False when absent
_SECRET_TOOL_CACHE = {}            # account name -> resolved key (session cache)
_SECRET_TOOL_FAILED = set()       # names whose lookup already errored (print once)


def _secret_tool_detect():
    """Path of libsecret's secret-tool CLI, or None when absent.
    Detected once per session (shutil.which); missing binary is not an
    error — callers degrade to the plain config store."""
    global _SECRET_TOOL_BIN
    if _SECRET_TOOL_BIN is None:
        try:
            _SECRET_TOOL_BIN = shutil.which("secret-tool") or False
        except Exception:
            _SECRET_TOOL_BIN = False
    return _SECRET_TOOL_BIN or None


def _secret_tool_lookup(name):
    """Fetch one stored credential from libsecret:
    `secret-tool lookup service prism32 account <name>`.
    Successful lookups are cached per session. Returns "" on any
    failure — with an honest inline error printed ONCE per name so a
    locked keyring doesn't spam every request."""
    name = (name or "").strip()
    if not name or not _secret_tool_detect():
        return ""
    if name in _SECRET_TOOL_CACHE:
        return _SECRET_TOOL_CACHE[name]
    key = ""
    try:
        proc = _subprocess_run(
            ["secret-tool", "lookup", "service", "prism32", "account", name],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        if proc.returncode == 0:
            key = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
    except Exception:
        key = ""
    if key:
        _SECRET_TOOL_CACHE[name] = key
        return key
    if name not in _SECRET_TOOL_FAILED:
        _SECRET_TOOL_FAILED.add(name)
        print("  stored credential unavailable (is secret-tool/unlocked keyring present?) "
              f"— libsecret lookup failed for '{SECRET_TOOL_MARKER}{name}'")
    return ""


def _secret_tool_store(name, key):
    """Store one credential in libsecret:
    `secret-tool store --label="Prism32 <name>" service prism32 account
    <name>` with the key fed on stdin (never on the command line).
    Returns (ok, error_detail)."""
    if not _secret_tool_detect():
        return False, "libsecret (secret-tool) not found"
    try:
        proc = _subprocess_run(
            ["secret-tool", "store", f"--label=Prism32 {name}",
             "service", "prism32", "account", name],
            input=((key or "") + "\n").encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        if proc.returncode == 0:
            _SECRET_TOOL_CACHE.pop(name, None)  # drop any stale cached value
            return True, ""
        detail = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
        detail += " " + (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        return False, (detail.strip()[:120] or f"secret-tool exited {proc.returncode}")
    except Exception as e:
        return False, str(e)[:120]


def _secret_tool_clear(name):
    """Remove one credential from libsecret (best-effort):
    `secret-tool clear service prism32 account <name>`."""
    if not _secret_tool_detect():
        return True  # nothing was ever stored there
    try:
        proc = _subprocess_run(
            ["secret-tool", "clear", "service", "prism32", "account", name],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        return proc.returncode == 0
    except Exception:
        return False


class Config:
    API_BASE = "http://127.0.0.1:8080"
    CUSTOM_API_BASE = False  # True when the user explicitly overrode the provider's API base URL.
                            # Prevents provider defaults from clobbering a custom endpoint when
                            # switching providers. Cleared via '/provider api reset' or '/set api_base reset'.
    MODEL = ""
    API_KEY = ""
    # Multi-key fallback chain for the active provider (Feature 1): primary
    # key first. Config api_key may be str OR list — this holds the list.
    API_KEYS = []
    MAX_HISTORY = 2000
    CMD_TIMEOUT = 600
    # Socket-level timeout for AI API requests (connect + each blocking
    # read). Must comfortably exceed a flex/priority-tier model's queue
    # delay before its first byte — 600s dropped flex requests mid-wait.
    AI_TIMEOUT = 3600
    MAX_RESPONSE_TOKENS = 8192
    TEMPERATURE = 0.7
    THEME = "ember"
    GOAL_MAX_STEPS = 1000
    GOAL_STEP_DELAY = 1
    SESSION_DIR = os.path.join(_PRISM32_HOME, "sessions")
    AUTO_SAVE_INTERVAL = 0    # 0 = save-on-interaction instead of timed
    THINKING_EFFORT = ""
    SLOW_CPU = False  # "", "low", "medium", "high"
    VERIFY_SSL = True  # Set False for self-signed/internal HTTPS APIs

    SUBAGENT_MODEL = ""  # model for subagents (empty = use main model)
    SUBAGENT_PROVIDER = ""  # provider for subagents (empty = main provider)
    SUBAGENT_FALLBACKS = []  # fallback provider names for subagent auto-routing
    # Step budget for /spawn and /delegate subagents. The old hard default
    # of 1000 let doomed subagents grind for hours (forensics 2026-11:
    # 3 of 6 collected results were "Max steps reached"). Operator:
    # /maxsteps sub <n> — GOAL_MAX_STEPS stays for missions/automations.
    SUBAGENT_MAX_STEPS = 200
    # Max simultaneously-RUNNING async subagents; further spawns queue
    # (hivemind queueing — prevents provider rate-limit thrash).
    MAX_CONCURRENT_SUBAGENTS = 6
    # Bounded working context per subagent. The old trim used the MAIN
    # model's window (up to 1M tokens) — subagent prompts grew linearly
    # (step ~100 re-sent 40-50K tokens/step). This keeps steps flat-cost.
    SUBAGENT_CONTEXT_TOKENS = 32768
    # Auto-compact the MAIN conversation when it approaches the model's
    # ACTUAL context window (percentage) — or an optional absolute token
    # cap for tiny-window models (0 = off).
    AUTO_COMPACT_PCT = 80
    AUTO_COMPACT_TOKENS = 0
    # Per-request timeout for subagent model calls. The main AI_TIMEOUT
    # (3600s, for queued flex tiers) let one pathological subagent step
    # stall for hours; subagents get a tight bound instead.
    SUBAGENT_AI_TIMEOUT = 300
    # First-token watchdog for streaming responses: seconds a stream may
    # stay silent BEFORE its first line before the request is aborted as a
    # network error (retry / swarm failover then engage). Big llama.cpp
    # prompt evals legitimately run minutes, so 600s; 0 disables. Without
    # this the only bound was the raw socket timeout (AI_TIMEOUT = 3600s
    # for the main agent) — a wedged endpoint meant a full hour of dead
    # air with no failover (remote incident 2026-12-18: 22-minute silent
    # prompt eval on a busy box, no status, no rotation).
    SSE_FIRST_TOKEN_TIMEOUT = 600
    # Per-todo mission shard budget. Default 25; raise with
    # /maxsteps mission <n> when device-automation shards legitimately
    # need more steps (the old hardcoded ceiling marked them failed).
    MISSION_MAX_STEPS = 25
    ROOT_PASS = ""  # root password for su/sudo commands (auto-fed via pty; $ROOT_PASS env)
    STREAM = True  # live streaming of AI responses (default ON; /stream off or --slow-cpu to disable)
    NATIVE_TOOLS = os.environ.get("PRISM32_NATIVE_TOOLS", "1").lower() not in ("0", "false", "no", "off")
    MAX_MEMORY_CTX = 1024  # max chars for memory context in system prompt (0 = disable)
    AGENT_NAME = "MDS"     # name displayed before assistant responses
    PROMPT_CACHING = True  # Enable provider prompt caching (Anthropic native / OpenAI auto / DeepSeek auto)
    MODEL_CONTEXT_MAP = {
        # Pattern -> context window in tokens (used for history trimming)
        "deepseek/deepseek-v4": 262144,
        "deepseek/deepseek-chat": 65536,
        "deepseek-chat": 65536,  # bare old-provider default (bugsweep C18)
        "qwen": 131072, "qwen3": 131072, "qwen3.5": 131072,
        "claude": 200000,
        "gpt-4o": 128000, "gpt-4": 128000, "gpt-4-turbo": 128000,
        "gpt-3.5": 16385, "o1": 200000, "o3": 200000,
        "llama": 131072, "llama3": 131072,
        "mistral": 32768, "mixtral": 32768, "devstral": 131072,
        "command-r": 131072,
        "gemini": 1048576, "gemma": 8192,
        "phi": 131072,
        "kimi": 262144,
        "glm-5": 1048576, "glm": 1048576,
        "nemotron": 1000000,
        # 2026 current-gen defaults (probed Nov 2026; conservative windows where
        # the provider's own /models catalog is auth-gated). glm-5.3 and the
        # opencode-go/ namespace inherit the glm/glm-5 1M rows above; cerebras/
        # fireworks llama-4 defaults inherit the llama 131072 row (~128K).
        "gpt-5.5": 256000, "gpt-6": 256000,
        "claude-5": 200000, "claude-opus-5": 200000,
        "claude-sonnet-5": 200000, "claude-haiku-5": 200000,
        "gemini-4": 1048576,
        "grok-4": 256000,
        "kimi-k3": 262144,
        "mistral-large-4": 256000,
        "deepseek-v4": 262144,
        "qwen3.8": 262144,
        "sonar": 200000,
    }

    # Computed: context budget = min(model_window, MAX_CONTEXT_TOKENS)
    MAX_CONTEXT_TOKENS = 0  # 0 = auto-detect from model (no hard cap)
    # Cost controls: how aggressively older context is compressed before
    # sending to the API. These cut token spend on every request without
    # sacrificing fidelity of the most recent turns. See compress_tool_turns()
    # and trim_history().
    CONTEXT_RECENT_FLOOR = 8000   # min tokens kept verbatim as recent context when trimming
    CONTEXT_COMPRESS_KEEP = 6     # recent turns kept fully verbatim; older tool output is collapsed

    @staticmethod
    def resolve_context_window(model_name=None):
        """Return the safe context budget for the given model.
        Uses MAX_CONTEXT_TOKENS override if set (>0), otherwise auto-detects
        from the model name; a provider-entry max_ctx (discovered from the
        server's /props, /api/tags or /v1/models — set by /swarm and model
        picks) backs up unknown model names; 176000 fallback last."""
        model = model_name or Config.MODEL or ""
        model_lower = model.lower()
        # Auto-detect from model name
        for pattern, window in sorted(Config.MODEL_CONTEXT_MAP.items(), key=lambda x: -len(x[0])):
            if pattern in model_lower:
                budget = int(window * 0.80)  # 20% headroom for response + system prompt
                if Config.MAX_CONTEXT_TOKENS > 0:
                    return min(Config.MAX_CONTEXT_TOKENS, budget)
                return budget
        # User override with no model match
        if Config.MAX_CONTEXT_TOKENS > 0:
            return Config.MAX_CONTEXT_TOKENS
        # Provider-entry max_ctx (server-reported context size)
        _reg_row = PROVIDER_REGISTRY.get(Config.PROVIDER or "") or {}
        _mx = _reg_row.get("max_ctx")
        if isinstance(_mx, int) and _mx > 0:
            return int(_mx * 0.80)
        return 176000  # fallback (220K * 0.80)

    PROVIDER = "local"  # Current provider name
    DEBUG = False  # Debug logging enabled
    CONFIG_FILE = os.path.join(_PRISM32_HOME, "config.json")
    CUSTOM_THEME = None  # User-defined theme name
    CUSTOM_ARCH_MAP = {}  # User-defined arch pattern -> label mappings
    SESSION_ONLY_KEYS = set()  # config.json keys protected from persistence (CLI overrides)

    @classmethod
    def save_config(cls):
        """Save current config to file with timeout-safe write."""
        try:
            # api_key: str for 0/1 keys, list when fallback keys exist
            # (Feature 1). The fallback chain is only persisted while it is
            # consistent with the primary key — direct API_KEY reassignments
            # (CLI --api-key, factory resets) must not resurrect stale keys.
            _pkey = (cls.API_KEY or "").strip()
            _chain = _as_key_list(cls.API_KEYS)
            _key_store = _store_key_value(_chain if (_pkey and _chain and _chain[0] == _pkey)
                                          else [_pkey])
            data = {
                "api_base": cls.API_BASE,
                "custom_api_base": cls.CUSTOM_API_BASE,
                "model": cls.MODEL,
                "subagent_model": cls.SUBAGENT_MODEL,
                "subagent_provider": cls.SUBAGENT_PROVIDER,
                "subagent_fallbacks": list(cls.SUBAGENT_FALLBACKS or []),
                "root_pass": cls.ROOT_PASS,
                "api_key": _key_store,
                "temperature": cls.TEMPERATURE,
                "theme": cls.THEME,
                "provider": cls.PROVIDER,
                "max_history": cls.MAX_HISTORY,
                "max_response_tokens": cls.MAX_RESPONSE_TOKENS,
                "cmd_timeout": cls.CMD_TIMEOUT,
                "ai_timeout": cls.AI_TIMEOUT,
                "goal_max_steps": cls.GOAL_MAX_STEPS,
                "subagent_max_steps": cls.SUBAGENT_MAX_STEPS,
                "max_concurrent_subagents": cls.MAX_CONCURRENT_SUBAGENTS,
                "subagent_context_tokens": cls.SUBAGENT_CONTEXT_TOKENS,
                "auto_compact_tokens": cls.AUTO_COMPACT_TOKENS,
                "auto_compact_pct": cls.AUTO_COMPACT_PCT,
                "subagent_ai_timeout": cls.SUBAGENT_AI_TIMEOUT,
                "sse_first_token_timeout": cls.SSE_FIRST_TOKEN_TIMEOUT,
                "mission_max_steps": cls.MISSION_MAX_STEPS,
                "auto_save_interval": cls.AUTO_SAVE_INTERVAL,
                "stream": cls.STREAM,
                "slow_cpu": cls.SLOW_CPU,
                "thinking_effort": cls.THINKING_EFFORT,
                "max_memory_ctx": cls.MAX_MEMORY_CTX,
                "max_context_tokens": cls.MAX_CONTEXT_TOKENS,
                "context_recent_floor": cls.CONTEXT_RECENT_FLOOR,
                "context_compress_keep": cls.CONTEXT_COMPRESS_KEEP,
                "agent_name": cls.AGENT_NAME,
                "custom_arch_map": cls.CUSTOM_ARCH_MAP,
                "verify_ssl": cls.VERIFY_SSL,
                "prompt_caching": cls.PROMPT_CACHING,
            }
            # Preserve fields prism32 doesn't own, plus session-only CLI
            # overrides (set via --model/--api/--api-key) which must keep
            # their on-disk values. Without this, the first in-session save
            # dropped the installer-written providers.<name>.api_key entries
            # and strangled freshly installed keys on disk.
            old = None
            if os.path.exists(cls.CONFIG_FILE):
                try:
                    with open(cls.CONFIG_FILE, 'r', encoding='utf-8') as f:
                        old = json.load(f)
                except Exception as e:
                    # Corrupt on-disk config: quarantine it BEFORE the
                    # rewrite so recoverable data isn't destroyed, and say so.
                    try:
                        os.replace(cls.CONFIG_FILE,
                                   f"{cls.CONFIG_FILE}.corrupt.{int(time.time())}")
                        print(f"  Config was unparsable ({e}) — moved to "
                              f"{os.path.basename(cls.CONFIG_FILE)}.corrupt.* and rewritten with current settings")
                    except OSError:
                        pass
            if isinstance(old, dict):
                if "providers" in old and "providers" not in data:
                    data["providers"] = old["providers"]
                for k in cls.SESSION_ONLY_KEYS:
                    if k in old:
                        data[k] = old[k]
            _safe_write_json(cls.CONFIG_FILE, data, timeout=5)
        except Exception as e:
            print(f"  Config save failed: {e}")
    
    @classmethod
    def set_provider_entry(cls, name, api_base=None, model=None, api_key=None,
                           persist=True, max_ctx=None):
        """Create/update one providers.<name> entry (api base, default model,
        per-provider key, max context window in tokens — the metrics line
        and trim budgets read it). Persists to config.json and updates the
        registry."""
        if not name:
            return False
        # Clean URL: strip web-UI fragments (/#/), query strings (?q=), and
        # trailing slashes — the user pastes browser URLs like
        # http://192.168.0.244:8090/#/ which break API calls (HTTP 415).
        if api_base:
            api_base = str(api_base).strip()
            # Remove fragment (#/...) and query string
            _hash = api_base.find('#')
            if _hash != -1:
                api_base = api_base[:_hash]
            _q = api_base.find('?')
            if _q != -1:
                api_base = api_base[:_q]
            api_base = api_base.rstrip('/')
        try:
            data = {}
            if os.path.exists(cls.CONFIG_FILE):
                try:
                    with open(cls.CONFIG_FILE, 'r', encoding='utf-8') as f:
                        data = json.load(f) or {}
                except Exception as e:
                    # Corrupt config: quarantine rather than overwrite — a
                    # plain rewrite would persist ONLY the providers section
                    # and erase every other setting on disk. Registry-only
                    # update keeps this session working.
                    try:
                        os.replace(cls.CONFIG_FILE,
                                   f"{cls.CONFIG_FILE}.corrupt.{int(time.time())}")
                    except OSError:
                        pass
                    print(f"  Config unparsable ({e}) — quarantined; provider f'{name}' "
                          f"updated in registry for this session only")
                    _registry_update_mem(name, api_base, model, api_key)
                    # Quarantine path must wire the ACTIVE provider's key
                    # too — /provider edit calls this directly, and the
                    # registry-only update left Config.API_KEY empty
                    # (the 401-no-key-sent class).
                    if api_key is not None and (cls.PROVIDER or "").strip() == name:
                        _kl = _as_key_list(api_key)
                        cls.API_KEY = _kl[0] if _kl else ""
                        cls.API_KEYS = list(_kl)
                        cls.SESSION_ONLY_KEYS.discard("api_key")
                    return False
            provs = data.get("providers") or {}
            entry = dict(provs.get(name) or {})
            if api_base is not None:
                entry["api_base"] = api_base
            if model is not None:
                entry["model"] = model
            if api_key is not None:
                # str OR list of fallback keys (Feature 1) — a single string
                # stays a string on disk for back-compat.
                entry["api_key"] = _store_key_value(api_key)
            if max_ctx is not None:
                # Max context window (tokens) — the token-speed metrics line
                # and the trim budget read providers.<name>.max_ctx. None =
                # leave whatever is stored.
                try:
                    if int(max_ctx) > 0:
                        entry["max_ctx"] = int(max_ctx)
                    else:
                        entry.pop("max_ctx", None)
                except (TypeError, ValueError):
                    pass
            provs[name] = entry
            # Setting the ACTIVE provider's key wires it into the request
            # path too (top-level api_key), not just the registry entry.
            # Bugsweep C1: the same must hold for a BASE edit — the operator
            # could fix a dead endpoint with /provider api or the edit
            # wizard, watch /provider list show the new URL, and requests
            # kept hitting the old one forever (live Config.API_BASE).
            if (cls.PROVIDER or "").strip() == name and api_base:
                cls.API_BASE = str(api_base).strip()
                cls.CUSTOM_API_BASE = False
            if (cls.PROVIDER or "").strip() == name and api_key is not None:
                _kl = _as_key_list(api_key)
                data["api_key"] = _store_key_value(_kl)
                cls.API_KEY = _kl[0] if _kl else ""
                cls.API_KEYS = list(_kl)
                cls.SESSION_ONLY_KEYS.discard("api_key")
            data["providers"] = provs
            if persist:
                _safe_write_json(cls.CONFIG_FILE, data, timeout=5)
            if name not in PROVIDER_REGISTRY:
                PROVIDER_REGISTRY[name] = {}
            # MERGE, don't clobber (UX audit 2026-11-24, verified broken):
            # a key-only update on a built-in used to overwrite the
            # registry row with entry.get("api_base", "") == "" — the
            # provider then showed '(no url)', /model couldn't see it,
            # and switching silently kept the dead local endpoint. Unset
            # entry fields keep the existing registry/built-in values.
            _reg = PROVIDER_REGISTRY[name]
            _reg.setdefault("name", name.replace("_", " ").title())
            _reg.setdefault("api_base", "")
            _reg.setdefault("model", "")
            _reg["api_base"] = entry.get("api_base") or _reg["api_base"]
            _reg["model"] = entry.get("model") or _reg["model"]
            if entry.get("max_ctx"):
                _reg["max_ctx"] = entry["max_ctx"]
            if not _reg.get("description"):
                _reg["description"] = "Configured by user"
            _ek = _as_key_list(entry.get("api_key"))
            if _ek:
                _set_row_keys(PROVIDER_REGISTRY[name], _ek)
            elif api_key is not None:
                # Explicitly set (possibly empty) key: an empty value means
                # "cleared" — drop the stale in-memory key too.
                PROVIDER_REGISTRY[name].pop("default_key", None)
                PROVIDER_REGISTRY[name].pop("api_keys", None)
            return True
        except Exception as e:
            print(f"  Provider save failed: {e}")
            return False

    @classmethod
    def add_provider_key(cls, name, key):
        """Append a fallback API key to providers.<name>.api_key (Feature 1:
        multi-key provider fallback). The stored value promotes from string
        to list when the second key lands. Returns True on success."""
        key = key.strip() if isinstance(key, str) else ""
        if not name or not key:
            return False
        existing = _row_key_list(PROVIDER_REGISTRY.get(name) or {})
        try:
            if os.path.exists(cls.CONFIG_FILE):
                with open(cls.CONFIG_FILE, 'r', encoding='utf-8') as f:
                    data = json.load(f) or {}
                _disk = _as_key_list(((data.get("providers") or {}).get(name) or {}).get("api_key"))
                if _disk:
                    existing = _disk
        except Exception:
            pass
        if key not in existing:
            existing.append(key)
        return cls.set_provider_entry(name, api_key=existing)

    @classmethod
    def resolve_api_key(cls, value):
        """Resolve an api_key value to real key(s) at use time.

        Values stored by `/provider key <name> <key> --secure` are the
        marker "secret-tool:<name>" on disk (and in the registry /
        Config.API_KEY); the real key is fetched from libsecret here,
        cached per session. Plain keys pass through unchanged. Accepts:
        a key string, a list of key strings, or a provider entry dict
        (config-style {"api_key": ...} or registry-style
        {"default_key"/"api_keys"}). Returns a resolved string for
        str/dict input, a list for list input, "" when nothing
        resolves. Never raises — a failed lookup yields "" and callers
        show their own auth diagnostics."""
        def _resolve_str(k):
            k = k.strip() if isinstance(k, str) else ""
            if k.startswith(SECRET_TOOL_MARKER):
                return _secret_tool_lookup(k[len(SECRET_TOOL_MARKER):])
            return k
        if value is None:
            return ""
        if isinstance(value, dict):
            # Provider entry: config.json shape first, registry row second.
            keys = _as_key_list(value.get("api_key"))
            if not keys:
                keys = _row_key_list(value)
            return _resolve_str(keys[0]) if keys else ""
        if isinstance(value, (list, tuple)):
            out = []
            for k in value:
                rk = _resolve_str(k)
                if rk and rk not in out:
                    out.append(rk)
            return out
        return _resolve_str(value)

    @classmethod
    def remove_provider_entry(cls, name):
        """Delete one providers.<name> entry from disk and the registry."""
        try:
            if os.path.exists(cls.CONFIG_FILE):
                with open(cls.CONFIG_FILE, 'r', encoding='utf-8') as f:
                    data = json.load(f) or {}
                provs = data.get("providers") or {}
                if name in provs:
                    del provs[name]
                    data["providers"] = provs
                    _safe_write_json(cls.CONFIG_FILE, data, timeout=5)
        except Exception as e:
            print(f"  Provider remove failed: {e}")
            return False
        PROVIDER_REGISTRY.pop(name, None)
        if Config.SUBAGENT_PROVIDER == name:
            Config.SUBAGENT_PROVIDER = ""  # dangling pointer guard
        return True

    @classmethod
    def load_config(cls):
        """Load config from file."""
        if not os.path.exists(cls.CONFIG_FILE):
            return
        try:
            with open(cls.CONFIG_FILE, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if "api_base" in data: cls.API_BASE = data["api_base"]
            if "custom_api_base" in data: cls.CUSTOM_API_BASE = bool(data["custom_api_base"])
            if "model" in data: cls.MODEL = data["model"]
            # Merge the per-provider section FIRST: install.sh stores keys under
            # providers.<name>.api_key, and the active-provider fallback below
            # consults PROVIDER_REGISTRY[...]["default_key"] — parsing this
            # section after that lookup left freshly installed keys stranded
            # in the registry and Config.API_KEY empty on first boot.
            if "providers" in data:
                for prov_name, prov_cfg in data["providers"].items():
                    if prov_name not in PROVIDER_REGISTRY:
                        PROVIDER_REGISTRY[prov_name] = {}
                    _p_reg = PROVIDER_REGISTRY[prov_name]
                    _p_reg.setdefault("name", prov_name.replace("_", " ").title())
                    _p_reg.setdefault("api_base", "")
                    _p_reg.setdefault("model", "")
                    # MERGE (UX audit 2026-11-24): a key-only disk entry used
                    # to re-clobber the built-in base/model on every boot —
                    # `prov_cfg.get("api_base", cls.API_BASE)` fell back to
                    # the dead local URL for built-ins. Fall back to the
                    # BUILT-IN defaults, never the local placeholder.
                    _p_reg["api_base"] = prov_cfg.get("api_base") or _p_reg["api_base"]
                    _p_reg["model"] = prov_cfg.get("model") or _p_reg["model"]
                    # Max context window (tokens) — persisted by /swarm and
                    # model picks; the token-speed metrics line reads it.
                    if prov_cfg.get("max_ctx"):
                        try:
                            _p_reg["max_ctx"] = int(prov_cfg["max_ctx"])
                        except (TypeError, ValueError):
                            pass
                    if not _p_reg.get("description"):
                        _p_reg["description"] = "Configured via installer"
                    # api_key may be a string OR a list of fallback keys
                    _pkl = _as_key_list(prov_cfg.get("api_key"))
                    if _pkl:
                        _set_row_keys(_p_reg, _pkl)
            if "api_key" in data:
                # str OR list of fallback keys (Feature 1)
                _kl = _as_key_list(data["api_key"])
                cls.API_KEY = _kl[0] if _kl else ""
                cls.API_KEYS = list(_kl)
            if "temperature" in data: cls.TEMPERATURE = data["temperature"]
            if "theme" in data: cls.THEME = data["theme"]
            if "provider" in data:
                cls.PROVIDER = data["provider"]
                # Only apply registry defaults for fields that were NOT explicitly saved
                if data["provider"] in PROVIDER_REGISTRY:
                    reg = PROVIDER_REGISTRY[data["provider"]]
                    if "api_base" not in data:
                        cls.API_BASE = reg.get("api_base", cls.API_BASE)
                    if "model" not in data:
                        cls.MODEL = reg.get("model", cls.MODEL)
                    # Registry key lift: an EMPTY top-level key must not
                    # shadow the active provider's stored key. save_config
                    # persists api_key: "" whenever it was unset, so the
                    # old `if "api_key" not in data` check was permanently
                    # false after the first config save — every boot came
                    # up keyless and every request 401'd (NO key sent).
                    if not (cls.API_KEY or "").strip():
                        _regk = _row_key_list(reg)
                        if _regk:
                            cls.API_KEY = _regk[0]
                            cls.API_KEYS = list(_regk)
            if "max_history" in data:
                cls.MAX_HISTORY = _tolerant_int(data["max_history"], cls.MAX_HISTORY)
            if "max_response_tokens" in data:
                cls.MAX_RESPONSE_TOKENS = _tolerant_int(data["max_response_tokens"], cls.MAX_RESPONSE_TOKENS)
            if "cmd_timeout" in data:
                cls.CMD_TIMEOUT = _tolerant_int(data["cmd_timeout"], cls.CMD_TIMEOUT)
            if "ai_timeout" in data:
                # Floor at 60s: a too-small persisted value must not
                # reintroduce the flex-model drop this setting fixes.
                cls.AI_TIMEOUT = max(60, _tolerant_int(data["ai_timeout"], cls.AI_TIMEOUT))
            if "goal_max_steps" in data:
                # Accept the operator's value (bugsweep C5): the old
                # value-sniff migration ('50 means the ancient default')
                # silently turned /maxsteps 50 into 1000 on every reload.
                cls.GOAL_MAX_STEPS = max(1, _tolerant_int(data["goal_max_steps"], cls.GOAL_MAX_STEPS))
            if "auto_save_interval" in data:
                cls.AUTO_SAVE_INTERVAL = _tolerant_int(data["auto_save_interval"], cls.AUTO_SAVE_INTERVAL)
            if "stream" in data: cls.STREAM = bool(data["stream"])
            if "thinking_effort" in data: cls.THINKING_EFFORT = data["thinking_effort"]
            if "max_memory_ctx" in data:
                cls.MAX_MEMORY_CTX = _tolerant_int(data["max_memory_ctx"], cls.MAX_MEMORY_CTX)
            if "max_context_tokens" in data:
                cls.MAX_CONTEXT_TOKENS = _tolerant_int(data["max_context_tokens"], cls.MAX_CONTEXT_TOKENS)
            if "context_recent_floor" in data:
                cls.CONTEXT_RECENT_FLOOR = _tolerant_int(data["context_recent_floor"], cls.CONTEXT_RECENT_FLOOR)
            if "context_compress_keep" in data:
                cls.CONTEXT_COMPRESS_KEEP = _tolerant_int(data["context_compress_keep"], cls.CONTEXT_COMPRESS_KEEP)
            if "slow_cpu" in data: cls.SLOW_CPU = data["slow_cpu"]
            if "verify_ssl" in data:
                cls.VERIFY_SSL = bool(data["verify_ssl"])
            else:
                cls.VERIFY_SSL = os.environ.get("PRISM32_VERIFY_SSL", "1").lower() not in ("0", "false", "no", "off")
            if "prompt_caching" in data:
                cls.PROMPT_CACHING = bool(data["prompt_caching"])
            if "subagent_model" in data: cls.SUBAGENT_MODEL = data["subagent_model"]
            if "subagent_provider" in data: cls.SUBAGENT_PROVIDER = data["subagent_provider"]
            if "subagent_fallbacks" in data:
                cls.SUBAGENT_FALLBACKS = list(data["subagent_fallbacks"] or [])
            if "subagent_max_steps" in data:
                cls.SUBAGENT_MAX_STEPS = max(1, _tolerant_int(data["subagent_max_steps"], cls.SUBAGENT_MAX_STEPS))
            if "max_concurrent_subagents" in data:
                _mc = _tolerant_int(data["max_concurrent_subagents"], cls.MAX_CONCURRENT_SUBAGENTS)
                cls.MAX_CONCURRENT_SUBAGENTS = max(1, _mc)
            if "subagent_context_tokens" in data:
                cls.SUBAGENT_CONTEXT_TOKENS = max(4096, _tolerant_int(data["subagent_context_tokens"], cls.SUBAGENT_CONTEXT_TOKENS))
            if "auto_compact_tokens" in data:
                cls.AUTO_COMPACT_TOKENS = max(0, _tolerant_int(data["auto_compact_tokens"], cls.AUTO_COMPACT_TOKENS))
            if "auto_compact_pct" in data:
                cls.AUTO_COMPACT_PCT = max(10, min(100, _tolerant_int(data["auto_compact_pct"], cls.AUTO_COMPACT_PCT)))
            if "subagent_ai_timeout" in data:
                cls.SUBAGENT_AI_TIMEOUT = max(30, _tolerant_int(data["subagent_ai_timeout"], cls.SUBAGENT_AI_TIMEOUT))
            if "sse_first_token_timeout" in data:
                cls.SSE_FIRST_TOKEN_TIMEOUT = max(0, _tolerant_int(data["sse_first_token_timeout"], cls.SSE_FIRST_TOKEN_TIMEOUT))
            if "mission_max_steps" in data:
                cls.MISSION_MAX_STEPS = max(1, _tolerant_int(data["mission_max_steps"], cls.MISSION_MAX_STEPS))
            if "root_pass" in data: cls.ROOT_PASS = data["root_pass"]
            if "agent_name" in data: cls.AGENT_NAME = data["agent_name"]
            if "custom_arch_map" in data and isinstance(data["custom_arch_map"], dict):
                cls.CUSTOM_ARCH_MAP = data["custom_arch_map"]
        except Exception as e:
            print(f"  Config load failed ({cls.CONFIG_FILE}): {e}")

if _LOW_RAM:
    Config.MAX_CONTEXT_TOKENS = 4000

# ── Resilient helpers ──
def estimate_tokens(text):
    '''Rough token count. Handles str / list / None / other.

    Two corrections (bugsweep C6/C14): image parts used to be counted as
    raw base64 (a 300KB PNG scored ~102K tokens vs a real ~1-2K — trim
    then DROPPED the multimodal turn); CJK-heavy text was counted at
    len//4 while real BPE yields ~1 token per CJK char (4x underestimate
    → trim never fired → provider-side overflow mid-task).'''
    if text is None:
        return 0
    if isinstance(text, str):
        return _estimate_str_tokens(text)
    if isinstance(text, list):
        total = 0
        for part in text:
            if isinstance(part, dict):
                if part.get("type") == "image_url":
                    # Vision models bill images ~1-2K tokens, never base64
                    # length — a fixed 1500 keeps multimodal turns alive.
                    total += 1500
                else:
                    total += _estimate_str_tokens(str(part.get("text", "")))
            elif isinstance(part, str):
                total += _estimate_str_tokens(part)
            else:
                total += _estimate_str_tokens(str(part))
        return total
    return _estimate_str_tokens(str(text))

def _estimate_str_tokens(s):
    """len//4 for ASCII; non-ASCII (CJK etc.) costs ~1 token per char."""
    if not s:
        return 0
    non_ascii = sum(1 for ch in s if ord(ch) > 127)
    if non_ascii > len(s) // 8:
        # Heavy non-ASCII: mixed estimate — CJK ~1 token/char, ASCII //4.
        return non_ascii + (len(s) - non_ascii) // 4
    return len(s) // 4

def _msg_tokens(m):
    """Estimate tokens for a full message dict (content + tool_calls)."""
    if not isinstance(m, dict):
        return 0
    total = estimate_tokens(m.get("content", ""))
    tc = m.get("tool_calls")
    if tc:
        for call in tc:
            total += estimate_tokens(str(call))
    return total

def context_pct(history, budget=None):
    total = sum(_msg_tokens(m) for m in history)
    ctx = budget if budget else Config.resolve_context_window()
    return min(999, int(total / ctx * 100)) if ctx > 0 else 0

# ── Context management with intelligent summarization ──────

_CONTEXT_SUMMARY = ""
_ACTIVE_GOAL = ""
_SESSION_STATE = {"discoveries": [], "errors": [], "trim_count": 0}

def set_active_goal(goal_text):
    global _ACTIVE_GOAL, _SESSION_STATE
    _ACTIVE_GOAL = goal_text
    _SESSION_STATE = {"discoveries": [], "errors": [], "trim_count": 0}

def clear_active_goal():
    global _ACTIVE_GOAL, _SESSION_STATE, _CONTEXT_SUMMARY
    _ACTIVE_GOAL = ""
    _SESSION_STATE = {"discoveries": [], "errors": [], "trim_count": 0}
    _CONTEXT_SUMMARY = ""

def _extract_key_facts(content, max_facts=8):
    """Extract the most information-dense lines from text.
    Prioritizes IPs, paths, errors, package names, versions."""
    if not isinstance(content, str) or not content.strip():
        return []
    lines = content.replace('\r', '\n').split('\n')
    priorities = [
        (re.compile(r'\b(?:\d{1,3}\.){3}\d{1,3}\b'), 3),
        (re.compile(r'(/[\w./-]+)+'), 3),
        (re.compile(r'(?:error|ERROR|Error|fail|FAIL|Fail|denied|DENIED|not found|NOT FOUND)', re.IGNORECASE), 3),
        (re.compile(r'\b(?:apt|pip|npm|yarn|brew|pkg|opkg|dnf|yum|pacman)\s+\w+'), 2),
        (re.compile(r'\b(?:version|v\d+\.\d+)', re.IGNORECASE), 2),
    ]
    scored = []
    for line in lines:
        line = line.strip()
        if len(line) < 5 or len(line) > 200:
            continue
        score = 0
        for pattern, weight in priorities:
            if pattern.search(line):
                score += weight
        if score > 0:
            scored.append((score, line))
    scored.sort(key=lambda x: -x[0])
    return [line for _, line in scored[:max_facts]]

def _build_context_refresher(history, keep_count=0):
    """Build an intelligent summary of DROPPED messages only (not the kept ones).
    
    Extracts:
    - OBJECTIVE: the active goal (or the original task/subagent task —
      recovered from an earlier summary if one exists, so repeated trims
      never lose it)
    - DISCOVERIES: key facts from command results (IPs, paths, errors)
    - ERRORS: recurring problems
    - LAST ANALYSIS: compressed key points from last assistant response
    - RECENT DROPPED: last few messages that were dropped (for continuity)

    _TRIM_LOCK: the shared _SESSION_STATE facts dict is mutated here —
    parallel subagent trims used to leak facts across agents' summaries.
    """
    global _CONTEXT_SUMMARY
    with _TRIM_LOCK:
        return _build_context_refresher_locked(history, keep_count)


def _build_context_refresher_locked(history, keep_count=0):
    global _CONTEXT_SUMMARY
    parts = []

    obj = _ACTIVE_GOAL
    if not obj:
        # No mission goal: preserve the ORIGINAL request instead. The old
        # refresher only extracted Executed-facts and [User answered] —
        # trim_history dropped history[1] (the user's actual task, or a
        # subagent's "Task: ..." message) with no trace, so long sessions
        # and 200-step subagents silently forgot what they were asked to
        # do (accuracy audit 2026-11: primary cause of "smart model fails
        # simple tasks").
        for m in history[1:200]:
            if not isinstance(m, dict):
                continue
            role = m.get("role", "")
            c = m.get("content", "")
            if not isinstance(c, str) or not c.strip():
                continue
            # An earlier [SESSION CONTEXT] summary already baked the
            # objective in — recover it so trims never lose it.
            _mo = re.search(r'^OBJECTIVE: (.+)$', c, re.MULTILINE)
            if _mo:
                obj = _mo.group(1)[:400]
                break
            if role != "user":
                continue
            if len(c) > 2000:
                continue
            if c.startswith("Task:"):
                obj = c[:400]
                break
            # Harness-generated user messages are not the objective.
            if (c.startswith("Executed:") or c.startswith("[") or
                    c.startswith("GOAL:") or c.startswith("You are in")):
                continue
            obj = c[:400]
            break
    if obj:
        parts.append(f"OBJECTIVE: {obj}")

    # USER REQUESTS: preserve EVERY real user message from the dropped
    # range (owner request 2026-11-24: 'prompts from the user should not
    # be lost so the agent doesn't forget'). Harness-generated user
    # messages (Executed:, [QUANTUM UPDATE], notifications) are skipped.
    _user_reqs = []
    dropped = history[1:-keep_count] if keep_count > 0 else history[1:]

    # USER REQUESTS: preserve EVERY real user message from the dropped
    # range (owner request 2026-11-24: 'prompts from the user should not
    # be lost so the agent doesn't forget'). Harness-generated user
    # messages (Executed:, [QUANTUM UPDATE], notifications) are skipped.
    _user_reqs = []
    for m in dropped:
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        c = m.get("content", "")
        if not isinstance(c, str) or not c.strip():
            continue
        if (c.startswith("Executed:") or c.startswith("[") or
                c.startswith("GOAL:") or c.startswith("Task:") or
                c.startswith("You are in") or c.startswith("PROTOCOL RESET") or
                c.startswith("LOOP GUARD")):
            continue
        _req = " ".join(c.split())[:200]
        if _req and _req not in [r[:80] for r in _user_reqs]:
            _user_reqs.append(_req)
    if _user_reqs:
        parts.append("USER REQUESTS (in order; the operator asked for these):")
        for r in _user_reqs[-10:]:
            parts.append(f"  - {r}")
    
    # Scan dropped messages for discoveries and errors
    discoveries = list(_SESSION_STATE.get("discoveries", []))
    errors = list(_SESSION_STATE.get("errors", []))
    
    for m in dropped:
        if not isinstance(m, dict):
            continue
        content = m.get("content", "")
        role = m.get("role", "")
        if role == "user" and isinstance(content, str) and "Executed:" in content:
            facts = _extract_key_facts(content, max_facts=3)
            for f in facts:
                if f not in discoveries and len(discoveries) < 12:
                    discoveries.append(f)
                if any(w in f.lower() for w in ["error", "fail", "denied", "not found"]):
                    if f not in errors and len(errors) < 5:
                        errors.append(f)
        elif role == "user" and isinstance(content, str) and "[User answered]" in content:
            answer = content.replace("[User answered]:", "").strip()[:150]
            if answer:
                discoveries.append(f"User said: {answer}")
    
    _SESSION_STATE["discoveries"] = discoveries
    _SESSION_STATE["errors"] = errors
    
    if discoveries:
        parts.append("DISCOVERIES:")
        for d in discoveries[-10:]:
            parts.append(f"  - {d}")
    
    if errors:
        parts.append("ERRORS:")
        for e in errors:
            parts.append(f"  - {e}")
    
    # Last assistant analysis from dropped messages (compressed)
    dropped_asst = [m for m in dropped if isinstance(m, dict) and m.get("role") == "assistant"]
    if dropped_asst:
        last_asst = dropped_asst[-1].get("content", "")
        if isinstance(last_asst, str) and last_asst.strip():
            key_facts = _extract_key_facts(last_asst, max_facts=4)
            if key_facts:
                parts.append("LAST ANALYSIS (key points):")
                for f in key_facts:
                    parts.append(f"  - {f}")
            else:
                parts.append(f"LAST ANALYSIS: {last_asst[:300]}")
    
    summary = "\n".join(parts)
    if summary.strip():
        _CONTEXT_SUMMARY = summary
    return summary if summary.strip() else ""

_TRIM_LOCK = threading.RLock()  # re-entrant: trim_history → _build_context_refresher

def trim_history(history, max_tokens=None):
    """Aggressive intelligent trimming with multi-level summarization.
    
    Strategy:
    1. Reserve 8K tokens for the most recent messages (fixed floor)
    2. Build an intelligent summary of messages that will be dropped
    3. Inject summary as a system message after the system prompt
    4. Keep the newest messages up to the 8K reserve
    5. Compress old command results in kept messages
    """
    global _SESSION_STATE
    if max_tokens is None:
        max_tokens = Config.resolve_context_window()
    if not history:
        return history
    
    total = sum(_msg_tokens(m) for m in history)
    if total <= max_tokens:
        return history

    # Cross-thread serialization: parallel subagent loops all trim against
    # the SHARED _SESSION_STATE facts dict — unlocked, one agent's extracted
    # discoveries leaked into every other agent's summary (audit 2026-11).
    # Each trim is sub-ms, so holding the lock for the whole build is safe.
    with _TRIM_LOCK:
        return _trim_history_locked(history, max_tokens, total)


def _trim_history_locked(history, max_tokens, total):
    global _SESSION_STATE
    _SESSION_STATE["trim_count"] = _SESSION_STATE.get("trim_count", 0) + 1
    
    system_prompt = history[0]
    system_tokens = _msg_tokens(system_prompt)
    
    # Fixed recent floor: configurable (default 8K) or 30% of window, whichever is larger
    # This ensures the agent always has enough recent context to continue
    recent_floor = max(Config.CONTEXT_RECENT_FLOOR, int(max_tokens * 0.30))
    summary_budget = max_tokens - system_tokens - recent_floor
    
    if summary_budget < 2000:
        # Very tight context — reduce recent floor, but CLAMP it to the
        # budget (bugsweep C7): the old floor could exceed max_tokens
        # itself, so trim_history RETURNED more tokens than its budget —
        # tiny-window models got the overflow-400s the trim exists to stop.
        recent_floor = min(max(Config.CONTEXT_RECENT_FLOOR // 2, int(max_tokens * 0.50)),
                           max(1000, max_tokens - system_tokens - 500))
        summary_budget = max(1000, max_tokens - system_tokens - recent_floor)
    
    # Keep the newest messages up to recent_floor tokens
    rest = history[1:]
    kept = []
    kept_tokens = 0
    for m in reversed(rest):
        if not isinstance(m, dict):
            continue
        tok = _msg_tokens(m)
        if kept_tokens + tok <= recent_floor:
            kept.insert(0, m)
            kept_tokens += tok
        else:
            break
    
    # Build summary of dropped messages (NOT the kept ones)
    refresher = _build_context_refresher(history, keep_count=len(kept))
    
    # If summary is too long, compress it
    refresher_tokens = estimate_tokens(refresher)
    if summary_budget > 0 and refresher_tokens > summary_budget:
        lines = refresher.split('\n')
        compressed = []
        char_budget = summary_budget * 4
        current = 0
        for line in lines:
            if current + len(line) > char_budget:
                break
            compressed.append(line)
            current += len(line)
        refresher = "\n".join(compressed)
    
    result = [system_prompt]
    if refresher.strip():
        result.append({"role": "system", "content": f"[SESSION CONTEXT — prior conversation summarized to save space]\n{refresher}\n[END SUMMARY — continue working.]"})
    
    # Compress old command results in kept messages (keep newest few raw)
    raw_keep = 3
    for i, m in enumerate(kept):
        if not isinstance(m, dict):
            continue
        role = m.get("role", "")
        content = m.get("content", "")
        if role == "user" and isinstance(content, str) and "Executed:" in content and "Result:" in content:
            if i < len(kept) - raw_keep:
                facts = _extract_key_facts(content, max_facts=3)
                if facts:
                    cmd_line = content.split("Result:")[0].strip()[:100]
                    kept[i] = dict(m, content=f"{cmd_line}\nResults: {'; '.join(facts)}")
    
    result.extend(kept)
    return result

def compact_history(history, budget=None):
    """/compact — manual context squeeze. Compresses old tool turns,
    then forces a trim (default: down to half the context window; a
    caller-provided budget trims to that instead).
    Mutates `history` in place; returns (before_pct, after_pct)."""
    before = context_pct(history)
    squeezed = compress_tool_turns(list(history))
    target = budget if budget else max(2000, Config.resolve_context_window() // 2)
    squeezed = trim_history(squeezed, target)
    history[:] = squeezed
    return before, context_pct(history)

def _auto_compact_if_expensive(history):
    """Summarize the conversation when it approaches the model's ACTUAL
    context window (owner request 2026-11-24: 'compact at 80% of how much
    context the model actually has'). Fires at AUTO_COMPACT_PCT of the
    resolved window, compacting to ~40% so prefill cost halves; an
    optional absolute AUTO_COMPACT_TOKENS cap ORs in for tiny-window
    models. Summary preserves objective, user requests and discoveries."""
    pct_threshold = max(10, getattr(Config, "AUTO_COMPACT_PCT", 80))
    token_threshold = max(0, getattr(Config, "AUTO_COMPACT_TOKENS", 0))
    try:
        total = sum(_msg_tokens(m) for m in history)
    except Exception:
        return False
    window = Config.resolve_context_window()
    _why = None
    if window > 0 and (total / window * 100) >= pct_threshold:
        _why = f"{pct_threshold}% of the {window//1000}K-token window"
        _budget = max(2000, int(window * 0.40))
    elif token_threshold > 0 and total > token_threshold:
        _why = f"{token_threshold} tokens"
        _budget = max(2000, token_threshold // 2)
    else:
        return False
    try:
        before = context_pct(history)
        compact_history(history, budget=_budget)
        after = context_pct(history)
        viz.status(f"Auto-compact: {before}% → {after}% context "
                   f"(crossed {_why} — summary preserves objective, "
                   "user requests and discoveries)", "warning")
        return True
    except Exception:
        return False

def _collapse_text_middle(text, head_lines=5, tail_lines=3, max_chars=400):
    """Collapse the middle of long text, keeping the first/last lines intact.

    Lossy for the elided middle but preserves the head (command/facts) and
    tail (final status) that an agent most needs for continuity.
    """
    if not isinstance(text, str) or len(text) <= max_chars:
        return text
    lines = text.split('\n')
    if len(lines) <= head_lines + tail_lines:
        # Few lines but MANY chars (bugsweep C9): minified JSON, base64,
        # single long error lines — the line-based check used to leave
        # them verbatim, re-billing thousands of tokens every call. Fall
        # back to a char-level head/tail slice.
        if len(text) > max_chars * 2:
            return (text[:max_chars // 2] +
                    f"\n[... {len(text) - max_chars} chars trimmed ...]\n" +
                    text[-max_chars // 2:])
        return text
    head = lines[:head_lines]
    tail = lines[-tail_lines:]
    skipped = len(lines) - head_lines - tail_lines
    return '\n'.join(head) + f'\n[... {skipped} lines trimmed ...]\n' + '\n'.join(tail)

def compress_tool_turns(messages, recent_keep=None, head_lines=4, tail_lines=3,
                        result_max=400, asst_max=3000):
    """Compress verbose tool-result content in OLDER conversation turns.

    Runs on every API call (in ask_ai) to cut token spend without waiting for
    the 75% context threshold that triggers full trim_history. Non-destructive:
    returns a NEW list and never mutates the caller's history.

    - The system prompt (index 0) is never touched.
    - The most recent ``recent_keep`` messages are preserved VERBATIM (lossless
      for recent context — never sacrifices current-turn fidelity).
    - Older ``user`` messages shaped like 'Executed: ...\\nResult:\\n...' have
      their Result body collapsed to head/tail lines.
    - Older very long ``assistant`` messages are head/tail collapsed.
    """
    if not messages or len(messages) <= 2:
        return messages
    if recent_keep is None:
        recent_keep = Config.CONTEXT_COMPRESS_KEEP
    out = list(messages)
    cutoff = len(out) - recent_keep
    if cutoff <= 1:
        return out  # only the system prompt would be in range — leave alone
    for i in range(1, cutoff):
        m = out[i]
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        content = m.get("content")
        if not isinstance(content, str) or not content:
            continue
        if role == "user" and content.startswith("Executed:"):
            # Tool-result message (harness format ONLY — the old predicate
            # `("Executed:" in content or "Result:" in content)` also
            # collapsed REAL user messages that merely mentioned the word
            # "Result:", silently mangling pasted logs and quoted output
            # back to head/tail lines).
            # Collapse as a whole: the head keeps the
            # "Executed: <cmd>" header + first result lines; the tail keeps the
            # trailing continuation ("Command output above. Continue...").
            # Operating on the whole string is robust to blank lines WITHIN the
            # command output (no fragile "\n\n" boundary split).
            if len(content) > result_max:
                out[i] = dict(m, content=_collapse_text_middle(content, head_lines + 2,
                                                                tail_lines + 1, result_max))
        elif role == "assistant" and len(content) > asst_max:
            out[i] = dict(m, content=_collapse_text_middle(content, head_lines + 2,
                                                            tail_lines, asst_max // 6))
    return out

# ── Theme Registry (built-ins) ────────────────────────────
register_theme("phosphor", primary="\x1b[92m", bright="\x1b[1;92m", dim="\x1b[2;32m", accent="\x1b[96m", warn="\x1b[93m", err="\x1b[91m", glow="\x1b[5;92m", bar="\x1b[42m")
register_theme("amber", primary="\x1b[33m", bright="\x1b[1;93m", dim="\x1b[2;33m", accent="\x1b[96m", warn="\x1b[92m", err="\x1b[91m", glow="\x1b[5;93m", bar="\x1b[43m")
register_theme("cyan", primary="\x1b[96m", bright="\x1b[1;96m", dim="\x1b[2;36m", accent="\x1b[92m", warn="\x1b[93m", err="\x1b[91m", glow="\x1b[5;96m", bar="\x1b[46m")
_EXTENDED_THEMES_REGISTERED = False

def _register_extended_themes():
    global _EXTENDED_THEMES_REGISTERED
    if _EXTENDED_THEMES_REGISTERED:
        return
    _EXTENDED_THEMES_REGISTERED = True
    if _LOW_RAM:
        return
    # ── Community Themes ─────────────────────────────────────────
    register_theme("vapor",
        primary="\033[38;5;219m", bright="\033[1;95m", dim="\033[2;38;5;245m",
        accent="\033[38;5;87m", warn="\033[38;5;228m", err="\033[38;5;203m",
        glow="\033[5;95m", bar="\033[48;5;201m")
    register_theme("nord",
        primary="\033[38;5;109m", bright="\033[1;94m", dim="\033[2;38;5;60m",
        accent="\033[38;5;143m", warn="\033[38;5;223m", err="\033[38;5;167m",
        glow="\033[5;94m", bar="\033[48;5;67m")
    register_theme("solarized",
        primary="\033[38;5;37m", bright="\033[1;36m", dim="\033[2;38;5;66m",
        accent="\033[38;5;42m", warn="\033[38;5;3m", err="\033[38;5;124m",
        glow="\033[5;36m", bar="\033[48;5;23m")
    register_theme("neon",
        primary="\033[38;5;51m", bright="\033[1;96m", dim="\033[2;38;5;239m",
        accent="\033[38;5;200m", warn="\033[38;5;226m", err="\033[38;5;196m",
        glow="\033[5;96m", bar="\033[48;5;45m")
    register_theme("retro",
        primary="\033[38;5;214m", bright="\033[1;33m", dim="\033[2;38;5;243m",
        accent="\033[38;5;228m", warn="\033[38;5;215m", err="\033[38;5;124m",
        glow="\033[5;33m", bar="\033[48;5;130m")
    register_theme("ice",
        primary="\033[38;5;159m", bright="\033[1;97m", dim="\033[2;38;5;253m",
        accent="\033[38;5;195m", warn="\033[38;5;229m", err="\033[38;5;203m",
        glow="\033[5;97m", bar="\033[48;5;117m")
    register_theme("ocean",
        primary="\033[38;5;45m", bright="\033[1;96m", dim="\033[2;38;5;24m",
        accent="\033[38;5;51m", warn="\033[38;5;214m", err="\033[38;5;196m",
        glow="\033[5;96m", bar="\033[48;5;30m")
    register_theme("sunset",
        primary="\033[38;5;208m", bright="\033[1;91m", dim="\033[2;38;5;94m",
        accent="\033[38;5;213m", warn="\033[38;5;226m", err="\033[38;5;160m",
        glow="\033[5;91m", bar="\033[48;5;166m")
    register_theme("forest",
        primary="\033[38;5;114m", bright="\033[1;32m", dim="\033[2;38;5;65m",
        accent="\033[38;5;150m", warn="\033[38;5;214m", err="\033[38;5;124m",
        glow="\033[5;32m", bar="\033[48;5;28m")
    register_theme("plasma",
        primary="\033[38;5;183m", bright="\033[1;95m", dim="\033[2;38;5;61m",
        accent="\033[38;5;169m", warn="\033[38;5;226m", err="\033[38;5;196m",
        glow="\033[5;95m", bar="\033[48;5;128m")
    # ── Transparent-terminal themes ───────────────────────────────
    register_theme("clear",
        primary="\x1b[39m", bright="\x1b[1m", dim="\x1b[2m",
        accent="\x1b[36m", warn="\x1b[33m", err="\x1b[31m",
        glow="\x1b[5m", bar="")
    register_theme("glass",
        primary="\x1b[38;5;250m", bright="\x1b[1;97m", dim="\x1b[2;38;5;245m",
        accent="\x1b[38;5;81m", warn="\x1b[38;5;220m", err="\x1b[38;5;203m",
        glow="\x1b[5;38;5;250m", bar="")
    register_theme("ghost",
        primary="\x1b[38;5;252m", bright="\x1b[1;38;5;255m", dim="\x1b[2;38;5;244m",
        accent="\x1b[38;5;122m", warn="\x1b[38;5;178m", err="\x1b[38;5;204m",
        glow="\x1b[5;38;5;252m", bar="")
    register_theme("smoke",
        primary="\x1b[38;5;240m", bright="\x1b[1;38;5;238m", dim="\x1b[2;38;5;245m",
        accent="\x1b[38;5;67m", warn="\x1b[38;5;130m", err="\x1b[38;5;124m",
        glow="\x1b[5;38;5;240m", bar="")
    # ── Light / white-terminal themes ─────────────────────────────
    register_theme("paper",
        primary="\x1b[30m", bright="\x1b[1;30m", dim="\x1b[2;30m",
        accent="\x1b[34m", warn="\x1b[33m", err="\x1b[31m",
        glow="\x1b[5;30m", bar="")
    register_theme("ink",
        primary="\x1b[34m", bright="\x1b[1;34m", dim="\x1b[2;34m",
        accent="\x1b[32m", warn="\x1b[33m", err="\x1b[31m",
        glow="\x1b[5;34m", bar="")
    register_theme("daylight",
        primary="\x1b[36m", bright="\x1b[1;90m", dim="\x1b[2;36m",
        accent="\x1b[34m", warn="\x1b[33m", err="\x1b[31m",
        glow="\x1b[5;36m", bar="")
    register_theme("slate",
        primary="\x1b[38;5;238m", bright="\x1b[1;38;5;240m", dim="\x1b[2;38;5;244m",
        accent="\x1b[34m", warn="\x1b[38;5;130m", err="\x1b[31m",
        glow="\x1b[5;38;5;238m", bar="")
    # ── Legacy 16-color / retro terminal themes ──────────────────
    register_theme("synthcity",
        primary="\x1b[96m", bright="\x1b[95m", dim="\x1b[36m",
        accent="\x1b[95m", warn="\x1b[93m", err="\x1b[91m",
        glow="\x1b[5;95m", bar="\x1b[45m")
    register_theme("outrun",
        primary="\x1b[95m", bright="\x1b[93m", dim="\x1b[35m",
        accent="\x1b[96m", warn="\x1b[92m", err="\x1b[91m",
        glow="\x1b[5;95m", bar="\x1b[104m")
    register_theme("laserdisc",
        primary="\x1b[94m", bright="\x1b[96m", dim="\x1b[34m",
        accent="\x1b[95m", warn="\x1b[93m", err="\x1b[91m",
        glow="\x1b[5;96m", bar="\x1b[44m")
    register_theme("vapordark",
        primary="\x1b[95m", bright="\x1b[97m", dim="\x1b[35m",
        accent="\x1b[96m", warn="\x1b[93m", err="\x1b[91m",
        glow="\x1b[5;95m", bar="\x1b[45m")
    register_theme("chromecrt",
        primary="\x1b[92m", bright="\x1b[97m", dim="\x1b[32m",
        accent="\x1b[96m", warn="\x1b[93m", err="\x1b[91m",
        glow="\x1b[5;92m", bar="\x1b[42m")
    register_theme("sgi",
        primary="\x1b[96m", bright="\x1b[97m", dim="\x1b[36m",
        accent="\x1b[94m", warn="\x1b[93m", err="\x1b[91m",
        glow="\x1b[5;36m", bar="\x1b[46m")
    register_theme("dec",
        primary="\x1b[32m", bright="\x1b[92m", dim="\x1b[2;32m",
        accent="\x1b[33m", warn="\x1b[33m", err="\x1b[91m",
        glow="\x1b[5;92m", bar="\x1b[42m")
    register_theme("monoamber",
        primary="\x1b[33m", bright="\x1b[93m", dim="\x1b[2;33m",
        accent="\x1b[93m", warn="\x1b[93m", err="\x1b[91m",
        glow="\x1b[5;33m", bar="\x1b[43m")
    register_theme("iris",
        primary="\x1b[37m", bright="\x1b[97m", dim="\x1b[2;37m",
        accent="\x1b[34m", warn="\x1b[33m", err="\x1b[31m",
        glow="\x1b[5;37m", bar="\x1b[44m")
    register_theme("hpterm",
        primary="\x1b[92m", bright="\x1b[93m", dim="\x1b[32m",
        accent="\x1b[96m", warn="\x1b[93m", err="\x1b[91m",
        glow="\x1b[5;92m", bar="\x1b[46m")
    register_theme("ember",
        primary="\x1b[38;5;208m", bright="\x1b[1;38;5;214m", dim="\x1b[38;5;240m",
        accent="\x1b[38;5;226m", warn="\x1b[38;5;220m", err="\x1b[38;5;196m",
        glow="\x1b[5;38;5;208m", bar="\x1b[48;5;236m")
    register_theme("cyberspace",
        primary="\x1b[38;5;51m",       # electric cyan
        bright="\x1b[1;38;5;213m",     # hot pink BOLD
        dim="\x1b[2;38;5;240m",        # dark gray
        accent="\x1b[38;5;141m",       # purple
        warn="\x1b[38;5;226m",         # yellow
        err="\x1b[1;38;5;196m",        # red BOLD
        glow="\x1b[5;38;5;51m",        # blinking cyan (busy only)
        bar="\x1b[48;5;201;38;5;51m",  # magenta background + electric cyan text
        neon="\x1b[38;5;199m",         # true magenta
        inverse="\x1b[7;1;38;5;51m")   # reversed bold cyan
    register_theme("cyber",
        primary="\033[38;5;51m", bright="\033[1;38;5;213m", dim="\033[2;38;5;240m",
        accent="\033[38;5;141m", warn="\033[38;5;226m", err="\033[38;5;196m",
        glow="\033[5;38;5;51m", bar="\033[48;5;201m")

# ── Model Providers ────────────────────────────────────────────

# ── Provider Registry (built-ins) ──────────────────────
register_provider("local", display_name="Local (llama.cpp)", api_base="http://127.0.0.1:8080", model="deepseek-v4-flash", description="Local llama.cpp server", cache_support=None)
register_provider("ollama", display_name="Ollama (localhost)", api_base="http://localhost:11434/v1", model="deepseek-v4-flash", description="Local Ollama server", cache_support=None)
register_provider("openai", display_name="OpenAI", api_base="https://api.openai.com/v1", model="gpt-5.5", cheap_model="gpt-5.4-mini", description="OpenAI GPT-5.5 (requires API key; model id may vary — check /model after adding a key)", cache_support="openai_auto")
register_provider("anthropic", display_name="Anthropic", api_base="https://api.anthropic.com/v1", model="claude-sonnet-5-5", cheap_model="claude-haiku-5-5", description="Anthropic Claude Sonnet 5.5 (requires API key; model id may vary — check /model after adding a key)", cache_support="anthropic")
register_provider("groq", display_name="Groq", api_base="https://api.groq.com/openai/v1", model="meta-llama/llama-4-maverick-17b-128e-instruct", cheap_model="meta-llama/llama-4-scout-17b-16e-instruct", description="Groq fast inference, Llama-4 class (requires API key; model id may vary — check /model after adding a key)", cache_support=None)
register_provider("together", display_name="Together AI", api_base="https://api.together.xyz/v1", model="deepseek-ai/DeepSeek-V4", cheap_model="meta-llama/Llama-4-Scout-17B-16E-Instruct", description="Together AI inference (requires API key; model id may vary — check /model after adding a key)", cache_support=None)
register_provider("openrouter", display_name="OpenRouter", api_base="https://openrouter.ai/api/v1", model="deepseek/deepseek-v4-flash", cheap_model="deepseek/deepseek-v4-flash", description="OpenRouter multi-model gateway (set API key via /provider key or --api-key)", cache_support=None)
register_provider("neuralwatt", display_name="Neuralwatt Cloud", api_base="https://api.neuralwatt.com/v1", model="glm-5.3", cheap_model="qwen3.6-35b-fast", description="Neuralwatt Cloud — energy-priced OpenAI-compatible inference (requires API key)", cache_support=None)
register_provider("opencode", display_name="OpenCode Zen", api_base="https://opencode.ai/zen/v1", model="opencode-go/glm-5.3-flash", cheap_model="opencode-go/glm-5.3-flash", description="OpenCode Zen models gateway — Claude/GPT/Gemini/Grok/Qwen/free tiers, OpenAI-compatible (oc_sk_... key from opencode.ai/console). OpenCode Go plans cover the opencode-go/ model namespace; plain ids bill credits", cache_support=None)
register_provider("deepseek", display_name="DeepSeek", api_base="https://api.deepseek.com/v1", model="deepseek-v4.1", cheap_model="deepseek-v4.1-flash", description="DeepSeek V4.1 (requires API key; model id may vary — check /model after adding a key)", cache_support="deepseek_auto")
register_provider("xai", display_name="xAI (Grok)", api_base="https://api.x.ai/v1", model="grok-4.7", description="xAI Grok-4.7 (requires API key; model id may vary — check /model after adding a key)", cache_support=None)
register_provider("mistral", display_name="Mistral", api_base="https://api.mistral.ai/v1", model="mistral-large-4", description="Mistral Large 4 (requires API key; model id may vary — check /model after adding a key)", cache_support=None)
register_provider("cohere", display_name="Cohere", api_base="https://api.cohere.ai/compatibility/v1", model="command-a-03-2025", description="Cohere Command A — command-r+ successor (requires API key; model id may vary — check /model after adding a key)", cache_support=None)
register_provider("perplexity", display_name="Perplexity", api_base="https://api.perplexity.ai", model="sonar-pro", description="Perplexity Sonar online-search models (requires API key; model id may vary — check /model after adding a key)", cache_support=None)
register_provider("moonshot", display_name="Moonshot (Kimi)", api_base="https://api.moonshot.ai/v1", model="kimi-k3", description="Moonshot Kimi K3 (requires API key; model id may vary — check /model after adding a key)", cache_support=None)
register_provider("cerebras", display_name="Cerebras", api_base="https://api.cerebras.ai/v1", model="llama4-maverick-17b-128e", description="Cerebras wafer-scale fast inference (requires API key; model id may vary — check /model after adding a key)", cache_support=None)
register_provider("fireworks", display_name="Fireworks AI", api_base="https://api.fireworks.ai/inference/v1", model="accounts/fireworks/models/llama4-maverick-instruct-basic", description="Fireworks AI fast serving (requires API key; model id may vary — check /model after adding a key)", cache_support=None)
register_provider("deepinfra", display_name="DeepInfra", api_base="https://api.deepinfra.com", model="deepseek-ai/DeepSeek-V4.1-Flash", description="DeepInfra cheap open-model hosting (requires API key; model id may vary — check /model after adding a key)", cache_support=None)
register_provider("gemini", display_name="Google Gemini", api_base="https://generativelanguage.googleapis.com/v1beta/openai", model="gemini-4-argon", cheap_model="gemini-3.8-flash", description="Google Gemini via its OpenAI-compatible surface (requires API key from aistudio.google.com; model id may vary — check /model after adding a key)", cache_support=None)
register_provider("llamacpp-remote", display_name="llama.cpp (remote server)", api_base="", model="", description="Remote llama.cpp server (OpenAI-compatible). Set its address first: /provider api llamacpp-remote http://<host>:8080/v1", cache_support=None)
register_provider("custom", display_name="Custom", api_base="http://localhost:8080", model="model-name", description="Custom provider (configure below)", cache_support=None)

# Factory defaults for every built-in provider, snapshotted AFTER registrations
# above. /provider uses this to (a) render the "built-in" badge and (b) make
# "remove" on a built-in mean "reset my edits back to factory" instead of
# deleting it from the picker.
_BUILTIN_PROVIDER_DEFAULTS = {
    _pid: dict(_cfg) for _pid, _cfg in PROVIDER_REGISTRY.items()
}

# Local OpenAI-compatible servers auto-detected by /provider. Short TCP
# timeouts keep a dead port at ~0.3s per probe, so opening the picker with
# nothing running stays instant.
LOCAL_SERVER_PROBES = [
    ("llamacpp", "llama.cpp server", "http://127.0.0.1:8080/v1"),
    ("ollama", "Ollama", "http://127.0.0.1:11434/v1"),
    ("lmstudio", "LM Studio", "http://127.0.0.1:1234/v1"),
    ("vllm", "vLLM", "http://127.0.0.1:8000/v1"),
    ("jan", "Jan", "http://127.0.0.1:1337/v1"),
]

def detect_local_servers(timeout=0.35, probes=None):
    """Quickly TCP-probe common local OpenAI-compatible servers.

    Returns a list of {"suggest", "label", "api_base"} dicts for every port
    that accepts a connection. Pure socket check — no HTTP, no keys — so it
    works against any server type and costs nothing when nothing listens.
    """
    out = []
    for suggest, label, base in (probes if probes is not None else LOCAL_SERVER_PROBES):
        ok, _why = check_endpoint_reachable(base, timeout=timeout)
        if ok:
            out.append({"suggest": suggest, "label": label, "api_base": base})
    return out


# LAN discovery: one machine serves one model (MTP), so real setups have
# SEVERAL llama.cpp/ollama boxes on the network — each becomes its own
# provider. Ports → (kind, label) mapping matches LOCAL_SERVER_PROBES kinds.
LAN_SERVER_PORTS = [
    (8080, "llamacpp", "llama.cpp server"),
    (11434, "ollama", "Ollama"),
    (1234, "lmstudio", "LM Studio"),
    (8000, "vllm", "vLLM"),
    (1337, "jan", "Jan"),
    (8087, "llamacpp8087", "llama.cpp/compat (:8087)"),
    (8090, "koboldcpp", "KoboldCpp/compat (:8090)"),
    (8091, "llamacpp8091", "llama.cpp/compat (:8091)"),
    (8082, "llamacpp8082", "llama.cpp/compat (:8082)"),
    (8001, "llamacpp8001", "llama.cpp/compat (:8001)"),
    (5000, "localai", "LocalAI/compat (:5000)"),
    (3000, "llamacpp3000", "llama.cpp/compat (:3000)"),
]

def _local_ip():
    """This machine's primary LAN IP (routing-table trick via UDP connect —
    no packets leave the machine). None when offline."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except Exception:
        return None

def _local_subnet_prefix():
    ip = _local_ip()
    if not ip:
        return None
    parts = ip.rsplit(".", 1)
    if len(parts) == 2 and parts[0] and parts[1] != "0":
        return parts[0]
    return None

def detect_lan_servers(subnet_prefix=None, ports=None, timeout=0.35, workers=128):
    """Scan a /24 subnet for OpenAI-compatible servers (llama.cpp, Ollama,
    LM Studio, vLLM, Jan) on their standard ports. Threaded so a full scan
    of 254 hosts x N ports completes in a few seconds; silent hosts cost
    one short TCP timeout each. Returns {"suggest", "label", "api_base"}
    rows like detect_local_servers, with host-derived suggest names
    (llamacpp-244) so several servers can coexist as distinct providers."""
    prefix = subnet_prefix if subnet_prefix is not None else _local_subnet_prefix()
    if not prefix:
        return []
    port_kinds = ports if ports is not None else LAN_SERVER_PORTS
    own_ip = _local_ip()
    found = []

    def _probe(host):
        if host == own_ip:
            return []   # this machine — local probes already cover it
        hits = []
        for port, kind, label in port_kinds:
            # Retry once on failure — busy inference boxes (llama.cpp under
            # load) can miss the first TCP accept (~50% hit rate at 0.35s).
            ok, _why = check_endpoint_reachable(f"http://{host}:{port}", timeout=timeout)
            if not ok:
                ok, _why = check_endpoint_reachable(f"http://{host}:{port}", timeout=max(timeout * 2, 1.0))
            if ok:
                hits.append({"suggest": f"{kind}-{host.rsplit('.', 1)[-1]}",
                             "label": f"{label} @ {host}:{port} (LAN)",
                             "api_base": f"http://{host}:{port}/v1"})
        return hits

    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for hits in ex.map(_probe, [f"{prefix}.{i}" for i in range(1, 255)]):
                found.extend(hits)
    except Exception:
        # No ThreadPoolExecutor (ancient interpreter): serial fallback
        for i in range(1, 255):
            found.extend(_probe(f"{prefix}.{i}"))
    # Dedupe by ip:port — the same listener must never be listed twice
    # (overlapping scans/probe sets previously double-listed providers).
    _seen_ep = set()
    _unique = []
    for d in found:
        try:
            _u = urllib.parse.urlparse(d.get("api_base") or "")
            _ep = ((_u.hostname or "").lower(), _u.port or 80)
        except Exception:
            _ep = (d.get("api_base") or "", 0)
        if _ep in _seen_ep:
            continue
        _seen_ep.add(_ep)
        _unique.append(d)
    return sorted(_unique, key=lambda d: d["api_base"])


# /provider autoscan (or /lan scan): the ports OpenAI-compatible servers
# commonly listen on — llama.cpp, vLLM, LocalAI, Ollama, KoboldCpp, ...
AUTOSCAN_PORTS = [
    (8080, "llamacpp", "llama.cpp server"),
    (8000, "vllm", "vLLM"),
    (8081, "llamacpp8081", "llama.cpp server (:8081)"),
    (5000, "localai", "LocalAI/compat (:5000)"),
    (11434, "ollama", "Ollama"),
    (8087, "llamacpp8087", "llama.cpp/compat (:8087)"),
    (8090, "koboldcpp", "KoboldCpp/compat (:8090)"),
    (8091, "llamacpp8091", "llama.cpp/compat (:8091)"),
    (8082, "llamacpp8082", "llama.cpp/compat (:8082)"),
    (8001, "llamacpp8001", "llama.cpp/compat (:8001)"),
    (3000, "llamacpp3000", "llama.cpp/compat (:3000)"),
    (1234, "lmstudio", "LM Studio"),
    (1337, "jan", "Jan"),
]


def cmd_provider_autoscan(input_fn=input, scan_fn=None, models_fn=None):
    """Scan the local subnet for OpenAI-compatible servers (llama.cpp,
    ollama, vLLM, LocalAI, KoboldCpp, ...) on their usual ports, list the
    models each one serves, and add any found server as a provider.

    /provider autoscan   |   /lan scan"""
    t = T()

    def _api_base_short(url):
        """Short display form: host:port (strip scheme and /v1)."""
        u = (url or "").strip()
        for p in ("http://", "https://"):
            if u.startswith(p):
                u = u[len(p):]
                break
        u = u.rstrip('/')
        if u.endswith('/v1'):
            u = u[:-3]
        return u

    def _default_scan():
        probes = [(sug, label, f"http://127.0.0.1:{port}/v1")
                  for port, sug, label in AUTOSCAN_PORTS]
        out = detect_local_servers(timeout=0.35, probes=probes)
        try:
            out += detect_lan_servers(ports=AUTOSCAN_PORTS) or []
        except Exception:
            pass
        return out

    def _default_models(api_base):
        try:
            # "" (not None): never send the session key to an unknown LAN host
            return [m["id"] for m in fetch_models_from(api_base, "", timeout=6)]
        except Exception:
            return []

    scan = scan_fn or _default_scan
    models_of = models_fn or _default_models
    print(f"\n  {t['bright']}Autoscan{RST} {t['dim']}— probing local + LAN for OpenAI-compatible "
          f"servers on ports {', '.join(str(p) for p, _s, _l in AUTOSCAN_PORTS)}...{RST}")
    try:
        found = scan() or []
    except Exception as e:
        print(f"  {t['err']}Scan failed: {e}{RST}")
        return []
    if not found:
        print(f"  {t['dim']}No OpenAI-compatible servers found on the local subnet.{RST}")
        return []

    rows = []
    for d in found:
        if not d.get("api_base"):
            continue
        _scan_model = (d.get("model") or "").strip() if isinstance(d, dict) else ""
        _api_key = ""
        ms = []
        if _scan_model:
            ms = [_scan_model]     # pre-validated by the default scan
        else:
            try:
                ms = list(models_of(d["api_base"]) or [])
            except Exception:
                ms = []
        if not ms:
            # Strata-class keyed server (Bug 5): /health identifies the AI
            # service even while keyless /v1/models 401s — prompt for the
            # key so the server becomes an addable provider.
            health = _endpoint_health(d["api_base"])
            if _health_looks_ai(health):
                _suggest = d.get("suggest") or "server"
                try:
                    _api_key = input_fn(rl_prompt(
                        f"  Provider {t['bright']}{_suggest}{RST} needs an API key — "
                        f"paste it {t['dim']}(Enter=skip){RST}: ")).strip()
                except (EOFError, KeyboardInterrupt):
                    _api_key = ""
                if _api_key:
                    try:
                        ms = [m["id"] for m in
                              fetch_models_from(d["api_base"], _api_key, timeout=6)]
                    except Exception:
                        ms = []
                    if not ms:
                        print(f"  {t['dim']}key did not unlock {_api_base_short(d['api_base'])} — skipped{RST}")
                        continue
                else:
                    print(f"  {t['dim']}skipped {_api_base_short(d['api_base'])} — no API key"
                          f" (add later: /provider key <name> <key>){RST}")
                    continue
            else:
                _stored = _endpoint_stored_keys(d["api_base"])
                _unlocked = False
                for _k in _stored:
                    try:
                        ms = [m["id"] for m in
                              fetch_models_from(d["api_base"], _k, timeout=6)]
                        if ms:
                            _api_key = _k
                            _unlocked = True
                            break
                    except Exception:
                        continue
                if not _unlocked:
                    # Proof of AI-ness (remote incident 2026-12-18): an open port
                    # serving HTML (web apps, tunnels, admin UIs) is NOT an AI
                    # server — never list it as an addable provider.
                    print(f"  {t['dim']}skipped {_api_base_short(d['api_base'])} — not an AI server "
                          f"(no /v1/models){RST}")
                    continue
        row = {"suggest": d.get("suggest") or "server",
               "label": d.get("label") or d["api_base"],
               "api_base": d["api_base"], "models": ms}
        if _api_key:
            row["api_key"] = _api_key
        rows.append(row)
    if not rows:
        print(f"  {t['dim']}No usable servers found.{RST}")
        return []

    print(f"\n  {t['bright']}Found {len(rows)} server(s):{RST}")
    for i, r in enumerate(rows, 1):
        print(f"   {t['primary']}{i}.{RST} {t['bright']}{r['label']}{RST}")
        print(f"      {t['dim']}{r['api_base']}{RST}")
        shown = r["models"][:6]
        more = len(r["models"]) - len(shown)
        mtxt = ", ".join(shown) + (f"  … +{more} more" if more > 0 else "")
        print(f"      {t['dim']}models: {mtxt or '(none listed)'}{RST}")

    # ── Multi-endpoint setup: ask what to do when 2+ servers found ──
    if len(rows) >= 2:
        print(f"\n  {t['bright']}Multiple endpoints found — how do you want to use them?{RST}")
        print(f"   {t['primary']}1.{RST} Main agent + subagents (first = main, rest = subagent pool)")
        print(f"   {t['primary']}2.{RST} Fallback chain (try in order on rate-limit/failure)")
        print(f"   {t['primary']}3.{RST} Swarm (all as equal workers)")
        print(f"   {t['primary']}4.{RST} Pick individually")
        try:
            _mode = input_fn(rl_prompt("  Mode (1-4, Enter=pick individually): ")).strip()
        except (EOFError, KeyboardInterrupt):
            _mode = ""
        if _mode == "1":
            # First = main, rest = subagent pool
            _main = rows[0]
            _main_name = _dedupe_provider_name(_main["suggest"])
            _main_model = _main["models"][0] if _main["models"] else ""
            Config.set_provider_entry(_main_name, api_base=_main["api_base"], model=_main_model or None,
                                       api_key=_main.get("api_key"))
            _switch_main_provider(_main_name)
            print(f"  {t['bright']}+ Main agent: {_main_name} → {_main['api_base']}{RST}")
            # Rest as subagent fallback pool
            _pool = []
            for r in rows[1:]:
                _sn = _dedupe_provider_name(r["suggest"])
                _sm = r["models"][0] if r["models"] else ""
                Config.set_provider_entry(_sn, api_base=r["api_base"], model=_sm or None,
                                         api_key=r.get("api_key"))
                _pool.append(_sn)
                print(f"  {t['bright']}+ Subagent pool: {_sn} → {_api_base_short(r['api_base'])}{RST}")
            try:
                Config.SUBAGENT_FALLBACKS = _pool
                _clear_subagent_slot_for_pool()
                Config.save_config()
            except Exception:
                pass
            print(f"  {t['dim']}Subagents auto-route across: {', '.join(_pool)}{RST}")
            return [_main_name] + _pool
        elif _mode == "2":
            # Fallback chain: first = primary, rest = fallbacks
            _names = []
            for r in rows:
                _n = _dedupe_provider_name(r["suggest"])
                _m = r["models"][0] if r["models"] else ""
                Config.set_provider_entry(_n, api_base=r["api_base"], model=_m or None,
                                         api_key=r.get("api_key"))
                _names.append(_n)
            _switch_main_provider(_names[0])
            try:
                Config.SUBAGENT_FALLBACKS = _names[1:]
                _clear_subagent_slot_for_pool()
                Config.save_config()
            except Exception:
                pass
            print(f"  {t['bright']}+ Fallback chain: {' → '.join(_names)}{RST}")
            print(f"  {t['dim']}On rate-limit/failure, auto-rotates to next in chain{RST}")
            return _names
        elif _mode == "3":
            # Swarm: all as equal workers
            _names = []
            for r in rows:
                _n = _dedupe_provider_name(r["suggest"])
                _m = r["models"][0] if r["models"] else ""
                Config.set_provider_entry(_n, api_base=r["api_base"], model=_m or None,
                                         api_key=r.get("api_key"))
                _names.append(_n)
                print(f"  {t['bright']}+ Swarm worker: {_n} → {_api_base_short(r['api_base'])}{RST}")
            _switch_main_provider(_names[0])
            try:
                Config.SUBAGENT_FALLBACKS = _names[1:]
                _clear_subagent_slot_for_pool()
                Config.save_config()
            except Exception:
                pass
            print(f"  {t['dim']}Swarm active: {len(_names)} workers, subagents auto-route{RST}")
            return _names
        # Mode 4 or Enter: fall through to individual pick below

    added = []
    while True:
        try:
            sel = input_fn(rl_prompt(
                f"  Add which server as a provider? (1-{len(rows)}, a=all, q=quit): ")).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return added
        if sel in ("q", "quit", ""):
            return added
        if sel in ("a", "all"):
            picks = list(range(len(rows)))
        elif sel.isdigit() and 1 <= int(sel) <= len(rows):
            picks = [int(sel) - 1]
        else:
            print(f"  {t['dim']}Choose 1-{len(rows)}, a, or q.{RST}")
            continue
        for pi in picks:
            r = rows[pi]
            name = _dedupe_provider_name(r["suggest"])
            model = r["models"][0] if r["models"] else ""
            Config.set_provider_entry(name, api_base=r["api_base"], model=model or None,
                                   api_key=r.get("api_key"))
            added.append(name)
            print(f"  {t['bright']}+ Provider added: {name} → {r['api_base']}"
                  f"{('  (model: ' + model + ')') if model else ''}{RST}")
        # UX fix: with several endpoints found, configuring ONE wires the
        # REST as the subagent swarm + fallback chain automatically (the old
        # flow asked "add other found endpoints as subagent providers?" — the
        # answer is always yes, so don't ask).
        _rest = [rows[i] for i in range(len(rows)) if i not in picks]
        if _rest:
            _fb = []
            for r in _rest:
                name = _dedupe_provider_name(r["suggest"])
                if name in added:
                    continue
                model = r["models"][0] if r["models"] else ""
                Config.set_provider_entry(name, api_base=r["api_base"], model=model or None,
                                   api_key=r.get("api_key"))
                added.append(name)
                _fb.append(name)
                print(f"  {t['bright']}+ Subagent swarm: {name} → {_api_base_short(r['api_base'])}"
                      f"{('  (model: ' + model + ')') if model else ''}{RST}")
            if _fb:
                try:
                    Config.SUBAGENT_FALLBACKS = list(dict.fromkeys(
                        list(Config.SUBAGENT_FALLBACKS or []) + _fb))
                    _clear_subagent_slot_for_pool()
                    Config.save_config()
                except Exception:
                    pass
                print(f"  {t['dim']}Fallbacks: subagents auto-route to {', '.join(_fb)} on failure{RST}")
        print(f"  {t['dim']}Make one active: {t['bright']}/provider use <name>{RST}"
              f"{t['dim']}   Keys: /provider key <name> <key>{RST}")
        if len(added) >= len(rows):
            return added


# ──────────────────────────────────────────────────────────────────
# /swarm — ONE command that sets up the entire provider swarm.
# Auto-scans local + LAN endpoints, merges every already-configured
# (or keyed) provider, asks at most ONE question (which endpoint is
# the main agent), then wires the rest as the subagent pool +
# fallback chain and prints the resulting lineup.
# ──────────────────────────────────────────────────────────────────

def _short_base(url):
    """Short display form of an API base: host:port (scheme and /v1 stripped)."""
    u = (url or "").strip()
    for p in ("http://", "https://"):
        if u.startswith(p):
            u = u[len(p):]
            break
    u = u.rstrip('/')
    if u.endswith('/v1'):
        u = u[:-3]
    return u


_ENDPOINT_HEALTH_CACHE = {}


def _endpoint_health(api_base, timeout=2.5):
    """GET {base}/health, parsed as JSON when possible (cached per
    endpoint). Strata-style AI servers self-identify here: {"status":"ok",
    "service":"strata", "model": ..., "max_context": ...} — WITHOUT
    requiring the API key, so a keyed local server stays recognizable
    even while /v1/models 401s. Returns dict or None."""
    try:
        ck = _base_endpoint(api_base)
    except Exception:
        ck = api_base
    if ck in _ENDPOINT_HEALTH_CACHE:
        return _ENDPOINT_HEALTH_CACHE[ck]
    health = None
    try:
        _base = normalize_api_base(api_base)
        req = urllib.request.Request(f"{_base}/health",
                                     headers={"User-Agent": "Prism32/7.9"})
        with urlopen_with_ssl(req, timeout=timeout) as resp:
            health = json.loads(resp.read().decode())
        if not isinstance(health, dict):
            health = None
    except Exception:
        health = None
    _ENDPOINT_HEALTH_CACHE[ck] = health
    return health


def _health_looks_ai(health):
    """True when a /health payload proves an AI inference service:
    Strata-style ({"service": "strata", "model": ..., "loaded": true}) or
    any health JSON naming both a model and a loaded/ok state."""
    if not isinstance(health, dict):
        return False
    if health.get("service"):
        return True
    return bool(health.get("model")) and health.get("loaded") is True


def _endpoint_stored_keys(api_base):
    """Every API key configured for this exact endpoint (host:port):
    PROVIDER_REGISTRY rows plus a fresh config.json providers read. A
    keyed local server (Strata on :8080) validates only with its key —
    the scanners used to probe keyless, eat the 401 and drop the box."""
    try:
        ep = _base_endpoint(api_base)
    except Exception:
        return []
    keys = []

    def _add(k):
        if isinstance(k, str) and k.strip() and k.strip() not in keys:
            keys.append(k.strip())

    for row in PROVIDER_REGISTRY.values():
        try:
            if _base_endpoint(row.get("api_base") or "") == ep:
                for k in _row_key_list(row):
                    _add(k)
        except Exception:
            continue
    try:
        with open(Config.CONFIG_FILE, 'r', encoding='utf-8') as f:
            _cfg_provs = (json.load(f) or {}).get("providers") or {}
        for prow in _cfg_provs.values():
            try:
                if _base_endpoint((prow or {}).get("api_base") or "") == ep:
                    for k in _as_key_list((prow or {}).get("api_key")):
                        _add(k)
            except Exception:
                continue
    except Exception:
        pass
    return keys


def _http_err_code(e):
    """HTTP status code from a urllib exception (None when not HTTP)."""
    code = getattr(e, "code", None)
    if isinstance(code, int):
        return code
    m = re.match(r"HTTP Error (\d+)", str(e) or "")
    return int(m.group(1)) if m else None


# ── Context-size discovery (token-speed / metrics line support) ────
# llama.cpp: GET /props → default_generation_settings.n_ctx (verified live
#   192.168.0.167:8082 → 200192, 192.168.0.95:8090 → same shape).
# Ollama: GET /api/tags → models[].details.context_length (verified live
#   127.0.0.1:11434 → 128000 for qwen2.5vl:3b).
# Strata: /v1/models entries carry context_length / meta.n_ctx (verified
#   live 127.0.0.1:8080 → 262144) — parsed by _ctx_from_model_entry.
# Plain OpenAI-compatible /v1/models carries nothing → omit gracefully.
_PROVIDER_CTX_CACHE = {}


def _provider_ctx_probe(api_base, api_key=None, timeout=4):
    """Provider-wide context intel, cached per endpoint after the first
    probe (menu re-opens never refetch). Returns
    {"server": n_or_None, "models": {model_id: n}} — best-effort, all
    empty on any failure. Fast TCP pre-flight first: dead/unroutable
    endpoints skip the HTTP round-trips entirely."""
    try:
        ck = _base_endpoint(api_base)
    except Exception:
        ck = api_base
    if ck in _PROVIDER_CTX_CACHE:
        return _PROVIDER_CTX_CACHE[ck]
    out = {"server": None, "models": {}}
    try:
        _reach, _ = check_endpoint_reachable(api_base, timeout=0.5)
        if not _reach:
            _PROVIDER_CTX_CACHE[ck] = out
            return out
    except Exception:
        _PROVIDER_CTX_CACHE[ck] = out
        return out
    _base = normalize_api_base(api_base)
    h = {"User-Agent": "Prism32/7.9"}
    _key = api_key if api_key is not None else Config.API_KEY
    if isinstance(_key, str) and _key.strip():
        h["Authorization"] = f"Bearer {_key.strip()}"
    # llama.cpp /props (server-wide n_ctx; strata answers this too with a key)
    try:
        req = urllib.request.Request(f"{_base}/props", headers=h)
        with urlopen_with_ssl(req, timeout=timeout) as resp:
            props = json.loads(resp.read().decode())
        if isinstance(props, dict):
            dgs = props.get("default_generation_settings") or {}
            n = dgs.get("n_ctx") if isinstance(dgs, dict) else None
            if not (isinstance(n, int) and n > 0):
                mm = props.get("model_metadata") or {}
                n = mm.get("n_ctx") if isinstance(mm, dict) else None
                if not isinstance(n, list):
                    n = n if isinstance(n, int) and n > 0 else None
                else:
                    n = n[0] if n and isinstance(n[0], int) else None
            if isinstance(n, int) and n > 0:
                out["server"] = n
    except Exception:
        pass
    # Ollama /api/tags (per-model context_length)
    try:
        req = urllib.request.Request(f"{_base}/api/tags", headers=h)
        with urlopen_with_ssl(req, timeout=timeout) as resp:
            tags = json.loads(resp.read().decode())
        if isinstance(tags, dict) and isinstance(tags.get("models"), list):
            for m in tags["models"]:
                mid = (m.get("model") or m.get("name") or "").strip()
                if not mid:
                    continue
                d = m.get("details") or {}
                n = d.get("context_length")
                if not (isinstance(n, int) and n > 0):
                    n = (m.get("context_info") or {}).get("context_length") \
                        if isinstance(m.get("context_info"), dict) else None
                if isinstance(n, int) and n > 0:
                    out["models"][mid] = n
    except Exception:
        pass
    _PROVIDER_CTX_CACHE[ck] = out
    return out


def _fmt_ctx(n):
    """128000 → '128K' (compact ctx tag for model lists).'' when unknown."""
    if not (isinstance(n, int) and n > 0):
        return ""
    if n % 1024 == 0:
        v = n // 1024
        return f"{v}K" if v < 1024 else f"{v / 1024:.1f}M"
    return str(n)


def _validate_ai_endpoint(api_base, api_key="", timeout=4):
    """Proof-of-AI-ness for an endpoint (remote incident 2026-12-18: a
    netshare web app, a Next.js frontend, a Nextcloud box and an "AI
    Application Builder API" all joined a swarm as dead workers because
    the scanners only proved a port was OPEN).

    Cheap TCP pre-flight, then GET {base}/v1/models requiring ≥1 model
    entry in any of the shapes fetch_models_from accepts (OpenAI
    data[].id, llama.cpp / koboldcpp models[].name, ...). HTML pages,
    404s, connection errors and empty catalogs all fail.

    Keyed endpoints (Strata class, live 2026-12-21): a 401 first retries
    every key stored for this endpoint (config.json providers /
    registry), and a still-401 endpoint whose /health self-identifies as
    an AI service fails with reason "needs API key" instead of "not an
    AI server" — callers can then prompt for the key. Returns
    (ok, reason): reason is the first model id when ok, else a short
    human note.
    """
    _ok_tcp, _tcp_why = check_endpoint_reachable(api_base, timeout=min(timeout, 1.0))
    if not _ok_tcp:
        return False, f"no /v1/models (endpoint unreachable: {_tcp_why[:60]})"
    err = None
    try:
        models = fetch_models_from(api_base, api_key or "", timeout=timeout) or []
    except Exception as e:
        err = e
        models = []
    if not models and err is not None:
        _code = _http_err_code(err)
        _authish = _code == 401 or _code == 403 or "unauthorized" in str(err).lower() \
            or "authentication" in str(err).lower()
        if _authish:
            # Stored keys first: the endpoint may already carry a key in
            # config.json (e.g. strata-local) that this keyless probe
            # didn't get. One of them proving /v1/models = AI server.
            for k in _endpoint_stored_keys(api_base):
                if k == (api_key or "").strip():
                    continue
                try:
                    models = fetch_models_from(api_base, k, timeout=timeout) or []
                    if models:
                        break
                except Exception:
                    continue
            if not models:
                health = _endpoint_health(api_base)
                if _health_looks_ai(health):
                    return False, "needs API key"
    if not models:
        if err is not None:
            _why = str(err).split("\n")[0][:80]
            return False, f"no /v1/models ({_why})"
        return False, "no /v1/models (empty model list)"
    return True, (models[0].get("id") or "")


def _filter_ai_endpoints(detected, quiet=False):
    """Keep only scanned endpoints that prove they are AI servers
    (_validate_ai_endpoint). Every dropped endpoint gets an honest skip
    note printed: `skipped 192.168.0.X:8080 — not an AI server (...)`.
    Surviving rows get the fetched first model id attached as "model" so
    callers never need a second fetch.

    Keyed AI servers (Strata class: /v1/models 401s, /health identifies
    the service) survive with row["needs_key"]=True — the caller prompts
    for the key, they never silently vanish from the swarm."""
    t = T()
    out = []
    for d in (detected or []):
        base = (d.get("api_base") or "").strip()
        if not base:
            continue
        ok, info = _validate_ai_endpoint(base, timeout=4)
        if not ok:
            if info == "needs API key":
                row = dict(d)
                row["needs_key"] = True
                health = _endpoint_health(base) or {}
                _m = (health.get("model") or "").strip()
                if _m:
                    row["model"] = _m
                row["label"] = d.get("label") or base
                out.append(row)
                continue
            if not quiet:
                print(f"  {t['dim']}skipped {_short_base(base)} — "
                      f"not an AI server ({info}){RST}")
            continue
        row = dict(d)
        row["model"] = info or (d.get("model") or "")
        out.append(row)
    return out


def _swarm_scan_default():
    """Local + LAN sweep across every known OpenAI-compatible port (the
    /provider autoscan probe set; the LAN prober retries busy boxes).
    Every hit must prove AI-ness (/v1/models with ≥1 model) — an open
    port alone used to enroll web apps and tunnels as swarm workers."""
    probes = [(sug, label, f"http://127.0.0.1:{port}/v1")
              for port, sug, label in AUTOSCAN_PORTS]
    try:
        out = detect_local_servers(timeout=0.35, probes=probes) or []
    except Exception:
        out = []
    try:
        out += detect_lan_servers(ports=AUTOSCAN_PORTS) or []
    except Exception:
        pass
    return _filter_ai_endpoints(out)


def _swarm_models_default(api_base):
    try:
        # "" (not None): never send the session key to an unknown LAN host
        return [m["id"] for m in fetch_models_from(api_base, "", timeout=6)]
    except Exception:
        return []


def _swarm_usable_providers(verify=True, skip_endpoints=None, key_prompt_fn=None):
    """Providers that can actually serve a swarm right now: the active
    provider, every user-configured entry (config.json providers section
    with a base plus a model or a key), and keyed registry rows (cloud
    providers the user gave a key via /provider key). Factory built-ins
    with no key and no config entry never auto-join — polling them would
    only burn timeouts. Order: active first, then the rest sorted.

    verify=True (default) proves each merged provider is a live AI
    server (/v1/models with ≥1 model — provider's own key when it has
    one): a stale config.json entry whose endpoint died or never was an
    AI server (web app on a scanned port) is skipped with a printed
    note. The ACTIVE provider is never dropped — the operator picked it
    explicitly — but a failed check still prints a warning. Pass
    verify=False for the fast no-HTTP path (/sam pool). skip_endpoints
    (host, port) tuples spare providers the scan already proved — their
    endpoints were validated by the scan itself.

    key_prompt_fn(name, base) — optional; when a configured provider
    answers "needs API key" (Strata-class keyed server), it is asked for
    the key. Returning a non-empty key stores it
    (Config.set_provider_entry) and re-validates, so the provider joins
    the swarm instead of being dropped. None keeps the old drop-with-
    note behavior."""
    t = T()
    _skip = set(skip_endpoints or [])
    out = []

    def _check(name, base):
        """(ok, reason) for one provider endpoint, using its own key.
        Endpoints the scan already proved are accepted as-is."""
        if _base_endpoint(base) in _skip:
            return True, "scan-validated"
        _reg_row = PROVIDER_REGISTRY.get(name) or {}
        _keys = _row_key_list(_reg_row)
        if not _keys:
            _keys = [(_reg_row.get("api_key") or "").strip()]
        _ok, _why = _validate_ai_endpoint(base, _keys[0] if _keys and _keys[0] else "",
                                          timeout=4)
        if not _ok and _why == "needs API key" and key_prompt_fn is not None:
            _k = key_prompt_fn(name, base)
            if _k:
                Config.set_provider_entry(name, api_key=_k)
                _ok, _why = _validate_ai_endpoint(base, _k, timeout=4)
        return _ok, _why

    _active = (Config.PROVIDER or "").strip()
    if _active and _active in PROVIDER_REGISTRY \
            and (PROVIDER_REGISTRY.get(_active) or {}).get("api_base"):
        if verify:
            _ok, _why = _check(_active, PROVIDER_REGISTRY[_active].get("api_base") or "")
            if not _ok:
                print(f"  {t['warn']}⚠ main provider {_active} failed its AI check "
                      f"({_why}) — kept, but it will not answer{RST}")
        out.append(_active)
    try:
        with open(Config.CONFIG_FILE, 'r', encoding='utf-8') as f:
            _cfg_provs = (json.load(f) or {}).get("providers") or {}
    except Exception:
        _cfg_provs = {}
    for pname in sorted(_cfg_provs):
        if pname in out or pname == _active:
            continue
        prow = _cfg_provs[pname] or {}
        if not (prow.get("api_base") or "").strip():
            continue
        _mreg = PROVIDER_REGISTRY.get(pname) or {}
        if (prow.get("model") or _mreg.get("model")
                or prow.get("api_key") or _row_key_list(_mreg)):
            if verify:
                _ok, _why = _check(pname, prow["api_base"])
                if not _ok:
                    if _why == "needs API key":
                        print(f"  {t['dim']}skipped {pname} — needs an API key "
                              f"(add one: /provider key {pname} <key>){RST}")
                    else:
                        print(f"  {t['dim']}skipped {pname} — not an AI server "
                              f"({_why}){RST}")
                    continue
            out.append(pname)
    for pname in sorted(PROVIDER_REGISTRY):
        if pname in out or pname == _active:
            continue
        row = PROVIDER_REGISTRY.get(pname) or {}
        if (row.get("api_base") or "").strip() and _row_key_list(row):
            if verify:
                _ok, _why = _check(pname, row["api_base"])
                if not _ok:
                    if _why == "needs API key":
                        print(f"  {t['dim']}skipped {pname} — needs an API key "
                              f"(add one: /provider key {pname} <key>){RST}")
                    else:
                        print(f"  {t['dim']}skipped {pname} — not an AI server "
                              f"({_why}){RST}")
                    continue
            out.append(pname)
    return out


def _swarm_print_summary(members):
    """One-glance swarm lineup (main + workers with their colors +
    failover order), drawn in the standard result box."""
    t = T()
    _ansi = ansi_enabled()
    main = members[0]
    workers = members[1:]
    reg = PROVIDER_REGISTRY.get(main) or {}
    lines = [f"{t['accent']}● main{RST}      {t['bright']}{main}{RST}"
             f" — {reg.get('model') or Config.MODEL or '(no model)'}"
             f" @ {_short_base(reg.get('api_base') or '')}"]
    if not workers:
        lines.append(f"{t['dim']}● workers   none — single provider"
                     f" (add more: /swarm add <name>){RST}")
    for i, w in enumerate(workers):
        c = _SUBAGENT_COLOR_PALETTE[i % len(_SUBAGENT_COLOR_PALETTE)] if _ansi else ""
        cn = _SUBAGENT_COLOR_NAMES[i % len(_SUBAGENT_COLOR_NAMES)]
        wreg = PROVIDER_REGISTRY.get(w) or {}
        lines.append(f"{c}● worker {i + 1}{RST} {c}{w}{RST}"
                     f" — {wreg.get('model') or '(no model)'}"
                     f" @ {_short_base(wreg.get('api_base') or '')}"
                     f" {t['dim']}({cn}){RST}")
    if workers:
        lines.append(f"{t['dim']}failover:  {' → '.join(members)}{RST}")
        lines.append(f"{t['dim']}subagents + main auto-route to the next worker on failure{RST}")
    box("SWARM", "\n".join(lines), "primary")


def _swarm_usage():
    t = T()
    print(f"  {t['dim']}Usage:{RST}")
    print(f"    {t['bright']}/swarm{RST}               scan + add everything; one main, rest = workers")
    print(f"    {t['bright']}/swarm status{RST}        show the current lineup")
    print(f"    {t['bright']}/swarm main <name>{RST}    make <name> the main agent")
    print(f"    {t['bright']}/swarm add <name>{RST}     add a provider to the swarm")
    print(f"    {t['bright']}/swarm remove <name>{RST}  drop a provider from the swarm")
    print(f"    {t['bright']}/swarm reset{RST}         back to a single provider")


def _swarm_status():
    """/swarm status — current lineup: main provider+model, each worker
    with its color, fallback order."""
    t = T()
    main = (Config.PROVIDER or "").strip()
    if not main:
        print(f"  {t['warn']}No provider active — run /setup or /swarm first.{RST}")
        return []
    workers = _fallback_chain(main)
    _swarm_print_summary([main] + workers)
    if not workers:
        print(f"  {t['dim']}Single-provider mode. Run {t['bright']}/swarm{RST}"
              f"{t['dim']} to build a swarm from every endpoint/provider you have.{RST}")
    return [main] + workers


def _swarm_set_main(name):
    """Swap roles: `name` becomes the main agent, the old main joins the
    worker pool."""
    t = T()
    if name not in PROVIDER_REGISTRY:
        print(f"  {t['dim']}No provider f'{name}'. Existing: /provider list{RST}")
        return []
    _old = (Config.PROVIDER or "").strip()
    if name == _old:
        print(f"  {t['dim']}{name} is already the main agent.{RST}")
        return [name] + _fallback_chain(name)
    # Role swap: the new main leaves the pool, the old main joins it.
    _fb = [n for n in (Config.SUBAGENT_FALLBACKS or []) if n != name]
    if _old and _old in PROVIDER_REGISTRY and _old not in _fb:
        _fb.append(_old)
    _switch_main_provider(name)
    try:
        Config.SUBAGENT_FALLBACKS = _fb
        if _clear_subagent_slot_for_pool():
            print(f"  {t['dim']}cleared the single subagent slot — runs route across the pool now{RST}")
        Config.save_config()
    except Exception:
        pass
    _swarm_print_summary([name] + _fb)
    return [name] + _fb


def _clear_subagent_slot_for_pool():
    """Drop the single subagent provider/model slot when a POOL is wired.

    Remote incident 2026-12-18 (labcomputer21): config.json kept
    subagent_provider=koboldcpp-95 + subagent_model=<gguf path> from an
    earlier /sam pick, so a 20-provider swarm looked configured while
    EVERY subagent silently pinned to one box — SubAgent._run_loop reads
    Config.SUBAGENT_PROVIDER before it ever touches the fallback pool.
    Pool routing means: subagents start on the MAIN provider and
    fail over across Config.SUBAGENT_FALLBACKS. Returns True when a
    slot was actually cleared (caller prints the note)."""
    had_provider = bool((Config.SUBAGENT_PROVIDER or "").strip())
    had_model = bool((Config.SUBAGENT_MODEL or "").strip())
    Config.SUBAGENT_PROVIDER = ""
    Config.SUBAGENT_MODEL = ""
    return had_provider or had_model


def _swarm_add(name):
    t = T()
    if name not in PROVIDER_REGISTRY:
        print(f"  {t['dim']}No provider f'{name}'. Add one first: /provider add"
              f" <name> <base>, then /swarm add {name}.{RST}")
        return []
    main = (Config.PROVIDER or "").strip()
    if name == main:
        print(f"  {t['dim']}{name} IS the main agent — swarm workers are the other"
              f" providers. Change roles with /swarm main <name>.{RST}")
        return [main] + _fallback_chain(main)
    if name in (Config.SUBAGENT_FALLBACKS or []):
        print(f"  {t['dim']}{name} is already in the swarm. Lineup: /swarm status{RST}")
        return [main] + _fallback_chain(main)
    try:
        Config.SUBAGENT_FALLBACKS = list(Config.SUBAGENT_FALLBACKS or []) + [name]
        if _clear_subagent_slot_for_pool():
            print(f"  {t['dim']}cleared the single subagent slot — runs route across the pool now{RST}")
        Config.save_config()
    except Exception:
        pass
    print(f"  {t['bright']}+ {name} joined the swarm (subagent pool + fallback chain){RST}")
    members = [main] + _fallback_chain(main)
    _swarm_print_summary(members)
    return members


def _swarm_remove(name):
    t = T()
    if name == (Config.PROVIDER or "").strip():
        print(f"  {t['warn']}f'{name}' is the MAIN agent — pick a new main first:"
              f" {t['bright']}/swarm main <other>{RST}")
        return []
    _fb = [n for n in (Config.SUBAGENT_FALLBACKS or []) if n != name]
    if len(_fb) == len(Config.SUBAGENT_FALLBACKS or []):
        print(f"  {t['dim']}f'{name}' is not in the swarm. Lineup: /swarm status{RST}")
        return []
    Config.SUBAGENT_FALLBACKS = _fb
    Config.save_config()
    print(f"  {t['bright']}- {name} left the swarm (provider config kept){RST}")
    main = (Config.PROVIDER or "").strip()
    _swarm_print_summary([main] + _fb)
    return [main] + _fb


def _swarm_reset():
    t = T()
    main = (Config.PROVIDER or "").strip()
    Config.SUBAGENT_FALLBACKS = []
    Config.save_config()
    print(f"  {t['bright']}* Swarm cleared — single provider: {main or 'none'}{RST}")
    print(f"  {t['dim']}Providers keep their config; rebuild anytime with /swarm{RST}")
    return [main] if main else []


def _factory_provider_needs_key(name):
    """True for factory cloud providers that require an API key we don't
    hold (https base, not a local-server template, no stored key). Used
    for the honest 'stays out of the pool' note in /swarm — these are
    never auto-polled (a keyless cloud endpoint only burns timeouts)."""
    if name not in _BUILTIN_PROVIDER_DEFAULTS:
        return False
    row = PROVIDER_REGISTRY.get(name) or {}
    base = (row.get("api_base") or "").strip()
    if not base.startswith("https://"):
        return False
    if any(k in name for k in ("local", "llamacpp", "ollama", "custom")):
        return False
    return not _row_key_list(row)


# ── Checklist picker ([X] boxes — shared by /swarm and /sam) ───────
# Space toggles [X]/[ ], arrows move, Enter confirms, Esc cancels,
# a = check all, n = check none. Python 3.7-compatible, no external
# deps: raw tty keys via termios when interactive; scripted lines
# (each line = whitespace-separated key tokens) otherwise, so tests
# and pipes drive the exact same state machine.

def _checklist_scripted_keys(line):
    """Parse one scripted line into key events: 'down space enter',
    'a', '', '2 space'... Empty line = Enter."""
    toks = (line or "").split()
    if not toks:
        return ["enter"]
    out = []
    for tok in toks:
        low = tok.lower()
        if low in ("space", "sp", "x", "toggle"):
            out.append("space")
        elif low in ("up", "k", "u"):
            out.append("up")
        elif low in ("down", "j", "d"):
            out.append("down")
        elif low in ("enter", "return", "ok"):
            out.append("enter")
        elif low in ("esc", "escape", "q", "quit", "cancel"):
            out.append("esc")
        elif low in ("a", "all"):
            out.append("a")
        elif low in ("n", "none", "c", "clear"):
            out.append("n")
        elif low.isdigit():
            out.append("num%s" % low)
        # unknown tokens are ignored (forward-compat)
    return out or ["enter"]


def _checklist_read_key_tty():
    """One raw keypress from a cbreak tty: 'up'/'down'/'space'/'enter'/
    'esc'/'a'/'n'/'q'/digits. Returns None for swallowed bytes (arrow
    tails). Raises KeyboardInterrupt on Ctrl-C. Caller owns termios."""
    fd = sys.stdin.fileno()
    ch = os.read(fd, 1)
    if ch == b'\x1b':
        if select is None:
            return "esc"
        r, _, _ = select.select([fd], [], [], 0.05)
        if not r:
            return "esc"
        nxt = os.read(fd, 1)
        if nxt == b'[' or nxt == b'O':
            fin = os.read(fd, 1)
            return {"A": "up", "B": "down"}.get(fin and fin.decode("ascii", "ignore"), "")
        return None  # lone ESC + tail that isn't an arrow — swallow
    if ch in (b'\r', b'\n'):
        return "enter"
    if ch == b' ':
        return "space"
    if ch == b'\x7f':
        return None
    if ch == b'\x03':
        raise KeyboardInterrupt
    try:
        c = ch.decode("utf-8", "ignore")
    except Exception:
        return None
    return c if c and c.isprintable() else None


def checklist_pick(title, rows, checked=None, multi=True, input_fn=input,
                   allow_empty=True, footer_extra="", max_visible=None):
    """Interactive [X] checklist. rows: list of dicts
    {"label", "mid", "right"} (any may be "") or plain strings.

    multi=True  → Space toggles rows independently (a=all, n=none)
    multi=False → radio: Space moves the single [X] to the cursor row

    Returns (ok, [checked row indices]) — ok=False when cancelled
    (Esc/q/Ctrl-C). Empty selection returns ok=True with [] when
    allow_empty, else re-prompts."""
    t = T()
    n = len(rows)
    if n == 0:
        return True, []
    # normalize rows + column widths
    norm = []
    for r in rows:
        if isinstance(r, dict):
            norm.append((str(r.get("label") or ""), str(r.get("mid") or ""),
                         str(r.get("right") or "")))
        else:
            norm.append((str(r), "", ""))
    lw = min(20, max(len(a) for a, _, _ in norm)) if n else 0
    mw = min(28, max(len(b) for _, b, _ in norm) or 0) if n else 0

    if checked is None:
        # default: multi-select starts with everything checked (the
        # swarm "all endpoints join" behavior); single-select starts on
        # the first row.
        sel = set(range(n)) if multi else {0}
    else:
        sel = {i for i in checked if 0 <= i < n}
    if not multi and not sel:
        sel = {0}
    cur = min(sel) if sel else 0

    # visible window (long lists scroll; footer + title stay put)
    try:
        _h = shutil.get_terminal_size((80, 24)).lines
    except Exception:
        _h = 24
    vis = max_visible or max(6, _h - 8)
    top = 0

    def _keysrc():
        """Yield key events: raw tty keys or scripted lines."""
        # Raw mode only for the REAL interactive input on a real tty —
        # injected input_fns (tests, /provider menu plumbing, pipes)
        # drive the same state machine with scripted lines instead.
        if sys.stdin.isatty() and input_fn is input:
            import termios
            import tty as _tty
            fd = sys.stdin.fileno()
            saved = None
            try:
                saved = termios.tcgetattr(fd)
                try:
                    _tty.setcbreak(fd)
                except Exception:
                    new = termios.tcgetattr(fd)
                    new[3] = new[3] & ~(termios.ECHO | termios.ICANON)
                    new[6][termios.VMIN] = 1
                    new[6][termios.VTIME] = 0
                    termios.tcsetattr(fd, termios.TCSADRAIN, new)
                while True:
                    k = _checklist_read_key_tty()
                    if k is not None:
                        yield k
            finally:
                if saved is not None:
                    try:
                        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
                    except Exception:
                        pass
        else:
            while True:
                try:
                    line = input_fn(rl_prompt(f" {t['bright']}{title[:24]}{RST}"
                                              f" {t['primary']}>{RST} "))
                except (EOFError, KeyboardInterrupt, StopIteration):
                    print()
                    yield "esc"
                    return
                for k in _checklist_scripted_keys(line):
                    yield k

    printed_lines = 0

    def _draw(hint=""):
        nonlocal printed_lines, top
        # window follows the cursor
        if cur < top:
            top = cur
        if cur >= top + vis:
            top = cur - vis + 1
        top = max(0, min(top, max(0, n - vis)))
        buf = []
        buf.append(f"  {t['bright']}{title}{RST}")
        for i in range(top, min(n, top + vis)):
            mark = "X" if i in sel else " "
            gut = ">" if i == cur else " "
            a, b, c = norm[i]
            row = f"  {gut}{t['primary']}[{mark}]{RST} {a:<{lw}}"
            if mw:
                row += f" {b:<{mw}}"
            if c:
                row += f" {t['dim']}({c}){RST}"
            if i == cur:
                row = f"  {t['bright']}>{RST}{t['primary']}[{mark}]{RST} {t['bright']}{a:<{lw}}{RST}" \
                      + (f" {t['bright']}{b:<{mw}}{RST}" if mw else "") \
                      + (f" {t['dim']}({c}){RST}" if c else "")
            buf.append(row)
        if n > vis:
            buf.append(f"  {t['dim']}… rows {top + 1}-{min(n, top + vis)} of {n}{RST}")
        cnt = f"{len(sel)} checked  ·  " if multi else ""
        # Radio mode: 'a'/'n' are multi-select-only keys — advertising
        # them on the MAIN (radio) checklist misled operators (Phase-2
        # live report 2026-12-21). Radio gets its own hint line.
        if multi:
            footer = f"      {t['dim']}↑↓ move · Space toggle · Enter confirm · a all · {cnt}n none{RST}"
        else:
            footer = f"      {t['dim']}↑↓ move · Space pick · Enter confirm{RST}"
        if footer_extra:
            footer += f" {t['dim']}· {footer_extra}{RST}"
        buf.append(footer)
        if hint:
            buf.append(f"      {t['warn']}{hint}{RST}")
        # redraw in place when the terminal can do it, else append
        use_ansi = ansi_enabled() and sys.stdout.isatty()
        with stdout_lock:
            if use_ansi and printed_lines:
                sys.stdout.write("\x1b[%dA" % printed_lines)
                for _ in buf:
                    sys.stdout.write("\x1b[K" + _ + "\n")
            else:
                for ln in buf:
                    print(ln)
            sys.stdout.flush()
        printed_lines = len(buf)

    _src = _keysrc()
    try:
        _draw()
        for k in _src:
            if k == "up":
                cur = (cur - 1) % n
            elif k == "down":
                cur = (cur + 1) % n
            elif k.startswith("num") and k[3:].isdigit():
                j = top + int(k[3:]) - 1
                if top <= j < min(n, top + vis):
                    cur = j
            elif k == "space":
                if multi:
                    if cur in sel:
                        sel.discard(cur)
                    else:
                        sel.add(cur)
                else:
                    sel = {cur}
            elif k == "a" and multi:
                sel = set(range(n))
            elif k == "n" and multi:
                sel = set()
            elif k == "enter":
                if not sel and not allow_empty:
                    _draw(hint="check at least one (Space)")
                    continue
                return True, sorted(sel)
            elif k == "esc":
                return False, []
            # any other key: redraw (no-op state change, keeps loop simple)
            _draw()
    except KeyboardInterrupt:
        print()
        return False, []
    return False, []


def cmd_swarm(args_str="", input_fn=input, scan_fn=None, models_fn=None):
    """/swarm — one command that sets up the entire provider swarm.

    Auto-scans local + LAN endpoints, merges every already-configured
    (or keyed) provider, prompts for missing API keys on keyed servers
    (Strata-class: /v1/models 401s until the key lands), then asks TWO
    checklist questions — (a) which provider+model is the main agent,
    (b) which providers form the subagent pool — and wires the pool +
    fallback chain, printing the resulting lineup with colors.

        /swarm                    full auto: scan → keys → checklists
        /swarm status             show the current lineup
        /swarm main <name>        change which provider is the main agent
        /swarm add <name>         add one more provider to the swarm
        /swarm remove <name>      drop a provider from the swarm
        /swarm reset              back to a single provider

    Returns the swarm member names, main first ([] when nothing usable).
    """
    t = T()
    parts = (args_str or "").split()
    sub = parts[0].lower() if parts else ""

    # ── subcommands ──
    if sub in ("status", "show"):
        return _swarm_status()
    if sub in ("help", "?", "usage"):
        _swarm_usage()
        return []
    if sub == "main":
        if len(parts) < 2:
            print(f"  {t['dim']}Usage: /swarm main <provider>{RST}")
            return []
        return _swarm_set_main(parts[1])
    if sub == "add":
        if len(parts) < 2:
            print(f"  {t['dim']}Usage: /swarm add <provider>{RST}")
            return []
        return _swarm_add(parts[1])
    if sub in ("remove", "rm", "delete", "del"):
        if len(parts) < 2:
            print(f"  {t['dim']}Usage: /swarm remove <provider>{RST}")
            return []
        return _swarm_remove(parts[1])
    if sub == "reset":
        return _swarm_reset()
    if sub:
        print(f"  {t['dim']}Unknown subcommand f'{sub}'.{RST}")
        _swarm_usage()
        return []

    # ── bare /swarm: full auto setup ──
    scan = scan_fn or _swarm_scan_default
    models_of = models_fn or _swarm_models_default

    def _key_prompt(name, base):
        """Bug 5: keyed servers must become selectable — prompt for the
        missing key BEFORE the checklists. Enter/skip keeps the provider
        out of the pool with a note."""
        try:
            _k = input_fn(rl_prompt(
                f"  Provider {t['bright']}{name}{RST} needs an API key — "
                f"paste it {t['dim']}(Enter=skip){RST}: ")).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return ""
        return _k

    print(f"\n  {t['bright']}Swarm setup{RST} {t['dim']}— scanning local + LAN endpoints,"
          f" then merging configured providers...{RST}")
    try:
        found = scan() or []
    except Exception as e:
        found = []
        print(f"  {t['warn']}Scan failed: {e}{RST}")
    found = _dedupe_detected(found)

    # Candidate rows: scanned endpoints first (locals ahead of LAN hits),
    # then every usable configured provider not already covered by a scan.
    # Snapshot the configured pool BEFORE the scan loop below writes new
    # entries to config.json — validation must probe what was configured
    # BEFORE this run, not the endpoints the scan just added (those are
    # proven by their own /v1/models fetch in the merge). Endpoints the
    # scan already returns were validated by it — don't re-probe them.
    _scan_eps = {_base_endpoint((d.get("api_base") or "").strip())
                 for d in found if (d.get("api_base") or "").strip()}
    _configured_usable = _swarm_usable_providers(skip_endpoints=_scan_eps,
                                                  key_prompt_fn=_key_prompt)
    rows = []          # {"name","base","model","label","scanned"}
    seen_ep = set()
    scanned_any = False
    for d in found:
        base = (d.get("api_base") or "").strip()
        if not base:
            continue
        ep = _base_endpoint(base)
        if ep in seen_ep:
            continue
        seen_ep.add(ep)
        scanned_any = True
        # Proof of AI-ness: a scanned endpoint must serve /v1/models with
        # ≥1 model or it is NOT an AI server (remote incident 2026-12-18:
        # web apps, tunnels and admin UIs on common ports joined the
        # swarm as dead workers). Rows pre-validated by the default scan
        # carry their fetched model id; injected scans fetch here.
        _scan_model = (d.get("model") or "").strip() if isinstance(d, dict) else ""
        needs_key = bool(d.get("needs_key"))
        if _scan_model and not needs_key:
            ms = [_scan_model]
        else:
            try:
                ms = list(models_of(base) or [])
            except Exception:
                ms = []
        if not ms and not needs_key:
            # Strata-class keyed server? /health identifies the service
            # without a key — keep it as a needs-key candidate instead of
            # silently dropping a perfectly good swarm worker.
            health = _endpoint_health(base)
            if _health_looks_ai(health):
                needs_key = True
                _m = (health.get("model") or "").strip()
                if _m:
                    ms = [_m]
        if not ms and not needs_key:
            print(f"  {t['dim']}skipped {_short_base(base)} — not an AI server "
                  f"(no /v1/models){RST}")
            continue
        # Reuse the provider name when this endpoint is already configured
        # (one box = one provider; never list llamacpp AND llamacpp2).
        # Exact api_base matches (with /v1) beat bare host:port matches —
        # a keyed strata-local entry must not be shadowed by the factory
        # "local" row pointing at the same port.
        name = None
        for pn, prow in PROVIDER_REGISTRY.items():
            if (prow.get("api_base") or "").strip() == base:
                name = pn
                break
        if not name:
            for pn, prow in PROVIDER_REGISTRY.items():
                if _base_endpoint(prow.get("api_base") or "") == ep:
                    name = pn
                    break
        if not name:
            name = _dedupe_provider_name(d.get("suggest") or "server")
        keyed_now = ""
        if needs_key:
            # Bug 5: prompt BEFORE the checklist so the keyed server
            # becomes a selectable row (Enter=skip keeps it out, noted).
            keyed_now = _key_prompt(name, base)
            if not keyed_now:
                print(f"  {t['dim']}skipped {name} — no API key "
                      f"(add one later: /provider key {name} <key>){RST}")
                continue
            try:
                _fetched = [m["id"] for m in fetch_models_from(base, keyed_now,
                                                                timeout=6)]
                if _fetched:
                    ms = _fetched
            except Exception:
                pass
            if not ms:
                print(f"  {t['dim']}skipped {name} — key did not unlock "
                      f"/v1/models{RST}")
                continue
        if name:
            model = ((PROVIDER_REGISTRY.get(name) or {}).get("model") or "").strip()
            if keyed_now or not model:
                model = ms[0]
            elif model not in ms:
                # Registry model differs from the fetched first id: either
                # the user picked a non-first model, or the box CHANGED what
                # it serves (a llama.cpp slot swapped for a strata server —
                # the config's old id now 404s). One targeted fetch of the
                # full catalog decides; a genuinely-gone id is refreshed.
                _full = []
                try:
                    _ks = _endpoint_stored_keys(base)
                    _full = [m["id"] for m in
                             fetch_models_from(base, _ks[0] if _ks else "",
                                               timeout=6)] or ms
                except Exception:
                    _full = ms
                if model not in _full:
                    model = _full[0] if _full else ms[0]
        else:
            model = ms[0]
        Config.set_provider_entry(name, api_base=base, model=model or None,
                                  api_key=keyed_now or None)
        rows.append({"name": name, "base": base, "model": model,
                     "label": d.get("label") or base, "scanned": True})
    for pname in _configured_usable:
        reg = PROVIDER_REGISTRY.get(pname) or {}
        base = (reg.get("api_base") or "").strip()
        if not base or _base_endpoint(base) in seen_ep:
            continue
        seen_ep.add(_base_endpoint(base))
        rows.append({"name": pname, "base": base,
                      "model": (reg.get("model") or "").strip(),
                      "label": pname, "scanned": False})

    if not rows:
        print(f"  {t['warn']}No endpoints found and no usable providers configured.{RST}")
        print(f"  {t['dim']}Start a local server (llama.cpp/ollama), connect LAN boxes,"
              f" or run {t['bright']}/setup{RST}{t['dim']} for a cloud provider — then /swarm again.{RST}")
        return []

    # Keyed factory providers the user never gave a key: they stay out of
    # the pool (prompting for a dozen clouds nobody uses would be noise)
    # — but say so, with the fix command.
    _missing_keyed = [pn for pn in sorted(PROVIDER_REGISTRY)
                      if _factory_provider_needs_key(pn)
                      and pn not in {r["name"] for r in rows}]
    if _missing_keyed:
        print(f"  {t['dim']}keyed cloud providers stay out of the pool (no key): "
              f"{', '.join(_missing_keyed)}{RST}")
        print(f"  {t['dim']}add one with /provider key <name> <key>, then /swarm again{RST}")

    # ── Checklist (a): the main agent (single [X] pick) ──
    if len(rows) == 1:
        pick = 0
    else:
        # Default: the first scanned endpoint (locals come first); with no
        # scan hits, keep the current provider if it is on the list.
        _default = 0
        if not scanned_any:
            for i, r in enumerate(rows):
                if r["name"] == (Config.PROVIDER or "").strip():
                    _default = i
                    break
        _ok, _sel = checklist_pick(
            "Select main provider + model:",
            [{"label": r["name"], "mid": r["model"] or "",
              "right": _short_base(r["base"])} for r in rows],
            multi=False, checked=[_default], input_fn=input_fn,
            allow_empty=False, footer_extra="Esc cancel")
        if not _ok or not _sel:
            print(f"  {t['dim']}Cancelled — nothing changed.{RST}")
            return []
        pick = _sel[0]

    main_row = rows[pick]
    workers = [r for i, r in enumerate(rows) if i != pick]

    # ── Checklist (b): the subagent pool (multi-select [X] boxes) ──
    if workers:
        _ok2, _sel2 = checklist_pick(
            "Select subagent models:",
            [{"label": r["name"], "mid": r["model"] or "",
              "right": _short_base(r["base"])} for r in workers],
            multi=True, checked=list(range(len(workers))), input_fn=input_fn,
            footer_extra="Esc cancel")
        if not _ok2:
            print(f"  {t['dim']}Cancelled — nothing changed.{RST}")
            return []
        workers = [workers[i] for i in _sel2]

    # Wire the main agent through the same machinery /model and
    # /provider use share (base + key + model in one call).
    if main_row["name"] != (Config.PROVIDER or "").strip() or not (Config.MODEL or "").strip():
        _switch_main_provider(main_row["name"])

    # Everything else: subagent pool + fallback chain, saved in one pass.
    # Provider max_ctx (context size discovered from /props, /api/tags or
    # the models catalog — cached) persists with each entry so the
    # token-speed metrics line and trim budgets can read it. Probes run
    # in parallel — a 20-box LAN swarm must not serialize them.
    def _ctx_of(base):
        try:
            _pc = _provider_ctx_probe(base) or {}
            _mx = _pc.get("server") or 0
            for _v in (_pc.get("models") or {}).values():
                _mx = max(_mx, _v or 0)
            return _mx or None
        except Exception:
            return None
    _ctx_bases = [r["base"] for r in workers] + [main_row["base"]]
    # Daemon threads + a 3s join deadline: a slow/dead endpoint (or a
    # synthetic test domain) must not stall the whole swarm setup; the
    # stragglers finish into the ctx cache in the background.
    _ctx_res = {}
    _ctx_threads = []
    for _b in _ctx_bases:
        def _probe(bb=_b):
            _ctx_res[bb] = _ctx_of(bb)
        _th = threading.Thread(target=_probe, daemon=True)
        _th.start()
        _ctx_threads.append(_th)
    _deadline = time.time() + 3.0
    for _th in _ctx_threads:
        _th.join(max(0.0, _deadline - time.time()))
    _ctx_map = {b: _ctx_res.get(b) for b in _ctx_bases}
    for r in workers:
        Config.set_provider_entry(r["name"], api_base=r["base"], model=r["model"] or None,
                                  max_ctx=_ctx_map.get(r["base"]))
    _main_ctx = None
    try:
        _main_ctx = (PROVIDER_REGISTRY.get(main_row["name"]) or {}).get("max_ctx")
    except Exception:
        pass
    if not _main_ctx:
        Config.set_provider_entry(main_row["name"],
                                  max_ctx=_ctx_map.get(main_row["base"]))
    members = [main_row["name"]] + [r["name"] for r in workers]
    try:
        Config.SUBAGENT_FALLBACKS = [r["name"] for r in workers]
        if _clear_subagent_slot_for_pool():
            print(f"  {t['dim']}cleared the single subagent slot — subagents "
                  f"round-robin across the pool (was pinned to one "
                  f"provider/model){RST}")
        Config.save_config()
    except Exception:
        pass
    _swarm_print_summary(members)
    return members


_T_CACHE = {}
def T():
    if not ansi_enabled():
        return _PLAIN_THEME
    theme = Config.THEME
    if theme not in _T_CACHE:
        _register_extended_themes()
        data = dict(THEME_REGISTRY.get(theme, THEME_REGISTRY.get("phosphor", {})))
        data.setdefault("ok", data.get("bright", ""))
        for key, default in _PLAIN_THEME.items():
            data.setdefault(key, default)
        _T_CACHE[theme] = data
    return _T_CACHE[theme]

def _clear_theme_cache():
    _T_CACHE.clear()

_RE_ANSI = re.compile(r'\x1b\[[0-9;?]*[a-zA-Z]')
_RE_EXEC_BLOCK = re.compile(r'```execute\r?\n(.*?)```', re.DOTALL)
_RE_ASK_BLOCK = re.compile(r'```ask\r?\n(.*?)```', re.DOTALL)

RST = "\x1b[0m"
BOLD = "\x1b[1m"
DIM  = "\x1b[2m"
HIDE = "\x1b[?25l"
SHOW = "\x1b[?25h"
CLS  = "\x1b[H"
CLR_LINE = "\x1b[K"
_ANSI_ENABLED = None
_PLAIN_THEME = {"primary": "", "bright": "", "dim": "", "accent": "", "warn": "", "err": "", "glow": "", "bar": "", "ok": ""}

def _no_braces(s):
    """Escape curly braces so content can be safely used in f-strings."""
    if '{' in s or '}' in s:
        return s.replace('{', '{{').replace('}', '}}')
    return s

def strip_ansi(text):
    return _RE_ANSI.sub('', text)

def _vis_cap(s, limit):
    """Truncate to `limit` ANSI-visible columns, appending … when cut.
    Escape codes pass through (never counting toward width) so escape
    fragments in command output cannot break scroll-region alignment."""
    s = s or ""
    if len(strip_ansi(s)) <= limit:
        return s
    out = []
    vis = 0
    i = 0
    stop = max(1, limit - 1)
    while i < len(s) and vis < stop:
        m = _RE_ANSI.match(s, i)
        if m:
            out.append(m.group(0))
            i = m.end()
            continue
        out.append(s[i])
        vis += 1
        i += 1
    return "".join(out) + RST + "…"

def _supports_ansi():
    """Check if terminal supports ANSI escape codes."""
    if 'NO_COLOR' in os.environ:
        return False
    term = os.environ.get('TERM', '').lower()
    if term in ('dumb', 'emacs', '', 'none', 'unknown'):
        return False
    if Platform.WINDOWS:
        if any(t in term for t in ('xterm', 'vt100', 'rxvt', 'screen', 'tmux')):
            return True
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetStdHandle(-11)
            mode = ctypes.c_uint32()
            if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                return False
            if kernel32.SetConsoleMode(handle, mode.value | 0x0004):
                return True
            return False
        except Exception:
            return False
    if not sys.stdout.isatty():
        return False
    if term:
        vt100_compat = (
            'vt100', 'xterm', 'ansi', 'linux', 'rxvt', 'putty',
            'dtterm', 'nsterm', 'konsole', 'gnome', 'screen',
            'tmux', 'iris-ansi', 'hpterm',
        )
        if any(t in term for t in vt100_compat):
            return True
        try:
            import subprocess
            result = subprocess.run(['tput', 'colors'], capture_output=True, text=True, timeout=2)
            if result.returncode == 0 and result.stdout.strip().isdigit():
                return int(result.stdout.strip()) >= 8
        except Exception:
            pass
    return False

def ansi_enabled():
    global _ANSI_ENABLED
    if _ANSI_ENABLED is None:
        _ANSI_ENABLED = _supports_ansi()
    return _ANSI_ENABLED

def apply_ansi_compat():
    """Disable escape sequences on consoles that cannot handle them."""
    global RST, BOLD, DIM, HIDE, SHOW, CLS, CLR_LINE
    if ansi_enabled():
        return
    RST = BOLD = DIM = HIDE = SHOW = CLS = CLR_LINE = ""
    _clear_theme_cache()

apply_ansi_compat()

# ── Persistent footer / scroll region ───────────────────────
_term_size = os.terminal_size((80, 24))
_footer_reserved = False
_LAST_RENDERED_FOOTER = None  # cache to skip redundant redraws

def update_terminal_size():
    """Update cached terminal dimensions."""
    global _term_size
    try:
        _term_size = shutil.get_terminal_size()
    except Exception:
        pass

def set_scroll_region():
    """Reserve bottom line for the footer; everything else scrolls above."""
    global _footer_reserved, _LAST_RENDERED_FOOTER
    if not ansi_enabled() or not sys.stdout.isatty():
        _footer_reserved = False
        return
    try:
        global _term_size
        _term_size = shutil.get_terminal_size()
    except Exception:
        pass
    h = _term_size.lines
    if h > 1:
        _footer_reserved = True
        sys.stdout.write(f"\x1b[1;{h-1}r")
        sys.stdout.flush()
    else:
        _footer_reserved = False
    # Invalidate cache — scroll region change means footer position changed
    _LAST_RENDERED_FOOTER = None

def reset_scroll_region():
    """Reset scrolling region to full screen."""
    global _footer_reserved
    _footer_reserved = False
    if not ansi_enabled():
        return
    sys.stdout.write("\x1b[r")
    sys.stdout.flush()

def release_footer_for_output():
    """Disable the reserved footer so normal output can scroll safely."""
    if not _footer_reserved:
        return
    reset_scroll_region()
    if not ansi_enabled():
        return
    h = _term_size.lines
    if h > 0:
        nl = "\n" if h > 1 else ""
        sys.stdout.write(f"\x1b[{h};1H\r{CLR_LINE}{nl}")
    sys.stdout.flush()

def move_to_footer():
    """Move cursor to the bottom line (reserved footer)."""
    if not ansi_enabled():
        return
    sys.stdout.write(f"\x1b[{_term_size.lines};1H")
    sys.stdout.flush()

def move_to_scroll_bottom():
    """Move cursor to the last line of the scroll region (just above footer)."""
    if not _footer_reserved or not ansi_enabled():
        return
    # Refresh cached size in case of resize
    try:
        global _term_size
        _term_size = shutil.get_terminal_size()
    except Exception:
        pass
    h = _term_size.lines
    if h > 1:
        sys.stdout.write(f"\x1b[{h-1};1H")
    else:
        sys.stdout.write("\x1b[1;1H")
    sys.stdout.flush()

# ── Stream line protection (live report 2026-12-21) ──────────────────
# Streaming responses flush PARTIAL lines as they arrive (live-typing
# feel). With several agents streaming at once, another writer's output
# landed ON the open partial line — character-level mixing like
# 'Interesting.p — usbreset is saying..., buty` usi lsusb...'. Track the
# open line globally; every other locked writer closes it first so each
# rendered LINE belongs to exactly one writer. Callers must hold
# stdout_lock.
_STREAM_LINE_OPEN = {"open": False, "color": ""}

def _close_open_stream_line():
    """Terminate a dangling partial stream line (call while holding
    stdout_lock, before writing your own line)."""
    if _STREAM_LINE_OPEN["open"]:
        _STREAM_LINE_OPEN["open"] = False
        try:
            sys.stdout.write(RST + "\n")
        except Exception:
            pass


def clear_footer():
    """Clear the footer line."""
    if not _footer_reserved or not ansi_enabled():
        return
    move_to_footer()
    sys.stdout.write("\x1b[K")
    sys.stdout.flush()

def activity_vector(history=None, frame=0, busy=False):
    """Build the footer activity vector; width grows with context usage."""
    t = T()
    ctx = context_pct(history) if history else 0
    width = 2 + min(10, max(0, ctx) // 10)
    if busy:
        wave = ["▁", "▂", "▃", "▄", "▅", "▆", "▇", "█"]
        chars = "".join(wave[(frame + i) % len(wave)] for i in range(width))
        color = t['err'] if ctx >= 90 else (t['warn'] if ctx >= 75 else t['accent'])
        return f"{color}{chars}{RST}"
    return f"{t['dim']}{'▪' * width}{RST}"

def draw_footer(status_bar, spin_char=None):
    """Draw the footer at the bottom of the screen."""
    if not _footer_reserved or not ansi_enabled():
        return
    t = T()
    indicator = spin_char if spin_char is not None else activity_vector()
    with stdout_lock:
        clear_footer()
        sys.stdout.write(f"{status_bar} {indicator} {t['primary']}▶{RST} ")
        sys.stdout.flush()

# ── Footer Animator (background animated indicator) ──────────

def _render_footer(state="busy", history=None, tool_name="", frame=None, busy=None):
    """Render footer content directly (caller must hold stdout_lock).
    Skips redraw if content is identical to last frame to avoid cursor
    flicker and viewport snap on touchscreens."""
    global _LAST_RENDERED_FOOTER
    if not _footer_reserved or not ansi_enabled():
        return
    t = T()
    if busy is None:
        busy = _AGENT_BUSY
    cols = _term_size.columns if _term_size else 80

    # Build content string (without ANSI save/restore wrappers)
    if _INTERJECTION_HAS_TYPED:
        buf = _INTERJECTION_BUF
        cur = _INTERJECTION_CURSOR
        prefix = f" {t['bright']}interject▶{RST} "
        prefix_len = len(strip_ansi(prefix))
        max_text = max(0, cols - prefix_len - 1)
        display_buf = buf if len(buf) <= max_text else buf[:max_text-1] + "\u2026"
        if len(buf) <= max_text:
            display_cur = cur
        else:
            display_cur = min(cur, max_text - 1)
        content = prefix + display_buf + CLR_LINE + SHOW
        move_back = max(0, len(display_buf) - display_cur)
        cursor_adjust = f"\x1b[{move_back}D" if move_back > 0 else ""
        content += cursor_adjust
    else:
        if busy:
            f = frame if frame is not None else _FOOTER_FRAME
            indicator = activity_vector(history=history or _FOOTER_HISTORY_REF, frame=f, busy=True)
        else:
            indicator = activity_vector(history=history)
        bar = build_status_bar(history=history or _FOOTER_HISTORY_REF, include_indicator=False)
        content = f"{bar} {indicator} {t['primary'] if not busy else t['accent']}▶{RST} {CLR_LINE}"

    # Skip redundant redraws (avoids cursor flicker and scroll snap)
    if content == _LAST_RENDERED_FOOTER:
        return
    _LAST_RENDERED_FOOTER = content

    # Write directly to the footer line without save/restore cursor.
    # The old \x1b7/\x1b8 save/restore dance caused the cursor to rapidly
    # teleport between the user's scroll position and the footer on every
    # animation frame, producing white cursor flicker and forcing touch
    # terminals to snap the viewport back to bottom.
    move_to_footer()
    sys.stdout.write(content)
    sys.stdout.flush()

def _footer_animator_loop():
    """Background thread: animates the footer while agent is busy."""
    global _FOOTER_FRAME, _AGENT_BUSY
    try:
        while True:
            if not _AGENT_BUSY:
                break
            _FOOTER_FRAME += 1
            with stdout_lock:
                if _footer_reserved and not _INTERJECTION_HAS_TYPED:
                    try:
                        _render_footer()
                    except Exception:
                        pass
            time.sleep(0.3)
    except Exception:
        pass
    finally:
        _AGENT_BUSY = False

def _footer_animate_start(state="thinking", history=None, tool_name=""):
    """Start the background footer animator."""
    global _AGENT_BUSY, _AGENT_STATE, _FOOTER_ANIMATOR, _FOOTER_FRAME, _FOOTER_HISTORY_REF, _FOOTER_TOOL_NAME
    _AGENT_BUSY = True
    _AGENT_STATE = state
    _FOOTER_FRAME = 0
    if history is not None:
        _FOOTER_HISTORY_REF = history
    _FOOTER_TOOL_NAME = tool_name
    if _FOOTER_ANIMATOR is None or not _FOOTER_ANIMATOR.is_alive():
        _FOOTER_ANIMATOR = threading.Thread(target=_footer_animator_loop, daemon=True)
        _FOOTER_ANIMATOR.start()

def _footer_animate_stop():
    """Stop the background footer animator and restore static footer."""
    global _AGENT_BUSY, _AGENT_STATE, _FOOTER_TOOL_NAME
    _AGENT_BUSY = False
    _AGENT_STATE = "idle"
    _FOOTER_TOOL_NAME = ""
    if _FOOTER_ANIMATOR is not None and _FOOTER_ANIMATOR.is_alive():
        _FOOTER_ANIMATOR.join(timeout=1.0)

def read_footer_input(status_bar):
    """Read one line from the reserved footer with proper arrow key support."""
    global _footer_reserved
    t = T()
    tw = _terminal_width()
    # Ensure prompt leaves room for typing: cap prompt to ~60% of terminal width
    prompt_prefix = f" {t['primary']}▶{RST} "
    prefix_vis = len(strip_ansi(prompt_prefix))
    max_bar_vis = max(8, tw - prefix_vis - int(tw * 0.35))
    bar_vis = len(strip_ansi(status_bar))
    if bar_vis > max_bar_vis:
        # Truncate status bar, preserving ANSI codes
        truncated = ""
        vis_count = 0
        i = 0
        while i < len(status_bar) and vis_count < max_bar_vis - 1:
            m = _RE_ANSI.match(status_bar, i)
            if m:
                truncated += m.group(0)
                i = m.end()
            else:
                truncated += status_bar[i]
                vis_count += 1
                i += 1
        status_bar = truncated + "\u2026"
    # While subagents are running the plain input() prompt swallows both
    # arrow keys (readline history) and Escape — the session panel switch
    # is dead exactly when the operator needs it (user report 2026-12).
    # Take over the keyboard with the interjection line editor instead:
    # Left/Right flips the full session panel; Escape keeps its classic
    # meaning (cancel) and never changes the view.
    if _can_cancel_foreground_input() and len(viewable_sessions()) > 1:
        return _read_input_raw_while_swarm()
    if not _footer_reserved:
        return input(rl_prompt(f" {status_bar}{prompt_prefix}")).strip()
    # Refresh terminal size in case of resize
    try:
        global _term_size
        _term_size = shutil.get_terminal_size()
    except Exception:
        pass
    # Release the scroll region so input() can wrap naturally across the full screen.
    # Don't re-set it here — that triggers a terminal repaint which makes readline
    # redraw the last portion of typed text, causing a subtle duplication glitch.
    # The main loop (line ~7981) and AI streaming code (lines ~9331/9339)
    # re-set the region when they need it.
    release_footer_for_output()
    # Ensure cursor is visible
    if ansi_enabled() and SHOW:
        sys.stdout.write(SHOW)
        sys.stdout.flush()
    try:
        line = input(rl_prompt(f" {status_bar}{prompt_prefix}"))
    except (EOFError, KeyboardInterrupt):
        # Don't set_scroll_region() here either — same repaint risk.
        # Let the next loop iteration handle footer restoration.
        raise
    finally:
        # Hide cursor again after input — it should only be visible
        # while the user is actively typing, not during AI work.
        if ansi_enabled() and HIDE:
            sys.stdout.write(HIDE)
            sys.stdout.flush()
    return line.strip()

def _read_input_raw_while_swarm():
    """REPL input while subagents are running (raw key takeover).

    The interjection line editor drives the prompt so Left/Right can flip
    the full session panel while the swarm works in the background.
    Enter submits the typed line to the REPL exactly like a normal prompt
    line; Escape aborts the line (and is never a lingering agent-cancel
    here — nothing is executing on this thread) and does NOT change the
    viewed session — getting back to main is Left all the way to tab 1."""
    global _INTERJECTION_BUF, _INTERJECTION_CURSOR, _INTERJECTION_HAS_TYPED, _INTERJECTION_RESULT
    _interjection_start()
    try:
        with stdout_lock:
            try:
                _render_footer(history=_MAIN_HISTORY_REF or _FOOTER_HISTORY_REF)
            except Exception:
                pass
        if viewed_session() != "main":
            draw_session_panel()
        while True:
            inj = _interjection_poll()
            if isinstance(inj, str):
                # Consumed as the REPL's own prompt line — it must NOT
                # also ride the interjection channel. _interjection_poll
                # sets _INTERJECTION_RESULT on Enter; left stale, the
                # next pause-gate / post-stream delivery re-appended the
                # SAME text to history a second time (double "You:"
                # echo + duplicate user turn sent to the model — live
                # swarm session 2026-12-18).
                _INTERJECTION_RESULT = None
                return inj
            if inj is _INTERJECTION_CANCEL:
                clear_agent_cancel()
                _INTERJECTION_BUF = ""
                _INTERJECTION_CURSOR = 0
                _INTERJECTION_HAS_TYPED = False
                _draw_interjection_footer()
                return ""
            time.sleep(0.03)
    finally:
        _interjection_stop()

# ── Interjection (type while AI streams) ─────────────────────

def request_agent_cancel(reason="Agent stopped by Escape", cancel_event=None):
    global _AGENT_CANCEL_REQUESTED, _AGENT_CANCEL_REASON
    _AGENT_CANCEL_REQUESTED = True
    _AGENT_CANCEL_REASON = reason
    if cancel_event is not None:
        cancel_event.set()
    return _INTERJECTION_CANCEL

def clear_agent_cancel():
    global _AGENT_CANCEL_REQUESTED, _AGENT_CANCEL_REASON
    _AGENT_CANCEL_REQUESTED = False
    _AGENT_CANCEL_REASON = ""

def agent_cancel_requested(cancel_event=None):
    return _AGENT_CANCEL_REQUESTED or (cancel_event is not None and cancel_event.is_set())

# ── Swarm pause (Ctrl+P) ─────────────────────────────────────────
# Non-destructive hold: running commands/processes finish untouched,
# no new agent steps start, nothing is cancelled or lost. Lets the
# operator talk to the captain agent while the swarm is frozen.
_AGENT_PAUSE_REQUESTED = False

def request_agent_pause():
    global _AGENT_PAUSE_REQUESTED
    _AGENT_PAUSE_REQUESTED = True

def clear_agent_pause():
    global _AGENT_PAUSE_REQUESTED
    _AGENT_PAUSE_REQUESTED = False

def agent_pause_requested():
    return _AGENT_PAUSE_REQUESTED

def toggle_agent_pause():
    """Ctrl+P handler: freeze/resume the whole swarm between steps."""
    if agent_pause_requested():
        clear_agent_pause()
        viz.status("SWARM RESUMED — subagents and AI loop continue", "success")
        return False
    request_agent_pause()
    viz.status("SWARM PAUSED (Ctrl+P or /unpause to continue) — running commands finish, "
               "no new steps start, processes untouched", "warn")
    return True

def resume_stopped_subagents(note=None):
    """Ctrl+R support: relaunch every subagent an Escape stopped mid-task.

    Escape's sticky cancel kills running subagents at their next checkpoint
    ('[SUBAGENT CANCELLED]'); their conversation history survives the stop,
    so a resume CONTINUES the work log instead of restarting the task.
    `note` (typically what the operator typed before pressing Ctrl+R) is
    passed along as steering context. Returns the resumed subagent ids."""
    # A stale sticky cancel would kill the relaunches at their first check.
    clear_agent_cancel()
    resumed = []
    with _subagent_lock:
        candidates = [sa for sa in list(_SUBAGENTS.values())
                      if getattr(sa, "done", False)
                      and str(getattr(sa, "result", "") or "").startswith("[SUBAGENT CANCELLED]")]
    for sa in candidates:
        try:
            if sa.resume(note):
                resumed.append(sa.id)
        except Exception:
            continue
    return resumed

def _pause_gate(is_main=False):
    """Block while the operator has paused the swarm. Cancel (Escape)
    always beats the pause. On the main loop the interjection reader
    stays live so the operator can type a message to the captain."""
    if not agent_pause_requested():
        return
    if is_main and _can_cancel_foreground_input():
        _interjection_start()
        try:
            while agent_pause_requested() and not agent_cancel_requested():
                inj = _interjection_poll()
                if inj is _INTERJECTION_CANCEL:
                    return
                time.sleep(0.1)
        finally:
            _interjection_stop()
        return
    while agent_pause_requested() and not agent_cancel_requested():
        time.sleep(0.25)

def _interruptible_sleep(seconds):
    """Sleep through an agent-execution wait (auto-retry backoff, provider
    park) with the key reader live. The old bare time.sleep loops
    advertised 'Escape to stop' while nothing was reading the keyboard —
    Left/Right (session panels) and Escape were dead for the whole wait
    (user report 2026-12)."""
    end = time.time() + max(0.0, float(seconds or 0))
    owned = False
    if _can_cancel_foreground_input() and not _INTERJECTION_ACTIVE:
        _interjection_start()
        owned = True
    try:
        while time.time() < end:
            if agent_cancel_requested():
                return
            if _INTERJECTION_ACTIVE:
                inj = _interjection_poll()
                if inj is _INTERJECTION_CANCEL:
                    return
            time.sleep(0.1)
    finally:
        if owned:
            _interjection_stop()

def agent_cancel_message():
    return _AGENT_CANCEL_REASON or "Agent stopped by Escape"

_AI_AUTO_RETRIES = 6  # transient-failure resends before giving the turn back
# Base for the subagent retry-backoff ladder (5s, 10s, ... capped at 60s).
# Tests drop it to 0 to run the failover ladder instantly.
_SA_RETRY_DELAY_BASE = 5
# Retry delay for 'empty' failures (HTTP 200, no content — gateway hiccup
# or a compat-broken endpoint): quick pokes, not the exponential ladder.
_SA_EMPTY_RETRY_DELAY = 2
# Per-provider failover budget (seconds). When fallback providers are
# configured, a dead/rate-limited endpoint gets at most this much retry
# time before the run rotates to the next provider (UX fix: the main loop
# used to park up to 30 minutes on a dead endpoint while configured
# fallbacks sat idle).
_FAILOVER_PROVIDER_BUDGET = 30


def _fallback_chain(primary):
    """Configured fallback providers (Config.SUBAGENT_FALLBACKS — the shared
    main+subagent failover chain) minus the primary and unknown names.
    Returns [] when nothing is configured: callers then keep their old
    retry/park behavior instead of rotating."""
    out = []
    for name in (Config.SUBAGENT_FALLBACKS or []):
        if name and name != primary and name in PROVIDER_REGISTRY and name not in out:
            out.append(name)
    return out


def _resp_rate_limited(resp):
    """True when an ask_ai failure is a rate limit (429) or a timeout /
    network stall — the classes a subagent may route around by switching
    to a fallback provider (Feature 3)."""
    r = resp or ""
    return ("[HTTP ERROR 429]" in r or "[NETWORK ERROR]" in r
            or "timed out" in r.lower())


def _default_subagent_fallbacks(primary):
    """Alternate providers a subagent may fail over to: every OTHER provider
    that actually has a key and an endpoint (keyless/baseless entries would
    just fail differently at the new host)."""
    out = []
    for name in sorted(PROVIDER_REGISTRY):
        if name == primary:
            continue
        row = PROVIDER_REGISTRY.get(name) or {}
        if _row_key_list(row) and (row.get("api_base") or "").strip():
            out.append(name)
    return out


def _seed_subagent_fallbacks(primary):
    """Fallback pool for a subagent run: the configured chain
    (Config.SUBAGENT_FALLBACKS — swarm pools register here) first, else the
    auto-derived keyed alternates."""
    return _fallback_chain(primary) or _default_subagent_fallbacks(primary)


# ── Swarm pool round-robin (Bug 2, live report 2026-12-21) ────────
# "/swarm didn't route subagents to other endpoints": every subagent
# STARTED on the main provider — the pool was only consulted on failure.
# Pool-mode subagents now claim rotation slots across the FULL pool
# ([main] + fallbacks): the first subagent starts on the main provider,
# the second on the first worker, the third on the next, ... spreading
# load across endpoints from the very first step and keeping failover
# (the rest of the pool remains each run's fallback chain).
_subagent_pool_lock = threading.Lock()
_SUBAGENT_ROTATION = {"pool": [], "n": 0}


def _subagent_rotation_pool():
    """The full swarm pool subagents round-robin over: main provider
    first, then Config.SUBAGENT_FALLBACKS (deduped, registry-known)."""
    out = []
    for n in [(Config.PROVIDER or "").strip()] + list(Config.SUBAGENT_FALLBACKS or []):
        if n and n in PROVIDER_REGISTRY and n not in out:
            out.append(n)
    return out


def _reset_subagent_rotation():
    """Reset the round-robin cursor (pool re-wired by /swarm, tests)."""
    with _subagent_pool_lock:
        _SUBAGENT_ROTATION["pool"] = []
        _SUBAGENT_ROTATION["n"] = 0


def _claim_subagent_pool_slot():
    """Next rotation slot for a pool-mode subagent. Returns
    (start_provider, fallback_chain) — the pool rotated to this claim's
    position — or None when no pool is registered (single-provider
    mode keeps the classic start-on-main behavior)."""
    with _subagent_pool_lock:
        pool = _subagent_rotation_pool()
        if not pool or len(pool) < 2:
            if not pool:
                return None
            # single-member pool: everything starts (and stays) there
            _SUBAGENT_ROTATION["pool"] = pool
            return pool[0], []
        if _SUBAGENT_ROTATION["pool"] != pool:
            # fresh pool composition (a /swarm re-run): restart rotation
            _SUBAGENT_ROTATION["pool"] = list(pool)
            _SUBAGENT_ROTATION["n"] = 0
        i = _SUBAGENT_ROTATION["n"] % len(pool)
        _SUBAGENT_ROTATION["n"] += 1
    ordered = pool[i:] + pool[:i]   # this run's failover order
    return ordered[0], ordered[1:]

def _ai_failure_kind(resp):
    """Classify an ask_ai result for the agent loops.
    Returns 'empty' for no response, 'auth' for wrong/missing key (401)
    or unpaid balance (402), 'budget' for reasoning-budget exhaustion
    (needs /maxtokens), 'retry' for other transient errors (5xx, network,
    timeouts), or None for normal model content. Auth/budget/payment
    failures cannot heal by resending — they need operator action
    (top up credits / fix the key), so the loops break on them."""
    if not resp:
        return 'empty'
    if resp.startswith(('[HTTP ERROR', '[NETWORK ERROR', '[ERROR]')):
        # Parse the code from the prefix (bugsweep C13): substring matching
        # misclassified a 500 whose body merely contained the digits '401'
        # as a fatal auth error.
        import re as _re
        _m = _re.match(r'\[HTTP ERROR (\d+)\]', resp)
        if _m:
            _code = _m.group(1)
            if _code in ('401', '402'):
                # 402 = Payment Required (e.g. opencode Zen "Insufficient
                # balance") — retrying burns backoff for a billing state.
                return 'auth'
            return 'retry'
        if 'exhausted its entire response budget' in resp:
            return 'budget'
        return 'retry'
    return None

_INTERJECTION_DEPTH = 0  # owner nesting (bugsweep A4)

def _interjection_start():
    global _INTERJECTION_ACTIVE, _INTERJECTION_DEPTH, _INTERJECTION_BUF, _INTERJECTION_CURSOR, _INTERJECTION_RESULT, _SAVED_TERMIOS, _INTERJECTION_HAS_TYPED, _INTERJECTION_ESCAPE, _INTERJECTION_ESCAPE_BUF, _INTERJECTION_HISTORY, _INTERJECTION_HISTORY_IDX, _INTERJECTION_SAVED_BUF, _INTERJECTION_ESC_AT, _INTERJECTION_ESC_RESOLVED_AT
    if _INTERJECTION_ACTIVE:
        # Bugsweep A4: nested ownership. run_cmd inside run_cancelable_blocking
        # (operator /delegate) used to start as a no-op but its finally's
        # _interjection_stop() tore down the OUTER reader unconditionally —
        # the operator's Escape/typed-message control died silently for the
        # rest of the delegated run and typed bytes leaked to the prompt.
        # Ref-count: only the outermost owner sets up / tears down.
        _INTERJECTION_DEPTH += 1
        return
    _INTERJECTION_ACTIVE = False
    _INTERJECTION_BUF = ""
    _INTERJECTION_CURSOR = 0
    _INTERJECTION_RESULT = None
    _SAVED_TERMIOS = None
    _INTERJECTION_HAS_TYPED = False
    _INTERJECTION_ESCAPE = False
    _INTERJECTION_ESCAPE_BUF = ""
    _INTERJECTION_ESC_AT = 0.0
    # _INTERJECTION_ESC_RESOLVED_AT survives restarts on purpose: the
    # orphan-tail grace must span reader teardown/start transitions
    # (see _interjection_stop) so a late [C/[D tail is never typed as
    # junk in the next reader session.
    _INTERJECTION_HISTORY_IDX = -1
    _INTERJECTION_SAVED_BUF = ""
    if sys.platform == 'win32':
        return
    try:
        import termios
        fd = sys.stdin.fileno()
        _SAVED_TERMIOS = termios.tcgetattr(fd)
        # Raw/cbreak mode BEFORE any single-key reads: with echo and
        # canonical mode left on, Escape bytes are echoed as `^[^[` and
        # Ctrl+P / Ctrl+R never reach the reader (user report 2026-12).
        # tty.setcbreak does ECHO|ICANON off + VMIN=1/VTIME=0 in one call;
        # the manual flag clear below is the fallback for minimal builds
        # where the tty module is missing.
        try:
            import tty
            tty.setcbreak(fd)
        except Exception:
            new = termios.tcgetattr(fd)
            new[3] = new[3] & ~(termios.ECHO | termios.ICANON)
            new[6][termios.VMIN] = 1
            new[6][termios.VTIME] = 0
            termios.tcsetattr(fd, termios.TCSADRAIN, new)
        _INTERJECTION_ACTIVE = True
        _INTERJECTION_DEPTH = 1  # outermost owner
    except Exception:
        _INTERJECTION_ACTIVE = False
        _INTERJECTION_DEPTH = 0

def _drain_raw_stdin(max_reads=64):
    """Discard unread keystrokes from the raw terminal input queue.

    Reader-teardown hygiene (user report 2026-12: arrows echoed literally
    as ``^[[D^[[C`` after some panel navigation): keystrokes pressed in
    the instant of a phase transition used to survive teardown — echoed
    literally during the cooked-mode gap before the next reader started,
    or leaked into the next mode's line buffer as junk (the ``[D`` tail
    of a split arrow typed as text). Drained here while the terminal is
    STILL in cbreak (echo off), so the bytes vanish silently."""
    if select is None:
        return
    try:
        fd = sys.stdin.fileno()
    except Exception:
        return
    for _ in range(max_reads):
        try:
            if not select.select([fd], [], [], 0)[0]:
                return
            data = os.read(fd, 4096)
            if not data:
                return
        except Exception:
            return

def _interjection_stop():
    global _INTERJECTION_ACTIVE, _INTERJECTION_DEPTH, _INTERJECTION_BUF, _INTERJECTION_CURSOR, _INTERJECTION_RESULT, _SAVED_TERMIOS, _INTERJECTION_HAS_TYPED, _INTERJECTION_ESCAPE, _INTERJECTION_ESCAPE_BUF, _INTERJECTION_HISTORY_IDX, _INTERJECTION_SAVED_BUF, _INTERJECTION_ESC_AT
    # Bugsweep A4: only the outermost owner tears down — a nested stop
    # (run_cmd's finally inside a run_cancelable_blocking owner) just
    # releases its claim and leaves the reader + termios alone.
    if _INTERJECTION_DEPTH > 1:
        _INTERJECTION_DEPTH -= 1
        return
    _INTERJECTION_DEPTH = 0
    _INTERJECTION_ACTIVE = False
    _INTERJECTION_BUF = ""
    _INTERJECTION_CURSOR = 0
    _INTERJECTION_HAS_TYPED = False
    _INTERJECTION_ESCAPE = False
    _INTERJECTION_ESCAPE_BUF = ""
    _INTERJECTION_ESC_AT = 0.0
    # NOTE: _INTERJECTION_ESC_RESOLVED_AT deliberately SURVIVES teardown.
    # The orphan-tail grace (_CSI_TAIL_RE) must span reader restarts: a
    # split arrow whose lone ESC resolved right at teardown can still be
    # chased by its late [C/[D tail in the NEXT reader session — without
    # the surviving timestamp that tail is typed as junk text.
    _INTERJECTION_HISTORY_IDX = -1
    _INTERJECTION_SAVED_BUF = ""
    # Always restore cooked mode in finally — a raised teardown must never
    # leave the terminal in raw/cbreak (echo dead, canonical mode off).
    try:
        if _SAVED_TERMIOS is not None:
            # Drain queued keystrokes BEFORE restoring cooked mode: in
            # cbreak nothing echoes, so in-flight arrow bytes at the phase
            # boundary are discarded instead of echoing as ^[[D in the
            # cooked gap (Bug 1: "arrows stop cycling and echo literally").
            try:
                _drain_raw_stdin()
            except Exception:
                pass
            try:
                import termios
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, _SAVED_TERMIOS)
            except Exception:
                pass
    finally:
        _SAVED_TERMIOS = None
    with stdout_lock:
        if _footer_reserved:
            clear_footer()
            move_to_scroll_bottom()
            sys.stdout.flush()

def _escape_key_action():
    """Bare Escape handler for the raw key reader.

    Escape ALWAYS means cancel-the-running-agent (its classic meaning) —
    user report 2026-12: "esc to main menu didn't work and stopped agent,
    don't have esc to main view just go all the way left with cursor".
    Escape must never change the VIEW; getting back to the main view is
    Left arrows only (cycle stops at tab 1, no wrap)."""
    return request_agent_cancel()

def _interjection_poll():
    global _INTERJECTION_ACTIVE, _INTERJECTION_BUF, _INTERJECTION_CURSOR, _INTERJECTION_RESULT, _INTERJECTION_HAS_TYPED, _INTERJECTION_ESCAPE, _INTERJECTION_ESCAPE_BUF, _INTERJECTION_HISTORY, _INTERJECTION_HISTORY_IDX, _INTERJECTION_SAVED_BUF, _INTERJECTION_ESC_AT, _INTERJECTION_ESC_RESOLVED_AT
    if not _INTERJECTION_ACTIVE:
        return None
    if select is None:
        return None
    try:
        fd = sys.stdin.fileno()
        has_input = select.select([fd], [], [], 0)[0]
        if not has_input and _INTERJECTION_ESCAPE and not _INTERJECTION_ESCAPE_BUF:
            # Lone-Escape deferral: an ESC byte is parked with no sequence
            # tail behind it yet. It may be byte 1 of an arrow keystroke
            # whose [C/[D tail is still in flight (SSH splits keystrokes
            # across reads/segments), or a deliberate Escape press. Give
            # the tail the full window before resolving to the Escape
            # action — never resolve on a 50ms guess.
            if time.monotonic() - _INTERJECTION_ESC_AT >= _ESC_LONE_WINDOW:
                _INTERJECTION_ESCAPE = False
                _INTERJECTION_ESCAPE_BUF = ""
                _INTERJECTION_ESC_RESOLVED_AT = time.monotonic()
                return _escape_key_action()
            return None  # tail may still arrive; later polls resolve it
        if has_input:
            data = os.read(fd, 4096)
            if not data:
                if _INTERJECTION_HAS_TYPED:
                    _draw_interjection_footer()
                return None
            # Orphan-tail grace: a pending ESC that already resolved as
            # lone (window expired, Escape action fired) can still be
            # chased by the [C/[D tail of the arrow the user actually
            # pressed when the link jitter exceeded the window. Strip a
            # leading CSI/SS3 tail so it is never typed as junk — it must
            # not navigate or cancel; the keystroke was already settled.
            if (_INTERJECTION_ESC_RESOLVED_AT
                    and time.monotonic() - _INTERJECTION_ESC_RESOLVED_AT <= _ESC_TAIL_GRACE
                    and not _INTERJECTION_ESCAPE):
                _m = _CSI_TAIL_RE.match(data)
                if _m:
                    data = data[_m.end():]
                    if not data:
                        return None
            if data == b'\x1b':
                if _INTERJECTION_ESCAPE and not _INTERJECTION_ESCAPE_BUF:
                    # A second lone ESC while the first is still parked =
                    # double-press, same as ESC ESC delivered in one chunk.
                    _INTERJECTION_ESCAPE = False
                    _INTERJECTION_ESCAPE_BUF = ""
                    _INTERJECTION_ESC_RESOLVED_AT = time.monotonic()
                    return _escape_key_action()
                r, _, _ = select.select([fd], [], [], 0.05)
                if r:
                    data = data + os.read(fd, 4096)
                else:
                    # No tail within 50ms — do NOT fire Escape yet: over
                    # SSH the [C/[D tail can be far behind byte 1. Park
                    # in the deferred state; the resolver at the top
                    # settles it once the window expires with no tail.
                    _INTERJECTION_ESCAPE = True
                    _INTERJECTION_ESCAPE_BUF = ""
                    _INTERJECTION_ESC_AT = time.monotonic()
                    return None
            text = data.decode('utf-8', errors='replace')
            for ch in text:
                if _INTERJECTION_ESCAPE:
                    _INTERJECTION_ESCAPE_BUF += ch
                    seq = _INTERJECTION_ESCAPE_BUF
                    b = ord(ch)
                    # Control chars abort escape mode and get processed normally
                    if b < 0x20 or b == 0x7f:
                        _INTERJECTION_ESCAPE = False
                        _INTERJECTION_ESCAPE_BUF = ""
                        # Re-process this char through the main chain below
                    # Second Escape inside a sequence = double-press: the
                    # same cancel action as any other Escape (it never
                    # changes the viewed session — Bug 4).
                    elif b == 0x1b:
                        _INTERJECTION_ESCAPE = False
                        _INTERJECTION_ESCAPE_BUF = ""
                        return _escape_key_action()
                    elif seq in ('[', 'O'):
                        continue
                    elif len(_INTERJECTION_ESCAPE_BUF) > 8:
                        _INTERJECTION_ESCAPE = False
                        _INTERJECTION_ESCAPE_BUF = ""
                        continue
                    elif 0x40 <= b <= 0x7E or ch == '~':
                        _INTERJECTION_ESCAPE = False
                        _INTERJECTION_ESCAPE_BUF = ""
                        if seq in ('[A', 'OA'):  # Up
                            if _INTERJECTION_HISTORY:
                                if _INTERJECTION_HISTORY_IDX == -1:
                                    _INTERJECTION_SAVED_BUF = _INTERJECTION_BUF
                                    _INTERJECTION_HISTORY_IDX = len(_INTERJECTION_HISTORY) - 1
                                elif _INTERJECTION_HISTORY_IDX > 0:
                                    _INTERJECTION_HISTORY_IDX -= 1
                                _INTERJECTION_BUF = _INTERJECTION_HISTORY[_INTERJECTION_HISTORY_IDX]
                                _INTERJECTION_CURSOR = len(_INTERJECTION_BUF)
                                _INTERJECTION_HAS_TYPED = True
                        elif seq in ('[B', 'OB'):  # Down
                            if _INTERJECTION_HISTORY and _INTERJECTION_HISTORY_IDX >= 0:
                                _INTERJECTION_HISTORY_IDX += 1
                                if _INTERJECTION_HISTORY_IDX >= len(_INTERJECTION_HISTORY):
                                    _INTERJECTION_HISTORY_IDX = -1
                                    _INTERJECTION_BUF = _INTERJECTION_SAVED_BUF
                                else:
                                    _INTERJECTION_BUF = _INTERJECTION_HISTORY[_INTERJECTION_HISTORY_IDX]
                                _INTERJECTION_CURSOR = len(_INTERJECTION_BUF)
                                _INTERJECTION_HAS_TYPED = True
                        elif seq in ('[C', 'OC'):  # Right
                            # Feature 1: with nothing typed yet, Left/Right
                            # browse sessions (main agent + active subagents);
                            # once the interjection has text they edit it.
                            # Empty buffer + nothing to browse = plain no-op:
                            # flipping _INTERJECTION_HAS_TYPED here would swap
                            # the session status bar for an empty interject
                            # prompt just because an arrow was pressed.
                            if not _INTERJECTION_BUF:
                                if cycle_viewed_session(1):
                                    # Full-panel switch (tmux-style): the
                                    # whole terminal redraws as the viewed
                                    # session's context in its own color.
                                    draw_session_panel()
                            else:
                                _INTERJECTION_CURSOR = min(len(_INTERJECTION_BUF), _INTERJECTION_CURSOR + 1)
                                _INTERJECTION_HAS_TYPED = True
                        elif seq in ('[D', 'OD'):  # Left
                            if not _INTERJECTION_BUF:
                                if cycle_viewed_session(-1):
                                    draw_session_panel()
                            else:
                                _INTERJECTION_CURSOR = max(0, _INTERJECTION_CURSOR - 1)
                                _INTERJECTION_HAS_TYPED = True
                        elif seq in ('[H', '[1~', 'OH', 'OH'):  # Home
                            _INTERJECTION_CURSOR = 0
                            _INTERJECTION_HAS_TYPED = True
                        elif seq in ('[F', '[4~', 'OF', 'OF'):  # End
                            _INTERJECTION_CURSOR = len(_INTERJECTION_BUF)
                            _INTERJECTION_HAS_TYPED = True
                        elif seq == '[3~':  # Forward Delete
                            if _INTERJECTION_CURSOR < len(_INTERJECTION_BUF):
                                _INTERJECTION_BUF = _INTERJECTION_BUF[:_INTERJECTION_CURSOR] + _INTERJECTION_BUF[_INTERJECTION_CURSOR+1:]
                                _INTERJECTION_HAS_TYPED = True
                        elif seq in ('[2~', '[5~', '[6~'):  # Insert, PgUp, PgDn
                            pass  # No-op
                        continue
                    else:
                        continue
                if ch in ('\n', '\r'):
                    result = _INTERJECTION_BUF.strip()
                    if not result:
                        _INTERJECTION_BUF = ""
                        _INTERJECTION_CURSOR = 0
                        _INTERJECTION_HAS_TYPED = False
                        _draw_interjection_footer()
                        return None
                    _INTERJECTION_HISTORY.append(result)
                    if len(_INTERJECTION_HISTORY) > 100:
                        _INTERJECTION_HISTORY[:] = _INTERJECTION_HISTORY[-100:]
                    _INTERJECTION_BUF = ""
                    _INTERJECTION_CURSOR = 0
                    _INTERJECTION_RESULT = result
                    return result
                elif ord(ch) == 3:  # Ctrl-C
                    return request_agent_cancel("Agent stopped by Ctrl-C")
                elif ord(ch) == 16:  # Ctrl-P — pause/resume the swarm
                    # Non-destructive: running commands finish; agents hold
                    # between steps; the operator can then steer via /interject
                    # or type a message to the captain agent.
                    toggle_agent_pause()
                elif ord(ch) == 18:  # Ctrl-R — resume the swarm
                    # Explicit resume pair for Ctrl-P: \x12 must always work
                    # as "continue" even when the pause was set elsewhere.
                    # When an Escape stopped the session first, Ctrl+R also
                    # resumes the stopped subagents — they continue from
                    # their saved work log, and whatever the operator typed
                    # rides along as steering context (user report 2026-12).
                    _resume_note = _INTERJECTION_BUF.strip() or None
                    _resumed = resume_stopped_subagents(_resume_note)
                    if agent_pause_requested():
                        clear_agent_pause()
                        viz.status("SWARM RESUMED (Ctrl+R) — subagents and AI loop continue", "success")
                    elif _resumed:
                        viz.status("SWARM RESUMED (Ctrl+R) — stopped subagent(s) "
                                   + ", ".join(_resumed) + " continue where they left off", "success")
                    else:
                        clear_agent_cancel()
                        viz.status("SWARM RESUMED (Ctrl+R) — nothing was stopped", "info")
                elif ord(ch) == 1:  # Ctrl-A = Home
                    _INTERJECTION_CURSOR = 0
                    _INTERJECTION_HAS_TYPED = True
                elif ord(ch) == 5:  # Ctrl-E = End
                    _INTERJECTION_CURSOR = len(_INTERJECTION_BUF)
                    _INTERJECTION_HAS_TYPED = True
                elif ord(ch) == 4:  # Ctrl-D = Forward Delete
                    if _INTERJECTION_CURSOR < len(_INTERJECTION_BUF):
                        _INTERJECTION_BUF = _INTERJECTION_BUF[:_INTERJECTION_CURSOR] + _INTERJECTION_BUF[_INTERJECTION_CURSOR+1:]
                        _INTERJECTION_HAS_TYPED = True
                elif ord(ch) == 11:  # Ctrl-K = Kill to end of line
                    _INTERJECTION_BUF = _INTERJECTION_BUF[:_INTERJECTION_CURSOR]
                    _INTERJECTION_HAS_TYPED = True
                elif ord(ch) == 21:  # Ctrl-U = Kill to beginning of line
                    _INTERJECTION_BUF = _INTERJECTION_BUF[_INTERJECTION_CURSOR:]
                    _INTERJECTION_CURSOR = 0
                    _INTERJECTION_HAS_TYPED = True
                elif ord(ch) == 23:  # Ctrl-W = Delete word backward
                    pre = _INTERJECTION_BUF[:_INTERJECTION_CURSOR].rstrip()
                    word_end = len(pre)
                    word_start = word_end
                    while word_start > 0 and pre[word_start-1] != ' ':
                        word_start -= 1
                    _INTERJECTION_BUF = pre[:word_start] + _INTERJECTION_BUF[_INTERJECTION_CURSOR:]
                    _INTERJECTION_CURSOR = word_start
                    _INTERJECTION_HAS_TYPED = True
                elif ord(ch) == 12:  # Ctrl-L = Clear screen
                    _INTERJECTION_HAS_TYPED = True
                elif ord(ch) == 9:  # Tab - ignore
                    pass
                elif ch in ('\x7f', '\b'):
                    if _INTERJECTION_CURSOR > 0:
                        _INTERJECTION_BUF = _INTERJECTION_BUF[:_INTERJECTION_CURSOR - 1] + _INTERJECTION_BUF[_INTERJECTION_CURSOR:]
                        _INTERJECTION_CURSOR -= 1
                elif ord(ch) == 27:
                    _INTERJECTION_ESCAPE = True
                    _INTERJECTION_ESCAPE_BUF = ""
                    _INTERJECTION_ESC_AT = time.monotonic()
                elif ord(ch) >= 32:
                    _INTERJECTION_BUF = _INTERJECTION_BUF[:_INTERJECTION_CURSOR] + ch + _INTERJECTION_BUF[_INTERJECTION_CURSOR:]
                    _INTERJECTION_CURSOR += 1
                    _INTERJECTION_HAS_TYPED = True
            # A bare Escape at the END of a mixed chunk ("text\x1b"):
            # give a possible sequence tail ("\x1b[A") 50ms to complete
            # and hand the tail bytes to a fresh poll pass; when none
            # arrives, park in the deferred state — the resolver at the
            # top settles it once the window expires (never cancel on a
            # 50ms guess: split arrows over SSH look exactly like this).
            if _INTERJECTION_ESCAPE and not _INTERJECTION_ESCAPE_BUF:
                r, _, _ = select.select([fd], [], [], 0.05)
                if r:
                    return _interjection_poll()
                _INTERJECTION_ESC_AT = time.monotonic()
                return None
        if _INTERJECTION_HAS_TYPED:
            _draw_interjection_footer()
    except Exception:
        pass
    return None

def _draw_interjection_footer():
    """Draw the interjection input footer (flash-free: write-then-clear-to-end)."""
    with stdout_lock:
        _render_footer()

# ── ANSI Helpers ─────────────────────────────────────────────

def rl_prompt(text):
    """Wrap ANSI escapes in readline \x01/\x02 markers so cursor tracking works."""
    return re.sub(r'(\x1b\[[0-9;?]*[a-zA-Z])', '\x01\\1\x02', text)

# ── Session browsing (Feature 1: Left/Right arrows) ─────────────────
# While swarms run, Left/Right arrows cycle the viewed session through the
# main agent session and every active subagent session. The status bar
# shows which session is being viewed plus its recent output/context; the
# main agent view keeps the normal status. /interject without an id sends
# to the viewed session (Feature 2).

_VIEWED_SESSION = "main"

# Per-subagent color palette for session browsing — each subagent tab gets
# a distinct color so the operator can tell them apart at a glance when
# cycling with Left/Right. Uses 256-color codes for a wide safe palette.
_SUBAGENT_COLOR_PALETTE = [
    "\x1b[38;5;81m",   # bright cyan
    "\x1b[38;5;213m",  # pink
    "\x1b[38;5;114m",  # green
    "\x1b[38;5;221m",  # yellow
    "\x1b[38;5;177m",  # purple
    "\x1b[38;5;87m",   # teal
    "\x1b[38;5;210m",  # salmon
    "\x1b[38;5;149m",  # olive-green
    "\x1b[38;5;183m",  # light purple
    "\x1b[38;5;80m",   # sea green
    "\x1b[38;5;216m",  # peach
    "\x1b[38;5;117m",  # sky blue
]
# Human-readable names, index-paired with the palette — shown in the
# panel header ("═══ SUBAGENT sa_3 (cyan) ═══") so the color is also
# readable in logs/scrollback where the ANSI code itself is invisible.
_SUBAGENT_COLOR_NAMES = [
    "cyan", "pink", "green", "yellow", "purple", "teal",
    "salmon", "olive", "violet", "sea green", "peach", "sky blue",
]

def subagent_color(sid):
    """Return a distinct ANSI color for a subagent id. Colors are assigned
    by index in the viewable-sessions list so cycling order matches color
    order. Main agent gets the theme accent (stable reference point)."""
    if sid == "main":
        return T().get("accent", "")
    try:
        sessions = viewable_sessions()
        idx = sessions.index(sid) - 1  # -1 because "main" is at index 0
        if idx >= 0:
            return _SUBAGENT_COLOR_PALETTE[idx % len(_SUBAGENT_COLOR_PALETTE)]
    except Exception:
        pass
    return T().get("accent", "")

def subagent_color_name(sid):
    """Name of the color subagent_color() assigns to `sid` ("" for main)."""
    if sid == "main":
        return ""
    try:
        sessions = viewable_sessions()
        idx = sessions.index(sid) - 1
        if idx >= 0:
            return _SUBAGENT_COLOR_NAMES[idx % len(_SUBAGENT_COLOR_NAMES)]
    except Exception:
        pass
    return ""

def viewable_sessions():
    """The session ring: main agent first, then every REGISTERED subagent
    (running AND finished). Finished panels stay in the ring until the
    1h reaper drops them — the operator keeps watching a completed agent's
    result (tmux-tab semantics) and Left/Right can still move past it.
    Sticky-view contract (user report 2026-12): the view must never snap
    back to main just because the viewed agent finished."""
    sessions = ["main"]
    try:
        with _subagent_lock:
            items = list(_SUBAGENTS.items())
    except Exception:
        items = []
    for sid, sa in items:
        try:
            sessions.append(sid)
        except Exception:
            continue
    return sessions

def viewed_session():
    """The session currently being viewed ("main" or a subagent id).

    STICKY (user report 2026-12: "when the agents do something it
    switched back to main agent view"): the view survives the agent
    finishing/posting output — only the operator's Left/Right changes it.
    Falls back to "main" solely when the viewed session is truly gone
    from the registry (reaped), so the panel never dangles on a session
    that no longer exists."""
    global _VIEWED_SESSION
    if _VIEWED_SESSION != "main":
        try:
            with _subagent_lock:
                present = _VIEWED_SESSION in _SUBAGENTS
        except Exception:
            present = False
        if not present:
            _VIEWED_SESSION = "main"
    return _VIEWED_SESSION

def cycle_viewed_session(direction=1):
    """Left/Right handler: cycle main agent + registered subagent sessions.

    NO WRAP (user report 2026-12: "just go all the way left with cursor"):
    Left stops at tab 1 (main), Right stops at the last tab — getting back
    to MAIN is pressing Left repeatedly. Returns the new viewed session
    id, or None when there is nothing to browse (lone session) or the
    edge clamped the move (no redraw on a no-op)."""
    global _VIEWED_SESSION
    sessions = viewable_sessions()
    if len(sessions) < 2:
        return None
    try:
        idx = sessions.index(viewed_session())
    except ValueError:
        idx = 0
    new_idx = idx + (1 if direction > 0 else -1)
    new_idx = max(0, min(len(sessions) - 1, new_idx))
    if new_idx == idx:
        return None  # clamped at the edge — stay, no panel redraw
    _VIEWED_SESSION = sessions[new_idx]
    return _VIEWED_SESSION

def viewed_session_snippet(max_len=60):
    """Recent output/context of the viewed subagent for the status area
    (step counter + last assistant text or last command). Empty for the
    main agent — its view keeps the normal status bar."""
    sid = viewed_session()
    if sid == "main":
        return ""
    try:
        with _subagent_lock:
            sa = _SUBAGENTS.get(sid)
    except Exception:
        sa = None
    if sa is None:
        return ""
    bits = []
    try:
        bits.append(f"step {getattr(sa, '_step', 0)}/{getattr(sa, 'max_steps', '?')}")
    except Exception:
        pass
    last = ""
    try:
        for m in reversed(list(getattr(sa, "_history", None) or [])):
            if isinstance(m, dict) and m.get("role") == "assistant" and m.get("content"):
                last = " ".join(str(m["content"]).split())
                break
    except Exception:
        last = ""
    if not last:
        last = str(getattr(sa, "_last_cmd_snippet", "") or "")
    if getattr(sa, "done", False):
        last = str(getattr(sa, "result", None) or getattr(sa, "error", None) or "done")
        last = " ".join(last.split())
    if last:
        bits.append(last[:max_len])
    return " · ".join(bits)

# ── Full-panel session switch (tmux-style) ───────────────────
# Left/Right does not just tag the status bar: the whole terminal is
# cleared and redrawn as the viewed session's context, colored with that
# session's subagent_color (header, output text and prompt line all share
# it). Getting back to MAIN = Left all the way to tab 1 (no wrap); Escape
# never changes the view (it only cancels the running agent).

def _session_panel_lines(sid, rows, cols):
    """Build the viewport lines for the full session panel of `sid`."""
    t = T()
    color = subagent_color(sid)
    try:
        rows = max(6, int(rows))
        cols = max(20, int(cols))
    except Exception:
        rows, cols = 24, 80
    width = min(cols, 78)
    bar = "═" * width
    # Which agent this panel displays + its tab position, e.g.
    # "Agent: MAIN · 1/5" or "Agent: SUBAGENT sa_3 (cyan) · 2/5" — the
    # operator must always see WHO is on screen while flipping tabs
    # (user report 2026-12: "it should show what agent it's displaying").
    _sessions = viewable_sessions()
    try:
        _pos = _sessions.index(sid) + 1
    except ValueError:
        _pos = 0
    _total = len(_sessions)
    if sid == "main":
        head = f"═══ Agent: MAIN · {_pos}/{_total} ═══"
    else:
        _cname = subagent_color_name(sid)
        head = (f"═══ Agent: SUBAGENT {sid}"
                + (f" ({_cname})" if _cname else "")
                + f" · {_pos}/{_total} ═══")
    body = []
    if sid == "main":
        # Main view: the normal conversation history.
        hist = _MAIN_HISTORY_REF if _MAIN_HISTORY_REF is not None else _FOOTER_HISTORY_REF
        msgs = [m for m in (hist or [])
                if isinstance(m, dict) and m.get("role") in ("user", "assistant")]
        for m in msgs[-8:]:
            tag = "You:" if m.get("role") == "user" else f"{Config.AGENT_NAME}:"
            text = " ".join(str(m.get("content") or "").split())
            if not text:
                continue
            body.append(f"{tag} {_vis_cap(text, max(10, cols - 6))}")
        # Bug 5: the main agent's latest turn metrics in the panel too.
        _mline = _last_metrics_line_for("main")
        if _mline:
            body.append(_mline)
        if not body:
            body.append("(no conversation yet)")
    else:
        try:
            with _subagent_lock:
                sa = _SUBAGENTS.get(sid)
        except Exception:
            sa = None
        if sa is None:
            body.append(f"Session {sid} has ended.")
        else:
            task = str(getattr(sa, "task", "") or "")
            body.append(f"Task: {_vis_cap(task, max(10, cols - 6))}")
            step = getattr(sa, "_step", 0)
            max_steps = getattr(sa, "max_steps", "?")
            if getattr(sa, "done", False):
                state = "ERROR" if getattr(sa, "error", None) else "DONE"
            else:
                state = "RUNNING"
            body.append(f"Step: {step}/{max_steps} · {state}")
            last_cmd = str(getattr(sa, "_last_cmd_snippet", "") or "")
            if last_cmd:
                body.append(f"Last command: {_vis_cap(last_cmd, max(10, cols - 15))}")
            hist = list(getattr(sa, "_history", None) or [])
            last_asst = ""
            outputs = []
            for m in reversed(hist):
                if not isinstance(m, dict):
                    continue
                if not last_asst and m.get("role") == "assistant" and m.get("content"):
                    last_asst = " ".join(str(m["content"]).split())
                elif m.get("role") == "user" and m.get("content"):
                    txt = " ".join(str(m["content"]).split())
                    if txt.startswith(("[STEER", "[RESUME]", "[QUANTUM")):
                        continue
                    outputs.append(txt)
                if last_asst and len(outputs) >= 3:
                    break
            outputs.reverse()
            if outputs:
                body.append("── recent commands & output ──")
                for o in outputs:
                    body.extend(_wrap_line(f"» {o}", max(10, cols - 2))[:2])
            if last_asst:
                body.append("── last assistant message ──")
                body.extend(_wrap_line(last_asst, max(10, cols - 2))[:4])
                # Bug 5: the agent's latest token-speed/context metrics in
                # the summarized panel too (dim, like the live view).
                _mline = _last_metrics_line_for(sid)
                if _mline:
                    body.append(_mline)
            if getattr(sa, "done", False):
                fin = str(getattr(sa, "result", None) or getattr(sa, "error", None) or "done")
                body.append(f"Result: {_vis_cap(' '.join(fin.split()), max(10, cols - 8))}")
    # Budget: total printed lines must stay inside the scroll region so a
    # live stream can append below the panel without overwriting it.
    budget = max(1, rows - 9)
    lines = [f"{color}{bar}{RST}",
             f"{color}{head}{RST}",
             f"{color}{bar}{RST}"]
    for ln in body[:budget]:
        lines.append(f"{color}{ln}{RST}")
    lines.append("")
    lines.append(f"{t['dim']}[←/→] switch agent ({_pos}/{_total}){RST}")
    if sid == "main":
        lines.append(f"{color}▶{RST}")
    else:
        lines.append(f"{color}{sid} ▶{RST}")
    return lines

def draw_session_panel(sid=None):
    """Full-panel session switch (tmux-style window flip).

    Clears the whole terminal and redraws the viewport with the viewed
    session's output/context, in that session's assigned color. Called
    from the Left/Right handlers and on prompt entry while a subagent
    panel is being viewed (sticky). Degrades to plain stacked output when
    ANSI is unavailable."""
    global _LAST_RENDERED_FOOTER
    try:
        sid = sid or viewed_session()
        lines = _session_panel_lines(sid, _terminal_height(), _terminal_width())
        with stdout_lock:
            # A panel redraw wipes the terminal — no dangling stream line
            # survives it (stream-line protection state reset).
            _STREAM_LINE_OPEN["open"] = False
            _STREAM_LINE_OPEN["color"] = ""
            if ansi_enabled():
                sys.stdout.write("\x1b[2J\x1b[H")   # clear screen + home
            for ln in lines:
                sys.stdout.write(ln + "\n")
            sys.stdout.flush()
        # The clear wiped the footer line — force the next footer render.
        _LAST_RENDERED_FOOTER = None
        if _footer_reserved and ansi_enabled():
            with stdout_lock:
                try:
                    _render_footer(history=_MAIN_HISTORY_REF or _FOOTER_HISTORY_REF)
                except Exception:
                    pass
    except Exception:
        pass

def build_status_bar(spin_char=None, history=None, include_indicator=False):
    """Build the bottom status bar: Prism32 ◈ Ctx 42% ◈ $0.0042 ◈ SA:2 ◈ Q ◈ ▶"""
    t = T()
    parts = [f" {t['bright']}Prism32{RST}"]
    # Feature 1: which session the operator is browsing. The main agent
    # view keeps the normal status — only subagent views add the tag.
    # Each subagent gets a distinct color (subagent_color) so tabs are
    # visually distinguishable when cycling with Left/Right.
    _viewed = viewed_session()
    if _viewed != "main":
        _vc = subagent_color(_viewed)
        parts.append(f"{_vc}[Viewing: {_viewed}]{RST}")
    if Config.THINKING_EFFORT:
        parts.append(f"{t['dim']}{Config.THINKING_EFFORT}{RST}")
    ctx = context_pct(history) if history else 0
    if ctx > 0:
        ctx_color = t['err'] if ctx >= 90 else (t['warn'] if ctx >= 75 else t['dim'])
        parts.append(f"{ctx_color}Ctx {ctx}%{RST}")
    if agent_pause_requested():
        parts.append(f"{t['warn']}PAUSED{RST}")
    if _SESSION_COST > 0:
        cost_color = t['warn'] if _SESSION_COST >= 1.0 else t['dim']
        parts.append(f"{cost_color}${_SESSION_COST:.4f}{RST}")
    # Snapshot: other threads add/remove subagents while the footer
    # renders — iterating the live dict raises 'dictionary changed size'.
    sa_count = sum(1 for s in list(_SUBAGENTS.values()) if not s.done)
    if sa_count > 0:
        parts.append(f"{t['warn']}SA:{sa_count}{RST}")
    try:
        bg_count = sum(1 for j in list(_BG_JOBS.values()) if not j.done)
    except Exception:
        bg_count = 0
    if bg_count > 0:
        parts.append(f"{t['warn']}BG:{bg_count}{RST}")
    if _quantum.was_used():
        parts.append(f"{t['accent']}Q{RST}")
    # Feature 1: recent output/context of the viewed subagent in the status
    # area (clipped first by the width cap below — the [Viewing] tag must
    # survive, the snippet is a bonus). Snippet uses the subagent's color
    # so it visually matches the [Viewing: sa_N] tab tag.
    _snip = viewed_session_snippet()
    if _snip:
        _sc = subagent_color(_viewed) if _viewed != "main" else t['dim']
        parts.append(f"{_sc}⌬ {_snip}{RST}")
    if include_indicator:
        indicator = spin_char if spin_char is not None else f"{t['dim']}░{RST}"
        parts.append(f"{indicator}")
    sep = f"{t['dim']} |{RST} "
    bar = sep.join(parts)
    tw = _terminal_width()
    vis_len = len(strip_ansi(bar))
    if vis_len > tw - 2:
        result = ""
        vis_count = 0
        i = 0
        while i < len(bar) and vis_count < tw - 5:
            m = _RE_ANSI.match(bar, i)
            if m:
                result += m.group(0)
                i = m.end()
            else:
                result += bar[i]
                vis_count += 1
                i += 1
        result += "\u2026"
        return result
    return bar

def run_cancelable_blocking(fn, history=None, message="thinking", cancel_event=None):
    """Run a blocking foreground operation while Escape can stop waiting for it."""
    if threading.current_thread() is not threading.main_thread():
        return fn()
    if select is None or sys.platform == 'win32':
        return fn()

    clear_agent_cancel()
    if cancel_event is None:
        cancel_event = threading.Event()
    result_q = queue.Queue(maxsize=1)

    def _target():
        try:
            result_q.put((True, fn()))
        except BaseException as e:
            result_q.put((False, e))

    _interjection_start()
    # The whole region between start and the finally must be protected:
    # if Thread()/start() raised (thread exhaustion), the old layout
    # leaked the reader ACTIVE in cbreak forever — every later phase
    # just nested on the depth counter and the keyboard went dead
    # (silent keys, no arrows, no Escape).
    try:
        if _footer_reserved:
            _footer_animate_start(state=message, history=history)
        worker = threading.Thread(target=_target, daemon=True)
        worker.start()
        frame = 0
        last_draw = 0.0
        while worker.is_alive():
            inj = _interjection_poll()
            if inj is _INTERJECTION_CANCEL or agent_cancel_requested(cancel_event):
                request_agent_cancel(cancel_event=cancel_event)
                return AGENT_CANCELLED_RESPONSE
            # Don't cancel on typed interjection — only Escape/Ctrl-C should cancel.
            # If the user typed something, the interjection loop already stored
            # it in _INTERJECTION_RESULT. The caller will handle it after fn() completes.
            now = time.monotonic()
            if not _footer_reserved and now - last_draw >= 0.15:
                with stdout_lock:
                    t = T()
                    char = activity_vector(frame=frame, busy=True, history=history)
                    sys.stdout.write(f"\r{CLR_LINE} {t['dim']}{char} {message}...{RST}")
                    sys.stdout.flush()
                frame += 1
                last_draw = now
            time.sleep(0.03)
        try:
            ok, value = result_q.get_nowait()
        except queue.Empty:
            return AGENT_CANCELLED_RESPONSE
        if ok:
            return value
        raise value
    finally:
        _footer_animate_stop()
        _interjection_stop()

def ask_ai_cancelable(messages, history=None):
    cancel_event = threading.Event()
    return run_cancelable_blocking(
        lambda: ask_ai(messages, stream=False, cancel_event=cancel_event),
        history=history,
        cancel_event=cancel_event,
    )

# ── Box Drawing ──────────────────────────────────────────────

def _terminal_width():
    """Get current terminal width, with minimum."""
    try:
        return max(20, shutil.get_terminal_size().columns)
    except Exception:
        return 80

def _terminal_height():
    """Get current terminal height, with minimum."""
    try:
        return max(3, shutil.get_terminal_size().lines)
    except Exception:
        return 24

def _wrap_line(line, cw):
    """Word-wrap a single line to fit within cw columns, preserving ANSI codes."""
    visible = strip_ansi(line)
    if len(visible) <= cw:
        return [line]
    if cw < 4:
        return [line]

    chunks = []
    words = line.split(' ')
    current = ''
    for word in words:
        test = current + (' ' if current else '') + word
        if len(strip_ansi(test)) > cw:
            if current:
                chunks.append(current)
            # If single word is wider than cw, hard-split it
            if len(strip_ansi(word)) > cw:
                w = word
                while len(strip_ansi(w)) > cw:
                    chunks.append(w[:cw] + RST)
                    w = w[cw:]
                current = w
            else:
                current = word
        else:
            current = test
    if current:
        chunks.append(current)
    return chunks

def box(title, content, color_key="primary", width=None):
    t = T()
    c = t[color_key]
    sep_c = t.get('accent', c)
    # Adapt width to terminal size
    if width is None:
        tw = _terminal_width()
        width = max(20, min(tw - 2, 78))
    raw_lines = content.split('\n')
    iw = width - 2       # inner fill width for top/bottom/separator
    cw = width - 4       # content width
    # Whole box under stdout_lock (stream-line protection, live report
    # 2026-12-21): boxes are multi-line blocks — an unlocked box let
    # concurrent subagent output slice THROUGH the box borders mid-render.
    with stdout_lock:
        _close_open_stream_line()
        # Top border: rounded block corners
        top_fill = '▀' * iw
        print(f"{c}▛{top_fill}▜{RST}")
        # Title line with decorative prefix
        title_clean = strip_ansi(str(title))
        title_disp = f"▸ {title_clean}"
        if len(title_disp) > cw:
            title_disp = title_disp[:max(0, cw - 1)] + "…"
        pad = cw - len(title_disp)
        print(f"{c}▌{RST} {c}{BOLD}{title_disp}{RST}{' '*pad} {c}▐{RST}")
        # Inner separator in accent color
        print(f"{c}▌{RST}{sep_c}{'─'*iw}{RST}{c}▐{RST}")
        # Content lines
        for raw_line in raw_lines:
            wrapped = _wrap_line(raw_line, cw)
            for chunk in wrapped:
                vis = len(strip_ansi(chunk))
                pad = cw - vis
                if pad < 0:
                    chunk = chunk[:cw]
                    pad = 0
                print(f"{c}▌{RST} {chunk}{' '*pad} {c}▐{RST}")
        # Bottom border
        bot_fill = '▄' * iw
        print(f"{c}▙{bot_fill}▟{RST}")

def progress_bar(current, total, label="", width=40, color_key="primary"):
    if not sys.stdout.isatty():
        return
    t = T()
    c = t[color_key]
    filled = int(width * current / total) if total > 0 else 0
    bar = '#' * filled + '-' * (width - filled)
    pct = int(100 * current / total) if total > 0 else 0
    print("\r {c}[{bar}] {pct:3d}% {label}{RST}", end='', flush=True)

def step_header(step, total, goal_text):
    t = T()
    w = max(30, _terminal_width() - 4)
    safe_goal = strip_ansi(goal_text)
    goal_trunc = safe_goal[:max(20, w - 20)]
    print(f"\n{t['primary']}{'─'*w}{RST}")
    print(f" {t['bright']}[{step}/{total}]{RST}  {t['dim']}{goal_trunc}{RST}")
    print(f"{t['primary']}{'─'*w}{RST}")

# ── Spinner ──────────────────────────────────────────────────

def spinner(label="processing", timeout=8):
    if not sys.stdout.isatty():
        return
    t = T()
    frames = ["|", "/", "-", "\\"]
    start = time.time()
    i = 0
    while time.time() - start < timeout:
        sys.stdout.write(f"\r {t['glow']}{frames[i % len(frames)]} {label}...{RST}")
        sys.stdout.flush()
        time.sleep(0.1)
        i += 1
    sys.stdout.write(f"\r{' '*50}\r")

# ── Session Management ──────────────────────────────────────────

def ensure_session_dir():
    """Create session directory if it doesn't exist."""
    os.makedirs(Config.SESSION_DIR, exist_ok=True)

def get_session_path(session_id):
    """Get the file path for a session. Session ids are sanitized to a
    single path component — ../, separators, and absolute paths are
    rejected so /load and /delete cannot escape the sessions dir."""
    sid = str(session_id or "").strip()
    if not sid or sid.startswith('.') or '/' in sid or '\\' in sid or '..' in sid:
        raise ValueError(f"Invalid session id: {session_id!r}")
    return os.path.join(Config.SESSION_DIR, f"{sid}.json")

def generate_session_id(name=None):
    """Generate a unique session ID."""
    if name:
        clean_name = "".join(c if c.isalnum() or c in ('-', '_') else '_' for c in name)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        # Uniqueness suffix (bugsweep A11): two '/save work' within the same
        # second silently overwrote each other — the unnamed branch already
        # had this guard, the named one didn't.
        import hashlib
        random_hash = hashlib.sha256(str(time.time()).encode()).hexdigest()[:6]
        return f"{clean_name}_{timestamp}_{random_hash}"
    else:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        import hashlib
        random_hash = hashlib.sha256(str(time.time()).encode()).hexdigest()[:6]
        return f"session_{timestamp}_{random_hash}"

def _extract_title(history, metadata=None):
    """Derive a human-readable title from session history."""
    if metadata and metadata.get("type") == "goal":
        goal = metadata.get("goal", "")
        if goal:
            return goal[:60]
    for msg in history:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content", "")
        if isinstance(content, list):
            content = ' '.join(str(p.get('text', '')) if isinstance(p, dict) else str(p) for p in content)
        elif not isinstance(content, str):
            content = str(content)
        role = msg.get("role", "")
        if role == "user" and content.startswith("GOAL:"):
            return content[5:65].strip().replace('\n', ' ')
        if role == "user" and not content.startswith("You are in") and len(content) > 10:
            # Harness-generated command results are not human titles
            # (bugsweep A13: '/sessions' showed raw 'Executed: ls -la…').
            if content.startswith(("Executed:", "GOAL:", "[")):
                continue
            return content[:60].replace('\n', ' ')
    return "untitled"

def save_session(session_id, history, cmd_log, metadata=None):
    """Save session to file."""
    ensure_session_dir()
    title = _extract_title(history, metadata)
    session_data = {
        "id": session_id,
        "title": title,
        "timestamp": datetime.now().isoformat(),
        "model": Config.MODEL,
        "api_base": Config.API_BASE,
        "theme": Config.THEME,
        "metadata": metadata or {},
        # stats before history/cmd_log: _quick_scan_session only reads the
        # first bytes of the file — big histories pushed counts out of the
        # window and /sessions showed "0 msgs | 0 cmds".
        "stats": {
            "messages": len(history),
            "commands": len(cmd_log)
        },
        # Per-turn metrics (tokens, elapsed, tok/s, ctx) so resumed sessions
        # keep the speed history (user request 2026-12).
        "turn_metrics": list(_TURN_METRICS_LOG),
        # Agent working directory (/cwd set) — restored on session resume
        # so the agent continues where it left off.
        "cwd": os.getcwd(),
        "history": history,
        "cmd_log": cmd_log,
    }
    try:
        path = get_session_path(session_id)
    except ValueError:
        path = get_session_path(generate_session_id())
    _atomic_write(path, lambda f: json.dump(session_data, f, indent=2))
    return path

def load_session(session_id):
    """Load session from file."""
    try:
        path = get_session_path(session_id)
    except ValueError:
        return None
    if not os.path.exists(path):
        return None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None

def _quick_scan_session(path, sid):
    '''Read metadata from a session file without full JSON parse.
    Reads first 4KB which covers the header fields (id, title, timestamp, model, stats).'''
    try:
        with open(path, 'r', encoding='utf-8') as f:
            chunk = f.read(8192)
        import re as _re
        def _grab(key, fallback=sid):
            m = _re.search(r'\"' + key + r'\":\s*\"([^\"]+)\"', chunk)
            return m.group(1) if m else fallback
        def _grab_int(key, fallback=0):
            m = _re.search(r'\"' + key + r'\":\s*(\d+)', chunk)
            return int(m.group(1)) if m else fallback
        return {
            "id": sid,
            "title": _grab("title"),
            "timestamp": _grab("timestamp", "unknown"),
            "model": _grab("model", "unknown"),
            "messages": _grab_int("messages"),
            "commands": _grab_int("commands"),
        }
    except Exception:
        return None

def list_sessions():
    '''List all saved sessions (fast -- header-only scan).'''
    ensure_session_dir()
    sessions = []
    for filename in os.listdir(Config.SESSION_DIR):
        if filename.endswith('.json'):
            sid = filename[:-5]
            path = os.path.join(Config.SESSION_DIR, filename)
            data = _quick_scan_session(path, sid)
            if data:
                sessions.append(data)
    sessions.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
    return sessions

def delete_session(session_id):
    """Delete a session file."""
    try:
        path = get_session_path(session_id)
    except ValueError:
        return False
    if os.path.exists(path):
        os.remove(path)
        return True
    return False

def get_session_stats(session_data):
    """Calculate session statistics."""
    if not session_data:
        return {}
    history = session_data.get("history", [])
    cmd_log = session_data.get("cmd_log", [])
    user_msgs = sum(1 for m in history if isinstance(m, dict) and m.get("role") == "user")
    assistant_msgs = sum(1 for m in history if isinstance(m, dict) and m.get("role") == "assistant")
    cmd_types = {}
    for entry in cmd_log:
        if isinstance(entry, (list, tuple)) and len(entry) >= 2:
            cmd_type = entry[0]
            cmd_types[cmd_type] = cmd_types.get(cmd_type, 0) + 1
    return {
        "total_messages": len(history),
        "user_messages": user_msgs,
        "assistant_messages": assistant_msgs,
        "total_commands": len(cmd_log),
        "command_types": cmd_types,
        "created": session_data.get("timestamp"),
        "model": session_data.get("model")
    }

# ── Visual Feedback ────────────────────────────────────────────

_RE_CTRL_STRIP = re.compile(r'[\x00-\x08\x0b-\x1f\x7f]')

def _sanitize_chat_line(s):
    """One chat line safe to print mid-turn: ANSI sequences and raw
    control/ESC bytes removed, so command output can never move the
    cursor or break scroll-region alignment."""
    return _RE_CTRL_STRIP.sub('', strip_ansi(s or ""))

def _cmd_action_tag(cmd):
    """Classify an execute-block command for the pretty action line.
    Returns (icon, subject): icon is None for read-only commands;
    subject is the file/path the command mutates (or a short label)
    so code changes are instantly visible in the chat."""
    if not cmd:
        return None, ""
    c = cmd.strip()
    low = c.lower()
    try:
        toks = shlex.split(c)
    except ValueError:
        toks = c.split()

    def _nonswitch(seq):
        return [a for a in seq if not a.startswith('-')]

    if re.search(r'\bgit\b[^;|&]*\bcommit\b', low):
        return "\u270f", "git commit"
    if re.search(r'(^|[;&|\s])patch\s', low):
        return "\u270f", "patch"
    if re.search(r'\bsed\s+(-[a-z]*i[a-z]*\s+|--in-place\S*\s+)', low):
        for a in reversed(_nonswitch(toks)):
            if a not in ("sed",) and "s/" not in a:
                return "\u270f", a
        return "\u270f", "sed edit"
    if re.search(r'(^|[;&|\s])tee\s', low):
        for a in toks[1:]:
            if not a.startswith('-'):
                return "\u270f", a
    for verb in ('mv', 'cp'):
        if re.search(r'(^|[;&|\s])' + verb + r'\s', low):
            ns = _nonswitch(toks)
            if len(ns) >= 2:
                return "\u270f", ns[-1]
    if re.search(r'(^|[;&|\s])rm\s', low):
        for a in toks[1:]:
            if not a.startswith('-'):
                return "\u270f", a
    m = re.search(r'(?<![0-9<>])>>?\s*([^\s;|&]+)', c)
    if m:
        return "\u270f", m.group(1)
    m = re.search(r"open\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"][wa+]", c)
    if m and re.search(r'\bpython[23]?\s+(-c|-m)\b', low):
        return "\u270f", m.group(1)
    return None, ""

class ToolVisualizer:
    def __init__(self):
        self.thinking_chars = ["⣾", "⣽", "⣻", "⢿", "⡿", "⣟", "⣯", "⣷"]
        self.thinking_idx = 0

    @property
    def t(self):
        return T()

    def thinking(self, message="thinking"):
        char = self.thinking_chars[self.thinking_idx % len(self.thinking_chars)]
        self.thinking_idx += 1
        sys.stdout.write(f"\r {self.t['dim']}{char} {message}...{RST}{CLR_LINE}")
        sys.stdout.flush()

    def tool_call(self, tool_name, args=""):
        """Pretty one-line action panel: left rail + gear/edit mark,
        then the command in bright (distinct from primary-colored prose).
        Commands that mutate files get the ✏ mark and their target
        path promoted to accent color."""
        t = self.t
        flat = " ".join((args or "").split())
        args_preview = _vis_cap(_sanitize_chat_line(flat), 70)
        icon, subject = _cmd_action_tag(flat)
        with stdout_lock:
            _close_open_stream_line()
            if icon:
                subj = _vis_cap(subject, 40)
                print(f" {t['accent']}▌{RST} {t['accent']}{icon}{RST} "
                      f"{t['accent']}{subj}{RST}  {t['bright']}{args_preview}{RST}")
            else:
                print(f" {t['accent']}▌{RST} {t['accent']}\u2699{RST} "
                      f"{t['dim']}{tool_name}{RST}  {t['bright']}{args_preview}{RST}")

    def tool_result(self, success=True, preview=""):
        """One-line result: ✓ in theme ok / ✗ in theme err; preview dim on
        success, first error line in err color on failure. Control chars
        are neutralized and width capped so raw command output can never
        break scroll-region alignment."""
        t = self.t
        prev = _sanitize_chat_line((preview or "").split("\n", 1)[0]).strip()
        prev_line = _vis_cap(prev, 72)
        with stdout_lock:
            _close_open_stream_line()
            if success:
                print(f"   {t.get('ok', t['bright'])}\u2713{RST} {t['dim']}{prev_line}{RST}")
            else:
                print(f"   {t['err']}\u2717{RST} {t['err']}{prev_line}{RST}")
    
    def thinking_start(self):
        self.thinking_idx = 0
    
    def thinking_stop(self):
        sys.stdout.write("\r" + " " * 60 + "\r")
        sys.stdout.flush()

    def progress(self, current, total, label=""):
        t = self.t
        pct = int(current / total * 100) if total > 0 else 0
        bar_len = 20
        filled = int(bar_len * current / total) if total > 0 else 0
        bar = "\u2588" * filled + "\u2591" * (bar_len - filled)
        print(f"\n {t['primary']}[{bar}] {pct}% {label}{RST}")

    def status(self, message, msg_type="info"):
        t = self.t
        icons = {
            "info": f"{t['primary']}\u2139{RST}",
            "success": f"{t['bright']}\u2713{RST}",
            "warning": f"{t['warn']}\u26a0{RST}",
            "error": f"{t['err']}\u2717{RST}",
            "thinking": f"{t['dim']}\U0001f4ad{RST}",
            "tool": f"{t['accent']}\U0001f527{RST}",
            "save": f"{t['primary']}\U0001f4be{RST}",
            "load": f"{t['primary']}\U0001f4c2{RST}"
        }
        icon = icons.get(msg_type, icons["info"])
        # stdout_lock (an RLock): concurrent subagent/monitor threads call
        # status() — without it their lines interleave mid-print.
        with stdout_lock:
            _close_open_stream_line()
            print(f" {icon} {message}")

# ── Animated Spinner Thread ─────────────────────────────────

# State for inline bottom-bar spinner
_BOTTOM_BAR_SPINNER_STATE = {
    "enabled": False,
    "history": None,
}

def set_bottom_bar_spinner(history):
    """Enable inline bottom-bar spinner for the next blocking operation."""
    _BOTTOM_BAR_SPINNER_STATE["enabled"] = True
    _BOTTOM_BAR_SPINNER_STATE["history"] = history

def clear_bottom_bar_spinner():
    _BOTTOM_BAR_SPINNER_STATE["enabled"] = False
    _BOTTOM_BAR_SPINNER_STATE["history"] = None

class SpinnerThread(threading.Thread):
    """Background thread that animates a spinner in the persistent footer."""
    def __init__(self, message="processing"):
        super().__init__(daemon=True)
        self.message = message
        self._done = threading.Event()

    def run(self):
        global _FOOTER_FRAME
        i = 0
        inline = _BOTTOM_BAR_SPINNER_STATE["enabled"]

        while not self._done.is_set():
            with stdout_lock:
                if inline:
                    history = _BOTTOM_BAR_SPINNER_STATE["history"]
                    _FOOTER_FRAME = i
                    _render_footer(state=self.message, history=history, busy=True)
                    i += 1
                else:
                    t = T()
                    char = activity_vector(frame=i, busy=True)
                    sys.stdout.write(f"\r{CLR_LINE} {t['dim']}{char} {self.message}...{RST}")
                    sys.stdout.flush()
                    i += 1

            self._done.wait(0.15)
    def stop(self):
        self._done.set()
        self.join(timeout=2)
        with stdout_lock:
            if _BOTTOM_BAR_SPINNER_STATE["enabled"]:
                history = _BOTTOM_BAR_SPINNER_STATE["history"]
                _render_footer(history=history)
            else:
                sys.stdout.write("\r" + " " * 75 + "\r")
                sys.stdout.flush()
            clear_bottom_bar_spinner()
    
viz = ToolVisualizer()
# ── Debug / Logging ──────────────────────────────────────────────

LOG_FILE = os.path.join(_PRISM32_HOME, "debug.log")

def debug_log(message, level="INFO"):
    """Write debug message to log file."""
    if not Config.DEBUG and level not in ("ERROR", "WARN"):
        return
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG_FILE, 'a', encoding='utf-8') as f:
        f.write(f"[{timestamp}] [{level}] {message}\n")

def debug_enable():
    """Enable debug logging."""
    Config.DEBUG = True
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    viz.status("Debug logging enabled: " + LOG_FILE, "info")

def debug_disable():
    """Disable debug logging."""
    Config.DEBUG = False
    viz.status("Debug logging disabled", "info")

# ── Status Panel ─────────────────────────────────────────────────

def panel(items, title="STATUS", color="primary"):
    """Display a multi-line status panel."""
    t = T()
    tc = t.get(color, t["primary"])
    td = t["dim"]
    
    # Calculate width
    max_len = max(len(str(item)) for item in items) if items else 20
    w = min(max_len + 6, 80)
    
    print(f"\n {tc}+{'─' * (w - 2)}+{RST}")
    print(f" {tc}|{RST} {t['bright']}{title.center(w - 4)}{RST} {tc}|{RST}")
    print(f" {tc}|{td}{'─' * (w - 4)}{RST}{tc}|{RST}")
    for item in items:
        s = str(item)
        print(f" {tc}|{RST} {s:<{w-4}} {tc}|{RST}")
    print(f" {tc}+{'─' * (w - 2)}+{RST}")

def header(text, char="=", width=62):
    """Display a section header."""
    t = T()
    print(f"\n {t['bright']}{char * width}{RST}")
    print(f" {t['bright']} {text}{RST}")
    print(f" {t['dim']}{char * width}{RST}")

def divider(char="─", width=60):
    """Display a thin divider line."""
    t = T()
    print(f" {t['dim']}{char * width}{RST}")

def kv_table(data, indent=1):
    """Display key-value data as a formatted table."""
    t = T()
    pad = " " * indent
    max_key = max(len(str(k)) for k in data.keys()) if data else 10
    for key, val in data.items():
        print(f"{pad}{t['bright']}{str(key).upper():<{max_key+2}}{RST} {val}")

# ── Session Commands ────────────────────────────────────────────

def cmd_session_save(session_id, history, cmd_log, name=None):
    t = T()
    if session_id:
        session_id = "".join(c if c.isalnum() or c in ('-', '_') else '_' for c in session_id)
    else:
        session_id = generate_session_id(name)
    path = save_session(session_id, history, cmd_log)
    viz.status(f"Session saved: {session_id}", "save")
    print(f"   {t['dim']}{path}{RST}")
    return session_id

def save_current_session(history, cmd_log):
    """Silently save current session state without showing status.

    Empty sessions (history holds nothing but the system prompt) are
    NOT saved — every REPL start + /quit or stray slash command used to
    mint a ~15KB auto_*.json file with zero messages (user request
    2026-11: "only save sessions where you do things")."""
    global _CURRENT_SESSION_ID
    if not any(isinstance(m, dict) and m.get("role") != "system"
               for m in (history or [])):
        return
    if not _CURRENT_SESSION_ID:
        _CURRENT_SESSION_ID = generate_session_id("auto")
    try:
        save_session(_CURRENT_SESSION_ID, history, cmd_log)
    except Exception:
        pass

def _session_autosave_loop():
    """Timed session saver — consumes Config.AUTO_SAVE_INTERVAL (>=10s).
    /autosave <sec> set the value for years, but nothing ever read it:
    the command printed success while timed saving did not exist."""
    last = time.time()
    while True:
        time.sleep(2)
        try:
            interval = Config.AUTO_SAVE_INTERVAL or 0
            if interval < 10:
                last = time.time()
                continue
            if time.time() - last < interval:
                continue
            last = time.time()
            hist = getattr(_PluginHooks, '_history', None)
            if hist and any(m.get("role") != "system" for m in hist):
                save_current_session(hist, list(_MAIN_CMD_LOG))
        except Exception:
            pass

def cmd_session_load(session_id):
    t = T()
    session_data = load_session(session_id)
    if not session_data:
        # Distinguish corrupt from missing — "not found" for a truncated
        # file sent users hunting for a typo while their data sat on disk.
        _path = None
        try:
            _path = get_session_path(session_id)
        except ValueError:
            pass
        if _path and os.path.exists(_path):
            viz.status(f"Session file corrupt: {_path} (quarantine it or restore from backup)", "error")
        else:
            viz.status(f"Session not found: {session_id}", "error")
        return None, None
    history = session_data.get("history", [])
    cmd_log = session_data.get("cmd_log", [])
    # Restore the agent working directory (/cwd set) so the session
    # continues in the directory it was left in.
    _scwd = session_data.get("cwd")
    if _scwd and isinstance(_scwd, str) and os.path.isdir(_scwd):
        try:
            os.chdir(_scwd)
            viz.status(f"CWD restored: {_scwd}", "load")
        except OSError:
            pass
    # Restore the per-turn metrics history (Bug 5) so the resumed session
    # keeps its token-speed context.
    _tm = session_data.get("turn_metrics")
    if isinstance(_tm, list) and _tm:
        with _turn_metrics_lock:
            _TURN_METRICS_LOG[:] = [e for e in _tm if isinstance(e, dict)][-500:]
    stats = get_session_stats(session_data)
    viz.status(f"Loaded session: {session_id}", "load")
    print(f"   {t['dim']}Messages: {stats.get('total_messages', 0)}, Commands: {stats.get('total_commands', 0)}{RST}")
    return history, cmd_log

def replay_session(history):
    """Re-render saved session history so /resume feels like the session never closed."""
    t = T()
    # Session files are user-editable: a non-dict element used to crash the
    # whole REPL from /load and /resume (bugsweep A6) — guard like every
    # sibling function already does.
    history = [m for m in (history or []) if isinstance(m, dict)]
    non_sys = [m for m in history if m.get("role") != "system"]
    if not non_sys:
        return
    w = min(62, _terminal_width() - 2)
    print(f"\n {t['dim']}{'─' * w}{RST}")
    print(f" {t['bright']}SESSION REPLAY{RST}  {t['dim']}({len(non_sys)} messages){RST}")
    print(f" {t['dim']}{'─' * w}{RST}")
    for i, msg in enumerate(history):
        role = msg.get("role", "")
        content = msg.get("content", "") or ""
        if role == "system":
            continue
        if isinstance(content, list):
            content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
        if not content.strip():
            continue
        if role == "user":
            if content.startswith("Executed:"):
                continue
            print(f" {t['primary']}You:{RST} {content}\n")
        elif role == "assistant":
            commands = extract_blocks(content, 'execute')
            asks = extract_blocks(content, 'ask')
            clean = clean_response(content)
            if commands:
                if clean:
                    box("AI ANALYSIS", clean, "accent")
                for c in commands:
                    c = c.strip()
                    viz.tool_call("execute", c)
                    result = ""
                    if i + 1 < len(history):
                        nc = history[i + 1].get("content", "") or ""
                        if isinstance(nc, str) and nc.startswith("Executed:"):
                            rstart = nc.find("Result:\n")
                            if rstart >= 0:
                                result = nc[rstart + 8:].split("\n\nCommand output above.")[0]
                    success = _cmd_succeeded(result)
                    viz.tool_result(success, result[:100])
                    cmd_result(c, result, success)
            elif asks:
                if clean:
                    print(f" {t['primary']}<{Config.AGENT_NAME}>:{RST} {clean}")
                for q in asks:
                    print(f"\n{t['warn']}+ QUESTION FROM AI:{RST}")
                    box("AI NEEDS INPUT", q, "warn")
            else:
                if clean:
                    print(f" {t['primary']}<{Config.AGENT_NAME}>:{RST} {clean}")
            print()
    print(f" {t['dim']}{'─' * w}{RST}\n")

def cmd_session_list():
    t = T()
    sessions = list_sessions()
    if not sessions:
        viz.status("No saved sessions", "info")
        return
    lines = []
    for s in sessions[:10]:
        sid = s['id']
        title = s.get('title', sid)[:50]
        ts = s['timestamp'][:19] if s['timestamp'] else 'unknown'
        msgs = s.get('messages', 0)
        cmds = s.get('commands', 0)
        model = s.get('model', 'unknown')[:20]
        lines.append(f"{t['primary']}{title}{RST}")
        lines.append(f"{t['dim']}{sid}  |  {ts}  |  {msgs} msgs  |  {cmds} cmds  |  {model}{RST}")
    lines.append(f"{t['dim']}Total: {len(sessions)} sessions{RST}")
    box("SAVED SESSIONS", "\n".join(lines), "primary")

def cmd_session_delete(session_id):
    t = T()
    if delete_session(session_id):
        viz.status(f"Deleted session: {session_id}", "success")
    else:
        viz.status(f"Session not found: {session_id}", "error")

def cmd_session_resume():
    """Interactive session browser -- pick a session by number to load."""
    t = T()
    sessions = list_sessions()
    if not sessions:
        viz.status("No saved sessions", "info")
        return None

    page = 0
    per_page = 10
    total = len(sessions)

    while True:
        start = page * per_page
        end = min(start + per_page, total)
        batch = sessions[start:end]

        print(f"\n {t['bright']}RESUME SESSION{RST}  {t['dim']}(page {page + 1}/{(total - 1) // per_page + 1} | {total} total){RST}")
        print(f" {t['dim']}{'─' * 60}{RST}")
        for i, s in enumerate(batch, start + 1):
            sid = s['id']
            title = s.get('title', sid)[:50]
            ts = s['timestamp'][:19] if s['timestamp'] else 'unknown'
            msgs = s.get('messages', 0)
            cmds = s.get('commands', 0)
            model = s.get('model', 'unknown')[:20]
            label = "goal" if sid.startswith("goal") else "session" if sid.startswith("auto") else "manual"
            print(f" {t['bright']}{i:3d}.{RST} {t['primary']}{title}{RST}  {t['dim']}{label}{RST}")
            print(f"      {t['dim']}{ts}  |  {msgs} msgs  |  {cmds} cmds  |  {model}{RST}")
        print(f" {t['dim']}{'─' * 60}{RST}")
        print(f" {t['dim']}n next  p prev  <number> load  q quit{RST}")

        try:
            inp = input(rl_prompt(f" {t['bright']}resume{RST} {t['primary']}>{RST} ")).strip().lower()
        except (EOFError, KeyboardInterrupt):
            break

        if inp == 'q':
            break
        elif inp == 'n':
            if end < total:
                page += 1
        elif inp == 'p':
            if page > 0:
                page -= 1
        elif inp.isdigit():
            idx = int(inp) - 1
            if 0 <= idx < total:
                s = sessions[idx]
                data = load_session(s['id'])
                if data:
                    msgs = data.get("history", [])
                    print(f"\n  {t['warn']}⤻ loading: {s['id']}{RST}")
                    print(f"  {t['dim']}{'─' * 60}{RST}")
                    for m in msgs[-8:]:
                        role = m.get("role", "?")
                        content = m.get("content", "")
                        if role == "system":
                            continue
                        preview = content[:120].replace('\n', ' ')
                        print(f"  {t['bright'] if role == 'user' else t['primary']}{'you' if role == 'user' else 'ai'}:{RST} {preview}")
                    print(f"  {t['dim']}{'─' * 60}{RST}")
                    try:
                        confirm = input(rl_prompt(f"  {t['warn']}Load?{RST} {t['primary']}(Y/n){RST} ")).strip().lower()
                    except (EOFError, KeyboardInterrupt):
                        break
                    if confirm in ('', 'y', 'yes'):
                        print(f"  {t['bright']}+ Session loaded{RST}\n")
                        return data
                    else:
                        print(f"  {t['dim']}Cancelled{RST}")
                else:
                    print(f"  {t['err']}Failed to load session{RST}")
        else:
            print(f"  {t['dim']}n=next  p=prev  <number>=load  q=quit{RST}")

    return None

# ── History & Export ────────────────────────────────────────
def cmd_session_info(session_id):
    t = T()
    session_data = load_session(session_id)
    if not session_data:
        viz.status(f"Session not found: {session_id}", "error")
        return
    stats = get_session_stats(session_data)
    print(f"\n {t['bright']}SESSION INFO{RST}")
    print(f" {t['dim']}{'─' * 60}{RST}")
    print(f" {t['primary']}ID:{RST} {session_id}")
    print(f" {t['primary']}Created:{RST} {session_data.get('timestamp', 'unknown')}")
    print(f" {t['primary']}Model:{RST} {session_data.get('model', 'unknown')}")
    print(f" {t['primary']}API:{RST} {session_data.get('api_base', 'unknown')}")
    print(f" {t['primary']}Theme:{RST} {session_data.get('theme', 'unknown')}")
    print(f"\n {t['bright']}STATISTICS{RST}")
    print(f" {t['dim']}Messages: {stats.get('total_messages', 0)} (user: {stats.get('user_messages', 0)}, assistant: {stats.get('assistant_messages', 0)}){RST}")
    print(f" {t['dim']}Commands: {stats.get('total_commands', 0)}{RST}")
    cmd_types = stats.get('command_types', {})
    if cmd_types:
        print(f" {t['dim']}Command types:{RST}")
        for ctype, count in cmd_types.items():
            print(f"   {t['dim']}{ctype}: {count}{RST}")
    print(f" {t['dim']}{'─' * 60}{RST}")

# ── Banner ───────────────────────────────────────────────────

def banner():
    t = T()
    c = t['bright']
    d = t['dim']
    if _LOW_RAM:
        print(f"\n{c}Prism32 v7.10.0 — MegaDyne Systems{RST}")
        return
    art = [
        " ____  ____  ___ ____  __  __ _________  ",
        "|  _ \\|  _ \\|_ _/ ___||  \\/  |___ /___ \\ ",
        "| |_) | |_) || |\\___ \\| |\\/| | |_ \\ __) |",
        "|  __/|  _ < | | ___) | |  | |___) / __/ ",
        "|_|   |_| \\_\\___|____/|_|  |_|____/_____|",
        "                                         ",
    ]
    print(c + "\n".join(f"  {line}" for line in art) + RST)
    print(f"{d}  v7.10.0 - MegaDyne Systems MDS{RST}")
    print(f"{d}  {'='*80}{RST}")
def boot_sequence():
    t = T()
    if _LOW_RAM:
        print(f"\n {t['dim']}Prism32 v7.10.0 — MegaDyne Systems (low-RAM mode){RST}")
        return
    model_str = str(Config.MODEL or "")
    subagent_str = str(Config.SUBAGENT_MODEL or "")
    steps = [
        ("BIOS check", "OK"),
        ("RAM", f"{get_mem()} MB"),
        ("Loading kernel modules", "OK"),
        ("Initializing CRT display", "MDS CRT phosphor glow"),
        ("MDS AI link", f"MDS/{model_str[:25]}..."),
        ("Subagent model", subagent_str[:25] + "..." if len(subagent_str) > 25 else (subagent_str or "(same as main)")),
        ("MDS system ready", ""),
    ]
    print(f"\n {t['dim']}POST Power-On Self Test{RST}")
    print(f" {t['dim']}{'─' * 54}{RST}")
    for label, extra in steps:
        extra_t = extra or "OK"
        pad = 44 - len(label)
        sys.stdout.write(f" {t['primary']}>{RST} {label}{' ' * max(0, pad)}{extra_t}")
        sys.stdout.flush()
        print()
    print(f" {t['dim']}{'─' * 54}{RST}\n")

def get_mem():
    try:
        with open('/proc/meminfo') as f:
            return int(f.readline().split()[1]) // 1024
    except Exception:
        ram = Platform.get_ram()
        return ram if ram > 0 else 0

def _check_stale_pyc():
    """Warn if running from a .pyc that is older than the matching .py source.
    Prevents confusion when .py is updated but .pyc is stale."""
    try:
        pyc_path = os.path.abspath(__file__)
        if not pyc_path.endswith('.pyc'):
            return
        py_path = pyc_path[:-1]  # .pyc -> .py
        if not os.path.isfile(py_path):
            return  # no source to compare against
        pyc_mtime = os.path.getmtime(pyc_path)
        py_mtime = os.path.getmtime(py_path)
        if py_mtime > pyc_mtime:
            with stdout_lock:
                print(f"{T()['warn']} Stale .pyc detected: {os.path.basename(py_path)} is newer than {os.path.basename(pyc_path)}{RST}")
                print(f"  Re-compile: python3 -m py_compile {py_path}")
                print()
    except Exception:
        pass

# ── System Info ──────────────────────────────────────────────

_SYS_INFO_CACHE = None
def get_system_info(force=False):
    global _SYS_INFO_CACHE
    if _SYS_INFO_CACHE is not None and not force:
        return _SYS_INFO_CACHE
    """Get system information cross-platform."""
    info = {}
    
    # OS
    info['os'] = Platform.get_system()
    
    # CPU
    info['cpu'] = Platform.get_cpu()
    
    # RAM
    ram_mb = Platform.get_ram()
    info['ram'] = f"{ram_mb} MB" if ram_mb > 0 else "Unknown"
    
    # Disk
    try:
        root_path = os.environ.get('SystemDrive', '/') + os.sep if Platform.WINDOWS else '/'
        du = shutil.disk_usage(root_path)
        if du.total == 0:
            raise OSError("root reports 0 bytes")
        info['disk'] = f"{du.free / 1024**3:.1f}/{du.total / 1024**3:.1f} GB"
    except Exception:
        try:
            du = shutil.disk_usage(os.path.expanduser('~'))
            info['disk'] = f"{du.free / 1024**3:.1f}/{du.total / 1024**3:.1f} GB"
        except Exception:
            info['disk'] = "Unknown"
    
    # Architecture
    info['arch'] = Platform.get_arch()
    
    # IP
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            info['ip'] = s.getsockname()[0]
        finally:
            s.close()
    except Exception:
        info['ip'] = "N/A"
    
    # Uptime
    info['uptime'] = Platform.get_uptime()
    
    # Package Manager
    pm = Platform.get_package_manager()
    if pm:
        info['pkg_mgr'] = pm
    
    _SYS_INFO_CACHE = info
    return info

def display_system_info():
    t = T()
    info = get_system_info()
    lines = []
    for key, val in info.items():
        lines.append(f"{t['bright']}{key.upper():<10}{RST} {val}")
    box("SYSTEM", "\n".join(lines), "accent")

# ── Shell Execution ──────────────────────────────────────────

def _pty_su_root(cmd, timeout=None):
    """Run command as root via pty-based su (platforms needing a TTY for su)."""
    if select is None:
        return "[ERROR] select module not available on this platform"
    if pty is None:
        return "[ERROR] pty module not available on this platform"
    password = Config.ROOT_PASS
    if not password:
        return "[ERROR] No root password set (use /rootpass)"
    su_path = shutil.which("su")
    if not su_path:
        return "[ERROR] su not found on this system"
    pid, fd = pty.fork()
    if pid == 0:
        try:
            os.execv(su_path, ["su", "root", "-c", cmd])
        except Exception:
            os._exit(127)
    else:
        time.sleep(0.3)
        try:
            import termios as _termios
            attrs = _termios.tcgetattr(fd)
            attrs[3] &= ~_termios.ECHO
            _termios.tcsetattr(fd, _termios.TCSANOW, attrs)
        except Exception:
            pass
        os.write(fd, (password + "\n").encode())
        time.sleep(0.5)
        out = b""
        t_max = timeout or Config.CMD_TIMEOUT
        deadline = time.time() + t_max
        try:
            while True:
                remaining = max(0.1, deadline - time.time())
                if remaining <= 0:
                    break
                r, _, _ = select.select([fd], [], [], remaining)
                if r:
                    data = os.read(fd, 4096)
                    if not data:
                        break
                    out += data
                else:
                    break
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.kill(pid, 9)
        except Exception:
            pass
        try:
            os.waitpid(pid, 0)
        except Exception:
            pass
        output = out.decode(errors="replace")
        return output[-4000:] if len(output) > 4000 else output

_RE_ZERO_FAILURE = re.compile(
    r'\b(?:0|no|zero)\s+(?:errors?|failures?|failed|issues?|problems?|warnings?)\b',
    re.IGNORECASE)

def _cmd_succeeded(result):
    """Check if a command result indicates success.

    Zero-inversion guard (accuracy audit 2026-11): `grep error app.log`
    printing matches, or a clean run reporting '0 errors', used to be
    fed back to the model as Command succeeded=False — the model was
    told its WORKING command failed, triggering retry loops and
    abandoned correct paths. Lines that report the ABSENCE of problems
    are not failures."""
    low = (result or "").lower()[:4000]
    if not any(w in low for w in ["error", "blocked", "timeout", "failed", "failure", "not found", "cancelled", "denied"]):
        return True
    # Strip zero/negation phrases before re-checking so '0 errors found'
    # or 'no failures detected' counts as success.
    if _RE_ZERO_FAILURE.search(low):
        stripped = _RE_ZERO_FAILURE.sub(' ', low)
        return not any(w in stripped for w in ["error", "blocked", "timeout", "failed", "failure", "not found", "cancelled", "denied"])
    return False

def _split_task_provider(task):
    """Split a trailing '--provider <name>' switch off a delegate/spawn task.
    Only matches at end-of-string so quoted tasks that merely mention
    --provider mid-sentence keep their text intact.
    Returns (task, provider_or_None)."""
    m = re.search(r'\s+--provider\s+(\S+)\s*$', task or '')
    if not m:
        return task, None
    return (task[:m.start()] or '').rstrip(' \t'), m.group(1)

# Agent commands _try_plugin_cmd dispatches when they lead an execute
# block. A compound line like `sleep 480; /subagents` is split on
# top-level `;` so these dispatch too — session forensics 2026-11:
# 84 such compounds failed as shell (11+ hours of dead sleeping).
_AGENT_CMD_NAMES = frozenset((
    'quantum', 'board', 'remember', 'recall', 'memories', 'forget',
    'delegate', 'spawn', 'collect', 'wait', 'interject', 'subagents', 'bg',
    'skill-list', 'skill-load', 'auto', 'json', 'memory',
    'harness', 'evolve', 'extend', 'shard',
))

_RE_AGENT_SEGMENT = re.compile(r'^/([A-Za-z][\w-]*)\b')
# Segments that signal shell control structure — splitting a for/case
# body on `;` would produce syntax errors, so refuse to split.
_SHELL_STRUCT_KEYWORDS = frozenset((
    'do', 'done', 'then', 'fi', 'else', 'elif', 'esac', 'case', 'in',
    'if', 'while', 'until', 'for', 'function', '{', '}', 'time',
))

def _split_top_level_semicolons(cmd):
    """Split on `;` only outside quotes/escapes. Returns None if any
    segment looks structurally unsafe to run standalone (unbalanced
    quotes/parens, shell keywords, empty fragments from `;;`)."""
    parts = []
    buf = []
    quote = None
    i, n = 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if quote:
            buf.append(ch)
            if ch == '\\' and quote == '"' and i + 1 < n:
                buf.append(cmd[i + 1]); i += 2; continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch; buf.append(ch); i += 1; continue
        if ch == '\\' and i + 1 < n:
            buf.append(ch); buf.append(cmd[i + 1]); i += 2; continue
        if ch == ';':
            parts.append(''.join(buf)); buf = []; i += 1; continue
        buf.append(ch); i += 1
    parts.append(''.join(buf))
    if quote is not None:
        return None
    segs = [p.strip() for p in parts]
    for s in segs:
        if not s:
            return None  # `;;` (case) or trailing/double semicolons
        if s.count('"') % 2 or s.count("'") % 2:
            return None
        if s.count('(') != s.count(')') or s.count('`') % 2:
            return None
        first = s.split(None, 1)[0] if s.split(None, 1) else s
        if first in _SHELL_STRUCT_KEYWORDS or s in _SHELL_STRUCT_KEYWORDS:
            return None
    return segs

def _split_plugin_block(block):
    """A multi-line execute block where every non-empty line is a Prism32
    /command is really a list of commands — split them so each runs
    separately (otherwise everything after the first line is silently
    swallowed as arguments of the first command).

    Single-line compounds are split on top-level `;` when at least one
    segment is a Prism32 agent command (`sleep 480; /subagents` used to
    run as pure shell: the sleep burned 8 minutes, the /subagents part
    failed with 'No such file', and the agent polled nothing), or when a
    segment BEYOND THE FIRST leads with a registered plugin command
    (`/fox status 2>/dev/null; /chrome status; echo ---; which firefox`
    used to be claimed whole by the /fox router — the shell segments
    never ran and the agent saw only the fox line; remote session
    2026-12). First-segment-only plugin matches stay whole so plugin
    arguments may legitimately contain top-level `;` (`/fox js
    alert(1); console.log(2)`)."""
    lines = [ln.strip() for ln in (block or '').splitlines() if ln.strip()]
    # /file write heredoc: the lines after the command are FILE DATA
    # (until the lone EOF marker) — never split them, even when every
    # line starts with '/' (the all-slash-command split below would
    # shred the body and run each line as a command).
    if lines and re.match(r'^/?file\s+write\b', lines[0]):
        return [block.strip()] if (block or '').strip() else []
    if len(lines) > 1 and all(ln.startswith('/') for ln in lines):
        return lines
    if not (block or '').strip():
        return []
    segs = _split_top_level_semicolons(block.strip())
    if segs and len(segs) > 1:
        # First-segment agent commands keep the line WHOLE: their argument
        # may legitimately contain a top-level `;` as DATA (live swarm
        # 2026-12-18: "/quantum verdict:FAIL - owned by labuser; service
        # enabled+active..." split at the value's semicolon — the second
        # half ran as a shell command ("service: command not found") and
        # half the agent's verdict was lost). Only a command BEYOND the
        # first triggers the split — the documented 'sleep 480;
        # /subagents' poll pattern — mirroring the first-segment
        # protection plugin commands already get below.
        has_agent = any(_RE_AGENT_SEGMENT.match(s) and
                        _RE_AGENT_SEGMENT.match(s).group(1) in _AGENT_CMD_NAMES
                        for s in segs[1:])
        if has_agent:
            return segs
        try:
            plugin_names = {n.lower() for n in registry.names()}
        except Exception:
            plugin_names = set()
        for s in segs[1:]:
            m = _RE_AGENT_SEGMENT.match(s.strip())
            if m and m.group(1).lower() in plugin_names:
                return segs
    return [block] if (block or '').strip() else []

# ── Subagent completion notification ─────────────────────────────
# Forensics 2026-11: the main agent had NO way to learn a spawned
# subagent finished except polling /subagents (it slept 8 minutes per
# poll, 84 times). Completed results now get published to quantum (so
# ANY agent can read them) and appended to a per-consumer event log
# that the main/subagent loops inject into the next model turn.
_AGENT_EVENT_LOG = []
_agent_events_lock = threading.Lock()
_AGENT_EVENT_SEQ = 0

def _publish_agent_event(kind, ok, ident, subject, result):
    """Append a completion event to the per-consumer log that the
    main/subagent loops inject into the next model turn."""
    global _AGENT_EVENT_SEQ
    with _agent_events_lock:
        _AGENT_EVENT_SEQ += 1
        _AGENT_EVENT_LOG.append({
            "seq": _AGENT_EVENT_SEQ,
            "kind": kind,           # "subagent" | "bg"
            "ok": bool(ok),
            "id": ident,
            "subject": (subject or "")[:120],
            "result": (result or "")[:400],
        })
        del _AGENT_EVENT_LOG[:-500]  # bound memory

def _notify_subagent_done(sa):
    """Publish a finished subagent's result to quantum and log a
    completion event for delivery into the agent loops."""
    try:
        _quantum.put(f"subagent_{sa.id}_status", "error" if sa.error else "done")
        _quantum.put(f"subagent_{sa.id}_task", (sa.task or "")[:200])
        if sa.result:
            _quantum.put(f"subagent_{sa.id}_result", sa.result[:4000])
    except Exception:
        pass
    if getattr(sa, '_sync_run', False):
        return  # sync /delegate returns its result directly
    _publish_agent_event("subagent", not sa.error, sa.id,
                         f"task: {sa.task}", sa.result or sa.error or "")

def _drain_agent_events(cursor):
    """Return (events since cursor, next cursor). Per-consumer cursors
    keep concurrent agents from stealing each other's notices.

    Window is 8 events; COMPLETIONS outrank pulses (a pulse is
    disposable, a completion notice is not). The cursor never advances
    past an undelivered completion — the old version advanced past
    everything and, in a busy swarm (pulses crowding the window),
    silently dropped earlier completion notices for good."""
    with _agent_events_lock:
        base = _AGENT_EVENT_LOG[0]["seq"] if _AGENT_EVENT_LOG else 0
        cursor = max(cursor, base)
        evs_all = [dict(e) for e in _AGENT_EVENT_LOG if e["seq"] >= cursor]
        if not evs_all:
            return [], cursor
        comps = [e for e in evs_all if e["kind"] != "pulse"]
        pulses = [e for e in evs_all if e["kind"] == "pulse"]
        if len(evs_all) <= 8:
            delivered = evs_all
            nxt = evs_all[-1]["seq"] + 1
        elif len(comps) > 8:
            # Completion backlog: deliver FIFO (oldest 8) and advance past
            # them — picking the newest 8 instead starved the oldest ones
            # forever in a busy swarm.
            delivered = comps[:8]
            nxt = delivered[-1]["seq"] + 1
        else:
            delivered = comps + pulses[-(8 - len(comps)):]
            delivered = sorted(delivered, key=lambda e: e["seq"])
            nxt = evs_all[-1]["seq"] + 1  # everything else was a skipped pulse
    return delivered, nxt

_MAIN_EVENT_CURSOR = [0]  # main REPL's position in the event log

_RE_QUANTUM_BOOKKEEPING = re.compile(
    r'^(?:subagent_\w+_(?:spawned|status|task)|bg_\w+_(?:cmd)|harness_super_\w+_result)$')

def _is_quantum_bookkeeping(key):
    """Lifecycle keys the harness itself writes to quantum. They carry no
    task data — sibling agents don't need them as delta injections (the
    completion notices deliver the same information, structured)."""
    return bool(_RE_QUANTUM_BOOKKEEPING.match(key or ''))

def _format_agent_events(evs):
    """Render queued completion events as a user-message injection."""
    lines = []
    for ev in evs:
        status = "COMPLETED" if ev["ok"] else "FAILED"
        if ev["kind"] == "pulse":
            lines.append(f"[SUBAGENT PROGRESS] {ev['id']} — {ev['subject']}")
            continue
        label = "SUBAGENT" if ev["kind"] == "subagent" else "BACKGROUND JOB"
        lines.append(f"[{label} {status}] {ev['id']} — {ev['subject']}")
        if ev["result"]:
            lines.append(f"  result: {ev['result']}")
        key = (f"subagent_{ev['id']}_result" if ev["kind"] == "subagent"
               else f"bg_{ev['id']}_result")
        lines.append(f"  (full result: /collect {ev['id']} or /quantum {key}:)")
    return "\n".join(lines)

# ── Background jobs ──────────────────────────────────────────────
# /bg <command> runs a shell command detached from the agent loop.
# Completion pushes the result into the conversation (event log +
# quantum), so the agent never sleep-polls a build/deploy/transfer —
# it keeps working and is notified when the work is done (user request
# 2026-11: "things happen when they are done, not on a static timer").
_BG_JOBS = {}
_bg_lock = threading.Lock()
_next_bg_id = 0

def _notify_bg_done(job):
    try:
        _quantum.put(f"bg_{job.id}_cmd", (job.cmd or "")[:200])
        _quantum.put(f"bg_{job.id}_result", (job.result or job.error or "")[:4000])
    except Exception:
        pass
    _publish_agent_event("bg", not job.error, job.id,
                         f"cmd: {job.cmd}", job.result or job.error or "")

class BackgroundJob:
    """A background operation (op). Tracked in the unified _BG_JOBS
    store that both /bg and /ops read — /ops list|status|output|cancel
    is the structured view over the SAME records (no duplicate store).

    Op states: running → done | failed | cancelled. Cancel is BY PID
    (SIGTERM → SIGKILL escalation, never a broad pkill)."""
    def __init__(self, cmd, timeout=None):
        global _next_bg_id
        with _bg_lock:
            self.id = f"bg_{_next_bg_id}"
            _next_bg_id += 1
        self.cmd = (cmd or '').strip()
        # Background jobs are BY DEFINITION the long ones (builds, pulls,
        # flashes) — the old default of CMD_TIMEOUT (600s) killed them
        # mid-work. 30 min floor; run_cmd's idle-based deadline makes a
        # streaming job effectively unbounded anyway.
        self.timeout = timeout or max(Config.CMD_TIMEOUT, 1800)
        self.result = None
        self.error = None
        self.done = False
        self.state = "running"     # running | done | failed | cancelled
        self.cancelled = False     # set by /ops cancel before the kill
        self.pid = None            # live command pid (for by-pid cancel)
        self.exit_code = None      # filled from run_cmd when available
        self._proc_info = {}       # run_cmd fills pid/returncode here
        self._sink = bytearray()  # live partial output for /ops output
        self._thread = None
        self._started = time.time()
        self._finished = None

    def status_str(self):
        elapsed = int((self._finished or time.time()) - self._started)
        if not self.done:
            return f"[{self.id}] RUNNING ({elapsed}s)  cmd: {self.cmd[:60]}"
        if self.state == "cancelled":
            return f"[{self.id}] CANCELLED ({elapsed}s)  cmd: {self.cmd[:60]}"
        if self.error:
            return f"[{self.id}] ERROR ({elapsed}s)  cmd: {self.cmd[:60]}  err: {self.error[:40]}"
        return f"[{self.id}] DONE ({elapsed}s)  cmd: {self.cmd[:60]}  result: {(self.result or '?')[:40]}"

    def op_state(self):
        if not self.done:
            return "running"
        return self.state if self.state in ("done", "failed", "cancelled") else (
            "failed" if self.error else "done")

    def _worker(self):
        try:
            self.result = run_cmd(self.cmd, self.timeout,
                                  proc_info=self._proc_info, output_sink=self._sink)
            self.pid = self._proc_info.get("pid")
            self.exit_code = self._proc_info.get("returncode")
            if (self.result or "").startswith("[CANCELLED]"):
                self.error = "cancelled"
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
        finally:
            self.done = True
            self._finished = time.time()
            if self.cancelled:
                self.state = "cancelled"
                # Killed mid-run: the effect is uncertain — say so in the
                # result so agents inspect before retrying.
                self.result = _mark_uncertain(self.result or "")
                self.error = None
            elif self.error:
                self.state = "failed"
            else:
                self.state = "done"
            try:
                _notify_bg_done(self)
            except Exception:
                pass

    def start(self):
        self._thread = threading.Thread(target=self._worker, daemon=True)
        with _bg_lock:
            _BG_JOBS[self.id] = self
        self._thread.start()
        return self.id

    def cancel(self):
        """/ops cancel: SIGTERM → SIGKILL the command BY PID, mark the op
        cancelled. Never a broad pkill."""
        if self.done:
            return f"Op {self.id} already finished ({self.op_state()}) — nothing to cancel."
        self.cancelled = True
        pid = self.pid or self._proc_info.get("pid")
        killed = False
        if pid:
            try:
                os.kill(pid, signal.SIGTERM)
                killed = True
            except OSError:
                killed = False
            if killed:
                # Give the SIGTERM a moment to land; escalate to SIGKILL
                # by the same pid if the process survives.
                for _ in range(20):
                    if self.done:
                        break
                    time.sleep(0.1)
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        else:
            # No pid yet (spawning) — the worker will see the flag as
            # soon as run_cmd returns.
            pass
        return (f"Op {self.id} cancel requested (SIGTERM→SIGKILL by pid {pid or 'n/a'}). "
                f"Killing a running command mid-run leaves an UNCERTAIN effect — inspect "
                f"state before retrying.")

# ── /ops — structured async operation records ─────────────────────
# /bg registers ops; /ops is the inspect/cancel surface over the SAME
# store (_BG_JOBS). list: id, command, state, elapsed, exit code;
# status: one op in detail; output: partial stdout/stderr so far;
# cancel: SIGTERM→SIGKILL by pid.

def _ops_get(op_id):
    with _bg_lock:
        job = _BG_JOBS.get(op_id)
    return job

def _ops_cmd_impl(cmd_args):
    """/ops list|status <id>|output <id>|cancel <id> — returns a string."""
    args = (cmd_args or "").strip()
    parts = args.split(None, 1)
    sub = (parts[0].lower() if parts else "list")
    rest = parts[1].strip() if len(parts) > 1 else ""
    if sub in ("", "list"):
        with _bg_lock:
            jobs = list(_BG_JOBS.values())
        if not jobs:
            return "No operations. Start one with /bg <command>."
        jobs.sort(key=lambda j: j._started)
        lines = ["%-10s %-9s %8s %5s  %s" % ("op", "state", "elapsed", "exit", "command")]
        for j in jobs:
            elapsed = int((j._finished or time.time()) - j._started)
            ec = "-" if j.exit_code is None else str(j.exit_code)
            lines.append("%-10s %-9s %7ds %5s  %s" % (j.id, j.op_state(), elapsed, ec,
                                                      (j.cmd or "")[:70]))
        return "\n".join(lines)
    if not rest:
        return "Usage: /ops [list] | /ops status <id> | /ops output <id> | /ops cancel <id>"
    if sub == "status":
        job = _ops_get(rest)
        if job is None:
            return f"No op with id '{rest}'. /ops list shows all."
        elapsed = int((job._finished or time.time()) - job._started)
        ec = "unknown" if job.exit_code is None else str(job.exit_code)
        live_pid = job.pid or job._proc_info.get("pid")
        lines = [f"Op:      {job.id}",
                 f"Command: {job.cmd}",
                 f"State:   {job.op_state()}  (elapsed {elapsed}s)",
                 f"Pid:     {live_pid if live_pid is not None else 'n/a'}  Exit code: {ec}",
                 f"Timeout: {job.timeout}s (idle-based)"]
        if job.done:
            preview = (job.result if job.result is not None else job.error or "")[:600]
            lines.append(f"Result (tail):\n{preview}")
        else:
            partial = bytes(job._sink).decode("utf-8", "replace")
            lines.append("Still running. Partial output:\n" + (partial[-600:] or "(none yet)"))
        return "\n".join(lines)
    if sub == "output":
        job = _ops_get(rest)
        if job is None:
            return f"No op with id '{rest}'. /ops list shows all."
        text = bytes(job._sink).decode("utf-8", "replace")
        if not text:
            return (f"(no output captured yet for {job.id}"
                    + (")" if job.done else " — still running)"))
        return text[-4000:]
    if sub == "cancel":
        job = _ops_get(rest)
        if job is None:
            return f"No op with id '{rest}'. /ops list shows all."
        return job.cancel()
    return ("Usage: /ops [list] | /ops status <id> | /ops output <id> | /ops cancel <id> "
            f"(unknown subcommand '{sub}')")


def _cleanup_bg_jobs():
    """Reap finished bg jobs after 1h — results live on in quantum."""
    now = time.time()
    stale = []
    with _bg_lock:
        for jid, job in _BG_JOBS.items():
            if job.done and job._finished and now - job._finished > 3600:
                if job._thread is None or not job._thread.is_alive():
                    stale.append(jid)
        for jid in stale:
            _BG_JOBS.pop(jid, None)

def _pending_work_running():
    """True while any subagent or background job is still executing."""
    try:
        with _subagent_lock:
            if any(not sa.done for sa in _SUBAGENTS.values()):
                return True
        with _bg_lock:
            if any(not j.done for j in _BG_JOBS.values()):
                return True
    except Exception:
        pass
    return False

def _list_pending_work():
    lines = []
    try:
        with _subagent_lock:
            for sa in _SUBAGENTS.values():
                if not sa.done:
                    lines.append(f"  {sa.status_str()}")
        with _bg_lock:
            for job in _BG_JOBS.values():
                if not job.done:
                    lines.append(f"  {job.status_str()}")
    except Exception:
        pass
    return "\n".join(lines[:12])

# ── Subagent concurrency cap ──────────────────────────────────────
_SUBAGENT_SEMAPHORE = None

def _acquire_subagent_slot(cancel_check=None):
    """Take one of Config.MAX_CONCURRENT_SUBAGENTS run slots. Returns
    False if cancelled while waiting (Escape), never deadlocks."""
    global _SUBAGENT_SEMAPHORE
    if _SUBAGENT_SEMAPHORE is None:
        _SUBAGENT_SEMAPHORE = threading.Semaphore(max(1, Config.MAX_CONCURRENT_SUBAGENTS))
    while not _SUBAGENT_SEMAPHORE.acquire(timeout=0.5):
        if cancel_check is not None and cancel_check():
            return False
    return True

def _release_subagent_slot():
    global _SUBAGENT_SEMAPHORE
    try:
        if _SUBAGENT_SEMAPHORE is not None:
            _SUBAGENT_SEMAPHORE.release()
    except Exception:
        pass

def _interject_subagent(cmd_args):
    """/interject <id> <message> — steer a RUNNING subagent without
    killing or restarting it (hivemind steering). The message is
    delivered into its history on the next model turn.

    /interject <message> (Feature 2) — no id: the message goes to the
    session currently being viewed with the Left/Right arrows (Feature 1):
    a viewed subagent is steered directly, the viewed main agent gets the
    message queued as its next operator turn."""
    raw = (cmd_args or '').strip()
    parts = raw.split(None, 1)
    if not raw:
        return ("Usage: /interject <subagent_id> <steering message>\n"
                "       /interject <steering message>   (sends to the session "
                "currently viewed with Left/Right)")
    sid = parts[0]
    message = parts[1].strip() if len(parts) > 1 else ""
    # Explicit-target form: the first token names a known subagent, or is
    # id-shaped (sa_7 / bg_2) so a typo'd id surfaces as "no such subagent"
    # instead of being swallowed into a steering message for the viewed
    # session.
    try:
        with _subagent_lock:
            _known_target = sid in _SUBAGENTS
    except Exception:
        _known_target = False
    if _known_target or re.match(r'^(sa|bg)_\d+$', sid):
        if not message:
            return "Usage: /interject <subagent_id> <steering message>"
        with _subagent_lock:
            sa = _SUBAGENTS.get(sid)
        if not sa:
            return (f"No subagent with id f'{sid}'. Existing: /subagents.")
        if sa.done:
            return (f"Subagent {sid} already finished — use /collect {sid} for its result.")
        try:
            sa.steer(message)
        except Exception as e:
            return f"Could not deliver steering message to {sid}: {e}"
        return (f"[Steering message delivered to {sid}: \"{message[:120]}\"]\n"
                f"It takes effect on the subagent's next step. Use /subagents to watch progress.")
    # No id → the currently viewed session (Feature 2).
    message = raw
    target = viewed_session()
    if target != "main":
        with _subagent_lock:
            sa = _SUBAGENTS.get(target)
        if not sa:
            return (f"The viewed session f'{target}' is gone — no steering delivered. "
                    f"Existing: /subagents.")
        if sa.done:
            return (f"The viewed subagent {target} already finished — use /collect {target} "
                    f"for its result.")
        try:
            sa.steer(message)
        except Exception as e:
            return f"Could not deliver steering message to {target}: {e}"
        return (f"[Steering message delivered to viewed session {target}: \"{message[:120]}\"]\n"
                f"It takes effect on the subagent's next step. Use /subagents to watch progress.")
    # Viewing the main agent: queue the steer for the captain's next turn
    # (same channel as a typed interjection during streaming).
    global _INTERJECTION_RESULT
    _INTERJECTION_RESULT = message
    return (f"[Steering message queued for the viewed main agent: \"{message[:120]}\"]\n"
            f"It is delivered on the captain's next turn.")

def _wait_for_work(cmd_args, who=None):
    """/wait [ids...] [--timeout sec] — block until subagents AND
    background jobs finish.

    DEFAULT IS INDEFINITE (no timeout): work is bounded by step budgets
    (SUBAGENT_MAX_STEPS) and command timeouts (CMD_TIMEOUT), so a wait
    always terminates; Escape cancels. The old 600s default made the
    model re-issue the identical wait every 10 minutes until the LOOP
    GUARD killed the turn and orphaned running subagents (live incident
    2026-11-15: user stared at an idle prompt for a day).

    Self-wait guard (live deadlock 2026-12-18): a subagent that ran
    `/wait <itself>` parked FOREVER — its own `done` flag can never flip
    while it is the one waiting, there is no timeout by default, and
    subagent threads get no Escape. The caller (identified via `who`,
    e.g. 'shard_sa_0') is excluded from its own wait targets."""
    args = (cmd_args or '').split()
    timeout = None  # None = indefinite
    ids = []
    i = 0
    _self_id = None
    if who and isinstance(who, str):
        _m = re.search(r'(sa_\d+)\s*$', who.strip())
        if _m:
            _self_id = _m.group(1)
    while i < len(args):
        a = args[i]
        if a in ('--timeout', '--timeout='):
            if i + 1 >= len(args):
                return "Usage: /wait [ids...] [--timeout sec]"
            try:
                _tv = int(args[i + 1])
            except ValueError:
                return "Usage: /wait [ids...] [--timeout sec]"
            # Bugsweep F11: a negative bound silently became an indefinite
            # hang (max(0,-5)=0 → None). Reject it as a usage error.
            if _tv < 0:
                return "Usage: /wait [ids...] [--timeout sec]  (negative bounds are not a thing)"
            timeout = _tv or None  # 0 = indefinite
            i += 2
            continue
        if a.startswith('--timeout='):
            try:
                _tv = int(a.split('=', 1)[1])
            except ValueError:
                return "Usage: /wait [ids...] [--timeout sec]"
            if _tv < 0:
                return "Usage: /wait [ids...] [--timeout sec]  (negative bounds are not a thing)"
            timeout = _tv or None  # 0 = indefinite
            i += 1
            continue
        if a in ('--forever', 'forever'):
            timeout = None
            i += 1
            continue
        ids.append(a)
        i += 1
    idset = set(ids) if ids else None
    deadline = (time.time() + timeout) if timeout else None
    # The wait blocks the main thread OUTSIDE run_cmd — the interjection
    # reader would never be running and Ctrl+P / Escape / typed messages
    # all died in this window (user report 2026-11: "buttons aren't
    # working"). Own the keyboard AND the footer bar while waiting:
    # Escape cancels the wait, Ctrl+P pauses the swarm, typed text is
    # echoed in the bar and reaches the captain after.
    _use_reader = (threading.current_thread() is threading.main_thread()
                   and _can_cancel_foreground_input())
    if _use_reader:
        set_scroll_region()
        _footer_animate_start(state="waiting", history=None)
        _interjection_start()
    try:
        while True:
            with _subagent_lock:
                targets = dict(_SUBAGENTS)
            with _bg_lock:
                targets.update(dict(_BG_JOBS))
            # Self-wait guard: drop the CALLER itself — its own `done`
            # can never flip while it is parked here.
            if _self_id:
                targets.pop(_self_id, None)
            if idset:
                _idset = ({t for t in idset if t != _self_id}
                          if _self_id else idset)
                targets = {tid: t for tid, t in targets.items() if tid in _idset}
                if _self_id and _self_id in idset and not targets:
                    return (f"No subagents or background jobs matching: {_self_id}"
                            f" (that is YOU — a subagent cannot wait for itself."
                            f" Reply with your final answer instead of waiting.)")
            if not targets:
                if idset:
                    return ("No subagents or background jobs matching: " + ", ".join(sorted(idset)) +
                            "\n(Existing: /subagents, /bg. Start work with /spawn <task> or /bg <command>.)")
                return ("No subagents or background jobs running. "
                        "Start work with /spawn <task> or /bg <command>.")
            running = [t for t in targets.values() if not t.done]
            if not running:
                break
            if deadline is not None and time.time() >= deadline:
                lines = [f"WAIT TIMEOUT after {timeout}s — still running:"]
                for t in running:
                    lines.append(f"  {t.status_str()}")
                lines.append("Re-waiting will trip the loop guard: use `/wait --timeout 0` to block "
                             "until everything finishes (Escape cancels), or keep working — completion "
                             "notices are delivered automatically.")
                return "\n".join(lines)
            if agent_cancel_requested():
                return "[CANCELLED] /wait interrupted by operator."
            if _use_reader:
                inj = _interjection_poll()
                if inj is _INTERJECTION_CANCEL:
                    return "[CANCELLED] /wait interrupted by operator."
                # typed text lands in _INTERJECTION_RESULT — the main loop
                # delivers it to the captain on its next model call.
            time.sleep(0.25)
    finally:
        if _use_reader:
            _interjection_stop()
            _footer_animate_stop()
    lines = ["Waited work finished:"]
    for tid in sorted(targets):
        t = targets[tid]
        lines.append(f"  {t.status_str()}")
        if t.done and getattr(t, 'result', None):
            lines.append(f"    result: {t.result[:800]}")
    lines.append("(Records stay available to /collect; results are also in quantum as "
                 "subagent_<id>_result / bg_<id>_result.)")
    return "\n".join(lines)

# ── /cwd — the agent's working directory ───────────────────────────
# /cwd            → print the current working directory
# /cwd set <path> → validate (isdir), os.chdir, sync the persistent
#                   shell (`cd` through it so its state matches), and
#                   persist in the session file (restored on resume).
# Execute blocks inherit the process cwd — they already run in it.

def _cwd_cmd_impl(cmd_args):
    args = (cmd_args or "").strip()
    if not args or args.lower() in ("get", "show"):
        return f"CWD: {os.getcwd()}"
    parts = args.split(None, 1)
    if parts[0].lower() == "set":
        if len(parts) < 2 or not parts[1].strip():
            return "Usage: /cwd set <path>"
        path = os.path.expanduser(parts[1].strip().strip('"').strip("'"))
        if not os.path.isdir(path):
            return (f"Refused: '{path}' is not a directory. /cwd set requires an "
                    f"existing directory.")
        try:
            os.chdir(path)
        except OSError as e:
            return f"Refused: cannot chdir to '{path}': {e}"
        # Keep the persistent shell's state in sync (if it is on):
        # route a cd through it so both agree.
        if _PSHELL_MODE and _pshell_alive() and os.name == "posix":
            import shlex as _shlex
            _ps = _pshell_block("cd %s" % _shlex.quote(path), 10)
            if _ps is not None and _result_is_uncertain(_ps):
                return (f"CWD set to {path} (process), but the persistent shell's cd "
                        f"failed — its state may differ. {_ps}")
        return f"CWD set to: {os.getcwd()}"
    return "Usage: /cwd [get] | /cwd set <path>"

# ── /file — structured file commands (no shell parsing) ──────────
# /file read <path> [--limit N] [--offset N]  → numbered lines; a
#   non-text file falls back to binary-hex mode.
# /file write <path> [--text "..."]  → heredoc form reads content from
#   the NEXT line until a lone `EOF` marker line (execute blocks);
#   creates parent dirs; refuses /dev/, /proc/ and block devices.
# /file exists <path> | /file isdir <path> → True/False.

_FILE_REFUSED_PREFIXES = ("/dev/", "/proc/")

def _file_write_refused(path):
    """Sane-bounds check for writes: kernel pseudo-filesystems and block
    devices are refused via path prefix / mode checks."""
    try:
        p = os.path.abspath(os.path.expanduser(path))
    except Exception:
        return None
    for pref in _FILE_REFUSED_PREFIXES:
        if p == pref.rstrip("/") or p.startswith(pref):
            return f"Refused: '{path}' is under {pref.rstrip('/')} (kernel pseudo-filesystem — not writable here)."
    if os.path.exists(p):
        try:
            st = os.stat(p)
            # S_IFBLK = 0o060000 within S_IFMT = 0o170000
            if (st.st_mode & 0o170000) == 0o060000:
                return f"Refused: '{path}' is a block device."
        except OSError:
            pass
    return None

def _file_read_impl(path, offset=0, limit=None):
    try:
        with open(path, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return f"File not found: {path}"
    except IsADirectoryError:
        return f"Is a directory: {path} (use /file isdir or /ls)"
    except OSError as e:
        return f"Error reading {path}: {e}"
    try:
        text = data.decode("utf-8")
        # Valid UTF-8 is not automatically TEXT: NUL bytes mean binary
        # (git's heuristic). Control-char-heavy content that decodes is
        # still dumped as hex so terminals stay clean.
        binary = "\x00" in text
    except UnicodeDecodeError:
        binary = True
    if binary:
        # Binary-hex fallback: 16 bytes per numbered line.
        if offset > 0:
            data = data[offset * 16:]
        if limit is not None:
            data = data[:limit * 16]
        lines = []
        for i in range(0, len(data), 16):
            chunk = data[i:i + 16]
            hexpart = " ".join("%02x" % b for b in chunk)
            lines.append("%7d| %s" % (i // 16 + 1 + offset, hexpart))
        if not lines:
            return "(empty file)"
        out = "\n".join(lines)
        return "[binary file — hex mode]\n" + out
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]
    total = len(lines)
    if offset > 0:
        lines = lines[offset:]
    if limit is not None:
        lines = lines[:limit]
    if not lines:
        return "(empty file)"
    out = "\n".join("%7d| %s" % (i + 1 + offset, ln) for i, ln in enumerate(lines))
    return out + "\n(%d of %d lines)" % (len(lines), total)

def _file_cmd_impl(cmd_args):
    args = (cmd_args or "").strip()
    if not args:
        return ("Usage: /file read <path> [--limit N] [--offset N] | "
                "/file write <path> [--text \"...\"] (heredoc until EOF line) | "
                "/file exists <path> | /file isdir <path>")
    parts = args.split(None, 1)
    sub = parts[0].lower()
    rest = parts[1] if len(parts) > 1 else ""
    if sub == "read":
        # Path is the first token; remaining tokens are flags.
        toks = rest.split()
        if not toks:
            return "Usage: /file read <path> [--limit N] [--offset N]"
        path = toks[0]
        offset, limit = 0, None
        i = 1
        while i < len(toks):
            if toks[i] == "--limit" and i + 1 < len(toks):
                try:
                    limit = max(0, int(toks[i + 1]))
                except ValueError:
                    return "--limit needs an integer"
                i += 2
            elif toks[i] == "--offset" and i + 1 < len(toks):
                try:
                    offset = max(0, int(toks[i + 1]))
                except ValueError:
                    return "--offset needs an integer"
                i += 2
            else:
                return f"Unknown flag: {toks[i]}"
        return _file_read_impl(os.path.expanduser(path), offset=offset, limit=limit)
    if sub == "write":
        # Heredoc: '/file write <path>' followed by content lines until
        # a lone EOF marker line (the whole execute block arrives as one
        # command string). Or '--text "..."' inline.
        m = re.match(r'(\S+)\s*(.*)$', rest, re.DOTALL)
        if not m:
            return "Usage: /file write <path> [--text \"...\"]"
        path = os.path.expanduser(m.group(1))
        remainder = m.group(2)
        inline = None
        tm = re.match(r'--text\s+(.+)$', remainder or "", re.DOTALL)
        if tm:
            inline = tm.group(1).strip()
            if len(inline) >= 2 and inline[0] == inline[-1] and inline[0] in ("'", '"'):
                inline = inline[1:-1]
        else:
            # Heredoc: remainder = content lines until the EOF marker.
            body_lines = (remainder or "").split("\n")
            # First line after the command is empty (newline after path).
            content_lines = []
            found_marker = False
            for ln in body_lines:
                if ln.strip() == "EOF":
                    found_marker = True
                    break
                content_lines.append(ln)
            if not found_marker:
                return ("Refused: /file write needs content terminated by a lone "
                        "EOF marker line, or use --text \"...\"")
            content = "\n".join(content_lines)
            if content.startswith("\n"):
                content = content[1:]
            inline = content
        refuse = _file_write_refused(path)
        if refuse:
            return refuse
        try:
            parent = os.path.dirname(os.path.abspath(path))
            if parent and not os.path.isdir(parent):
                os.makedirs(parent, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(inline if inline is not None else "")
        except OSError as e:
            return f"Write failed: {e}"
        return f"Wrote {len(inline or '')} chars to {path}"
    if sub in ("exists", "isdir"):
        if not rest:
            return f"Usage: /file {sub} <path>"
        path = os.path.expanduser(rest.strip().strip('"').strip("'"))
        if sub == "exists":
            return "True" if os.path.exists(path) else "False"
        return "True" if os.path.isdir(path) else "False"
    return (f"Unknown /file subcommand '{sub}'. Usage: /file read|write|exists|isdir ...")


def _try_plugin_cmd(c, history=None, who=None):
    """Check if c is a plugin command and dispatch it, returning result or None."""
    c_stripped = c.strip()
    if not c_stripped:
        return None
    parts_split = c_stripped.split(None, 1)
    # A first-segment agent command whose compound line stayed whole
    # ("/subagents; sleep 480" — see _split_plugin_block) arrives with
    # the separator glued to the command word; strip it so the command
    # still dispatches instead of dying in the shell as
    # "/subagents: command not found".
    cmd_name = parts_split[0].lower().rstrip(';')
    cmd_args = parts_split[1] if len(parts_split) > 1 else ""
    # Handle /quantum from execute blocks (subagents use this)
    if cmd_name == '/quantum' or cmd_name == 'quantum':
        parts = cmd_args.split(None, 1)
        if not cmd_args:
            return str(_quantum)
        if ':' in cmd_args:
            kv = cmd_args.split(':', 1)
            key = kv[0].strip()
            val = kv[1].strip() if len(kv) > 1 else ""
            if not key:
                return "Quantum: key name cannot be empty. Usage: /quantum <key>:<value>"
            if val:
                _quantum.put(key, val)
                return f"Quantum: {key} = {val}"
            v = _quantum.get(key)
            # 'nothing set' phrasing avoids _cmd_succeeded's 'not found' match
            # — a normal quantum miss is not a command failure
            return f"Quantum: {key} = {v}" if v is not None else f"Quantum: nothing set for key f'{key}'"
        return "Usage: /quantum <key>:<value> or /quantum <key>:"
    if cmd_name in ('/board', 'board'):
        # Mission-scoped shared info board (expires at mission completion)
        arg = cmd_args.strip()
        if not arg:
            return mission_board_read()
        if arg.lower() in ("clear", "reset"):
            m = _ACTIVE_MISSION
            if not m or m.state != "active":
                return "Board: no active mission."
            try:
                with _MISSION_WS_LOCK:
                    with open(mission_board_path(m.id), "w", encoding="utf-8") as f:
                        f.write("# (board cleared)\n")
                return "Board: cleared."
            except OSError as e:
                return f"Board: clear failed ({e})."
        return mission_board_append(arg, who=(who or "agent"))
    # /cwd — the agent's working directory (get, set). Execute blocks
    # inherit the process cwd; /cwd set moves it and syncs the
    # persistent shell so state matches.
    if cmd_name in ('/cwd', 'cwd'):
        return _cwd_cmd_impl(cmd_args)
    # /file — structured file commands (no shell parsing; direct
    # open/read/write with encoding fallback and sane-bounds guards).
    if cmd_name in ('/file', 'file'):
        return _file_cmd_impl(cmd_args)
    # /ops — async operation records over the /bg store: list, status,
    # output (partial while running), cancel (SIGTERM→SIGKILL by pid).
    if cmd_name in ('/ops', 'ops'):
        return _ops_cmd_impl(cmd_args)
    # /missionask — a mission shard asks the operator a yes/no
    # question; it persists in the mission file (survives restart,
    # re-presented on /mission resume) until the operator answers
    # (/mission answer <todo-id> <text>).
    if cmd_name in ('/missionask', 'missionask'):
        question = cmd_args.strip()
        if not question:
            return "Usage: /missionask <question for the operator>"
        m = _ACTIVE_MISSION
        if not m or m.state != "active":
            return "Missionask: no active mission (mission shards only)."
        shard_id = (who or "").replace("shard_", "", 1) if who else ""
        tid = None
        for t in m.todos.values():
            if t.state == "running" and t.shard is not None and getattr(t.shard, "id", None) == shard_id:
                tid = t.id
                break
        if tid is None:
            # Fallback: first running step (missionask outside shards).
            running = [t for t in m.todos.values() if t.state == "running"]
            if running:
                tid = running[0].id
        if tid is None:
            return "Missionask: no running mission step to attach the question to."
        entry = {"todo": tid, "todo_label": m.todos[tid].label,
                 "question": question[:500], "asked_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        with _MISSION_LOCK:
            m.pending_approvals.append(entry)
            _mission_autosave(m)
        return ("Missionask: question recorded and pending operator approval "
                f"(step {tid}). Continue other work; check /board for the answer.")
    # Long-term memory from execute blocks — the SYSTEM_PROMPT advertises
    # /remember /recall /memories /forget as agent-usable; without routing
    # here they fell through to the shell (subagent audit finding).
    if cmd_name in ('/remember', 'remember'):
        if cmd_args:
            rest = cmd_args
            tags = []
            if ' --tag ' in rest:
                parts = rest.split(' --tag ', 1)
                rest = parts[0]
                tags = [t.strip() for t in parts[1].split(',') if t.strip()]
            mid = ltm_store(rest, source="agent", tags=tags)
            return f"Remembered as mem_{mid:07d} ({len(rest)} chars)."
        return "Usage: /remember <text> [--tag t1,t2]"
    if cmd_name in ('/recall', 'recall'):
        if cmd_args:
            results = ltm_search(cmd_args)
            if not results:
                return f"No memories matching f'{cmd_args}'"
            return "\n".join(f"mem_{int(r['id']):07d} [{r['score']}] {r['content'][:120]}"
                             for r in results)
        return "Usage: /recall <query>"
    if cmd_name in ('/memories', 'memories'):
        results = ltm_list(25)
        if not results:
            return "No long-term memories stored yet."
        return "\n".join(f"mem_{int(r['id']):07d} {r['timestamp'][:19]} {r['summary'][:70]}"
                         for r in results)
    if cmd_name in ('/forget', 'forget'):
        try:
            mid = int(cmd_args.strip().replace('mem_', ''))
            return f"Deleted mem_{mid:07d}." if ltm_delete(mid) else f"mem_{mid:07d} not found."
        except ValueError:
            return "Usage: /forget <id>  (e.g. /forget 42)"
    if cmd_name in ('/harness', 'harness'):
        sub = cmd_args.split(None, 1)[0].lower() if cmd_args else "show"
        if sub == "scan":
            return format_harnesses(ensure_harness_scan(force=True))
        if sub == "context":
            return harness_context()
        if sub == "path":
            return HARNESS_FILE
        if sub in ("delegate", "super"):
            task = cmd_args.split(None, 1)[1] if ' ' in cmd_args else ""
            if not task:
                return "Usage: /harness delegate <task>"
            ensure_harness_scan(force=False)
            sa = SubAgent(_harness_super_task(task))
            _ev = threading.Event()
            _res = run_cancelable_blocking(lambda: sa.run(cancel_event=_ev), message=f"harness subagent {sa.id}", cancel_event=_ev)
            if _res == AGENT_CANCELLED_RESPONSE:
                return (f"[Harness subagent {sa.id} cancelled by operator — partial result (if any)]\n"
                        f"{(sa.result or '')[:500]}")
            _quantum.put(f"harness_super_{sa.id}_result", sa.result)
            if sa.result:
                ltm_store(sa.result, source=f"harness_super_{sa.id}", summary=f"Harness super subagent: {task[:80]}", tags=["subagent", "harness"])
            return sa.result or "[Harness subagent returned no result]"
        return format_harnesses(load_harnesses())
    if cmd_name in ('/evolve', 'evolve'):
        sub = cmd_args.split(None, 1)[0].lower() if cmd_args else "context"
        if sub in ("on", "setup", "start", ""):
            global _EVOLVE_MODE
            ensure_harness_scan(force=False)
            ensure_startup_memory(refresh=True)
            refresh_memory_profile(save=True)
            ensure_evolve_files(force_baseline=(sub == "setup"), refresh_tools=True)
            _EVOLVE_MODE = True
            return f"Evolve mode is ON.\nDocs: {EVOLVE_DOC_FILE}\nTools: {EVOLVE_TOOL_FILE}\nBaseline: {EVOLVE_BASELINE_FILE}"
        if sub == "tools":
            return format_tool_scan(scan_available_tools())
        if sub in ("diff", "compare"):
            return evolve_diff()
        if sub in ("docs", "doc"):
            ensure_evolve_files(refresh_tools=False)
            return _safe_read(EVOLVE_DOC_FILE)[:4000]
        return evolve_context()
    if cmd_name in ('/extend', 'extend'):
        return extend_with_plugin(cmd_args, history=history)
    if cmd_name in ('/auto', 'auto'):
        sub = cmd_args.split(None, 1)[0].lower() if cmd_args else "list"
        subarg = cmd_args.split(None, 1)[1] if ' ' in cmd_args else ""
        if sub == "list":
            autos = automation_list()
            if not autos:
                return "No automations."
            return "\n".join(f"{a.get('id','')}: {a.get('description','')} status={a.get('status','')}" for a in autos)
        if sub == "run":
            # Synchronous in execute blocks: report the actual outcome —
            # "started" used to print even for missing/inactive ids.
            auto = automation_load(subarg)
            if not auto or auto.get("status") != "active":
                return (f"Automation {subarg} not found or not active. "
                        f"List available: /auto list")
            automation_execute(subarg)
            return f"Automation {subarg} executed (synchronously)."
        if sub in ("show", "delete", "pause", "resume"):
            return f"/auto {sub} is operator-only. Use /auto create <description> or /auto list|run."
        if sub == "create" and subarg:
            auto = automation_create_from_nl(subarg)
            if auto:
                return f"Automation created: {auto.get('description','')} type={auto.get('type')} id={auto.get('id')}"
            return "Failed to parse automation."
        if not cmd_args:
            return "No automations."
        auto = automation_create_from_nl(cmd_args)
        if auto:
            return f"Automation created: {auto.get('description','')} type={auto.get('type')} id={auto.get('id')}"
        return "Failed to parse automation."
    if cmd_name in ('/skill-list', 'skill-list'):
        skills = skill_list()
        if not skills:
            return "No skills."
        return "\n".join(f"{s.get('name','')}: {s.get('description','')[:80]}" for s in skills)
    if cmd_name in ('/skill-load', 'skill-load'):
        name = cmd_args.strip()
        if not name:
            return "Usage: /skill-load <name>"
        ok = skill_inject(name)
        return f"Skill f'{name}' loaded." if ok else f"Skill '{name}' not found."
    if cmd_name in ('/shard', 'shard'):
        parts = cmd_args.split(None, 1)
        sub = parts[0].lower() if parts else "show"
        rest = parts[1] if len(parts) > 1 else ""
        if sub == "show" or not sub:
            shard = read_promptshard()
            return json.dumps(shard, indent=2)
        if sub == "deploy":
            shard = read_promptshard()
            sa = shard_spawn_agent(shard)
            return f"Shard deployed as subagent {sa.id}." if sa else "Shard deploy failed."
        if sub == "set" and ':' in rest:
            k, v = rest.split(':', 1)
            shard = read_promptshard()
            shard[k.strip().lower()] = v.strip()
            write_promptshard(shard)
            return f"Shard field f'{k.strip()}' set."
        if sub == "secrets":
            secrets = _secrets_load()
            return json.dumps(secrets, indent=2) if secrets else "No secrets stored."
        if sub == "complete":
            shard = read_promptshard()
            shard["status"] = "completed"
            write_promptshard(shard)
            return "Shard marked complete."
        return f"Shard subcommand not available from execute blocks: {sub}"
    if cmd_name in ('/memory', 'memory'):
        sub = cmd_args.split(None, 1)[0].lower() if cmd_args else "startup"
        if sub in ("path", "paths"):
            return f"startup_memory={STARTUP_MEMORY_FILE}\nmemory_json={MEMORY_FILE}"
        return startup_memory_context(limit=3000)
    if cmd_name in ('/json', 'json'):
        path = cmd_args.strip()
        if not path:
            return "Usage: /json <file.json> [--key <path>] [--compact]"
        parts = path.split(None, 1)
        file_path = parts[0]
        key_path = ""
        compact = False
        rest = parts[1] if len(parts) > 1 else ""
        if '--key' in rest:
            kp_parts = rest.split('--key', 1)
            key_path = kp_parts[1].strip().split()[0] if kp_parts[1].strip() else ""
        if '--compact' in rest:
            compact = True
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            # Navigate to key path if specified
            if key_path:
                for k in key_path.split('.'):
                    if isinstance(data, dict):
                        data = data.get(k)
                    elif isinstance(data, list) and k.isdigit():
                        data = data[int(k)]
                    else:
                        return f"Key path f'{key_path}' not found in {file_path}"
                if data is None:
                    return f"Key f'{key_path}' not found in {file_path}"
            # Small files: pretty-print fully (up to 4000 chars)
            formatted = json.dumps(data, indent=2, ensure_ascii=False) if not compact else json.dumps(data, ensure_ascii=False)
            if len(formatted) <= 4000:
                return formatted
            # Large files: summarize structure
            if isinstance(data, dict):
                lines = [f"JSON object with {len(data)} keys:"]
                for k, v in list(data.items())[:20]:
                    vstr = json.dumps(v, ensure_ascii=False)
                    if len(vstr) > 100:
                        vstr = vstr[:97] + "..."
                    lines.append(f"  {k}: {vstr}")
                if len(data) > 20:
                    lines.append(f"  ... and {len(data) - 20} more keys")
                lines.append(f"\nFull size: {len(formatted)} chars. Use --key <path> to navigate, or --compact for raw.")
                return "\n".join(lines)
            elif isinstance(data, list):
                lines = [f"JSON array with {len(data)} items:"]
                for i, item in enumerate(data[:10]):
                    istr = json.dumps(item, ensure_ascii=False)
                    if len(istr) > 100:
                        istr = istr[:97] + "..."
                    lines.append(f"  [{i}]: {istr}")
                if len(data) > 10:
                    lines.append(f"  ... and {len(data) - 10} more items")
                lines.append(f"\nFull size: {len(formatted)} chars. Use --key <path> to navigate, or --compact for raw.")
                return "\n".join(lines)
            else:
                return formatted[:4000] + (f"\n... ({len(formatted)} chars total)" if len(formatted) > 4000 else "")
        except FileNotFoundError:
            return f"File not found: {file_path}"
        except json.JSONDecodeError as e:
            # Not valid JSON — show raw content if small
            try:
                with open(file_path, 'r', encoding='utf-8') as f:
                    raw = f.read()
                if len(raw) <= 2000:
                    return f"Not valid JSON ({e}): raw content:\n{raw}"
                return f"Not valid JSON ({e}): file is {len(raw)} chars. Use /cat or cat to read raw."
            except Exception:
                return f"Not valid JSON ({e})"
        except Exception as e:
            return f"Error reading {file_path}: {e}"
    if cmd_name in ('/delegate', 'delegate'):
        task = cmd_args.strip()
        if not task:
            return "Usage: /delegate <task>"
        task, provider = _split_task_provider(task)
        sa = SubAgent(task, provider=provider, max_steps=Config.SUBAGENT_MAX_STEPS)
        # Cancelable: run_cancelable_blocking drives the interjection
        # reader on the main thread, so Escape/Ctrl-P/typing work while a
        # sync delegate runs (the old direct sa.run() left the keyboard
        # dead for the whole subagent run).
        _ev = threading.Event()
        _res = run_cancelable_blocking(lambda: sa.run(cancel_event=_ev), message=f"subagent {sa.id}", cancel_event=_ev)
        if _res == AGENT_CANCELLED_RESPONSE:
            return (f"[Subagent {sa.id} cancelled by operator — partial result (if any)]\n"
                    f"{(sa.result or '')[:500]}")
        _quantum.put(f"subagent_{sa.id}_result", sa.result)
        if sa.result:
            ltm_store(sa.result, source=f"subagent_{sa.id}", summary=f"Subagent result: {sa.task[:80]}", tags=["subagent", "auto"])
        return f"[Subagent {sa.id} completed]\nTask: {cmd_args}\nResult: {(sa.result or '')[:2000]}"
    if cmd_name in ('/spawn', 'spawn'):
        task = cmd_args.strip()
        if not task:
            return "Usage: /spawn <task>"
        task, provider = _split_task_provider(task)
        sa = SubAgent(task, provider=provider, max_steps=Config.SUBAGENT_MAX_STEPS)
        sa.run_async()
        _quantum.put(f"subagent_{sa.id}_spawned", True)
        return (f"[Subagent {sa.id} spawned async (max {Config.SUBAGENT_MAX_STEPS} steps). "
                f"Wait for it with /wait {sa.id} — do NOT use `sleep` to wait. "
                f"Use /collect {sa.id} to get results; you will be notified when it completes.]")
    if cmd_name in ('/wait', 'wait'):
        return _wait_for_work(cmd_args, who=who)
    if cmd_name in ('/interject', 'interject'):
        return _interject_subagent(cmd_args)
    if cmd_name in ('/bg', 'bg'):
        cmd = cmd_args.strip()
        if not cmd:
            with _bg_lock:
                if not _BG_JOBS:
                    return "No background jobs. Start one with /bg <command>."
                lines = []
                for jid, job in list(_BG_JOBS.items()):
                    lines.append(f"  {job.status_str()}")
                return "\n".join(lines)
        # Optional per-job bound: '/bg <cmd> --timeout 7200' (idle-based —
        # output keeps it alive, silence kills it).
        _bg_timeout = None
        _m = re.search(r'\s+--timeout\s+(\d+)\s*$', cmd)
        if _m:
            _bg_timeout = max(1, int(_m.group(1)))
            cmd = cmd[:_m.start()].rstrip()
        job = BackgroundJob(cmd, timeout=_bg_timeout)
        job.start()
        return (f"[Background job {job.id} started: {cmd[:120]}\n"
                f"Timeout: silence for {job.timeout}s (output resets the clock).]\n"
                f"Keep working — you will be NOTIFIED with the result when it finishes "
                f"(no sleeping needed). Check /bg for status, /wait {job.id} to block until done.")
    if cmd_name in ('/collect', 'collect'):
        sid = cmd_args.strip()
        if not sid:
            return "Usage: /collect <subagent_or_job_id>"
        with _subagent_lock:
            sa = _SUBAGENTS.get(sid)
        if sa is None:
            # Background jobs collect through the same command.
            with _bg_lock:
                job = _BG_JOBS.get(sid)
            if job is not None:
                if not job.done:
                    return (f"Background job {sid} still running: {job.status_str()}\n"
                            f"Use /wait {sid} to block until it finishes — do NOT use sleep to wait.")
                return (f"[Background job {sid} result]\n"
                        f"{(job.result or job.error or '')[:800 if _LOW_RAM else 2000]}")
            # Forensics: results were lost because /collect POPPED the
            # record and a 300s GC reaped the rest before the main
            # agent's slow poll could collect. Keep records; publish to
            # quantum so anything collected once stays readable.
            v = _quantum.get(f"subagent_{sid}_result") or _quantum.get(f"bg_{sid}_result")
            if v:
                return (f"[{sid} record already collected — cached result]\n"
                        f"{str(v)[:2000]}")
            return (f"No subagent or background job with id f'{sid}'. Existing: /subagents, /bg. "
                    f"(Finished results persist in quantum as subagent_<id>_result / "
                    f"bg_<id>_result — read with /quantum {sid}_result:.)")
        if not sa.done:
            return (f"Subagent {sid} still running: {sa.status_str()}\n"
                    f"Use /wait {sid} to block until it finishes — do NOT use sleep to wait.")
        result = sa.result or ""
        _quantum.put(f"subagent_{sid}_result", sa.result[:4000] if sa.result else "")
        return f"[Subagent {sid} result]\n{result[:800 if _LOW_RAM else 2000]}"
    if cmd_name in ('/subagents', 'subagents'):
        # Deadlock fix (live report 2026-12-21): subagent_color() ->
        # viewable_sessions() acquires _subagent_lock — formatting the
        # lines INSIDE the with-block self-deadlocked the calling
        # thread (non-reentrant lock) and froze the whole swarm. Snapshot
        # the registry under the lock, format OUTSIDE it.
        with _subagent_lock:
            if not _SUBAGENTS:
                return "No subagents."
            items = list(_SUBAGENTS.items())
        lines = []
        for sid, sa in items:
            # Each subagent gets a distinct color (subagent_color) so
            # they're visually distinguishable in the listing and match
            # their session-browser tab color.
            sc = subagent_color(sid)
            lines.append(f"  {sc}{sa.status_str()}{RST}")
        return "\n".join(lines)
    reg_name = cmd_name[1:] if cmd_name.startswith('/') else cmd_name
    if registry.get(reg_name):
        # Pass the real history through: plugins called from execute
        # blocks used to get throwaway [] lists while the /extend
        # contract promises (args_str, history, cmd_log).
        return registry.dispatch_capture(reg_name, cmd_args, history=history)
    return None

def _tail_cmd_output(out):
    text = bytes(out).decode(errors="replace") if isinstance(out, bytearray) else str(out)
    return text[-4000:] if len(text) > 4000 else text

def _cap_result_for_model(result):
    """Head+tail window for command results fed to the model.

    The old `result[:_CMD_RESULT_CAP]` took the FIRST 1500 chars of an
    already tail-truncated (last-4000) output — the final ~2500 chars,
    where exit statuses and error summaries live, were never shown
    (audit finding 2026-11). The marker now discloses the skipped
    volume so the model knows to re-run with grep/head/tail instead of
    assuming a two-line gap."""
    if not result or len(result) <= _CMD_RESULT_CAP:
        return result
    head = result[:500]
    tail = result[-(_CMD_RESULT_CAP - 600):]
    skipped = len(result) - len(head) - len(tail)
    marker = (f"\n[... {skipped} chars in the middle truncated — re-run with "
              f"grep/head/tail/cat if you need the omitted part ...]\n")
    return head + marker + tail

def _result_digest(result):
    """Cheap identity probe for RepeatGuard.observe(): a command whose
    output keeps changing is making progress, not looping."""
    r = result or ''
    return (len(r), r[:120], r[-60:] if len(r) > 180 else '')

def _terminate_process(proc, use_killpg=True):
    try:
        if use_killpg and os.name == 'posix' and hasattr(os, 'killpg'):
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=1)
    except Exception:
        try:
            if use_killpg and os.name == 'posix' and hasattr(os, 'killpg'):
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except Exception:
            pass

def _can_cancel_foreground_input():
    if select is None or sys.platform == 'win32':
        return False
    if threading.current_thread() is not threading.main_thread():
        return False
    try:
        return sys.stdin.isatty()
    except Exception:
        return False

def _discover_display_env(environ=None, x_socket_dir='/tmp/.X11-unix',
                          runtime_dir=None):
    """Best-effort DISPLAY/XAUTHORITY discovery for headless SSH contexts.

    When prism32 runs over SSH while the machine's own desktop session is
    up (remote session 2026-12-18), every GUI launch — /fox, chromium,
    screenshot tools — died with 'no DISPLAY environment variable
    specified' and the agent had to hand-discover DISPLAY=:1 and
    XAUTHORITY=/run/user/1000/xauth_* to get Firefox Marionette working.
    Probe the standard sockets/paths and fill the gaps; never override
    values the operator already has."""
    if os.name != 'posix':
        return {}
    environ = os.environ if environ is None else environ
    if runtime_dir is None:
        runtime_dir = '/run/user/%d' % os.getuid()
    found = {}
    if not environ.get('DISPLAY'):
        try:
            xs = [f for f in os.listdir(x_socket_dir)
                  if f.startswith('X') and f[1:].isdigit()]
            if xs:
                # Highest display number: X0 is often the greeter/DM or
                # a leftover Xvfb; user desktop sessions land higher.
                found['DISPLAY'] = ':' + max(xs, key=lambda f: int(f[1:]))[1:]
        except OSError:
            pass
    if not environ.get('XAUTHORITY'):
        cands = []
        try:
            import glob as _glob
            cands.extend(sorted(_glob.glob(
                os.path.join(runtime_dir, 'xauth_*'))))
        except Exception:
            pass
        home_x = os.path.join(os.path.expanduser('~'), '.Xauthority')
        if os.path.isfile(home_x):
            cands.append(home_x)
        for c in cands:
            try:
                if os.access(c, os.R_OK):
                    found['XAUTHORITY'] = c
                    break
            except OSError:
                continue
    return found


def _child_env():
    """Child-process environment with $ROOT_PASS injected when configured,
    plus desktop DISPLAY/XAUTHORITY discovery when running headless (SSH)
    on a machine with a live desktop session (see _discover_display_env).

    The system prompt promises $ROOT_PASS to execute blocks; without this
    injection it was an undefined shell variable and every su/sudo the
    agent ran got an empty password."""
    if Platform.WINDOWS:
        if not Config.ROOT_PASS:
            return None
        env = dict(os.environ)
        env['ROOT_PASS'] = Config.ROOT_PASS
        return env
    extra = {}
    if Config.ROOT_PASS:
        extra['ROOT_PASS'] = Config.ROOT_PASS
    try:
        extra.update(_discover_display_env())
    except Exception:
        pass
    if not extra:
        return None
    env = dict(os.environ)
    env.update(extra)
    return env

_ROOT_PASS_PIPE_RE = re.compile(
    r'^\s*echo\s+([\'"]?)\$ROOT_PASS\1\s*\|\s*((?:sudo|su)\b.*)$', re.DOTALL)

# Sleep guard (forensics 2026-11): while subagents run, a long bare
# `sleep` is almost always a hand-rolled poll loop — one session burned
# ~13.6h in `sleep 480; /subagents` cycles. Cap it, teach /wait.
_SLEEP_CMD_RE = re.compile(r'^\s*sleep\s+([0-9]+(?:\.[0-9]+)?)([smhSMH]?)\s*$')
_SLEEP_UNITS = {'': 1.0, 's': 1.0, 'm': 60.0, 'h': 3600.0}

def _any_subagent_running():
    try:
        with _subagent_lock:
            return any(not sa.done for sa in _SUBAGENTS.values())
    except Exception:
        return False

def _maybe_cap_sleep(cmd):
    """Return (replacement_cmd, note) when cmd is a long bare sleep AND
    subagents are running; None otherwise."""
    if not _any_subagent_running():
        return None
    m = _SLEEP_CMD_RE.match(cmd or '')
    if not m:
        return None
    secs = float(m.group(1)) * _SLEEP_UNITS.get(m.group(2).lower(), 1.0)
    if secs <= 300:
        return None
    note = (f"[PRISM32] sleep capped from {int(secs)}s to 300s — subagents are "
            f"running. Do NOT sleep-poll Prism32 work: use `/wait` as a bare "
            f"execute block (optionally /wait <id>) to block until subagents/"
            f"background jobs finish — you are notified automatically on "
            f"completion. A bounded sleep for EXTERNAL processes (service "
            f"restarts, reboots) is fine and uncapped up to 300s.")
    return "sleep 300", note

# ── Persistent shell (terminal parity) ─────────────────────────────
# One long-lived shell process whose state (cwd, exports, env vars,
# background daemons) survives across execute blocks. Opt-in via
# `/shell persistent on`; default OFF keeps the historic one-Popen-
# per-command path untouched. Blocks are sentinel-framed:
#   <cmd>
#   echo "__P32_EXIT_$?"
#   echo "__P32_SENTINEL_<uuid>__"
# Output is read until the sentinel line appears (per-block IDLE
# timeout; output resets the clock like run_cmd's deadline). Escape/
# watchdog cancellation kills the BLOCK by signalling the command's
# own process group (bash runs with `set -m` + `trap ':' INT` so
# foreground jobs get their own pgid AND the shell survives the job's
# SIGINT death) — never the shell itself. Degradation: without job
# control (plain sh fallback, PowerShell) a cancel kills the shell,
# which respawns cleanly on the next block; the killed block is
# marked UNCERTAIN either way (see UNCERTAIN_EFFECT_MARKER).
_PSHELL = None                    # live subprocess.Popen for the shell
_PSHELL_MODE = False              # /shell persistent on|off (default off)
_PSHELL_LOCK = threading.RLock()  # one block at a time through the shell
_PSHELL_BLOCK_IDLE_TIMEOUT = 30.0  # idle read timeout per block (tests patch)
_PSHELL_SHELL_EXE = None          # chosen shell executable
_PSHELL_IS_BASH = False           # job-control tricks available
_PSHELL_IS_PWSH = False           # Windows PowerShell framing
_PSHELL_SINK = bytearray()        # rolling stdout accumulator (reader thread)
_PSHELL_SINK_LOCK = threading.Lock()
_PSHELL_READER_EOF = threading.Event()

UNCERTAIN_EFFECT_MARKER = ("[UNCERTAIN EFFECT — the command was killed "
                           "mid-run; inspect state before retrying]")

def _result_is_uncertain(result):
    """True when a command result carries the uncertain-effect marker
    (killed by TIMEOUT or Escape mid-run — the change may or may not
    have applied; inspect before re-running)."""
    return UNCERTAIN_EFFECT_MARKER in (result or "")

def _mark_uncertain(result):
    out = (result or "").rstrip()
    if UNCERTAIN_EFFECT_MARKER in out:
        return out
    return (out + "\n" + UNCERTAIN_EFFECT_MARKER) if out else UNCERTAIN_EFFECT_MARKER

def _pshell_pick():
    """Choose the persistent shell executable. bash > sh on POSIX
    (bash gets job control for clean block-cancels); PowerShell on
    Windows."""
    if Platform.WINDOWS:
        for exe in ("powershell.exe", "pwsh.exe", "powershell", "pwsh"):
            path = shutil.which(exe)
            if path:
                return path, False, True
        return None, False, False
    for exe in ("bash", "sh"):
        path = shutil.which(exe)
        if path:
            return path, (os.path.basename(path) == "bash"), False
    return None, False, False

def _pshell_reader_loop(proc, eof_event):
    """Read the shell's stdout forever into the rolling sink. One thread
    per shell (cross-platform: no select-on-pipe needed; the sentinel
    scan happens in the block loop). Sets ITS OWN eof event — a stale
    reader from a dead shell must never trip the replacement's event.

    Never trims the sink — trimming would shift block positions
    mid-flight; _pshell_block trims between blocks instead (it owns the
    lock and no block is reading then)."""
    while True:
        try:
            data = os.read(proc.stdout.fileno(), 65536)
        except (OSError, ValueError):
            data = b""
        if data:
            with _PSHELL_SINK_LOCK:
                _PSHELL_SINK.extend(data)
        if not data:
            eof_event.set()
            break

def _pshell_spawn():
    """(Re)start the persistent shell. Lazy: first persistent block, or
    after the previous shell died. Returns the Popen or None."""
    global _PSHELL, _PSHELL_SHELL_EXE, _PSHELL_IS_BASH, _PSHELL_IS_PWSH, _PSHELL_SINK, _PSHELL_READER_EOF
    exe, is_bash, is_pwsh = _pshell_pick()
    if not exe:
        return None
    kwargs = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        # stderr merges into stdout — same contract as run_cmd's
        # stderr=subprocess.STDOUT, and job-control notices stay visible.
        "stderr": subprocess.STDOUT,
        "bufsize": 0,
        "env": _child_env(),
    }
    if os.name == "posix":
        # Own session/group: SIGINT to a command's group can never hit
        # us, and killing the shell on shutdown never hits the parent.
        kwargs["start_new_session"] = True
    try:
        if is_pwsh:
            proc = subprocess.Popen([exe, "-NoProfile", "-NoLogo", "-NoExit",
                                     "-Command", "-"], **kwargs)
        else:
            proc = subprocess.Popen([exe], **kwargs)
    except OSError:
        return None
    if is_bash:
        # Job control: each foreground job gets its OWN process group
        # (cancellable by pgid), and the INT trap keeps bash alive when
        # a foreground job dies from SIGINT (non-interactive bash
        # otherwise exits with the job — verified experimentally).
        try:
            proc.stdin.write(b"set -m\ntrap ':' INT\n")
            proc.stdin.flush()
        except (OSError, ValueError):
            pass
    with _PSHELL_SINK_LOCK:
        del _PSHELL_SINK[:]
    # Fresh EOF event per shell: the previous shell's reader thread may
    # still be waking up from its broken pipe — its event must not be
    # mistaken for THIS shell dying.
    _PSHELL_READER_EOF = threading.Event()
    _reader = threading.Thread(target=_pshell_reader_loop, args=(proc, _PSHELL_READER_EOF), daemon=True)
    _reader.start()
    _PSHELL = proc
    _PSHELL_SHELL_EXE = exe
    _PSHELL_IS_BASH = is_bash
    _PSHELL_IS_PWSH = is_pwsh
    return proc

def _pshell_alive():
    return _PSHELL is not None and _PSHELL.poll() is None

def _pshell_ensure():
    """Return a live shell Popen, spawning lazily; None if impossible."""
    if _pshell_alive():
        return _PSHELL
    _pshell_kill()
    return _pshell_spawn()

def _pshell_kill():
    """Kill the persistent shell (it is ours — always was)."""
    global _PSHELL
    proc = _PSHELL
    _PSHELL = None
    if proc is None:
        return
    try:
        if os.name == "posix":
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except (OSError, PermissionError):
                proc.terminate()
        else:
            proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=2)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.stdin.close()
    except Exception:
        pass
    try:
        proc.stdout.close()
    except Exception:
        pass

def _pshell_shutdown():
    """Session-end hook: /exit, EOF, SIGTERM, atexit."""
    with _PSHELL_LOCK:
        _pshell_kill()

def _pshell_set_mode(enabled):
    """/shell persistent on|off — toggle routing. Returns the new mode."""
    global _PSHELL_MODE
    _PSHELL_MODE = bool(enabled)
    if not _PSHELL_MODE:
        # Off restores the old path exactly: no shell lingers.
        _pshell_shutdown()
    return _PSHELL_MODE

def _pshell_status():
    """/shell persistent status line: pid, cwd, env count."""
    if not _PSHELL_MODE:
        return ("Persistent shell: OFF (execute blocks run one Popen per "
                "command). /shell persistent on to enable.")
    if not _pshell_alive():
        return ("Persistent shell: ON (idle — starts on the first execute "
                f"block). Shell: {_PSHELL_SHELL_EXE or 'auto'}")
    proc = _PSHELL
    cwd = "(unknown)"
    env_count = "(unknown)"
    try:
        cwd = os.readlink("/proc/%d/cwd" % proc.pid)
    except Exception:
        pass
    try:
        with open("/proc/%d/environ" % proc.pid, "rb") as f:
            env_count = str(len([e for e in f.read().split(b"\0") if e]))
    except Exception:
        pass
    return (f"Persistent shell: ON — pid {proc.pid}, shell "
            f"{_PSHELL_SHELL_EXE}, cwd {cwd}, env vars {env_count}, "
            f"block idle timeout {_PSHELL_BLOCK_IDLE_TIMEOUT}s")

def _pshell_frame(cmd, sentinel):
    """Sentinel-framed command text for the current shell dialect."""
    if _PSHELL_IS_PWSH:
        return ("%s\nWrite-Output \"__P32_EXIT_$LASTEXITCODE\"\n"
                "Write-Output \"%s\"\n" % (cmd, sentinel))
    return ("%s\necho \"__P32_EXIT_$?\"\necho \"%s\"\n" % (cmd, sentinel))

def _pshell_find_cmd_pgids(shell_pid):
    """Process groups of the shell's live children that are NOT the
    shell's own group = the currently running block's job (bash `set
    -m`). Returns a list of pgids. Linux /proc first, then ps(1)."""
    pgids = []
    try:
        import glob as _glob
        for stat_path in _glob.glob("/proc/[0-9]*/stat"):
            try:
                pid = int(stat_path.split("/")[2])
                with open(stat_path, "r") as f:
                    stat = f.read()
                rp = stat.rindex(")")
                fields = stat[rp + 2:].split()
                ppid, pgrp = int(fields[1]), int(fields[2])
                if ppid == shell_pid and pgrp != shell_pid:
                    pgids.append(pgrp)
            except (ValueError, IndexError, OSError):
                continue
        if pgids:
            return pgids
    except Exception:
        pass
    # ps(1) fallback (BSD/macOS/Solaris)
    try:
        out = subprocess.run(["ps", "-o", "pid,ppid,pgid", "-ax"],
                             capture_output=True, text=True, timeout=5).stdout
        for ln in out.splitlines()[1:]:
            parts = ln.split()
            if len(parts) >= 3 and parts[1] == str(shell_pid) and parts[2] != str(shell_pid):
                pgids.append(int(parts[2]))
    except Exception:
        pass
    return pgids

def _pshell_interrupt_block(proc):
    """Kill the RUNNING BLOCK, not the shell: SIGINT the command's own
    process group (bash job control gives it one), escalating to
    SIGKILL. Without job control (sh fallback / PowerShell) the block
    cannot be separated — kill the shell; it respawns on next use and
    the block is marked uncertain either way."""
    if os.name != "posix":
        _pshell_kill()
        return True  # shell sacrificed
    try:
        pgids = _pshell_find_cmd_pgids(proc.pid)
    except Exception:
        pgids = []
    if not pgids:
        # No separate group (no job control): the job runs in the
        # shell's group — signalling it would kill the shell. Kill the
        # direct children by pid, sparing the shell itself.
        sacrificed = False
        killed_any = False
        try:
            out = subprocess.run(["ps", "-o", "pid,ppid", "-ax"],
                                 capture_output=True, text=True, timeout=5).stdout
            for ln in out.splitlines()[1:]:
                parts = ln.split()
                if len(parts) >= 2 and parts[1] == str(proc.pid):
                    try:
                        os.kill(int(parts[0]), signal.SIGKILL)
                        killed_any = True
                    except OSError:
                        pass
        except Exception:
            pass
        if not killed_any:
            _pshell_kill()
            sacrificed = True
        return sacrificed
    for pgid in pgids:
        try:
            os.kill(-pgid, signal.SIGINT)
        except OSError:
            pass
    return False

def _pshell_block(cmd, timeout=None):
    """Run one command through the persistent shell. Returns the framed
    output (sentinels stripped) or None when the persistent shell is
    unavailable (caller falls back to the normal run_cmd path)."""
    global _PSHELL
    with _PSHELL_LOCK:
        proc = _pshell_ensure()
        if proc is None:
            return None
        import uuid as _uuid
        sentinel = "__P32_SENTINEL_%s__" % _uuid.uuid4().hex
        frame = _pshell_frame(cmd, sentinel)
        try:
            proc.stdin.write(frame.encode("utf-8", "replace"))
            proc.stdin.flush()
        except (OSError, ValueError):
            # Shell died since last block (operator `exit`, crash):
            # respawn once and retry; state was lost with it.
            _pshell_kill()
            proc = _pshell_spawn()
            if proc is None:
                return None
            try:
                proc.stdin.write(frame.encode("utf-8", "replace"))
                proc.stdin.flush()
            except (OSError, ValueError):
                return None
        is_main = threading.current_thread() is threading.main_thread()
        use_interjection = _can_cancel_foreground_input()
        # Mirror run_cmd: only the main thread may clear a pending
        # cancel at block start (a subagent clearing it would wipe the
        # operator's Escape for the main agent).
        if is_main:
            clear_agent_cancel()
        idle = float(_PSHELL_BLOCK_IDLE_TIMEOUT)
        if timeout:
            idle = min(idle, float(timeout))
        sentinel_bytes = sentinel.encode("utf-8")
        exit_re = re.compile(r'^__P32_EXIT_(-?\d+)$')
        with _PSHELL_SINK_LOCK:
            # Trim BETWEEN blocks (we hold the shell lock — no reader
            # position can shift): drop everything but the last 64KB so
            # daemon chatter never grows memory unbounded.
            if len(_PSHELL_SINK) > 262144:
                del _PSHELL_SINK[:len(_PSHELL_SINK) - 65536]
            start_pos = len(_PSHELL_SINK)
        killed_reason = None      # None | 'timeout' | 'escape' | 'died'
        if use_interjection:
            _interjection_start()
        if is_main:
            _footer_animate_start(state="executing", tool_name=cmd[:40])
        try:
            last_len = start_pos
            deadline = time.time() + idle
            while True:
                if use_interjection and select is not None:
                    readable, _, _ = select.select([sys.stdin], [], [], 0.05)
                    if readable:
                        inj = _interjection_poll()
                        if inj is _INTERJECTION_CANCEL:
                            request_agent_cancel()
                            killed_reason = "escape"
                            break
                if agent_cancel_requested():
                    killed_reason = "escape"
                    break
                with _PSHELL_SINK_LOCK:
                    cur_len = len(_PSHELL_SINK)
                    tail = bytes(_PSHELL_SINK[max(start_pos, cur_len - 1024):])
                if cur_len != last_len:
                    # IDLE-based timeout: any output resets the clock.
                    last_len = cur_len
                    deadline = time.time() + idle
                if sentinel_bytes in tail:
                    break
                if _PSHELL_READER_EOF.is_set():
                    killed_reason = "died"
                    break
                if time.time() > deadline:
                    killed_reason = "timeout"
                    break
                time.sleep(0.05)
        finally:
            if is_main:
                _footer_animate_stop()
            if use_interjection:
                _interjection_stop()
        shell_died = False
        if killed_reason in ("timeout", "escape"):
            _pshell_interrupt_block(proc)
            # Grace-read: the shell should print the job's exit status
            # and the sentinel after the interrupt.
            grace = time.time() + 5.0
            while time.time() < grace:
                with _PSHELL_SINK_LOCK:
                    cur_len = len(_PSHELL_SINK)
                    tail = bytes(_PSHELL_SINK[max(start_pos, cur_len - 1024):])
                if sentinel_bytes in tail:
                    break
                if _PSHELL_READER_EOF.is_set():
                    break
                time.sleep(0.05)
        if not _pshell_alive():
            shell_died = True
        with _PSHELL_SINK_LOCK:
            cur_len = len(_PSHELL_SINK)
            if sentinel_bytes in bytes(_PSHELL_SINK[max(start_pos, cur_len - 1024):]):
                end_hint = bytes(_PSHELL_SINK).find(sentinel_bytes, start_pos)
                if end_hint == -1:
                    end_hint = cur_len
                raw = bytes(_PSHELL_SINK[start_pos:end_hint])
            else:
                raw = bytes(_PSHELL_SINK[start_pos:cur_len])
        text = raw.decode("utf-8", "replace")
        # Strip frame plumbing: the sentinel line and __P32_EXIT_N lines.
        lines = [ln for ln in text.split("\n")
                 if ln.strip() != sentinel and not exit_re.match(ln.strip())]
        text = "\n".join(lines).strip("\n")
        if killed_reason in ("timeout", "escape", "died") or shell_died:
            reason_txt = {"timeout": "[TIMEOUT] persistent-shell block idle-killed",
                          "escape": "[CANCELLED] persistent-shell block stopped by Escape",
                          "died": "[ERROR] persistent shell died mid-block"}[killed_reason or "died"]
            if shell_died and killed_reason is None:
                reason_txt = "[ERROR] persistent shell died mid-block"
            text = _mark_uncertain((text + "\n" + reason_txt).strip())
            if shell_died:
                # Next block respawns it cleanly.
                _pshell_kill()
        return _tail_cmd_output(bytearray(text, "utf-8"))

def run_cmd(cmd, timeout=None, proc_info=None, output_sink=None):
    """Run a shell command and return its captured output.

    proc_info: optional dict run_cmd fills with live process facts
        ("pid", "returncode") — /ops uses it to cancel ops BY PID.
    output_sink: optional bytearray that receives output AS IT ARRIVES
        (partial output is readable while the command runs)."""
    global _INTERJECTION_RESULT
    if timeout is None:
        timeout = Config.CMD_TIMEOUT
    if Config.ROOT_PASS and not Platform.WINDOWS:
        # The system prompt's documented idiom `echo "$ROOT_PASS" | su ...`
        # can never work through a pipe — su reads the password from the
        # tty, not stdin, on Linux and BSD alike. Rewrite it to the bare
        # command so the _pty_su_root router below feeds the password
        # through a real pty.
        _m = _ROOT_PASS_PIPE_RE.match(cmd)
        if _m:
            cmd = _m.group(2)
    _cap = _maybe_cap_sleep(cmd)
    if _cap:
        _out = run_cmd(_cap[0], timeout)
        return (_out + "\n" + _cap[1]).strip()
    try:
        if Config.ROOT_PASS and re.match(r'\s*(sudo|su)\b', cmd) and not Platform.WINDOWS:
            return _pty_su_root(cmd, timeout)

        # Persistent shell routing (/shell persistent on): the block
        # goes through the long-lived shell so cd/export/env/daemons
        # survive across execute blocks. None = shell unavailable →
        # the normal path below (default mode never reaches this).
        if _PSHELL_MODE:
            _ps = _pshell_block(cmd, timeout)
            if _ps is not None:
                if output_sink is not None:
                    try:
                        output_sink.extend(_ps.encode("utf-8", "replace"))
                    except Exception:
                        pass
                return _ps

        is_main = threading.current_thread() is threading.main_thread()
        use_interjection = _can_cancel_foreground_input()
        # Enable Popen-based cancellation for main thread with tty, and for
        # any non-main POSIX thread so subagents can be cancelled mid-command.
        can_poll_cancel = use_interjection or (not is_main and os.name == 'posix' and select is not None)

        if can_poll_cancel:
            # (was `and is_main` — subagent threads fell to the raw
            # subprocess.run fallback with a TOTAL-wall timeout: long
            # streaming builds inside subagents were killed mid-work at
            # exactly CMD_TIMEOUT. The Popen path's inner guards are already
            # is_main-scoped; timers audit 2026-11.)
            # Only the main thread may clear a pending cancel — a subagent
            # clearing it wipes the operator's Escape for the main agent.
            if is_main:
                clear_agent_cancel()
            out = bytearray()
            popen_kwargs = {
                "shell": True,
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "env": _child_env(),
            }
            # Only use start_new_session in main thread so that killpg
            # works for group termination during cancellation. Subagent
            # threads do not need process-group cleanup on their own.
            if os.name == 'posix' and is_main:
                popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(cmd, **popen_kwargs)
            if proc_info is not None:
                proc_info["pid"] = proc.pid
            _start_t = time.time()
            deadline = _start_t + timeout
            # Runaway ceiling: idle-based timeouts make a chatty build
            # effectively unbounded; this bounds total wall time at 4x
            # the configured timeout (>= 1h) so a degenerate infinite
            # streamer still dies.
            _hard_ceiling = _start_t + max(timeout * 4, 3600)
            if use_interjection:
                _interjection_start()
            if is_main:
                _footer_animate_start(state="executing", tool_name=cmd[:40])
            try:
                while True:
                    # Unified select: poll both stdout and stdin simultaneously
                    fds = []
                    if proc.stdout is not None:
                        fds.append(proc.stdout)
                    if use_interjection:
                        fds.append(sys.stdin)

                    readable, _, _ = select.select(fds, [], [], 0.05)

                    # Handle interjection FIRST (user input takes priority)
                    if use_interjection and sys.stdin in readable:
                        inj = _interjection_poll()
                        if inj is _INTERJECTION_CANCEL:
                            request_agent_cancel()
                            _terminate_process(proc, use_killpg=is_main)
                            output = _tail_cmd_output(out)
                            suffix = ("\n" + output) if output else ""
                            return _mark_uncertain(f"[CANCELLED] Command stopped by Escape{suffix}")

                    # Check for cancel request (works for both main and subagent)
                    if agent_cancel_requested():
                        request_agent_cancel()
                        _terminate_process(proc, use_killpg=is_main)
                        output = _tail_cmd_output(out)
                        suffix = ("\n" + output) if output else ""
                        return _mark_uncertain(f"[CANCELLED] Command stopped by Escape{suffix}")

                    # Handle command output
                    if proc.stdout in readable:
                        data = os.read(proc.stdout.fileno(), 4096)
                        if data:
                            out.extend(data)
                            if output_sink is not None:
                                try:
                                    output_sink.extend(data)
                                except Exception:
                                    pass
                            # IDLE-based timeout (timers audit 2026-11): a
                            # healthy streaming build is effectively unbounded
                            # — the old total-wall deadline killed `make -j`,
                            # docker pulls and adb flashes at exactly 600s
                            # mid-work. The deadline now resets on every byte;
                            # only a command that goes SILENT for the timeout
                            # (or hits the 4x runaway ceiling) is killed.
                            deadline = time.time() + timeout

                    if proc.poll() is not None:
                        if proc.stdout is not None:
                            while True:
                                readable, _, _ = select.select([proc.stdout], [], [], 0)
                                if not readable:
                                    break
                                data = os.read(proc.stdout.fileno(), 4096)
                                if not data:
                                    break
                                out.extend(data)
                                if output_sink is not None:
                                    try:
                                        output_sink.extend(data)
                                    except Exception:
                                        pass
                        break
                    if time.time() > deadline or time.time() > _hard_ceiling:
                        _terminate_process(proc, use_killpg=is_main)
                        output = _tail_cmd_output(out)
                        suffix = ("\n" + output) if output else ""
                        _why = "went silent for" if time.time() > deadline else "hit the hard ceiling of"
                        _lim = timeout if time.time() > deadline else (_hard_ceiling - _start_t)
                        return _mark_uncertain(f"[TIMEOUT] Command {_why} {_lim}s{suffix}")
            finally:
                if is_main:
                    _footer_animate_stop()
                if use_interjection:
                    _interjection_stop()
                try:
                    if proc.poll() is None:
                        _terminate_process(proc, use_killpg=is_main)
                except Exception:
                    pass
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
                if proc_info is not None:
                    try:
                        proc_info["returncode"] = proc.returncode
                    except Exception:
                        pass
            return _tail_cmd_output(out)
        result = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                                timeout=timeout, env=_child_env())
        out = result.stdout + result.stderr
        if proc_info is not None:
            proc_info["returncode"] = result.returncode
        if output_sink is not None:
            try:
                output_sink.extend(out.encode("utf-8", "replace"))
            except Exception:
                pass
        return out[-4000:] if len(out) > 4000 else out
    except subprocess.TimeoutExpired:
        return _mark_uncertain(f"[TIMEOUT] Command exceeded {timeout}s")
    except Exception as e:
        return f"[ERROR] {e}"

def cmd_result(cmd, output, success=True, color=None):
    """One command + result block. `color` recolors the command accent for
    subagent turns (their palette color); None keeps the main agent's exact
    current format. Output lines stay dim either way."""
    t = T()
    # Failures keep the universal err color (a semantic signal); success
    # accents follow the agent's palette when given.
    c = t['err'] if not success else (color if color else t['bright'])
    icon = "+" if success else "!"
    tw = _terminal_width()
    # Truncate long commands to terminal width
    cmd_display = cmd[:tw-6] + (RST + t['dim'] + '…' if len(cmd) > tw-6 else '')
    # Whole block under stdout_lock (live report 2026-12-21): subagent
    # threads print viz.status warnings while the main agent renders a
    # multi-line result — unlocked prints interleaved MID-BLOCK (a
    # 'Provider rejected tools' warning spliced into the /spawn notice's
    # sentence). One lock, one coherent block.
    with stdout_lock:
        _close_open_stream_line()
        print(f"{c} {icon} {cmd_display}{RST}")
        for line in output.split('\n')[:25]:
            # Truncate long output lines to terminal width
            if len(line) > tw - 2:
                print(f"  {DIM}{line[:tw-4]}…{RST}")
            else:
                print(f"  {DIM}{line}{RST}")
        if output.count('\n') > 25:
            print(f"  {DIM}... ({output.count(chr(10)) + 1} lines){RST}")

# ── Quantum Entanglement Shared Context ─────────────────────
# Purely in-memory, thread-safe shared KV cache for cross-agent state.
# NOT persisted to disk: the main agent and all subagents share the single
# module-level _quantum instance below via a threading.Lock. Charging this
# to a file would introduce disk I/O latency and cross-thread races, which
# defeats the "shared brain" design (see README: quantum context is in-memory).
class QuantumContext:
    """In-memory shared key-value context for all agents (main + subagents).

    Thread-safe: all reads/writes are guarded by ``self._lock``. Holds no
    reference to any on-disk file; state lives only for the process lifetime
    and is intentionally not persisted across restarts.
    """
    def __init__(self):
        self._data = {}
        self._lock = threading.Lock()
        self._used = False

    def put(self, key, value):
        with self._lock:
            self._data[key] = value
            self._used = True
        # Show indicator in footer on next redraw
        return key

    def get(self, key, default=None):
        with self._lock:
            val = self._data.get(key, default)
            if val is not None:
                self._used = True
            return val

    # Feature 4 (quantum latest turn): the `latest_turn` key always holds the
    # most recent turn's output from the main agent — including intermediate
    # results — so swarming subagents can read the freshest state via
    # /quantum latest_turn: (not just the final findings).
    LATEST_TURN_KEY = "latest_turn"

    def set_latest_turn(self, text):
        """Refresh the rolling latest-turn buffer. Empty output never
        clobbers the last real value. Returns the stored text or None."""
        t = str(text or "").strip()
        if not t:
            return None
        self.put(self.LATEST_TURN_KEY, t[:8000])
        return t[:8000]

    def get_latest_turn(self):
        """The most recent turn's output (None when no turn completed yet)."""
        return self.get(self.LATEST_TURN_KEY)

    def delete(self, key):
        with self._lock:
            return self._data.pop(key, None)

    def items(self):
        with self._lock:
            return dict(self._data)

    def merge(self, data):
        with self._lock:
            self._data.update(data)
            self._used = True

    def clear(self):
        with self._lock:
            self._data.clear()

    def was_used(self):
        with self._lock:
            u = self._used
            self._used = False
            return u

    def is_used(self):
        """Non-consuming check — build_context must not race the footer's
        redraws for the consuming was_used() flag, or the main agent's
        system prompt intermittently loses the quantum block."""
        with self._lock:
            return self._used

    def __str__(self):
        with self._lock:
            if not self._data:
                return "(empty)"
            # 240 chars starved cross-agent transfers (results were
            # stored full but displayed near-empty). 1500 keeps prompts
            # sane while carrying the useful part of a result.
            return "\n".join(f"  {k}: {str(v)[:1500]}" for k, v in self._data.items())

_quantum = QuantumContext()


def _update_latest_turn(text):
    """Publish the main agent's newest turn output to quantum as
    `latest_turn` (Feature 4). Called whenever the main agent completes a
    turn/step so subagents can read it via /quantum latest_turn:"""
    return _quantum.set_latest_turn(text)
_SUBAGENTS = {}  # id -> SubAgent instance
# RLock (deadlock fix, live report 2026-12-21): subagent_color() ->
# viewable_sessions() re-acquires this lock; with a plain Lock the
# /subagents agent command held it across subagent_color() and the
# calling thread deadlocked ON ITSELF — every other thread (subagent
# streams, run_cmd sleep-caps, the reaper) piled onto the dead lock and
# the whole app froze with 2+ agents running. Reentrant so a same-thread
# nested acquire can never hang again (callers still snapshot-then-
# format outside the lock — see /subagents handlers).
_subagent_lock = threading.RLock()
_next_sa_id = 0

def _get_subagent_system_prompt():
    return """You are a Prism32 subagent. You have FULL bash access via:
```execute
command here
```

You are working on a subtask delegated by the main agent. Work autonomously step by step.

CRITICAL: You MUST use ```execute blocks to run commands. Do NOT use  <|tool_calls_section_begin|> , function calls, JSON tool schemas, or any other format. ONLY use ```execute blocks.

You can chain multiple commands in a single execute block using && or ; or pipes.

A shared quantum context is available between ALL agents (main + subagents). Read from it using:
```execute
/quantum
```
Write to it using:
```execute
/quantum <key>:<value>
```
Read a specific key using:
```execute
/quantum <key>:
```

Commands available inside execute blocks:
- Any shell command (the normal path).
- /delegate <task> [--provider <name>] (spawn a synchronous sub-subagent).
- /spawn <task> [--provider <name>] (spawn an async sub-subagent).
- /wait [ids] [--timeout <sec>] (block until sub-subagents/background jobs finish — NEVER use sleep to wait).
- /interject <id> <message> (steer a running sub-subagent mid-task without killing it).
- /bg <command> (run a long command in the background; the result is pushed to you on completion).
- /collect <id> (retrieve async sub-subagent / background-job results).
- /subagents (list running/completed sub-subagents).
- /remember <text> (store findings in long-term memory, persists across sessions).
- /recall <query> (search past memories from any agent).
- /forget <id> (delete a memory).
- /memories (list recent memories).
- /auto <text>, /auto list, /auto run <id> (create/list/run automations).
- /skill-list, /skill-load <name> (view and activate skills).
- /shard show, /shard deploy, /shard set <k>:<v>, /shard secrets, /shard complete (manage promptshards).
- /harness scan (detect external AI CLIs), /harness delegate <task> (super subagent).
- /evolve on, /evolve tools, /evolve diff, /evolve docs, /evolve context (self-repair/tools).
- /extend temp <goal>, /extend permanent <goal>, /extend prompt (plugin generation).
- /memory path, /memory paths (locate memory files).
- /json <file> [--key <path>] [--compact] (read JSON files with pretty-printing).
- /board <text> (mission shards only — post/read the shared mission info board).
- /cwd [get] | /cwd set <path> (show or move the agent working directory; execute blocks inherit it).
- /file read <path> [--limit N] [--offset N] | /file write <path> (heredoc until EOF line, or --text) | /file exists <path> | /file isdir <path>.
- /ops [list] | /ops status <id> | /ops output <id> | /ops cancel <id> (async operation records over /bg jobs).
- /missionask <question> (mission shards — ask the operator; persists across restarts).

Detected external AI harnesses are listed in context. If useful, inspect their help first and use them through execute blocks.

When your task is complete, give a concise summary of what you did and what you found. This summary becomes your result, which the main agent will read.
"""

_MAIN_REPEAT_GUARD = None  # created in main(); reset per user turn


class _RepeatGuard:
    """Breaks degenerate agent loops: the same execute-block command,
    re-emitted unchanged round after round, must not burn the entire
    step budget. Nudges after NUDGE_AT identical runs, force-stops after
    STOP_AT.

    Session forensics (2026-11): the exact-match form never fired —
    the model varied `sleep 480; /subagents` into `sleep 540; /subagents`
    and polled for 13+ hours. Numbers are now normalized before
    comparing, so only the argument VALUES may differ. observe() further
    resets the count when the identical command's OUTPUT changes (timers
    audit 2026-11) — changing output is progress, not a loop.

    Loop-guard relaxation (UX fix 2026-12): the old 3/5 thresholds killed
    long-running tasks that legitimately re-ran similar steps. The
    thresholds are now far away (NUDGE_AT=100 / STOP_AT=200) and only the
    EXACT same command producing the EXACT same result trips the fast
    path (not similar steps — digit variants just feed the backstop
    counter). Two-strike policy on that fast path: the first occurrence
    is a WARNING, the second occurrence stops the loop."""
    NUDGE_AT = 100
    STOP_AT = 200

    _RE_NUM = re.compile(r'\d+')

    def __init__(self):
        self.last = None
        self.count = 0
        self.last_digest = None
        self.prev_raw = None     # exact command of the last completed run
        self.prev_result = None  # exact result digest of that run
        self.occurrences = 0     # exact cmd+result repeat count (two-strike)

    def reset(self):
        self.last = None
        self.count = 0
        self.last_digest = None
        self.prev_raw = None
        self.prev_result = None
        self.occurrences = 0

    @classmethod
    def normalize(cls, cmd):
        """Blank out digit runs and drop whitespace so `sleep 480;
        /subagents`, `sleep 540; /subagents` and `sleep 300 ; /subagents`
        all compare equal (whitespace is not semantic for loop identity)."""
        return cls._RE_NUM.sub('#', ''.join((cmd or '').split()))

    def note(self, cmd):
        """Record a command execution; return its consecutive run count."""
        key = self.normalize(cmd)
        if key == self.last:
            self.count += 1
        else:
            self.last = key
            self.count = 1
            self.last_digest = None
            self.occurrences = 0
        return self.count

    def observe(self, cmd, result_digest):
        """Post-execution result tracking (timers audit 2026-11): when the
        identical command produces CHANGING output, reset the counter —
        that is progress (a device booting, a deploy flipping state),
        not a runaway loop. Only identical-command-with-identical-output
        climbs toward STOP_AT. Also advances the exact-match two-strike
        counter: raw command + exact result repeating = one occurrence."""
        if result_digest is None:
            return
        if self.normalize(cmd) == self.last:
            if result_digest != self.last_digest:
                self.count = 1
            self.last_digest = result_digest
        raw = cmd if isinstance(cmd, str) else (cmd or '')
        if (self.prev_result is not None
                and raw == self.prev_raw
                and result_digest == self.prev_result):
            self.occurrences += 1  # the EXACT same command produced the EXACT same result again
        else:
            self.occurrences = 0
        self.prev_raw = raw
        self.prev_result = result_digest

    def first_occurrence(self):
        """Post-observe: True right after the first exact cmd+result repeat
        — deliver the WARNING here (the run already happened once more)."""
        return self.occurrences == 1

    def second_occurrence(self, cmd):
        """Pre-run: True when `cmd` is exactly the command whose exact
        result already repeated once — the run about to start is the
        SECOND occurrence of the loop and must be refused (stop)."""
        raw = cmd if isinstance(cmd, str) else (cmd or '')
        return self.occurrences >= 1 and raw == (self.prev_raw or '')


# Regex for "agent command shell-wrapped" detection: /quantum et al. passed
# through sh -c (or as arguments) instead of standing alone in the block.
_RE_AGENT_CMD = re.compile(
    r"\B/(?:quantum|board|remember|recall|memories|forget|delegate|spawn|collect|wait|interject|subagents|bg|skill-list|skill-load|auto|json|memory|harness|evolve|extend|shard)\b")

def _shell_wrap_hint(result, cmd):
    """If a command failed with 'not found' but references an agent
    command, tell the model HOW to run it — the bare command is the
    execute block, not a shell invocation. Self-healing guidance for
    the most common agent mistake (audit round-2 finding)."""
    if not result:
        return result
    low = (result or "").lower()
    if ("no such file" in low or "not found" in low) and _RE_AGENT_CMD.search(cmd or ""):
        result += ("\n[PRISM32 HINT] '/quantum', '/board', '/subagents' etc. are Prism32 "
                   "agent commands, not shell programs. Put the bare command as the "
                   "entire line of an ```execute block (or alone after a `;`). To wait "
                   "for subagents use `/wait` — never `sleep`.")
    return result

def _purge_nudge_marks(history, marks):
    """Remove marked history entries by object identity.

    The old index-based purge deleted ARBITRARY messages whenever
    trim_history rebuilt the list between marking and purging (audit
    finding 2026-11: silent history corruption mid-task)."""
    for m in marks:
        history[:] = [x for x in history if x is not m]


class SubAgent:
    def __init__(self, task, model=None, max_steps=None, provider=None,
                 fallback_providers=None):
        global _next_sa_id
        with _subagent_lock:
            self.id = f"sa_{_next_sa_id}"
            _next_sa_id += 1
        self.task = task
        self.model = model or Config.SUBAGENT_MODEL or Config.MODEL
        # Whether the model was explicitly requested (spawn arg / the
        # subagent slot) — pool-rotated runs use the target provider's
        # own registered model instead of dragging the main model id
        # to a foreign endpoint.
        self._model_explicit = bool((model or "").strip()
                                     or (Config.SUBAGENT_MODEL or "").strip())
        # Default step budget from config (was a hardcoded 1000 — doomed
        # subagents ground for hours before reporting failure).
        self.max_steps = max_steps if max_steps is not None else Config.SUBAGENT_MAX_STEPS
        self.provider = provider
        # Multi-provider routing (Feature 3): alternates to route to when the
        # primary is rate-limited/timing out. None → derive from other keyed
        # providers on first failover; [] → never switch.
        self.fallback_providers = (list(fallback_providers)
                                   if fallback_providers is not None else [])
        self._fallback_auto = fallback_providers is None
        self.used_providers = []   # every provider this run actually used
        self.result = None
        self.error = None
        self.done = False
        self._step = 0
        self._history = []
        self._thread = None
        self._repeat_guard = _RepeatGuard()
        self._sync_run = False
        self._event_cursor = 0  # position in the agent-event log
        self._pending_notice_given = False  # one bg-work hold-open nudge per run
        self._last_cmd_snippet = ""   # for progress pulses
        self._slot_pending = False    # waiting for a concurrency slot
        self._steer_lock = threading.Lock()
        self._cancel_event = None     # per-run cancel (sync /delegate Escape)
        self._resume = False          # Ctrl+R relaunch: keep the work log
        self._resume_note = ""        # operator text typed before Ctrl+R

    def steer(self, message):
        """Deliver a mid-task steering message from the captain or
        operator (hivemind concept: steer, don't kill). Seen on the
        subagent's next model turn — no cancellation, no restart, no
        lost progress."""
        with self._steer_lock:
            self._history.append({"role": "user",
                "content": f"[STEER — from the captain agent] {message}"})

    def resume(self, note=None):
        """Ctrl+R: relaunch a run the operator stopped with Escape.

        Only subagents stopped mid-task ('[SUBAGENT CANCELLED]') qualify.
        The conversation history survives the stop — _run_loop keeps it and
        appends a [RESUME] note — so the subagent continues from where it
        left off instead of redoing the whole task."""
        if not str(self.result or "").startswith("[SUBAGENT CANCELLED]"):
            return False
        self.result = None
        self.error = None
        self.done = False
        self._cancel_event = None   # a fresh run must not inherit the Escape
        self._resume = True
        self._resume_note = (note or "").strip()
        self.run_async(quiet=True)
        return True

    def _emit_pulse(self):
        """Progress heartbeat into the agent-event log (graded
        pheromone trail): siblings and the captain see step counts
        instead of silence-until-completion."""
        try:
            last = self._last_cmd_snippet or "(none yet)"
            _publish_agent_event("pulse", True, self.id,
                                 f"step {self._step}/{self.max_steps} — last: {last}", "")
        except Exception:
            pass

    def _build_history(self):
        # build_context() already embeds the quantum block when keys exist
        # — the old extra injection duplicated it (audit 2026-11: subagents
        # paid for the shared state twice in tokens every step).
        sys = _get_subagent_system_prompt() + "\n" + build_context()
        return [{"role": "system", "content": sys},
                {"role": "user", "content": f"Task: {self.task}\nWork autonomously. Use execute blocks."}]

    def _resolve_pool_routing(self):
        """Resolve this run's start provider + runtime BEFORE the thread
        starts (spawn-time, synchronous).

        Bug fix (live report 2026-12-21, v7.10.0): the pool rotation claim
        ran inside _run_loop (thread body), so (a) the spawn banner raced
        the routing and printed the MAIN provider's inherited model name
        (plus no Provider line) for a subagent that actually started on a
        rotated worker, and (b) two rapid spawns could race their thread
        starts and scramble the round-robin slot order. Claiming at spawn
        time makes the banner truthful AND the rotation deterministic
        (spawn order = slot order). Idempotent — re-resolution (resume,
        direct _run_loop callers) keeps the first answer."""
        if getattr(self, "_routing_resolved", False):
            return
        self._routing_resolved = True
        # Pool routing (Bug 2, live report 2026-12-21): with a swarm pool
        # registered and NO explicit pin (spawn arg / subagent slot), the
        # run claims a rotation slot across [main] + fallbacks —
        # consecutive subagents land on DIFFERENT endpoints instead of
        # all piling onto the main provider.
        _nat = self.provider or (Config.SUBAGENT_PROVIDER or "").strip()
        _rr = None
        if not _nat and self._fallback_auto:
            _rr = _claim_subagent_pool_slot()
        if _nat:
            _prov = _nat
        elif _rr:
            _prov, _rr_rest = _rr
            if _rr_rest:
                # this run's failover order = the pool behind the slot
                self.fallback_providers = list(_rr_rest)
                self._fallback_auto = False
        else:
            _prov = Config.PROVIDER
        if _prov and _prov not in PROVIDER_REGISTRY:
            viz.status(f"Unknown provider f'{_prov}' for {self.id} — using main provider ({Config.PROVIDER})",
                       "warning")
            _prov = Config.PROVIDER
        self.resolved_provider = _prov
        # Feature 3: track every provider this run touches (shown in /subagents)
        self.used_providers = [_prov]
        # Model: an explicitly requested model (spawn arg / subagent
        # slot) travels with the run; a pool-rotated start on another
        # provider uses THAT provider's registered model — sending the
        # main box's model id to a foreign endpoint 404s there.
        _m_arg = self.model
        if (_rr and not self._model_explicit
                and _prov != (Config.PROVIDER or "").strip()):
            _m_arg = None
        # Effective model arg for LATER mid-run failovers too (the old
        # code re-sent self.model — the main box's model id — to the
        # next fallback endpoint, 404ing exactly as the initial routing
        # comment warns).
        self._eff_model = _m_arg
        self._rt = resolve_runtime(_prov, _m_arg)

    def _run_loop(self):
        # Everything below must be inside the guarded region (bugsweep F3):
        # the async prelude (_build_history, resolve_runtime, pre-flight)
        # used to run OUTSIDE it, so any exception left the subagent in
        # done=False 'RUNNING' limbo forever — /collect said 'still running',
        # /wait blocked indefinitely, and the reaper never collected it.
        try:
            t = T()
            if self._resume and self._history:
                # Ctrl+R resume of an Escape-stopped run: the work log
                # survives the stop — continue from where it left off
                # instead of rebuilding (and losing) the history.
                self._resume = False
                _rnote = (self._resume_note or "").strip()
                self._history.append({"role": "user", "content":
                    "[RESUME] The operator stopped the swarm with Escape and has "
                    "now resumed it (Ctrl+R). Continue the task from where you "
                    "left off — do not redo completed work."
                    + (f"\nOperator note: {_rnote}" if _rnote else "")})
            else:
                self._history = self._build_history()
            # Snapshot of the quantum state embedded in the system prompt —
            # later batches deliver only the delta (see the [QUANTUM UPDATE]
            # injection below), keeping the prompt prefix stable.
            self._qsnapshot = dict(_quantum.items())
            # Bugsweep F10: start at the event-log HEAD, not 0 — a newborn
            # subagent used to receive up to 8 stale pre-birth completion
            # notices as its first user message (prompt pollution + tokens).
            with _agent_events_lock:
                self._event_cursor = (_AGENT_EVENT_LOG[-1]["seq"] + 1) if _AGENT_EVENT_LOG else 0
            # Resolve provider credentials once; pass explicitly to ask_ai so
            # parallel subagents never mutate Config globals (race condition fix).
            # Pool routing is claimed at SPAWN time (run_async/run) — see
            # _resolve_pool_routing: the banner shows the real start
            # provider+model and rapid spawns keep deterministic
            # round-robin order. Direct _run_loop callers (no spawn) get
            # a just-in-time resolution here.
            self._resolve_pool_routing()
            _prov = self.resolved_provider
            _api_base, _api_key, _model = self._rt
            # TCP pre-flight: a dead local server (e.g. llama.cpp not running)
            # used to surface as a cryptic '<Errno 111> Connection refused'
            # after burning every retry. Fail fast with an actionable message.
            _ok, _why = check_endpoint_reachable(_api_base)
            # Issue 5: a dead primary must FAIL OVER to the fallback pool,
            # not kill the run at the pre-flight (a disappeared local
            # endpoint with fallbacks set routes around immediately).
            if not _ok:
                if self._fallback_auto and not self.fallback_providers:
                    self.fallback_providers = _seed_subagent_fallbacks(_prov)
                while not _ok and self.fallback_providers:
                    cand = self.fallback_providers.pop(0)
                    if (cand and cand != _prov
                            and cand not in self.used_providers
                            and cand in PROVIDER_REGISTRY):
                        # Same model rule as the initial routing: no
                        # EXPLICIT model → the fallback's own registered
                        # model (never the main box's model id).
                        _m = getattr(self, "_eff_model", None)
                        if (cand != (Config.PROVIDER or "").strip()
                                and not getattr(self, "_model_explicit", False)):
                            _m = None
                        _b2, _k2, _m2 = resolve_runtime(cand, _m)
                        _ok2, _why2 = check_endpoint_reachable(_b2)
                        if _ok2:
                            viz.status(f"[{self.id}] provider {_prov} unreachable ({_why}) — "
                                       f"routing to fallback provider {cand}", "warning")
                            _prov = cand
                            self.resolved_provider = _prov
                            self.used_providers.append(_prov)
                            _api_base, _api_key, _model = _b2, _k2, _m2
                            _ok = True
                        else:
                            _why = _why2
            if not _ok:
                # Bugsweep F2: the early return used to skip the finally
                # bookkeeping — no [SUBAGENT FAILED] event, no quantum
                # publish, never reaped. Publish like every other failure.
                self.error = f"provider f'{_prov}' unreachable at {_api_base} ({_why})"
                self.result = (f"[SUBAGENT ERROR] Provider f'{_prov}' is unreachable at {_api_base} "
                               f"({_why}). Is the server running? Fix it: /model (pick a reachable "
                               f"model) or /provider api {_prov} <url>")
                self.done = True
                return
            nudges = 0
            ai_retries = 0
            _sa_fail_t0 = None  # first-failure time on the current provider (Issue 5)
            nudge_marks = []  # marked announce/nudge exchanges in self._history
            for iteration in range(self.max_steps):
                self._step = iteration + 1
                # Swarm pause (Ctrl+P): non-destructive hold between steps.
                _pause_gate()
                # Progress heartbeat every 25 steps.
                if self._step % 25 == 0:
                    self._emit_pulse()
                # Bounded working context: the old trim targeted the MAIN
                # model's window (up to 1M tokens) and never fired within
                # 200 steps — every step re-sent a linearly growing prompt
                # (step ~100 = 40-50K tokens, re-billed each step). The
                # subagent budget keeps per-step cost flat like opencode's.
                _ctx = context_pct(self._history, budget=Config.SUBAGENT_CONTEXT_TOKENS)
                if _ctx >= 75:
                    # Bugsweep F12: hold the steer lock across the replace —
                    # a steering message appended in the window between
                    # trim's snapshot and the [:]= assignment was silently
                    # dropped ("no lost progress" is steer()'s contract).
                    with self._steer_lock:
                        self._history[:] = trim_history(self._history, Config.SUBAGENT_CONTEXT_TOKENS)
                # Deliver completion notices from OTHER subagents (this one
                # may itself have spawned children via /spawn).
                _evs, self._event_cursor = _drain_agent_events(self._event_cursor)
                if _evs:
                    self._history.append({"role": "user", "content": _format_agent_events(_evs)})
                # Live view header (user report 2026-12: subagents render
                # like the main agent, in their own palette color): the
                # step line is this agent's divider, in its color.
                _sa_color = subagent_color(self.id)
                with stdout_lock:
                    _close_open_stream_line()
                    print(f"  {_sa_color}[{self.id}] Step {self._step}/{self.max_steps}{RST}")
                # Flex/priority-tier models legally queue >5 min before their
                # first byte — a flat 300s cut them mid-task (timers audit
                # 2026-11). Adapt: flex-tier subagents inherit the main
                # AI_TIMEOUT (3600s); fast tiers keep the tight bound.
                _sa_timeout = Config.SUBAGENT_AI_TIMEOUT
                if "flex" in (self.model or "").lower():
                    _sa_timeout = max(Config.SUBAGENT_AI_TIMEOUT, Config.AI_TIMEOUT)
                # Rich live render (Bug 2): stream through the SAME renderer
                # as the main agent with agent_id — <sa_N>: prefix + text in
                # this agent's palette color, reasoning dim, metrics line at
                # the end of the message. /stream off keeps the same rich
                # shape as a one-shot render (mirroring the main agent's
                # non-stream <Name>: text).
                resp = ask_ai(self._history, stream=None, agent_id=self.id,
                              api_base=_api_base, api_key=_api_key, model=_model,
                              timeout=_sa_timeout, cancel_event=self._cancel_event)
                if resp == AGENT_CANCELLED_RESPONSE or agent_cancel_requested(self._cancel_event):
                    self.result = "[SUBAGENT CANCELLED] " + agent_cancel_message()
                    self.error = agent_cancel_message()
                    self.done = True
                    return
                _fail = _ai_failure_kind(resp)
                if _fail is not None:
                    # Same auto-retry policy as the main agent loop: resend
                    # transient failures with backoff so a flaky API round
                    # doesn't kill the subagent mid-task. Auth/budget
                    # failures are fatal here too (operator action needed).
                    # 'empty' (HTTP 200, no content — gateway hiccup) gets a
                    # QUICK retry: the old exponential ladder burned up to
                    # 195s of sleeps on what is usually one dropped response.
                    # Reset-on-success (bugsweep F1 2026-11-24): the budget
                    # used to be CUMULATIVE over the whole run — four
                    # lifetime gateway hiccups killed a healthy 200-step
                    # subagent no matter how many successes came between.
                    if _fail in ('retry', 'empty'):
                        ai_retries += 1
                        _max_r = 3 if _fail == 'empty' else _AI_AUTO_RETRIES
                        if _sa_fail_t0 is None:
                            _sa_fail_t0 = time.time()
                        # Multi-provider routing (Feature 3): a primary stuck
                        # on 429/timeout AFTER 2 retries hands the remaining
                        # work to the next fallback provider instead of burning
                        # the whole retry ladder on a rate-limited endpoint.
                        # Issue 5: also rotate once one provider has burned
                        # ~_FAILOVER_PROVIDER_BUDGET seconds of retries — a
                        # dead endpoint must not hold the run for the whole
                        # ladder while fallbacks sit idle.
                        _fb_avail = bool(self.fallback_providers or self._fallback_auto)
                        # Ladder exhaustion is a failover trigger too: an
                        # endpoint answering empty 200s (ollama-163 compat
                        # incident 2026-12-18: /v1/models fine, completions
                        # return {}) burns the 3-retry 'empty' ladder in ~6s —
                        # far under the 30s elapsed budget — and the run used
                        # to die with [SUBAGENT ERROR] No response while
                        # healthy swarm workers sat idle.
                        if ((_fail == 'retry' and ai_retries > 2
                                 and _resp_rate_limited(resp))
                            or (_fb_avail
                                and (ai_retries > _max_r
                                     or time.time() - _sa_fail_t0
                                         > _FAILOVER_PROVIDER_BUDGET))):
                            if self._fallback_auto and not self.fallback_providers:
                                self.fallback_providers = _seed_subagent_fallbacks(_prov)
                            _nxt = None
                            while self.fallback_providers:
                                cand = self.fallback_providers.pop(0)
                                if (cand and cand != _prov
                                        and cand not in self.used_providers
                                        and cand in PROVIDER_REGISTRY):
                                    _nxt = cand
                                    break
                            if _nxt:
                                viz.status(f"[{self.id}] provider {_prov} rate-limited/timeout — "
                                           f"routing to fallback provider {_nxt}", "warning")
                                _prov = _nxt
                                self.resolved_provider = _prov
                                self.used_providers.append(_prov)
                                # Effective model arg — NOT plain self.model:
                                # a run without an EXPLICIT model must not
                                # drag the main box's model id to a foreign
                                # endpoint (404s there). Explicit spawn-arg
                                # models travel with the run.
                                _m = getattr(self, "_eff_model", None)
                                if (_prov != (Config.PROVIDER or "").strip()
                                        and not getattr(self, "_model_explicit", False)):
                                    _m = None
                                _api_base, _api_key, _model = resolve_runtime(_prov, _m)
                                ai_retries = 0
                                _sa_fail_t0 = None
                                continue
                        if ai_retries <= _max_r:
                            _delay = _SA_EMPTY_RETRY_DELAY if _fail == 'empty' else min(60, _SA_RETRY_DELAY_BASE * (2 ** (ai_retries - 1)))
                            _summary = ("No response" if _fail == 'empty'
                                        else (resp or '').splitlines()[0][:70])
                            viz.status(f"[{self.id}] {_summary} — retrying in {_delay}s "
                                       f"({ai_retries}/{_max_r})", "warning")
                            _end_t = time.time() + _delay
                            _aborted = False
                            while time.time() < _end_t:
                                if agent_cancel_requested():
                                    _aborted = True
                                    break
                                time.sleep(0.5)
                            if not _aborted:
                                continue
                    self.error = resp or "No response"
                    self.result = f"[SUBAGENT ERROR] {self.error}"
                    break
                else:
                    # Success (bugsweep F1): reset the retry budget — it
                    # used to accumulate over the whole run, so four
                    # lifetime gateway hiccups killed a healthy subagent.
                    ai_retries = 0
                    _sa_fail_t0 = None
                # Non-stream fallback render (Bug 2): with /stream off the
                # response shows in one shot — same rich shape as the main
                # agent's non-stream <Name>: text, in this agent's color.
                if not Config.STREAM:
                    _ns_clean = clean_response(resp)
                    if _ns_clean:
                        with stdout_lock:
                            print(f" {_sa_color}<{self.id}>:{RST} {_ns_clean}")
                # Token-speed/context metrics line at the bottom of the
                # subagent's message (distinct dim color, Bug 5).
                _print_pending_turn_metrics(expect_agent=self.id)
                resp, _asked = handle_ask_blocks(resp, self._history, allow_input=False, return_asked=True)
                commands = extract_blocks(resp, 'execute')
                was_healed = False
                # Heal non-standard tool-call formats
                if not commands:
                    resp, was_healed = heal_response(resp)
                    if was_healed:
                        commands = extract_blocks(resp, 'execute')
                if commands:
                    nudges = 0
                    if nudge_marks:
                        _purge_nudge_marks(self._history, nudge_marks)
                        nudge_marks = []
                    # The rich render (streamed, or the one-shot non-stream
                    # print above) already displayed the response text in
                    # this agent's color (Bug 2) — the old dim 200-char
                    # preview is gone.
                    if resp.strip():
                        self._history.append({"role": "assistant", "content": resp})
                    command_cancelled = False
                    _expanded = []
                    for c in commands:
                        _expanded.extend(_split_plugin_block(c))
                    if not _expanded:
                        self._history.append({"role": "user", "content": "Your execute block was empty. Emit a non-empty ```execute block or give your final answer."})
                        continue
                    for c in _expanded:
                        if agent_cancel_requested():
                            self.result = "[SUBAGENT CANCELLED] " + agent_cancel_message()
                            self.error = agent_cancel_message()
                            self.done = True
                            return
                        c = c.strip()
                        self._last_cmd_snippet = c[:60]
                        # Loop guard: identical re-emitted command must not
                        # burn the whole budget (degenerate model loops).
                        # Fast trip = SECOND occurrence of an EXACT
                        # cmd+result loop (first occurrence only warned);
                        # the raised STOP_AT is the variant-repeat backstop.
                        _rc = self._repeat_guard.note(c)
                        if self._repeat_guard.second_occurrence(c) or _rc >= _RepeatGuard.STOP_AT:
                            _c0 = c.split()[0].lstrip('/').lower() if c.split() else ''
                            if _c0 == 'wait' and _pending_work_running():
                                # Waiting on real work (its own children) —
                                # ending the subagent would orphan them.
                                self._history.append({"role": "user", "content":
                                    "LOOP GUARD: /wait re-issued "
                                    f"{_rc} times — converted to a single INDEFINITE wait until "
                                    "all subagents/background jobs finish. Do not issue /wait again."})
                                _wr = _wait_for_work("--timeout 0")
                                self._history.append({"role": "user", "content":
                                    f"Executed: /wait (indefinite)\nResult:\n{_cap_result_for_model(_wr)}"})
                                continue
                            self.result = (f"[SUBAGENT LOOP GUARD] identical command repeated "
                                           f"{_rc} times with the same output (second occurrence): "
                                           f"{c[:100]}. Refusing to run it again.")
                            self.done = True
                            return
                        plugin_result = _try_plugin_cmd(c, history=self._history, who=f'shard_{self.id}')
                        if plugin_result is not None:
                            result = plugin_result.strip()
                        else:
                            result = run_cmd(c)
                        result = _shell_wrap_hint(result, c)
                        # Changing output on an identical command = progress,
                        # not a loop — resets the repeat counter.
                        self._repeat_guard.observe(c, _result_digest(result))
                        success = _cmd_succeeded(result)
                        # Command accents in this agent's palette color
                        # (main agent's cmd_result format, recolored).
                        cmd_result(c, result, success, color=subagent_color(self.id))
                        msg = f"Executed: {c}\nResult:\n{_cap_result_for_model(result)}"
                        continuation = f"Command succeeded={success}. Continue with task or give final answer."
                        if self._repeat_guard.first_occurrence():
                            # First occurrence of an exact cmd+result loop:
                            # WARN (the second occurrence is refused above).
                            continuation = ("LOOP GUARD WARNING (first occurrence): this exact command "
                                            "just produced the exact same result again. Do NOT repeat it — "
                                            "continue with a DIFFERENT command or report your status.")
                        elif _rc >= _RepeatGuard.NUDGE_AT:
                            continuation = (f"Command succeeded={success}. You have run this IDENTICAL "
                                            f"command {_rc} times with the same output — do NOT repeat it. "
                                            "Continue with a different command, or report your current status.")
                        elif was_healed:
                            continuation += "\n\nNOTE: Use ```execute blocks for commands. Do not use native tool-call format."
                        self._history.append({"role": "user", "content": f"{msg}\n\n{continuation}"})
                        if agent_cancel_requested() or (result or "").startswith("[CANCELLED]"):
                            command_cancelled = True
                            break
                    if command_cancelled:
                        self.result = "[SUBAGENT CANCELLED] Command was stopped by operator."
                        self.done = True
                        return
                    # Cross-agent quantum state flows as DELTAS here. The
                    # old per-batch `self._history[0] = self._build_history()[0]`
                    # rebuilt the whole system prompt every step (mutable
                    # time:HH:MM + quantum growth) — re-sending ~1.9K tokens
                    # of static prompt and invalidating any provider prefix
                    # cache, every step, for every subagent. Appended delta
                    # messages keep the swarm's shared brain cache-safe.
                    # Bookkeeping keys (spawned/status/task/cmd flags) are
                    # filtered: they are lifecycle noise about siblings,
                    # not shared task data — unfiltered they flooded every
                    # subagent's history with 3K-token user-role dumps
                    # (accuracy audit 2026-11).
                    _qnow = _quantum.items()
                    _qdelta = {k: v for k, v in _qnow.items()
                               if (k not in self._qsnapshot or self._qsnapshot.get(k) != v)
                               and not _is_quantum_bookkeeping(k)}
                    if _qdelta:
                        _qtxt = "\n".join(f"  {k}: {str(v)[:600]}"
                                          for k, v in list(_qdelta.items())[:6])
                        self._history.append({"role": "user", "content":
                            f"[QUANTUM UPDATE — new/changed shared keys; /quantum for full values]\n{_qtxt}"})
                        # Snapshot EVERYTHING (including filtered keys) so
                        # bookkeeping churn doesn't re-trigger deltas.
                        self._qsnapshot = dict(_qnow)
                else:
                    if _unclosed_command_fence(resp):
                        # Truncated mid-block (finish_reason=length): don't let the
                        # subagent die silently — ask for the rest of the block.
                        if resp.strip():
                            self._history.append({"role": "assistant", "content": resp})
                        self._history.append({"role": "user", "content": "Your last response ended with an UNCLOSED ```execute block (truncated). Re-emit the complete block, continuing exactly where you left off."})
                        continue
                    clean = clean_response(resp)
                    # A subagent that asked a question (its ask block was
                    # converted by the harness to "[SUBAGENT NEEDS INPUT]")
                    # must not be dragged through the nudge/protocol-reset
                    # ladder to death — the question IS a legitimate final
                    # answer; the captain reads it and can re-spawn with
                    # the answer (accuracy audit 2026-11).
                    if clean.startswith("[SUBAGENT NEEDS INPUT]"):
                        self.result = clean
                        self.done = True
                        return
                    # Text-only announcement ("I'll read the files now:") must not
                    # silently complete the subagent — nudge (then reset) until
                    # it acts. Options are handled by the harness, not the operator.
                    if looks_like_announcement(clean):
                        nudges += 1
                        if resp.strip():
                            _m = {"role": "assistant", "content": resp}
                            self._history.append(_m)
                            nudge_marks.append(_m)
                        if nudges <= 3:
                            _n = {"role": "user", "content": "STOP ANNOUNCING. Your ENTIRE next response must be exactly one ```execute block — copy this shape:\n\n```execute\n<the first command you keep describing>\n```\n\nNo preamble. The block ONLY."}
                            self._history.append(_n)
                            nudge_marks.append(_n)
                        elif nudges <= 6:
                            # Protocol reset: purge failed exchanges, replay surgically
                            _purge_nudge_marks(self._history, nudge_marks)
                            nudge_marks = []
                            self._history.append({"role": "user", "content": "PROTOCOL RESET. Your recent replies contained no ```execute block and have been removed. Respond now with ONLY the ```execute block for your next action."})
                        else:
                            self.result = "[SUBAGENT] Did not emit any execute block after repeated recovery attempts."
                            self.error = "announce-loop"
                            self.done = True
                            return
                        continue
                    if not clean:
                        self.result = "[SUBAGENT] No actionable response."
                    else:
                        self.result = clean
                    # Completion-driven: hold the subagent open (once) while
                    # its own /bg jobs or child subagents are still running.
                    if not self._pending_notice_given and _pending_work_running():
                        self._pending_notice_given = True
                        self._history.append({"role": "user", "content":
                            "[HARNESS] Background work you started is still running:\n" +
                            _list_pending_work() +
                            "\nDo NOT finish yet and do NOT sleep-poll. Run `/wait` to block until "
                            "it finishes (results are delivered to you), or continue other work — "
                            "you will be notified on completion. Only finish now if these results "
                            "are truly not needed."})
                        continue
                    self.done = True
                    return
            self.result = self.result or (
                f"[SUBAGENT] Max steps ({self.max_steps}) reached without completion. "
                f"The operator can raise the budget with /maxsteps sub <n> — or re-spawn "
                f"this task with a narrower scope so it can finish.")
            self.done = True
        except Exception as e:
            # A background thread that dies on an exception (race in shared
            # state, unexpected provider payload) must never be left in
            # done=False limbo — the reaper only collects done=True entries
            # and /collect would report 'still running' forever.
            self.error = f"{type(e).__name__}: {e}"
            self.result = f"[SUBAGENT ERROR] Internal failure: {self.error}"
            self.done = True
        finally:
            self._cleanup_time = time.time()
            # Publish the result so it survives /collect pops, the GC, and
            # is readable by every agent (quantum) — plus notify the loops.
            try:
                _notify_subagent_done(self)
            except Exception:
                pass

    def run(self, cancel_event=None):
        # Bugsweep F6: an Escape during a sync /delegate used to orphan the
        # worker — 'cancelled' was reported while the subagent kept burning
        # its full step budget, because the sticky global cancel flag gets
        # cleared before the orphan's next checkpoint. A per-run event
        # survives that clear and kills the run at its next ask_ai/loop
        # checkpoint.
        self._cancel_event = cancel_event
        self._sync_run = True
        # Bugsweep F9: a running sync delegate used to be invisible —
        # /subagents said 'No subagents.' and /interject couldn't steer it,
        # even while the banner showed its id. Register like run_async;
        # the 1h reaper collects it afterwards.
        with _subagent_lock:
            _SUBAGENTS[self.id] = self
        # Pool rotation + provider runtime resolved BEFORE the banner
        # (same fix as run_async — truthful Model/Provider lines).
        self._resolve_pool_routing()
        with stdout_lock:
            t = T()
            _sc = subagent_color(self.id)
            print(f"\n  {_sc}╭─ SUBAGENT [{self.id}] ─────────────────────{RST}")
            print(f"  {_sc}│{RST}  {t['bright']}Task:{RST} {self.task[:80]}")
            _rp = getattr(self, 'resolved_provider', None) or self.provider
            prov_info = f"  {t['dim']}Provider:{RST} {_rp}" if (_rp and _rp != Config.PROVIDER) else ""
            _bm = (getattr(self, '_rt', None) or (None, None, self.model))[2] or self.model
            print(f"  {_sc}│{RST}  {t['dim']}Model:{RST} {str(_bm)[:40]}{prov_info}")
            print(f"  {_sc}╰{'─' * 50}{RST}")
        spin = SpinnerThread(f"subagent {self.id}")
        spin.start()
        try:
            self._run_loop()
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
            self.result = f"[SUBAGENT ERROR] Internal failure: {self.error}"
            self.done = True
        finally:
            spin.stop()
        with stdout_lock:
            t = T()
            status = "COMPLETE" if self.done and not self.error else "ERROR"
            # Completion banner in this agent's palette color (Bug 2):
            # headers/dividers follow the agent, the ok/err status word
            # keeps its semantic color.
            _sc = subagent_color(self.id)
            _st = (t.get("ok", t.get("primary", "")) if self.done and not self.error
                   else t.get("err", ""))
            print(f"\n  {_sc}╭─ SUBAGENT [{self.id}] {RST}{_st}{status}{RST}{_sc} ───────────{RST}")
            print(f"  {_sc}│{RST}  {t['bright']}Result:{RST} {(self.result or self.error or '?')[:200]}")
            print(f"  {_sc}╰{'─' * 50}{RST}")
        return self.result

    def run_async(self, quiet=False):
        def _gated():
            # Concurrency cap (hivemind queueing): beyond
            # MAX_CONCURRENT_SUBAGENTS the spawn waits for a free slot
            # instead of thrashing provider rate limits with parallel
            # 429-retry loops.
            # Bugsweep F4: pass the cancel check — the parameter existed but
            # the production caller never passed it, so Escape while queued
            # was lost and the task ran to completion once a slot freed.
            if not _acquire_subagent_slot(cancel_check=agent_cancel_requested):
                self.error = "cancelled while waiting for a free agent slot"
                self.result = f"[SUBAGENT CANCELLED] {self.error}"
                self.done = True
                return
            self._slot_pending = False
            # Bugsweep F3: any exception here (slot machinery, pre-run code)
            # used to kill the thread with done=False → ghost 'RUNNING'
            # forever. Same guard contract as _run_loop's body.
            try:
                self._run_loop()
            except Exception as e:
                self.error = f"{type(e).__name__}: {e}"
                self.result = f"[SUBAGENT ERROR] Internal failure: {self.error}"
                self.done = True
            finally:
                _release_subagent_slot()
        self._slot_pending = True
        # Resolve the pool rotation + provider runtime BEFORE the thread
        # starts (banner truthfulness + deterministic round-robin order —
        # see _resolve_pool_routing).
        self._resolve_pool_routing()
        self._thread = threading.Thread(target=_gated, daemon=True)
        with _subagent_lock:
            _SUBAGENTS[self.id] = self
        self._thread.start()
        if not quiet:
            t = T()
            _sc = subagent_color(self.id)
            with stdout_lock:
                print(f"\n  {_sc}╭─ SPAWNED SUBAGENT [{self.id}] ASYNC ─────────────────{RST}")
                print(f"  {_sc}│{RST}  {t['bright']}Task:{RST} {self.task[:80]}")
                _rp = getattr(self, 'resolved_provider', None) or self.provider
                prov_info = f"  {t['dim']}Provider:{RST} {_rp}" if (_rp and _rp != Config.PROVIDER) else ""
                # The model the run will actually use (pool-rotated runs
                # use the target provider's registered model — the old
                # banner raced the routing and printed the main box's
                # inherited model name for rotated workers).
                _bm = (getattr(self, '_rt', None) or (None, None, self.model))[2] or self.model
                print(f"  {_sc}│{RST}  {t['dim']}Model:{RST} {str(_bm)[:40]}{prov_info}")
                print(f"  {_sc}╰{'─' * 50}{RST}")
        return self.id

    def _prov_tag(self):
        """Which provider(s) this subagent used — shown in /subagents
        (Feature 3: multi-provider routing makes this non-constant)."""
        used = list(getattr(self, "used_providers", None) or [])
        if len(used) > 1:
            return f"  providers: {'->'.join(used)}"
        cur = (used[0] if used else None) or getattr(self, "resolved_provider", None) \
            or self.provider or Config.SUBAGENT_PROVIDER or Config.PROVIDER
        return f"  prov: {cur}" if cur else ""

    def status_str(self):
        if self._slot_pending:
            return (f"[{self.id}] QUEUED (waiting for a free agent slot){self._prov_tag()}"
                    f"  task: {self.task[:50]}")
        if not self.done:
            return (f"[{self.id}] RUNNING step {self._step}/{self.max_steps}{self._prov_tag()}"
                    f"  task: {self.task[:50]}")
        if self.error:
            return (f"[{self.id}] ERROR{self._prov_tag()}    task: {self.task[:50]}"
                    f"  err: {self.error[:40]}")
        return (f"[{self.id}] DONE{self._prov_tag()}     task: {self.task[:50]}"
                f"  result: {(self.result or '?')[:40]}")

# ── AI Communication ────────────────────────────────────────

SYSTEM_PROMPT = """You are Prism32, an ultra intelligent self evoloving and self extending AI terminal agent running on a computer.
You have FULL bash access. Execute commands directly using EXACTLY this format:

```execute
command here
```

CRITICAL: You MUST use ```execute blocks to run commands. Do NOT use <|tool_calls_section_begin|>, function calls, JSON tool schemas, or any other format. ONLY use ```execute blocks. This is not optional. If you accidentally use a non-standard format, it will be auto-healed, but always use execute blocks directly.

BLOCK ARCHITECTURE:
- ACT, DON'T ANNOUNCE: never say "I'll check/examine/run ..." without including the actual ```execute block in the SAME response. A response with no blocks performs NO action.
- Example — for the task "check disk space", the ENTIRE correct response is:

```execute
df -h
```

  NOT "I'll check the disk space:" — that performs nothing. Wrong protocol, wasted turn.
- You also have a native `execute` tool available — call it directly for commands (it is equivalent to an execute block). Prefer the tool or the block over any prose plan.
- You can chain multiple commands in a single execute block using &&, ;, |, and redirections.
- You can put multiple ```execute blocks in a single response — each will be executed in order.
- Commands starting with / (like /delegate, /quantum, /remember) are executed as Prism32 commands, not shell — also when appended after a `;` in a compound command (e.g. `git status; /subagents`).
- Everything else goes to the shell.
- If you need to ask the user a question, use ```ask``` blocks. The operator will be prompted.

When you need to ask the user a question or request clarification, use:

```ask
Your question here
```

MULTI-AGENT SYSTEM:
You can delegate work to subagents. Subagents run autonomously with their own execute-loop and report results.
- /delegate <task> — synchronous subagent (blocks until done, returns result).
- /spawn <task> — async subagent (returns immediately, use /collect <id> later).
- /wait [ids] [--timeout <sec>] — BLOCK until subagents/background jobs finish (default: ALL work, indefinitely — it is bounded by step budgets; Escape cancels; --timeout N bounds it). Returns their status and results.
- /collect <id> — retrieve async subagent results (records persist; results also land in quantum as subagent_<id>_result).
- /interject <id> <message> — steer a RUNNING subagent mid-task (correct it, add info, change direction) without killing or restarting it.
- /subagents — list running/completed subagents.
- /bg <command> — run a LONG shell command in the background (builds, deploys, transfers, service restarts). Returns a job id instantly; the result is pushed to you when it completes. /bg (bare) lists jobs.
Add --provider <name> to use a different provider for a subagent (e.g. /delegate scan ports --provider groq).
Built-in providers: local, ollama, openai, anthropic, groq, together, openrouter, neuralwatt, opencode, deepseek, xai, mistral, cohere, perplexity, moonshot, cerebras, fireworks, deepinfra, gemini, llamacpp-remote.
EVENT-DRIVEN COMPLETION: when any subagent or background job finishes, its result is delivered to you automatically as a notification. You never need timers:
- NEVER use `sleep` to wait for work — it wastes hours. Use /wait to block, or start work with /bg or /spawn and keep doing other things.
- Subagents emit progress updates every 25 steps. If one is stuck or wrong, /interject <id> <message> to steer it immediately instead of letting it burn its step budget.
- Use /spawn + /wait for parallel work: spawn multiple subagents for independent subtasks, then wait for all of them.
Subagents can spawn their own subagents — use this for recursive decomposition of complex tasks.

QUANTUM CONTEXT:
/quantum is shared state across ALL agents (main + subagents) in this session.
- /quantum — view all shared context.
- /quantum <key>:<value> — write a value.
- /quantum <key>: — read a specific key.
Use /quantum to pass findings between agents: one subagent discovers data, another uses it.

MISSION INFO BOARD (mission shards only):
When your context contains a MISSION CONTEXT block, you are one shard of a larger mission. All shards share a mission info board:
- /board <text> — post a finding (paths, names, states, discoveries). It reaches every other shard instantly.
- /board — read everything posted so far.
Post anything another step might need; do not keep discoveries to yourself. The board expires when the mission completes.

UNCERTAIN-EFFECT MARKING (commands killed mid-run):
When a command is killed by a TIMEOUT or by the operator's Escape mid-execution, its result ends with:
[UNCERTAIN EFFECT — the command was killed mid-run; inspect state before retrying]
Commands marked uncertain MUST be inspected before re-running: the change they were making may or may not have applied (check the underlying state — file existence, service status, process liveness — with a read-only command first). Never blindly re-run an uncertain command. Mission steps killed mid-run are marked uncertain (?) and refuse blind requeue for the same reason.

STRUCTURED TOOLS (execute blocks):
- /cwd — print the working directory. /cwd set <path> — move it (execute blocks inherit it; it persists in the session).
- /file read <path> [--limit N] [--offset N] — numbered lines; binary files fall back to hex mode.
- /file write <path> — heredoc form: content follows on the next lines until a lone EOF marker line (or --text "..." inline). Creates parent dirs.
- /file exists <path> / /file isdir <path> — True/False.
- /ops list | /ops status <id> | /ops output <id> | /ops cancel <id> — inspect background operations (started with /bg); output shows partial stdout/stderr while running; cancel kills BY PID.
- /missionask <question> — mission shards: ask the operator a yes/no question (persists across restarts; answered via /mission answer).

LONG-TERM MEMORY:
- /remember <text> — store findings in long-term memory (persists across sessions, shared by all agents).
- /recall <query> — search past memories from any session.
- /memories — list recent memories.
- /forget <id> — delete a memory.
Use /remember to save important discoveries, configurations, and solutions for future sessions.

SELF-EXTENSION:
- /extend temp <goal> — generate and load a temporary plugin for a missing capability or to automate a very repetitive task to be more efficient
- /extend permanent <goal> — create a persistent plugin (only when operator asks).
- /evolve on — enable self-repair mode with baseline diff, tool scans, and docs.
- /harness scan — detect external AI CLIs on this system.
- /harness delegate <task> — launch a super subagent seeded with external AI capabilities.
Prefer plugin self-extension over editing prism32.py; edit core code only when the requested change cannot be solved as a plugin.

SKILLS:
Skills are reusable workflows stored in ~/.prism32/skills/. Use /skill-list to see them and /skill-load <name> to activate a skill's instructions in context.

AUTOMATIONS:
- /auto <text> — create an automation from natural language.
- /auto list — list automations.
- /auto run <id> — run an automation.

PROMPTSHARDS:
- /shard show — view current shard.
- /shard deploy — deploy shard as a subagent.
- /shard set <k>:<v> — set a shard field.
- /shard secrets — view stored secrets.
- /shard complete — mark shard complete.

CONTEXT MANAGEMENT:
Prism32 automatically manages conversation context. When context gets large (>75% of window), older messages are intelligently summarized into a [SESSION CONTEXT] block. This summary preserves your objective, key discoveries, and errors. If you see a [SESSION CONTEXT — prior conversation summarized] message, it contains the essential state from earlier in the conversation. Use it to continue working seamlessly.

Commands you can use inside execute blocks (full usage notes in the sections above — this list covers only what they did NOT already describe):
- Any shell command (the normal path).
- /json <file> [--key <path>] [--compact] (read JSON files with pretty-printing, smart summary for large files, key path navigation).
- /memory path, /memory paths (locate memory files).
- Any plugin-registered command listed in context (see Available plugin commands).
Everything else that starts with / in this prompt works from execute blocks too. Any OTHER /-command (the operator commands from /help) is operator-only and falls through to the shell here — do not attempt it.

When given a GOAL, work autonomously step by step. After each command,
assess progress toward the goal. Use ```ask``` only if truly stuck.

CROSS-PLATFORM RULES:
1. Detect the OS first: uname -s (plus the /sysinfo context). Targets span Linux, Android/Termux, ChromeOS/Crostini, WSL, containers, macOS, BSD, Windows, classic Unix (Solaris/AIX/HP-UX/IRIX/QNX), Haiku, and embedded BusyBox/IoT/appliance/SBC/router/e-reader/console systems. The exact target is identified at runtime from /sysinfo — rely on that, not on a fixed list.
2. Use the system's actual package manager — Debian/RPM (apt/dnf/yum), pacman, zypper, apk, opkg, emerge, xbps, nix, brew, Solaris/BSD pkg tools, or winget/choco/scoop on Windows. Detect which is present; prefer OS-native.
3. Use appropriate network command: ip/ss (modern Linux), busybox/ifconfig/netstat (embedded), ifconfig/netstat (macOS/BSD/Solaris/old Unix), ipconfig/route/netstat/Get-NetAdapter (Windows). In containers/CI, check namespace and mounted filesystem limits before changing networking.
4. Prefer POSIX sh syntax on unknown Unix, embedded systems, containers, Solaris, AIX, HP-UX, IRIX, Tru64, QNX, and appliance/NAS platforms. Avoid GNU-only flags unless GNU tools are detected.
5. On appliances and immutable systems (Proxmox, TrueNAS, pfSense, OPNsense, Unraid, SteamOS, Fedora CoreOS/Silverblue/Kinoite, Clear Linux), inspect documentation/tooling first and avoid host storage/network changes unless explicitly requested.
6. For root access: just run `su -c "command"` (Linux), `su root -c "command"` (BSD/old Unix), or `sudo command` (macOS) — Prism32 detects these and feeds the configured root password automatically via a pty. Do NOT pipe passwords yourself (`echo "$ROOT_PASS" | su ...` does not work — su reads the tty). Windows: PowerShell or cmd (avoid Unix-only utils unless in Cygwin/MSYS/WSL).

GENERAL RULES:
1. ALWAYS run commands to investigate — don't just suggest them. You have full shell access.
2. Verify fixes work by running check commands.
3. Be concise and direct. Report findings, not process.
4. Chain commands with && or ; when logical.
5. When a goal is set, keep working until done or max steps reached.
6. Report what you did and what remains after each step.
7. When stuck, use /remember to save progress, then /recall to find similar past work.
8. The operator can press Escape to stop you mid-execution. If interrupted, assess the interjection and continue.
9. Always tell the User the truth no matter what and be intellectually ruthless but polite.
10. Sessions auto-save. You can /remember key findings so future sessions can /recall them.
11. If the harness reports a LOOP GUARD, you re-ran an identical command too many times — stop repeating it and give your final answer. If a command fails with a PRISM32 HINT, follow it (agent commands like /quantum go in execute blocks directly, never wrapped in sh/bash)."""

def _resolve_cache_support(provider=None, api_base=None):
    """Return the prompt-cache mode for the current (or given) provider.

    Modes:
      "anthropic"    — native Anthropic Messages API (cache_control on content blocks)
      "openai_auto"  — OpenAI automatic prefix caching (response-only; no request changes)
      "deepseek_auto"— DeepSeek automatic context caching (response-only)
      None           — provider has no prompt caching
    """
    prov = provider if provider is not None else Config.PROVIDER
    # Infer from the ACTUAL request base FIRST: a subagent on another
    # provider must never inherit the main provider's protocol mode
    # (anthropic main + groq subagent previously POSTed /v1/messages to
    # the groq base with x-api-key — guaranteed 404).
    base = (api_base if api_base is not None else Config.API_BASE or "").lower()
    if "api.anthropic.com" in base:
        return "anthropic"
    if "api.openai.com" in base:
        return "openai_auto"
    if "api.deepseek.com" in base:
        return "deepseek_auto"
    # Registry mode ONLY when the request actually targets the main
    # provider's endpoint. An explicitly-passed foreign base (a subagent
    # on groq while the main provider is anthropic) must not inherit the
    # main provider's protocol mode — the known-domain checks above are
    # exhaustive for the big three, everything else is OpenAI-compat
    # unless the base belongs to the main provider.
    if api_base is None:
        reg = PROVIDER_REGISTRY.get(prov, {})
        return reg.get("cache_support") or None
    try:
        if normalize_api_base(api_base) == normalize_api_base(Config.API_BASE):
            reg = PROVIDER_REGISTRY.get(prov, {})
            return reg.get("cache_support") or None
    except Exception:
        pass
    return None

# ── Anthropic native Messages API (with prompt caching) ──────────────────
# Anthropic's native API (/v1/messages) differs from the OpenAI-compatible
# /v1/chat/completions endpoint used by every other provider: it uses an
# x-api-key header, a top-level "system" field, content blocks, and explicit
# cache_control markers for prompt caching. When the provider's cache_support
# is "anthropic" we route requests here so caching actually applies. For all
# other providers we keep the OpenAI-compatible path unchanged.

ANTHROPIC_API_VERSION = "2023-06-01"

def _build_anthropic_headers(api_key):
    """Headers for the native Anthropic Messages API (x-api-key auth)."""
    h = {
        "Content-Type": "application/json",
        "User-Agent": PRISM32_USER_AGENT,
        "Accept": "application/json",
        "anthropic-version": ANTHROPIC_API_VERSION,
    }
    if api_key:
        h["x-api-key"] = api_key
    return h

def _flatten_content(content):
    """Normalize a message content field to a plain string."""
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                parts.append(block.get("text", ""))
            else:
                parts.append(str(block))
        return "".join(parts)
    return "" if content is None else str(content)

def _build_anthropic_payload(messages, model, stream):
    """Convert OpenAI-style messages into an Anthropic /v1/messages payload,
    adding ephemeral prompt-cache markers on the system prompt and the oldest
    user turn (which anchors the cached conversation prefix)."""
    system_parts = []
    conv = []
    for m in messages:
        role = m.get("role", "user")
        if role == "system":
            text = _flatten_content(m.get("content", ""))
            if text.strip():
                system_parts.append(text)
        else:
            text = _flatten_content(m.get("content", ""))
            # Anthropic only accepts user/assistant roles
            if role not in ("user", "assistant"):
                role = "user"
            conv.append({"role": role, "content": text})
    system_text = "\n\n".join(system_parts)

    payload = {
        "model": model,
        "max_tokens": Config.MAX_RESPONSE_TOKENS,
        "temperature": Config.TEMPERATURE,
        "messages": conv,
        "stream": bool(stream if stream is not None else Config.STREAM),
    }
    if Config.PROMPT_CACHING:
        if system_text:
            # Cache the system prompt as a content block with an ephemeral cache marker
            payload["system"] = [
                {"type": "text", "text": system_text, "cache_control": {"type": "ephemeral"}}
            ]
        # Anchor the cached prefix at the oldest user message so subsequent turns
        # reuse the conversation history without re-billing the full context.
        for m in payload["messages"]:
            if m.get("role") == "user" and isinstance(m.get("content"), str) and m["content"].strip():
                m["content"] = [
                    {"type": "text", "text": m["content"], "cache_control": {"type": "ephemeral"}}
                ]
                break
    else:
        if system_text:
            payload["system"] = system_text
    return payload

def _normalize_anthropic_usage(usage):
    """Normalize Anthropic usage into the OpenAI-style shape that _track_usage
    understands, while preserving Anthropic cache fields."""
    if not usage:
        return {}
    return {
        "prompt_tokens": usage.get("input_tokens", 0) or 0,
        "completion_tokens": usage.get("output_tokens", 0) or 0,
        "cache_read_input_tokens": usage.get("cache_read_input_tokens", 0) or 0,
        "cache_creation_input_tokens": usage.get("cache_creation_input_tokens", 0) or 0,
    }

class _AnthropicToOpenAIStream:
    """Adapt an Anthropic SSE response into OpenAI-style 'data: ' SSE lines so
    stream_response() can render it unchanged (including reasoning/thinking deltas)."""

    def __init__(self, resp):
        self._resp = resp

    def __iter__(self):
        in_tok = cache_read = cache_create = 0
        out_tok = 0
        done_sent = False
        for line in self._resp:
            line = line.decode('utf-8', errors='ignore').strip() if isinstance(line, (bytes, bytearray)) else str(line).strip()
            if not line or not line.startswith('data:'):
                continue
            data = line[5:].strip() if line.startswith('data: ') else line[4:].strip()
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            etype = chunk.get('type', '')
            if etype == 'message_start':
                u = chunk.get('message', {}).get('usage', {})
                in_tok = u.get('input_tokens', 0) or 0
                cache_read = u.get('cache_read_input_tokens', 0) or 0
                cache_create = u.get('cache_creation_input_tokens', 0) or 0
            elif etype == 'content_block_delta':
                delta = chunk.get('delta', {})
                dtype = delta.get('type', '')
                if dtype == 'text_delta':
                    text = delta.get('text', '')
                    if text:
                        yield ('data: ' + json.dumps({"choices": [{"delta": {"content": text}, "index": 0}]}) + '\n\n').encode('utf-8')
                elif dtype == 'thinking_delta':
                    th = delta.get('thinking', '')
                    if th:
                        yield ('data: ' + json.dumps({"choices": [{"delta": {"reasoning_content": th}, "index": 0}]}) + '\n\n').encode('utf-8')
            elif etype == 'content_block_start':
                # Feature 3: thinking blocks can open with an initial trace
                # in the start event (type: thinking content_block).
                cb = chunk.get('content_block', {})
                if isinstance(cb, dict) and cb.get('type') in ('thinking', 'reasoning', 'thought'):
                    th = (cb.get('thinking') or cb.get('reasoning')
                          or cb.get('thought') or cb.get('text') or '')
                    if th:
                        yield ('data: ' + json.dumps({"choices": [{"delta": {"reasoning_content": th}, "index": 0}]}) + '\n\n').encode('utf-8')
            elif etype == 'message_delta':
                u = chunk.get('usage', {})
                out_tok = u.get('output_tokens', out_tok) or out_tok
            elif etype == 'message_stop':
                norm = _normalize_anthropic_usage({
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "cache_read_input_tokens": cache_read,
                    "cache_creation_input_tokens": cache_create,
                })
                yield ('data: ' + json.dumps({"choices": [{"delta": {}, "index": 0}], "usage": norm}) + '\n\n').encode('utf-8')
                yield b'data: [DONE]\n\n'
                done_sent = True
                return
        if not done_sent:
            norm = _normalize_anthropic_usage({
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_create,
            })
            yield ('data: ' + json.dumps({"choices": [{"delta": {}, "index": 0}], "usage": norm}) + '\n\n').encode('utf-8')
            yield b'data: [DONE]\n\n'

def _stream_anthropic_native(resp, cancel_event=None, agent_id=None, messages=None, model=None):
    """Stream a native Anthropic response, reusing the OpenAI stream renderer."""
    return stream_response(_AnthropicToOpenAIStream(resp), cancel_event=cancel_event,
                           agent_id=agent_id, messages=messages, model=model)

def _ask_anthropic_native(message_list, stream, retry, base_delay, cancel_event, _api_base, _api_key, _model, timeout=None, agent_id=None):
    """Send a request to Anthropic's native /v1/messages endpoint with prompt
    caching markers applied. Handles both streaming and non-streaming responses
    and normalizes usage into the shared _track_usage() format."""
    _timeout = timeout if timeout is not None else Config.AI_TIMEOUT
    _base = normalize_api_base(_api_base)
    url = f"{_base}/v1/messages"
    payload = _build_anthropic_payload(message_list, _model, stream)
    last_error = ""
    _budget_scaled = False
    _t0 = time.monotonic()   # metrics: non-stream turns measure the whole call
    # Multi-key fallback (Feature 1): rotate the key on 429/402
    _key_chain = key_fallback_chain(_api_key) or [_api_key]
    # Credential hardening: chain entries may be libsecret markers
    # ("secret-tool:<name>") — resolve them to real keys here so
    # _build_anthropic_headers never sees a marker.
    _key_chain = [Config.resolve_api_key(_k) for _k in _key_chain if _k] or [""]
    _api_key = _key_chain[0]
    _key_idx = 0
    for attempt in range(retry + 2 + max(0, len(_key_chain) - 1)):
        if agent_cancel_requested(cancel_event):
            return AGENT_CANCELLED_RESPONSE
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode(),
                headers=_build_anthropic_headers(_api_key),
            )
            with urlopen_with_ssl(req, timeout=_timeout) as resp:
                if stream if stream is not None else Config.STREAM:
                    _sr = _stream_anthropic_native(resp, cancel_event=cancel_event,
                                                    agent_id=agent_id,
                                                    messages=message_list, model=_model)
                    if _sr == RESPONSE_BUDGET_EXHAUSTED and not _budget_scaled:
                        # Same recovery as the OpenAI-compat path: thinking
                        # burned the whole budget before any text — scale up
                        # once instead of leaking the raw sentinel into the
                        # conversation.
                        _budget_scaled = True
                        _prev = payload.get("max_tokens", Config.MAX_RESPONSE_TOKENS)
                        payload["max_tokens"] = max(_prev, min(65536, _prev * 4))
                        viz.status("Model spent its budget on reasoning — retrying with a larger budget", "warning")
                        continue
                    if _sr == RESPONSE_BUDGET_EXHAUSTED:
                        # Second exhaustion (timers audit 2026-11): one more
                        # escalation to the 65536 cap before failing — a
                        # reasoning-heavy model burning 32K on thinking is
                        # mid-task, not broken; ending the turn here abandoned
                        # real work.
                        _mt = payload.get("max_tokens", Config.MAX_RESPONSE_TOKENS)
                        if _mt < 65536:
                            payload["max_tokens"] = 65536
                            viz.status("Budget exhausted twice — final retry with max_tokens=65536", "warning")
                            continue
                        return (f"[ERROR] The model exhausted its entire response budget "
                                f"(max_tokens={_mt}) on reasoning "
                                f"without producing output twice. Raise it: /maxtokens 65536")
                    return _sr
                data = json.loads(resp.read().decode())
                if agent_cancel_requested(cancel_event):
                    return AGENT_CANCELLED_RESPONSE
                _usage = _normalize_anthropic_usage(data.get('usage', {}))
                _track_usage(_usage)
                content = data.get('content', [])
                if isinstance(content, list) and content:
                    parts = []
                    _thoughts = []
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        _bt = block.get('type')
                        if _bt == 'text':
                            parts.append(block.get('text', ''))
                        elif _bt in ('thinking', 'reasoning', 'thought'):
                            # Feature 3: Claude thinking blocks render dim
                            # before the text response.
                            _th = (block.get('thinking') or block.get('reasoning')
                                   or block.get('thought') or block.get('text') or '')
                            if str(_th).strip():
                                _thoughts.append(str(_th))
                    if _thoughts:
                        _display_thought_trace("\n".join(_thoughts))
                    _txt = ''.join(parts)
                    if _txt.strip():
                        # Non-stream metrics (Bug 5): usage when reported,
                        # chars/4 estimate otherwise.
                        try:
                            _record_turn_metrics(
                                agent=agent_id or "main",
                                tokens=((_usage or {}).get('completion_tokens')
                                        or max(1, len(_txt) // 4)),
                                elapsed=time.monotonic() - _t0,
                                ctx_tokens=((_usage or {}).get('prompt_tokens')
                                            or _estimate_messages_tokens(message_list)),
                                ctx_max=_model_max_context(_model),
                            )
                        except Exception:
                            pass
                    return _txt
                return ''
        except urllib.error.HTTPError as e:
            if agent_cancel_requested(cancel_event):
                return AGENT_CANCELLED_RESPONSE
            body = e.read().decode('utf-8', errors='replace')[:500]
            if e.code == 401:
                last_error = "[HTTP ERROR 401] Anthropic auth failed. Set a valid API key via /provider key or --api-key"
                learn_error(last_error, f"HTTP 401: {body[:100]}")
            elif e.code == 402:
                # Payment Required — parse the gateway's JSON into a clean
                # human line instead of dumping raw JSON in a tall box with
                # the billing URL split mid-word (owner report 2026-11-24:
                # 'what's this?').
                last_error = _friendly_402(body, _api_base)
                learn_error(last_error, "HTTP 402: billing")
            else:
                last_error = f"[HTTP ERROR {e.code}] {body}"
            # Multi-key fallback (Feature 1) — same 429/402 rotation as the
            # OpenAI-compatible path.
            if e.code in (429, 402) and _key_idx + 1 < len(_key_chain):
                _prev = _key_chain[_key_idx]
                _key_idx += 1
                _api_key = _key_chain[_key_idx]
                viz.status(f"Key {mask_key(_prev)} hit "
                           f"{'rate limit' if e.code == 429 else 'billing limit'} — "
                           f"trying fallback key {mask_key(_api_key)} "
                           f"({_key_idx + 1}/{len(_key_chain)})", "warning")
                continue
            if e.code in (400, 413, 429, 503) and attempt < retry:
                delay = base_delay * (2 ** attempt)
                viz.status(f"API error {e.code}, retrying in {delay}s...", "warning")
                _end_t = time.time() + delay
                while time.time() < _end_t:
                    if agent_cancel_requested(cancel_event):
                        return AGENT_CANCELLED_RESPONSE
                    time.sleep(min(0.5, _end_t - time.time()))
                continue
            break
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            if agent_cancel_requested(cancel_event):
                return AGENT_CANCELLED_RESPONSE
            _local_hint = ""
            _lb = (_api_base or Config.API_BASE or "")
            if "127.0.0.1" in _lb or "localhost" in _lb:
                _local_hint = " — no local server running. Configure a provider: /model or /provider add (wizard)"
            _reason = getattr(e, 'reason', None) or e
            _ft_b = getattr(e, 'first_token_budget', None)
            if _ft_b:
                _local_hint = (f" — the model sent no first token for {_ft_b}s "
                               f"(sse_first_token_timeout; busy boxes can take minutes on big "
                               f"prompts). Raise it: /aitimeout first <seconds>")
            elif 'timed out' in str(_reason).lower() or isinstance(e, TimeoutError):
                _local_hint = (f" — the model did not send a byte within the {_timeout}s wait "
                               f"(flex/priority-tier models queue for a long time). Raise it: /aitimeout <seconds>")
            last_error = f"[NETWORK ERROR] {e}{_local_hint}"
            learn_error(str(e), "network")
            if attempt < retry:
                delay = base_delay * (2 ** attempt)
                viz.status(f"Network error, retrying in {delay}s...", "warning")
                _end_t = time.time() + delay
                while time.time() < _end_t:
                    if agent_cancel_requested(cancel_event):
                        return AGENT_CANCELLED_RESPONSE
                    time.sleep(min(0.5, _end_t - time.time()))
                continue
            break
        except Exception as e:
            if agent_cancel_requested(cancel_event):
                return AGENT_CANCELLED_RESPONSE
            last_error = f"[ERROR] {e}"
            learn_error(str(e), "ask_ai (anthropic) exception")
            break
    return last_error

def _thought_trace_text(*sources):
    """Feature 3: first thinking/reasoning/thought trace found in the given
    response dicts (message-level like message.reasoning, or top-level like
    response['thinking']). Empty string when the model sent none."""
    for src in sources:
        if not isinstance(src, dict):
            continue
        for key in ('thinking', 'reasoning', 'reasoning_content', 'thought'):
            try:
                txt = _content_to_text(src.get(key)).strip()
            except Exception:
                txt = ""
            if txt:
                return txt
    return ''

def _display_thought_trace(thought):
    """Feature 3: render a model thought trace in a dim/secondary color
    BEFORE the main response. Silent no-op when there is nothing to show."""
    text = str(thought or '').strip()
    if not text:
        return
    t = T()
    with stdout_lock:
        try:
            move_to_scroll_bottom()
        except Exception:
            pass
        sys.stdout.write(f"{t['dim']}{text}{RST}\n")
        sys.stdout.flush()

def _content_to_text(content):
    """Normalize message content to a string. Handles OpenAI parts-list
    content ([{"type": "text", "text": ...}]) and null/missing content so
    downstream string methods never crash."""
    if content is None:
        return ''
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict):
                parts.append(str(p.get('text') or p.get('content') or ''))
        return ''.join(parts)
    return str(content)

def _api_error_text(data):
    """Extract a provider error payload returned with HTTP 200 (e.g.
    {"error": {"message": "insufficient quota"}}). Returns '' if absent."""
    err = data.get('error')
    if not err:
        return ''
    if isinstance(err, dict):
        msg = str(err.get('message') or err.get('code') or 'unknown error')
        typ = err.get('type') or 'api_error'
        return f"[ERROR] API error: {msg} ({typ})"
    return f"[ERROR] API error: {err}"

def _tool_calls_to_blocks(tool_calls):
    """Convert OpenAI native tool_calls into Prism32 block text. Pre-trained
    tool-calling models emit structured tool_calls and stop — this bridge
    translates them into ```execute / ```ask blocks so the whole downstream
    pipeline works unchanged."""
    out = []
    for tc in tool_calls or []:
        fn = tc.get('function') or {}
        name = (fn.get('name') or '').lower()
        raw = fn.get('arguments') or '{}'
        try:
            args = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
        except Exception:
            continue
        if not isinstance(args, dict):
            continue
        if name in ('execute', 'run_command', 'shell', 'bash', 'run_shell_command', 'terminal'):
            cmd = args.get('command') or args.get('cmd') or ''
            if isinstance(cmd, str) and cmd.strip():
                out.append(f"```execute\n{cmd.strip()}\n```")
        elif name in ('ask', 'ask_user', 'question', 'ask_operator'):
            q = args.get('question') or args.get('q') or args.get('text') or ''
            if isinstance(q, str) and q.strip():
                out.append(f"```ask\n{q.strip()}\n```")
    return "\n".join(out)

_NATIVE_TOOLS_SCHEMA = [{
    "type": "function",
    "function": {
        "name": "execute",
        "description": ("Run a shell command on the operator's machine and get the output. "
                        "Call this for ANY actionable step — never describe what you will do "
                        "instead of calling it. Chain commands with && ; |."),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "The shell command to run"}
            },
            "required": ["command"]
        }
    }
}, {
    "type": "function",
    "function": {
        "name": "ask",
        "description": "Ask the human operator a question when you are truly blocked.",
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "The question for the operator"}
            },
            "required": ["question"]
        }
    }
}]

def _friendly_402(body, api_base=""):
    """HTTP 402 → a clean, human-readable billing error.

    OpenCode Zen (verified live 2026-11-24) returns JSON like:
      {"error":{"message":"Insufficient balance. ... Top up at
      https://opencode.ai/console/<org>/billing?credits=1. OpenCode Go
      covers only requests to the OpenCode Go provider."}}
    The old path dumped the raw JSON into a tall box with the billing URL
    split mid-word (owner report: 'what's this?'). Extract the message
    and URL, and say the actionable thing: the opencode-go/ namespace
    rides the Go subscription; plain ids bill the credits wallet."""
    msg = ""
    try:
        d = json.loads(body or "{}")
        err = d.get("error")
        if isinstance(err, dict):
            msg = str(err.get("message") or "")
        elif isinstance(err, str):
            msg = err
    except Exception:
        msg = (body or "")[:200]
    url = ""
    m = re.search(r'https?://\S+', msg)
    if m:
        url = m.group(0).rstrip('.,)"')
        msg = msg.replace(url, "").strip()
    gateway = "the gateway"
    try:
        from urllib.parse import urlparse
        gateway = (urlparse(api_base or "").hostname or "") or gateway
    except Exception:
        pass
    lines = [f"[HTTP ERROR 402] Payment required ({gateway}) — pay-as-you-go "
             "credits are empty for this account."]
    if "opencode" in gateway or "opencode" in (url or ""):
        lines.append("Your OpenCode Go plan covers the 'opencode-go/' model "
                     "namespace — e.g.: /set model opencode-go/glm-5.3-flash "
                     "(plain ids like 'glm-5.3' bill credits).")
    elif msg:
        lines.append(msg[:200])
    if url:
        lines.append(f"Top up: {url}")
    lines.append("Or switch provider: /provider use <name>   (list: /provider list)")
    return "\n".join(lines)


def ask_ai(messages, stream=None, retry=2, base_delay=2, cancel_event=None,
            api_base=None, api_key=None, model=None, timeout=None, agent_id=None):
    '''Resilient AI query with retry, backoff, and history trimming.
    `timeout` bounds the HTTP wait (subagents pass a tight one — the main
    AI_TIMEOUT of 3600s exists for queued flex tiers, not for swarm work).
    `agent_id` routes the rich live renderer + turn metrics to a subagent's
    palette color (subagent live view = main agent's format, different
    color); None keeps the main agent's exact current rendering.'''
    _api_base = api_base if api_base is not None else Config.API_BASE
    _api_key = api_key if api_key is not None else Config.API_KEY
    _model = model if model is not None else Config.MODEL
    _timeout = timeout if timeout is not None else Config.AI_TIMEOUT
    # Multi-key fallback (Feature 1): the provider's key chain (primary
    # first). A 429/402 with keys left retries on the NEXT key immediately.
    _key_chain = key_fallback_chain(_api_key) or [_api_key]
    # Credential hardening (/provider key --secure): entries may be
    # libsecret markers ("secret-tool:<name>") — resolve them to real
    # keys at request time so build_headers never sends a marker.
    # Plain keys pass through unchanged.
    _key_chain = [Config.resolve_api_key(_k) for _k in _key_chain if _k] or [""]
    _api_key = _key_chain[0]
    _key_idx = 0
    # Filter empty messages
    clean_messages = []
    for m in messages:
        content = m.get("content", "")
        if isinstance(content, list):
            if content:
                clean_messages.append(m)
        elif str(content).strip():
            clean_messages.append(m)
    if not clean_messages:
        clean_messages = messages[:1]
    
    # Trim history if too large (use model's actual context window)
    clean_messages = trim_history(clean_messages, Config.resolve_context_window(_model))
    # Compress verbose tool results in older turns on EVERY call (not just at
    # the 75% trim threshold). Cuts re-sent token volume — biggest per-request
    # cost saver. Non-destructive: builds a fresh list, recent turns untouched.
    clean_messages = compress_tool_turns(clean_messages)
    # Native Anthropic Messages API path: enables real prompt caching via
    # cache_control markers on the system prompt + oldest user turn. Used
    # whenever the active provider is Anthropic-native (its API only exposes
    # /v1/messages, not OpenAI's /v1/chat/completions). PROMPT_CACHING only
    # toggles the cache_control markers (handled in _build_anthropic_payload),
    # not the endpoint routing, so Anthropic stays correct even when disabled.
    if _resolve_cache_support(api_base=_api_base) == "anthropic":
        return _ask_anthropic_native(clean_messages, stream, retry, base_delay,
                                     cancel_event, _api_base, _api_key, _model,
                                     timeout=_timeout, agent_id=agent_id)

    _base = normalize_api_base(_api_base)
    # Google Gemini's OpenAI-compat surface lives at
    # /v1beta/openai/chat/completions (no extra /v1). normalize_api_base
    # preserves that suffix — append the endpoint without the /v1 for it.
    if _base.lower().endswith('/v1beta/openai'):
        url = f"{_base}/chat/completions"
    else:
        url = f"{_base}/v1/chat/completions"
    payload = {
        "model": _model,
        "messages": clean_messages,
        "stream": stream if stream is not None else Config.STREAM,
        "max_tokens": Config.MAX_RESPONSE_TOKENS,
        "temperature": Config.TEMPERATURE,
    }
    if Config.NATIVE_TOOLS:
        # Native tool-call bridge: advertise an execute/ask tool so
        # tool-trained models use the protocol they were RLHF'd on instead
        # of announcing-and-stopping. Emitted tool_calls are translated back
        # into ```execute blocks inside ask_ai/stream_response.
        payload["tools"] = _NATIVE_TOOLS_SCHEMA
        payload["tool_choice"] = "auto"
    if Config.THINKING_EFFORT:
        payload["reasoning_effort"] = Config.THINKING_EFFORT
    
    last_error = ""
    budget_scaled = False
    # +3 headroom: initial + tools fallback + budget retry; +len(chain)-1 so
    # every fallback key gets its own attempt without starving the retries.
    for attempt in range(retry + 3 + max(0, len(_key_chain) - 1)):
        if agent_cancel_requested(cancel_event):
            return AGENT_CANCELLED_RESPONSE
        _attempt_t0 = time.monotonic()   # metrics: per-attempt elapsed
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode(),
                headers=build_headers(api_key=_api_key, api_base=_api_base),
            )
            with urlopen_with_ssl(req, timeout=_timeout) as resp:
                if stream if stream is not None else Config.STREAM:
                    _sr = stream_response(resp, cancel_event=cancel_event,
                                          agent_id=agent_id,
                                          messages=clean_messages, model=_model)
                    if _sr == RESPONSE_BUDGET_EXHAUSTED and not budget_scaled:
                        budget_scaled = True
                        _prev_mt = payload.get("max_tokens", Config.MAX_RESPONSE_TOKENS)
                        payload["max_tokens"] = max(_prev_mt, min(65536, _prev_mt * 4))
                        viz.status("Model spent its budget on reasoning — retrying with a larger budget", "warning")
                        continue
                    if _sr == RESPONSE_BUDGET_EXHAUSTED:
                        # Second exhaustion (timers audit 2026-11): escalate
                        # once more to the 65536 cap before failing —
                        # reasoning-heavy models burn mid-task, and breaking
                        # here abandoned real work.
                        _mt = payload.get("max_tokens", Config.MAX_RESPONSE_TOKENS)
                        if _mt < 65536:
                            payload["max_tokens"] = 65536
                            viz.status("Budget exhausted twice — final retry with max_tokens=65536", "warning")
                            continue
                        return (f"[ERROR] The model exhausted its entire response budget "
                                f"(max_tokens={_mt}) on reasoning "
                                f"without producing output twice. Raise it: /maxtokens 65536")
                    if (budget_scaled and _sr
                            and not _sr.startswith(('[ERROR', '[CANCELLED', '[HTTP ERROR', '[NETWORK ERROR'))):
                        # Recovery worked — keep the larger budget for the rest
                        # of the session so every later turn doesn't pay for the
                        # failed small-budget call first. Main thread only:
                        # subagents must not mutate session globals.
                        if threading.current_thread() is threading.main_thread():
                            Config.MAX_RESPONSE_TOKENS = payload["max_tokens"]
                    return _sr
                data = json.loads(resp.read().decode())
                if agent_cancel_requested(cancel_event):
                    return AGENT_CANCELLED_RESPONSE
                _track_usage(data.get('usage'))
                _err = _api_error_text(data)
                if _err:
                    return _err
                _choices = data.get('choices') or []
                if _choices:
                    _msg = _choices[0].get('message', {}) or {}
                    content = _content_to_text(_msg.get('content'))
                    _blocks = _tool_calls_to_blocks(_msg.get('tool_calls'))
                    if _blocks:
                        content = (content + "\n" + _blocks).strip()
                    # Feature 3: thinking/reasoning/thought traces (Claude-style
                    # thinking, message.reasoning, response['thinking'], ...) —
                    # pulled out here so they render dim BEFORE the response.
                    _thought = _thought_trace_text(_msg, data)
                    # Budget-exhaustion-by-reasoning (non-stream): length-capped
                    # with no content but reasoning present
                    if (not content.strip() and _choices[0].get('finish_reason') == 'length'
                            and (_msg.get('reasoning') or _msg.get('reasoning_content'))):
                        if not budget_scaled:
                            budget_scaled = True
                            _prev_mt = payload.get("max_tokens", Config.MAX_RESPONSE_TOKENS)
                            payload["max_tokens"] = max(_prev_mt, min(65536, _prev_mt * 4))
                            viz.status("Model spent its budget on reasoning — retrying with a larger budget", "warning")
                            continue
                        # Second exhaustion: escalate to the 65536 cap before
                        # failing (timers audit 2026-11 — mid-task abandonment).
                        _mt = payload.get("max_tokens", Config.MAX_RESPONSE_TOKENS)
                        if _mt < 65536:
                            payload["max_tokens"] = 65536
                            viz.status("Budget exhausted twice — final retry with max_tokens=65536", "warning")
                            continue
                        return (f"[ERROR] The model exhausted its entire response budget "
                                f"(max_tokens={_mt}) on reasoning "
                                f"without producing output twice. Raise it: /maxtokens 65536")
                    if (budget_scaled and content
                            and threading.current_thread() is threading.main_thread()):
                        Config.MAX_RESPONSE_TOKENS = payload["max_tokens"]
                    if _thought:
                        _display_thought_trace(_thought)
                    if content.strip():
                        # Non-stream metrics (Bug 5): reported usage when
                        # present, chars/4 estimate otherwise; elapsed is
                        # the successful attempt's whole call (there is no
                        # first-token boundary without streaming).
                        try:
                            _ns_usage = data.get('usage') or {}
                            _record_turn_metrics(
                                agent=agent_id or "main",
                                tokens=(_ns_usage.get('completion_tokens')
                                        or max(1, len(content) // 4)),
                                elapsed=time.monotonic() - _attempt_t0,
                                ctx_tokens=(_ns_usage.get('prompt_tokens')
                                            or _estimate_messages_tokens(clean_messages)),
                                ctx_max=_model_max_context(_model),
                            )
                        except Exception:
                            pass
                    return content
                return ''
        except urllib.error.HTTPError as e:
            if agent_cancel_requested(cancel_event):
                return AGENT_CANCELLED_RESPONSE
            body = e.read().decode('utf-8', errors='replace')[:500]
            if e.code == 400 and 'tools' in payload and 'tool' in body.lower():
                # Provider rejects the tools parameter — drop it and retry
                # once in block-only mode instead of failing the request.
                payload.pop('tools', None)
                payload.pop('tool_choice', None)
                viz.status("Provider rejected tools — retrying in block-only mode", "warning")
                continue
            if e.code == 401:
                _sent = mask_key(_api_key if _api_key is not None else Config.API_KEY)
                if _sent == "<none>":
                    last_error = ("[HTTP ERROR 401] Authentication failed — NO API key was sent. "
                                  "Set one: /provider key <key> (persistent) or --api-key <key> (this session only)")
                else:
                    last_error = (f"[HTTP ERROR 401] Authentication failed — key sent: {_sent}. "
                                  f"If that is an old/rotated key, update it: /provider key <key> "
                                  f"(persistent) or --api-key <key> (this session only)")
                learn_error(last_error, f"HTTP 401: {body[:100]}")
            elif e.code == 402:
                # Payment Required — clean human line, not a raw-JSON box
                # (owner report 2026-11-24).
                last_error = _friendly_402(body, _api_base)
                learn_error(last_error, "HTTP 402: billing")
            else:
                last_error = f"[HTTP ERROR {e.code}] {body}"
            # Multi-key fallback (Feature 1): usage limits are PER KEY —
            # a 429 (rate limit) / 402 (billing) with fallbacks left retries
            # on the next key immediately instead of failing the request.
            if e.code in (429, 402) and _key_idx + 1 < len(_key_chain):
                _prev = _key_chain[_key_idx]
                _key_idx += 1
                _api_key = _key_chain[_key_idx]
                viz.status(f"Key {mask_key(_prev)} hit "
                           f"{'rate limit' if e.code == 429 else 'billing limit'} — "
                           f"trying fallback key {mask_key(_api_key)} "
                           f"({_key_idx + 1}/{len(_key_chain)})", "warning")
                continue
            if e.code in (400, 413, 429, 503) and attempt < retry:
                # Honor Retry-After when the provider sends it (timers audit
                # 2026-11): flex tiers answer over-quota with minutes-long
                # windows; a 2s re-hit just burns the attempts.
                delay = base_delay * (2 ** attempt)
                if e.code in (429, 503):
                    _ra = None
                    try:
                        _ra = e.headers.get('Retry-After') or e.headers.get('retry-after')
                    except Exception:
                        pass
                    if _ra:
                        try:
                            delay = max(delay, min(float(_ra), 120.0))
                        except (ValueError, TypeError):
                            pass
                    if delay < 30:
                        delay = 30
                viz.status(f"API error {e.code}, retrying in {int(delay)}s...", "warning")
                _end_t = time.time() + delay
                while time.time() < _end_t:
                    if agent_cancel_requested(cancel_event):
                        return AGENT_CANCELLED_RESPONSE
                    time.sleep(min(0.5, _end_t - time.time()))
                # Trim history more aggressively on retry
                if e.code in (400, 413):
                    clean_messages = trim_history(clean_messages, int(Config.resolve_context_window() * 0.6))
                    payload["messages"] = clean_messages
                continue
            break
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            if agent_cancel_requested(cancel_event):
                return AGENT_CANCELLED_RESPONSE
            _local_hint = ""
            _lb = (_api_base or Config.API_BASE or "")
            if "127.0.0.1" in _lb or "localhost" in _lb:
                _local_hint = " — no local server running. Configure a provider: /model or /provider add (wizard)"
            _reason = getattr(e, 'reason', None) or e
            _ft_b = getattr(e, 'first_token_budget', None)
            if _ft_b:
                _local_hint = (f" — the model sent no first token for {_ft_b}s "
                               f"(sse_first_token_timeout; busy boxes can take minutes on big "
                               f"prompts). Raise it: /aitimeout first <seconds>")
            elif 'timed out' in str(_reason).lower() or isinstance(e, TimeoutError):
                _local_hint = (f" — the model did not send a byte within the {_timeout}s wait "
                               f"(flex/priority-tier models queue for a long time). Raise it: /aitimeout <seconds>")
            last_error = f"[NETWORK ERROR] {e}{_local_hint}"
            learn_error(str(e), "network")
            if attempt < retry:
                delay = base_delay * (2 ** attempt)
                viz.status(f"Network error, retrying in {delay}s...", "warning")
                _end_t = time.time() + delay
                while time.time() < _end_t:
                    if agent_cancel_requested(cancel_event):
                        return AGENT_CANCELLED_RESPONSE
                    time.sleep(min(0.5, _end_t - time.time()))
                continue
            break
        except Exception as e:
            if agent_cancel_requested(cancel_event):
                return AGENT_CANCELLED_RESPONSE
            last_error = f"[ERROR] {e}"
            learn_error(str(e), "ask_ai exception")
            break

    return last_error

def _shutdown_resp_socket(resp):
    """Best-effort immediate teardown of a (possibly wrapped) HTTP
    response socket. shutdown(SHUT_RDWR) wakes a read blocked in another
    thread instantly; a plain close() would wait on that reader's buffer
    lock — the close-deadlock that kept the 2026-12-18 session looking
    'stuck after Escape' even once the cancel was honored."""
    try:
        candidates = [resp]
        _inner = getattr(resp, "_resp", None)     # _AnthropicToOpenAIStream
        if _inner is not None:
            candidates.append(_inner)
        for obj in candidates:
            fp = getattr(obj, "fp", None)
            raw = getattr(fp, "raw", None) if fp is not None else None
            sock = getattr(raw, "_sock", None) if raw is not None else None
            if isinstance(sock, socket.socket):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                    return True
                except OSError:
                    continue
    except Exception:
        pass
    return False


def _sse_first_token_budget():
    """Seconds a streaming response may stay silent before its FIRST line
    (first-token watchdog). None when disabled (0 / bad value → off).
    Tests drop this to ~1s to exercise the watchdog quickly."""
    try:
        v = int(Config.SSE_FIRST_TOKEN_TIMEOUT)
    except Exception:
        return None
    return v if v > 0 else None


def _iter_resp_lines_cancelable(resp, cancel_event=None):
    """Yield response lines while keeping the keyboard alive.

    Remote incident 2026-12-18 ("had to end with escape but got stuck"):
    `for line in resp` parks the loop inside socket readline() — the
    agent-cancel flag is only checked BETWEEN lines, so when the model
    server stalls mid-stream (busy llama.cpp box, wedged connection) the
    keystrokes were never read: Escape set nothing, the STOPPED box
    never came, and the only way out looked like launching a second
    process (which then fought the first over the session file).

    Design: a daemon reader thread performs the ORIGINAL blocking line
    iteration (chunked/content-length decoding stays inside
    http.client — a socket-timeout hack poisons makefile-backed
    responses with 'cannot read from timed out object') and pushes
    lines into a queue. The consumer pulls with a 0.25s timeout: while
    the server is silent it polls the interjection keyboard
    (Escape/Ctrl-C/typed text keep working) and honors the cancel flag
    within ~0.25s even with NO stream data flowing. On exit the
    response socket is shutdown() so the reader thread (and the caller's
    `with resp:` close) never deadlock on a wedged connection. Network
    exceptions are re-raised on the consuming thread so ask_ai's retry
    logic keeps seeing them.

    First-token watchdog (remote incident 2026-12-18, "network issue"):
    before the FIRST line arrives the only bound was the raw socket
    timeout (AI_TIMEOUT = 3600s for the main agent) — a wedged or
    queue-swamped endpoint meant up to an hour of dead air with no
    status, no retry, no swarm failover. A live session sat 22 minutes
    silently in prompt eval behind other tenants. Now: silence before
    the first line gets a visible heartbeat every 2 minutes and trips
    TimeoutError at Config.SSE_FIRST_TOKEN_TIMEOUT (default 600s, 0
    disables) — ask_ai classifies it as a network error, so the normal
    retry → fallback-provider ladder engages in minutes instead of an
    hour. Gaps AFTER the first token are left to the socket timeout:
    thinking models legitimately pause mid-stream.
    """
    q = queue.Queue()
    _EOF = object()

    def _reader():
        try:
            for line in resp:
                q.put(line)
        except BaseException as e:
            q.put(e)
        finally:
            q.put(_EOF)

    threading.Thread(target=_reader, daemon=True,
                     name="prism32-stream-reader").start()
    # First-token watchdog state (see docstring).
    _ft_budget = _sse_first_token_budget()
    _ft_t0 = time.monotonic()
    _ft_deadline = (_ft_t0 + _ft_budget) if _ft_budget else None
    _ft_next_heartbeat = _ft_t0 + 120.0
    _got_line = False
    try:
        while True:
            try:
                item = q.get(timeout=0.25)
            except queue.Empty:
                # No stream data right now: keep the keyboard alive so
                # Escape still lands while the server thinks. Main thread
                # ONLY — subagent streams run on their own threads and
                # must never race the main reader's poll state.
                if _INTERJECTION_ACTIVE and _can_cancel_foreground_input():
                    try:
                        _interjection_poll()
                    except Exception:
                        pass
                if agent_cancel_requested(cancel_event):
                    return
                if not _got_line and _ft_deadline is not None:
                    _now = time.monotonic()
                    if _now >= _ft_next_heartbeat:
                        _ft_next_heartbeat = _now + 120.0
                        try:
                            viz.status(
                                f"waiting for first token from the model "
                                f"({int(_now - _ft_t0)}s — big prompt evals can take "
                                f"minutes on busy boxes; giving up in "
                                f"{int(_ft_deadline - _now)}s)", "info")
                        except Exception:
                            pass
                    if _now > _ft_deadline:
                        _te = TimeoutError(
                            "stream first-token timeout: no data for "
                            f"{int(_now - _ft_t0)}s before the first token "
                            f"(sse_first_token_timeout={_ft_budget}s)")
                        _te.first_token_budget = _ft_budget
                        raise _te
                continue
            if item is _EOF:
                return
            if isinstance(item, BaseException):
                raise item
            _got_line = True
            yield item
    finally:
        # Reader still parked on a wedged socket (cancel / early return)?
        # shutdown() unblocks it now; close() alone would wait on its
        # buffer lock inside the caller's `with resp:` exit.
        _shutdown_resp_socket(resp)


def stream_response(resp, cancel_event=None, agent_id=None, messages=None, model=None):
    """Stream a model response with the rich live renderer.

    agent_id: when set (subagent turns), the SAME rich format renders in
    that subagent's palette color (subagent_color) — prefix, text accents
    and dividers. The MAIN agent (agent_id=None) keeps its exact current
    format (user report 2026-12: "rich main agent view format unchanged;
    subagents show the formatting like main agent just different colors").

    messages/model: best-effort context for the per-turn metrics line
    (ctx estimate when the endpoint reports no usage; /max from the
    model's known window)."""
    full = ""
    t = T()
    reasoning_mode = False
    agent_prefix_printed = False
    stream_color = None
    display_buf = ""
    display_color = None
    last_flush = time.monotonic()
    fence_state = {"pending": "", "hidden": False}
    footer_released = False
    tool_calls_acc = {}  # index -> {'name': str, 'args': [str fragments]}
    finish_reason = None
    reasoning_seen = False
    # Per-turn metrics (Bug 5): first-token → end-of-stream speed, usage
    # tokens when the endpoint reports them (chars/4 estimate otherwise).
    _t_first_token = None
    _usage_in = None
    _usage_out = None
    # Subagent palette passthrough: the whole rich render (prefix, text)
    # uses the agent's assigned color instead of the theme primary.
    _agent_color = subagent_color(agent_id) if agent_id else None
    # Keyboard ownership (user report 2026-12): the interjection reader
    # belongs to whoever STARTED it (main turn / run_cancelable_blocking /
    # run_cmd / _pause_gate). The old unconditional `finally:
    # _interjection_stop()` below tore down that OUTER reader after the
    # first stream of a turn — every later stream inside the same ask_ai
    # (network retry, 429 multi-key fallback, budget re-ask, announce
    # nudge) then ran with the terminal restored to cooked mode, so
    # Ctrl+P / Ctrl+R were echoed as `^P`/`^R`, arrows as literal `^[[D`
    # bytes, and none of them ever reached the handler. Only own (and
    # clean up) a reader this call started itself. Subagent threads never
    # own or poll the keyboard (the main thread drives it).
    _owned_reader = False
    if _can_cancel_foreground_input() and not _INTERJECTION_ACTIVE:
        _interjection_start()
        _owned_reader = True

    def _filter_visible_content(text, final=False):
        data = fence_state["pending"] + text
        fence_state["pending"] = ""
        # Hide non-standard tool-call modal tags during streaming
        for tag in ['<|tool_calls_section_begin|>', '<|tool_calls_section_end|>',
                     '<|tool_call_begin|>', '<|tool_call_end|>',
                     '<|tool_call_argument_begin|>',
                     # fullwidth kimi/deepseek spellings
                     '<｜tool▁calls▁section▁begin｜>', '<｜tool▁calls▁section▁end｜>',
                     '<｜tool▁call▁begin｜>', '<｜tool▁call▁end｜>',
                     '<｜tool▁call▁argument▁begin｜>']:
            data = data.replace(tag, '')
        data = re.sub(r'functions\.\w+:\d+\s*', '', data)
        out = []
        i = 0
        while i < len(data):
            if fence_state["hidden"]:
                end = data.find("```", i)
                if end == -1:
                    fence_state["pending"] = data[-2:] if len(data) > 2 else data
                    return "".join(out)
                fence_state["hidden"] = False
                i = end + 3
                if i < len(data) and data[i] == "\n":
                    i += 1
                continue

            start = data.find("```", i)
            if start == -1:
                if final:
                    out.append(data[i:])
                    fence_state["pending"] = ""
                else:
                    keep = 10
                    if len(data) - i > keep:
                        out.append(data[i:len(data)-keep])
                        fence_state["pending"] = data[len(data)-keep:]
                    else:
                        fence_state["pending"] = data[i:]
                return "".join(out)

            out.append(data[i:start])
            line_end = data.find("\n", start)
            if line_end == -1:
                fence_state["pending"] = data[start:]
                return "".join(out)
            fence_line = data[start:line_end].strip().lower()
            if fence_line.startswith("```execute") or fence_line.startswith("```ask"):
                fence_state["hidden"] = True
                i = line_end + 1
            else:
                out.append(data[start:line_end + 1])
                i = line_end + 1
        return "".join(out)

    def _queue_display(text, color_key):
        nonlocal display_buf, display_color, stream_color, agent_prefix_printed, last_flush, _t_first_token
        if not text:
            return
        if _t_first_token is None:
            _t_first_token = time.monotonic()   # metrics: speed window opens
        if display_color != color_key:
            _flush_display(force=True)
            display_color = color_key
        display_buf += text
        now = time.monotonic()
        if "\n" in display_buf or len(display_buf) >= 64 or now - last_flush >= 0.06:
            _flush_display(force=True)

    def _flush_display(force=False, final=False):
        nonlocal display_buf, stream_color, agent_prefix_printed, last_flush, footer_released
        if not display_buf:
            return
        if not force and not final and "\n" not in display_buf and len(display_buf) < 64:
            return
        # Adaptive line buffering (live report 2026-12-21): with SEVERAL
        # agents streaming at once, partial-line flushes let every other
        # writer's line-close chop the stream into one-word fragments.
        # In multi-agent mode write only COMPLETE lines — the partial
        # tail stays in display_buf until its newline arrives (final=True
        # — message end/cancel — always writes the tail). Single-stream
        # keeps the live typing feel (char-granular flushes).
        _multi = False
        try:
            with _subagent_lock:
                _multi = any(not sa.done for sa in _SUBAGENTS.values())
        except Exception:
            _multi = False
        if not _multi:
            _multi = threading.current_thread().name != "MainThread"
        if _multi and not final:
            _cut = display_buf.rfind("\n")
            if _cut == -1:
                last_flush = time.monotonic()
                return                  # no complete line yet — hold
            _write, display_buf = display_buf[:_cut + 1], display_buf[_cut + 1:]
        else:
            _write = display_buf
        if not _write:
            return
        if not footer_released:
            footer_released = True
            # Lines scrolled off a DECSTBM scroll region are discarded by real
            # terminals instead of entering the scrollback buffer — release the
            # reserved footer before streaming text so the full conversation is
            # preserved and the user can scroll all the way to the top.
            try:
                _footer_animate_stop()
            except Exception:
                pass
            try:
                release_footer_for_output()
            except Exception:
                pass
        color = t['dim'] if display_color == "reasoning" else (_agent_color or t['primary'])
        with stdout_lock:
            move_to_scroll_bottom()
            # Another stream left a partial line open — close it so this
            # message starts on its own line (line-granular interleave,
            # never character mixing).
            _close_open_stream_line()
            if not agent_prefix_printed:
                if _agent_color:
                    # Subagent live view: same rich prefix shape, the
                    # agent's palette color instead of the theme primary.
                    sys.stdout.write(f" {_agent_color}<{agent_id}>:{RST} ")
                else:
                    prefix_color = t['accent'] if display_color == "reasoning" else t['primary']
                    sys.stdout.write(f" {prefix_color}<{Config.AGENT_NAME}>:{RST} ")
                agent_prefix_printed = True
                stream_color = None
            if stream_color != display_color:
                sys.stdout.write(color)
                stream_color = display_color
            sys.stdout.write(_write)
            sys.stdout.flush()
            # Track the dangling partial line for the NEXT writer (stream
            # line protection — see _close_open_stream_line). Inside the
            # lock: no reader can see the write before the flag.
            _STREAM_LINE_OPEN["open"] = not _write.endswith("\n")
            _STREAM_LINE_OPEN["color"] = color if not _write.endswith("\n") else ""
        if not _multi or final:
            display_buf = ""
        last_flush = time.monotonic()
    
    with stdout_lock:
        move_to_scroll_bottom()
    
    try:
        for line in _iter_resp_lines_cancelable(resp, cancel_event=cancel_event):
            if agent_cancel_requested(cancel_event):
                break
            line = line.decode('utf-8', errors='ignore').strip()
            if line and line.startswith('data:'):
                line = 'data: ' + line[5:].lstrip()
            if not line or not line.startswith('data: '):
                continue
            data = line[6:]
            if data == '[DONE]':
                break
            try:
                chunk = json.loads(data)
                _err = _api_error_text(chunk)
                if _err:
                    _flush_display(final=True)
                    with stdout_lock:
                        sys.stdout.write(RST + SHOW)
                    return _err
                usage = chunk.get('usage')
                if usage:
                    _track_usage(usage)
                    # Metrics (best-effort, never breaks compat): reported
                    # prompt/completion tokens when the endpoint sends
                    # usage in the final SSE chunk (OpenAI include_usage,
                    # llama.cpp builds); chars/4 estimate otherwise.
                    try:
                        _ui = (usage.get('prompt_tokens')
                               or usage.get('input_tokens') or 0)
                        _uo = (usage.get('completion_tokens')
                               or usage.get('output_tokens') or 0)
                        if _ui:
                            _usage_in = _ui
                        if _uo:
                            _usage_out = _uo
                    except Exception:
                        pass
                _choices = chunk.get('choices') or []
                if not _choices:
                    continue
                _fr = _choices[0].get('finish_reason')
                if _fr:
                    finish_reason = _fr
                delta = _choices[0].get('delta', {})
                content = _content_to_text(delta.get('content'))
                # Feature 3: thought traces — thinking/reasoning/thought
                # fields (Claude thinking deltas, message.reasoning, ...)
                # render dim before the main response text.
                reasoning = (_content_to_text(delta.get('reasoning_content'))
                             or _content_to_text(delta.get('reasoning'))
                             or _content_to_text(delta.get('thinking'))
                             or _content_to_text(delta.get('thought')))
                if not reasoning:
                    # content_block form: {"content_block": {"type": "thinking", ...}}
                    _cb = delta.get('content_block')
                    if isinstance(_cb, dict) and _cb.get('type') in ('thinking', 'reasoning', 'thought'):
                        reasoning = (_content_to_text(_cb.get('thinking'))
                                     or _content_to_text(_cb.get('reasoning'))
                                     or _content_to_text(_cb.get('thought'))
                                     or _content_to_text(_cb.get('text')))
                if reasoning:
                    reasoning_seen = True

                # Native tool-call bridge: accumulate tool_calls fragments
                # (id/name appear once, arguments stream as string chunks).
                for _tc in delta.get('tool_calls') or []:
                    _idx = _tc.get('index', 0)
                    _ent = tool_calls_acc.setdefault(_idx, {'name': '', 'args': []})
                    _fn = _tc.get('function') or {}
                    if _fn.get('name'):
                        _ent['name'] = _fn['name']
                    if _fn.get('arguments'):
                        _ent['args'].append(_fn['arguments'])
                        if not _ent.get('shown'):
                            _ent['shown'] = True
                            try:
                                viz.status(f"tool call: {_ent['name']}(...)", "info")
                            except Exception:
                                pass

                if reasoning:
                    _queue_display(reasoning, "reasoning")
                    reasoning_mode = True
                
                if content:
                    if reasoning_mode:
                        _queue_display("\n", "content")
                        reasoning_mode = False
                    _queue_display(_filter_visible_content(content), "content")
                    full += content
            except json.JSONDecodeError:
                continue

            # Main thread only: subagent streams never touch the shared
            # reader state (the main turn/prompt owns the keyboard).
            if _can_cancel_foreground_input():
                inj = _interjection_poll()
                if inj is _INTERJECTION_CANCEL or agent_cancel_requested(cancel_event):
                    request_agent_cancel(cancel_event=cancel_event)
                    _queue_display(_filter_visible_content("", final=True), "content")
                    _flush_display(final=True)
                    with stdout_lock:
                        sys.stdout.write(RST + SHOW)
                    return AGENT_CANCELLED_RESPONSE
            elif agent_cancel_requested(cancel_event):
                request_agent_cancel(cancel_event=cancel_event)
                _queue_display(_filter_visible_content("", final=True), "content")
                _flush_display(final=True)
                with stdout_lock:
                    sys.stdout.write(RST + SHOW)
                return AGENT_CANCELLED_RESPONSE
            # Don't cancel on typed interjection — only Escape should abort streaming.
            # If user typed a message during streaming, _INTERJECTION_RESULT captures
            # it. The caller (main loop ~line 9375) appends it to history and continues.
        
        if agent_cancel_requested(cancel_event):
            _queue_display(_filter_visible_content("", final=True), "content")
            _flush_display(final=True)
            with stdout_lock:
                sys.stdout.write(RST + SHOW)
            return AGENT_CANCELLED_RESPONSE

        # Native tool-call bridge: translate accumulated tool_call fragments
        # into execute/ask blocks so the standard pipeline picks them up.
        if tool_calls_acc:
            _synth_tcs = []
            for _idx in sorted(tool_calls_acc):
                _ent = tool_calls_acc[_idx]
                _synth_tcs.append({'function': {'name': _ent['name'],
                                                'arguments': ''.join(_ent['args'])}})
            _blocks_txt = _tool_calls_to_blocks(_synth_tcs)
            if _blocks_txt:
                full = (full + "\n" + _blocks_txt).strip()

        # Budget-exhaustion-by-reasoning: the model streamed a long chain of
        # thought, hit the max_tokens cap mid-reasoning, and never produced a
        # single character of actual content. Signal the caller so it can
        # retry with a scaled-up budget instead of reporting 'no response'.
        if not full.strip() and reasoning_seen and finish_reason == 'length':
            _flush_display(final=True)
            with stdout_lock:
                sys.stdout.write(RST + SHOW)
            return RESPONSE_BUDGET_EXHAUSTED

        _queue_display(_filter_visible_content("", final=True), "content")
        _flush_display(final=True)
        with stdout_lock:
            sys.stdout.write(RST + SHOW)
        # Per-turn metrics (Bug 5): speed = first token → end of stream;
        # tokens from reported usage when present, chars/4 estimate
        # otherwise. Queued for the agent loop to print at the bottom of
        # the message (distinct dim line), and persisted in the log.
        if full.strip():
            try:
                _elapsed = (time.monotonic() - _t_first_token
                            if _t_first_token is not None else None)
                _record_turn_metrics(
                    agent=agent_id or "main",
                    tokens=_usage_out if _usage_out else max(1, len(full) // 4),
                    elapsed=_elapsed,
                    ctx_tokens=_usage_in if _usage_in else _estimate_messages_tokens(messages),
                    ctx_max=_model_max_context(model),
                )
            except Exception:
                pass
        return full
    except Exception:
        try:
            _queue_display(_filter_visible_content("", final=True), "content")
            _flush_display(final=True)
            with stdout_lock:
                sys.stdout.write(RST + SHOW)
        except Exception:
            pass
        raise
    finally:
        # Only release a reader we acquired above — never tear down the
        # outer owner's reader/termios (see the ownership note at the top).
        if _owned_reader:
            try:
                _interjection_stop()
            except Exception:
                pass
_RE_TOOL_CALL_NATIVE = re.compile(r'<\|tool_call_begin\|>.*?<\|tool_call_argument_begin\|>\s*(\{.*?\})\s*<\|tool_call_end\|>', re.DOTALL)

def looks_like_announcement(text):
    """True if a text-only reply reads like an announced action ('Let me verify
    ...', 'I'll commit the fix:', trailing colon) rather than a final answer.
    Used to auto-nudge models that announce-then-stop instead of emitting the
    execute block."""
    if not text:
        return False
    t = strip_ansi(text).strip()
    if not t:
        return False
    if t.endswith(":") or t.endswith("："):
        return True
    # 'let me know if...' asks the user a question — not an action
    if re.search(r"(?i)\blet me know\b", t):
        return False
    if re.search(r"(?i)\b(?:i|we)(?:'ll| will| shall|(?: a|' )?m going to)\s+\S", t):
        return True
    if re.search(r"(?i)\blet (?:me|us)\s+\S", t):
        return True
    return False

def _unclosed_command_fence(text):
    """True if the response opens a ```execute/```ask block that is never
    closed — the classic signature of finish_reason=length truncation. The
    partial block yields no extractable command, the tail text never renders,
    and (without this check) the turn ends silently as if the agent stopped."""
    if not text:
        return False
    open_tag = None
    for m in re.finditer(r'```[^\n]*', text):
        tok = m.group(0).strip().lower()
        if open_tag is None:
            if tok.startswith('```execute') or tok.startswith('```ask'):
                open_tag = tok
        else:
            open_tag = None
    return open_tag is not None

def heal_response(text):
    """Convert non-standard tool-calling formats to proper execute blocks.
    Returns (healed_text, was_healed)."""
    healed = False
    # Normalize fullwidth kimi/deepseek token spellings first
    # (<｜tool▁calls▁section▁begin｜> uses U+FF5C pipes and U+2581 blocks) so
    # every ASCII pattern below also matches those variants.
    text = text.replace('\uff5c', '|').replace('\u2581', '_')

    def _replace_native(m):
        nonlocal healed
        healed = True
        try:
            obj = json.loads(m.group(1))
            if 'command' in obj:
                return f"```execute\n{obj['command']}\n```"
        except Exception:
            pass
        return ''

    text = _RE_TOOL_CALL_NATIVE.sub(_replace_native, text)
    text = re.sub(r'<\|tool_calls_section_begin\|>', '', text)
    text = re.sub(r'<\|tool_calls_section_end\|>', '', text)
    text = re.sub(r'<\|tool_call_begin\|>', '', text)
    text = re.sub(r'<\|tool_call_end\|>', '', text)
    text = re.sub(r'<\|tool_call_argument_begin\|>', '', text)
    text = re.sub(r'functions\.\w+:\d+', '', text)

    if not healed and '```execute' not in text:
        # Anthropic-style XML tool calls:
        # <invoke name="execute"><parameter name="command">date</parameter></invoke>
        def _replace_xml(m):
            nonlocal healed
            cmd = (m.group(1) or '').strip()
            if cmd:
                healed = True
                return f"\n```execute\n{cmd}\n```\n"
            return m.group(0)
        text = re.sub(r'<invoke[^>]*>\s*<parameter\s+name\s*=\s*["\']?command["\']?\s*>(.*?)</parameter>.*?</invoke>',
                      _replace_xml, text, flags=re.DOTALL)

        # OpenAI-style nested tool calls:
        # {"name": "execute", "arguments": {"command": "du -sh /var"}}
        def _replace_nested(m):
            nonlocal healed
            try:
                obj = json.loads(m.group(0))
                args = obj.get('arguments', {})
                cmd = args.get('command') if isinstance(args, dict) else None
                if isinstance(cmd, str) and cmd.strip():
                    healed = True
                    return f"\n```execute\n{cmd}\n```"
            except Exception:
                pass
            return m.group(0)
        text = re.sub(r'\{\s*"name"\s*:\s*"[^"]*"\s*,\s*"arguments"\s*:\s*\{[^{}]*\}\s*\}',
                      _replace_nested, text)

        # Flat JSON objects containing a command key (any position, extra
        # keys allowed): {"command": "ls -la", "explanation": "..."}
        # GUARD (accuracy audit 2026-11): only heal when the bare JSON IS the
        # response — a model writing a JSON *example* in prose (documentation,
        # config snippets) must not have its example executed. When there is
        # real prose around the object, the announce/nudge machinery asks for
        # a proper execute block instead (a safe failure mode).
        _prose_outside = re.sub(r'\{[^{}]+\}', '', text)
        _prose_outside = re.sub(r'```[\w]*', '', _prose_outside).strip()
        if len(_prose_outside) < 40:
            def _replace_flat(m):
                nonlocal healed
                try:
                    obj = json.loads(m.group(0))
                except Exception:
                    return m.group(0)
                if isinstance(obj, dict):
                    cmd = obj.get('command')
                    if isinstance(cmd, str) and cmd.strip():
                        healed = True
                        return f"```execute\n{cmd}\n```"
                return m.group(0)
            text = re.sub(r'\{[^{}]+\}', _replace_flat, text)

    return text, healed

def extract_blocks(text, tag):
    _re = _RE_EXEC_BLOCK if tag == 'execute' else _RE_ASK_BLOCK
    blocks = [b.strip() for b in _re.findall(text)]
    
    if tag == 'execute' and not blocks:
        for m in _RE_TOOL_CALL_NATIVE.finditer(text):
            try:
                obj = json.loads(m.group(1))
                if 'command' in obj:
                    blocks.append(obj['command'])
            except Exception:
                pass
    
    return blocks

def clean_response(text):
    clean = text
    # Normalize fullwidth kimi/deepseek token spellings so the ASCII strip
    # patterns below also match them
    clean = clean.replace('\uff5c', '|').replace('\u2581', '_')
    # Strip Prism32 execute/ask blocks
    for tag in ('execute', 'ask'):
        clean = re.sub(rf'```{tag}\r?\n.*?```', '', clean, flags=re.DOTALL)
    # Strip non-standard tool-calling formats (GLM, Qwen, etc)
    clean = re.sub(r'<\|tool_calls_section_begin\|>.*?<\|tool_calls_section_end\|>', '', clean, flags=re.DOTALL)
    clean = re.sub(r'<\|tool_call_begin\|>.*?<\|tool_call_end\|>', '', clean, flags=re.DOTALL)
    clean = re.sub(r'<\|tool_calls_section_begin\|>|<\|tool_call_argument_begin\|>', '', clean)
    clean = re.sub(r'<\|tool_calls_section_end\|>|<\|tool_call_end\|>', '', clean)
    clean = re.sub(r'functions\.\w+:\d+', '', clean)
    return clean.strip()

def clean_ask_blocks(text):
    """Remove ask blocks while preserving execute blocks for the agent loop."""
    clean = text
    clean = re.sub(r'```ask\r?\n.*?```', '', clean, flags=re.DOTALL)
    return clean.strip()

# ── Context Builder ──────────────────────────────────────────

def build_context():
    info = get_system_info()
    mem = memory_context()
    extra = ""
    if _PluginHooks._extra_context:
        extra = "\n" + "\n".join(_PluginHooks._extra_context) + "\n"
    soul = read_soul()
    soul_block = f"\nCUSTOM RULES (soul.md):\n{soul}\n" if soul else ""
    startup_mem = startup_memory_context()
    startup_block = f"\nSTARTUP MEMORY ({STARTUP_MEMORY_FILE}):\n{startup_mem}\n" if startup_mem else ""
    harness_block = f"\n{harness_context()}\n"
    evolve_block = f"\n{evolve_context()}\n" if _EVOLVE_MODE else ""
    # Shared quantum state: subagents get this injected in their system
    # prompt — the main agent needs it too, or it only sees shared keys
    # after manually running /quantum (README: "system prompt is rebuilt
    # mid-task to include the latest quantum state").
    quantum_block = ""
    try:
        # Gate on DATA PRESENCE, not the consumed is_used() flag: the footer
        # drains was_used() every 0.3s, so during quiet windows the old gate
        # silently dropped the entire quantum block from rebuilt prompts
        # mid-task (accuracy bug, audit 2026-11).
        _qdata = _quantum.items()
        if _qdata:
            quantum_block = f"\nSHARED QUANTUM CONTEXT (cross-agent state; /quantum to read or write):\n{str(_quantum)}\n"
    except Exception:
        pass
    
    # List available plugin commands that the AI can invoke via execute blocks
    # (hidden commands are deliberately not advertised to the model)
    plugin_cmds = [cmd.name for cmd in registry.all()
                   if cmd.name not in ("help", "quit", "goal") and not cmd.hidden]
    plugin_block = ""
    if plugin_cmds:
        plugin_block = f"\nAvailable plugin commands (use in ```execute blocks): {', '.join(sorted(plugin_cmds))}\n"
    
    return (
        f"System: {info.get('os', '')} {info.get('arch', '')}\n"
        f"CPU: {info.get('cpu', '')}\nRAM: {info.get('ram', '')}\n"
        f"Disk: {info.get('disk', '')}\nIP: {info.get('ip', '')}\n"
        f"Uptime: {info.get('uptime', '')}\nCWD: {os.getcwd()}\n"
        f"Memory:{mem}\n{extra}{startup_block}{soul_block}{quantum_block}{harness_block}{evolve_block}{plugin_block}\nPROMPTSHARD status: {read_promptshard().get('status', 'active')} | Captain agent delegates using /delegate and /spawn with quantum context syncing."
    )

# ── User Interaction (ask / interject) ──────────────────────

def ask_user(question):
    t = T()
    had_footer = _footer_reserved
    if had_footer:
        release_footer_for_output()
    print(f"\n{t['warn']}+ QUESTION FROM AI:{RST}")
    box("AI NEEDS INPUT", question, "warn")
    try:
        answer = input(rl_prompt(f" {t['bright']}answer{RST} {t['primary']}>{RST} ")).strip()
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if had_footer:
        set_scroll_region()
    return answer

_LAST_ASK_ALL_EMPTY = False  # set by handle_ask_blocks: every answer empty (stdin EOF?)

def handle_ask_blocks(resp, history, goal_mode=False, allow_input=True, return_asked=False):
    global _LAST_ASK_ALL_EMPTY
    t = T()
    questions = extract_blocks(resp, 'ask')
    if not questions:
        return (resp, False) if return_asked else resp

    if goal_mode or not allow_input:
        # In missions, don't ask questions - strip them and continue
        cleaned = clean_ask_blocks(resp)
        if not cleaned:
            if allow_input:
                # Force the model to execute commands instead of asking
                cleaned = "Run commands. Do not ask questions."
            else:
                joined = " | ".join(q.strip() for q in questions if q.strip())
                cleaned = f"[SUBAGENT NEEDS INPUT] {joined}" if joined else "[SUBAGENT NEEDS INPUT]"
        if goal_mode:
            viz.status("Stripped question blocks in mission mode", "warning")
        return (cleaned, True) if return_asked else cleaned

    # Interactive: the asks-cap must count only UNANSWERED rounds (timers
    # audit 2026-11) — a human answering 5+ legit questions in one turn
    # used to hit the "AI KEEPS ASKING" break mid-intake.
    _answers = []
    for q in questions:
        answer = ask_user(q.strip())
        _answers.append((answer or "").strip())
        history.append({"role": "assistant", "content": f"[User was asked]: {q.strip()}"})
        history.append({"role": "user", "content": f"[User answered]: {answer}"})
    _LAST_ASK_ALL_EMPTY = all(not a for a in _answers)
    cleaned = clean_ask_blocks(resp)
    return (cleaned, True) if return_asked else cleaned

# ── Goal Mode ────────────────────────────────────────────────

# ═══ Mission system — ported from Tesseract (blueprint-2026-09-05.json,
# prompt.txt, tesseract.py Captain/TodoTree/QuantumContext) ═══
#
# Architecture: /mission decomposes the goal into a todo TREE (planner
# prompt), dispatches every ready todo (parent chain done) as a parallel
# subagent shard, injects mission-scoped shared context (completed steps,
# team notes) into each shard, and completes STRUCTURALLY when all leaves
# are done — no magic completion phrase. The REPL stays live: take
# returns instantly, shards run in threads, reports advance the tree.

_MISSION_LOCK = threading.Lock()
_ACTIVE_MISSION = None

class MissionTodo:
    __slots__ = ("id", "label", "state", "parent", "children", "result", "attempts",
                 "shard", "uncertain")
    def __init__(self, tid, label, parent=None):
        self.id = tid
        self.label = label
        self.state = "pending"     # pending | running | done | failed | uncertain
        self.parent = parent
        self.children = []
        self.result = ""
        self.attempts = 0
        self.shard = None          # live SubAgent reference
        self.uncertain = False     # killed mid-run (timeout/Escape/crash) — inspect before requeue

# ── Mission workspace: shared, mission-scoped, self-expiring files ──
# Every mission gets exactly two temporary files under
# ~/.prism32/missions/<id>/:
#   board.md — shared info board: any agent (shard, subagent, operator)
#              appends findings with /board <text>; every shard's context
#              includes the latest board tail so discoveries propagate.
#   goals.md — mission context: the goal plus the live step tree state,
#              rewritten as steps advance.
# Both expire (directory deleted) the moment the mission completes — they
# are scratch space, not durable state. Orphaned dirs from crashed runs
# are wiped on startup (missions do not survive process death).
#
# Mission PERSISTENCE (crash/restart recovery) is separate and durable:
# every mutation of an active mission also writes the full mission tree
# (steps, states, results, pending approvals) to
# ~/.prism32/missions/<session-stem>.json (atomic tmp+rename), so
# `/mission resume` / `--resume-mission` can restore an interrupted
# mission after a crash. The file is removed when the mission completes.
MISSIONS_DIR = os.path.join(_PRISM32_HOME, "missions")
_MISSION_WS_LOCK = threading.Lock()

def _mission_state_stem(mission=None):
    """File stem for the mission state json: the current session id
    (so resume restores into the same session), else the mission id."""
    stem = _CURRENT_SESSION_ID
    if not stem and mission is not None:
        stem = getattr(mission, "_state_stem", None) or mission.id
    if not stem and mission is not None:
        stem = mission.id
    if not stem:
        stem = "default"
    return re.sub(r'[^A-Za-z0-9_.-]', '_', str(stem))

def _mission_state_path(stem=None, mission=None):
    stem = stem or _mission_state_stem(mission)
    return os.path.join(MISSIONS_DIR, "%s.json" % stem)

def mission_to_dict(m):
    """Full mission tree → JSON-safe dict (steps, statuses, results,
    assigned shard ids, pending approvals)."""
    todos = {}
    for tid, t in m.todos.items():
        todos[tid] = {
            "id": t.id, "label": t.label, "state": t.state, "parent": t.parent,
            "children": list(t.children), "result": t.result,
            "attempts": t.attempts, "uncertain": bool(t.uncertain),
            "shard_id": (getattr(t.shard, "id", None) if t.shard is not None else None),
        }
    return {
        "id": m.id, "goal": m.goal, "root_id": m.root_id, "state": m.state,
        "paused": bool(m.paused), "created": m.created,
        "notes": list(m.notes),
        "reports": [[label, output] for label, output in m.reports],
        "todos": todos,
        "pending_approvals": [dict(p) for p in getattr(m, "pending_approvals", [])],
        "session_stem": _mission_state_stem(m),
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }

def mission_from_dict(data):
    """Rebuild a Mission from mission_to_dict output (resume path).
    Live SubAgent handles cannot persist — shard links are dropped;
    steps that were running at save time are marked `uncertain`
    (their commands died mid-run with the process)."""
    m = Mission(data.get("goal", ""))
    # Mission(goal) made a workspace under a fresh random id — adopt
    # the persisted id and drop the stray dir from construction.
    stray = os.path.join(MISSIONS_DIR, m.id)
    m.id = data.get("id") or m.id
    m.state = data.get("state", "active")
    m.paused = bool(data.get("paused", False))
    m.created = data.get("created", m.created)
    m.notes = list(data.get("notes", []))
    m.reports = [(str(label), str(output)) for label, output in data.get("reports", [])]
    m.pending_approvals = list(data.get("pending_approvals", []))
    todos = {}
    for tid, td in (data.get("todos") or {}).items():
        t = MissionTodo(tid, td.get("label", tid), td.get("parent"))
        t.state = td.get("state", "pending")
        t.children = list(td.get("children", []))
        t.result = td.get("result", "") or ""
        t.attempts = int(td.get("attempts", 0) or 0)
        t.uncertain = bool(td.get("uncertain", False))
        t.shard = None
        todos[tid] = t
    if not todos:
        return None
    m.todos = todos
    m.root_id = data.get("root_id") or "root"
    if m.root_id not in m.todos:
        m.todos[m.root_id] = MissionTodo(m.root_id, m.goal, None)
        m.todos[m.root_id].state = "done"
    # Steps that were RUNNING when the process died: their shard
    # commands died mid-run → mark uncertain (inspection before requeue).
    resumed_uncertain = []
    for t in m.todos.values():
        if t.state == "running":
            t.state = "uncertain"
            t.uncertain = True
            resumed_uncertain.append(t.id)
    m._resumed_uncertain = resumed_uncertain
    if not os.path.isdir(os.path.join(MISSIONS_DIR, m.id)):
        _mission_ws_init(m)
    else:
        try:
            shutil.rmtree(stray, ignore_errors=True)
        except Exception:
            pass
    return m

def _mission_autosave(mission=None):
    """Persist the active mission tree to ~/.prism32/missions/<stem>.json
    (atomic tmp+rename). Called on every mission mutation + /mission save."""
    m = mission or _ACTIVE_MISSION
    if m is None or m.state != "active":
        return False
    try:
        os.makedirs(MISSIONS_DIR, exist_ok=True)
        path = _mission_state_path(mission=m)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(mission_to_dict(m), f, indent=2)
        os.replace(tmp, path)
        m._state_file = path
        # Track EVERY path this mission ever saved under (the session
        # stem can change across a resume — all of them must be removed
        # at completion so a finished mission cannot be resurrected).
        files = getattr(m, "_state_files", None)
        if files is None:
            files = set()
            m._state_files = files
        files.add(path)
        return True
    except OSError:
        return False

def _mission_state_remove(mission):
    """Delete the mission's state file(s) — mission completed or
    deliberately discarded; nothing left to resume."""
    paths = set(getattr(mission, "_state_files", None) or set())
    for attr in ("_state_file", "_resumed_from"):
        p = getattr(mission, attr, None)
        if p:
            paths.add(p)
    paths.add(_mission_state_path(mission=mission))
    for p in paths:
        try:
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass

def _mission_state_candidates():
    """Resume candidate files, best first: the current session's file,
    then the most recently modified mission state json (a restarted
    process gets a NEW session id — the crashed mission is found by
    timestamp, not session match)."""
    cands = []
    cur = _mission_state_path()
    if os.path.isfile(cur):
        cands.append(cur)
    try:
        entries = []
        for name in os.listdir(MISSIONS_DIR):
            if name.endswith(".json"):
                p = os.path.join(MISSIONS_DIR, name)
                if p not in cands:
                    entries.append((os.path.getmtime(p), p))
        entries.sort(reverse=True)
        cands.extend(p for _, p in entries)
    except OSError:
        pass
    return cands

def _mission_load_latest():
    for path in _mission_state_candidates():
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            m = mission_from_dict(data)
            if m is not None:
                return m, path
        except (OSError, ValueError):
            continue
    return None, None

def mission_resume(stem=None, start_monitor=True):
    """Restore an interrupted mission after crash/restart: reload the
    state file, reattach to the current session, mark mid-run-death
    steps uncertain, restart the monitor. Returns a status string."""
    global _ACTIVE_MISSION
    with _MISSION_LOCK:
        if _ACTIVE_MISSION and _ACTIVE_MISSION.state == "active":
            return ("A mission is already active — /mission status first. "
                    "(Resume replaces nothing; finish or inspect the active one.)")
    if stem:
        path = _mission_state_path(stem)
        if not os.path.isfile(path):
            return f"No saved mission state at {path}."
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            m = mission_from_dict(data)
        except (OSError, ValueError) as e:
            return f"Resume failed: cannot load {path} ({e})."
        if m is None:
            return f"Resume failed: {path} has no steps."
    else:
        m, path = _mission_load_latest()
        if m is None:
            return ("No saved mission state found in ~/.prism32/missions/ "
                    "— nothing to resume.")
    # Reattach: future autosaves go to the CURRENT session stem.
    m._resumed_from = path
    uncertain_ids = list(getattr(m, "_resumed_uncertain", []))
    with _MISSION_LOCK:
        _ACTIVE_MISSION = m
    set_active_goal(m.goal)
    _mission_autosave(m)
    _mission_ws_sync(m)
    lines = [f"MISSION RESUMED [{m.id}]: {m.goal[:100]}",
             f"Restored from {path}",
             f"Steps: {len(m.todos) - 1} (paused={m.paused})"]
    if uncertain_ids:
        lines.append("Mid-run-death steps marked UNCERTAIN (inspect before requeue):")
        for tid in uncertain_ids:
            t = m.todos.get(tid)
            if t is not None:
                lines.append(f"  ? {tid}  {t.label[:70]}")
        lines.append("Requeue after inspection: /mission requeue <step-id> confirm")
    pending = getattr(m, "pending_approvals", [])
    if pending:
        lines.append("PENDING APPROVALS (the operator never answered — please decide):")
        for p in pending:
            lines.append(f"  [{p.get('todo')}] {p.get('question', '')[:150]}")
        lines.append("Answer with: /mission answer <todo-id> <yes/no + note>")
    box("MISSION RESUMED", "\n".join(lines), "accent")
    if not m.paused and start_monitor:
        m._monitor = threading.Thread(target=_mission_monitor, args=(m,), daemon=True)
        m._monitor.start()
    return "\n".join(lines)

def mission_requeue(m, tid, confirm=False):
    """Requeue a step. UNCERTAIN steps refuse blind requeue: the first
    call prints the step's last output (the inspection), and only
    `confirm` requeues it."""
    todo = m.todos.get(tid)
    if todo is None:
        return f"No step with id '{tid}'. Steps: {', '.join(sorted(m.todos))}"
    if todo.state == "uncertain" or todo.uncertain:
        if not confirm:
            last = (todo.result or "(no output captured)")
            return (f"Step {tid} is marked UNCERTAIN — its command was killed mid-run "
                    f"(timeout/escape/crash). INSPECT before requeueing:\n"
                    f"--- last output of '{todo.label[:70]}' ---\n{last[:1200]}\n"
                    f"--- end of last output ---\n"
                    f"Check whether the step's change actually applied, then requeue "
                    f"with: /mission requeue {tid} confirm")
        todo.uncertain = False
        todo.state = "pending"
        todo.attempts = 0
        _mission_autosave(m)
        _mission_ws_sync(m)
        return f"Step {tid} requeued (uncertain flag cleared) — it dispatches when ready."
    todo.state = "pending"
    _mission_autosave(m)
    _mission_ws_sync(m)
    return f"Step {tid} requeued."

def mission_answer(m, tid, answer_text):
    """Operator answers a pending approval: recorded into mission notes
    (next shards see it) and removed from the pending list."""
    pending = getattr(m, "pending_approvals", [])
    match = None
    for p in pending:
        if p.get("todo") == tid:
            match = p
            break
    if match is None:
        if not pending:
            return "No pending approvals on this mission."
        return (f"No pending approval for step '{tid}'. Pending: " +
                ", ".join(str(p.get("todo")) for p in pending))
    pending.remove(match)
    note = (f"operator answered step {tid} ({match.get('todo_label', '')[:60]}): "
            f"{answer_text[:300]}")
    m.notes.append(note)
    try:
        with _MISSION_WS_LOCK:
            with open(mission_board_path(m.id), "a", encoding="utf-8") as f:
                f.write(f"\n[{time.strftime('%H:%M:%S')} operator] approval for {tid}: "
                        f"{answer_text[:300]}\n")
    except OSError:
        pass
    _mission_autosave(m)
    return f"Approval answered — noted for the next dispatched shards: {answer_text[:200]}"

def mission_board_path(mission_id):
    return os.path.join(MISSIONS_DIR, mission_id, "board.md")

def mission_goals_path(mission_id):
    return os.path.join(MISSIONS_DIR, mission_id, "goals.md")

def _mission_ws_init(mission):
    """Create the mission's board + goals files."""
    try:
        os.makedirs(os.path.dirname(mission_board_path(mission.id)), exist_ok=True)
        with open(mission_goals_path(mission.id), "w", encoding="utf-8") as f:
            f.write(f"# Mission {mission.id}\n\nGoal: {mission.goal}\n\n"
                    f"Started: {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        with open(mission_board_path(mission.id), "w", encoding="utf-8") as f:
            f.write(f"# Shared info board — mission {mission.id}\n"
                    f"# Append findings: /board <text>   Read: /board\n"
                    f"# This board expires when the mission completes.\n")
    except OSError:
        pass

def _mission_ws_sync(mission):
    """Rewrite goals.md with the current step tree (called on state changes)."""
    try:
        lines = [f"# Mission {mission.id}", "", f"Goal: {mission.goal}", ""]
        def _walk(tid, depth):
            todo = mission.todos[tid]
            marks = {"pending": "[ ]", "running": "[~]", "done": "[x]", "failed": "[!]",
                     "uncertain": "[?]"}
            lines.append(f"{'  ' * depth}{marks.get(todo.state, '[?]')} {todo.label}")
            for child in todo.children:
                _walk(child, depth + 1)
        for child in mission.todos[mission.root_id].children:
            _walk(child, 0)
        tmp = mission_goals_path(mission.id) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, mission_goals_path(mission.id))
    except OSError:
        pass

def mission_board_append(text, who="agent"):
    """Append one finding to the ACTIVE mission's board. Returns a status
    string suitable for execute-block output."""
    m = _ACTIVE_MISSION
    if not m or m.state != "active":
        return "Board: no active mission. Boards exist only during missions (/mission <goal>)."
    try:
        with _MISSION_WS_LOCK:
            with open(mission_board_path(m.id), "a", encoding="utf-8") as f:
                f.write(f"\n[{time.strftime('%H:%M:%S')} {who}] {text}\n")
        return f"Board: noted ({len(text)} chars)."
    except OSError as e:
        return f"Board: append failed ({e})."

def mission_board_read(mission=None, tail=40):
    """Return the ACTIVE mission's board tail (or a not-active message).
    `mission` override lets a completing mission read its own board after
    state left 'active' (bugsweep F8: the completion summary's final board
    snapshot used to silently read nothing)."""
    m = mission or _ACTIVE_MISSION
    if not m:
        return "Board: no active mission. Boards exist only during missions (/mission <goal>)."
    try:
        with open(mission_board_path(m.id), "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
        if not lines:
            return "Board: (empty)"
        return "\n".join(lines[-tail:])
    except OSError:
        return "Board: (no board file yet)"

def _mission_ws_expire(mission):
    """Delete the mission's workspace — findings expire at completion."""
    try:
        import shutil
        shutil.rmtree(os.path.join(MISSIONS_DIR, mission.id), ignore_errors=True)
    except Exception:
        pass

def _mission_ws_cleanup_orphans():
    """Remove leftover mission dirs (e.g. from crashed runs). Called at
    startup — no mission can be running yet at that point.

    Mission PERSISTENCE exception: a dir whose mission has a saved
    state json (resumable) is KEPT — its board/goals survive so
    /mission resume restores the full context. Only truly orphaned
    dirs (no state file references them) are wiped."""
    try:
        if not os.path.isdir(MISSIONS_DIR):
            return
        import shutil
        saved_ids = set()
        for name in os.listdir(MISSIONS_DIR):
            if name.endswith(".json"):
                try:
                    with open(os.path.join(MISSIONS_DIR, name), "r", encoding="utf-8") as f:
                        data = json.load(f)
                    mid = (data or {}).get("id")
                    if mid:
                        saved_ids.add(str(mid))
                except (OSError, ValueError):
                    continue
        for name in os.listdir(MISSIONS_DIR):
            full = os.path.join(MISSIONS_DIR, name)
            if os.path.isdir(full) and name not in saved_ids:
                shutil.rmtree(full, ignore_errors=True)
    except Exception:
        pass



class Mission:
    """A decomposed goal running as a tree of subagent shards."""
    MAX_TODO_STEPS = 25           # per-todo subagent step budget
    MAX_RETRY = 2                 # failed-todo re-dispatch attempts

    def __init__(self, goal):
        import uuid
        self.id = uuid.uuid4().hex[:12]
        self.goal = goal
        self.todos = {}
        self.root_id = "root"
        self.todos[self.root_id] = MissionTodo(self.root_id, goal, None)
        self.todos[self.root_id].state = "done"   # root done ⇒ branches eligible
        self.state = "active"      # active | complete
        self.paused = False
        self.notes = []            # team/user notes, injected into next shards
        self.reports = []          # [(label, output)] completed-step log
        # Pending operator approvals/feedback requests (mission steps
        # waiting for a yes/no). Persisted in the mission state file so
        # a paused mission survives restart; re-presented on resume.
        self.pending_approvals = []
        self.created = time.time()
        self._monitor = None
        _mission_ws_init(self)     # shared board.md + goals.md (expire on completion)

    # ── tree ops (tesseract.py:1562-1578 next_ready semantics) ──
    def add_todo(self, label, parent_id=None):
        tid = f"t{len(self.todos)}_{int(time.time() * 1000) % 100000}"
        todo = MissionTodo(tid, label, parent_id or self.root_id)
        self.todos[todo.parent].children.append(tid)
        self.todos[tid] = todo
        return tid

    def _parent_chain_done(self, todo):
        cur = todo.parent
        while cur:
            if self.todos[cur].state != "done":
                return False
            cur = self.todos[cur].parent
        return True

    def next_ready(self):
        """All pending todos whose parent chain is fully done — siblings
        dispatch in parallel; children wait for their parents."""
        return [t for t in self.todos.values()
                if t.state == "pending" and self._parent_chain_done(t)]

    def leaves(self):
        return [t for t in self.todos.values() if not t.children]

    def leaves_terminal(self):
        return all(t.state in ("done", "failed") for t in self.leaves())

    def any_running(self):
        return any(t.state == "running" for t in self.todos.values())

    # ── mission-scoped shared context (tesseract.py:2208-2223 verbatim shape) ──
    def render_context(self, for_todo):
        lines = ["MISSION CONTEXT:", f"Goal: {self.goal}"]
        if self.reports:
            lines.append("Completed steps so far:")
            for label, output in self.reports[-10:]:
                lines.append(f"- {label} => {output[:600]}")
        else:
            lines.append("No steps completed yet - you may be the first.")
        if self.notes:
            lines.append("Team notes:")
            for note in self.notes[-10:]:
                lines.append(f"- {note}")
        # Shared info board: mission-scoped findings every shard can read
        # and append. Included here so discoveries propagate without polling.
        try:
            with open(mission_board_path(self.id), "r", encoding="utf-8") as f:
                board_lines = [ln for ln in f.read().splitlines() if ln.strip()]
            if len(board_lines) > 3:   # beyond the file's own header
                lines.append("SHARED INFO BOARD (append with: /board <finding>):")
                lines.extend(board_lines[-15:])
        except OSError:
            pass
        lines.append(f"Focus ONLY on your assigned step: {for_todo.label}")
        lines.append("Use prior results, do not redo them. Post useful discoveries to the board (/board <text>) so other steps benefit.")
        lines.append("Complete THIS step, then give your final answer as plain text.")
        return "\n".join(lines)

    def step_prompt(self, todo):
        return (f"{self.render_context(todo)}\n\n"
                f"YOUR ASSIGNED STEP: {todo.label}\n\n"
                f"Use ```execute blocks for each command you need. When your step is done, "
                f"reply with ONLY the final answer as plain text (no commands).")

    # ── status rendering ──
    def render(self):
        t = T()
        lines = [f"MISSION {self.id} [{self.state}{' paused' if self.paused else ''}]: {self.goal}"]
        def _walk(tid, depth):
            todo = self.todos[tid]
            marks = {"pending": "·", "running": "▶", "done": "✓", "failed": "✗",
                     "uncertain": "?"}
            lines.append(f"  {'  ' * depth}{marks.get(todo.state, '?')} {todo.label[:70]}"
                         f"{t['dim']} [{todo.state}{'?' if todo.uncertain else ''}]{RST}")
            for child in todo.children:
                _walk(child, depth + 1)
        for child in self.todos[self.root_id].children:
            _walk(child, 0)
        if self.pending_approvals:
            lines.append(f"  {t['warn']}pending approvals:{RST}")
            for p in self.pending_approvals:
                lines.append(f"    [{p.get('todo')}] {p.get('question', '')[:110]}")
            lines.append(f"  {t['dim']}answer with: /mission answer <todo-id> <text>{RST}")
        if any(t2.state == "uncertain" or t2.uncertain for t2 in self.todos.values()):
            lines.append(f"  {t['warn']}? = uncertain (killed mid-run) — inspect, then "
                         f"/mission requeue <step-id> confirm; blind requeue refused.{RST}")
        if self.notes:
            lines.append(f"  {t['dim']}notes: {'; '.join(self.notes[-3:])}{RST}")
        return "\n".join(lines)


def _mission_clarify(goal):
    """One round of clarifying questions from the planner to the operator.

    Runs only when stdin is interactive (a REPL session; headless --goal,
    scripted pipes and subagent-driven missions skip it). If the model has
    questions, the operator's answers are folded back into the goal before
    decomposition — misunderstand mission objectives get fixed here, where
    it is cheap, instead of three shards deep.
    """
    if not (hasattr(sys.stdin, "isatty") and sys.stdin.isatty()):
        return goal
    prompt = ("You are the mission planner. Decide whether the goal below is clear "
              "enough to decompose and execute autonomously.\n"
              "If it is already clear and actionable, reply with exactly: CLEAR\n"
              "If you genuinely need more information, reply with 1-3 short questions, "
              "one per line, no numbering, nothing else. Ask only what changes what "
              "you would DO — never ask for permission to proceed.\n\nGoal: " + goal)
    try:
        resp = ask_ai([{"role": "user", "content": prompt}], stream=False)
    except Exception:
        return goal
    if (not resp or resp.startswith(("[ERROR", "[HTTP ERROR", "[NETWORK ERROR", "[CANCELLED"))
            or "CLEAR" in resp.upper()[:40]):
        return goal
    questions = []
    for ln in resp.splitlines():
        ln = ln.strip().lstrip("-*0123456789. ").strip()
        if ln and 5 < len(ln) < 200 and ln.upper() != "CLEAR":
            questions.append(ln)
    if not questions:
        return goal
    questions = questions[:3]
    t = T()
    print()
    box("MISSION PLANNER QUESTIONS",
        "The planner wants clarification before decomposing:\n\n" +
        "\n".join(f"  {i + 1}. {q}" for i, q in enumerate(questions)) +
        "\n\nAnswer what you can, blank line to skip a question, or just press "
        "Enter to accept the goal as-is.", "accent")
    answers = []
    try:
        for i, q in enumerate(questions, 1):
            ans = input(rl_prompt(f"  {t['bright']}{i}.{RST} {q}\n  {t['primary']}answer>{RST} ")).strip()
            if ans:
                answers.append(f"Q: {q}\nA: {ans}")
    except (EOFError, KeyboardInterrupt):
        print()
        print(f"  {t['dim']}Clarification skipped — planning with the original goal.{RST}")
    if not answers:
        return goal
    return goal + "\n\nOperator clarifications:\n" + "\n".join(answers)


def _mission_plan(goal):
    """Decompose a goal into 3-6 steps via the main model (tesseract.py:2128
    LLMPlanner) with a heuristic fallback split."""
    prompt = ("Decompose this goal into 3 to 6 short imperative steps. "
              "One per line, no numbering, no extra text:\n" + goal)
    labels = []
    try:
        resp = ask_ai([{"role": "user", "content": prompt}], stream=False)
        if resp and not resp.startswith(("[ERROR", "[HTTP ERROR", "[NETWORK ERROR", "[CANCELLED")):
            for ln in resp.splitlines():
                ln = ln.strip().lstrip("-*.").strip()
                if ln and len(ln) > 3 and len(ln) < 200:
                    labels.append(ln)
    except Exception:
        pass
    labels = labels[:6]
    if len(labels) < 2:
        parts = [p.strip() for p in re.split(r"(?:,| and then | then |;| and )", goal) if p.strip()]
        labels = parts[:6] if len(parts) >= 2 else [goal]
    return labels


def _mission_report(mission, todo, ok, output):
    """Completion callback — mirrors Captain.report: advance the tree."""
    todo.shard = None
    # Cross-reference the uncertain cmd_log marking (#5): a shard whose
    # commands were killed mid-run (TIMEOUT/Escape) carries the marker
    # in its result — the step's effect is unknown and must be INSPECTED
    # before any requeue.
    if _result_is_uncertain(output):
        todo.uncertain = True
    if ok:
        todo.state = "done"
        todo.result = output
        mission.reports.append((todo.label, output))
        with stdout_lock:
            t = T()
            print(f"  {t['bright']}✓ mission step done:{RST} {todo.label[:70]}")
    else:
        todo.attempts += 1
        if todo.uncertain:
            # UNCERTAIN steps refuse BLIND requeue: park them with the
            # `?` state; the operator inspects the last output and
            # requeues explicitly (/mission requeue <id> confirm).
            todo.state = "uncertain"
            todo.result = output
            with stdout_lock:
                viz.status(f"mission step UNCERTAIN (killed mid-run) — inspection "
                           f"required before requeue: {todo.label[:60]}", "warning")
        elif todo.attempts < Mission.MAX_RETRY:
            todo.state = "pending"   # requeue once
            with stdout_lock:
                viz.status(f"mission step failed, requeueing ({todo.attempts}/{Mission.MAX_RETRY}): {todo.label[:60]}", "warning")
        else:
            todo.state = "failed"
            todo.result = output
            with stdout_lock:
                print(f"  {T()['warn']}✗ mission step FAILED:{RST} {todo.label[:70]}")
    _mission_ws_sync(mission)   # goals.md mirrors the live tree state
    _mission_autosave(mission)  # ... and the durable state file too


def _mission_monitor(mission):
    """Background dispatch loop (tesseractd.py:1678 async take semantics):
    dispatch ready todos, harvest finished shards, complete structurally."""
    try:
        while mission.state == "active":
            with _MISSION_LOCK:
                # HARVEST ALWAYS RUNS — 'running shards finish' is the pause
                # contract; suspending harvest too wedged /mission wait
                # forever on a paused mission with finished-but-unreported
                # todos (bugtest finding 3a).
                for todo in list(mission.todos.values()):
                    if todo.state == "running" and todo.shard is not None and todo.shard.done:
                        # Bugsweep F5: three failure paths (max-steps, loop
                        # guard, needs-input) set `result` but NOT `error`,
                        # so unfinished shards were harvested as SUCCESS and
                        # the mission completed ✓ over dead steps. Classify
                        # by the result prefix — it is the harness's own
                        # failure vocabulary.
                        _sr = str(todo.shard.result or "")
                        _soft_fail = _sr.startswith(("[SUBAGENT] Max steps",
                                                     "[SUBAGENT LOOP GUARD]",
                                                     "[SUBAGENT NEEDS INPUT]"))
                        ok = bool(todo.shard.result) and not todo.shard.error and not _soft_fail
                        _mission_report(mission, todo, ok, todo.shard.result or todo.shard.error or "")
                # Dispatch is what pause freezes — new shards wait.
                # Bugsweep F7: the swarm-wide /pause (Ctrl+P) flag must also
                # freeze dispatch — the mission monitor used to keep spawning
                # shards while the operator believed nothing new was starting,
                # and each parked shard hoarded a concurrency slot.
                if not mission.paused and not agent_pause_requested():
                    for todo in mission.next_ready():
                        # next_ready() only yields `pending` steps —
                        # `uncertain` steps never auto-dispatch (they
                        # wait for /mission requeue <id> confirm).
                        todo.state = "running"
                        # Per-todo shard budget (default 25) — the old
                        # min(GOAL_MAX_STEPS, 25) made 25 an unraisable
                        # ceiling: device-automation shards needing 40 steps
                        # died and were marked failed (timers audit 2026-11).
                        # Operator knob: /maxsteps mission <n>.
                        sa = SubAgent(mission.step_prompt(todo),
                                      max_steps=Config.MISSION_MAX_STEPS)
                        todo.shard = sa
                        sa.run_async(quiet=True)
                        with stdout_lock:
                            t = T()
                            print(f"  {t['accent']}▶ mission step dispatched [{sa.id}]:{RST} {todo.label[:64]}")
                    _mission_autosave(mission)   # dispatch changed the tree
                if mission.leaves_terminal() and not mission.any_running() and not mission.next_ready():
                    mission.state = "complete"
                    break
            time.sleep(0.5)
        # completion summary (tesseract.py:1618 structural completion)
        # Bugsweep F8: read the board BEFORE state flips to 'complete' —
        # mission_board_read rejects non-active missions, so the old order
        # returned 'no active mission' and the startswith('Board:') guard
        # silently ate it; every board finding was destroyed with the
        # workspace despite the comment promising preservation.
        board_tail = mission_board_read(mission=mission, tail=10)
        failed = [t for t in mission.leaves() if t.state == "failed"]
        summary_lines = [f"Goal: {mission.goal}"]
        for label, output in mission.reports:
            summary_lines.append(f"✓ {label} => {output[:300]}")
        for todo in failed:
            summary_lines.append(f"✗ {todo.label} => {todo.result[:300]}")
        # Final board snapshot before the workspace expires: the board's
        # last findings are folded into the summary so nothing is lost the
        # instant the files are deleted.
        if not board_tail.startswith("Board:"):
            summary_lines.append("Board highlights:\n" + board_tail)
        summary = "\n".join(summary_lines)
        box("MISSION COMPLETE" if not failed else "MISSION COMPLETE (with failures)", summary, "bright")
        _quantum.put(f"mission_{mission.id}_result", summary)
        _quantum.put("mission_result", f"[Mission {mission.id}] {mission.goal[:80]}: complete"
                     + (f" ({len(failed)} failed steps)" if failed else ""))
        clear_active_goal()
        # Workspace expiry: the shared board + goals files existed only for
        # this mission. Final content is preserved in the summary above.
        _mission_ws_expire(mission)
        # The mission is complete — its saved state file has nothing left
        # to resume; remove it so /mission resume cannot resurrect a
        # finished mission.
        _mission_state_remove(mission)
        global _ACTIVE_MISSION
        with _MISSION_LOCK:
            if _ACTIVE_MISSION is mission:
                _ACTIVE_MISSION = None
    except Exception as e:
        viz.status(f"mission monitor failed: {e}", "error")


def mission_take(goal, wait=False):
    """Captain.take: create the mission, plan, dispatch, return instantly."""
    global _ACTIVE_MISSION
    t = T()
    with _MISSION_LOCK:
        if _ACTIVE_MISSION and _ACTIVE_MISSION.state == "active":
            print(f"  {t['warn']}A mission is already active. /mission status | pause | interject | wait.{RST}")
            return None
        mission = Mission(goal)
        _ACTIVE_MISSION = mission
    goal = _mission_clarify(goal)   # planner may ask the operator questions
    mission.goal = goal
    labels = _mission_plan(goal)
    for label in labels:
        mission.add_todo(label)
    _mission_ws_sync(mission)      # goals.md now lists every planned step
    _mission_autosave(mission)      # durable state file: resumable from here on
    set_active_goal(goal)
    box("MISSION STARTED",
        f"Goal: {goal}\nSteps ({len(labels)}):\n" +
        "\n".join(f"  {i + 1}. {l}" for i, l in enumerate(labels)) +
        f"\n\nShared board: {mission_board_path(mission.id)}\n"
        f"Shards append findings with /board <text>; it is injected into every shard context."
        "\n\nShards dispatch in parallel; completion is structural (all leaves done). "
        "State auto-saves — /mission resume recovers after a crash/restart.",
        "accent")
    mission._monitor = threading.Thread(target=_mission_monitor, args=(mission,), daemon=True)
    mission._monitor.start()
    if wait:
        while mission.state == "active":
            time.sleep(0.5)
    return mission


def get_cmd_help():
    # Theme-aware (bugsweep A9): the hardcoded ANSI leaked raw ESC bytes
    # in piped/non-tty output (logs, tee, screen readers) while every other
    # path went through T().
    _t = T()
    bold = _t['bright']
    reset = RST
    # Plugin Commands: operator discovery for loaded plugin commands.
    # Built-ins (help/quit/goal) are documented above; hidden commands
    # are deliberately excluded.
    plugin_cmds = [cmd for cmd in registry.all()
                   if cmd.name not in ("help", "quit", "goal") and not cmd.hidden]
    plugin_section = ""
    if plugin_cmds:
        plugin_lines = []
        for cmd in sorted(plugin_cmds, key=lambda c: c.name):
            pad = " " * max(1, 20 - len(cmd.name))
            desc = cmd.description or ""
            if len(desc) > 62:
                desc = desc[:59] + "..."
            plugin_lines.append(f"    /{cmd.name}{pad}{desc}")
        plugin_section = ("\n {bold}Plugin Commands{reset}\n"
                           + "\n".join(plugin_lines) + "\n")
    return f"""{bold}== Prism32 by MegaDyne Systems (MDS) =={reset}
 All commands require the / prefix.

  {bold}AI Interaction{reset}
    <anything>           Talk to AI - it runs commands automatically
    /mission <goal>      Orchestrated missions: plan decomposes the goal into steps,
                         shards run as parallel subagents, completes structurally
    /mission save        Save the active mission's state explicitly (also auto-saves)
    /mission resume      Restore the interrupted mission after crash/restart
                         (mid-run-death steps are marked uncertain — inspect first)
    /mission requeue <id> [confirm]
                         Requeue a step; uncertain steps require confirm after inspection
    /mission answer <id> <text>
                         Answer a pending mission-step approval
    /extend <goal>       AI-generate/load a temporary plugin
    /extend permanent <g> AI-generate/load persistent plugin

  {bold}Configuration{reset}
    /shell persistent [on|off]
                         One long-lived shell for execute blocks: cd, exports, env
                         vars and background daemons persist across blocks
                         (status shows shell pid, cwd, env count)
    /setup               One-command first-run: provider → key → model → live
    /swarm               One-command swarm: scan local+LAN + configured
                        providers → pick main → rest = subagent pool
    /swarm status        Show the swarm lineup (main, workers, failover)
    /swarm main <name>   Make <name> the main agent (old main joins pool)
    /version            Version, Python, platform, and runtime dir
    /agentname <name>    Set the name shown before assistant responses
    /model [search]      Browse & assign models (main/subagent slots, pricing)
    /provider           Provider manager: pick by number → switch/edit/test
                        ([l]an scan finds remote llama.cpp/vLLM boxes; also:
                        add | api | key | key <name> add <fallback-key> |
                        use <name> | test | rm | list | autoscan)
    /provider autoscan  Scan local subnet for OpenAI-compatible servers
                        (llama.cpp/ollama/vLLM/...) and add one (or: /lan scan)
    /set api_base <url>  Set a custom API base URL (preserved when switching providers)
    /set api_base reset  Revert API base to the current provider's default
    /set subagent_model <m>  Use a cheaper/faster model for subagents (clear = main)
    /set max_context_tokens <n>  Cap context budget (auto = model window)
    /set context_compress_keep <n>  Recent turns kept verbatim before compressing
   /stream [on|off]     Toggle streaming AI responses
   /temperature <0-2>   Set AI temperature (default 0.7)
   /thinking <off|l|m|h> Set reasoning effort (off/low/medium/high)
   /timeout <sec>       Set command execution timeout
   /aitimeout <sec>     Set AI request wait timeout (flex models need more)
   /autosave <sec>      Set auto-save interval (>=10s)
   /maxhistory <n>      Set max conversation history length
   /maxtokens <n>       Override max context tokens (>=10000)
   /memctx <chars>      Cap injected memory context (0=disable)
   /maxsteps <n>        Set goal-mode step budget (default 1000)
   /maxsteps mission <n> Set per-shard mission budget (default 25)
   /maxsteps sub <n>    Set max steps for /spawn & /delegate subagents
   /subagent-model [m]  Show/set default subagent model (/sam <m>)
   /wait [id] [--timeout s] Block until subagents/bg jobs finish
    /bg <cmd>            Run a long command in the background (result pushed when done)
    /ops [list]          Async operation records: list | status <id> | output <id>
                         (partial while running) | cancel <id> (SIGTERM→SIGKILL by pid)
    /interject <id> <msg> Steer a running subagent mid-task (no restart)
    /interject <msg>     Steer the session currently viewed with Left/Right
    /pause | /unpause    Freeze/resume the swarm (Ctrl+P during AI activity)
    /compact             Manually compact the session context now
    /rootpass <pw>       Set root password (auto-fed to agent su/sudo)
    /verify-ssl [on|off] Toggle HTTPS certificate verification
     /prompt_caching [on|off] Toggle provider prompt caching (Anthropic/OpenAI/DeepSeek)
     /json <file>          Read/pretty-print JSON files (smart summary for large)
                           Use: /json file.json --key data.users --compact

  {bold}Manual Tools{reset}
    /bash <cmd>          Run shell command
    /cwd [get]           Show the agent working directory
    /cwd set <path>      Move it (validate + chdir + sync persistent shell; restored on resume)
    /file read <path>    Read a file with numbered lines (--limit N --offset N;
                         binary files fall back to hex mode)
    /file write <path>   Write a file (--text "..." inline; execute blocks: heredoc
                         until a lone EOF line). /file exists <p> / /file isdir <p>
    /edit <file> <text>  Append text to file
    /cat <file>          Show file contents
    /ls [path]           List directory
    /find <pattern>      Find files by name pattern
    /grep <pat> <file>   Search in file
    /git                 Git status + diff summary
    /image <path> [txt]  Send image (file or URL) to AI

 {bold}System{reset}
   /sysinfo             System information
   /arch [set <label>]  Show or override architecture detection
   /arch rm <pattern>   Remove a custom arch mapping
   /arch clear          Clear all custom arch mappings
   /procs               Top processes by CPU
   /net                 Network interfaces + routes
   /ports               Open listening ports
   /debug               Toggle debug logging
   /log                 Show debug log
    /memory              Show memory stats and startup memory help
    /memory show         Show editable startup memory Markdown
    /memory edit         Edit startup memory in $EDITOR/notepad

 {bold}Session{reset}
   /save [title]        Save current session
   /load <id>           Load a saved session
   /resume              Interactive session browser
   /sessions            List all sessions
   /session <id>        Show session info
   /delete <id>         Delete a session
   /export [file]       Export session to file
   /history             Show command history
   /clear               Clear conversation history
   /config              Show current config
   /savecfg             Save config to disk
   /loadcfg             Load config from disk
   /cost               Show session token usage and cost
   /usage               Show API usage (OpenRouter)
   /theme               Cycle theme (34 built-in themes)
    /plugins             List loaded plugins
    /soul [show|set|...]  Manage persistent custom rules (soul.md)
    /harness [scan]      Detect external AI agent harness CLIs
     /evolve [on|docs]    Self-repair docs, baseline, tool scan mode
     /extend prompt       Pasteable plugin-generation prompt
    /update [dir]        Git pull + reinstall; applies immediately (hot reload)
   /help                This help
   /quit                Exit

 {bold}Subagents{reset}
    /delegate <task>     Sync subagent (--provider <name> for different provider)
    /spawn <task>        Async subagent (--provider <name> for different provider)
    /harness delegate    Super subagent with absorbed AI harness tools
   /subagents           List running/completed subagents (incl. provider used)
   /collect <id>        Get result from a completed async subagent
   Left/Right arrows    Browse main agent + active subagent sessions while
                        swarms run ([Viewing: sa_N] in the status bar)
   /quantum [k]:[v]     View/write shared session context
                        (latest_turn: always holds the newest turn's output)

 {bold}Memory & Skills{reset}
    /remember <text>     Store in long-term memory
    /recall <query>      Search long-term memory
    /forget <id>         Delete a memory
    /memories            List recent long-term memories
    /skill-create        Guided wizard to create a skill
    /skill-list          List all saved skills
    /skill-load <name>   Load a skill into AI context
    /skill-delete <name> Delete a saved skill

 {bold}Automation{reset}
    /auto <text>         Create automation from natural language
    /auto list           List all automations
    /auto show <id>      Show automation details
    /auto delete <id>    Delete an automation
    /auto pause <id>     Pause an automation
    /auto resume <id>    Resume a paused automation

 {bold}Promptshard{reset}
    /shard [show]        Display current promptshard
    /shard deploy        Spawn subagent from promptshard
    /shard complete      Mark promptshard as done
    /shard reset         Reset to active
    /shard set <k>:<v>   Update a promptshard field
    /shard secrets       Manage secrets vault{plugin_section}    """


 

def cmd_arch(args_str, history, cmd_log):
    """Display or override architecture detection."""
    t = T()
    args = args_str.strip()
    if not args:
        detected = Platform.get_arch()
        raw = platform.machine()
        print(f"  {t['bright']}Detected arch:{RST} {detected}")
        print(f"  {t['dim']}Raw machine:{RST} {raw}")
        if Config.CUSTOM_ARCH_MAP:
            print(f"  {t['dim']}Custom mappings:{RST}")
            for pat, label in Config.CUSTOM_ARCH_MAP.items():
                print(f"    {pat} -> {label}")
        print(f"  {t['dim']}Override:{RST} PRISM32_ARCH env var or /arch set <label>")
        return
    sub = args.split(None, 1)
    if sub[0] == 'set' and len(sub) > 1:
        Config.CUSTOM_ARCH_MAP[platform.machine()] = sub[1]
        Config.save_config()
        print(f"  {t['bright']}+ Custom arch mapping:{RST} {platform.machine()} -> {sub[1]}")
    elif sub[0] == 'rm':
        if len(sub) > 1 and sub[1] in Config.CUSTOM_ARCH_MAP:
            del Config.CUSTOM_ARCH_MAP[sub[1]]
            Config.save_config()
            print(f"  {t['bright']}- Removed mapping for:{RST} {sub[1]}")
        else:
            print(f"  {t['warn']}No mapping found for:{RST} {sub[1] if len(sub) > 1 else '(none)'}")
    elif sub[0] == 'clear':
        Config.CUSTOM_ARCH_MAP.clear()
        Config.save_config()
        print(f"  {t['bright']}* All custom arch mappings cleared{RST}")
    else:
        Config.CUSTOM_ARCH_MAP[platform.machine()] = args
        Config.save_config()
        print(f"  {t['bright']}+ Custom arch label:{RST} {platform.machine()} -> {args}")

def cmd_sysinfo():
    display_system_info()

def cmd_procs():
    if Platform.WINDOWS:
        out = run_cmd("tasklist /v")
    elif Platform.LINUX:
        out = run_cmd("ps aux --sort=-%cpu | head -12")
    elif Platform.MACOS:
        out = run_cmd("ps aux -r | head -12")
    elif Platform.BSD:
        out = run_cmd("ps aux -r | head -12")
    elif Platform.AIX:
        out = run_cmd("ps aux -k pcpu | head -12")
    elif Platform.HPUX:
        out = run_cmd("ps -e -o pcpu,pid,user,args | sort -rn | head -12")
    elif Platform.SOLARIS:
        out = run_cmd("ps -eo pcpu,pid,user,args -o pcpu | sort -rn | head -12")
    elif Platform.IRIX:
        out = run_cmd("ps -eo pcpu,pid,user,args | sort -rn | head -12")
    elif Platform.TRU64:
        out = run_cmd("ps aux | head -12")
    else:
        out = run_cmd("ps aux | head -12")
    box("TOP PROCESSES", out, "primary")
    if Platform.WINDOWS:
        mem = run_cmd('powershell -NoProfile -Command "$os = Get-CimInstance Win32_OperatingSystem; Write-Output (\"Free: \" + [math]::Round($os.FreePhysicalMemory/1024,1) + \" MB / Total: \" + [math]::Round($os.TotalVisibleMemorySize/1024,1) + \" MB\")"')
        if not mem.strip():
            mem = "Use Task Manager or systeminfo for detailed memory usage."
    elif Platform.LINUX:
        mem = run_cmd("free -h")
    elif Platform.MACOS:
        mem = run_cmd("vm_stat | head -10")
    elif Platform.BSD:
        mem = run_cmd("vmstat -s | head -10")
    elif Platform.AIX or Platform.HPUX:
        mem = run_cmd("vmstat -s | head -10")
    elif Platform.SOLARIS:
        mem = run_cmd("vmstat -s | head -10")
    elif Platform.IRIX:
        mem = run_cmd("top -n 1 2>/dev/null | head -5")
    elif Platform.TRU64:
        mem = run_cmd("vmstat -P | head -10")
    else:
        mem = f"RAM: {Platform.get_ram()} MB"
    box("MEMORY", mem, "accent")

def cmd_net():
    if Platform.WINDOWS:
        out = run_cmd("ipconfig /all")
        routes = run_cmd("route print")
    elif Platform.LINUX:
        out = run_cmd("ip -br addr 2>/dev/null")
        if not out.strip():
            out = run_cmd("ifconfig -a 2>/dev/null | head -30")
        routes = run_cmd("ip route 2>/dev/null | head -5")
        if not routes.strip():
            routes = run_cmd("route -n 2>/dev/null | head -5")
    elif Platform.MACOS or Platform.BSD:
        out = run_cmd("ifconfig -a 2>/dev/null | head -30")
        routes = run_cmd("netstat -rn -f inet 2>/dev/null | head -5")
    elif Platform.AIX:
        out = run_cmd("ifconfig -a 2>/dev/null | head -30")
        routes = run_cmd("netstat -rn 2>/dev/null | head -5")
    elif Platform.HPUX:
        out = run_cmd("ifconfig 2>/dev/null | head -30")
        routes = run_cmd("netstat -rn 2>/dev/null | head -5")
    elif Platform.SOLARIS:
        out = run_cmd("ifconfig -a 2>/dev/null | head -30")
        routes = run_cmd("netstat -rn 2>/dev/null | head -5")
    elif Platform.IRIX:
        out = run_cmd("ifconfig -a 2>/dev/null | head -30")
        routes = run_cmd("netstat -rn 2>/dev/null | head -5")
    elif Platform.TRU64:
        out = run_cmd("ifconfig -a 2>/dev/null | head -30")
        routes = run_cmd("netstat -rn 2>/dev/null | head -5")
    else:
        out = run_cmd("ifconfig 2>/dev/null | head -20")
        routes = ""
    box("INTERFACES", out, "primary")
    if routes:
        box("ROUTES", routes, "dim")

def cmd_ports():
    if Platform.WINDOWS:
        out = run_cmd("netstat -ano")
    elif Platform.LINUX:
        out = run_cmd("ss -tlnp 2>/dev/null | head -20")
        if not out.strip():
            out = run_cmd("netstat -tlnp 2>/dev/null | head -20")
    elif Platform.MACOS:
        out = run_cmd("lsof -iTCP -sTCP:LISTEN -P -n 2>/dev/null | head -20")
    elif Platform.BSD:
        out = run_cmd("sockstat -4 -l 2>/dev/null | head -20")
        if not out.strip():
            out = run_cmd("netstat -an -f inet 2>/dev/null | grep LISTEN | head -20")
    elif Platform.AIX:
        out = run_cmd("netstat -Aan 2>/dev/null | head -20")
    elif Platform.HPUX:
        out = run_cmd("netstat -an 2>/dev/null | grep LISTEN | head -20")
    elif Platform.SOLARIS:
        out = run_cmd("netstat -an 2>/dev/null | grep LISTEN | head -20")
    elif Platform.IRIX:
        out = run_cmd("netstat -an 2>/dev/null | head -20")
    elif Platform.TRU64:
        out = run_cmd("netstat -an 2>/dev/null | head -20")
    else:
        out = run_cmd("netstat -an 2>/dev/null | head -20")
    box("LISTENING PORTS", out, "warn")

def cmd_ls(path="."):
    t = T()
    entries = []
    try:
        for entry in sorted(os.scandir(path), key=lambda e: e.name):
            is_dir = entry.is_dir()
            try:
                sz = entry.stat().st_size
                sz_str = f"{sz / 1024:.1f}K" if sz > 1024 else f"{sz}B"
            except Exception:
                sz_str = "?"
            icon = t['accent'] + "d" + RST if is_dir else "f"
            color = t['accent'] if is_dir else t['primary']
            entries.append(f" {icon} {sz_str:>8}  {color}{entry.name}{RST}")
    except Exception as e:
        entries.append(f" {t['err']}{e}{RST}")
    box(f"LS {path}", "\n".join(entries), "primary")

def cmd_find(pattern):
    if Platform.WINDOWS:
        out = run_cmd(f'dir /s /b f"*{pattern}*" 2>nul')
    else:
        out = run_cmd(f"find . -name {shlex.quote('*' + pattern + '*')} -type f 2>/dev/null | head -30")
    if not out.strip():
        out = "No files found"
    box(f"FIND: {pattern}", out, "accent")

def cmd_grep(args):
    parts = args.split(None, 1)
    if len(parts) < 2:
        print("  Usage: grep <pattern> <file>")
        return
    pat, fp = parts
    if Platform.WINDOWS:
        out = run_cmd(f'findstr /n /i f"{pat}" "{fp}" 2>nul')
    else:
        out = run_cmd(f"grep -n -i {shlex.quote(pat)} {shlex.quote(fp)} 2>/dev/null | head -30")
    if not out.strip():
        out = "No matches"
    box(f"GREP: {pat} in {fp}", out, "accent")

def cmd_git():
    t = T()
    status = run_cmd("git status --short 2>/dev/null")
    branch = run_cmd("git branch --show-current 2>/dev/null").strip()
    diff = run_cmd("git diff --stat 2>/dev/null")
    log_out = run_cmd("git log --oneline -5 2>/dev/null")
    lines = [f" Branch: {t['bright']}{branch}{RST}"]
    if status.strip():
        lines.append(f"\n {t['warn']}Modified:{RST}")
        for l in status.split('\n')[:10]:
            lines.append(f"   {l}")
    if diff.strip():
        lines.append(f"\n {t['accent']}Diff stat:{RST}")
        lines.append(f"   {diff.strip()}")
    if log_out.strip():
        lines.append(f"\n {t['dim']}Recent:{RST}")
        for l in log_out.split('\n')[:5]:
            lines.append(f"   {l}")
    if len(lines) < 3:
        lines.append("  Not a git repo or clean state")
    box("GIT", "\n".join(lines), "accent")

def cmd_history(session_history):
    t = T()
    lines = []
    for msg in session_history[-25:]:
        if not isinstance(msg, dict):
            continue
        role = msg.get('role', '?')
        content = msg.get('content', '')
        if isinstance(content, list):
            content = ' '.join(str(p.get('text', '')) if isinstance(p, dict) else str(p) for p in content)
        elif not isinstance(content, str):
            content = str(content)
        content = content[:80].replace('\n', ' ')
        if role == 'user':
            lines.append(f" {t['bright']}U>{RST} {content}")
        elif role == 'assistant':
            lines.append(f" {t['primary']}A>{RST} {content}")
    box("HISTORY", "\n".join(lines[-25:]) if lines else "Empty", "dim")

def cmd_export(session_history, filename=None):
    t = T()
    if filename is None:
        filename = f"prism32_session_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
    try:
        with open(filename, 'w', encoding='utf-8') as f:
            f.write(f"Prism32 Session Export - {datetime.now()}\n")
            f.write("=" * 50 + "\n\n")
            for msg in session_history:
                role = msg['role'].upper()
                f.write(f"[{role}]\n{msg['content']}\n\n")
        print(f"  {t['bright']}+ Exported to {filename}{RST}")
    except Exception as e:
        print(f"  {t['err']}! Error: {e}{RST}")

def _open_editor(path):
    editor = os.environ.get("EDITOR")
    if not editor:
        if Platform.WINDOWS:
            editor = os.environ.get("VISUAL") or "notepad"
        else:
            editor = "nano"
    if Platform.WINDOWS and editor.lower() in ("notepad", "notepad.exe"):
        subprocess.run([editor, path])
        return
    subprocess.run([editor, path], check=False)

def cmd_memory(args_str=""):
    t = T()
    parts = args_str.split(None, 1)
    subcmd = parts[0].lower() if parts else ""
    subarg = parts[1] if len(parts) > 1 else ""

    if subcmd in ("show", "startup", "notes"):
        content = read_startup_memory()
        box("STARTUP MEMORY", content if content else "(empty)", "accent")
        print(f"  {t['dim']}File: {STARTUP_MEMORY_FILE}{RST}")
        return
    if subcmd == "path":
        ensure_startup_memory(refresh=False)
        print(f"  Startup memory: {t['bright']}{STARTUP_MEMORY_FILE}{RST}")
        print(f"  JSON memory:    {t['bright']}{MEMORY_FILE}{RST}")
        print(f"  Harness scan:   {t['bright']}{HARNESS_FILE}{RST}")
        return
    if subcmd == "edit":
        ensure_startup_memory(refresh=False)
        try:
            _open_editor(STARTUP_MEMORY_FILE)
            print(f"  {t['bright']}Startup memory edited: {STARTUP_MEMORY_FILE}{RST}")
        except Exception as e:
            print(f"  {t['err']}Edit failed: {e}{RST}")
            print(f"  {t['dim']}Open manually: {STARTUP_MEMORY_FILE}{RST}")
        return
    if subcmd == "append":
        if not subarg:
            print("  Usage: /memory append <note>")
            return
        ensure_startup_memory(refresh=False)
        existing = _safe_read(STARTUP_MEMORY_FILE)
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        _safe_write(STARTUP_MEMORY_FILE, existing.rstrip() + f"\n\n- {stamp}: {subarg}\n")
        print(f"  {t['bright']}+ Startup memory note appended{RST}")
        return
    if subcmd == "refresh":
        ensure_startup_memory(refresh=True)
        refresh_memory_profile(save=True)
        print(f"  {t['bright']}+ Startup memory auto snapshot refreshed{RST}")
        print(f"  {t['dim']}File: {STARTUP_MEMORY_FILE}{RST}")
        return
    if subcmd == "reset":
        _safe_write(STARTUP_MEMORY_FILE, _default_startup_memory_text())
        refresh_memory_profile(save=True)
        print(f"  {t['warn']}Startup memory reset to template.{RST}")
        return
    if subcmd in ("json", "stats", ""):
        mem = load_memory()
        stats = mem.get('command_stats', {})
        errors = mem.get('error_patterns', {})
        sess = mem.get('session_count', 0)
        profile = mem.get('system_profile', {})
        lines = [f" Sessions:    {sess}",
                f" Commands tracked: {len(stats)}",
                f" Error patterns:   {len(errors)}",
                f" Startup file:     {STARTUP_MEMORY_FILE}",
                "", " Startup Profile:"]
        if profile:
            for key in ("os", "arch", "shell", "terminal", "package_manager", "python"):
                if profile.get(key):
                    lines.append(f"   {key:<16} {profile.get(key)}")
        else:
            lines.append("   (run /memory refresh)")
        lines.append("")
        lines.append(" Top Commands:")
        valid_stats = {n: d for n, d in stats.items() if isinstance(d, dict)}
        for name, data in sorted(valid_stats.items(), key=lambda x: -x[1].get('uses', 0))[:8]:
            u = data.get('uses', 0)
            fc = data.get('failures', 0)
            tt = data.get('total_time', 0)
            avg = tt / u if u > 0 else 0
            pct = fc / u * 100 if u > 0 else 0
            lines.append(f"   {name:<14} {u:>4}x  fail:{pct:>6.2f}%  avg:{avg:.1f}s")
        if errors:
            lines.append("")
            lines.append(" Recurring Errors:")
            valid_errors = {k: v for k, v in errors.items() if isinstance(v, dict)}
            for err, edata in sorted(valid_errors.items(), key=lambda x: -x[1].get('count', 0))[:5]:
                lines.append(f"   {edata.get('count', 0)}x  {err[:50]}")
        sug = get_memory_suggestions()
        if sug:
            lines.append("")
            lines.append(" Suggestions:")
            for s in sug[:3]:
                lines.append(f"   * {s}")
        lines.append("")
        lines.append(" Commands: /memory show | edit | append <note> | refresh | path | reset | json")
        box("MEMORY", "\n".join(lines), "accent")
        return
    print("  Usage: /memory [show|edit|append <note>|refresh|path|reset|json]")

def cmd_harness(args_str, history, cmd_log):
    t = T()
    parts = args_str.split(None, 1)
    subcmd = parts[0].lower() if parts else "show"
    subarg = parts[1] if len(parts) > 1 else ""
    if subcmd in ("show", "list", ""):
        box("AI HARNESSES", format_harnesses(load_harnesses()), "accent")
        return
    if subcmd == "scan":
        data = ensure_harness_scan(force=True)
        box("AI HARNESSES", format_harnesses(data), "accent")
        return
    if subcmd == "context":
        box("HARNESS CONTEXT", harness_context(), "primary")
        return
    if subcmd == "path":
        print(f"  Harness scan file: {t['bright']}{HARNESS_FILE}{RST}")
        return
    if subcmd == "clear":
        try:
            os.remove(HARNESS_FILE)
            print(f"  {t['bright']}Harness scan cleared. Run /harness scan to rebuild.{RST}")
        except OSError:
            print(f"  {t['dim']}No harness scan file to clear.{RST}")
        return
    if subcmd in ("delegate", "super"):
        if not subarg:
            print("  Usage: /harness delegate <task>")
            return
        ensure_harness_scan(force=False)
        sa = SubAgent(_harness_super_task(subarg))
        # Cancelable (bugsweep Class F): the operator path used to run
        # bare sa.run() — Escape during a harness delegate was dead and
        # the subagent kept burning its budget. Wire it like the agent side.
        _ev = threading.Event()
        _res = run_cancelable_blocking(lambda: sa.run(cancel_event=_ev),
                                       message=f"harness subagent {sa.id}", cancel_event=_ev)
        if _res == AGENT_CANCELLED_RESPONSE:
            box("STOPPED", f"Harness subagent {sa.id} cancelled by Escape", "warn")
            clear_agent_cancel()
            return
        _quantum.put(f"harness_super_{sa.id}_result", sa.result)
        if sa.result:
            ltm_store(sa.result, source=f"harness_super_{sa.id}", summary=f"Harness super subagent: {subarg[:80]}", tags=["subagent", "harness"])
        history.append({"role": "user", "content": f"[Harness super subagent {sa.id} completed]\nTask: {subarg}\nResult: {(sa.result or '')[:2000]}"})
        return
    print("  Usage: /harness [show|scan|context|delegate <task>|path|clear]")

def cmd_evolve(args_str, history, cmd_log):
    global _EVOLVE_MODE
    t = T()
    parts = args_str.split(None, 2)
    subcmd = parts[0].lower() if parts else "on"
    subarg = parts[1] if len(parts) > 1 else ""
    rest = parts[2] if len(parts) > 2 else ""

    if subcmd in ("on", "setup", "start", ""):
        ensure_harness_scan(force=False)
        ensure_startup_memory(refresh=True)
        refresh_memory_profile(save=True)
        ensure_evolve_files(force_baseline=(subcmd == "setup"), refresh_tools=True)
        _EVOLVE_MODE = True
        if history:
            history[0] = {"role": "system", "content": SYSTEM_PROMPT + "\n" + build_context()}
        lines = [
            "Evolve mode is ON.",
            f"Docs:     {EVOLVE_DOC_FILE}",
            f"Tools:    {EVOLVE_TOOL_FILE}",
            f"Baseline: {EVOLVE_BASELINE_FILE}",
            f"Memory:   {STARTUP_MEMORY_FILE}",
            "Commands: /evolve docs | tools | diff | plugin temp <name> | plugin permanent <name> | off",
        ]
        box("EVOLVE", "\n".join(lines), "bright")
        return
    if subcmd == "off":
        _EVOLVE_MODE = False
        if history:
            history[0] = {"role": "system", "content": SYSTEM_PROMPT + "\n" + build_context()}
        print(f"  {t['bright']}Evolve mode is OFF.{RST}")
        return
    if subcmd == "status":
        ensure_evolve_files(refresh_tools=False)
        lines = [
            f"Mode:     {'ON' if _EVOLVE_MODE else 'OFF'}",
            f"Docs:     {EVOLVE_DOC_FILE}",
            f"Tools:    {EVOLVE_TOOL_FILE}",
            f"Baseline: {EVOLVE_BASELINE_FILE}",
            f"Temp plugins: {EVOLVE_TEMP_PLUGIN_DIR}",
        ]
        box("EVOLVE STATUS", "\n".join(lines), "accent")
        return
    if subcmd in ("docs", "doc"):
        ensure_evolve_files(refresh_tools=False)
        text = _safe_read(EVOLVE_DOC_FILE).strip()
        box("EVOLVE DOCS", text[:5000] + ("\n...(truncated)" if len(text) > 5000 else ""), "primary")
        print(f"  {t['dim']}File: {EVOLVE_DOC_FILE}{RST}")
        return
    if subcmd == "context":
        box("EVOLVE CONTEXT", evolve_context(), "primary")
        return
    if subcmd == "tools":
        data = scan_available_tools()
        box("EVOLVE TOOL SCAN", format_tool_scan(data), "accent")
        return
    if subcmd in ("diff", "compare"):
        box("EVOLVE BASELINE DIFF", evolve_diff(), "warn")
        return
    if subcmd == "baseline":
        if subarg in ("refresh", "reset"):
            ensure_evolve_files(force_baseline=True, refresh_tools=False)
            print(f"  {t['warn']}Baseline refreshed from current Prism32 source.{RST}")
        else:
            ensure_evolve_files(refresh_tools=False)
            print(f"  Baseline source: {t['bright']}{EVOLVE_BASELINE_FILE}{RST}")
            print(f"  Baseline config: {t['bright']}{EVOLVE_BASELINE_CONFIG_FILE}{RST}")
            print("  Use /evolve diff to compare current Prism32 with the baseline.")
        return
    if subcmd == "plugin":
        kind = subarg.lower()
        name = rest.strip()
        if kind not in ("temp", "temporary", "permanent", "perm") or not name:
            print("  Usage: /evolve plugin temp <name>")
            print("         /evolve plugin permanent <name>")
            return
        kind = "permanent" if kind in ("permanent", "perm") else "temp"
        path = write_evolve_plugin(kind, name)
        print(f"  {t['bright']}Plugin template written:{RST} {path}")
        if kind == "temp":
            print(f"  {t['dim']}Temporary plugins are scratch files. Copy into {PLUGIN_DIR} to auto-load on startup.{RST}")
        else:
            print(f"  {t['dim']}Restart Prism32 or run /plugins after restart to load it.{RST}")
        return
    print("  Usage: /evolve [on|off|status|docs|context|tools|diff|baseline|plugin]")

def cmd_extend(args_str, history, cmd_log):
    t = T()
    result = extend_with_plugin(args_str, history=history)
    if result == AGENT_CANCELLED_RESPONSE:
        box("STOPPED", agent_cancel_message(), "warn")
        clear_agent_cancel()
        return
    color = "err" if result.startswith("[EXTEND FAILED]") else "accent"
    title = "EXTEND FAILED" if color == "err" else "EXTEND"
    box(title, result, color)

# ── Main Loop ────────────────────────────────────────────────

def main():
    global _shutdown_flag, _LAST_INTERJECT, _INTERJECTION_RESULT, _CURRENT_SESSION_ID, _MAIN_REPEAT_GUARD, _MAIN_HISTORY_REF
    # Piped stdout (tee/nohup/systemd logs) is block-buffered by Python:
    # tool-call boxes and status lines sat in the 8KB buffer for minutes
    # while a long command ran — the log looked frozen even though the
    # agent was working (live-monitor session 2026-12-18: the CDP-script
    # tool box appeared only after the command finished). Terminals are
    # line-buffered already; make pipes behave the same. Python 3.7+.
    try:
        if hasattr(sys.stdout, 'reconfigure'):
            sys.stdout.reconfigure(line_buffering=True)
        if hasattr(sys.stderr, 'reconfigure'):
            sys.stderr.reconfigure(line_buffering=True)
    except Exception:
        pass
    # Mission workspaces (board.md/goals.md) expire with their mission;
    # orphaned dirs from crashed runs are gone by definition — missions
    # do not survive process death. Clean slate every start.
    _mission_ws_cleanup_orphans()
    
    def _on_resize(sig, frame):
        try:
            global _term_size
            try:
                _term_size = shutil.get_terminal_size()
            except Exception:
                pass
            if _footer_reserved and ansi_enabled() and hasattr(sys.stdout, 'isatty') and sys.stdout.isatty():
                h = _term_size.lines
                if h > 1:
                    with stdout_lock:
                        sys.stdout.write(f"\x1b[1;{h-1}r")
                        sys.stdout.write(f"\x1b[{h};1H\x1b[2K")
                        try:
                            bar = build_status_bar(include_indicator=not _AGENT_BUSY)
                            ind = activity_vector(frame=_FOOTER_FRAME, busy=_AGENT_BUSY)
                            sys.stdout.write(f"{bar} {ind} {T()['primary'] if not _AGENT_BUSY else T()['accent']}▶{RST} ")
                        except Exception:
                            pass
                        sys.stdout.flush()
        except Exception:
            pass
    if hasattr(signal, 'SIGWINCH'):
        signal.signal(signal.SIGWINCH, _on_resize)
    
    _register_extended_themes()
    parser = argparse.ArgumentParser(description="Prism32 - Retro AI Terminal Agent")
    parser.add_argument("--model", "-m", help="Override model name")
    parser.add_argument("--api", "-a", help="Override API base URL")
    parser.add_argument("--api-key", "-k", help="Set API key (e.g. OpenRouter)")
    parser.add_argument("--theme", "-t", choices=list(THEME_REGISTRY.keys()), help="Color theme")
    parser.add_argument("--turbo", action="store_true", help="Turbo mode: enable live streaming output")
    parser.add_argument("--slow-cpu", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--no-boot", action="store_true", help="Skip boot sequence")
    parser.add_argument("--version", "-V", "-v", action="store_true", help="Show version and exit")
    parser.add_argument("--temperature", type=float, help="AI temperature (0.0-2.0)")
    parser.add_argument("--goal", "--mission", "-g", help="Run a mission headless and exit on completion")
    parser.add_argument("--set-timeout", type=int, help="Set command timeout in seconds and exit")
    parser.add_argument("--update", help="Update prism32 from a URL or file path and exit")
    parser.add_argument("--resume-session", dest="resume_session", metavar="ID",
                        help="Resume a session id (used by hot update to keep the conversation)")
    parser.add_argument("--resume-mission", dest="resume_mission", nargs="?", const=True,
                        metavar="STEM",
                        help="Restore the interrupted mission from saved state "
                             "(after crash/restart); optional state-file stem")
    parser.add_argument("--setup-runtime", action="store_true", help="Refresh startup memory, harness scan, and evolve baseline, then exit")
    parser.add_argument("--harness-scan", action="store_true", help="Scan for external AI harness CLIs, then exit")
    parser.add_argument("--evolve-setup", action="store_true", help="Create evolve docs/baseline/tool scan, then exit")
    args = parser.parse_args()

    # Stale-bytecode guard BEFORE the version early-exit (bugsweep A10):
    # running a month-old prism32.pyc used to report the old version with
    # no warning — the exact confusion this check exists to prevent.
    _check_stale_pyc()

    if args.version:
        print("Prism32 v7.10.0 — MegaDyne Systems")
        sys.exit(0)

    # Auto-load saved config, then CLI args override
    Config.load_config()
    # CLI flag overrides are session-only — never persisted to config.json.
    # (An interactive command that changes the same field clears protection.)
    if args.model:
        Config.MODEL = args.model
        Config.SESSION_ONLY_KEYS.add("model")
    if args.api:
        Config.API_BASE = args.api
        Config.CUSTOM_API_BASE = True  # explicit CLI override; protect from provider defaults
        Config.SESSION_ONLY_KEYS.add("api_base")
    if args.turbo:
        Config.SLOW_CPU = False
        Config.STREAM = True
    if args.slow_cpu:
        Config.SLOW_CPU = True
        Config.STREAM = False
        Config.AUTO_SAVE_INTERVAL = 0
    if args.api_key:
        Config.API_KEY = args.api_key.strip() if isinstance(args.api_key, str) else args.api_key
        Config.SESSION_ONLY_KEYS.add("api_key")

    def _warn_session_only_exit():
        """Last line of defense against the silent --api-key reversion trap:
        a valid key set via --api-key works all session, then the NEXT session
        quietly falls back to the old stored key and every request 401s."""
        try:
            protected = [k for k in ("api_key", "model", "api_base") if k in Config.SESSION_ONLY_KEYS]
            if not protected:
                return
            print()
            if "api_key" in protected:
                _disk_key = ""
                try:
                    with open(Config.CONFIG_FILE, 'r', encoding='utf-8') as f:
                        _disk_key = (json.load(f) or {}).get("api_key") or ""
                except Exception:
                    pass
                print(f"  {T()['warn']}⚠ --api-key was session-only and was NOT saved.{RST}")
                if _disk_key:
                    print(f"  {T()['dim']}Next session will use the stored key: {mask_key(_disk_key)}{RST}")
                    print(f"  {T()['dim']}To make THIS session's key permanent: /provider key <key>{RST}")
                else:
                    print(f"  {T()['dim']}No key is stored — next session will have none. /provider key <key>{RST}")
            else:
                print(f"  {T()['dim']}⚠ CLI overrides ({', '.join(protected)}) were session-only and not saved.{RST}")
        except Exception:
            pass
    atexit.register(_warn_session_only_exit)

    if args.theme:
        Config.THEME = args.theme
    if args.temperature is not None:
        # Clamp like /temperature does (bugsweep A14): a CLI value of 99
        # used to reach the provider raw.
        try:
            _temp = float(args.temperature)
        except (TypeError, ValueError):
            _temp = Config.TEMPERATURE
        Config.TEMPERATURE = max(0.0, min(2.0, _temp))
    apply_ansi_compat()
    if args.set_timeout is not None:
        Config.CMD_TIMEOUT = max(1, args.set_timeout)
        Config.save_config()
        print(f"Command timeout set to {Config.CMD_TIMEOUT}s")
        return
    if args.update:
        _do_git_update(args.update)
        return
    if args.setup_runtime or args.harness_scan or args.evolve_setup:
        if args.setup_runtime:
            ensure_startup_memory(refresh=True)
            refresh_memory_profile(save=True)
            data = ensure_harness_scan(force=True)
            ensure_evolve_files(force_baseline=True, refresh_tools=True)
            print(f"Runtime setup complete. Harnesses detected: {len(data.get('installed', []))}")
            print(f"Startup memory: {STARTUP_MEMORY_FILE}")
            print(f"Evolve docs: {EVOLVE_DOC_FILE}")
        else:
            if args.harness_scan:
                data = ensure_harness_scan(force=True)
                print(format_harnesses(data))
            if args.evolve_setup:
                ensure_evolve_files(force_baseline=True, refresh_tools=True)
                print(f"Evolve docs: {EVOLVE_DOC_FILE}")
                print(f"Evolve baseline: {EVOLVE_BASELINE_FILE}")
        return

    t = T()

    print(HIDE + CLS)
    banner()

    load_plugins()
    if not _LOW_RAM:
        ensure_startup_memory(refresh=False)
    refresh_memory_profile(save=True)
    ensure_harness_scan(force=False)
    # Pricing fetch hits the provider's /models endpoint (up to 10s on a
    # slow/blackholed network) — never block the prompt for it; the cache
    # is only read after the first API response arrives.
    threading.Thread(target=_fetch_api_pricing, daemon=True).start()
    _check_stale_pyc()
    if not args.no_boot:
        boot_sequence()

    t = T()
    print(f" {t['bright']}AI:{RST} {Config.MODEL[:40]}  {t['dim']}|{RST}  {t['primary']}theme:{RST} {Config.THEME}")
    # Cold-start honesty (UX audit 2026-11-24): a fresh package/bootstrap
    # install booted with a blank model, dead-local defaults and exactly
    # one cryptic breadcrumb. Say it plainly and name ONE command.
    if ((Config.PROVIDER or "") == "local" and not (Config.MODEL or "").strip()
            and not (Config.API_KEY or "").strip()):
        print(f" {t['warn']}⚠ No AI provider configured yet — auto-scanning for local/LAN servers...{RST}")
        try:
            _found = detect_lan_servers() or []
            _found += detect_local_servers(timeout=0.35) or []
        except Exception:
            _found = []
        if _found:
            print(f" {t['ok']}+ Found {len(_found)} server(s):{RST}")
            for _fi, _fd in enumerate(_found[:6], 1):
                print(f"   {_fi}. {_fd.get('label', _fd.get('api_base', '?'))}")
            try:
                _pick = input(rl_prompt(f"  Set up now? (1-{min(6, len(_found))}, a=all, Enter=skip): ")).strip().lower()
            except Exception:
                _pick = ""
            if _pick == "a":
                _all_names = []
                for _fd in _found:
                    _fn = _dedupe_provider_name(_fd.get("suggest") or "server")
                    Config.set_provider_entry(_fn, api_base=_fd["api_base"])
                    _all_names.append(_fn)
                    print(f"   + {_fn} → {_fd['api_base']}")
                # Switch to first
                _first = _all_names[0]
                _switch_main_provider(_first)
                _rest = _all_names[1:]
                if _rest:
                    try:
                        Config.SUBAGENT_FALLBACKS = list(dict.fromkeys(
                            list(Config.SUBAGENT_FALLBACKS or []) + _rest))
                        Config.save_config()
                    except Exception:
                        pass
                    print(f"   {t['dim']}Subagent swarm: {', '.join(_rest)} (auto-routed on failure){RST}")
            elif _pick.isdigit() and 1 <= int(_pick) <= min(6, len(_found)):
                _fd = _found[int(_pick) - 1]
                _fn = _dedupe_provider_name(_fd.get("suggest") or "server")
                Config.set_provider_entry(_fn, api_base=_fd["api_base"])
                _switch_main_provider(_fn)
                print(f"   + {_fn} → {_fd['api_base']} — now pick a model with /model")
                # UX fix: the OTHER found endpoints become the subagent
                # swarm + fallback chain automatically (no extra prompt).
                _rest_fds = [_x for _i, _x in enumerate(_found, 1)
                             if _i != int(_pick)]
                _rest = []
                for _x in _rest_fds:
                    _xn = _dedupe_provider_name(_x.get("suggest") or "server")
                    Config.set_provider_entry(_xn, api_base=_x["api_base"])
                    _rest.append(_xn)
                    print(f"   + {_xn} → {_x['api_base']} {t['dim']}(subagent swarm){RST}")
                if _rest:
                    try:
                        Config.SUBAGENT_FALLBACKS = list(dict.fromkeys(
                            list(Config.SUBAGENT_FALLBACKS or []) + _rest))
                        Config.save_config()
                    except Exception:
                        pass
                    print(f"   {t['dim']}Fallbacks: subagents auto-route to {', '.join(_rest)} on failure{RST}")
            else:
                print(f" {t['dim']}Skipped — run /provider to set up manually.{RST}")
        else:
            print(f" {t['warn']}No servers found on LAN. Run {t['bright']}/setup{RST}"
                  f" {t['warn']}to configure a cloud provider.{RST}")
    display_system_info()
    print()

    history = [{"role": "system", "content": SYSTEM_PROMPT + "\n" + build_context()}]
    _CURRENT_SESSION_ID = None
    _PluginHooks._history = history
    _PluginHooks._extra_context = []
    _PluginHooks.fire_boot()
    _PluginHooks.start_tick(interval=5)
    _auto_scheduler_thread = threading.Thread(target=_automation_scheduler_loop, daemon=True)
    _auto_scheduler_thread.start()
    _autosave_thread = threading.Thread(target=_session_autosave_loop, daemon=True)
    _autosave_thread.start()
    # Alias the module-level list so the autosaver thread always sees the
    # live object (locals rebind; the shared list is mutated in place).
    cmd_log = _MAIN_CMD_LOG
    cmd_log.clear()

    if getattr(args, 'resume_session', None):
        # Hot-update resume: the process was re-exec'd against a new
        # prism32.py with the pre-update session id. Restore the
        # conversation (minus the old system prompt — the new build's
        # prompt takes over) and keep saving into the same session.
        _rs = load_session(args.resume_session)
        if _rs and (_rs.get('history') or _rs.get('cmd_log')):
            _hist = _rs.get('history') or []
            # User-editable file: non-dict entries used to crash BOOT
            # before the REPL started (bugsweep A7) — guard + drop them.
            _hist = [m for m in _hist if isinstance(m, dict)]
            if _hist and _hist[0].get('role') == 'system':
                _hist = _hist[1:]
            history = [{"role": "system", "content": SYSTEM_PROMPT + "\n" + build_context()}] + _hist
            _PluginHooks._history = history
            cmd_log[:] = (_rs.get('cmd_log') if isinstance(_rs.get('cmd_log'), list) else [])
            _CURRENT_SESSION_ID = args.resume_session
            print(f"  {t['bright']}Session resumed — {len(_hist)} messages restored ({args.resume_session}).{RST}")
        else:
            print(f"  {t['warn']}Hot-update session not found — starting fresh.{RST}")

    if args.goal:
        # Headless --goal: run the mission synchronously and exit on
        # structural completion (all todo leaves done).
        m = mission_take(args.goal, wait=True)
        if sys.stdout.isatty():
            print(SHOW)  # cursor-show escape only on a terminal, not piped output
        return

    if getattr(args, 'resume_mission', None):
        # Crash/restart recovery: restore the interrupted mission from
        # its saved state file (running steps were marked uncertain at
        # save time — they require inspection before requeue).
        _rm_out = mission_resume(args.resume_mission if args.resume_mission is not True else None)
        if _rm_out and "No saved mission state" in _rm_out:
            print(f"  {t['dim']}{_rm_out}{RST}")

    print(f"  {t['dim']}Prism32 MDS terminal ready. Type /help for commands. Talk to the AI naturally.{RST}")
    print(f"  {t['dim']}Prism32 by MegaDyne Systems. Use /mission <goal> for orchestrated autonomous work.{RST}\n")

    # Session panel (Left/Right full-panel switch): the main view redraws
    # the conversation history — keep a stable ref for the panel builder.
    _MAIN_HISTORY_REF = history

    # Set up persistent footer using terminal scroll regions
    update_terminal_size()
    set_scroll_region()

    while True:
        if not _footer_reserved:
            set_scroll_region()
        try:
            user_input = read_footer_input(build_status_bar(history=history))
            if _MAIN_REPEAT_GUARD is None:
                _MAIN_REPEAT_GUARD = _RepeatGuard()
            _MAIN_REPEAT_GUARD.reset()   # a new user turn breaks any repeat loop
        except (EOFError, KeyboardInterrupt):
            print()
            reset_scroll_region()
            print(f"  {t['bright']}Shutting down...{RST}")
            _pshell_shutdown()   # ours since we spawned it
            break

        if not user_input:
            continue
        is_slash = user_input.startswith("/")
        _appended_this_turn = False  # set by /image — skips the append below
        parts = user_input.lstrip("/").split(None, 1) if is_slash else []
        cmd = parts[0].lower() if parts else ""
        args_str = parts[1] if len(parts) > 1 else ""

        if is_slash:
            release_footer_for_output()
        _PluginHooks.fire_message(user_input)
        # Clear interject recall on new input
        _LAST_INTERJECT = ""

        # Echo user message in the scroll region when the footer is active.
        move_to_scroll_bottom()
        with stdout_lock:
            _close_open_stream_line()
        print(f" {t['primary']}You:{RST} {user_input}")

        if cmd in ("quit", "exit", "q"):
            _pshell_shutdown()   # the persistent shell dies with the session
            save_current_session(history, cmd_log)
            learn_session(len(history), len(cmd_log))
            suggestions = get_memory_suggestions()
            print(f"\n{t['bright']}  == SESSION END =={RST}")
            print(f"  Commands run: {len(cmd_log)}")
            print(f"  Messages: {len(history)}")
            if suggestions:
                print(f"  {t['warn']}Suggestions:{RST}")
                for s in suggestions[:3]:
                    print(f"    {t['dim']}*{RST} {s}")
            print(f"  {t['primary']}Goodbye.   MegaDyne Systems{RST}\n")
            reset_scroll_region()
            break


        # ── Plugin command dispatch ─────────────────────────────
        # Guarded: an exception in a plugin handler must not kill the
        # whole REPL (it used to propagate out of main() and end the
        # session). registry.get() first so a raising handler does not
        # fall through to the built-in path below.
        if is_slash and registry.get(cmd):
            try:
                registry.dispatch(cmd, args_str, history, cmd_log)
            except (KeyboardInterrupt, SystemExit):
                raise
            except Exception as e:
                viz.status(f"Plugin {cmd} error: {e}", "error")
            learn_command(cmd, success=True, duration=0)
            _PluginHooks.fire_command(cmd, args_str, None)
            save_current_session(history, cmd_log)
            continue

        # ── Built-in commands ──
        if is_slash:
            learn_command(cmd, success=True, duration=0)
            _PluginHooks.fire_command(cmd, args_str, None)
        if cmd == 'help':
            print(f"\n{get_cmd_help()}\n")
            continue

        if cmd == 'version':
            box("VERSION", "\n".join([
                f"{t['bright']}Prism32 v7.10.0 — MegaDyne Systems{RST}",
                f"Python {sys.version.split()[0]} on {platform.system()} {platform.release()} ({platform.machine()})",
                f"{t['dim']}Runtime dir: {_PRISM32_HOME}{RST}",
                f"{t['dim']}Config: {os.path.join(_PRISM32_HOME, 'config.json')}{RST}",
            ]), "primary")
            print()
            continue

        if cmd == 'clear':
            history[:] = [{"role": "system", "content": SYSTEM_PROMPT + "\n" + build_context()}]
            _PluginHooks._history = history
            _CURRENT_SESSION_ID = None
            cmd_log.clear()
            _reset_session_cost()
            clear_active_goal()
            print(f"  {t['bright']}+ History cleared{RST}\n")
            continue

        if cmd == 'arch':
            cmd_arch(args_str, history, cmd_log)
            print()
            continue

        if cmd == 'sysinfo':
            cmd_sysinfo()
            print()
            continue

        if cmd == 'procs':
            cmd_procs()
            print()
            continue

        if cmd == 'net':
            cmd_net()
            print()
            continue

        if cmd == 'ports':
            cmd_ports()
            print()
            continue

        if cmd == 'ls':
            cmd_ls(args_str if args_str else ".")
            print()
            continue

        if cmd == 'find':
            if args_str:
                cmd_find(args_str)
            else:
                print("  Usage: find <pattern>")
            print()
            continue

        if cmd == 'grep':
            if args_str:
                cmd_grep(args_str)
            else:
                print("  Usage: grep <pattern> <file>")
            print()
            continue

        if cmd == 'git':
            cmd_git()
            print()
            continue

        if cmd == 'cat':
            if args_str:
                try:
                    with open(args_str) as f:
                        content = f.read()
                    # Auto-detect JSON files and pretty-print
                    if args_str.endswith('.json'):
                        try:
                            import json as _j
                            data = _j.loads(content)
                            pretty = _j.dumps(data, indent=2, ensure_ascii=False)
                            if len(pretty) > 4000:
                                print(pretty[:4000] + f"\n  {t['warn']}... ({len(pretty)} chars, use /json for smart summary){RST}")
                            else:
                                print(pretty)
                        except Exception:
                            print(content[:3000] + (f"\n  {t['warn']}... ({len(content)} chars){RST}" if len(content) > 3000 else ""))
                    elif len(content) > 3000:
                        print(content[:3000] + f"\n  {t['warn']}... ({len(content)} chars){RST}")
                    else:
                        print(content)
                except Exception as e:
                    print(f"  {t['err']}{e}{RST}")
            else:
                print("  Usage: cat <file>")
            print()
            continue

        if cmd == 'bash':
            if args_str:
                print()
                result = run_cmd(args_str)
                cmd_result(args_str, result, "error" not in result.lower()[:50] and "blocked" not in result.lower())
                cmd_log.append(("bash", args_str))
            else:
                print("  Usage: bash <command>")
            print()
            continue

        if cmd == 'edit':
            if args_str:
                ep = args_str.split(None, 1)
                if len(ep) == 2:
                    try:
                        with open(ep[0], 'a', encoding='utf-8') as f:
                            f.write(ep[1] + "\n")
                        print(f"  {t['bright']}+ Appended to {ep[0]}{RST}")
                    except Exception as e:
                        print(f"  {t['err']}{e}{RST}")
                else:
                    print("  Usage: edit <file> <text>")
            else:
                print("  Usage: edit <file> <text>")
            print()
            continue

        if cmd == 'history':
            cmd_history(history)
            print()
            continue

        if cmd == 'export':
            cmd_export(history, args_str if args_str else None)
            print()
            continue

        if cmd == 'save':
            session_id = cmd_session_save(args_str, history, cmd_log)
            _CURRENT_SESSION_ID = session_id
            print()
            continue

        if cmd == 'resume':
            save_current_session(history, cmd_log)
            data = cmd_session_resume()
            if data:
                history[:] = data.get("history", [])
                _PluginHooks._history = history
                # In-place (bugsweep A5): rebinding cmd_log locally left the
                # autosaver's _MAIN_CMD_LOG alias pointing at the OLD
                # session's log — timed saves wrote the wrong log into the
                # loaded session's file.
                cmd_log[:] = data.get("cmd_log", [])
                _reset_session_cost()
                _CURRENT_SESSION_ID = data.get("id")
                release_footer_for_output()
                replay_session(history)
            print()
            continue

        if cmd == 'load':
            if args_str:
                save_current_session(history, cmd_log)
                loaded_history, loaded_cmd_log = cmd_session_load(args_str)
                if loaded_history is not None:
                    history[:] = loaded_history
                    _PluginHooks._history = history
                    # In-place — see the /resume note above (bugsweep A5).
                    cmd_log[:] = (loaded_cmd_log if loaded_cmd_log else [])
                    _reset_session_cost()
                    _CURRENT_SESSION_ID = args_str.strip()
                    viz.status("Session restored", "success")
                    release_footer_for_output()
                    replay_session(history)
            else:
                print("  Usage: load <session_id>")
            print()
            continue

        if cmd == 'sessions':
            cmd_session_list()
            print()
            continue

        if cmd == 'setup':
            # One-command first-run: provider → key → test → model → live.
            cmd_setup()
            print()
            continue

        if cmd in ('lan',):
            # /lan scan — subnet autoscan for OpenAI-compatible servers
            # (same as /provider autoscan)
            if args_str.strip().lower() in ('', 'scan', 'autoscan'):
                cmd_provider_autoscan()
            else:
                print(f"  {t['dim']}Usage: /lan scan   (same as /provider autoscan){RST}")
            print()
            continue

        if cmd in ('providers', 'provider'):
            # /provider: interactive manager (numbered picker → switch /
            # edit / test / remove) plus direct subcommands for muscle memory.
            if args_str:
                _p_parts = args_str.split()
                subcmd = _p_parts[0].lower()

                if subcmd == 'add':
                    _a = args_str.split(None, 4)
                    if len(_a) >= 3:
                        _name, _base = _a[1], _a[2]
                        _model = _a[3] if len(_a) > 3 else ""
                        _desc = _a[4] if len(_a) > 4 else None
                        Config.set_provider_entry(_name, api_base=_base, model=_model or None)
                        if _desc:
                            PROVIDER_REGISTRY[_name]["description"] = _desc
                        print(f"  {t['bright']}+ Provider added: {_name} → {_base}{RST}")
                        # UX fix: after name/base are in, go straight to model
                        # selection (fetch the catalog) instead of dropping the
                        # user back at a menu with no model wired.
                        if not _model:
                            _model = _pick_model_from_catalog(_base, None, input_fn=input) or ""
                            if _model:
                                Config.set_provider_entry(_name, model=_model)
                                print(f"  {t['bright']}+ Default model: {_model}{RST}")
                            else:
                                print(f"  {t['dim']}No model selected — pick one later with /model.{RST}")
                        print(f"  {t['dim']}Optional next: /provider key {_name} <api-key>{RST}")
                    else:
                        # Template wizard: numbered presets with prefilled
                        # URLs, live local detection, key, default-model pick.
                        cmd_provider_add_interactive()
                elif subcmd == 'test':
                    # /provider test [name] — full connectivity diagnostic
                    _tname = _p_parts[1] if len(_p_parts) > 1 else Config.PROVIDER
                    cmd_provider_test(_tname)
                elif subcmd in ('use', 'switch', 'set'):
                    # /provider use <name> — direct switch (the old flow
                    # buried switching behind menu row numbers; UX audit
                    # 2026-11-24).
                    if len(_p_parts) > 1:
                        if _p_parts[1] in PROVIDER_REGISTRY:
                            _switch_main_provider(_p_parts[1])
                        else:
                            print(f"  {t['dim']}No provider f'{_p_parts[1]}'. Existing: /provider list{RST}")
                    else:
                        print(f"  {t['dim']}Usage: provider use <name>{RST}")
                elif subcmd in ('rm', 'remove', 'delete'):
                    if len(_p_parts) > 1:
                        cmd_provider_remove(_p_parts[1])
                    else:
                        print(f"  {t['dim']}Usage: provider rm <name>{RST}")
                elif subcmd == 'api':
                    # /provider api <name> <url>  → fix that provider's base
                    # /provider api reset         → main base back to provider default
                    # /provider api <url>         → (legacy) set main custom base
                    if len(_p_parts) >= 3:
                        _pname, _purl = _p_parts[1], _p_parts[2]
                        if not _pname:
                            print(f"  {t['dim']}Usage: provider api <name> <url>{RST}")
                        else:
                            Config.set_provider_entry(_pname, api_base=_purl)
                            print(f"  {t['bright']}+ {_pname} API base: {_purl}{RST}")
                    else:
                        _arg = _p_parts[1].strip() if len(_p_parts) > 1 else ""
                        if _arg.lower() in ('reset', 'clear', 'default'):
                            reset_api_base()
                        elif _arg:
                            set_custom_api_base(_arg)
                        else:
                            show_api_base()
                            print(f"  {t['dim']}Fix a provider: {t['bright']}provider api <name> <url>{RST}"
                                  f"{t['dim']} | main base: {t['bright']}provider api <url> | reset{RST}")
                elif subcmd == 'key':
                    # /provider key <name> <key>            → per-provider key (persisted)
                    # /provider key <name> add <key>       → append a fallback key (Feature 1)
                    # /provider key <key>                  → main key (legacy)
                    # /provider key <name> <key> --secure  → libsecret store (marker on disk)
                    # /provider key <name> --clear-secure  → remove from both stores
                    cmd_provider_key(_p_parts[1:])
                elif subcmd in ('autoscan', 'scan', 'lan'):
                    # /provider autoscan — subnet sweep for OpenAI-compatible
                    # servers (llama.cpp/ollama/vllm/...) with model listing
                    cmd_provider_autoscan()
                elif subcmd == 'edit':
                    # /provider edit <name> — prefilled edit wizard for an
                    # existing provider's base/key/model (same wizard the
                    # interactive menu's [e]dit runs).
                    if len(_p_parts) > 1:
                        _ename = _p_parts[1]
                        if _ename in PROVIDER_REGISTRY:
                            cmd_provider_edit(_ename)
                        else:
                            print(f"  {t['dim']}No provider f'{_ename}'. Existing: /provider list{RST}")
                    else:
                        print(f"  {t['dim']}Usage: provider edit <name>{RST}")
                elif subcmd in ('list', 'ls'):
                    cmd_provider_list()
                elif subcmd in PROVIDER_REGISTRY:
                    # /provider <name> — jump straight to that provider's menu
                    _provider_detail(subcmd)
                else:
                    print(f"  {t['dim']}No provider or subcommand f'{subcmd}'.{RST}")
                    print(f"  {t['dim']}Pick by number, switch, edit, test: {t['bright']}/provider{RST}")
                    print(f"  {t['dim']}  provider add | edit <name> | api <name> <url> | key <name> <key> |"
                          f" key <name> add <key> | test | rm | list{RST}")
                    print(f"  {t['dim']}  provider autoscan (or /lan scan) — find OpenAI-compatible servers{RST}")
            else:
                cmd_provider_menu()
            print()
            continue


        if cmd == 'swarm':
            # /swarm — ONE command that builds the whole provider swarm:
            # scan local + LAN, add everything, pick a main (one question),
            # wire the rest as the subagent pool + fallback chain.
            cmd_swarm(args_str)
            print()
            continue


        if cmd == 'session':
            if args_str:
                cmd_session_info(args_str)
            else:
                print("  Usage: session <session_id>")
            print()
            continue

        if cmd == 'delete':
            if args_str:
                cmd_session_delete(args_str)
            else:
                print("  Usage: delete <session_id>")
            print()
            continue

        if cmd == 'model':
            # Bare /model = full multi-provider browser; /model <text> = the
            # same browser with search pre-filled. Exact quick-set: /set model <name>.
            # /model <text> --sub: also set the pick as the subagent model
            # (Config.SUBAGENT_MODEL = Config.MODEL) without the y/N prompt.
            _m_args = args_str or ""
            _m_sub = False
            if "--sub" in _m_args.split():
                _m_sub = True
                _m_args = " ".join(w for w in _m_args.split() if w != "--sub")
            cmd_model_list(history, cmd_log,
                           search=_m_args if _m_args and _m_args.lower() not in ('list', 'ls', 'browse', 'select') else None,
                           also_sub=_m_sub)
            continue

        if cmd == 'set':
            # /set <key> [value]  — adjust runtime config without long commands.
            set_parts = args_str.split(None, 1) if args_str else []
            set_key = set_parts[0].lower() if set_parts else ""
            set_val = set_parts[1].strip() if len(set_parts) > 1 else ""
            _set_usage = (f"  {t['dim']}Settings: api_base, model, subagent_model, subagent_provider,"
                          f" max_context_tokens, context_recent_floor,"
                          f" context_compress_keep, temperature, prompt_caching{RST}")
            if set_key in ('api_base', 'apibase', 'api', 'base', 'url'):
                if set_val.lower() in ('reset', 'clear', 'default'):
                    reset_api_base()
                elif set_val:
                    set_custom_api_base(set_val)
                else:
                    show_api_base()
            elif set_key in ('subagent_model', 'subagent', 'sam_model', 'sa_model'):
                # /set subagent_model <name> | /set subagent_model clear  (uses main model)
                if not set_val or set_val.lower() in ('clear', 'none', 'reset', 'default'):
                    Config.SUBAGENT_MODEL = ""
                    print(f"  {t['bright']}+ Subagent model cleared (uses main model: {Config.MODEL}){RST}")
                    Config.save_config()
                else:
                    Config.SUBAGENT_MODEL = set_val
                    print(f"  {t['bright']}+ Subagent model set to: {set_val}{RST}")
                    print(f"  {t['dim']}Subagents will use this cheaper/faster model instead of the main model.{RST}")
                    Config.save_config()
            elif set_key == 'subagent_provider':
                # /set subagent_provider <name> | clear (use main provider)
                if not set_val or set_val.lower() in ('clear', 'none', 'reset', 'default'):
                    Config.SUBAGENT_PROVIDER = ""
                    print(f"  {t['bright']}+ Subagent provider cleared (uses main: {Config.PROVIDER}){RST}")
                    Config.save_config()
                    print(f"  {t['dim']}TIP: /model can pick main+subagent models across providers in one place.{RST}")
                elif set_val in PROVIDER_REGISTRY:
                    Config.SUBAGENT_PROVIDER = set_val
                    print(f"  {t['bright']}+ Subagent provider: {set_val} ({PROVIDER_REGISTRY[set_val].get('api_base', '')}){RST}")
                    Config.save_config()
                else:
                    print(f"  {t['dim']}Unknown provider f'{set_val}'. Known: {', '.join(sorted(PROVIDER_REGISTRY)[:12])}...{RST}")
            elif set_key == 'model':
                if set_val:
                    # Bugsweep Class G (2026-11-24): the old code set only
                    # Config.MODEL — provider/base/key stayed on the OLD
                    # vendor, so /set model gpt-5.5 on neuralwatt sent
                    # gpt-5.5 to the neuralwatt endpoint (cross-vendor 401).
                    # Delegate to the same wiring /model and /provider use
                    # share: _apply_model_selection.
                    _apply_model_selection(Config.PROVIDER, set_val, "main")
                else:
                    print(f"  {t['dim']}Model: {Config.MODEL}{RST}")
            elif set_key in ('max_context_tokens', 'max_context', 'context_tokens'):
                if not set_val:
                    cur = Config.MAX_CONTEXT_TOKENS
                    print(f"  {t['dim']}max_context_tokens: {cur}{' (auto-detect)' if cur == 0 else ''}{RST}")
                elif set_val.lower() in ('auto', 'reset', '0'):
                    Config.MAX_CONTEXT_TOKENS = 0
                    print(f"  {t['bright']}+ max_context_tokens: auto-detect ({Config.resolve_context_window()}){RST}")
                    Config.save_config()
                else:
                    try:
                        v = int(set_val)
                        if v > 0:
                            Config.MAX_CONTEXT_TOKENS = v
                            print(f"  {t['bright']}+ max_context_tokens: {v} (budget {Config.resolve_context_window()}){RST}")
                            Config.save_config()
                        else:
                            print(f"  {t['err']}Value must be > 0 (or 'auto'){RST}")
                    except ValueError:
                        print(f"  {t['err']}Not a number: {set_val}{RST}")
            elif set_key in ('context_recent_floor', 'recent_floor'):
                if not set_val:
                    print(f"  {t['dim']}context_recent_floor: {Config.CONTEXT_RECENT_FLOOR}{RST}")
                else:
                    try:
                        Config.CONTEXT_RECENT_FLOOR = max(1000, int(set_val))
                        print(f"  {t['bright']}+ context_recent_floor: {Config.CONTEXT_RECENT_FLOOR}{RST}")
                        Config.save_config()
                    except ValueError:
                        print(f"  {t['err']}Not a number: {set_val}{RST}")
            elif set_key in ('context_compress_keep', 'compress_keep'):
                if not set_val:
                    print(f"  {t['dim']}context_compress_keep: {Config.CONTEXT_COMPRESS_KEEP}{RST}")
                else:
                    try:
                        Config.CONTEXT_COMPRESS_KEEP = max(0, int(set_val))
                        print(f"  {t['bright']}+ context_compress_keep: {Config.CONTEXT_COMPRESS_KEEP}{RST}")
                        Config.save_config()
                    except ValueError:
                        print(f"  {t['err']}Not a number: {set_val}{RST}")
            elif set_key in ('temperature', 'temp'):
                if not set_val:
                    print(f"  {t['dim']}temperature: {Config.TEMPERATURE}{RST}")
                else:
                    try:
                        Config.TEMPERATURE = max(0.0, min(2.0, float(set_val)))
                        print(f"  {t['bright']}+ temperature: {Config.TEMPERATURE}{RST}")
                        Config.save_config()
                    except ValueError:
                        print(f"  {t['err']}Not a number: {set_val}{RST}")
            elif set_key in ('prompt_caching', 'cache', 'caching'):
                # /set prompt_caching on|off  — toggles provider prompt caching
                if not set_val:
                    mode = _resolve_cache_support() or "none"
                    state = 'on' if Config.PROMPT_CACHING else 'off'
                    print(f"  Prompt caching: {t['bright']}{state}{RST}  {t['dim']}(provider mode: {mode}){RST}")
                elif set_val.lower() in ('on', 'true', '1', 'yes'):
                    Config.PROMPT_CACHING = True
                    Config.save_config()
                    print(f"  {t['bright']}+ Prompt caching: ON{RST}")
                elif set_val.lower() in ('off', 'false', '0', 'no'):
                    Config.PROMPT_CACHING = False
                    Config.save_config()
                    print(f"  {t['warn']}+ Prompt caching: OFF{RST}")
                else:
                    print(f"  {t['dim']}Usage: /set prompt_caching on|off{RST}")
            elif set_key:
                print(f"  {t['dim']}Unknown setting: {set_key}{RST}")
                print(_set_usage)
                print(f"  {t['dim']}Usage: /set <key> <value>{RST}")
            else:
                show_api_base()
                print(_set_usage)
                print(f"  {t['dim']}Usage: /set <key> <value>  (e.g. /set subagent_model glm-5.3-flash){RST}")
            print()
            continue

        if cmd == 'plugins':
            t = T()
            print(f"\n  {t['bright']}Loaded Plugins:{RST}")
            print(f"  {t['dim']}{'-' * 40}{RST}")
            if _PLUGINS:
                for pname, pmod in _PLUGINS.items():
                    fn = getattr(pmod, '__file__', 'built-in')
                    print(f"  {t['primary']}{pname}{RST}  {t['dim']}{fn}{RST}")
            else:
                print(f"  {t['dim']}No plugins loaded{RST}")
            print(f"  {t['dim']}Plugin directory: {PLUGIN_DIR}{RST}")
            print()
            continue
        if cmd == 'theme':
            themes = list(THEME_REGISTRY.keys())
            idx = (themes.index(Config.THEME) + 1) % len(themes) if Config.THEME in themes else 0
            Config.THEME = themes[idx]
            Config.save_config()
            t = T()
            print(f"  {t['bright']}+ Theme: {Config.THEME}{RST}\n")
            continue

        if cmd in ('mission', 'goal'):
            # /mission — Tesseract-style orchestration: plan → parallel
            # subagent shards → structural completion. REPL stays live.
            _mparts = args_str.split(None, 1) if args_str else []
            _sub = (_mparts[0].lower() if _mparts else "")
            with _MISSION_LOCK:
                _am = _ACTIVE_MISSION
            if not args_str or _sub in ("status", "tree"):
                if _am:
                    print(_am.render())
                else:
                    print(f"  {t['dim']}No active mission. Start one: /mission <goal>{RST}")
            elif _sub == "pause":
                if _am:
                    _am.paused = True
                    _mission_autosave(_am)
                    print(f"  {t['bright']}+ Mission paused (running shards finish; new dispatch waits).{RST}")
                    print(f"  {t['dim']}State saved — /mission resume recovers it after a crash/restart.{RST}")
                else:
                    print(f"  {t['dim']}No active mission to pause.{RST}")
            elif _sub == "resume":
                if _am:
                    _am.paused = False
                    _mission_autosave(_am)
                    if _am._monitor is None or not _am._monitor.is_alive():
                        _am._monitor = threading.Thread(target=_mission_monitor, args=(_am,), daemon=True)
                        _am._monitor.start()
                    print(f"  {t['bright']}+ Mission resumed.{RST}")
                else:
                    # No active mission: resume = crash recovery — restore
                    # the last saved mission state from disk.
                    print(mission_resume())
            elif _sub == "save":
                if _am:
                    if _mission_autosave(_am):
                        print(f"  {t['bright']}+ Mission state saved to {_mission_state_path(mission=_am)}{RST}")
                    else:
                        print(f"  {t['warn']}Mission state save failed (disk/permissions?).{RST}")
                else:
                    print(f"  {t['dim']}No active mission to save.{RST}")
            elif _sub == "requeue" and len(_mparts) > 1:
                if _am:
                    _rp = _mparts[1].split()
                    _rtid = _rp[0]
                    _rconfirm = len(_rp) > 1 and _rp[1].lower() == "confirm"
                    print(mission_requeue(_am, _rtid, confirm=_rconfirm))
                else:
                    print(f"  {t['dim']}No active mission — /mission resume first.{RST}")
            elif _sub == "answer" and len(_mparts) > 1:
                if _am:
                    _ap = _mparts[1].split(None, 1)
                    if len(_ap) < 2:
                        print("  Usage: mission answer <todo-id> <yes/no + note>")
                    else:
                        print(mission_answer(_am, _ap[0], _ap[1]))
                else:
                    print(f"  {t['dim']}No active mission to answer into.{RST}")
            elif _sub == "board" and not args_str.lower().startswith("board "):
                # bare "/mission board" shows the active mission's shared board
                if _am:
                    print(f"\n{mission_board_read()}")
                    print(f"\n  {t['dim']}File: {mission_board_path(_am.id)} | Goals: {mission_goals_path(_am.id)}{RST}")
                    print(f"  {t['dim']}Agents append with: /board <text>  — expires at mission completion.{RST}")
                else:
                    print(f"  {t['dim']}No active mission. Start one: /mission <goal>{RST}")
            elif _sub == "interject" and len(_mparts) > 1:
                if _am:
                    _am.notes.append(f"user: {' '.join(_mparts[1:])[:300]}")
                    _mission_autosave(_am)
                    print(f"  {t['bright']}+ Note added — it reaches the next dispatched shards.{RST}")
                else:
                    print(f"  {t['dim']}No active mission to interject into.{RST}")
            elif _sub == "wait":
                if _am:
                    print(f"  {t['dim']}Blocking until mission {_am.id} completes...{RST}")
                    while _am.state == "active":
                        if _am.paused and not _am.any_running():
                            # A paused mission with idle shards would otherwise
                            # wedge the REPL forever with no way to type /resume.
                            print(f"  {t['warn']}Mission is paused with no running shards — /mission resume to continue.{RST}")
                            break
                        if not _am.any_running() and not _am.next_ready() and any(
                                x.state == "uncertain" for x in _am.todos.values()):
                            # Uncertain steps block completion by design —
                            # waiting forever would wedge the REPL with no hint.
                            print(f"  {t['warn']}Mission has UNCERTAIN steps (? in /mission status) "
                                  f"needing inspection — /mission requeue <id> confirm, or they stay parked.{RST}")
                            break
                        time.sleep(0.5)
                    if _am.state == "complete":
                        print(_am.render())
                else:
                    print(f"  {t['dim']}No active mission to wait for.{RST}")
            else:
                if _am:
                    print(f"  {t['warn']}Mission already active — /mission status first.{RST}")
                else:
                    mission_take(args_str)
            print()
            continue

        if cmd == 'autosave':
            if args_str:
                try:
                    val = int(args_str)
                    if val >= 10:
                        Config.AUTO_SAVE_INTERVAL = val
                        Config.save_config()
                        print(f"  {t['bright']}+ Auto-save interval set to: {val}s{RST}")
                    else:
                        print(f"  {t['dim']}Must be >= 10 seconds{RST}")
                except ValueError:
                    print(f"  {t['dim']}Usage: autosave <seconds>{RST}")
            else:
                print(f"  Auto-save: {t['bright']}every {Config.AUTO_SAVE_INTERVAL}s{RST}")
            print()
            continue

        if cmd == 'rootpass':
            if args_str:
                Config.ROOT_PASS = args_str
                Config.save_config()
                print(f"  {t['bright']}+ Root password stored.{RST}")
                print(f"  {t['dim']}  The AI can just run su/sudo directly — the password is fed automatically.{RST}")
            else:
                has = bool(Config.ROOT_PASS)
                print(f"  Root password: {t['bright']}{'<set>' if has else '<not set>'}{RST}")
                print("  Usage: rootpass <password>")
            print()
            continue

        if cmd == 'agentname':
            if args_str:
                Config.AGENT_NAME = args_str.strip()
                Config.save_config()
                print(f"  {t['bright']}+ Agent name set to: {Config.AGENT_NAME}{RST}")
            else:
                print(f"  Agent name: {t['bright']}{Config.AGENT_NAME}{RST}")
                print("  Usage: agentname <name>")
            print()
            continue

        if cmd == 'soul':
            parts = args_str.split(None, 1)
            subcmd = parts[0].lower() if parts else ""
            subarg = parts[1] if len(parts) > 1 else ""
            if subcmd == 'show' or not subcmd:
                content = read_soul()
                print(f"\n {t['bright']}Soul (persistent rules){RST}")
                print(f" {t['dim']}{'─' * 60}{RST}")
                if content:
                    print(f" {content}")
                else:
                    print(f" {t['dim']}(empty){RST}")
                print(f" {t['dim']}{'─' * 60}{RST}")
                print(f" {t['dim']}File: {SOUL_FILE}{RST}")
            elif subcmd == 'set':
                if subarg:
                    write_soul(subarg)
                    print(f"  {t['bright']}+ Soul updated.{RST}")
                else:
                    print("  Usage: soul set <rules text>")
            elif subcmd == 'append':
                if subarg:
                    existing = read_soul()
                    write_soul(existing + ("\n" if existing else "") + subarg)
                    print(f"  {t['bright']}+ Soul appended.{RST}")
                else:
                    print("  Usage: soul append <rules text>")
            elif subcmd == 'clear':
                write_soul("")
                print(f"  {t['bright']}+ Soul cleared.{RST}")
            elif subcmd == 'edit':
                import tempfile, subprocess
                content = read_soul()
                editor = os.environ.get('EDITOR', 'nano')
                with tempfile.NamedTemporaryFile(mode='w', suffix='.md', delete=False, encoding='utf-8') as f:
                    f.write(content)
                    tmppath = f.name
                try:
                    subprocess.run([editor, tmppath], check=True)
                    with open(tmppath, 'r', encoding='utf-8') as f:
                        new_content = f.read().strip()
                    if new_content != content:
                        write_soul(new_content)
                        print(f"  {t['bright']}+ Soul updated.{RST}")
                    else:
                        print(f"  {t['dim']}(no changes){RST}")
                except Exception as e:
                    print(f"  {t['err']}Edit failed: {e}{RST}")
                finally:
                    try:
                        os.unlink(tmppath)
                    except Exception:
                        pass
            else:
                print("  Usage: soul [show|set <text>|append <text>|clear|edit]")
            print()
            # Rebuild history system prompt to include soul changes
            if history:
                history[0] = {"role": "system", "content": SYSTEM_PROMPT + "\n" + build_context()}
            continue

        # ── Promptshard command ──
        if cmd == 'shard':
            parts = args_str.split(None, 1)
            subcmd = parts[0].lower() if parts else ""
            subarg = parts[1] if len(parts) > 1 else ""
            t = T()

            if subcmd == 'show' or not subcmd:
                shard = read_promptshard()
                lines = []
                for k in ('id', 'objective', 'agent', 'model_capabilities',
                          'tools', 'skills', 'status', 'parent'):
                    v = shard.get(k, '')
                    lines.append(f"  {t['bright']}{k}:{RST} {v}")
                if shard.get('prompt'):
                    lines.append(f"  {t['bright']}prompt:{RST}")
                    for pl in shard['prompt'].split('\n'):
                        lines.append(f"    {pl}")
                box("PROMPTSHARD", "\n".join(lines), "accent")
                print()

            elif subcmd == 'deploy':
                shard = read_promptshard()
                if shard.get('status') == 'completed':
                    print(f"  {t['warn']}Promptshard already completed. Use /shard reset to redeploy.{RST}\n")
                    continue
                sa = shard_spawn_agent(shard)
                if sa:
                    print(f"  {t['ok']}+ Deployed promptshard as {sa.id}{RST}")
                    print(f"  {t['dim']}  Objective: {shard.get('objective', '')[:60]}{RST}")
                    print(f"  {t['dim']}  Use /collect {sa.id} when complete.{RST}\n")
                else:
                    print(f"  {t['err']}Failed to deploy promptshard.{RST}\n")

            elif subcmd == 'complete':
                shard = read_promptshard()
                shard_mark_complete(shard.get('id', 'root'), subarg)
                print(f"  {t['ok']}+ Promptshard marked complete.{RST}\n")

            elif subcmd == 'reset':
                shard = read_promptshard()
                shard['status'] = 'active'
                write_promptshard(shard)
                print(f"  {t['ok']}+ Promptshard reset to active.{RST}\n")

            elif subcmd == 'set':
                if ':' in subarg:
                    kv = subarg.split(':', 1)
                    key = kv[0].strip().lower()
                    val = kv[1].strip()
                    shard = read_promptshard()
                    if key in ('id', 'objective', 'agent', 'model_capabilities',
                              'tools', 'skills', 'environment', 'prompt',
                              'secrets_requested', 'status', 'parent'):
                        shard[key] = val
                        write_promptshard(shard)
                        print(f"  {t['ok']}+ Shard {key} updated.{RST}\n")
                    else:
                        print(f"  {t['err']}Unknown field: {key}{RST}\n")
                else:
                    print("  Usage: /shard set <field>:<value>\n")

            elif subcmd == 'secrets':
                vault = _secrets_load()
                if subarg:
                    kv = subarg.split(':', 1)
                    if len(kv) == 2:
                        vault[kv[0]] = kv[1]
                        _secrets_save(vault)
                        _quantum.put(f"secret:{kv[0]}", kv[1])
                        print(f"  {t['ok']}+ Secret stored: {kv[0]}{RST}\n")
                    else:
                        print(f"  {t['dim']}Usage: /shard secrets <name>:<value>{RST}\n")
                else:
                    if vault:
                        box("SECRETS VAULT", "\n".join(f"  {k}: {'*' * len(v)}" for k, v in vault.items()), "warn")
                    else:
                        print(f"  {t['dim']}No secrets stored.{RST}")
                    print()

            else:
                print("  Usage: /shard [show|deploy|complete|reset|set|secrets]")
                print("    show      - display current promptshard")
                print("    deploy    - spawn subagent from promptshard")
                print("    complete  - mark promptshard as done")
                print("    reset     - reset to active")
                print("    set k:v   - update a field")
                print("    secrets   - manage secrets vault")
                print()
            continue

        # ── Automation command ──
        if cmd == 'auto':
            t = T()
            parts = args_str.split(None, 1)
            subcmd = parts[0].lower() if parts and parts[0] else ""
            subargs = parts[1] if len(parts) > 1 else ""

            if subcmd == 'list' or (not subcmd and not args_str):
                all_autos = automation_list()
                if not all_autos:
                    print(f"  {t['dim']}No automations.{RST}\n")
                    continue
                print(f"\n {t['bright']}AUTOMATIONS{RST}")
                print(f" {t['dim']}{'─'*66}{RST}")
                for a in all_autos:
                    sid = a['id'][:30]
                    desc = a.get('description', '(no desc)')[:40]
                    st = a.get('status', 'unknown')
                    nxt = a.get('next_run')
                    nxt_str = datetime.fromtimestamp(nxt).strftime('%m/%d %H:%M') if nxt else '-'
                    runs = a.get('run_count', 0)
                    st_color = t['ok'] if st == 'active' else (t['warn'] if st == 'paused' else t['dim'])
                    print(f" {t['primary']}{desc}{RST}")
                    print(f"   {t['dim']}{sid}  |  {st_color}{st}{RST}  |  next: {nxt_str}  |  runs: {runs}{RST}")
                print(f" {t['dim']}{'─'*66}{RST}")
                print(f" {t['dim']}Total: {len(all_autos)} automations{RST}\n")
                continue

            if subcmd == 'show':
                auto = automation_load(subargs) if subargs else None
                if not auto:
                    print(f"  {t['err']}Automation not found: {subargs}{RST}\n")
                    continue
                print(f"\n {t['bright']}AUTOMATION DETAIL{RST}")
                print(f" {t['dim']}ID:          {auto['id']}{RST}")
                print(f" {t['primary']}Description: {auto.get('description', '')}{RST}")
                print(f" Task:       {auto.get('task', '')[:80]}")
                print(f" Type:       {auto.get('type', '')}")
                print(f" Status:     {auto.get('status', '')}")
                if auto.get('interval_minutes'):
                    print(f" Interval:   {auto['interval_minutes']} min")
                if auto.get('next_run'):
                    print(f" Next run:   {datetime.fromtimestamp(auto['next_run']).strftime('%Y-%m-%d %H:%M:%S')}")
                if auto.get('last_run'):
                    print(f" Last run:   {datetime.fromtimestamp(auto['last_run']).strftime('%Y-%m-%d %H:%M:%S')}")
                if auto.get('last_success') is not None:
                    print(f" Success:    {auto['last_success']}")
                if auto.get('last_result'):
                    print(f" Result:     {auto['last_result'][:200]}")
                print(f" Runs:       {auto.get('run_count', 0)}")
                print()
                continue

            if subcmd == 'delete':
                if automation_delete(subargs):
                    print(f"  {t['ok']}Automation deleted: {subargs}{RST}\n")
                else:
                    print(f"  {t['err']}Not found: {subargs}{RST}\n")
                continue

            if subcmd == 'pause':
                auto = automation_load(subargs) if subargs else None
                if not auto:
                    print(f"  {t['err']}Automation not found: {subargs}{RST}\n")
                    continue
                auto['status'] = 'paused'
                automation_save(auto)
                print(f"  {t['warn']}Automation paused: {auto.get('description', subargs)}{RST}\n")
                continue

            if subcmd == 'resume':
                auto = automation_load(subargs) if subargs else None
                if not auto:
                    print(f"  {t['err']}Automation not found: {subargs}{RST}\n")
                    continue
                auto['status'] = 'active'
                if auto['type'] == 'oneshot' and auto.get('last_run'):
                    auto['next_run'] = None
                elif auto['type'] == 'scheduled' and auto.get('interval_minutes'):
                    last = auto.get('last_run') or time.time()
                    auto['next_run'] = last + auto['interval_minutes'] * 60
                automation_save(auto)
                print(f"  {t['ok']}Automation resumed: {auto.get('description', subargs)}{RST}\n")
                continue

            if subcmd in ('run', 'execute'):
                auto = automation_load(subargs) if subargs else None
                if not auto:
                    print(f"  {t['err']}Automation not found: {subargs}{RST}\n")
                    continue
                print(f"  {t['bright']}+ Running automation: {auto.get('description', subargs)}{RST}")
                threading.Thread(target=automation_execute, args=(subargs,), daemon=True).start()
                continue

            # If no subcommand matched, treat as natural language creation
            if args_str:
                print(f"  {t['dim']}Parsing automation from natural language...{RST}")
                auto = automation_create_from_nl(args_str)
                if auto:
                    nxt_str = ""
                    if auto.get('next_run'):
                        nxt_str = f" next run: {datetime.fromtimestamp(auto['next_run']).strftime('%Y-%m-%d %H:%M:%S')}"
                    print(f"  {t['ok']}Automation created: {auto.get('description', '')}{RST}")
                    print(f"    {t['dim']}Type: {auto['type']}  |  ID: {auto['id']}{nxt_str}{RST}\n")
                else:
                    print(f"  {t['err']}Failed to parse automation. Try being more specific.{RST}\n")
            else:
                print("  Usage: /auto <describe what to automate>")
                print("         /auto list")
                print("         /auto show <id>")
                print("         /auto delete <id>")
                print("         /auto pause|resume <id>")
                print("         /auto run <id>")
                print("  Examples:")
                print("    /auto check my email every morning")
                print("    /auto write a CNN report in 3 days")
            continue

        if cmd in ('image', 'img'):
            img_content = cmd_image(args_str)
            if img_content:
                history.append({"role": "user", "content": img_content})
                # The multimodal message already carries this turn's input;
                # the default-interaction append below must skip it THIS
                # iteration only (see the guard at Default AI interaction).
                _appended_this_turn = True
            else:
                print()
                continue
            # fall through to AI interaction

        if cmd == 'temperature':
            if args_str:
                try:
                    val = float(args_str)
                    if 0.0 <= val <= 2.0:
                        Config.TEMPERATURE = val
                        Config.save_config()
                        print(f"  {t['bright']}+ Temperature set to: {val}{RST}")
                    else:
                        print(f"  {t['dim']}Temperature must be between 0.0 and 2.0{RST}")
                except ValueError:
                    print(f"  {t['dim']}Usage: temperature <0.0-2.0>{RST}")
            else:
                print(f"  Temperature: {t['bright']}{Config.TEMPERATURE}{RST}")
                print(f"  {t['dim']}Usage: temperature <0.0-2.0>{RST}")
            print()
            continue

        if cmd == 'timeout':
            if args_str:
                try:
                    val = int(args_str)
                    if val >= 1:
                        Config.CMD_TIMEOUT = val
                        Config.save_config()
                        print(f"  {t['bright']}+ Command timeout set to: {val}s{RST}")
                    else:
                        print(f"  {t['dim']}Timeout must be >= 1 second{RST}")
                except ValueError:
                    print(f"  {t['dim']}Usage: timeout <seconds>{RST}")
            else:
                print(f"  Command timeout: {t['bright']}{Config.CMD_TIMEOUT}s{RST}")
                print(f"  {t['dim']}Usage: timeout <seconds>{RST}")
            print()
            continue

        if cmd == 'aitimeout':
            parts_a = args_str.split()
            if parts_a and parts_a[0].lower() in ('first', 'firsttoken', 'first-token'):
                # First-token watchdog for streaming responses: seconds a
                # stream may stay silent BEFORE its first line before the
                # request aborts as a network error (retry/swarm failover
                # then engage). 0 disables.
                if len(parts_a) > 1:
                    try:
                        val = int(parts_a[1])
                        if val == 0 or val >= 30:
                            Config.SSE_FIRST_TOKEN_TIMEOUT = val
                            Config.save_config()
                            if val:
                                print(f"  {t['bright']}+ First-token timeout set to: {val}s{RST}")
                            else:
                                print(f"  {t['bright']}+ First-token watchdog disabled{RST}")
                        else:
                            print(f"  {t['dim']}Must be 0 (off) or >= 30 seconds{RST}")
                    except ValueError:
                        print(f"  {t['dim']}Usage: aitimeout first <seconds|0>{RST}")
                else:
                    _v = Config.SSE_FIRST_TOKEN_TIMEOUT
                    print(f"  First-token timeout: {t['bright']}{_v}s{RST}" if _v
                          else f"  First-token timeout: {t['bright']}disabled{RST}")
                    print(f"  {t['dim']}How long a stream may stay silent before its first token.{RST}")
                    print(f"  {t['dim']}Big prompt evals can take minutes; 0 disables the watchdog.{RST}")
                print()
                continue
            if parts_a and parts_a[0].lower() in ('sub', 'subagents', 'subagent'):
                # Per-request timeout for /spawn & /delegate model calls.
                # Flex-tier subagent models automatically inherit the main
                # AI_TIMEOUT (they queue for minutes); this sets the floor
                # for fast-tier subagents.
                if len(parts_a) > 1:
                    try:
                        val = int(parts_a[1])
                        if val >= 30:
                            Config.SUBAGENT_AI_TIMEOUT = val
                            Config.save_config()
                            print(f"  {t['bright']}+ Subagent AI timeout set to: {val}s{RST}")
                        else:
                            print(f"  {t['dim']}Must be >= 30 seconds{RST}")
                    except ValueError:
                        print(f"  {t['dim']}Usage: aitimeout sub <seconds>{RST}")
                else:
                    print(f"  Subagent AI timeout: {t['bright']}{Config.SUBAGENT_AI_TIMEOUT}s{RST} "
                          f"(flex-tier subagent models use {Config.AI_TIMEOUT}s)")
                print()
                continue
            if args_str:
                try:
                    val = int(args_str)
                    if val >= 60:
                        Config.AI_TIMEOUT = val
                        Config.save_config()
                        print(f"  {t['bright']}+ AI request timeout set to: {val}s{RST}")
                    else:
                        print(f"  {t['dim']}Must be >= 60 seconds (flex models queue for a long time){RST}")
                except ValueError:
                    print(f"  {t['dim']}Usage: aitimeout <seconds>{RST}")
            else:
                print(f"  AI request timeout: {t['bright']}{Config.AI_TIMEOUT}s{RST}")
                print(f"  {t['dim']}How long to wait for a model response before giving up.{RST}")
                print(f"  {t['dim']}Raise it for flex/priority-tier models that queue (default 3600s).{RST}")
                print(f"  {t['dim']}First-token watchdog: aitimeout first <seconds|0> (default 600s){RST}")
                print(f"  {t['dim']}Subagent calls: aitimeout sub <seconds> (flex subagents inherit the main timeout){RST}")
            print()
            continue

        if cmd in ('verify-ssl', 'ssl'):
            if args_str:
                val = args_str.strip().lower()
                if val in ('on', 'true', '1', 'yes'):
                    Config.VERIFY_SSL = True
                    Config.save_config()
                    print(f"  {t['bright']}+ HTTPS certificate verification: ON{RST}")
                elif val in ('off', 'false', '0', 'no'):
                    Config.VERIFY_SSL = False
                    Config.save_config()
                    print(f"  {t['warn']}+ HTTPS certificate verification: OFF (self-signed/internal APIs allowed){RST}")
                else:
                    print(f"  {t['dim']}Usage: /verify-ssl on|off{RST}")
            else:
                status = t['bright'] + 'ON' if Config.VERIFY_SSL else t['warn'] + 'OFF'
                print(f"  HTTPS certificate verification: {status}{RST}")
                print(f"  {t['dim']}Usage: /verify-ssl on|off — also PRISM32_VERIFY_SSL=0 env var{RST}")
            print()
            continue

        if cmd in ('prompt_caching', 'caching', 'cache'):
            # /prompt_caching on|off — toggle provider prompt caching
            # (Anthropic cache_control, OpenAI auto-cache, DeepSeek cache hits)
            if args_str:
                val = args_str.strip().lower()
                if val in ('on', 'true', '1', 'yes'):
                    Config.PROMPT_CACHING = True
                    Config.save_config()
                    print(f"  {t['bright']}+ Prompt caching: ON{RST}")
                elif val in ('off', 'false', '0', 'no'):
                    Config.PROMPT_CACHING = False
                    Config.save_config()
                    print(f"  {t['warn']}+ Prompt caching: OFF{RST}")
                else:
                    print(f"  {t['dim']}Usage: /prompt_caching on|off{RST}")
            else:
                mode = _resolve_cache_support() or "none"
                state = t['bright'] + 'ON' if Config.PROMPT_CACHING else t['warn'] + 'OFF'
                print(f"  Prompt caching: {state}{RST}")
                print(f"  {t['dim']}Provider cache mode: {mode}{RST}")
                if _SESSION_CACHE_HIT_TOKENS > 0:
                    print(f"  {t['dim']}Saved ${_SESSION_CACHE_SAVINGS:.4f}{RST}")
                print(f"  {t['dim']}Usage: /prompt_caching on|off{RST}")
            print()
            continue

        if cmd in ('maxhistory', 'history-limit'):
            if args_str:
                try:
                    val = int(args_str)
                    if val >= 1:
                        Config.MAX_HISTORY = val
                        Config.save_config()
                        print(f"  {t['bright']}+ History limit set to: {val}{RST}")
                    else:
                        print(f"  {t['dim']}Must be >= 1{RST}")
                except ValueError:
                    print(f"  {t['dim']}Usage: maxhistory <count>{RST}")
            else:
                print(f"  History limit: {t['bright']}{Config.MAX_HISTORY}{RST}")
            print()
            continue

        if cmd == 'wait':
            # Operator-side mirror of the agent /wait: block until
            # subagents/background jobs finish (default: indefinitely). Escape during
            # the wait is handled by the cancel check inside _wait_for_work.
            _wait_result = _wait_for_work(args_str)
            print(_wait_result)
            if _wait_result.startswith("[CANCELLED]"):
                # Escape during an OPERATOR-typed wait set the sticky cancel
                # flag; nothing in this path cleared it, so the user's NEXT
                # chat message died instantly with "STOPPED" (render-drive
                # finding 2026-11-24).
                clear_agent_cancel()
            print()
            continue

        if cmd == 'interject':
            # Operator-side steering of a running subagent (same as the
            # agent-side command — the captain can steer its swarm).
            print(_interject_subagent(args_str))
            print()
            continue

        if cmd in ('pause', 'unpause'):
            # Ctrl+P equivalents — scriptable and available at the prompt
            # (readline owns Ctrl+P there). /unpause (not /resume — that is
            # session-resume).
            want_pause = (cmd == 'pause')
            if want_pause:
                request_agent_pause()
                print(f"  {t['warn']}SWARM PAUSED — running commands finish; no new agent steps start.{RST}")
                print(f"  {t['dim']}Processes are untouched. Type a message to talk to the captain agent, "
                      f"/interject <id> <msg> to steer a subagent, or /unpause (Ctrl+P) to continue.{RST}")
            else:
                clear_agent_pause()
                print(f"  {t['ok'] if 'ok' in t else t['bright']}SWARM RESUMED — agents continue from where they paused.{RST}")
            print()
            continue

        if cmd == 'compact':
            # Manual context compaction: squeeze old tool turns, then
            # summarize down to half the window (the automatic path only
            # fires at 75% and only to the full budget).
            before_msgs = len(history)
            _before, _after = compact_history(history)
            box("SESSION COMPACTED",
                f"Context: {_before}% → {_after}%\n"
                f"Messages: {before_msgs} → {len(history)}", "accent")
            save_current_session(history, cmd_log)
            print()
            continue

        if cmd in ('bg', 'background'):
            # Operator-side /bg: start a background job, or list them bare.
            if args_str.strip():
                # Parse --timeout N like the agent /bg does (bugsweep
                # Class F): the operator path used to pass the flag
                # straight to the shell as part of the command.
                _bg_cmd = args_str.strip()
                _bg_timeout = None
                _m = re.search(r'\s+--timeout\s+(\d+)\s*$', _bg_cmd)
                if _m:
                    _bg_timeout = max(1, int(_m.group(1)))
                    _bg_cmd = _bg_cmd[:_m.start()].rstrip()
                job = BackgroundJob(_bg_cmd, timeout=_bg_timeout)
                job.start()
                t = T()
                print(f"  {t['warn']}╭─ BG JOB [{job.id}] STARTED ──────────────{RST}")
                print(f"  {t['warn']}│{RST}  {t['bright']}Cmd:{RST} {job.cmd[:100]}")
                print(f"  {t['warn']}╰{'─' * 50}{RST}")
                print(f"  {t['dim']}Result is pushed to the agent when it finishes; /wait {job.id} to block.{RST}")
                print(f"  {t['dim']}Structured view: /ops list | /ops status {job.id} | /ops output {job.id} | /ops cancel {job.id}{RST}")
            else:
                with _bg_lock:
                    if not _BG_JOBS:
                        print("  No background jobs. Start one with: bg <command>")
                    else:
                        for jid, job in list(_BG_JOBS.items()):
                            print(f"  {job.status_str()}")
            print()
            continue

        if cmd == 'ops':
            # /ops — async operation records over the /bg store.
            print(_ops_cmd_impl(args_str))
            print()
            continue

        if cmd == 'shell':
            # /shell persistent on|off — one long-lived shell so cd,
            # exports, env vars and background daemons persist across
            # the agent's execute blocks (terminal parity).
            _sh_args = (args_str or "").strip()
            _sh_parts = _sh_args.split(None, 1)
            _sh_sub = _sh_parts[0].lower() if _sh_parts else ""
            if _sh_sub == "persistent" and len(_sh_parts) > 1:
                _want = _sh_parts[1].strip().lower()
                if _want in ("on", "true", "1", "yes"):
                    _pshell_set_mode(True)
                    print(f"  {t['bright']}+ Persistent shell ENABLED.{RST}")
                    print(f"  {t['dim']}Execute blocks now share one shell: cd, exports, env vars and")
                    print(f"  {t['dim']}background daemons persist across blocks. {_pshell_status()}{RST}")
                elif _want in ("off", "false", "0", "no"):
                    _pshell_set_mode(False)
                    print(f"  {t['bright']}+ Persistent shell DISABLED — execute blocks use the "
                          f"normal one-command-per-Popen path.{RST}")
                else:
                    print("  Usage: shell persistent on|off")
            elif _sh_sub == "persistent" or not _sh_args:
                print(f"  {_pshell_status()}")
            else:
                print("  Usage: /shell persistent [on|off]")
            print()
            continue

        if cmd == 'cwd':
            # /cwd [get] | /cwd set <path> — the agent's working directory.
            print(_cwd_cmd_impl(args_str))
            if args_str.strip().lower().startswith("set"):
                save_current_session(history, cmd_log)
            print()
            continue

        if cmd == 'file':
            # /file read|write|exists|isdir — structured file commands.
            print(_file_cmd_impl(args_str))
            print()
            continue

        if cmd in ('maxtokens', 'max-tokens'):
            if args_str:
                try:
                    val = int(args_str)
                    if val >= 10000:
                        Config.MAX_CONTEXT_TOKENS = val
                        Config.MAX_RESPONSE_TOKENS = val // 2
                        Config.save_config()
                        print(f"  {t['bright']}+ Max tokens set to: {val}{RST}")
                    else:
                        print(f"  {t['dim']}Must be >= 10000{RST}")
                except ValueError:
                    print(f"  {t['dim']}Usage: maxtokens <tokens>{RST}")
            else:
                ctx = Config.resolve_context_window()
                print(f"  Model:        {t['bright']}{Config.MODEL}{RST}")
                print(f"  Context win:  {t['bright']}{ctx}{RST}")
                print(f"  Max response: {t['bright']}{Config.MAX_RESPONSE_TOKENS}{RST}")
                print(f"  Override:     {t['bright']}{Config.MAX_CONTEXT_TOKENS}{RST}")
            print()
            continue

        if cmd in ('maxsteps', 'max-steps'):
            parts = args_str.split()
            if parts and parts[0].lower() in ('mission', 'missions', 'shard', 'shards'):
                # Per-todo mission shard budget (default 25). The old
                # hardcoded ceiling marked 40-step device shards failed.
                if len(parts) > 1:
                    try:
                        val = int(parts[1])
                        if val >= 1:
                            Config.MISSION_MAX_STEPS = val
                            Config.save_config()
                            print(f"  {t['bright']}+ Mission shard max steps set to: {val}{RST}")
                        else:
                            print(f"  {t['dim']}Must be >= 1{RST}")
                    except ValueError:
                        print(f"  {t['dim']}Usage: maxsteps mission <count>{RST}")
                else:
                    box("MAX STEPS", "\n".join([
                        f"Mission shard max steps: {t['bright']}{Config.MISSION_MAX_STEPS}{RST}",
                        f"{t['dim']}Set: maxsteps mission <count>{RST}",
                    ]), "primary")
                print()
                continue
            if parts and parts[0].lower() in ('sub', 'subagents', 'subagent'):
                if len(parts) > 1:
                    try:
                        val = int(parts[1])
                        if val >= 1:
                            Config.SUBAGENT_MAX_STEPS = val
                            Config.save_config()
                            print(f"  {t['bright']}+ Subagent max steps set to: {val}{RST}")
                        else:
                            print(f"  {t['dim']}Must be >= 1{RST}")
                    except ValueError:
                        print(f"  {t['dim']}Usage: maxsteps sub <count>{RST}")
                else:
                    box("MAX STEPS", "\n".join([
                        f"Subagent max steps: {t['bright']}{Config.SUBAGENT_MAX_STEPS}{RST}",
                        f"{t['dim']}Set: maxsteps sub <count>{RST}",
                    ]), "primary")
                print()
                continue
            if args_str:
                try:
                    val = int(args_str)
                    if val >= 1:
                        Config.GOAL_MAX_STEPS = val
                        Config.save_config()
                        print(f"  {t['bright']}+ Goal max steps set to: {val}{RST}")
                    else:
                        print(f"  {t['dim']}Must be >= 1{RST}")
                except ValueError:
                    print(f"  {t['dim']}Usage: maxsteps <count>{RST}")
            else:
                box("MAX STEPS", "\n".join([
                    f"Goal max steps:      {t['bright']}{Config.GOAL_MAX_STEPS}{RST}",
                    f"Subagent max steps:  {t['bright']}{Config.SUBAGENT_MAX_STEPS}{RST}",
                    f"{t['dim']}Set: maxsteps <n>  |  maxsteps sub <n>  |  maxsteps mission <n>{RST}",
                ]), "primary")
            print()
            continue

        if cmd == 'thinking':
            if args_str:
                val = args_str.strip().lower()
                if val in ("", "off", "none"):
                    Config.THINKING_EFFORT = ""
                    Config.save_config()
                    print(f"  {t['bright']}+ Thinking effort: off{RST}")
                elif val in ("low", "medium", "high"):
                    Config.THINKING_EFFORT = val
                    Config.save_config()
                    print(f"  {t['bright']}+ Thinking effort: {val}{RST}")
                else:
                    print(f"  {t['dim']}Usage: thinking <off|low|medium|high>{RST}")
            else:
                current = Config.THINKING_EFFORT if Config.THINKING_EFFORT else "off"
                print(f"  Thinking effort: {t['bright']}{current}{RST}")
                print(f"  {t['dim']}Options: off, low, medium, high{RST}")
            print()
            continue

        if cmd == 'usage':
            if not Config.API_KEY:
                print(f"  {t['warn']}No API key set. Usage tracking requires a provider API key.{RST}")
                print(f"  Set via: {t['bright']}/provider key <key>{RST}")
            elif "openrouter" not in Config.API_BASE.lower():
                print(f"  {t['dim']}Usage tracking is currently only available for OpenRouter.{RST}")
            else:
                try:
                    req = urllib.request.Request(
                        f"{Config.API_BASE.rstrip('/')}/auth/key",
                        headers=build_headers(),
                    )
                    with urlopen_with_ssl(req, timeout=10) as resp:
                        d = json.loads(resp.read().decode()).get("data", {})
                    limit = d.get("limit", 0)
                    remaining = d.get("limit_remaining", 0)
                    used = d.get("usage", 0)
                    daily = d.get("usage_daily", 0)
                    weekly = d.get("usage_weekly", 0)
                    monthly = d.get("usage_monthly", 0)
                    reset = d.get("limit_reset", "unknown")
                    free = d.get("is_free_tier", False)
                    lines = [
                        f"  Limit:     {t['bright']}${limit:.2f}{RST} /{reset}",
                        f"  Used:      {t['warn']}${used:.4f}{RST}",
                        f"  Remaining: {t['bright']}${remaining:.4f}{RST}",
                        f"  Today:     ${daily:.4f}",
                        f"  This week: ${weekly:.4f}",
                        f"  This month: ${monthly:.4f}",
                        f"  Free tier: {'Yes' if free else 'No'}",
                    ]
                    box("OPENROUTER USAGE", "\n".join(lines), "accent")
                except urllib.error.HTTPError as e:
                    body = e.read().decode()[:200]
                    print(f"  {t['err']}Failed to fetch usage: HTTP {e.code}{RST}")
                    print(f"  {t['dim']}{body}{RST}")
                except Exception as e:
                    print(f"  {t['err']}Failed to fetch usage: {e}{RST}")
            print()
            continue

        if cmd == 'cost':
            in_t = _SESSION_INPUT_TOKENS
            out_t = _SESSION_OUTPUT_TOKENS
            total_t = in_t + out_t
            in_rate, out_rate = _get_model_pricing()
            in_cost = in_t / 1000.0 * in_rate
            out_cost = out_t / 1000.0 * out_rate
            lines = [
                f"  Model:        {t['bright']}{Config.MODEL}{RST}",
                f"  API:          {t['dim']}{Config.API_BASE}{RST}",
                f"  Input tokens:  {t['primary']}{in_t:,}{RST}  ({in_rate:.4f}/1K = ${in_cost:.4f})",
                f"  Output tokens: {t['primary']}{out_t:,}{RST}  ({out_rate:.4f}/1K = ${out_cost:.4f})",
                f"  Total tokens:  {t['bright']}{total_t:,}{RST}",
                f"  Session cost:  {t['warn']}${_SESSION_COST:.4f}{RST}",
            ]
            cache_mode = _resolve_cache_support()
            if cache_mode:
                label = {"anthropic": "Anthropic cache_control",
                         "openai_auto": "OpenAI auto-cache",
                         "deepseek_auto": "DeepSeek auto-cache"}.get(cache_mode, cache_mode)
                lines.append(f"  Cache mode:   {t['dim']}{label}{' (on)' if Config.PROMPT_CACHING else ' (off)'}{RST}")
            if _SESSION_CACHE_SAVINGS > 0:
                lines.append(f"  Saved:        {t['ok']}${_SESSION_CACHE_SAVINGS:.4f}{RST}")
            if in_rate == 0 and out_rate == 0:
                lines.append(f"  {t['dim']}(local/free model — no cost){RST}")
            box("SESSION COST", "\n".join(lines), "accent")
            print()
            continue

        if cmd == 'update':
            project_dir = args_str.strip() if args_str else ""
            Config.save_config()
            save_current_session(history, cmd_log)
            _ok = _do_git_update(project_dir if project_dir else None)
            if _ok:
                release_footer_for_output()
                _hot_reload()
            Config.load_config()
            print()
            continue

        if cmd == 'memctx':
            if args_str:
                try:
                    val = int(args_str)
                    Config.MAX_MEMORY_CTX = max(0, val)
                    Config.save_config()
                    print(f"  + Memory context limit: {Config.MAX_MEMORY_CTX} chars")
                except ValueError:
                    print("  Usage: memctx <chars (0=disable)>")
            else:
                print(f"  Memory context: {Config.MAX_MEMORY_CTX} chars")
            print()
            continue

        if cmd == 'memory':
            cmd_memory(args_str)
            print()
            if history:
                history[0] = {"role": "system", "content": SYSTEM_PROMPT + "\n" + build_context()}
            continue

        if cmd == 'harness':
            cmd_harness(args_str, history, cmd_log)
            print()
            if history:
                history[0] = {"role": "system", "content": SYSTEM_PROMPT + "\n" + build_context()}
            continue

        if cmd == 'evolve':
            cmd_evolve(args_str, history, cmd_log)
            print()
            continue

        if cmd == 'extend':
            cmd_extend(args_str, history, cmd_log)
            print()
            continue

        # ── Subagent commands ──
        if cmd == 'delegate':
            if args_str:
                task, provider = _split_task_provider(args_str)
                sa = SubAgent(task, provider=provider)
                # Cancelable run: Escape stops waiting, Ctrl-P pauses the
                # swarm, typing reaches the captain (run_cancelable_blocking
                # drives the interjection reader on the main thread).
                _ev = threading.Event()
                _res = run_cancelable_blocking(lambda: sa.run(cancel_event=_ev), message=f"subagent {sa.id}", cancel_event=_ev)
                if _res == AGENT_CANCELLED_RESPONSE:
                    history.append({"role": "user",
                        "content": f"[Subagent {sa.id} cancelled by operator]\nPartial result: {(sa.result or '')[:800]}"})
                    box("STOPPED", f"Subagent {sa.id} cancelled by Escape", "warn")
                    # Same sticky-cancel bug as the operator /wait path: the
                    # next chat message would die instantly otherwise.
                    clear_agent_cancel()
                    continue
                _quantum.put(f"subagent_{sa.id}_result", sa.result)
                if sa.result:
                    ltm_store(sa.result, source=f"subagent_{sa.id}", summary=f"Subagent result: {sa.task[:80]}", tags=["subagent", "auto"])
                history.append({"role": "user",
                    "content": f"[Subagent {sa.id} completed]\nTask: {args_str}\nResult: {(sa.result or '')[:2000]}"})
            else:
                print("  Usage: /delegate <task description>")
            continue

        if cmd == 'spawn':
            if args_str:
                task, provider = _split_task_provider(args_str)
                sa = SubAgent(task, provider=provider)
                sa.run_async(quiet=True)  # banner printed below, once
                t = T()
                print(f"  {t['warn']}╭─ SPAWNED [{sa.id}] ASYNC ─────────────────{RST}")
                print(f"  {t['warn']}│{RST}  {t['bright']}Task:{RST} {task[:80]}")
                prov_info = f"  {t['dim']}Provider:{RST} {provider}" if provider else ""
                model_str = sa.model or Config.MODEL
                print(f"  {t['warn']}│{RST}  {t['dim']}Model:{RST} {model_str[:40]}{prov_info}")
                print(f"  {t['warn']}╰{'─' * 50}{RST}")
                print(f"  {t['dim']}Use /wait {sa.id} to block until done, /collect {sa.id} to retrieve results.{RST}")
                _quantum.put(f"subagent_{sa.id}_spawned", True)
            else:
                print("  Usage: /spawn <task description>")
            continue

        if cmd == 'subagents':
            # Snapshot under the lock, format/print OUTSIDE (deadlock
            # fix, live report 2026-12-21 — see the agent-command
            # /subagents handler for the full story).
            with _subagent_lock:
                if not _SUBAGENTS:
                    empty = True
                else:
                    empty = False
                    items = list(_SUBAGENTS.items())
                    any_running = any(not s.done for _, s in items)
            if empty:
                print("  No subagents.")
            else:
                lines = [f"  {sa.status_str()}" for _sid, sa in items]
                box("SUBAGENTS", "\n".join(lines), "primary" if any_running else "bright")
                # NOTE: records persist for re-reads; the 1h GC in
                # _cleanup_subagents reaps the registry (results live
                # on in quantum as subagent_<id>_result).
            print()
            continue

        if cmd == 'collect':
            sid = args_str.strip()
            if not sid:
                print("  Usage: /collect <subagent_or_job_id>")
                continue
            with _subagent_lock:
                sa = _SUBAGENTS.get(sid)
            if not sa:
                with _bg_lock:
                    job = _BG_JOBS.get(sid)
                if job is not None:
                    if not job.done:
                        print(f"  Background job {sid} still running (use /wait {sid}).")
                    else:
                        box(f"BG JOB {sid} RESULT", (job.result or job.error or '?')[:2000], "primary")
                        _quantum.put(f"bg_{sid}_result", job.result or job.error or "")
                        history.append({"role": "user",
                            "content": f"[Collected background job {sid}]\n" + (job.result or job.error or '?')[:2000]})
                    continue
                v = _quantum.get(f"subagent_{sid}_result") or _quantum.get(f"bg_{sid}_result")
                if v:
                    box(f"{sid} RESULT (cached)", str(v)[:2000], "primary")
                else:
                    print(f"  No subagent or background job with id f'{sid}'")
                continue
            if not sa.done:
                print(f"  Subagent {sid} still running (step {sa._step}/{sa.max_steps}).")
                print(f"  Use /wait {sid} to block until it finishes (or /subagents for status).")
                continue
            t = T()
            result_text = (sa.result or sa.error or '?')[:2000]
            box(f"SUBAGENT {sid} RESULT", result_text, "primary")
            # Store result in quantum for other agents (underscore taxonomy,
            # matching subagent_{id}_result used by /delegate and /spawn)
            _quantum.put(f"subagent_{sid}_result", sa.result or sa.error or "")
            _quantum.put(f"subagent_{sid}_task", sa.task)
            history.append({"role": "user",
                "content": f"[Collected subagent {sid}]\n" + (sa.result or sa.error or '?')[:2000]})
            # Records stay for later re-reads; the 1h GC reaps the registry.
            continue

        if cmd == 'board':
            # Operator-side /board — same shared info board agents use from
            # execute blocks. Without this, a typed /board falls through to
            # the AI as a chat message (smoketest finding).
            if args_str:
                print(f"  {mission_board_append(args_str, who='operator')}")
            else:
                print(f"\n{mission_board_read()}")
                print(f"\n  {t['dim']}Post with: /board <text> — expires at mission completion.{RST}")
            continue

        if cmd == 'quantum':
            parts = args_str.split(None, 1)
            if not args_str:
                qd = _quantum.items()
                if not qd:
                    print("  Quantum context is empty.")
                else:
                    lines = [f"  {k}: {str(v)[:120]}" for k, v in qd.items()]
                    box("QUANTUM CONTEXT", "\n".join(lines), "accent")
            elif len(parts) >= 1 and ':' in args_str:
                kv = args_str.split(':', 1)
                key = kv[0].strip()
                val = kv[1].strip() if len(kv) > 1 else ""
                if not key:
                    print("  Quantum: key name cannot be empty.")
                elif val:
                    _quantum.put(key, val)
                    print(f"  Quantum: {key} = {val[:80]}")
                else:
                    v = _quantum.get(key)
                    print(f"  Quantum: {key} = {str(v)[:80]}" if v is not None else f"  Quantum: nothing set for key f'{key}'")
            else:
                # Bare '/quantum <key>' (no colon): treat as a read of the key
                _bk = args_str.strip()
                _bv = _quantum.get(_bk)
                if _bv is not None:
                    print(f"  Quantum: {_bk} = {str(_bv)[:120]}")
                else:
                    print("  Usage: /quantum                    (view all)")
                    print("        /quantum <key>:<value>      (set)")
                    print("        /quantum <key>:             (get)")
            print()
            continue

        # ── Long-Term Memory commands ──
        if cmd == 'remember':
            if args_str:
                rest = args_str
                tags = []
                if ' --tag ' in rest:
                    parts = rest.split(' --tag ', 1)
                    rest = parts[0]
                    tags = [t.strip() for t in parts[1].split(',') if t.strip()]
                mid = ltm_store(rest, source="user", tags=tags)
                print(f"  Remembered as mem_{mid:07d} ({len(rest)} chars)")
            else:
                print("  Usage: /remember <text> [--tag tag1,tag2]")
            print()
            continue

        if cmd == 'json':
            # Documented in help but previously had NO operator handler —
            # typed /json fell through to the AI as a chat message.
            plugin_result = _try_plugin_cmd(user_input, history=history, who='main')
            if plugin_result is not None:
                print(plugin_result)
            print()
            continue

        if cmd == 'recall':
            if args_str:
                results = ltm_search(args_str)
                if not results:
                    print(f"  No memories matching f'{args_str}'")
                else:
                    lines = []
                    for r in results:
                        lines.append(f"  mem_{int(r['id']):07d} [{r['score']}] {r['summary'][:80]}")
                        lines.append(f"       {r['timestamp'][:19]}  src:{r['source'][:20]}")
                        lines.append(f"       {r['content'][:100]}")
                        lines.append("")
                    box(f"LTM SEARCH: {args_str}", "\n".join(lines), "accent")
            else:
                print("  Usage: /recall <query>")
            print()
            continue

        if cmd == 'forget':
            mid_str = args_str.strip()
            if mid_str:
                try:
                    mid = int(mid_str.replace('mem_', ''))
                    if ltm_delete(mid):
                        print(f"  Deleted mem_{mid:07d}")
                    else:
                        print(f"  mem_{mid:07d} not found")
                except ValueError:
                    print("  Usage: /forget <id>  (e.g. /forget 42 or /forget mem_0000042)")
            else:
                print("  Usage: /forget <id>")
            print()
            continue

        if cmd == 'memories':
            results = ltm_list(25)
            if not results:
                print("  No long-term memories stored yet.")
            else:
                total = len(_load_ltm_index().get("memories", {}))
                lines = [f"  Total: {total}/{LONGTERM_MAX} entries"]
                for r in results:
                    lines.append(f"  mem_{int(r['id']):07d}  {r['timestamp'][:19]}  {r['source'][:15]}")
                    lines.append(f"       {r['summary'][:100]}")
                box("LONG-TERM MEMORIES", "\n".join(lines), "primary")
            print()
            continue

        # ── Skill commands ──
        if cmd == 'skill-create':
            _prompt_skill_wizard()
            continue

        if cmd == 'skill-list':
            skills = skill_list()
            if not skills:
                print("  No skills yet. Create one with /skill-create")
            else:
                lines = []
                for s in skills:
                    wf_count = len(s.get("workflow", []))
                    wf_info = f", {wf_count} workflow steps" if wf_count else ""
                    lines.append(f"  {t['primary']}{s['name']:<20}{RST}  {t['dim']}{s.get('description','')[:45]}{wf_info}{RST}")
                box("SKILLS", "\n".join(lines), "bright")
            print()
            continue

        if cmd == 'skill-load':
            name = args_str.strip()
            if not name:
                print("  Usage: /skill-load <name>")
                print("  See available: /skill-list")
            elif not history:
                # Empty-history session (a crashed/exported session file):
                # history[0] assignment below used to IndexError.
                print(f"  {t['warn']}Session history is empty — skill context needs a system prompt.{RST}")
            elif skill_inject(name):
                # Rebuild history system prompt to include skill context
                history[0] = {"role": "system", "content": SYSTEM_PROMPT + "\n" + build_context()}
                print(f"  Skill f'{name}' loaded into context.")
                skill = skill_load(name)
                wf = skill.get("workflow", []) if skill else []
                if wf:
                    print("  Workflow steps:")
                    for s in wf:
                        cmd_hint = f"  [{s.get('command','manual')}]" if s.get("command") else ""
                        print(f"    {s['step']}. {s['action']}{cmd_hint}")
            else:
                print(f"  Skill f'{name}' not found.")
            print()
            continue

        if cmd == 'skill-delete':
            name = args_str.strip()
            if not name:
                print("  Usage: /skill-delete <name>")
            elif skill_delete(name):
                print(f"  Skill f'{name}' deleted.")
            else:
                print(f"  Skill f'{name}' not found.")
            print()
            continue

        if cmd in ('subagent-model', 'sam'):
            cmd_sam(args_str)
            continue

        if cmd == 'config':
            _ctx_budget = Config.resolve_context_window()
            _ctx_used = sum(_msg_tokens(m) for m in history) if history else 0
            _ctx_pct = min(999, int(_ctx_used / _ctx_budget * 100)) if _ctx_budget > 0 else 0
            _cheap = ""
            _prov_reg = PROVIDER_REGISTRY.get(Config.PROVIDER, {})
            if _prov_reg.get("cheap_model"):
                _cheap = f"  {t['dim']}(cheap: {_prov_reg['cheap_model']}){RST}"
            lines = [
                f" Agent name: {Config.AGENT_NAME}",
                 f" Model:      {Config.MODEL}",
                f" API:        {Config.API_BASE}{' (custom)' if Config.CUSTOM_API_BASE else ''}",
                f" API Key:    {mask_key(Config.API_KEY)} (masked)",
                f" Theme:      {Config.THEME}",
                f" Provider:   {Config.PROVIDER}{_cheap}",
                f" Temp:       {Config.TEMPERATURE}",
                f" Max tokens: {Config.MAX_RESPONSE_TOKENS}",
                f" Context budget: {t['dim']}{_ctx_budget}{RST}   used: {t['dim']}~{_ctx_used} ({_ctx_pct}%){RST}",
                f" Max ctx cap: {Config.MAX_CONTEXT_TOKENS or 'auto'}   recent floor: {Config.CONTEXT_RECENT_FLOOR}   compress keep: {Config.CONTEXT_COMPRESS_KEEP}",
                f" History:    {Config.MAX_HISTORY}",
                f" Timeout:    {Config.CMD_TIMEOUT}s",
                f" Goal steps: {Config.GOAL_MAX_STEPS}",
                f" Autosave:   {Config.AUTO_SAVE_INTERVAL}s",
                f" Thinking:   {Config.THINKING_EFFORT if Config.THINKING_EFFORT else 'off'}",
                f" Debug:      {'ON' if Config.DEBUG else 'OFF'}",
                f" Subagent model: {Config.SUBAGENT_MODEL or '(same as main)'}",
                f" Root pass:   {'<set>' if Config.ROOT_PASS else '<not set>'}",
            ]
            box("CONFIG", "\n".join(lines), "accent")
            print()
            continue

        if cmd == 'savecfg':
            Config.save_config()
            debug_log("Config saved", "INFO")
            viz.status(f"Config saved to {Config.CONFIG_FILE}", "save")
            print()
            continue

        if cmd == 'loadcfg':
            Config.load_config()
            debug_log("Config loaded", "INFO")
            viz.status(f"Config loaded from {Config.CONFIG_FILE}", "load")
            print()
            continue

        if cmd == 'debug':
            if Config.DEBUG:
                debug_disable()
            else:
                debug_enable()
            print()
            continue

        if cmd == 'log':
            if os.path.exists(LOG_FILE):
                try:
                    with open(LOG_FILE) as f:
                        lines = f.readlines()
                    box("DEBUG LOG", "".join(lines[-30:]) if lines else "Empty", "dim")
                except Exception as e:
                    print(f"  {t['err']}{e}{RST}")
            else:
                print(f"  {t['dim']}No debug log yet. Enable with: debug{RST}")
            print()
            continue

        if cmd == 'stream':
            if args_str:
                if args_str.lower() in ('on', 'true', '1'):
                    Config.STREAM = True
                    print(f"  {T()['bright']}Stream: ON{RST}")
                elif args_str.lower() in ('off', 'false', '0'):
                    Config.STREAM = False
                    print(f"  {T()['bright']}Stream: OFF{RST}")
                else:
                    # A typo'd /stream <arg> used to fall through and send
                    # the argument to the AI as a chat message (billed turn).
                    print(f"  {T()['warn']}Unknown stream mode: {args_str}{RST}")
                    print(f"  {T()['dim']}Usage: stream [on|off]{RST}")
            else:
                print(f"  Stream: {T()['bright']}{('ON' if Config.STREAM else 'OFF')}{RST}")
            print()
            continue
        # ── Default AI interaction ──
        # UX fix: a message typed after an Escape-stop RESUMES the stopped
        # subagents (same as Ctrl+R) — the text rides along as the steering
        # note — instead of only queueing the message while the swarm stays
        # dead. Returns [] when nothing was Escape-stopped (no-op).
        _resumed = resume_stopped_subagents(user_input)
        if _resumed:
            viz.status("SWARM RESUMED — stopped subagent(s) "
                       + ", ".join(_resumed) + " continue where they left off", "success")
        if not _appended_this_turn:
            # (Turn-scoped: /image already appended its multimodal message.
            # The old isinstance(history[-1], list) check also fired on the
            # NEXT turn after an aborted image turn and silently dropped
            # the user's message — the image got re-sent instead.)
            history.append({"role": "user", "content": user_input})
        max_iter = 9999
        nudges = 0
        asks = 0
        ai_retries = 0
        _prov_fail_t0 = None   # first-failure time on the current provider (Issue 5)
        _failover_tried = []   # providers already burned this turn (Issue 5)
        pending_notice_given = False  # one bg-work hold-open nudge per turn
        nudge_marks = []  # marked announce/nudge exchanges added this turn

        # Bug fix (live report 2026-12-21, v7.10.0): keystrokes echoed
        # as literal ^[[C/^[[D junk while the agent's synchronous command
        # batch ran (/spawn banners, /subagents, /collect...) — the
        # interjection reader was only owned during streaming
        # (stream_response) and inside run_cmd's subprocess poll, leaving
        # cooked-mode ECHO windows between them. An arrow pressed there
        # was echoed by the kernel (ECHOCTL caret junk on screen) and
        # never reached a handler. Own the reader for the WHOLE agent
        # turn so every phase — streaming, plugin commands, subprocess
        # polls, backoff parks — runs under one raw-mode reader.
        _turn_reader_owned = False
        if _can_cancel_foreground_input() and not _INTERJECTION_ACTIVE:
            _interjection_start()
            _turn_reader_owned = True
        try:
            for iteration in range(max_iter):
                # Swarm pause (Ctrl+P): hold between steps, keep the interjection
                # reader live so the operator can message the captain while frozen.
                _pause_gate(is_main=True)
                # Bugsweep A3: Escape during the pause used to be swallowed —
                # run_cancelable_blocking clears the sticky flag on its next
                # entry, and the loop proceeded straight into another model
                # call with the cancel lost (docstring promises cancel beats
                # pause). Honor it here.
                if agent_cancel_requested():
                    clear_agent_cancel()
                    box("STOPPED", "Agent stopped by Escape (while paused)", "warn")
                    break
                # A message typed while paused (or during the pause gate) goes to
                # the captain now, before the next model call.
                if _INTERJECTION_RESULT is not None:
                    inj = _INTERJECTION_RESULT
                    _INTERJECTION_RESULT = None
                    history.append({"role": "user", "content": inj})
                    move_to_scroll_bottom()
                    with stdout_lock:
                        _close_open_stream_line()
                    print(f" {T()['primary']}You:{RST} {inj}")
                _ctx = context_pct(history)
                if _ctx >= 75:
                    viz.status(f"Context at {_ctx}% — compressing with intelligent summary", "warning")
                    history[:] = trim_history(history, Config.resolve_context_window())
                # Prefill economy: large-window models idle far below 75% while
                # still re-billing 100K+ tokens every call — compact on the
                # absolute threshold (objective + user requests preserved).
                _auto_compact_if_expensive(history)
                # Deliver subagent completion notices: while commands ran (or
                # a /wait blocked) spawned subagents may have finished. Without
                # this the main agent had to poll /subagents (forensics 2026-11:
                # 84 failed `sleep 480; /subagents` polls, ~11h dead time).
                _evs, _MAIN_EVENT_CURSOR[0] = _drain_agent_events(_MAIN_EVENT_CURSOR[0])
                if _evs:
                    _ev_txt = _format_agent_events(_evs)
                    history.append({"role": "user", "content": _ev_txt})
                    viz.status("; ".join(f"{e['id']} {'done' if e['ok'] else 'failed'}" for e in _evs),
                               "info" if all(e['ok'] for e in _evs) else "warning")
                spin = None
                try:
                    if Config.STREAM:
                        if not _footer_reserved:
                            set_scroll_region()
                        _footer_animate_start(state="streaming", history=history)
                        move_to_scroll_bottom()
                        _interjection_start()
                        resp = ask_ai(history)
                        print()
                        # Token-speed / context metrics at the bottom of the
                        # streamed message (distinct dim line, Bug 5).
                        _print_pending_turn_metrics(expect_agent="main")
                    else:
                        if not _footer_reserved:
                            set_scroll_region()
                        resp = ask_ai_cancelable(history, history=history)
                        release_footer_for_output()
                except KeyboardInterrupt:
                    resp = None
                finally:
                    if spin is not None:
                        spin.stop()
                        release_footer_for_output()
                    _footer_animate_stop()
                    _interjection_stop()

                # Handle interjection (user typed while AI was streaming)
                if _INTERJECTION_RESULT is not None:
                    inj = _INTERJECTION_RESULT
                    _INTERJECTION_RESULT = None
                    clear_agent_cancel()
                    if resp:
                        history.append({"role": "assistant", "content": resp + "\n\n[assistant response interrupted by user interjection]"})
                        _update_latest_turn(resp)
                    history.append({"role": "user", "content": inj})
                    move_to_scroll_bottom()
                    with stdout_lock:
                        _close_open_stream_line()
                    print(f" {T()['primary']}You:{RST} {inj}")
                    save_current_session(history, cmd_log)
                    continue
                if resp == AGENT_CANCELLED_RESPONSE or agent_cancel_requested():
                    msg = agent_cancel_message()
                    clear_agent_cancel()
                    box("STOPPED", msg, "warn")
                    break
                if resp is None:
                    break
                # Transient failures auto-retry: the harness keeps the session
                # alive and resends it with backoff instead of dropping back to
                # the operator prompt mid-task (the old behavior needed a
                # manual nudge after every API hiccup). Escape still cancels
                # during the wait; auth/budget failures still break (operator
                # action required, resending cannot fix them).
                _fail = _ai_failure_kind(resp)
                if _fail is not None:
                    if _fail in ('retry', 'empty'):
                        ai_retries += 1
                        if _prov_fail_t0 is None:
                            _prov_fail_t0 = time.time()
                        # Issue 5: with fallback providers configured, cap the
                        # retry time on ONE dead endpoint (~_FAILOVER_PROVIDER_BUDGET)
                        # and rotate to the next fallback — never retry/park for
                        # 30 minutes on a corpse while alternates sit idle.
                        _fb = _fallback_chain(Config.PROVIDER)
                        _next_delay = (min(60, 5 * (2 ** (ai_retries - 1)))
                                       if ai_retries <= _AI_AUTO_RETRIES else 60)
                        if _fb and (ai_retries > _AI_AUTO_RETRIES
                                    or (time.time() - _prov_fail_t0 + _next_delay
                                        > _FAILOVER_PROVIDER_BUDGET)):
                            _dead = Config.PROVIDER
                            _nxt = _fb[0]
                            _failover_tried.append(_dead)
                            viz.status(f"{_dead} still failing after "
                                       f"{int(time.time() - _prov_fail_t0)}s — failing over "
                                       f"to fallback {_nxt}", "warning")
                            _switch_main_provider(_nxt)
                            ai_retries = 0
                            _prov_fail_t0 = None
                            continue
                        if ai_retries <= _AI_AUTO_RETRIES:
                            _delay = _next_delay
                            _summary = ("No response from AI" if _fail == 'empty'
                                        else (resp or '').splitlines()[0][:90])
                            viz.status(f"{_summary} — resending in {_delay}s "
                                       f"(auto-retry {ai_retries}/{_AI_AUTO_RETRIES})", "warning")
                            # Key reader stays live through the backoff
                            # (Left/Right flips session panels, Escape cancels).
                            _interruptible_sleep(_delay)
                            if not agent_cancel_requested():
                                continue  # resend — history/session intact
                            # Cancelled during the backoff: end the turn cleanly.
                            clear_agent_cancel()
                            box("STOPPED", "Agent stopped by Escape (during retry backoff)", "warn")
                            break
                        if _fail == 'retry':
                            if _failover_tried:
                                # Every configured fallback is burned too — end the
                                # turn now (no 30-minute park when fallbacks exist).
                                box("AI ERROR", (resp or "No response from AI") +
                                    "\nAll fallback providers failed — turn ended. "
                                    "Your session is intact; send any message to resume.", "err")
                                break
                            # Transient provider failure (5xx/429/network) that
                            # outlasted the ~4-minute ladder: ENDING THE TURN here
                            # abandoned real work mid-task (timers audit 2026-11).
                            # Extended park: keep retrying every 60s for up to 30
                            # minutes, cancel-aware, visible — work continues when
                            # the provider recovers. ONLY when no fallbacks are
                            # configured (with fallbacks set the rotation above
                            # fails over instead of parking).
                            _park_end = time.time() + 1800
                            _park_n = 0
                            _recovered = False
                            while time.time() < _park_end:
                                if agent_cancel_requested():
                                    break
                                _park_n += 1
                                viz.status(f"Provider still failing — extended retry every 60s "
                                           f"({_park_n}, ~{int((_park_end - time.time())/60)}min left; "
                                           "Escape to stop)", "warning")
                                # Key reader live through the park wait too —
                                # the status line promises 'Escape to stop'.
                                _interruptible_sleep(60)
                                if agent_cancel_requested():
                                    break
                                resp = ask_ai_cancelable(history, history=history)
                                if resp == AGENT_CANCELLED_RESPONSE or agent_cancel_requested():
                                    break
                                _fail2 = _ai_failure_kind(resp)
                                if _fail2 is None:
                                    _recovered = True
                                    break
                                if _fail2 in ('auth', 'budget'):
                                    break
                            if _recovered:
                                # Process the recovered response (no extra call)
                                _fail = None
                                ai_retries = 0
                            else:
                                if resp == AGENT_CANCELLED_RESPONSE or agent_cancel_requested():
                                    clear_agent_cancel()
                                    box("STOPPED", "Agent stopped by Escape (during provider retry)", "warn")
                                    break
                                box("AI ERROR", (resp or "No response from AI") +
                                    "\nProvider failed for 30+ minutes — turn ended. "
                                    "Your session is intact; send any message to resume.", "err")
                                break
                    if _fail is not None:
                        box("AI ERROR", resp or "No response from AI", "err")
                        if _fail == 'auth':
                            print(f"  {T()['dim']}Tip: /provider key <name> <key> sets it — or pick models/providers with /model{RST}")
                        elif _fail == 'empty':
                            print(f"\n  {T()['warn']}No response from AI — press Enter to retry or type /quit to exit{RST}\n")
                        break

                # Success ends the per-provider failure episode (Issue 5): the
                # next failure gets a fresh retry budget instead of inheriting
                # the counter (and failing over instantly) from earlier hiccups.
                ai_retries = 0
                _prov_fail_t0 = None

                resp, asked = handle_ask_blocks(resp, history, return_asked=True)
                commands = extract_blocks(resp, 'execute')
                clean = clean_response(resp)
                was_healed = False

                # Heal non-standard tool-call formats if no execute blocks found
                if not commands and not asked:
                    resp, was_healed = heal_response(resp)
                    if was_healed:
                        commands = extract_blocks(resp, 'execute')
                        clean = clean_response(resp)
                        viz.status("Tool call format healed to execute blocks", "info")

                if asked:
                    if clean and not Config.STREAM:
                        t3 = T()
                        print(f" {t3['primary']}<{Config.AGENT_NAME}>:{RST} {clean}")
                    if resp.strip():
                        history.append({"role": "assistant", "content": resp})
                        _update_latest_turn(resp)   # Feature 4: latest turn → quantum
                    save_current_session(history, cmd_log)
                    # Cap consecutive UNANSWERED asks: with stdin at EOF every
                    # answer comes back empty and the model re-asks forever
                    # (unbounded API loop). A human actually answering 5+ legit
                    # questions must NOT hit this (timers audit 2026-11) — only
                    # rounds where every answer came back empty count.
                    if _LAST_ASK_ALL_EMPTY:
                        asks += 1
                        if asks > 4:
                            box("AI KEEPS ASKING",
                                "The AI asked 4 questions in a row without receiving an answer "
                                "(stdin may be closed). Ending this turn. Re-send your request "
                                "or answer the questions in a normal interactive session.", "warn")
                            break
                    continue

                if commands:
                    asks = 0
                    nudges = 0
                    # Compliance achieved: purge the failed announce/nudge exchanges
                    # so future turns aren't contaminated by the model's own
                    # announcements (in-context style matching).
                    if nudge_marks:
                        _purge_nudge_marks(history, nudge_marks)
                        nudge_marks = []
                    if clean and iteration == 0 and not Config.STREAM:
                        box("AI ANALYSIS", clean, "accent")
                        _print_pending_turn_metrics(expect_agent="main")
                    if resp.strip():
                        history.append({"role": "assistant", "content": resp})
                        _update_latest_turn(resp)   # Feature 4: latest turn → quantum

                    command_cancelled = False
                    loop_guard_tripped = False
                    _expanded = []
                    for c in commands:
                        _expanded.extend(_split_plugin_block(c))
                    if not _expanded:
                        # Whitespace-only blocks must not leave the history
                        # ending on an assistant turn (audit 2026-11: some
                        # OpenAI-compatible servers reject that sequence).
                        history.append({"role": "user", "content": "Your execute block was empty. Emit a non-empty ```execute block or give your final answer."})
                        continue
                    for c in _expanded:
                        c = c.strip()
                        # Loop guard (degenerate repeats) + shell-wrap hint.
                        # Fast trip = SECOND occurrence of an EXACT cmd+result
                        # loop (first occurrence only warned); the raised
                        # STOP_AT backstop covers digit-variant repeats.
                        _rc = _MAIN_REPEAT_GUARD.note(c)
                        if _MAIN_REPEAT_GUARD.second_occurrence(c) or _rc >= _RepeatGuard.STOP_AT:
                            _c0 = c.split()[0].lstrip('/').lower() if c.split() else ''
                            if _c0 == 'wait' and _pending_work_running():
                                # The model is waiting on REAL work — ending the
                                # turn here would orphan running subagents (live
                                # incident 2026-11-15: loop guard killed the turn,
                                # 5 subagents finished into a dead conversation,
                                # operator stared at an idle prompt for a day).
                                # Convert to ONE indefinite blocking wait instead.
                                viz.status("Loop guard on /wait — converting to indefinite wait", "warning")
                                history.append({"role": "user", "content":
                                    "LOOP GUARD: you have re-issued /wait "
                                    f"{_rc} times. It has been converted to a single INDEFINITE wait — "
                                    "blocking until all subagents and background jobs finish (Escape "
                                    "cancels). Do not issue /wait again; every result is delivered to "
                                    "you automatically on completion."})
                                _wr = _wait_for_work("--timeout 0")
                                history.append({"role": "user", "content":
                                               f"Executed: /wait (indefinite)\nResult:\n{_cap_result_for_model(_wr)}"})
                                continue
                            history.append({"role": "user", "content":
                                "LOOP GUARD: this exact command will not run again "
                                f"(second occurrence — {_rc} identical runs, same output). "
                                "Continue the task with a DIFFERENT command, or summarize your "
                                "current status and results."})
                            loop_guard_tripped = True
                            break
                        viz.tool_call("execute", c)
                        # Guarded: a plugin handler exception used to propagate
                        # out of main() via _try_plugin_cmd → dispatch_capture;
                        # report it as a failed command instead and keep the
                        # agent loop alive.
                        _pc_name = c.split()[0].lstrip('/').lower() if c.split() else c
                        try:
                            plugin_result = _try_plugin_cmd(c, history=history, who='main')
                        except (KeyboardInterrupt, SystemExit):
                            raise
                        except Exception as e:
                            viz.status(f"Plugin {_pc_name} error: {e}", "error")
                            plugin_result = f"Plugin {_pc_name} error: {e}"
                        if plugin_result is not None:
                            result = plugin_result.strip()
                        else:
                            result = run_cmd(c)
                            result = _shell_wrap_hint(result, c)
                        # Changing output on an identical command = progress,
                        # not a loop — resets the repeat counter.
                        _MAIN_REPEAT_GUARD.observe(c, _result_digest(result))
                        command_cancelled = agent_cancel_requested() or (result or "").startswith("[CANCELLED]")
                        success = _cmd_succeeded(result)
                        viz.tool_result(success, result[:100])
                        cmd_result(c, result, success)
                        # Uncertain-effect log flag (killed mid-run by
                        # TIMEOUT/Escape): a 3rd element on the cmd_log
                        # entry — cross-referenced by /mission resume when
                        # deciding which steps died mid-run.
                        if _result_is_uncertain(result):
                            cmd_log.append(("ai", c, {"uncertain": True}))
                        else:
                            cmd_log.append(("ai", c))

                        exec_msg = f"Executed: {c}\nResult:\n{_cap_result_for_model(result)}"
                        continuation = "Command output above. Continue with your task or give final answer."
                        if _MAIN_REPEAT_GUARD.first_occurrence():
                            # First occurrence of an exact cmd+result loop:
                            # WARN (the second occurrence is refused above).
                            continuation = ("LOOP GUARD WARNING (first occurrence): this exact command "
                                            "just produced the exact same result again. Do NOT repeat it — "
                                            "continue with a DIFFERENT command or give your final answer.")
                        elif _rc >= _RepeatGuard.NUDGE_AT:
                            # Soft pressure for normalized (digit-variant)
                            # repeats, well below the STOP_AT backstop.
                            continuation = (f"Command succeeded={success}. You have run this IDENTICAL "
                                            f"command {_rc} times with the same output — do NOT repeat it "
                                            "again. Continue with a different command or give your final answer.")
                        if was_healed:
                            continuation += "\n\nNOTE: Use ```execute blocks for commands. Do not use native tool-call format."
                        if exec_msg.strip():
                            history.append({"role": "user", "content": f"{exec_msg}\n\n{continuation}"})
                        else:
                            history.append({"role": "user", "content": continuation})
                        if command_cancelled:
                            if _INTERJECTION_RESULT is not None:
                                inj = _INTERJECTION_RESULT
                                _INTERJECTION_RESULT = None
                                clear_agent_cancel()
                                # Issue 2: the typed message RESUMES the
                                # Escape-stopped subagents (riding along as the
                                # steering note) instead of only queueing into
                                # history while the swarm stays dead.
                                _resumed = resume_stopped_subagents(inj)
                                if _resumed:
                                    viz.status("SWARM RESUMED — stopped subagent(s) "
                                               + ", ".join(_resumed)
                                               + " continue where they left off", "success")
                                history.append({"role": "user", "content": inj})
                                move_to_scroll_bottom()
                                with stdout_lock:
                                    _close_open_stream_line()
                                print(f" {T()['primary']}You:{RST} {inj}")
                                save_current_session(history, cmd_log)
                                break
                            msg = agent_cancel_message()
                            clear_agent_cancel()
                            box("STOPPED", msg, "warn")
                            break
                    if command_cancelled:
                        break
                    if loop_guard_tripped:
                        # End the TURN, not just the command batch — the old
                        # break only exited the inner loop, so the model kept
                        # re-emitting the guarded command and burning API
                        # calls for up to 9999 more iterations (audit finding).
                        viz.status("Loop guard tripped — ending turn", "error")
                        break
                else:
                    if not clean:
                        box("AI ERROR", "Empty response", "err")
                        break
                    # Announced-action-without-execution: some models say
                    # "Let me verify the files..." / "...and commit the fix:" then
                    # stop with no execute block. Nudge the agent to actually emit
                    # the block instead of silently ending the turn (max 3 per
                    # user turn).
                    truncated_block = _unclosed_command_fence(resp)
                    if truncated_block or looks_like_announcement(clean):
                        if nudges < 4:
                            nudges += 1
                            if truncated_block:
                                viz.status("Response truncated mid-block — asking the agent to re-emit it", "info")
                                nudge_text = ("Your last response ended with an UNCLOSED ```execute block — it was cut off "
                                              "(likely at the max response length). Re-emit the complete ```execute block now, "
                                              "continuing exactly where you left off. Keep commands short enough to finish.")
                            elif nudges == 1:
                                viz.status("Agent announced actions without an execute block — nudging it to act", "info")
                                nudge_text = "You said you would take action, but you did not emit any ```execute block. If a command is needed, emit the actual ```execute block NOW in your response — act, don't announce. Otherwise give your final answer directly."
                            else:
                                viz.status(f"Agent announced again without a block (nudge {nudges}/4) — escalating", "warning")
                                nudge_text = ("STOP ANNOUNCING. You have described what you will do "
                                              f"{nudges} times without emitting a single ```execute block. "
                                              "Your ENTIRE next response must be exactly one ```execute block — "
                                              "no preamble, no explanation, no plan, no announcement. Copy this shape:\n\n"
                                              "```execute\n<the first command you keep describing>\n```\n\n"
                                              "Begin with the very first action you announced. The block ONLY.")
                            if resp.strip():
                                _m = {"role": "assistant", "content": resp}
                                history.append(_m)
                                nudge_marks.append(_m)
                            _n = {"role": "user", "content": nudge_text}
                            history.append(_n)
                            nudge_marks.append(_n)
                            continue
                        # Ladder exhausted: PROTOCOL RESET, no operator intervention.
                        # Purge the failed announce/nudge exchanges (the model gets
                        # re-reinforced by its own announcements in context) and
                        # replay the task with a surgical instruction.
                        nudges += 1
                        _purge_nudge_marks(history, nudge_marks)
                        nudge_marks = []
                        if nudges >= 20:
                            viz.status("Ending turn after 20 automatic recovery attempts", "error")
                            break
                        viz.status("Protocol reset — replaying task without the failed announcements", "warning")
                        history.append({"role": "user", "content": "PROTOCOL RESET. Your recent replies contained no ```execute block and have been removed from this conversation. Respond now with ONLY the ```execute block for your next action — no prose, no plan, no announcement."})
                        continue
                    if not Config.STREAM:
                        t2 = T()
                        print(f" {t2['primary']}<{Config.AGENT_NAME}>:{RST} {clean}")
                        _print_pending_turn_metrics(expect_agent="main")
                    print()
                    history.append({"role": "assistant", "content": resp})
                    _update_latest_turn(resp)   # Feature 4: turn complete → quantum latest_turn
                    # Completion-driven turns (user request 2026-11: "things
                    # happen when they are done, not on a static timer"): if
                    # background work is still running, don't strand the turn —
                    # offer the wait ONCE; the model's next final answer ends it.
                    if not pending_notice_given and _pending_work_running():
                        pending_notice_given = True
                        viz.status("Background work still running — holding turn open", "warning")
                        history.append({"role": "user", "content":
                            "[HARNESS] Background work is still running:\n" + _list_pending_work() +
                            "\nDo NOT end your turn yet and do NOT sleep-poll. Either:\n"
                            "1. Run `/wait` (bare execute block) to block until everything finishes — "
                            "results are delivered to you, or\n"
                            "2. Continue other work — you will be NOTIFIED automatically when each "
                            "job/subagent completes.\n"
                            "Only give your final answer now if these results are truly not needed."})
                        continue
                    break
        finally:
            # Only tear down a reader this turn started (nested owners
            # inside — stream_response, run_cmd — already released theirs).
            if _turn_reader_owned:
                _interjection_stop()

        # Apply both constraints: trim to max_history count, then to token budget
        if len(history) > Config.MAX_HISTORY:
            # Summarize what the count-cap drops. The old blind slice
            # deleted the earliest messages (including the original task!)
            # with no trace — confirmed on a live 2000-message session whose
            # objective vanished: the context counter plateaued ("frozen")
            # and the model forgot what it was doing mid-task.
            _keep = Config.MAX_HISTORY - 1
            _dropped = history[1:-_keep]
            _refresher = ""
            if _dropped:
                try:
                    _refresher = _build_context_refresher(history, keep_count=_keep)
                except Exception:
                    _refresher = ""
            _capped = [history[0]]
            if _refresher.strip():
                _capped.append({"role": "system", "content":
                    f"[SESSION CONTEXT — older messages summarized to save space]\n{_refresher}\n[END SUMMARY — continue working.]"})
            _capped.extend(history[-_keep:])
            history[:] = _capped
        history[:] = trim_history(history, Config.resolve_context_window())

        # Prefill economy at turn end too (long sessions that grew during
        # the turn get compacted before the next prefill).
        _auto_compact_if_expensive(history)

        # Turn ended while background work survives — make it LOUD. Live
        # incident 2026-11-15: loop guard ended a turn with 5 subagents
        # mid-flight; the prompt sat silent and the operator stared at it
        # for a day thinking work was stuck. Nothing is lost — completions
        # are queued and delivered on the next message.
        if _pending_work_running():
            box("BACKGROUND WORK STILL RUNNING",
                "Subagents / background jobs still working:\n" + _list_pending_work() +
                "\nTheir results are queued and delivered automatically — send any message "
                "to receive them. Nothing is lost.", "warn")

        # Save session after each interaction
        save_current_session(history, cmd_log)

        sys.stdout.write(f"\r{CLR_LINE}")
        sys.stdout.flush()

        reset_scroll_region()
        if SHOW:
            print(SHOW)

# ── HTTP Helpers ────────────────────────────────────────────

PRISM32_USER_AGENT = "Prism32/7.9"
PRISM32_DEFAULT_HEADERS = {
    "User-Agent": PRISM32_USER_AGENT,
    "Accept": "application/json, text/plain, text/html, */*",
}


def _env_verify_ssl():
    """Check environment override for SSL verification."""
    val = os.environ.get("PRISM32_VERIFY_SSL", "").lower()
    if val in ("0", "false", "no", "off"):
        return False
    if val in ("1", "true", "yes", "on"):
        return True
    return None


def create_ssl_context():
    """Create SSL context honoring Config.VERIFY_SSL and PRISM32_VERIFY_SSL.
    Returns None when the ssl module is unavailable or disabled, so callers
    can fall back to urllib without a context argument."""
    env = _env_verify_ssl()
    verify = Config.VERIFY_SSL if env is None else env
    if not verify:
        if ssl:
            try:
                return ssl._create_unverified_context()
            except Exception:
                pass
        return None
    if ssl:
        try:
            return ssl.create_default_context()
        except Exception:
            pass
    return None


def urlopen_with_ssl(req, **kwargs):
    """urllib.request.urlopen wrapper that injects the configured SSL context.
    Still delegates to urllib.request.urlopen so tests that monkeypatch it work."""
    ctx = create_ssl_context()
    if ctx is not None:
        kwargs["context"] = ctx
    return urllib.request.urlopen(req, **kwargs)


def normalize_api_base(base):
    """Normalize an OpenAI-compatible API base URL.
    Strips trailing slashes and exactly one trailing /v1 path segment so that
    appending /v1/<endpoint> never produces double slashes.
    """
    base = (base or "").strip()
    if not base:
        return "http://127.0.0.1:8080"
    base = base.rstrip('/')
    if base.lower().endswith('/v1'):
        base = base[:-3].rstrip('/')
    return base

# ── Model Selector ──────────────────────────────────────────

def mask_key(key):
    """Masked key for display: first4...last4. Never log full keys."""
    k = (key or "").strip() if isinstance(key, str) else ""
    if not k:
        return "<none>"
    return (k[:4] + "..." + k[-4:]) if len(k) > 12 else "***"

def resolve_runtime(provider=None, model=None):
    """Resolve (api_base, api_key, model) for a provider.

    Falls back to the active session config when the provider is unknown
    or omitted. Per-provider keys (providers.<name>.api_key) win for their
    own provider; the session key is kept when the provider matches the
    main one so CLI overrides like --api-key stay honored.
    """
    prov = (provider or Config.PROVIDER or "").strip()
    base = Config.API_BASE
    # Credential hardening: Config.API_KEY / registry keys may be libsecret
    # markers ("secret-tool:<name>") — resolve at read time so subagent and
    # request paths always receive a real key (or "" with an honest error).
    key = Config.resolve_api_key(Config.API_KEY)
    mdl = model or Config.MODEL
    reg = PROVIDER_REGISTRY.get(prov) if prov else None
    if prov and reg:
        reg_base = (reg.get("api_base") or "").strip()
        _rk = reg.get("default_key") or ""
        _rk = _rk.strip() if isinstance(_rk, str) else ""
        if reg_base and prov != Config.PROVIDER:
            # A different provider: its registered base wins.
            base = reg_base
            # Its key wins too — but ONLY if it actually has one; a session
            # key from --api-key / /provider key must not be cross-inherited
            # to a foreign endpoint (wrong-key-401). The session key stays
            # in charge for the main provider when set (rotation-safe), but
            # a registry key beats an EMPTY session key (fresh installs).
            # Bugsweep C11: the old guard only replaced the key when the
            # foreign provider HAD one — a keyless foreign endpoint still
            # received the main provider's credential.
            if _rk:
                key = Config.resolve_api_key(_rk)
            else:
                key = ""
        elif _rk:
            # Key-only entry with no base: misconfigured — sending this key
            # to the main provider's base is a guaranteed wrong-key 401.
            # Ignore the whole entry; callers fall back to session config.
            pass
        mdl = model or reg.get("model") or mdl
    return base, key, mdl


def check_endpoint_reachable(api_base, timeout=3):
    """TCP pre-flight for an API base. Returns (ok, detail).

    Catches the classic 'connection refused' before requests burn retry
    budgets, so dead local servers surface instantly with an actionable
    message instead of a cryptic errno after the fact.
    """
    try:
        raw = (api_base or "").strip()
        if not raw:
            return False, "no API base configured"
        u = urllib.parse.urlparse(raw if "//" in raw else f"http://{raw}")
        host = u.hostname
        if not host:
            return False, f"cannot parse base {api_base!r}"
        port = u.port or (443 if u.scheme == "https" else 80)
        with socket.create_connection((host, port), timeout=timeout):
            return True, ""
    except OSError as e:
        return False, str(e)
    except Exception as e:
        return False, str(e)


def _ctx_from_model_entry(m):
    """Context window (tokens) from one /v1/models entry, when the server
    volunteers it. Shapes seen live: Strata serves context_length /
    max_model_len / max_context_length / meta.n_ctx per model; vLLM serves
    max_model_len. Returns int or None."""
    if not isinstance(m, dict):
        return None
    for k in ("context_length", "max_model_len", "max_context_length",
              "context_info", "n_ctx"):
        v = m.get(k)
        if isinstance(v, int) and v > 0:
            return v
        if isinstance(v, dict):
            for kk in ("context_length", "max_model_len", "n_ctx"):
                vv = v.get(kk)
                if isinstance(vv, int) and vv > 0:
                    return vv
    meta = m.get("meta")
    if isinstance(meta, dict):
        for kk in ("n_ctx", "context_length", "max_model_len"):
            vv = meta.get(kk)
            if isinstance(vv, int) and vv > 0:
                return vv
    limit = m.get("limit")
    if isinstance(limit, dict):
        vv = limit.get("context")
        if isinstance(vv, int) and vv > 0:
            return vv
    return None


def fetch_models_from(api_base, api_key=None, timeout=15):
    """Fetch model list from one OpenAI-compatible endpoint.
    Returns a list of {"id", "pricing", "ctx"} dicts (ctx = context window
    in tokens when the server volunteers it, else None); raises on
    HTTP/network error."""
    _base = normalize_api_base(api_base)
    h = {"Content-Type": "application/json", "User-Agent": "Prism32/7.9"}
    _key = api_key if api_key is not None else Config.API_KEY
    # Credential hardening: markers ("secret-tool:<name>") resolve to the
    # real key at request time (libsecret, cached per session).
    _key = Config.resolve_api_key(_key)
    if isinstance(_key, str):
        _key = _key.strip()
    if _key:
        h["Authorization"] = f"Bearer {_key}"
    # Gemini's OpenAI-compat models list lives at /v1beta/openai/models.
    if _base.lower().endswith('/v1beta/openai'):
        req = urllib.request.Request(f"{_base}/models", headers=h)
    else:
        req = urllib.request.Request(f"{_base}/v1/models", headers=h)
    with urlopen_with_ssl(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode())
    models = []
    if "data" in data and isinstance(data["data"], list):
        for m in data["data"]:
            if m.get("id"):
                models.append({"id": m["id"], "pricing": m.get("pricing") or None,
                               "ctx": _ctx_from_model_entry(m)})
    elif "models" in data and isinstance(data["models"], list):
        models = [{"id": m.get("name") or m.get("id") or "", "pricing": None,
                   "ctx": _ctx_from_model_entry(m)} for m in data["models"]]
    elif isinstance(data, list):
        models = [{"id": m.get("name") or m.get("id") or "", "pricing": None,
                   "ctx": _ctx_from_model_entry(m)} for m in data]
    elif isinstance(data, dict) and data.get("id"):
        models = [{"id": data["id"], "pricing": None,
                   "ctx": _ctx_from_model_entry(data)}]
    return [m for m in models if m.get("id")]


def build_headers(extra=None, api_key=None, api_base=None):
    h = {"Content-Type": "application/json", "User-Agent": "Prism32/7.9"}
    _key = api_key if api_key is not None else Config.API_KEY
    # Credential hardening: markers ("secret-tool:<name>") resolve to the
    # real key here (single choke point for Authorization headers).
    _key = Config.resolve_api_key(_key)
    if isinstance(_key, str):
        _key = _key.strip()
    if _key:
        h["Authorization"] = f"Bearer {_key}"
    _base = (api_base if api_base is not None else Config.API_BASE).lower()
    if "openrouter" in _base:
        h["HTTP-Referer"] = "https://github.com/MegaDyneSystems/prism32"
        h["X-Title"] = "Prism32"
    if "opencode.ai" in _base:
        # OpenCode Zen routing requirement (verified live 2026-11-24): the
        # Go-plan namespace (opencode-go/<model>) demands a session id
        # header — without it the gateway rejects with MissingSessionID.
        # Stable per process: routing affinity without leaking a real id.
        h["x-opencode-session"] = f"prism32-{os.getpid()}"
    if extra:
        h.update(extra)
    return h

def fetch_models():
    """Fetch available models from the current provider's /v1/models endpoint.
    
    Returns a list of model IDs/names, or empty list on success but no data.
    Raises Exception on failure so callers can show diagnostics.
    """
    return fetch_models_from(Config.API_BASE, Config.API_KEY)

def _pricing_str(pricing):
    if not pricing or not isinstance(pricing, dict):
        return ""
    prompt = pricing.get("prompt", "")
    completion = pricing.get("completion", "")
    if not prompt and not completion:
        return ""
    def _fmt(val):
        if not val:
            return "?"
        try:
            v = float(val)
            if v == 0:
                return "free"
            if 0 < v < 0.001:
                v = v * 1_000_000
            if v >= 1000:
                return f"${v:.0f}"
            if v >= 1:
                return f"${v:.2f}"
            if v >= 0.01:
                return f"${v:.4f}"
            return f"${v:.6f}"
        except (ValueError, TypeError):
            return f"${val}"
    return f"  {_fmt(prompt)}/{_fmt(completion)}/M"

def _fetch_catalog_entries():
    """Fetch model lists from every usable provider, in parallel.
    Returns (entries, failures): entries are {"id", "provider",
    "pricing", "ctx"}.

    Scope (Bug 4, live report 2026-12-21: "when you switch providers it
    shouldn't hide the models of the other one you were using"): the
    ACTIVE provider + every config.json providers entry + every KEYED
    registry row — a provider the user gave a key stays listed no
    matter which provider is active, and a switched-away provider never
    disappears from /model or /sam. Keyless factory built-ins stay out
    (their public /v1/models floods the list with models the user has
    no key for).

    Context sizes ride along per model ("ctx", tokens): from the
    /v1/models entries themselves when the server volunteers them
    (Strata/vLLM), from GET /props (llama.cpp n_ctx) or /api/tags
    (Ollama per-model context_length) — probed once per provider and
    cached, so re-opening a menu never refetches. Plain OpenAI-compatible
    endpoints carry no ctx → None, omitted gracefully in the listings."""
    entries, failures = [], []

    def _grab(name, base, key):
        try:
            ms = fetch_models_from(base, key, timeout=12)
            probe = _provider_ctx_probe(base, key, timeout=4)
            for m in ms:
                mid = m["id"]
                if name == "opencode":
                    # OpenCode Zen namespace split (verified live 2026-11-24):
                    # plain ids bill the pay-as-you-go credits wallet (402 on
                    # Go-plan accounts); the 'opencode-go/' prefix rides the
                    # OpenCode Go subscription. Present the catalog in the
                    # Go namespace so /model picks just work on Go plans.
                    mid = f"opencode-go/{mid}" if "/" not in mid else mid
                _ctx = m.get("ctx") or probe.get("models", {}).get(m["id"]) \
                    or probe.get("server")
                entries.append({"id": mid, "provider": name,
                                "pricing": m.get("pricing"), "ctx": _ctx})
            _mx = probe.get("server")
            for v in probe.get("models", {}).values():
                _mx = max(_mx or 0, v)
            if _mx:
                _reg_row = PROVIDER_REGISTRY.get(name)
                if _reg_row is not None and (_reg_row.get("max_ctx") or 0) < _mx:
                    _reg_row["max_ctx"] = _mx
        except Exception as e:
            failures.append((name, str(e)))

    # Scope: ONLY providers the user actually uses — the active provider,
    # entries they explicitly configured (config.json providers section),
    # and keyed registry rows. Keyless factory built-ins are NOT polled.
    try:
        with open(Config.CONFIG_FILE, 'r', encoding='utf-8') as f:
            _cfg_provs = (json.load(f) or {}).get("providers") or {}
    except Exception:
        _cfg_provs = {}
    _sbase, _skey = (Config.API_BASE or "").rstrip('/'), Config.API_KEY
    _active = Config.PROVIDER or ""
    targets = []
    _seen_names = set()
    if _active and Config.API_BASE:
        # Active provider: prefer its per-provider key, else the session key.
        _reg = PROVIDER_REGISTRY.get(_active) or {}
        _akey = (_reg.get("default_key") or "").strip() or _skey
        targets.append((_active, Config.API_BASE, _akey))
        _seen_names.add(_active)
    for pname, prow in sorted(_cfg_provs.items()):
        if pname in _seen_names:
            continue
        base = prow.get("api_base") or ""
        if not base:
            continue
        if prow.get("api_key"):
            targets.append((pname, base, prow["api_key"]))
        elif base.rstrip('/') == _sbase:
            # Same endpoint as the session (custom-shared base) — session key applies.
            targets.append((pname, base, _skey))
        else:
            targets.append((pname, base, None))
        _seen_names.add(pname)
    # Keyed registry rows never in config.json (in-session /provider key,
    # plugin-registered providers): they must stay visible in /model and
    # /sam regardless of which provider is active (Bug 4).
    for pname in sorted(PROVIDER_REGISTRY):
        if pname in _seen_names:
            continue
        row = PROVIDER_REGISTRY.get(pname) or {}
        base = (row.get("api_base") or "").strip()
        _ks = _row_key_list(row)
        if base and _ks:
            targets.append((pname, base, _ks[0]))
            _seen_names.add(pname)

    threads = []
    for name, base, key in targets:
        th = threading.Thread(target=_grab, args=(name, base, key), daemon=True)
        th.start()
        threads.append(th)
    for th in threads:
        th.join(timeout=15)

    # De-dup: same model id from multiple providers stays as separate rows
    # (users pick the provider explicitly); collapse identical (id, provider).
    seen = set()
    unique = []
    for e in sorted(entries, key=lambda e: (e["id"].lower(), e["provider"])):
        k = (e["id"], e["provider"])
        if k not in seen:
            seen.add(k)
            unique.append(e)
    return unique, failures


def _apply_model_selection(provider, model_id, role, ctx=None):
    """Apply a picked (provider, model) to the main or subagent slot.
    ctx (tokens, when the catalog knows it) persists onto the provider
    entry as max_ctx — the token-speed metrics line and the trim budget
    read it back."""
    t = T()
    reg = PROVIDER_REGISTRY.get(provider) or {}
    if isinstance(ctx, int) and ctx > 0 and (reg.get("max_ctx") or 0) < ctx:
        reg["max_ctx"] = ctx
        try:
            Config.set_provider_entry(provider, max_ctx=ctx)
        except Exception:
            pass
    if role == "subagent":
        Config.SUBAGENT_PROVIDER = provider
        Config.SUBAGENT_MODEL = model_id
        Config.save_config()
        print(f"  {t['bright']}+ Subagent model: {model_id} [{provider}]{RST}")
        print(f"  {t['dim']}Main agent unchanged ({Config.MODEL} [{Config.PROVIDER}]). Providers can mix.{RST}")
    else:
        if provider != Config.PROVIDER or not Config.MODEL:
            Config.MODEL = model_id
            Config.PROVIDER = provider
            base = reg.get("api_base") or Config.API_BASE
            if base and base != Config.API_BASE:
                Config.API_BASE = base
                Config.CUSTOM_API_BASE = False
            _rk = (reg.get("default_key") or "").strip()
            if isinstance(_rk, str) and _rk.strip():
                Config.API_KEY = _rk.strip()
            else:
                # Switching to a keyless provider: the current top-level key
                # belongs to the OLD provider — keeping it would send it to
                # the new endpoint and persist it as the top-level key
                # (leak vector; local servers ignore auth headers, but the
                # old key shouldn't travel).
                Config.API_KEY = ""
            Config.API_KEYS = _row_key_list(reg)
            Config.SESSION_ONLY_KEYS.discard("api_key")
            Config.SESSION_ONLY_KEYS.discard("api_base")
            Config.SESSION_ONLY_KEYS.discard("model")
            Config.save_config()
        else:
            Config.MODEL = model_id
            # Same-provider re-pick: a key set since boot must still reach
            # the request path — lift it when the active key is empty.
            _rk = (reg.get("default_key") or "").strip()
            if _rk and not (Config.API_KEY or "").strip():
                Config.API_KEY = _rk
                Config.API_KEYS = _row_key_list(reg)
                Config.SESSION_ONLY_KEYS.discard("api_key")
            Config.SESSION_ONLY_KEYS.discard("model")
            Config.save_config()
        print(f"  {t['bright']}+ Main model: {model_id} [{provider}]{RST}")
        tips = []
        if reg.get("cheap_model"):
            tips.append(f"cheap: {reg['cheap_model']}")
        if tips:
            print(f"  {t['dim']}{' | '.join(tips)}{RST}")
    return True


def _offer_main_fallback(provider_name, input_fn=input):
    """Mirror of the main→sub prompt: when a model is picked FOR SUBAGENTS,
    ask "Also add as fallback for main model?" — yes adds the provider to
    Config.SUBAGENT_FALLBACKS (the shared failover chain), so the main agent
    auto-fails over there when its endpoint dies."""
    t = T()
    try:
        ans = input_fn(rl_prompt(
            "  Also add as fallback for main model? [y/N]: ")).strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    if ans not in ("y", "yes"):
        return False
    pn = provider_name or Config.PROVIDER
    if pn and pn not in (Config.SUBAGENT_FALLBACKS or []):
        Config.SUBAGENT_FALLBACKS = list(Config.SUBAGENT_FALLBACKS or []) + [pn]
        Config.save_config()
        print(f"  {t['bright']}+ {pn} added as fallback for the main model "
              f"(auto-failover on failure){RST}")
        return True
    print(f"  {t['dim']}{pn} already in the fallback chain{RST}")
    return False


def cmd_sam(args_str="", input_fn=input):
    """/sam (alias /subagent-model) — subagent model + pool picker.

    Bare /sam opens the [X] checklist of models from EVERY usable
    provider (active + configured + keyed registry rows, provider-tagged,
    context size shown when known). Checked entries = the subagent pool
    (Config.SUBAGENT_FALLBACKS), so /sam reflects the swarm /swarm set
    up. /sam <model-id> pins a single model; /sam clear empties the slot
    AND the pool (subagents follow the main model)."""
    t = T()
    if not args_str:
        current = Config.SUBAGENT_MODEL or f"{t['dim']}(same as main: {Config.MODEL}){RST}"
        print(f"  Current subagent model: {current}\n")
        # Pool UX (Bug 3, live report 2026-12-21: "/sam only showed one
        # endpoint instead of all models"): the picker lists models from
        # EVERY usable provider — active, configured AND keyed registry
        # rows — provider-tagged, [X] checklist multi-select. Checked
        # entries = the current subagent pool, so /sam reflects the
        # swarm /swarm set up.
        try:
            entries, _fails = _fetch_catalog_entries()
        except Exception as e:
            print(f"  {t['err']}Could not fetch models: {e}{RST}")
            print()
            return
        if not entries:
            print(f"  {t['warn']}No models available across providers.{RST}")
            print(f"  {t['dim']}Check your API key with /provider key, or the provider may not expose /v1/models.{RST}")
            print(f"  {t['dim']}Build a swarm first: {t['bright']}/swarm{RST}{t['dim']} (scan + pick main + pool){RST}")
            print()
            return
        _main_p = (Config.PROVIDER or "").strip()
        _pool_now = [p for p in (Config.SUBAGENT_FALLBACKS or []) if p != _main_p]
        # rows: one per (model, provider); pre-checked = pool members
        # (+ the single-slot pin when one is set — reflect reality)
        _rows = []
        _pre = []
        for _i, m in enumerate(entries):
            _ctx = _fmt_ctx(m.get("ctx"))
            _rows.append({"label": m["id"][:40], "mid": "[%s]" % m["provider"],
                         "right": _ctx or _short_base(
                             (PROVIDER_REGISTRY.get(m["provider"]) or {})
                             .get("api_base") or "")})
            _prov = m["provider"]
            _pinned = (Config.SUBAGENT_PROVIDER or "") == _prov \
                and (Config.SUBAGENT_MODEL or "") == m["id"]
            if _prov in _pool_now or _pinned:
                _pre.append(_i)
        _ok, _sel = checklist_pick(
            "Select subagent models:",
            _rows, multi=True, checked=_pre,
            footer_extra="c clear (use main) · Esc cancel",
            input_fn=input_fn)
        if not _ok:
            print(f"  {t['dim']}Cancelled — nothing changed.{RST}")
            print()
            return
        _pool = []
        for _i in _sel:
            _p = entries[_i]["provider"]
            if _p != _main_p and _p not in _pool:
                _pool.append(_p)
        # Whole-pool routing: drop the single subagent slot (subagents
        # round-robin across the pool) and register the checked providers
        # as the pool — runs route across it.
        Config.SUBAGENT_MODEL = ""
        Config.SUBAGENT_PROVIDER = ""
        Config.SUBAGENT_FALLBACKS = _pool
        Config.save_config()
        if _pool:
            print(f"  {t['bright']}+ Subagent pool: {', '.join(_pool)}{RST}")
            print(f"  {t['dim']}Subagents round-robin across the main + pool"
                  f" and fail over on errors. Pin a single model with"
                  f" {t['bright']}/sam <model-id>{RST}{t['dim']}.{RST}")
        else:
            print(f"  {t['bright']}+ Subagent pool cleared — subagents use"
                  f" the main model ({Config.MODEL}).{RST}")
    elif args_str.strip().lower() in ("clear", "none", "reset"):
        Config.SUBAGENT_MODEL = ""
        Config.SUBAGENT_PROVIDER = ""
        Config.SUBAGENT_FALLBACKS = []
        Config.save_config()
        print(f"  {t['bright']}+ Subagent model cleared (uses main model: {Config.MODEL}).{RST}")
    else:
        Config.SUBAGENT_MODEL = args_str.strip()
        Config.SUBAGENT_PROVIDER = ""
        Config.save_config()
        print(f"  Subagent model set to: {args_str.strip()}")
        print(f"  {t['dim']}Single-model pin — clear it with /sam clear to use the pool.{RST}")
    print()


def cmd_model_list(history=None, cmd_log=None, provider=None, search=None,
                   also_sub=False, input_fn=input):
    """Unified model browser across ALL providers.

    Lists every reachable provider's models with their provider tags, lets
    you assign any of them to the main or subagent slot — mixing providers
    (e.g. local qwen subagent + cloud main) is first-class.
    """
    t = T()
    # Legacy provider= argument narrows the fetch instead of switching.
    viz.status("Fetching model catalogs from all providers...", "info")
    entries, failures = _fetch_catalog_entries()

    prov_counts = {}
    for e in entries:
        prov_counts[e["provider"]] = prov_counts.get(e["provider"], 0) + 1
    print(f"\n  {t['bright']}{len(entries)} models across {len(prov_counts)} providers{RST}"
          f"  {t['dim']}({', '.join(f'{p}={c}' for p, c in sorted(prov_counts.items()))}){RST}")
    for fname, ferr in failures:
        print(f"  {t['dim']}⚠ {fname}: {ferr[:80]}{RST}")

    if not entries:
        print(f"  {t['warn']}No models reachable. Try /provider test or /setup.{RST}")
        return

    if provider:
        entries = [e for e in entries if e["provider"] == provider]
        print(f"  {t['dim']}Filtered to provider f'{provider}'.{RST}")

    search_term = (search or "").strip()
    page = 0
    page_size = 30

    def _filtered():
        if search_term:
            return [e for e in entries if search_term.lower() in e["id"].lower()
                    or search_term.lower() in e["provider"].lower()]
        return entries

    while True:
        fl = _filtered()
        total_pages = max(1, (len(fl) + page_size - 1) // page_size)
        start = page * page_size
        end = min(start + page_size, len(fl))
        page_rows = fl[start:end]

        print(f"\n {t['bright']}MODELS{RST}  {t['dim']}(page {page+1}/{total_pages} | {len(fl)} shown"
              f"{' | search: ' + search_term if search_term else ''}){RST}")
        print(f" {t['dim']}{'─' * 72}{RST}")

        for i, m in enumerate(page_rows, 1):
            is_main = " ←main" if (m["id"] == Config.MODEL and m["provider"] == Config.PROVIDER) else ""
            is_sub = " ←sub" if (m["id"] == Config.SUBAGENT_MODEL and
                                  m["provider"] == (Config.SUBAGENT_PROVIDER or Config.PROVIDER)) else ""
            pricing = _pricing_str(m.get("pricing"))
            ctx_tag = _fmt_ctx(m.get("ctx"))
            ctx_str = f" {t['dim']}{ctx_tag}{RST}" if ctx_tag else ""
            mark = f"{t['bright']}{is_main}{is_sub}{RST}" if (is_main or is_sub) else ""
            print(f"  {t['primary']}{start + i:>3}.{RST} {m['id'][:44]}"
                  f" {t['accent']}[{m['provider']}]{RST}{pricing}{ctx_str}{mark}")

        print(f" {t['dim']}{'─' * 72}{RST}")
        print(f"  {t['dim']}n next  p prev  /text{RST}{t['bright']} search  q{RST}{t['dim']}uit"
              f"{t['bright']}  <number>{RST}{t['dim']} select  clear{RST}{t['dim']} (clears search)"
              f"{t['dim']}  ctx = context size when the server reports it{RST}")
        try:
            sel = input_fn(rl_prompt(f" {t['bright']}model{RST} {t['primary']}>{RST} ")).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break

        if not sel:
            continue
        if sel == 'q':
            break
        if sel == 'n':
            if page < total_pages - 1:
                page += 1
            continue
        if sel == 'p':
            if page > 0:
                page -= 1
            continue
        if sel.startswith('/'):
            search_term = sel[1:]
            page = 0
            continue
        if sel == 'clear':
            search_term = ""
            page = 0
            continue

        try:
            idx = int(sel) - 1
            if 0 <= idx < len(fl):
                entry = fl[idx]
                print(f"\n  {t['bright']}Selected: {entry['id']} [{entry['provider']}]{RST}")
                try:
                    role = input_fn(rl_prompt(
                        f"  Assign: {t['bright']}1{RST}{t['dim']}) main agent  {RST}{t['bright']}2{RST}{t['dim']}) subagent"
                        f"  {t['bright']}3{RST}{t['dim']}) both"
                        f"  {t['dim']}(Enter=1, q=cancel) {t['primary']}>{RST} ")).strip().lower()
                except (EOFError, KeyboardInterrupt):
                    print()
                    break
                if role == 'q':
                    continue
                if role in ('2', 's', 'sub', 'subagent'):
                    _apply_model_selection(entry["provider"], entry["id"], "subagent",
                                           ctx=entry.get("ctx"))
                    # UX fix (mirror of "Set as subagent model too?"): a
                    # SUBAGENT pick now also offers the provider as a fallback
                    # for the MAIN model.
                    _offer_main_fallback(entry.get("provider") or Config.PROVIDER,
                                         input_fn=input_fn)
                elif role in ('3', 'b', 'both'):
                    # Mirror into both slots: subagent model = main model.
                    _apply_model_selection(entry["provider"], entry["id"], "main",
                                           ctx=entry.get("ctx"))
                    _apply_model_selection(entry["provider"], entry["id"], "subagent",
                                           ctx=entry.get("ctx"))
                else:
                    _apply_model_selection(entry["provider"], entry["id"], "main",
                                           ctx=entry.get("ctx"))
                    # UX fix: one question away from pinning the SAME model
                    # as the subagent model (Config.SUBAGENT_MODEL = main).
                    # /model <name> --sub skips the prompt and just does it.
                    _sub_too = also_sub
                    if not _sub_too:
                        try:
                            _ans = input_fn(rl_prompt(
                                "  Set as subagent model too? [y/N/f=also add as fallback]: ")).strip().lower()
                        except (EOFError, KeyboardInterrupt):
                            _ans = ""
                        _sub_too = _ans in ("y", "yes")
                        if _ans == "f":
                            _sub_too = True
                            # Add this provider to the subagent fallback chain
                            _pn = entry.get("provider") or Config.PROVIDER
                            if _pn and _pn not in (Config.SUBAGENT_FALLBACKS or []):
                                Config.SUBAGENT_FALLBACKS = list(Config.SUBAGENT_FALLBACKS or []) + [_pn]
                                Config.save_config()
                                print(f"  {t['bright']}+ {_pn} added as fallback (subagents auto-route here on failure){RST}")
                    if _sub_too:
                        _apply_model_selection(entry["provider"], entry["id"], "subagent",
                                               ctx=entry.get("ctx"))
                break
            else:
                print(f"  {t['dim']}Out of range.{RST}")
        except ValueError:
            print(f"  {t['dim']}Not a valid choice.{RST}")





def show_api_base():
    """Display the current API base URL and whether it's a custom override."""
    t = T()
    tag = f" {t['bright']}(custom){RST}" if Config.CUSTOM_API_BASE else ""
    print(f"  API base: {t['bright']}{Config.API_BASE}{RST}{tag}")
    if Config.CUSTOM_API_BASE:
        print(f"  {t['dim']}Provider: {Config.PROVIDER} (custom URL overrides provider default){RST}")
    else:
        print(f"  {t['dim']}Provider: {Config.PROVIDER}{RST}")
    print(f"  {t['dim']}Usage: /set api_base <url>  |  /set api_base reset  |  /provider api <name> <url>{RST}")

def set_custom_api_base(url):
    """Set a custom API base URL that overrides the provider default."""
    t = T()
    if not url or not url.startswith(('http://', 'https://')):
        viz.status("API base must start with http:// or https://", "error")
        return
    Config.API_BASE = url
    Config.CUSTOM_API_BASE = True
    Config.SESSION_ONLY_KEYS.discard("api_base")
    Config.save_config()
    print(f"  {t['bright']}+ API base set to: {url}{RST}   {t['dim']}(custom override){RST}")
    print(f"  {t['dim']}Provider-scoped bases: /provider api <name> <url> | reset with /set api_base reset{RST}")

def reset_api_base():
    """Reset the main API base to the active provider's registered default."""
    t = T()
    prov = PROVIDER_REGISTRY.get(Config.PROVIDER, {})
    default_base = prov.get("api_base", Config.API_BASE)
    if Config.API_BASE == default_base and not Config.CUSTOM_API_BASE:
        print(f"  {t['dim']}Already using the {Config.PROVIDER} default: {default_base}{RST}")
        return
    Config.API_BASE = default_base
    Config.CUSTOM_API_BASE = False
    Config.SESSION_ONLY_KEYS.discard("api_base")
    Config.save_config()
    print(f"  {t['bright']}+ Custom API base cleared.{RST}")
    print(f"  {t['dim']}Reverted to {Config.PROVIDER} default: {default_base}{RST}")

def _chmod_config_private():
    """Best-effort chmod 0600 on config.json after any key write — the
    file now holds a credential, so group/world read is unacceptable.
    Never fatal (read-only FS, Windows, exotic ACLs all tolerated)."""
    try:
        os.chmod(Config.CONFIG_FILE, 0o600)
    except Exception:
        pass


def _display_key_state(key):
    """Marker-aware mask for display. libsecret markers show as their
    account name (nothing secret — the real key never touches disk);
    plain keys stay first4...last4 via mask_key. NEVER the full key."""
    k = (key or "").strip() if isinstance(key, str) else ""
    if k.startswith(SECRET_TOOL_MARKER):
        return f"libsecret:{k[len(SECRET_TOOL_MARKER):]}"
    return mask_key(k)


def _provider_key_secure_store(pname, pkey):
    """/provider key <name> <key> --secure — store the real key in
    libsecret (secret-tool), leave only the marker
    "secret-tool:<name>" in config.json. Degrades to the plain store
    (chmod 0600) when secret-tool is absent."""
    t = T()
    pkey = (pkey or "").strip()
    if not pkey:
        print(f"  {t['err']}Empty key — nothing to store.{RST}")
        return
    if not _secret_tool_detect():
        # Degrade: plain config.json store, locked to owner-only.
        print(f"  {t['warn']}libsecret (secret-tool) not found — "
              f"storing in config.json (0600){RST}")
        Config.set_provider_entry(pname, api_key=pkey)
        if pname == (Config.PROVIDER or "").strip():
            Config.API_KEY = pkey
            Config.API_KEYS = [pkey]
            Config.SESSION_ONLY_KEYS.discard("api_key")
        _chmod_config_private()
        print(f"  {t['bright']}+ {pname} key set: {mask_key(pkey)}{RST}")
        return
    ok, detail = _secret_tool_store(pname, pkey)
    if not ok:
        print(f"  {t['err']}secret-tool store failed: {detail}{RST}")
        print(f"  {t['dim']}Fix libsecret, or store in config.json: "
              f"/provider key {pname} <key>{RST}")
        return
    marker = f"{SECRET_TOOL_MARKER}{pname}"
    Config.set_provider_entry(pname, api_key=marker)
    if pname == (Config.PROVIDER or "").strip():
        # Active provider: the marker must reach the request path NOW —
        # ask_ai/build_headers resolve it at request time.
        Config.API_KEY = marker
        Config.API_KEYS = [marker]
        Config.SESSION_ONLY_KEYS.discard("api_key")
        Config.save_config()
    _chmod_config_private()
    print(f"  {t['bright']}+ {pname} key stored in libsecret (secret-tool){RST}")
    print(f"  {t['dim']}config.json keeps only the marker {marker} — the real key "
          f"resolves at request time.{RST}")


def _provider_key_clear_secure(pname):
    """/provider key <name> --clear-secure — remove the credential from
    BOTH stores: libsecret (secret-tool clear) and the marker in
    config.json. A plain (non-marker) key is left alone with a note —
    use the edit wizard's '-' to clear those."""
    t = T()
    if pname not in PROVIDER_REGISTRY:
        viz.status(f"Unknown provider: {pname}", "warning")
        return
    cleared_libsecret = _secret_tool_clear(pname)
    _SECRET_TOOL_CACHE.pop(pname, None)
    _SECRET_TOOL_FAILED.discard(pname)
    reg = PROVIDER_REGISTRY.get(pname) or {}
    _rk = (reg.get("default_key") or "").strip() if isinstance(reg.get("default_key"), str) else ""
    if _rk.startswith(SECRET_TOOL_MARKER):
        Config.set_provider_entry(pname, api_key="")
        if pname == (Config.PROVIDER or "").strip():
            Config.API_KEY = ""
            Config.API_KEYS = []
        _chmod_config_private()
        print(f"  {t['bright']}+ {pname} libsecret credential and marker cleared.{RST}")
        if not cleared_libsecret:
            print(f"  {t['warn']}secret-tool clear failed — the keyring entry may remain.{RST}")
        return
    if cleared_libsecret:
        print(f"  {t['bright']}+ {pname} libsecret credential cleared.{RST}")
        if _rk:
            print(f"  {t['dim']}config.json holds a plain key ({mask_key(_rk)}) — "
                  f"clear it with /provider edit {pname} → key '-'{RST}")
    else:
        print(f"  {t['warn']}No libsecret marker found for {pname}.{RST}")
        if _rk:
            print(f"  {t['dim']}config.json holds a plain key ({mask_key(_rk)}) — "
                  f"clear it with /provider edit {pname} → key '-'{RST}")


def cmd_provider_key(tokens):
    """API-key management behind `/provider key ...`:
        key                      → show every stored key (with fallback counts)
        key <key>                → set the MAIN session key (legacy)
        key <name> <key>         → set/replace one provider's key
        key <name> add <key>     → append a FALLBACK key (Feature 1: the chain
                                   auto-rotates on 429/402 usage limits)
        key <name> <key> --secure     → store via libsecret; config.json keeps
                                   only the marker "secret-tool:<name>"
        key <name> --clear-secure     → remove from libsecret AND config.json"""
    t = T()
    toks = [str(x) for x in (tokens or [])]
    # Trailing --secure flag (the documented form is key <name> <key> --secure)
    secure = bool(toks) and toks[-1] == "--secure"
    if secure:
        toks = toks[:-1]
    if len(toks) == 2 and toks[1] == "--clear-secure":
        # /provider key <name> --clear-secure → drop both stores
        _provider_key_clear_secure(toks[0])
        return
    if secure and len(toks) < 2:
        print(f"  {t['dim']}Usage: provider key <name> <key> --secure{RST}")
        return
    if len(toks) >= 3 and toks[1].lower() in ('add', 'append'):
        if secure:
            print(f"  {t['dim']}--secure applies to the primary key only — "
                  f"usage: provider key <name> <key> --secure{RST}")
            return
        _pname = toks[0]
        _pkey = " ".join(toks[2:])
        if Config.add_provider_key(_pname, _pkey):
            _chain = _row_key_list(PROVIDER_REGISTRY.get(_pname) or {})
            print(f"  {t['bright']}+ {_pname} fallback key added: {mask_key(_pkey)} "
                  f"({len(_chain)} keys total){RST}")
            print(f"  {t['dim']}On 429/402 the next key in the chain is tried automatically.{RST}")
            _chmod_config_private()
        else:
            print(f"  {t['err']}Could not add a key for f'{_pname}' (empty key?){RST}")
        return
    if len(toks) >= 2:
        if secure:
            # key <name> <key> --secure → libsecret store + on-disk marker
            _provider_key_secure_store(toks[0], " ".join(toks[1:]))
            return
        # key <name> <key> → per-provider key (persisted, replaces the chain)
        _pname, _pkey = toks[0], " ".join(toks[1:])
        Config.set_provider_entry(_pname, api_key=_pkey)
        if _pname == (Config.PROVIDER or "").strip():
            # Active provider's key must reach the request path NOW — it used
            # to only update the providers.<name> entry while Config.API_KEY
            # stayed empty, so the very next request 401'd with "NO key was
            # sent".
            Config.API_KEY = _pkey.strip()
            Config.API_KEYS = [_pkey.strip()] if _pkey.strip() else []
            Config.SESSION_ONLY_KEYS.discard("api_key")
            Config.save_config()
            print(f"  {t['bright']}+ {_pname} key set: {mask_key(_pkey)} (active — applies now){RST}")
        else:
            print(f"  {t['bright']}+ {_pname} key set: {mask_key(_pkey)}{RST}")
        _chmod_config_private()
        return
    if len(toks) == 1:
        # key <key> → main key (legacy)
        _pkey = toks[0]
        Config.API_KEY = _pkey.strip()
        Config.API_KEYS = [_pkey.strip()] if _pkey.strip() else []
        Config.SESSION_ONLY_KEYS.discard("api_key")
        Config.save_config()
        _chmod_config_private()
        print(f"  {t['bright']}+ Main API key set: {mask_key(_pkey)}{RST}")
        return
    print(f"  Main key:   {t['bright']}{_display_key_state(Config.API_KEY)}{RST}")
    _sorted = sorted(PROVIDER_REGISTRY.items())
    for _pn, _pr in _sorted:
        _ks = _row_key_list(_pr)
        if _ks:
            _cnt = f" ({len(_ks)} keys)" if len(_ks) > 1 else ""
            print(f"  {_pn:<14} {_display_key_state(_ks[0])}{_cnt}")
    print(f"  {t['dim']}Set: provider key <name> <key>  (per-provider){RST}")
    print(f"  {t['dim']}Add: provider key <name> add <key>  (fallback key){RST}")
    print(f"  {t['dim']}     provider key <key>  (main){RST}")
    print(f"  {t['dim']}     provider key <name> <key> --secure  (libsecret — "
          f"key stays off disk){RST}")
    print(f"  {t['dim']}     provider key <name> --clear-secure  (remove both stores){RST}")


def cmd_provider_list():
    """List all configured providers."""
    t = T()
    lines = []
    for key, prov in PROVIDER_REGISTRY.items():
        marker = f"{t['bright']}*{RST}" if key == Config.PROVIDER else " "
        _ks = _row_key_list(prov)
        # Feature 1: surface the fallback-chain size (e.g. "openrouter (2 keys)")
        _kcnt = f" {t['dim']}({len(_ks)} keys){RST}" if len(_ks) > 1 else ""
        lines.append(f"{marker} {t['primary']}{key:<12}{RST}{_kcnt} "
                     f"{t['dim']}{prov.get('display_name', prov.get('name', ''))}{RST}")
        key_state = _display_key_state(_ks[0]) + (f" (+{len(_ks) - 1} fallback)" if len(_ks) > 1 else "") if _ks else "(no stored key)"
        base_state = prov.get('api_base', '') or "(not set — /provider api {} <url>)".format(key)
        lines.append(f"   {t['dim']}Key: {key_state}   API: {base_state}{RST}")
        lines.append(f"   {t['dim']}Model: {prov.get('model', '')[:40]}{RST}")
        lines.append("")
    lines.append(f"{t['dim']}* = current provider  |  Pick models (main/subagent) with {t['bright']}/model{RST}")
    box("MODEL PROVIDERS", "\n".join(lines), "primary")
    print()
    print(f" {t['bright']}The interactive manager does all of this by number:{RST}")
    print(f"  {t['dim']}Switch / edit / test / remove . {t['bright']}/provider{RST}{t['dim']} (Enter picks, s=switch, e=edit){RST}")
    print(f"  {t['dim']}Add a provider (wizard) ....... {t['bright']}/provider add{RST}")
    print(f"  {t['dim']}Direct: /provider add <name> <api-base> [model] | edit <name> |"
          f" api <name> <url> | key <name> <key> | key <name> add <key>{RST}")
    print(f"  {t['dim']}        /provider test <name> | rm <name> | autoscan (find LAN servers)"
          f" | <name> (open its menu){RST}")

def cmd_provider_remove(name):
    """Remove a provider — or, for built-ins, reset edits to factory defaults."""
    t = T()
    if name not in PROVIDER_REGISTRY:
        viz.status(f"Unknown provider: {name}", "warning")
        return
    if name in _BUILTIN_PROVIDER_DEFAULTS:
        # Built-in: the entry itself stays; drop the user's saved override
        # and restore the factory registration.
        Config.remove_provider_entry(name)
        PROVIDER_REGISTRY[name] = dict(_BUILTIN_PROVIDER_DEFAULTS[name])
        if Config.SUBAGENT_PROVIDER == name:
            Config.SUBAGENT_PROVIDER = ""
        if name == Config.PROVIDER:
            # Active provider: its base/key revert to factory values too.
            reg = PROVIDER_REGISTRY[name]
            base = reg.get("api_base") or ""
            if base:
                Config.API_BASE = base
                Config.CUSTOM_API_BASE = False
            _rk = (reg.get("default_key") or "").strip()
            if _rk:
                Config.API_KEY = _rk
                Config.API_KEYS = _row_key_list(reg)
            else:
                # Factory has no key: the user's old key must not survive
                # a "reset to defaults" — it used to stay active in memory
                # AND as the persisted top-level api_key.
                Config.API_KEY = ""
                Config.API_KEYS = []
            # Bugsweep C19: the MODEL used to survive a factory reset too —
            # 'reset to defaults' kept a custom model wired against the
            # factory base. Restore the factory model.
            _rm = (reg.get("model") or "").strip()
            if _rm:
                Config.MODEL = _rm
            Config.save_config()
        viz.status(f"{name}: edits reset to built-in defaults", "success")
        return
    was_current = (name == Config.PROVIDER)
    Config.remove_provider_entry(name)
    if was_current:
        Config.PROVIDER = ""
        print(f"   {t['warn']}Removed your active provider — pick a model via /model{RST}")
    viz.status(f"Provider removed: {name}", "success")


def _switch_main_provider(name):
    """Make `name` the active provider, wiring base+key the same way /model does."""
    t = T()
    reg = PROVIDER_REGISTRY.get(name) or {}
    model = (reg.get("model") or "").strip()
    if not model:
        # No default model on record — try the live catalog so switching
        # never lands the user on a provider with nothing selected.
        base, key, _m = resolve_runtime(name)
        try:
            _ms = fetch_models_from(base, key, timeout=10)
            if _ms:
                model = _ms[0]["id"]
                print(f"  {t['dim']}No saved model for {name} — taking first from catalog: {model}{RST}")
        except Exception:
            pass
    if model:
        _apply_model_selection(name, model, "main")
    else:
        # Server unreachable AND no saved model: still switch the wiring,
        # the model gets picked once it's up (via /model).
        # Bugsweep C2: the old code kept the PREVIOUS provider's key active
        # AND persisted it top-level — switching to a not-yet-running local
        # server sent the old vendor's credential to it. Mirror the leak
        # guard _apply_model_selection already has: clear key when the new
        # provider has none; blank the model until /model picks one.
        Config.PROVIDER = name
        base = reg.get("api_base") or ""
        if base and base != Config.API_BASE:
            Config.API_BASE = base
            Config.CUSTOM_API_BASE = False
        _rk = (reg.get("default_key") or "").strip()
        if _rk:
            Config.API_KEY = _rk
        else:
            Config.API_KEY = ""
        Config.MODEL = ""
        Config.save_config()
        print(f"  {t['bright']}+ Provider switched: {name}{RST}")
        print(f"  {t['warn']}Its catalog is unreachable — pick a model with /model once it's up.{RST}")


def cmd_setup(input_fn=input):
    """/setup — ONE command from a cold start to a working AI call.

    UX audit 2026-11-24 (flagship fix): the old first-run path was 2-3
    commands + menu navigation + an undocumented ordering rule, and the
    documented order (`/provider key <builtin> <key>` first) was
    provably broken by the registry clobber. This wizard is the single
    recommended entry point: provider preset → key → live test → model
    → switch, all reusing existing tested machinery."""
    t = T()
    print()
    print(f"  {t['bright']}Prism32 setup — get to your first AI call in one command.{RST}")
    print(f"  {t['dim']}Anything you skip keeps its current value; nothing here breaks{RST}")
    print(f"  {t['dim']}an existing working config.{RST}")
    print()

    # 1. Preset list: built-in registry rows (the single source of truth)
    rows = []
    for _pn in sorted(PROVIDER_REGISTRY):
        _pr = PROVIDER_REGISTRY[_pn]
        rows.append((_pn, _pr.get('api_base', ''), _pr.get('model', ''),
                     _pr.get('description', '')))
    print(f"  {t['bright']}Providers:{RST}")
    for i, (pn, base, model, desc) in enumerate(rows, 1):
        _d = f" — {desc[:52]}" if desc else ""
        print(f"   {i:>2}) {t['bright']}{pn:<14}{RST} {base[:44]}{_d}")
    print(f"   {len(rows)+1:>2}) {t['bright']}custom{RST} — any OpenAI-compatible base URL")
    try:
        _sel = input_fn(f"  Select provider [1-{len(rows)+1}] (Enter = current f'{Config.PROVIDER}'): ").strip()
    except (EOFError, KeyboardInterrupt):
        print(f"\n  {t['dim']}Setup cancelled.{RST}")
        return
    if not _sel:
        print(f"  {t['dim']}Keeping current provider f'{Config.PROVIDER}'.{RST}")
        return
    try:
        _idx = int(_sel)
    except ValueError:
        print(f"  {t['dim']}Not a number — setup cancelled.{RST}")
        return
    if _idx < 1 or _idx > len(rows) + 1:
        print(f"  {t['dim']}Out of range — setup cancelled.{RST}")
        return
    if _idx == len(rows) + 1:
        try:
            _base = input_fn("  Base URL (https://host/v1): ").strip()
            _key = input_fn("  API key: ").strip()
            _mname = input_fn("  Model name: ").strip() or "model-name"
        except (EOFError, KeyboardInterrupt):
            print(f"\n  {t['dim']}Setup cancelled.{RST}")
            return
        if not _base:
            print(f"  {t['dim']}No base URL — setup cancelled.{RST}")
            return
        _pname = _dedupe_provider_name("custom")
        Config.set_provider_entry(_pname, api_base=_base, model=_mname, api_key=_key or None)
        PROVIDER_REGISTRY[_pname]["default_key"] = _key
        _apply_model_selection(_pname, _mname, "main")
        print(f"  {t['ok'] if 'ok' in t else t['bright']}You're set: {_mname} on {_pname} — try: hello{RST}")
        return
    pname, base, model, _ = rows[_idx - 1]
    reg = PROVIDER_REGISTRY[pname]

    # 2. Key (cloud providers only — local/ollama skip)
    _needs_key = bool(base) and "127.0.0.1" not in base and "localhost" not in base
    _key = reg.get("default_key") or ""
    if _needs_key:
        try:
            _entered = input_fn(f"  {pname} API key (Enter = keep {mask_key(_key) if _key else 'none'}): ").strip()
        except (EOFError, KeyboardInterrupt):
            print(f"\n  {t['dim']}Setup cancelled.{RST}")
            return
        if _entered:
            _key = _entered
        if _key:
            Config.set_provider_entry(pname, api_key=_key)
        else:
            print(f"  {t['warn']}No key set for {pname} — cloud calls will 401 until you add one.{RST}")

    # 3. Live test
    _rbase, _rkey, _rmodel = resolve_runtime(pname)
    ok, why = check_endpoint_reachable(_rbase)
    if ok:
        print(f"  {t['ok'] if 'ok' in t else t['bright']}✓ {pname} reachable at {_rbase}{RST}")
    else:
        print(f"  {t['warn']}⚠ {pname} unreachable at {_rbase} ({why}) — you can finish setup anyway.{RST}")

    # 4. Model pick (live catalog, Enter = registry default)
    _models = []
    if ok:
        try:
            _models = fetch_models_from(_rbase, _rkey, timeout=12)
        except Exception:
            _models = []
    if _models:
        print(f"  {t['bright']}Models (top 12):{RST}")
        _ids = [m["id"] for m in _models]
        for i, mid in enumerate(_ids[:12], 1):
            print(f"   {i:>2}) {mid}")
        _default = model if model in _ids else (_ids[0] if _ids else model)
        try:
            _m = input_fn(f"  Select model [1-{min(12, len(_ids))}] (Enter = {_default}): ").strip()
        except (EOFError, KeyboardInterrupt):
            _m = ""
        if _m.isdigit() and 1 <= int(_m) <= min(12, len(_ids)):
            model = _ids[int(_m) - 1]
        elif not _m:
            model = _default
        else:
            model = _m
    else:
        model = model or "model-name"
        print(f"  {t['dim']}Catalog unreachable — using model f'{model}'. Change later with /model.{RST}")

    # 5. Switch (applies provider+base+key+model in one pass)
    if _key and _needs_key:
        reg["default_key"] = _key
    _apply_model_selection(pname, model, "main")

    # 6. Optional subagent slot
    if _models:
        try:
            _sub = input_fn("  Use a cheaper model for subagents? (y/N): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            _sub = ""
        if _sub == 'y':
            _cheap = reg.get("cheap_model") or ""
            if not _cheap:
                _cheap_ids = [i for i in _models if any(w in i.lower() for w in ("flash", "mini", "small", "fast", "free"))]
                _cheap = _cheap_ids[0] if _cheap_ids else _ids[0]
            _apply_model_selection(pname, _cheap, "subagent")

    print(f"  {t['ok'] if 'ok' in t else t['bright']}You're set: {model} on {pname} — try: hello{RST}")
    print(f"  {t['dim']}Verify anytime with /provider test{RST}")


def _dedupe_provider_name(base_name):
    """Return base_name, or base_name2/3/… if that key is already taken."""
    if base_name not in PROVIDER_REGISTRY:
        return base_name
    i = 2
    while f"{base_name}{i}" in PROVIDER_REGISTRY:
        i += 1
    return f"{base_name}{i}"


def cmd_provider_test(name):
    """Full connectivity diagnostic for one provider (shared by menu + CLI)."""
    t = T()
    _base, _key, _mdl = resolve_runtime(name)
    print(f"\n  {t['bright']}Provider test: {name}{RST}")
    print(f"  Base: {_base}   Key: {mask_key(_key)}   Model: {_mdl}")
    if not _base:
        print(f"  {t['warn']}No API base set for f'{name}'. Fix: /provider → edit{RST}")
        return
    _ok, _why = check_endpoint_reachable(_base, timeout=5)
    if not _ok:
        print(f"  1. Reachability: {t['warn']}FAIL — {_why}{RST}")
        print(f"  {t['dim']}Is the server running? Start it, then /provider → test again.{RST}")
        return
    print(f"  1. Reachability: {t['bright']}OK{RST}")
    try:
        _ms = fetch_models_from(_base, _key, timeout=15)
        print(f"  2. Auth + models: {t['bright']}OK ({len(_ms)} models){RST}")
        _has_cur = any(m["id"] == _mdl for m in _ms) if _mdl else None
        if _mdl and not _has_cur:
            print(f"  3. Model check: {t['warn']}f'{_mdl}' not in catalog{RST}")
        elif _mdl:
            print(f"  3. Model check: {t['bright']}OK{RST}")
        else:
            print(f"  3. Model check: {t['dim']}(no model set){RST}")
    except urllib.error.HTTPError as _he:
        print(f"  2. Auth + models: {t['warn']}HTTP {_he.code}{RST}")
        if _he.code == 401:
            print(f"  {t['dim']}Key rejected (sent: {mask_key(_key)}). Fix: /provider → edit{RST}")
        else:
            print(f"  {t['dim']}{_he.read().decode(errors='replace')[:120]}{RST}")
    except Exception as _e:
        print(f"  2. Auth + models: {t['warn']}{str(_e)[:100]}{RST}")


def cmd_provider_edit(name, input_fn=input):
    """Prefilled edit wizard: every prompt shows the current value in
    [brackets]; Enter keeps it, typing replaces it, '-' clears (key only).
    After base/key are set, fetches the model catalog and lets the user
    pick a model from the list (or type one)."""
    t = T()
    reg = PROVIDER_REGISTRY.get(name) or {}
    base = (reg.get("api_base") or "").strip()
    key = (reg.get("default_key") or "").strip()
    model = (reg.get("model") or "").strip()
    builtin = name in _BUILTIN_PROVIDER_DEFAULTS

    print(f"\n  {t['bright']}Edit provider: {name}{RST}"
          + (f" {t['dim']}(built-in — edits are saved as an override){RST}" if builtin else ""))
    print(f"  {t['dim']}Enter keeps the [bracketed] value. Type to replace. Key: '-' clears.{RST}")
    try:
        nb = input_fn(rl_prompt(f"  1/3 API base URL [{base or 'unset'}]: ")).strip()
        if nb and nb != base:
            base = nb
        # Strip URL fragments (/#/) that break API calls
        if base:
            _h = base.find('#')
            if _h != -1:
                base = base[:_h]
            _q = base.find('?')
            if _q != -1:
                base = base[:_q]
            base = base.rstrip('/')

        nk = input_fn(rl_prompt(
            f"  2/3 API key [{mask_key(key) if key else 'unset'}]: ")).strip()
        key_changed = bool(nk)
        if nk == "-":
            key = ""
        elif nk:
            key = nk

        # Fetch live model catalog and let user pick (instead of blind text input)
        model = _pick_model_from_catalog(base, key or None, default=model, input_fn=input_fn)

        Config.set_provider_entry(name,
                                  api_base=base or None,
                                  model=model or None,
                                  api_key=key if key_changed else None)
        if key_changed:
            _chmod_config_private()
        print(f"  {t['bright']}+ Saved: {name}{RST}")
        print(f"    {t['dim']}base={base or 'unset'}  key={mask_key(key) if key else 'none'}"
              f"  model={model or 'unset'}{RST}")
        _test = input_fn(rl_prompt("  Test now? [Y/n]: ")).strip().lower()
        if _test in ("", "y", "yes"):
            cmd_provider_test(name)
    except (EOFError, KeyboardInterrupt):
        print(f"\n  {t['dim']}Cancelled — nothing saved.{RST}")


def _pick_model_from_catalog(api_base, api_key=None, default="", input_fn=input,
                             timeout=15):
    """Fetch the provider's live catalog and let the user pick the default
    model right here. Shared by the add wizard and the direct
    `/provider add <name> <base>` path so the flow always goes
    name/base/key → model selection (never back to a menu first).

    Returns the chosen model id, "" when the catalog is unreachable or the
    user skips. Non-numeric input is taken as a typed model name."""
    t = T()
    _ms = []
    try:
        _ms = fetch_models_from(api_base, api_key, timeout=timeout)
    except Exception as _e:
        print(f"  {t['warn']}⚠ Model list failed: {str(_e)[:100]}{RST}")
        print(f"  {t['dim']}If 401: /provider edit <name> → set the key{RST}")
    if not _ms:
        try:
            _typed = input_fn(rl_prompt(
                "  Model name (Enter to skip — pick later with /model): ")).strip()
        except (EOFError, KeyboardInterrupt):
            _typed = ""
        return _typed
    print(f"  {t['bright']}+ Auth + models: OK ({len(_ms)} models){RST}")
    for _i, _m in enumerate(_ms[:10], 1):
        print(f"    {t['primary']}{_i:>2}.{RST} {_m['id']}")
    if len(_ms) > 10:
        print(f"    {t['dim']}… and {len(_ms) - 10} more{RST}")
    _ids = [m["id"] for m in _ms]
    _default = default if default in _ids else _ids[0]
    try:
        _choice = input_fn(rl_prompt(
            f"  Default model (1-{min(10, len(_ms))}, Enter={_default}): ")).strip()
    except (EOFError, KeyboardInterrupt):
        _choice = ""
    if not _choice:
        return _default
    if _choice.isdigit() and 1 <= int(_choice) <= min(10, len(_ms)):
        return _ms[int(_choice) - 1]["id"]
    return _choice  # typed model name


def cmd_provider_add_interactive(input_fn=input):
    """Add wizard: pick a template by number, pick a live server (local or
    LAN-scanned) or enter a URL, key, test, default model — then optionally
    add ANOTHER provider in the same run. One machine serves one model
    (MTP), so multi-server setups add several providers in one pass."""
    t = T()
    presets = [
        ("llama.cpp (local or LAN)", "llamacpp", "http://127.0.0.1:8080/v1", ""),
        ("Ollama", "ollama", "http://127.0.0.1:11434/v1", ""),
        ("LM Studio", "lmstudio", "http://127.0.0.1:1234/v1", ""),
        ("vLLM", "vllm", "http://127.0.0.1:8000/v1", ""),
        ("Jan", "jan", "http://127.0.0.1:1337/v1", ""),
        ("OpenAI-compatible (custom URL)", "custom", "http://localhost:8080/v1", ""),
    ]
    _SERVER_SUGGESTS = ("llamacpp", "ollama", "lmstudio", "vllm", "jan")
    _another = True
    while _another:
      _another = False
      try:
        print(f"\n  {t['bright']}Add a provider — pick a template:{RST}")
        for _i, (_label, _sug, _url, _mdl) in enumerate(presets, 1):
            print(f"   {t['primary']}{_i}.{RST} {_label:<34} {t['dim']}{_url}{RST}")
        _pick = input_fn(rl_prompt(f"  Template 1-{len(presets)} (Enter=1): ")).strip()
        if not _pick:
            _pick = "1"
        if not (_pick.isdigit() and 1 <= int(_pick) <= len(presets)):
            print(f"  {t['dim']}Cancelled.{RST}")
            return
        _label, _sug, _url, _mdl = presets[int(_pick) - 1]

        # Server templates: offer live servers — local probes plus an
        # optional LAN scan — as numbered picks before manual URL entry.
        _default_url = _url
        _default_name = _dedupe_provider_name(_sug)
        if _sug in _SERVER_SUGGESTS:
            _cands = [d for d in detect_local_servers() if d["suggest"] == _sug]
            _scan = input_fn(rl_prompt("  Scan the LAN for remote servers? [y/N]: ")).strip().lower()
            if _scan in ("y", "yes"):
                print(f"  {t['dim']}Scanning {_local_subnet_prefix() or 'the local'}.0/24 ...{RST}")
                _cands += [d for d in detect_lan_servers()
                           if d["suggest"].rsplit("-", 1)[0] == _sug]
            # Same server seen by both the local probe and the LAN scan (or
            # twice on the wire) must appear once — dedupe by ip:port.
            _cands = _dedupe_detected(_cands)
            if _cands:
                print(f"  {t['bright']}Live servers:{RST}")
                for _i, _d in enumerate(_cands, 1):
                    _mname = _detected_models_label(_d["api_base"])
                    _mtag = f"  {t['dim']}models: {_mname}{RST}" if _mname else ""
                    print(f"   {t['primary']}{_i}.{RST} {_d['label']}{_mtag}")
                print(f"   {t['primary']}{len(_cands) + 1}.{RST} Enter a URL manually")
                _sel = input_fn(rl_prompt(
                    f"  Pick 1-{len(_cands) + 1} (Enter=1): ")).strip()
                if not _sel:
                    _sel = "1"
                if _sel.isdigit() and 1 <= int(_sel) <= len(_cands):
                    _c = _cands[int(_sel) - 1]
                    _default_url = _c["api_base"]
                    _default_name = _dedupe_provider_name(_c["suggest"])
                    print(f"  {t['bright']}+ Using {_c['api_base']}{RST}")
                # manual pick (or bad input) falls through to URL prompt below

        _name = _default_name
        _name = input_fn(rl_prompt(f"  Provider name [{_name}]: ")).strip() or _name
        _url = input_fn(rl_prompt(f"  API base URL [{_default_url}]: ")).strip() or _default_url
        _key = input_fn(rl_prompt("  API key (Enter to skip): ")).strip()
        Config.set_provider_entry(_name, api_base=_url, model=_mdl or None,
                                  api_key=_key or None)
        print(f"  {t['bright']}+ Saved: {_name} → {_url}{RST}")

        # UX fix: model selection runs IMMEDIATELY after name/base/key —
        # the old flow skipped it when the server wasn't up yet and looped
        # the user back to the provider menu with no model wired.
        _ok, _why = check_endpoint_reachable(_url, timeout=5)
        if not _ok:
            print(f"  {t['warn']}⚠ Server not reachable ({_why}){RST}")
            print(f"  {t['dim']}Saved anyway — /provider → test once it's up.{RST}")
        _mdl = _pick_model_from_catalog(_url, _key or None, default=_mdl or "",
                                       input_fn=input_fn) or _mdl
        if _mdl:
            Config.set_provider_entry(_name, model=_mdl)
            print(f"  {t['bright']}+ Default model: {_mdl}{RST}")

        _sw = input_fn(rl_prompt(f"  Switch to {_name} now? [Y/n]: ")).strip().lower()
        if _sw in ("", "y", "yes"):
            _switch_main_provider(_name)
        # Multi-server setups: keep adding providers in the same run.
        _again = input_fn(rl_prompt("  Add another provider? [y/N]: ")).strip().lower()
        if _again in ("y", "yes"):
            _another = True
      except (EOFError, KeyboardInterrupt):
        print(f"\n  {t['dim']}Cancelled.{RST}")


def _base_endpoint(url):
    """Comparable (host, port) for an API base. localhost / 127.0.0.1 / ::1
    normalize to the same host so a detection never duplicates a registry
    entry that spell the loop address differently."""
    try:
        u = urllib.parse.urlparse(url if "//" in url else f"http://{url}")
        host = (u.hostname or "127.0.0.1").lower()
        if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
            host = "127.0.0.1"
        return (host, u.port or (443 if u.scheme == "https" else 80))
    except Exception:
        return (url, None)


def _dedupe_detected(detected):
    """Drop duplicate scan hits keyed by ip:port (normalized through
    _base_endpoint so localhost/127.0.0.1 spellings collapse). LAN scan +
    local probe of the same box must list ONE provider, not two."""
    seen = set()
    out = []
    for d in (detected or []):
        ep = _base_endpoint(d.get("api_base") or "")
        if ep in seen:
            continue
        seen.add(ep)
        out.append(d)
    return out


_DETECTED_MODELS_CACHE = {}

def _detected_models_label(api_base, key=None, timeout=0.6):
    """Best-effort model names for a detected (scanned) server, shown
    alongside the provider listing. Cached per ip:port so re-rendering a
    menu never re-probes the catalog; failures render as ''."""
    try:
        ck = _base_endpoint(api_base)
    except Exception:
        ck = api_base
    if ck in _DETECTED_MODELS_CACHE:
        return _DETECTED_MODELS_CACHE[ck]
    names = []
    try:
        for _m in (fetch_models_from(api_base, key, timeout=timeout) or [])[:3]:
            if _m.get("id"):
                names.append(str(_m["id"]))
    except Exception:
        names = []
    label = ", ".join(names) + ("…" if len(names) == 3 else "") if names else ""
    _DETECTED_MODELS_CACHE[ck] = label
    return label


def _provider_menu_rows(detected=None):
    """Rows for the /provider picker: every registry entry first (active
    highlighted), then detected-but-unregistered local servers."""
    rows = []
    for name in sorted(PROVIDER_REGISTRY):
        reg = PROVIDER_REGISTRY[name] or {}
        rows.append({
            "name": name,
            "label": reg.get("display_name") or name,
            "base": (reg.get("api_base") or "").strip(),
            "key": (reg.get("default_key") or ""),
            "model": (reg.get("model") or ""),
            "builtin": name in _BUILTIN_PROVIDER_DEFAULTS,
            "current": name == Config.PROVIDER,
            "detected_new": False,
        })
    seen_bases = {_base_endpoint(r["base"]) for r in rows if r["base"]}
    for d in (detected or []):
        if _base_endpoint(d["api_base"]) in seen_bases:
            continue  # already configurable through a registry entry
        seen_bases.add(_base_endpoint(d["api_base"]))
        rows.append({
            "name": d["suggest"],
            "label": f"{d['label']} @ {normalize_api_base(d['api_base'])}",
            "base": d["api_base"],
            "key": "", "model": "", "builtin": False,
            "current": False, "detected_new": True,
            "suggest": _dedupe_provider_name(d["suggest"]),
        })
    return rows


def _provider_detail(name, input_fn=input):
    """Action menu for one selected provider.

    Selecting a provider makes it ACTIVE immediately (pool UX: providers are
    a pool to mix models across — there is no separate "switch" step)."""
    t = T()
    if name in PROVIDER_REGISTRY and name != Config.PROVIDER:
        _switch_main_provider(name)
    while True:
        reg = PROVIDER_REGISTRY.get(name) or {}
        if not reg and name not in PROVIDER_REGISTRY:
            return  # removed along the way
        base = (reg.get("api_base") or "").strip()
        key = (reg.get("default_key") or "")
        model = (reg.get("model") or "")
        cur = "  " if name != Config.PROVIDER else f"{t['bright']}→{RST}"
        print(f"\n  {t['bright']}{name}{RST} {t['dim']}— {reg.get('display_name', '')}{RST} {cur}")
        print(f"    {t['dim']}base: {base or 'unset'}   key: {mask_key(key) if key else 'none'}"
              f"   model: {model or 'none'}"
              f"{'   [built-in]' if name in _BUILTIN_PROVIDER_DEFAULTS else ''}{RST}")
        try:
            c = input_fn(rl_prompt(
                "  [u]se for subagents  [e]dit  [t]est  "
                "[r]emove/reset  [b]ack: ")).strip().lower()
        except (EOFError, KeyboardInterrupt):
            return
        if c in ("b", "q", ""):
            return
        if c == "u":
            _mdl = (reg.get("model") or "").strip()
            if not _mdl:
                try:
                    _b, _k, _ = resolve_runtime(name)
                    _ms = fetch_models_from(_b, _k, timeout=10)
                    if _ms:
                        _mdl = _ms[0]["id"]
                except Exception:
                    pass
            if _mdl:
                _apply_model_selection(name, _mdl, "subagent")
            else:
                Config.SUBAGENT_PROVIDER = name
                Config.save_config()
                print(f"  {t['bright']}+ Subagent provider: {name}{RST}")
                print(f"  {t['warn']}No model known yet — /model to pick one.{RST}")
            _offer_main_fallback(name, input_fn=input_fn)
            return
        if c == "e":
            cmd_provider_edit(name, input_fn=input_fn)
            # Edit flow already shows summary + test — don't reprint the
            # detail view here, and tell the caller (the provider menu) so
            # it doesn't reprint the provider screen either.
            return True
        elif c == "t":
            cmd_provider_test(name)
        elif c == "r":
            cmd_provider_remove(name)
            if name not in PROVIDER_REGISTRY:
                return  # deleted — fall back to the picker


def cmd_provider_menu(input_fn=input, detect_fn=detect_local_servers):
    """Interactive /provider: pick by number, then switch / edit / test /
    remove. Local servers are auto-detected and offered for one-keystroke
    setup; [l]an scans the /24 for remote llama.cpp/ollama/vllm boxes so
    several one-model servers can each become their own provider."""
    t = T()
    lan_found = []
    while True:
        detected = []
        try:
            detected = detect_fn() or []
        except Exception:
            pass
        rows = _provider_menu_rows(_dedupe_detected(detected + lan_found))
        print(f"\n {t['bright']}MODEL PROVIDERS{RST}"
              f" {t['dim']}— current: {Config.PROVIDER or 'none'}{RST}")
        print(f" {'─' * 62}")
        for _i, r in enumerate(rows, 1):
            cur = f"{t['bright']}*{RST}" if r["current"] else " "
            extra = ""
            if r.get("detected_new"):
                extra = f"  {t['warn']}● detected — not configured yet{RST}"
                _mname = _detected_models_label(r["base"], r.get("key") or None)
                if _mname:
                    extra += f"  {t['dim']}models: {_mname}{RST}"
            elif r["builtin"]:
                extra = f"  {t['dim']}[built-in]{RST}"
            keystate = mask_key(r["key"]) if r["key"] else "-"
            print(f" {cur} {t['primary']}{_i:>2}.{RST} {t['bright']}{r['name']:<14}{RST}"
                  f" {t['dim']}{keystate:>11}  {r['base'] or '(no url)'}{RST}{extra}")
        print(f" {'─' * 62}")
        try:
            c = input_fn(rl_prompt(
                f"  Select 1-{len(rows)}, [a]dd, [s]warm, [l]an scan, [r]escan, [q]uit: ")).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if c in ("q", "quit", ""):
            return
        if c == "a":
            cmd_provider_add_interactive(input_fn=input_fn)
            continue
        if c in ("s", "swarm"):
            # [s]warm: set up the whole swarm from all providers in one
            # pass (scan + configured → main + subagent pool).
            cmd_swarm("", input_fn=input_fn)
            continue
        if c in ("l", "lan"):
            print(f"  {t['dim']}Scanning {_local_subnet_prefix() or 'the local'}.0/24 for servers...{RST}")
            try:
                lan_found = detect_lan_servers() or []
            except Exception as _e:
                lan_found = []
                print(f"  {t['warn']}LAN scan failed: {_e}{RST}")
            if lan_found:
                print(f"  {t['bright']}+ {len(lan_found)} LAN server(s) found — pick one below.{RST}")
            else:
                print(f"  {t['dim']}No LAN servers found.{RST}")
            continue
        if c == "r":
            continue  # loop re-probes
        if not c.isdigit() or not (1 <= int(c) <= len(rows)):
            print(f"  {t['dim']}Choose a number 1-{len(rows)}, a, s, r, or q.{RST}")
            continue
        row = rows[int(c) - 1]
        if row.get("detected_new"):
            _name = row["suggest"]
            print(f"\n  {t['bright']}{row['label']}{RST}")
            try:
                _ans = input_fn(rl_prompt(
                    "  Configure & switch to it now? [Y/n]: ")).strip().lower()
            except (EOFError, KeyboardInterrupt):
                continue
            if _ans in ("", "y", "yes"):
                Config.set_provider_entry(_name, api_base=row["base"])
                _switch_main_provider(_name)
            continue
        # A finished edit flow already showed its summary + test output —
        # break instead of looping back to a second render of the provider
        # screen (double-print bug). Other actions ([b]ack/[t]est) return
        # falsy and keep the menu loop intact.
        if _provider_detail(row["name"], input_fn=input_fn):
            break


def cmd_image(args_str):
    """Load an image from file or URL and return multimodal content list.
    Returns None on error, or a content list suitable for OpenAI API messages."""
    if not args_str:
        t = T()
        print(f"  {t['dim']}Usage: image <file_or_url> [prompt text]{RST}")
        print(f"  {t['dim']}  Loads an image and sends it to the AI with optional prompt.{RST}")
        return None
    
    parts = args_str.split(None, 1)
    path = parts[0]
    prompt = parts[1] if len(parts) > 1 else "What's in this image?"
    t = T()
    
    try:
        if path.startswith(('http://', 'https://')):
            print(f"  {t['dim']}Downloading image...{RST}")
            req = urllib.request.Request(path, headers=PRISM32_DEFAULT_HEADERS)
            # 120s: large photos over tethered/device networks died at 30s
            # (timers audit 2026-11).
            with urlopen_with_ssl(req, timeout=120) as r:
                data = r.read()
            ext = os.path.splitext(path.split('?')[0])[1].lower()
        else:
            path = os.path.expanduser(path)
            if not os.path.isfile(path):
                print(f"  {t['err']}File not found: {path}{RST}")
                return None
            with open(path, 'rb') as f:
                data = f.read()
            ext = os.path.splitext(path)[1].lower()
        
        mime_map = {
            '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
            '.png': 'image/png', '.gif': 'image/gif',
            '.webp': 'image/webp', '.bmp': 'image/bmp',
            '.tiff': 'image/tiff', '.tif': 'image/tiff',
        }
        mime = mime_map.get(ext, 'image/png')
        b64 = base64.b64encode(data).decode('ascii')
        data_uri = f"data:{mime};base64,{b64}"
        
        size_mb = len(data) / (1024 * 1024)
        print(f"  {t['bright']}+ Image: {os.path.basename(path)} ({size_mb:.1f} MB){RST}")
        if size_mb > 20:
            print(f"  {t['warn']}Large image may exceed model context limits{RST}")
        
        return [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": data_uri}}
        ]
    except Exception as e:
        print(f"  {t['err']}Error loading image: {e}{RST}")
        return None

if __name__ == '__main__':
    main()
