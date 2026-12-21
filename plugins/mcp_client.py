"""MCP (Model Context Protocol) client plugin for Prism32.

Registers /mcp: register STDIO or HTTP MCP servers, list their tools,
and call them from the REPL, execute blocks, or subagents.

- JSON-RPC 2.0 over Content-Length-framed stdio (LSP-style headers) or
  plain HTTP POST (with an SSE response fallback).
- Full MCP handshake per spec 2024-11-05: initialize + capabilities +
  clientInfo, then notifications/initialized before tool calls.
- Tools list cached per server with a 5-minute TTL; registered tool
  names are advertised in the agent's system context (rebuilt on
  /mcp add/remove) so the AI knows they exist.
- 20s bounded wait per call; a crashed STDIO server is marked
  disconnected and the next call respawns it.
- Degrades honestly: missing commands, dead servers, bad JSON, and
  timeouts all print clear errors — the session never crashes.

Pure Python 3.7 stdlib. No import-time side effects.
"""
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import queue
import urllib.error
import urllib.request

__all__ = ["cmd_mcp", "register", "on_boot", "on_shutdown"]

# ── Constants ─────────────────────────────────────────────────
MCP_PROTOCOL_VERSION = "2024-11-05"
MCP_CALL_TIMEOUT = 20.0        # seconds per JSON-RPC call (tests tighten this)
TOOLS_TTL = 300.0              # tools-list cache lifetime (5 minutes)
MAX_FRAME_BYTES = 8 * 1024 * 1024   # refuse absurd Content-Length headers
MAX_CALL_OUTPUT = 4000        # visible chars of a tool result before truncation
MAX_SERVERS = 64

USAGE_CONTEXT = """MCP client (Model Context Protocol) plugin available:
- /mcp add <name> <command...>: register a STDIO MCP server (full launch command with args).
- /mcp add <name> <url>: register an HTTP MCP server.
- /mcp list: show registered servers and connection state.
- /mcp remove <name>: unregister a server.
- /mcp tools <name>: list that server's tools (name, description, argument schema).
- /mcp call <name> <tool> <json-args>: call a tool, e.g. /mcp call fs read_file {"path": "/tmp/x"}.
Use MCP tools when a registered tool fits the task instead of shelling out manually.
"""

_CTX_TAG = "MCP client (Model Context Protocol) plugin available:"
_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]*$')

api = None                    # PluginAPI — set by register()/on_boot()

_SERVERS = {}                 # name -> {"command": [...]} | {"url": str}
                               # (+ cached "tools" list and "tools_ts")
_CONNECTIONS = {}             # name -> StdioServer | HttpServer
_LOCK = threading.RLock()     # guards _SERVERS / _CONNECTIONS


def _call_timeout():
    """Current per-call timeout (module global so tests can tighten it)."""
    try:
        return max(1.0, float(MCP_CALL_TIMEOUT))
    except (TypeError, ValueError):
        return 20.0


def _bold(s):
    return "\x1b[1m" + str(s) + "\x1b[0m"


def _dim(s):
    return "\x1b[2m" + str(s) + "\x1b[0m"


# ── Persistence (mcp_servers.json next to prism32's config.json) ──

def _servers_file():
    """mcp_servers.json beside prism32's config.json (same resolved
    home). Falls back to ~/.prism32/ when the plugin runs standalone."""
    cfg_file = ""
    try:
        if api is not None:
            cfg_file = getattr(api.config, "CONFIG_FILE", "") or ""
    except Exception:
        cfg_file = ""
    base = os.path.dirname(cfg_file) if cfg_file else os.path.join(
        os.path.expanduser("~"), ".prism32")
    return os.path.join(base, "mcp_servers.json")


def _load_servers():
    """Read mcp_servers.json into _SERVERS. Missing/corrupt file → empty
    registry (never raises)."""
    global _SERVERS
    servers = {}
    try:
        with open(_servers_file(), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for name, rec in data.items():
                if not isinstance(rec, dict):
                    continue
                command = [str(c) for c in (rec.get("command") or []) if str(c)]
                url = str(rec.get("url") or "").strip()
                if not command and not url:
                    continue
                try:
                    tools_ts = float(rec.get("tools_ts") or 0.0)
                except (TypeError, ValueError):
                    tools_ts = 0.0
                entry = {"command": command, "url": url,
                         "tools": _clean_tools(rec.get("tools")),
                         "tools_ts": tools_ts}
                servers[str(name)] = entry
    except (OSError, ValueError):
        pass
    _SERVERS = servers
    return _SERVERS


def _clean_tools(tools):
    """Keep only usable {name, description, inputSchema} entries."""
    out = []
    if isinstance(tools, list):
        for t in tools:
            if isinstance(t, dict) and t.get("name"):
                out.append({"name": str(t.get("name")),
                            "description": str(t.get("description") or ""),
                            "inputSchema": t.get("inputSchema")
                            if isinstance(t.get("inputSchema"), dict) else {}})
    return out


def _save_servers():
    """Persist _SERVERS to mcp_servers.json (best-effort)."""
    try:
        path = _servers_file()
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(_SERVERS, f, indent=2)
    except Exception:
        pass


def _spawn_env():
    """Full child-process env from the host plugin API (ROOT_PASS +
    DISPLAY discovery); plain os.environ when standalone."""
    try:
        if api is not None and hasattr(api, "spawn_env"):
            return api.spawn_env()
    except Exception:
        pass
    return dict(os.environ)


# ── Content-Length framing (LSP-style) ───────────────────────

def _write_frame(stream, obj):
    """Write one JSON-RPC message as a Content-Length framed body."""
    body = json.dumps(obj).encode("utf-8")
    stream.write(b"Content-Length: " + str(len(body)).encode("ascii")
                 + b"\r\n\r\n" + body)
    stream.flush()


def _read_frame(stream):
    """Read one Content-Length framed JSON body. Returns the parsed
    object, or None on EOF/malformed frame. Blocking (runs on a
    dedicated reader thread)."""
    length = None
    while True:
        line = stream.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            if length is not None:
                break        # blank line ends the header block
            continue         # tolerate leading blank lines
        if b":" in line:
            k, v = line.split(b":", 1)
            if k.strip().lower() == b"content-length":
                try:
                    length = int(v.strip())
                except ValueError:
                    length = None
    if length is None or length < 0 or length > MAX_FRAME_BYTES:
        return None
    body = b""
    while len(body) < length:
        chunk = stream.read(length - len(body))
        if not chunk:
            return None     # EOF mid-body
        body += chunk
    try:
        return json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        return None


# ── STDIO transport ──────────────────────────────────────────

class StdioServer:
    """One STDIO MCP server subprocess: spawn, handshake, framed
    request/response. A dedicated reader thread parses frames into a
    queue; requests wait on the queue with a bounded timeout and match
    responses by JSON-RPC id. Crashes mark the server dead; the next
    request respawns it."""

    def __init__(self, name, command):
        self.name = name
        self.command = [str(c) for c in (command or [])]
        self.proc = None
        self.lock = threading.Lock()   # one in-flight request at a time
        self._frames = queue.Queue()   # (generation, frame-or-None)
        self._gen = 0
        self._next_id = 1
        self._last_stderr = ""
        self.server_info = {}
        self.alive = False
        self.error = ""

    # -- lifecycle ------------------------------------------------

    def close(self):
        """Terminate the subprocess and drop transport state."""
        self.alive = False
        proc, self.proc = self.proc, None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except Exception:
                        proc.kill()
                        try:
                            proc.wait(timeout=2)
                        except Exception:
                            pass
                else:
                    try:
                        proc.wait(timeout=2)
                    except Exception:
                        pass
            except Exception:
                pass

    def _spawn(self):
        """Launch the subprocess + reader threads. Returns (ok, error)."""
        if not self.command:
            return False, "empty command"
        exe = self.command[0]
        if not os.path.isfile(exe) and not shutil.which(exe):
            # Clear degrade: command missing → dormant, never a crash.
            self.error = f"command not found: {exe}"
            return False, self.error
        try:
            self.proc = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=_spawn_env())
        except OSError as e:
            self.error = f"could not start {exe}: {e}"
            return False, self.error
        self._gen += 1
        self._last_stderr = ""
        gen = self._gen
        threading.Thread(target=self._read_loop, args=(gen,),
                         daemon=True).start()
        threading.Thread(target=self._drain_stderr, daemon=True).start()
        self.alive = True
        self.error = ""
        return True, ""

    def _read_loop(self, gen):
        """Reader thread: parsed frames → queue; EOF → sentinel."""
        try:
            while True:
                frame = _read_frame(self.proc.stdout)
                if frame is None:
                    break
                self._frames.put((gen, frame))
        except Exception:
            pass
        finally:
            try:
                self._frames.put((gen, None))
            except Exception:
                pass

    def _drain_stderr(self):
        """Keep stderr empty (deadlock guard) and remember the last line
        for crash diagnostics."""
        try:
            while True:
                line = self.proc.stderr.readline()
                if not line:
                    return
                text = line.decode("utf-8", errors="replace").strip()
                if text:
                    self._last_stderr = text[-200:]
        except Exception:
            pass

    def connect(self):
        """Ensure spawned + MCP-initialized. Returns (ok, error)."""
        if self.alive and self.proc is not None and self.proc.poll() is None:
            return True, ""
        self.close()
        ok, err = self._spawn()
        if not ok:
            return False, err
        result, err = self._roundtrip("initialize", {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {"roots": {"listChanged": False}},
            "clientInfo": {"name": "prism32", "version": "7.9"},
        })
        if err:
            self.close()
            return False, f"initialize failed: {err}"
        if isinstance(result, dict):
            self.server_info = result.get("serverInfo") or {}
        # notifications/initialized — a notification: no response expected.
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return True, ""

    def _send(self, msg):
        try:
            _write_frame(self.proc.stdin, msg)
            return True
        except Exception as e:
            self.alive = False
            self.error = f"write failed: {e}"
            return False

    def _roundtrip(self, method, params, timeout=None):
        """One request/response exchange on an ALREADY-SPAWNED process.
        Returns (result, error)."""
        timeout = _call_timeout() if timeout is None else timeout
        msg = {"jsonrpc": "2.0", "id": self._next_id,
               "method": method, "params": params or {}}
        self._next_id += 1
        if not self._send(msg):
            return None, self.error
        deadline = time.monotonic() + timeout
        gen = self._gen
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # Treat a timeout as a dead connection: the next call
                # respawns fresh instead of waiting behind a wedged pipe.
                self.alive = False
                self.error = f"timed out after {int(timeout)}s"
                return None, (f"MCP call to '{self.name}' timed out after "
                              f"{int(timeout)}s (method {method})")
            try:
                fgen, frame = self._frames.get(
                    timeout=min(remaining, 0.25))
            except queue.Empty:
                if self.proc is None or self.proc.poll() is not None:
                    code = self.proc.returncode if self.proc else "?"
                    self.alive = False
                    detail = f" (stderr: {self._last_stderr})" if self._last_stderr else ""
                    self.error = f"server exited (code {code})"
                    return None, (f"MCP server '{self.name}' exited "
                                  f"(code {code}){detail}")
                continue
            if fgen != gen:
                continue           # stale frame from a previous process
            if frame is None:
                self.alive = False
                detail = f" (stderr: {self._last_stderr})" if self._last_stderr else ""
                self.error = "connection closed"
                return None, (f"MCP server '{self.name}' closed the "
                              f"connection{detail}")
            if not isinstance(frame, dict):
                continue           # malformed payload — keep waiting
            if frame.get("id") == msg["id"] and ("result" in frame
                                                 or "error" in frame):
                if "error" in frame and frame["error"] is not None:
                    e = frame["error"]
                    return None, (f"JSON-RPC error {e.get('code', '')}: "
                                  f"{e.get('message', 'unknown error')}")
                return frame.get("result"), ""
            if "method" in frame and "id" in frame:
                # Server-initiated request (roots/list, sampling, ...):
                # politely decline so it doesn't stall the handshake.
                self._send({"jsonrpc": "2.0", "id": frame["id"],
                            "error": {"code": -32601,
                                      "message": "not supported by prism32 mcp client"}})
            # anything else: a stray notification — keep waiting

    def request(self, method, params=None, timeout=None):
        """Public entry: connect if needed, then one round trip.
        Returns (result, error_message)."""
        with self.lock:
            ok, err = self.connect()
            if not ok:
                return None, err
            return self._roundtrip(method, params, timeout=timeout)

    def state(self):
        """Connection state for /mcp list."""
        if self.alive and self.proc is not None and self.proc.poll() is None:
            return "connected"
        if self.error:
            return f"disconnected ({self.error})"
        return "disconnected"


# ── HTTP transport ────────────────────────────────────────────

def _parse_http_body(raw, want_id):
    """Parse a JSON-RPC HTTP response body: plain JSON, a JSON batch,
    or an SSE `data:` stream (some MCP servers answer event-stream).
    Returns the matching message dict or None."""
    raw = (raw or "").strip()
    if raw:
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if isinstance(data, dict):
            return data
        if isinstance(data, list) and data:
            for item in data:
                if isinstance(item, dict) and item.get("id") == want_id:
                    return item
            return data[0] if isinstance(data[0], dict) else None
    found = None
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("id") == want_id:
            return obj
        if found is None and ("result" in obj or "error" in obj):
            found = obj
    return found


class HttpServer:
    """One HTTP MCP server: every JSON-RPC call is a plain POST;
    responses are JSON (with an SSE fallback). Stateless per call, so
    'connection' just means the last handshake succeeded."""

    def __init__(self, name, url):
        self.name = name
        self.url = str(url or "")
        self.lock = threading.Lock()
        self._next_id = 1
        self.server_info = {}
        self.alive = False
        self.error = ""

    def close(self):
        self.alive = False

    def _post(self, msg, timeout):
        """One POST. Returns (frame_dict_or_None, error)."""
        data = json.dumps(msg).encode("utf-8")
        req = urllib.request.Request(
            self.url, data=data, method="POST",
            headers={"Content-Type": "application/json",
                     "Accept": "application/json, text/event-stream",
                     "User-Agent": "Prism32-MCP/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                ctype = (resp.headers.get("Content-Type") or "").lower()
            self.error = ""
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", errors="replace")[:150]
            except Exception:
                pass
            self.error = f"HTTP {e.code}"
            return None, (f"HTTP {e.code} from MCP server '{self.name}'"
                          + (f": {detail}" if detail else ""))
        except Exception as e:
            self.error = str(e)[:120]
            return None, f"MCP HTTP request to '{self.name}' failed: {self.error}"
        frame = _parse_http_body(raw, msg.get("id"))
        if not isinstance(frame, dict):
            self.error = "unparseable response"
            return None, (f"unparseable response from MCP server "
                          f"'{self.name}' (content-type {ctype or 'unknown'})")
        return frame, ""

    def _roundtrip(self, method, params, timeout=None):
        timeout = _call_timeout() if timeout is None else timeout
        msg = {"jsonrpc": "2.0", "id": self._next_id,
               "method": method, "params": params or {}}
        self._next_id += 1
        frame, err = self._post(msg, timeout)
        if err:
            return None, err
        if frame.get("error") is not None and "error" in frame:
            e = frame["error"] or {}
            return None, (f"JSON-RPC error {e.get('code', '')}: "
                          f"{e.get('message', 'unknown error')}")
        return frame.get("result"), ""

    def connect(self):
        """MCP handshake over HTTP: initialize + notifications/initialized."""
        result, err = self._roundtrip("initialize", {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {"roots": {"listChanged": False}},
            "clientInfo": {"name": "prism32", "version": "7.9"},
        })
        if err:
            self.alive = False
            return False, f"initialize failed: {err}"
        self.alive = True
        self.error = ""
        if isinstance(result, dict):
            self.server_info = result.get("serverInfo") or {}
        # Notification: fire-and-forget POST (202/empty bodies are fine).
        try:
            self._post({"jsonrpc": "2.0",
                        "method": "notifications/initialized"}, 10)
        except Exception:
            pass
        return True, ""

    def request(self, method, params=None, timeout=None):
        with self.lock:
            ok, err = self.connect() if not self.alive else (True, "")
            if not ok:
                return None, err
            return self._roundtrip(method, params, timeout=timeout)

    def state(self):
        if self.alive:
            return "connected"
        if self.error:
            return f"disconnected ({self.error})"
        return "disconnected"


# ── Registry / connections ────────────────────────────────────

def _get_connection(name):
    """Connection object for a registered server (created on demand)."""
    rec = _SERVERS.get(name)
    if rec is None:
        return None
    conn = _CONNECTIONS.get(name)
    if conn is None:
        if rec.get("url"):
            conn = HttpServer(name, rec["url"])
        else:
            conn = StdioServer(name, rec.get("command") or [])
        _CONNECTIONS[name] = conn
    return conn


def _drop_connection(name):
    """Forget (and stop) a server's connection."""
    conn = _CONNECTIONS.pop(name, None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def _server_request(name, method, params=None, timeout=None):
    """One JSON-RPC call on a registered server (connects if needed).
    Returns (result, error)."""
    with _LOCK:
        if name not in _SERVERS:
            return None, f"no MCP server named '{name}' — see /mcp list"
        conn = _get_connection(name)
    if conn is None:
        return None, f"no MCP server named '{name}' — see /mcp list"
    try:
        return conn.request(method, params, timeout=timeout)
    except Exception as e:  # never let a plugin crash the session
        return None, f"MCP request failed: {str(e)[:150]}"


def _cache_fresh(rec):
    """True when the cached tools list is within its TTL."""
    try:
        return bool(rec.get("tools")) and \
            (time.time() - float(rec.get("tools_ts") or 0.0)) < TOOLS_TTL
    except (TypeError, ValueError):
        return False


def _fetch_tools(name):
    """Fresh tools/list from a server (connect + handshake).
    Returns (ok, tools_list_or_error). Caches + persists on success."""
    result, err = _server_request(name, "tools/list", {})
    if err:
        return False, err
    tools = _clean_tools((result or {}).get("tools"))
    with _LOCK:
        rec = _SERVERS.get(name)
        if rec is not None:
            rec["tools"] = tools
            rec["tools_ts"] = time.time()
            _save_servers()
    return True, tools


def _tool_summaries(rec):
    """Compact 'name — description' list for context advertising."""
    out = []
    for t in rec.get("tools") or []:
        if t.get("name"):
            desc = (t.get("description") or "").strip()
            out.append(t["name"] + (f" ({desc.splitlines()[0][:80]})"
                                    if desc else ""))
    return out


# ── Agent-context advertising ─────────────────────────────────

def _current_context():
    """The full injected context string: static usage + every
    registered server and its (cached) tool names, so the AI knows the
    tools exist and how to call them."""
    lines = [USAGE_CONTEXT.rstrip()]
    with _LOCK:
        servers = dict(_SERVERS)
    if servers:
        lines.append("Registered MCP servers (call tools with "
                     "/mcp call <server> <tool> <json-args>):")
        for name in sorted(servers):
            rec = servers[name]
            where = ("stdio: " + " ".join(rec.get("command") or [])
                     if rec.get("command") else rec.get("url", ""))
            tools = _tool_summaries(rec)
            if tools:
                lines.append(f"- {name} ({where}): " + "; ".join(tools))
            else:
                lines.append(f"- {name} ({where}): tools not listed yet — "
                             f"run /mcp tools {name}")
    else:
        lines.append("No MCP servers registered yet — add one with "
                     "/mcp add <name> <command...>.")
    return "\n".join(lines) + "\n"


def _rebuild_context():
    """Swap our advertisement in the agent's system context: strip our
    previous chunk from the host's plugin-context list (matched by its
    tag line), then inject the fresh one built from the registry.
    Falls back to a no-op when the host internals are unreachable
    (standalone/test use — callers can still read _current_context())."""
    fresh = _current_context()
    try:
        cfg = api.config if api is not None else None
        mod = sys.modules.get(getattr(cfg, "__module__", "")) if cfg is not None else None
        hooks = getattr(mod, "_PluginHooks", None)
        extra = getattr(hooks, "_extra_context", None)
        if isinstance(extra, list):
            # Tagged swap — never touch other plugins' chunks.
            extra[:] = [c for c in extra
                        if not (isinstance(c, str) and c.startswith(_CTX_TAG))]
    except Exception:
        pass
    if api is not None:
        try:
            api.inject_context(fresh)
        except Exception:
            pass


# ── Command handlers ──────────────────────────────────────────

def _usage():
    print("  Usage: /mcp <subcommand> [args]")
    print("    /mcp add <name> <command...>   register a STDIO MCP server (command + args)")
    print("    /mcp add <name> <url>          register an HTTP MCP server")
    print("    /mcp list                      registered servers + connection state")
    print("    /mcp remove <name>             unregister a server")
    print("    /mcp tools <name>              list a server's tools (name, description, schema)")
    print('    /mcp call <name> <tool> <json-args>   call a tool, e.g. '
          '/mcp call fs read_file {"path": "/tmp/x"}')
    print(_dim("All subcommands work from execute blocks and subagents; "
               "output is printed (no prompts)."))


def _cmd_add(rest):
    parts = rest.split(None, 1)
    if len(parts) < 2:
        print("  Usage: /mcp add <name> <command...>  |  /mcp add <name> <url>")
        return
    name, target = parts[0].strip(), parts[1].strip()
    if not _NAME_RE.match(name):
        print(f"  Invalid server name '{name}' — use letters, digits, '.', '_', '-'.")
        return
    if target.lower().startswith(("http://", "https://")):
        rec = {"command": [], "url": target, "tools": [], "tools_ts": 0.0}
        kind = f"http {target}"
    else:
        try:
            command = shlex.split(target)
        except ValueError:
            command = target.split()
        command = [c for c in command if c]
        if not command:
            print("  Usage: /mcp add <name> <command...>  (empty command)")
            return
        exe = command[0]
        if not os.path.isfile(exe) and not shutil.which(exe):
            # Degrade: clear error, nothing registered, session intact.
            print(f"  command not found: {exe} — server '{name}' NOT registered.")
            print(_dim("Check the binary/path with `which`, then /mcp add again."))
            return
        rec = {"command": command, "url": "", "tools": [], "tools_ts": 0.0}
        kind = "stdio " + " ".join(command)
    with _LOCK:
        if len(_SERVERS) >= MAX_SERVERS and name not in _SERVERS:
            print(f"  MCP server limit reached ({MAX_SERVERS}) — remove one first.")
            return
        replaced = name in _SERVERS
        _drop_connection(name)
        _SERVERS[name] = rec
        _save_servers()
    print(f"  + Registered MCP server '{name}' ({kind})"
          + (" — replaced previous entry" if replaced else ""))
    # Connect + fetch tools now so the agent context can advertise them.
    ok, tools_or_err = _fetch_tools(name)
    if ok:
        print(f"    {len(tools_or_err)} tool(s): "
              + ", ".join(t['name'] for t in tools_or_err))
    else:
        print(_dim(f"    registered, but tools/list failed: {tools_or_err}"))
        print(_dim(f"    Prism32 will retry on the next /mcp tools {name} or call."))
    _rebuild_context()


def _cmd_list():
    with _LOCK:
        servers = dict(_SERVERS)
    if not servers:
        print("  No MCP servers registered.")
        print(_dim("Add one: /mcp add <name> <command...>  or  /mcp add <name> <url>"))
        return
    print(f"  MCP servers ({os.path.basename(_servers_file())}):")
    for name in sorted(servers):
        rec = servers[name]
        conn = _CONNECTIONS.get(name) if name in _CONNECTIONS else None
        state = conn.state() if conn is not None else "dormant (not connected yet)"
        where = (("stdio: " + " ".join(rec.get("command") or []))
                 if rec.get("command") else rec.get("url", ""))
        ntools = len(rec.get("tools") or [])
        tools_note = f", {ntools} tool(s) cached" if ntools else ""
        print(f"  * {name:<16} {where}")
        print(_dim(f"    {state}{tools_note}"))


def _cmd_remove(rest):
    name = rest.strip()
    if not name:
        print("  Usage: /mcp remove <name>")
        return
    with _LOCK:
        if name not in _SERVERS:
            print(f"  No MCP server named '{name}' — see /mcp list.")
            return
        del _SERVERS[name]
        _drop_connection(name)
        _save_servers()
    print(f"  + Removed MCP server '{name}'.")
    _rebuild_context()


def _print_tool_entry(idx, tool):
    desc = " ".join((tool.get("description") or "").split()) or "(no description)"
    print(f"  {idx:>2}. {_bold(tool.get('name', '?'))} — {desc[:160]}")
    schema = tool.get("inputSchema") or {}
    try:
        compact = json.dumps(schema, separators=(",", ":"), sort_keys=True)
    except (TypeError, ValueError):
        compact = str(schema)
    if len(compact) > 240:
        compact = compact[:240] + "...}"
    print(_dim(f"      args: {compact}"))


def _cmd_tools(rest):
    name = rest.strip()
    if not name:
        print("  Usage: /mcp tools <name>")
        return
    with _LOCK:
        rec = _SERVERS.get(name)
        stale_tools = list(rec.get("tools") or []) if rec else []
        fresh = _cache_fresh(rec) if rec else False
    if rec is None:
        print(f"  No MCP server named '{name}' — see /mcp list.")
        return
    if not fresh:
        ok, tools_or_err = _fetch_tools(name)
        if ok:
            stale_tools = tools_or_err
        else:
            print(f"  tools/list failed: {tools_or_err}")
            if stale_tools:
                print(_dim(f"  showing the stale cached list (last fetch "
                           f"{int(time.time() - float(rec.get('tools_ts') or 0))}s ago):"))
            else:
                return
    else:
        print(_dim(f"  (cached, {int(TOOLS_TTL - (time.time() - float(rec.get('tools_ts') or 0)))}s fresh)"))
    if not stale_tools:
        print(f"  Server '{name}' exposes no tools.")
        return
    print(f"  MCP tools on '{name}' ({len(stale_tools)}):")
    for i, tool in enumerate(stale_tools, 1):
        _print_tool_entry(i, tool)


def _cmd_call(rest):
    parts = rest.split(None, 2)
    if len(parts) < 2:
        print('  Usage: /mcp call <name> <tool> <json-args>   e.g. /mcp call fs read_file {"path": "/tmp/x"}')
        return
    name, tool = parts[0].strip(), parts[1].strip()
    args_json = parts[2].strip() if len(parts) > 2 else ""
    args = {}
    if args_json:
        try:
            args = json.loads(args_json)
        except ValueError as e:
            print(f"  Invalid JSON arguments for tool '{tool}': {e}")
            print(_dim('  Pass a JSON object, e.g. {"path": "/tmp/x"} — '
                      "the call was NOT sent."))
            return
        if not isinstance(args, dict):
            print(f"  Tool arguments must be a JSON object "
                  f"(got {type(args).__name__}) — the call was NOT sent.")
            return
    result, err = _server_request(
        name, "tools/call", {"name": tool, "arguments": args})
    if err:
        print(f"  MCP call failed: {err}")
        return
    if not isinstance(result, dict):
        print(f"  {tool}: (no result)")
        return
    content = result.get("content") or []
    texts = []
    n_other = 0
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            texts.append(str(item.get("text") or ""))
        else:
            n_other += 1
    text = "\n".join(t for t in texts if t != "")
    if not text and isinstance(result.get("structuredContent"), dict):
        try:
            text = json.dumps(result["structuredContent"],
                               indent=2, sort_keys=True)
        except (TypeError, ValueError):
            text = ""
    if result.get("isError"):
        print(f"  {_bold('[tool error]')} {tool}:")
    else:
        print(f"  {tool}:")
    if text:
        if len(text) > MAX_CALL_OUTPUT:
            print("  " + text[:MAX_CALL_OUTPUT].replace("\n", "\n  "))
            print(_dim(f"  ... output truncated ({MAX_CALL_OUTPUT} of "
                       f"{len(text)} chars shown)"))
        else:
            print("  " + text.replace("\n", "\n  "))
    else:
        print("  (no text content)")
    if n_other:
        print(_dim(f"  ({n_other} non-text content item(s) not shown)"))


def cmd_mcp(args_str, history, cmd_log):
    """/mcp — Model Context Protocol client."""
    try:
        if not _SERVERS:
            _load_servers()
        parts = (args_str or "").strip().split(None, 1)
        sub = parts[0].lower() if parts else ""
        rest = parts[1] if len(parts) > 1 else ""
        if sub in ("", "help", "-h", "--help"):
            _usage()
        elif sub == "add":
            _cmd_add(rest)
        elif sub in ("list", "ls"):
            _cmd_list()
        elif sub in ("remove", "rm", "delete"):
            _cmd_remove(rest)
        elif sub in ("tools", "ls-tools"):
            _cmd_tools(rest)
        elif sub == "call":
            _cmd_call(rest)
        else:
            print(f"  Unknown /mcp subcommand '{sub}'.")
            _usage()
    except Exception as e:
        # A plugin command must never crash the session.
        print(f"  /mcp error: {e}")


# ── Plugin hooks ──────────────────────────────────────────────

def register(api_ref):
    global api
    api = api_ref
    api.registry.register(
        "mcp",
        cmd_mcp,
        description="MCP client: register servers, list and call their tools",
    )
    print("  [plugin] mcp_client: /mcp registered")


def on_boot(api_ref):
    global api
    api = api_ref
    _load_servers()
    try:
        api_ref.inject_context(_current_context())
    except Exception:
        pass


def on_shutdown(api_ref):
    with _LOCK:
        names = list(_CONNECTIONS)
        for name in names:
            _drop_connection(name)
