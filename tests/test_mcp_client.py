"""Hermetic tests for the MCP client plugin (plugins/mcp_client.py).

Exercises a REAL tiny MCP server: a python subprocess speaking
Content-Length-framed JSON-RPC 2.0 over stdio (initialize handshake,
tools/list with two fake tools, tools/call echo / fail / hang / die),
plus a local threaded HTTP handler (plain-JSON and SSE variants),
JSON argument validation, the timeout path, missing-command degrade,
crash-respawn, tools-cache TTL, and agent-context advertising.

Python 3.7 stdlib only; nothing here touches the network or a real
MCP server. Handlers PRINT results (Prism32 dispatch contract).
"""
import contextlib
import http.server
import importlib.util
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN_PATH = os.path.join(ROOT, "plugins", "mcp_client.py")

# ── The tiny in-test MCP STDIO server ─────────────────────────
# Speaks LSP-style Content-Length framed JSON-RPC 2.0. Tools:
#   echo <text>      → text content result
#   add <a> <b>      → listed, for schema display
#   fail             → isError: true result
#   hang             → never answers (timeout path)
#   die              → exits without answering (crash path)
TINY_SERVER = r'''
import json, os, sys, time

LOG = os.environ.get("TINY_MCP_LOG")

def read_frame():
    headers = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            break
        if b":" in line:
            k, v = line.split(b":", 1)
            headers[k.strip().lower()] = v.strip()
    n = int(headers.get(b"content-length", b"0"))
    body = b""
    while len(body) < n:
        chunk = sys.stdin.buffer.read(n - len(body))
        if not chunk:
            return None
        body += chunk
    return json.loads(body.decode("utf-8"))

def write_frame(obj):
    data = json.dumps(obj).encode("utf-8")
    sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n" % len(data))
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()

def logmsg(msg):
    if LOG:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(msg) + "\n")

TOOLS = [
    {"name": "echo", "description": "Echo back the input text",
     "inputSchema": {"type": "object",
                     "properties": {"text": {"type": "string"}},
                     "required": ["text"]}},
    {"name": "add", "description": "Add two numbers",
     "inputSchema": {"type": "object",
                     "properties": {"a": {"type": "number"},
                                    "b": {"type": "number"}},
                     "required": ["a", "b"]}},
]

def handle(msg):
    method = msg.get("method")
    if method == "initialize":
        write_frame({"jsonrpc": "2.0", "id": msg["id"], "result": {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "tiny-test-server", "version": "1.0"}}})
    elif method == "tools/list":
        write_frame({"jsonrpc": "2.0", "id": msg["id"],
                     "result": {"tools": TOOLS}})
    elif method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "echo":
            write_frame({"jsonrpc": "2.0", "id": msg["id"], "result": {
                "content": [{"type": "text", "text": args.get("text", "")}],
                "isError": False}})
        elif name == "fail":
            write_frame({"jsonrpc": "2.0", "id": msg["id"], "result": {
                "content": [{"type": "text", "text": "boom: tool failed"}],
                "isError": True}})
        elif name == "hang":
            time.sleep(60)  # never answers in test time
        elif name == "die":
            sys.exit(0)     # crash without responding
        else:
            write_frame({"jsonrpc": "2.0", "id": msg["id"], "result": {
                "content": [{"type": "text", "text": "unknown tool"}],
                "isError": True}})
    # notifications/initialized and anything else: no response

while True:
    msg = read_frame()
    if msg is None:
        break
    logmsg(msg)
    handle(msg)
'''


@pytest.fixture
def mcp(tmp_path):
    """A FRESH plugin module per test, wired to a fake host api whose
    config (and therefore mcp_servers.json) lives in tmp_path, with a
    reachable _PluginHooks._extra_context list for context tests."""
    spec = importlib.util.spec_from_file_location(
        "mcp_client_test_" + str(os.getpid()) + "_"
        + re.sub(r"\W", "_", str(time.time()).replace(".", "")),
        PLUGIN_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    cfg_file = os.path.join(str(tmp_path), "config.json")

    host_mod_name = "prism32_mcp_fake_host_" + re.sub(r"\W", "_", str(tmp_path))
    host_mod = type(sys)(host_mod_name)

    class FakeHooks(object):
        _extra_context = []

    class FakeConfig(object):
        pass

    FakeConfig.__module__ = host_mod_name
    FakeConfig.CONFIG_FILE = cfg_file
    host_mod._PluginHooks = FakeHooks
    sys.modules[host_mod_name] = host_mod

    injected = []

    class FakeApi(object):
        name = "mcp_client"

        @property
        def config(self):
            return FakeConfig

        def inject_context(self, text):
            injected.append(text)
            FakeHooks._extra_context.append(text)

        def spawn_env(self):
            return dict(os.environ)

    fake_api = FakeApi()
    mod.api = fake_api
    mod._load_servers()

    mod._test_injected = injected
    mod._test_hooks = FakeHooks
    yield mod
    mod.on_shutdown(fake_api)
    sys.modules.pop(host_mod_name, None)


def _run(mod, cmdline):
    """Run one /mcp command and capture its printed output."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        mod.cmd_mcp(cmdline, [], [])
    return buf.getvalue()


@pytest.fixture
def tiny_server_script(tmp_path):
    path = os.path.join(str(tmp_path), "tiny_mcp_server.py")
    with open(path, "w", encoding="utf-8") as f:
        f.write(TINY_SERVER)
    return path


# ── STDIO round-trip against the real tiny server ─────────────

def test_stdio_handshake_tools_and_call(mcp, tiny_server_script):
    """Full lifecycle: /mcp add spawns the subprocess, speaks the
    initialize handshake (2024-11-05), lists 2 tools, and calls echo."""
    out = _run(mcp, "add tiny {} {}".format(sys.executable, tiny_server_script))
    assert "Registered MCP server 'tiny'" in out
    assert "2 tool(s)" in out
    assert "echo" in out and "add" in out

    out = _run(mcp, "tools tiny")
    assert "echo" in out
    assert "Echo back the input text" in out
    assert "add" in out
    assert "Add two numbers" in out
    # compact schema print
    assert '"required"' in out and '"text"' in out

    out = _run(mcp, 'call tiny echo {"text": "hello prism32"}')
    assert "hello prism32" in out

    out = _run(mcp, "list")
    assert "tiny" in out
    assert "connected" in out


def test_stdio_handshake_spec_order_and_version(mcp, tiny_server_script, tmp_path):
    """The handshake must send initialize with protocolVersion
    2024-11-05 + capabilities + clientInfo, then notifications/initialized
    BEFORE any tool call — verified from the server's own received-frames
    log."""
    log = os.path.join(str(tmp_path), "frames.jsonl")
    env = dict(os.environ)
    env["TINY_MCP_LOG"] = log
    server = mcp.StdioServer("tiny", [sys.executable, tiny_server_script])
    old_spawn = mcp._spawn_env
    mcp._spawn_env = lambda: env
    try:
        ok, err = server.connect()
        assert ok, err
        assert server.server_info.get("name") == "tiny-test-server"
        result, err = server.request("tools/list", {})
        assert err == ""
        assert {t["name"] for t in result["tools"]} == {"echo", "add"}
        out, err = server.request("tools/call",
                                   {"name": "echo", "arguments": {"text": "x"}})
        assert err == ""
        assert out["content"][0]["text"] == "x"
    finally:
        mcp._spawn_env = old_spawn
        server.close()
    with open(log, "r", encoding="utf-8") as f:
        frames = [json.loads(line) for line in f if line.strip()]
    methods = [fr.get("method") for fr in frames]
    # initialize first, initialized notification before any tools call
    assert methods[0] == "initialize"
    init = frames[0]
    assert init["params"]["protocolVersion"] == "2024-11-05"
    assert "capabilities" in init["params"]
    assert init["params"]["clientInfo"]["name"] == "prism32"
    assert "notifications/initialized" in methods
    assert methods.index("notifications/initialized") < \
        methods.index("tools/call")
    assert methods.index("initialize") < \
        methods.index("notifications/initialized")


def test_stdio_call_iserror_maps_to_failure(mcp, tiny_server_script):
    _run(mcp, "add tiny {} {}".format(sys.executable, tiny_server_script))
    out = _run(mcp, 'call tiny fail {}')
    assert "[tool error]" in out
    assert "boom: tool failed" in out


def test_stdio_long_output_truncated_with_note(mcp, tiny_server_script):
    _run(mcp, "add tiny {} {}".format(sys.executable, tiny_server_script))
    long_text = "x" * 20000
    out = _run(mcp, 'call tiny echo {{"text": "{}"}}'.format(long_text))
    assert "output truncated" in out
    assert len(out) < 5000  # 4000 visible + notes, never the full 20K


def test_stdio_server_crash_marks_disconnected_and_respawns(mcp, tiny_server_script):
    """A crashed server reports an honest error; the NEXT call respawns
    the subprocess and succeeds."""
    _run(mcp, "add tiny {} {}".format(sys.executable, tiny_server_script))
    out = _run(mcp, 'call tiny die {}')
    assert "MCP call failed" in out  # honest error, no traceback
    out = _run(mcp, "list")
    assert "disconnected" in out
    # respawn: the next call reconnects and works
    out = _run(mcp, 'call tiny echo {"text": "after respawn"}')
    assert "after respawn" in out


def test_stdio_timeout_is_bounded_and_honest(mcp, tiny_server_script):
    """A server that never responds: the call errors within the (tightened)
    timeout, not the 20s default, and the session survives."""
    mcp.MCP_CALL_TIMEOUT = 1.5
    t0 = time.time()
    _run(mcp, "add tiny {} {}".format(sys.executable, tiny_server_script))
    out = _run(mcp, 'call tiny hang {}')
    elapsed = time.time() - t0
    assert "timed out" in out
    assert elapsed < 15  # bounded wait (1.5s call timeout + handshake slop)
    # after a timeout the connection is considered dead → next call respawns
    out = _run(mcp, 'call tiny echo {"text": "recovered"}')
    assert "recovered" in out


def test_stdio_missing_command_degrades(mcp, tmp_path):
    """A command that doesn't exist: clear error, nothing registered,
    no crash."""
    out = _run(mcp, "add broken /no/such/mcp-binary-xyz --flag")
    assert "command not found" in out
    assert "NOT registered" in out
    assert "broken" not in mcp._SERVERS
    # and a connection object asked to spawn it stays dormant
    server = mcp.StdioServer("broken", ["/no/such/mcp-binary-xyz"])
    ok, err = server.connect()
    assert not ok
    assert "command not found" in err
    assert server.state().startswith("disconnected")


def test_stdio_missing_server_on_call(mcp):
    out = _run(mcp, 'call ghost echo {}')
    assert "no MCP server named 'ghost'" in out
    out = _run(mcp, "tools ghost")
    assert "no MCP server named 'ghost'" in out or "No MCP server named" in out


def test_frame_roundtrip_bytes(mcp):
    """The Content-Length framing primitives on an in-memory pipe."""
    r, w = os.pipe()
    try:
        payload = {"jsonrpc": "2.0", "id": 7, "result": {"big": "y" * 5000}}
        mcp._write_frame(os.fdopen(w, "wb"), payload)
        w = None  # owned by the file object now
        frame = mcp._read_frame(os.fdopen(r, "rb"))
        assert frame == payload
        r = None
    finally:
        if r is not None:
            os.close(r)
        if w is not None:
            os.close(w)


# ── JSON argument validation ───────────────────────────────────

def test_call_rejects_bad_json_without_sending(mcp, tiny_server_script):
    """Bad JSON args → honest error, the tool call is NOT sent (checked
    with a server name that doesn't even exist: validation fires first)."""
    out = _run(mcp, 'call tiny echo not-json')
    assert "Invalid JSON arguments" in out
    assert "NOT sent" in out


def test_call_rejects_non_object_json(mcp, tiny_server_script):
    out = _run(mcp, 'call tiny echo [1, 2, 3]')
    assert "JSON object" in out
    out = _run(mcp, 'call tiny echo "just a string"')
    assert "JSON object" in out


def test_call_empty_args_is_valid(mcp, tiny_server_script):
    _run(mcp, "add tiny {} {}".format(sys.executable, tiny_server_script))
    out = _run(mcp, "call tiny echo")
    assert "no text content" in out or "echo" in out


# ── HTTP transport ─────────────────────────────────────────────

class _MCPHTTPHandler(http.server.BaseHTTPRequestHandler):
    """Speaks the tiny-server surface over JSON-RPC POSTs. `mode`
    selects the response encoding: json | sse."""
    mode = "json"

    def log_message(self, *a):
        pass

    def _payload(self, body):
        if body.get("method") == "initialize":
            return {"jsonrpc": "2.0", "id": body["id"], "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "http-test-server", "version": "1.0"}}}
        if body.get("method") == "tools/list":
            return {"jsonrpc": "2.0", "id": body["id"], "result": {"tools": [
                {"name": "echo", "description": "Echo text",
                 "inputSchema": {"type": "object",
                                 "properties": {"text": {"type": "string"}}}},
                {"name": "add", "description": "Add numbers",
                 "inputSchema": {"type": "object"}},
            ]}}
        if body.get("method") == "tools/call":
            args = (body.get("params") or {}).get("arguments") or {}
            return {"jsonrpc": "2.0", "id": body["id"], "result": {
                "content": [{"type": "text",
                             "text": args.get("text", "")}],
                "isError": False}}
        return None

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        payload = self._payload(body)
        if payload is None:
            self.send_response(202)
            self.end_headers()
            return
        data = json.dumps(payload).encode("utf-8")
        if self.mode == "sse":
            chunk = b"data: " + data + b"\n\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            self.wfile.write(chunk)
        else:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)


@pytest.fixture
def http_mcp_server():
    """A local threaded HTTP MCP server; yields (url, mode-setter)."""
    handler = type("HandlerJSON", (_MCPHTTPHandler,), {"mode": "json"})
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield ("http://127.0.0.1:{}/mcp".format(httpd.server_address[1]),
           httpd, handler)
    httpd.shutdown()
    httpd.server_close()


def test_http_transport_json_responses(mcp, http_mcp_server):
    url, httpd, handler = http_mcp_server
    out = _run(mcp, "add remote {}".format(url))
    assert "Registered MCP server 'remote'" in out
    assert "2 tool(s)" in out

    out = _run(mcp, "list")
    assert "remote" in out and url in out

    out = _run(mcp, 'call remote echo {"text": "over http"}')
    assert "over http" in out


def test_http_transport_sse_responses(mcp, http_mcp_server):
    """Some MCP HTTP servers answer text/event-stream — the client must
    parse the data: line and match the response id."""
    url, httpd, handler = http_mcp_server
    server = mcp.HttpServer("remote_sse", url)
    # point the local handler at SSE mode
    class _SSEHandler(_MCPHTTPHandler):
        mode = "sse"
    handler.mode = "sse"
    try:
        ok, err = server.connect()
        assert ok, err
        assert server.server_info.get("name") == "http-test-server"
        result, err = server.request("tools/call",
                                     {"name": "echo",
                                      "arguments": {"text": "sse works"}})
        assert err == ""
        assert result["content"][0]["text"] == "sse works"
    finally:
        handler.mode = "json"
        server.close()


def test_parse_http_body_sse_and_batch(mcp):
    payload = {"jsonrpc": "2.0", "id": 4, "result": {"tools": []}}
    assert mcp._parse_http_body(json.dumps(payload), 4) == payload
    # SSE stream with multiple data: events — id match wins
    sse = ("data: {\"jsonrpc\":\"2.0\",\"id\":3,\"result\":\"first\"}\n\n"
           "data: " + json.dumps(payload) + "\n\n")
    assert mcp._parse_http_body(sse, 4) == payload
    # batch array
    batch = [{"jsonrpc": "2.0", "id": 9, "result": "other"},
             {"jsonrpc": "2.0", "id": 5, "result": "want"}]
    assert mcp._parse_http_body(json.dumps(batch), 5)["result"] == "want"
    assert mcp._parse_http_body("garbage", 1) is None


def test_http_unreachable_server_degrades(mcp):
    # port 1 on localhost: connection refused almost instantly
    out = _run(mcp, "add dead http://127.0.0.1:1/mcp")
    assert "tools/list failed" in out or "initialize failed" in out \
        or "failed" in out
    assert "dead" in mcp._SERVERS  # registered, just dormant
    out = _run(mcp, "list")
    assert "dead" in out
    mcp.on_shutdown(None)


# ── Tools cache TTL ────────────────────────────────────────────

def test_tools_cache_ttl_refreshes(mcp, tiny_server_script):
    _run(mcp, "add tiny {} {}".format(sys.executable, tiny_server_script))
    rec = mcp._SERVERS["tiny"]
    assert mcp._cache_fresh(rec) is True
    # age the cache past the TTL → /mcp tools must refetch (and succeed)
    rec["tools_ts"] = time.time() - (mcp.TOOLS_TTL + 60)
    assert mcp._cache_fresh(rec) is False
    out = _run(mcp, "tools tiny")
    assert "echo" in out
    assert mcp._cache_fresh(mcp._SERVERS["tiny"]) is True


def test_tools_persisted_across_reload(mcp, tiny_server_script, tmp_path):
    """The tools cache survives a module reload (boot advertising)."""
    _run(mcp, "add tiny {} {}".format(sys.executable, tiny_server_script))
    assert mcp._SERVERS["tiny"]["tools"]
    servers_file = mcp._servers_file()
    assert os.path.isfile(servers_file)
    with open(servers_file, "r", encoding="utf-8") as f:
        on_disk = json.load(f)
    assert on_disk["tiny"]["command"] == [sys.executable, tiny_server_script]
    assert [t["name"] for t in on_disk["tiny"]["tools"]] == ["echo", "add"]


# ── Context advertisement ──────────────────────────────────────

def test_context_advertises_tools_and_updates_on_add_remove(mcp, tiny_server_script):
    """on_boot injects the usage context; /mcp add rebuilds it WITH the
    server's tool names; /mcp remove rebuilds without them. Exactly ONE
    tagged chunk lives in the host's context list at any time."""
    mcp.on_boot(mcp.api)
    chunks = [c for c in mcp._test_hooks._extra_context
              if c.startswith(mcp._CTX_TAG)]
    assert len(chunks) == 1
    assert "/mcp call" in chunks[0]
    assert "No MCP servers registered" in chunks[0]

    _run(mcp, "add tiny {} {}".format(sys.executable, tiny_server_script))
    chunks = [c for c in mcp._test_hooks._extra_context
              if c.startswith(mcp._CTX_TAG)]
    assert len(chunks) == 1  # rebuilt, not appended
    assert "tiny" in chunks[0]
    assert "echo" in chunks[0] and "add" in chunks[0]
    assert "/mcp call tiny echo" in chunks[0] or "tiny" in chunks[0]

    _run(mcp, "remove tiny")
    chunks = [c for c in mcp._test_hooks._extra_context
              if c.startswith(mcp._CTX_TAG)]
    assert len(chunks) == 1
    assert "echo" not in chunks[0]
    assert "No MCP servers registered" in chunks[0]


def test_unknown_subcommand_shows_usage(mcp):
    out = _run(mcp, "frobnicate")
    assert "Unknown /mcp subcommand" in out
    assert "Usage: /mcp" in out


def test_py37_compat_source(mcp):
    """The plugin must stay Python 3.7 stdlib-only: no walrus, no 3.8+
    subprocess conveniences, no 3.9+ dict merges in source."""
    with open(PLUGIN_PATH, "r", encoding="utf-8") as f:
        src = f.read()
    import ast
    ast.parse(src)  # syntax valid on the running interpreter
    for bad in (":=", "capture_output", "text=True", "| dict(", "list["):
        assert bad not in src, "py3.7 violation in plugin source: " + bad


def test_register_and_on_boot_hooks(mcp):
    """register() hooks the /mcp command; on_boot loads the persisted
    registry and injects the context without touching any server."""
    registered = {}

    class FakeRegistry(object):
        def register(self, name, handler, **kw):
            registered[name] = (handler, kw)

    class Api2(object):
        name = "mcp_client"
        registry = FakeRegistry()
        config = mcp.api.config
        injected = []

        def inject_context(self, text):
            self.injected.append(text)

    api2 = Api2()
    mcp.register(api2)
    assert "mcp" in registered
    assert registered["mcp"][1]["description"]
    mcp.on_boot(api2)
    assert any("MCP client" in c for c in api2.injected)
    mcp.on_shutdown(api2)
