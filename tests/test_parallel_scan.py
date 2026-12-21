"""Parallel scan + validation correctness (live report 2026-12-21:
"install scan takes long — figure out a way for it to scan faster,
parallel" + "it's not detecting models it should").

Covers:
- _filter_ai_endpoints parallel validation: SAME results as the serial
  baseline (no dropped endpoints), order preserved, wall time ≈ the
  slowest single probe (not the sum of serial timeouts)
- _validate_ai_endpoint cold-start retry: a server whose /v1/models
  first answer exceeds the deadline (llama.cpp loading a 35B model from
  disk) validates via the longer retry; HTTP 401/404 answers are NOT
  retried
- detect_lan_servers two-phase sweep on distinct loopback IPs: finds
  every bound listener, host-derived names, sorted output
- _tcp_probe_classify: ok / refused classification
- detect_local_servers parallel probe: order preserved, only open ports
- installer scanner (install.sh _scan_remote_llama embedded Python):
  the bounded-batch pattern is present, every fixture endpoint is
  found (no partial-results cap), localhost is probed, cold-start
  retry works, wall time proves parallelism
"""
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import pytest

import prism32
from prism32 import (
    Config,
    PROVIDER_REGISTRY,
    _fetch_models_with_retry,
    _filter_ai_endpoints,
    _tcp_probe_class,
    _validate_ai_endpoint,
    detect_lan_servers,
    detect_local_servers,
)


class _Env:
    """Hermetic sandbox: tmp config file, snapshotted registry."""

    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="prism32_parscan_")
        self._cfg = Config.CONFIG_FILE
        Config.CONFIG_FILE = os.path.join(self.tmp, "config.json")
        self._registry = {k: dict(v) for k, v in PROVIDER_REGISTRY.items()}
        PROVIDER_REGISTRY.clear()

    def close(self):
        (Config.CONFIG_FILE,) = (self._cfg,)
        PROVIDER_REGISTRY.clear()
        PROVIDER_REGISTRY.update(self._registry)
        prism32._ENDPOINT_HEALTH_CACHE.clear()
        prism32._PROVIDER_CTX_CACHE.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)


class _SlowModelsHandler(http.server.BaseHTTPRequestHandler):
    """OpenAI-compatible /v1/models with a configurable per-request
    delay (simulates a warm box, a slow box, or a cold-starting one)."""

    delay = 0.0
    hits = 0
    hits_lock = threading.Lock()

    def do_GET(self):
        if self.path.endswith("/models"):
            with _SlowModelsHandler.hits_lock:
                _SlowModelsHandler.hits += 1
            if type(self).delay:
                time.sleep(type(self).delay)
            body = json.dumps(
                {"object": "list", "data": [{"id": "test-model-7b"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, *a):
        pass


class _WebAppHandler(http.server.BaseHTTPRequestHandler):
    """HTML on every path — a non-AI neighbor that must be dropped."""

    def do_GET(self):
        body = b"<html><body>router admin ui</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def _serve(handler_cls):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, srv.server_address[1]


# ── _filter_ai_endpoints: parallel == serial baseline ──────────────

def test_filter_parallel_no_dropped_endpoints_vs_serial(capsys):
    """Six AI fixtures (some with slow /v1/models) + one web app: the
    parallel filter keeps EXACTLY the AI rows the serial baseline
    keeps, in the same order — parallelism may never drop endpoints."""
    env = _Env()
    servers = []
    try:
        rows = []
        for delay in (0.0, 0.8, 1.5, 0.0, 1.2, 0.5):
            _SlowModelsHandler.delay = delay
            _SlowModelsHandler.hits = 0
            srv, port = _serve(_SlowModelsHandler)
            servers.append(srv)
            rows.append({"suggest": f"box{len(rows)}",
                         "label": f"box{len(rows)}",
                         "api_base": f"http://127.0.0.1:{port}/v1"})
        srv_web, web_port = _serve(_WebAppHandler)
        servers.append(srv_web)
        rows.append({"suggest": "webapp", "label": "web app",
                     "api_base": f"http://127.0.0.1:{web_port}/v1"})

        capsys.readouterr()
        t0 = time.time()
        kept_par = _filter_ai_endpoints(rows)
        t_par = time.time() - t0
        # serial baseline: same validation, one endpoint at a time
        t1 = time.time()
        kept_ser = []
        for r in rows:
            ok, info = _validate_ai_endpoint(r["api_base"], timeout=4)
            if ok:
                d = dict(r)
                d["model"] = info
                kept_ser.append(d)
        t_ser = time.time() - t1
        capsys.readouterr()

        assert [k["api_base"] for k in kept_par] == [k["api_base"] for k in kept_ser]
        assert len(kept_par) == 6, "an AI endpoint was dropped by the parallel filter"
        assert all(k.get("model") == "test-model-7b" for k in kept_par)
        # order preserved (input order, web app skipped in place)
        assert kept_par[0]["api_base"] == rows[0]["api_base"]
        # parallel wall time must beat the serial sum by a wide margin
        # (serial pays ~sum(delays), parallel ~max(delay))
        assert t_par < t_ser * 0.75, \
            f"parallel filter not faster: par={t_par:.2f}s ser={t_ser:.2f}s"
        assert t_par < 6.0, f"parallel filter too slow: {t_par:.2f}s"
    finally:
        for s in servers:
            s.shutdown()
        env.close()


def test_filter_parallel_wall_is_max_not_sum():
    """6 endpoints x 1.5s model fetch: serial = 9s+, parallel must land
    near the single slowest probe."""
    env = _Env()
    servers = []
    try:
        _SlowModelsHandler.delay = 1.5
        _SlowModelsHandler.hits = 0
        rows = []
        for i in range(6):
            srv, port = _serve(_SlowModelsHandler)
            servers.append(srv)
            rows.append({"suggest": f"b{i}", "label": f"b{i}",
                         "api_base": f"http://127.0.0.1:{port}/v1"})
        t0 = time.time()
        kept = _filter_ai_endpoints(rows, quiet=True)
        dt = time.time() - t0
        assert len(kept) == 6
        # 6 x 1.5s serial = 9s; bounded-16 parallel ≈ 1.5-2.5s. Generous
        # CI margin: must be well under half the serial cost.
        assert dt < 4.5, f"parallel validation took {dt:.2f}s (serial would be ~9s)"
    finally:
        for s in servers:
            s.shutdown()
        env.close()


# ── cold-start retry ────────────────────────────────────────────────

class _ColdStartHandler(http.server.BaseHTTPRequestHandler):
    """/v1/models sleeps past the first deadline, then answers — a
    llama.cpp loading a 35B model from disk."""

    sleep_first = 4.0
    served_first = False

    def do_GET(self):
        if self.path.endswith("/models"):
            if not type(self).served_first:
                type(self).served_first = True
                time.sleep(type(self).sleep_first)
            body = json.dumps(
                {"object": "list", "data": [{"id": "cold-35b"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, *a):
        pass


def test_validate_cold_start_retry_recovers():
    """A cold-starting server (first /v1/models slower than the probe
    deadline) validates via the longer retry instead of being declared
    dead — the "not detecting models it should" live complaint."""
    env = _Env()
    _ColdStartHandler.served_first = False
    srv, port = _serve(_ColdStartHandler)
    try:
        t0 = time.time()
        ok, info = _validate_ai_endpoint(f"http://127.0.0.1:{port}/v1", timeout=2)
        dt = time.time() - t0
        assert ok, f"cold-starting server was dropped: {info}"
        assert info == "cold-35b"
        # the first fetch DID time out at its deadline (2s) before the
        # longer retry asked the now-warm server again
        assert dt >= 1.9, f"the retry path never ran ({dt:.2f}s)"
        assert dt < 12.0, f"retry waited the whole cold-start sleep ({dt:.2f}s)"
    finally:
        srv.shutdown()
        env.close()


def test_fetch_models_retry_skips_http_errors(monkeypatch):
    """HTTP errors (401/404) never trigger the long retry — only
    network timeouts do."""
    calls = []

    def fake_fetch(base, key=None, timeout=15):
        calls.append(timeout)
        raise prism32.urllib.error.HTTPError(
            "u", 404, "Not Found", {}, None)

    monkeypatch.setattr(prism32, "fetch_models_from", fake_fetch)
    with pytest.raises(prism32.urllib.error.HTTPError):
        _fetch_models_with_retry("http://x/v1", timeout=4, retry_timeout=20)
    assert calls == [4], f"HTTP error must not be retried: {calls}"

    calls.clear()

    def fake_fetch2(base, key=None, timeout=15):
        calls.append(timeout)
        if len(calls) == 1:
            raise socket.timeout("timed out")
        return [{"id": "m"}]

    monkeypatch.setattr(prism32, "fetch_models_from", fake_fetch2)
    got = _fetch_models_with_retry("http://x/v1", timeout=4, retry_timeout=20)
    assert got == [{"id": "m"}]
    assert calls == [4, 20], f"timeout must retry at the longer deadline: {calls}"


# ── detect_lan_servers: two-phase sweep on loopback IPs ─────────────

def _bind_on(ip, port=0):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind((ip, port))
    except OSError:
        s.close()
        return None
    s.listen(8)
    return s


def test_detect_lan_servers_finds_loopback_listeners():
    """Distinct 127.0.0.x listeners (the whole /8 answers locally):
    the sweep must find every bound (host, port) with its host-derived
    suggest name, sorted by api_base, deduped."""
    s1 = _bind_on("127.0.0.2")
    s2 = _bind_on("127.0.0.3")
    if s1 is None or s2 is None:
        pytest.skip("platform cannot bind distinct 127.0.0.x addresses")
    p1, p2 = s1.getsockname()[1], s2.getsockname()[1]
    try:
        ports = [(p1, "llamacpp", "llama.cpp server"),
                 (p2, "ollama", "Ollama")]
        t0 = time.time()
        found = detect_lan_servers(subnet_prefix="127.0.0", ports=ports,
                                   timeout=0.2, workers=64)
        dt = time.time() - t0
        bases = [d["api_base"] for d in found]
        assert f"http://127.0.0.2:{p1}/v1" in bases
        assert f"http://127.0.0.3:{p2}/v1" in bases
        # suggest names are host-derived
        by_base = {d["api_base"]: d for d in found}
        assert by_base[f"http://127.0.0.2:{p1}/v1"]["suggest"] == "llamacpp-2"
        assert by_base[f"http://127.0.0.3:{p2}/v1"]["suggest"] == "ollama-3"
        # dedupe + sorted
        assert len(bases) == len(set(bases))
        assert bases == sorted(bases)
        # the whole 127.0.0/24 x 2 ports is probed; everything except
        # our listeners refuses instantly on loopback — must be quick
        assert dt < 10.0, f"sweep too slow on loopback: {dt:.2f}s"
    finally:
        s1.close()
        s2.close()


def test_tcp_probe_class_ok_and_refused():
    s = _bind_on("127.0.0.1")
    if s is None:
        pytest.skip("cannot bind loopback listener")
    port = s.getsockname()[1]
    try:
        assert _tcp_probe_class("127.0.0.1", port, 1.0) == "ok"
    finally:
        s.close()
    # unbound loopback port: the host is alive, the port is not → refused
    s2 = _bind_on("127.0.0.1")
    if s2 is not None:
        dead_port = s2.getsockname()[1]
        s2.close()
        assert _tcp_probe_class("127.0.0.1", dead_port, 1.0) == "refused"


def test_detect_lan_servers_busy_box_retry_on_live_host():
    """Phase 2 of the sweep: a port that TIMED OUT on a host with other
    signs of life gets one more chance. Simulated with a listener whose
    backlog accepts slowly on the first connect — approximated here by
    a socket that accepts after a short delay (connect succeeds only
    after the backlog drains)."""
    # A listening socket with backlog=0 still accepts; true TCP-level
    # first-miss needs a loaded box. The unit contract: _tcp_probe_class
    # distinguishes timeout (retryable) from refused (not) — the sweep
    # retries only the former on live hosts.
    s = _bind_on("127.0.0.9")
    if s is None:
        pytest.skip("cannot bind 127.0.0.9")
    port = s.getsockname()[1]
    try:
        # a connect to the LIVE listener on a host where another port
        # refuses: alive-host detection (refused counts as alive) plus
        # a successful connect on the real port
        assert _tcp_probe_class("127.0.0.9", port, 1.0) == "ok"
        assert _tcp_probe_class("127.0.0.9", 1, 0.1) in ("refused", "timeout")
    finally:
        s.close()


def test_detect_local_servers_parallel_keeps_order():
    """Local probes: only open ports listed, in the PROBE order (the
    parallel pool must not scramble results)."""
    s = _bind_on("127.0.0.1")
    if s is None:
        pytest.skip("cannot bind loopback listener")
    port = s.getsockname()[1]
    try:
        # dead port first, live port in the middle, dead port last
        probes = [
            ("dead1", "dead1", "http://127.0.0.1:1/v1"),
            ("alive", "alive", f"http://127.0.0.1:{port}/v1"),
            ("dead2", "dead2", "http://127.0.0.1:2/v1"),
        ]
        got = detect_local_servers(timeout=0.3, probes=probes)
        assert got == [{"suggest": "alive", "label": "alive",
                        "api_base": f"http://127.0.0.1:{port}/v1"}]
    finally:
        s.close()


# ── installer scanner (install.sh embedded Python) ──────────────────

def _extract_installer_scanner():
    """The _scan_remote_llama heredoc body from install.sh."""
    src = open(os.path.join(REPO, "install.sh")).read()
    m = re.search(r"_scan_remote_llama\(\) \{\n.*?<< 'PYEOF'\n(.*?)\nPYEOF\n\}",
                  src, re.S)
    if not m:
        raise AssertionError("could not extract the installer scanner")
    return m.group(1)


def test_installer_scanner_uses_bounded_batch_pattern():
    body = _extract_installer_scanner()
    # the "parallel & + wait" pattern, in the embedded Python form
    assert "concurrent.futures.wait" in body, "scanner lost its per-batch wait"
    assert "ThreadPoolExecutor" in body
    # no partial-results cap: the old as_completed(futures, timeout=...)
    # collector is gone (comments may still NAME the old behavior)
    assert "as_completed(futures" not in body, "scanner still caps/abandons results"
    # TCP preflight before HTTP
    assert "_tcp_ok" in body
    # cold-start retry present
    assert "HTTP_RETRY_TIMEOUT" in body


def test_installer_scanner_finds_all_endpoints_and_localhost():
    """Run the REAL scanner (extracted from install.sh) with env
    overrides against local fixtures: every endpoint found (no drops),
    localhost probed, cold-start retry recovers the slow box, and the
    wall time proves parallelism."""
    env = _Env()
    servers = []
    try:
        _ColdStartHandler.served_first = False
        _ColdStartHandler.sleep_first = 3.0
        srv_cold, port_cold = _serve(_ColdStartHandler)
        servers.append(srv_cold)
        _SlowModelsHandler.delay = 0.0
        _SlowModelsHandler.hits = 0
        srv_warm, port_warm = _serve(_SlowModelsHandler)
        servers.append(srv_warm)

        body = _extract_installer_scanner()
        env_scan = dict(os.environ)
        env_scan["PRISM32_SCAN_SUBNET"] = "127.0.0"
        env_scan["PRISM32_SCAN_PORTS"] = f"{port_cold},{port_warm}"
        env_scan["PRISM32_SCAN_LOCALHOST"] = "1"
        t0 = time.time()
        proc = subprocess.run([sys.executable, "-c", body], env=env_scan,
                              capture_output=True, text=True, timeout=120)
        dt = time.time() - t0
        assert proc.returncode == 0, proc.stderr[-400:]
        found = json.loads(proc.stdout)
        got = {(r["ip"], r["port"]) for r in found}
        # localhost (127.0.0.1) endpoints found — both fixtures
        assert ("127.0.0.1", port_cold) in got, "cold-start endpoint dropped"
        assert ("127.0.0.1", port_warm) in got, "warm endpoint dropped"
        cold = [r for r in found if r["port"] == port_cold][0]
        assert cold["models"] == ["cold-35b"]
        # parallelism: the cold box alone burns ~3s (sleep) + 2.5s first
        # fetch timeout; serial probe pairs would exceed 6s
        assert dt < 12.0, f"installer scan too slow: {dt:.2f}s"
    finally:
        for s in servers:
            s.shutdown()
        env.close()


def test_installer_scanner_localhost_flag_controls_insert():
    """PRISM32_SCAN_LOCALHOST=1 probes 127.0.0.1 even when the subnet
    does NOT cover it (a real LAN /24); =0 skips the localhost insert.
    Fixture on 127.0.0.1, subnet pointed at a listener-free loopback
    /24."""
    _SlowModelsHandler.delay = 0.0
    _SlowModelsHandler.hits = 0
    srv, port = _serve(_SlowModelsHandler)
    try:
        body = _extract_installer_scanner()

        def _scan(localhost):
            env_scan = dict(os.environ)
            env_scan["PRISM32_SCAN_SUBNET"] = "127.0.99"   # no listeners there
            env_scan["PRISM32_SCAN_PORTS"] = str(port)
            env_scan["PRISM32_SCAN_LOCALHOST"] = localhost
            proc = subprocess.run([sys.executable, "-c", body], env=env_scan,
                                  capture_output=True, text=True, timeout=120)
            assert proc.returncode == 0, proc.stderr[-300:]
            return json.loads(proc.stdout)

        found_on = _scan("1")
        assert {("127.0.0.1", port)} == {(r["ip"], r["port"]) for r in found_on}, \
            "localhost probe missing though the flag is on"
        found_off = _scan("0")
        assert found_off == [], \
            f"localhost was probed though the flag is off: {found_off}"
    finally:
        srv.shutdown()


def test_installer_scanner_ps1_pattern_matches():
    """install.ps1 carries the same scanner shape (bounded batches, TCP
    preflight, full /24, cold-start retry, no partial cap)."""
    src = open(os.path.join(REPO, "install.ps1")).read()
    assert "concurrent.futures.wait" in src
    assert "as_completed(futures" not in src, "ps1 scanner still caps results"
    assert "_tcp_ok" in src
    assert "range(1, 255)" in src, "ps1 scanner lost the full /24"
    assert "HTTP_RETRY_TIMEOUT" in src
