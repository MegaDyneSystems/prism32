"""Swarm/selector/provider layer fixes — live-session bug batch 2026-12-21.

Covers:
- checklist_pick: [X] boxes (Space toggle, arrows, Enter, Esc, a/n,
  digits, single-select radio, windowing, scripted line protocol)
- /swarm: two-checklist setup (main pick + subagent pool), pool subset
  selection, cancel paths, missing-API-key prompt flow (Strata-class
  keyed servers), keyed-factory note
- _swarm_usable_providers(key_prompt_fn): configured 401 provider gets
  the key prompt, stores it, joins the pool
- /sam: models from EVERY usable provider (incl. keyed registry rows),
  pool reflection (checked = pool members), confirm wiring, clear
- /model: cross-provider listing + context-size tags, ctx persistence
  into providers.<name>.max_ctx
- SubAgent pool round-robin: 3 spawns -> 3 different pool providers,
  failover order, pool-change reset, explicit pins skip rotation
- _validate_ai_endpoint: 401 -> stored-key retry, /health detection
  ("needs API key"), _filter_ai_endpoints keeps keyed rows
- live Strata test (skippable when the server/key are absent)
"""
import http.server
import inspect
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

import prism32
from prism32 import (
    Config,
    PROVIDER_REGISTRY,
    SubAgent,
    _filter_ai_endpoints,
    _swarm_usable_providers,
    _validate_ai_endpoint,
    checklist_pick,
    cmd_sam,
    cmd_swarm,
)


class ScriptedInput:
    def __init__(self, answers):
        self._it = iter(answers)
        self.seen = []

    def __call__(self, prompt=""):
        ans = next(self._it)
        self.seen.append((prompt, ans))
        return ans


class _Env:
    """Hermetic sandbox: tmp config file, snapshotted registry + Config."""

    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="prism32_checklist_")
        self._cfg = Config.CONFIG_FILE
        Config.CONFIG_FILE = os.path.join(self.tmp, "config.json")
        self._registry = {k: dict(v) for k, v in PROVIDER_REGISTRY.items()}
        self._state = (
            Config.PROVIDER, Config.MODEL, Config.API_BASE, Config.API_KEY,
            list(Config.API_KEYS or []), list(Config.SUBAGENT_FALLBACKS or []),
            Config.SUBAGENT_MODEL, Config.SUBAGENT_PROVIDER,
        )
        PROVIDER_REGISTRY.clear()

    def close(self):
        (Config.CONFIG_FILE,) = (self._cfg,)
        PROVIDER_REGISTRY.clear()
        PROVIDER_REGISTRY.update(self._registry)
        (Config.PROVIDER, Config.MODEL, Config.API_BASE, Config.API_KEY,
         _keys, _fb, Config.SUBAGENT_MODEL, Config.SUBAGENT_PROVIDER) = self._state
        Config.API_KEYS = _keys
        Config.SUBAGENT_FALLBACKS = _fb
        shutil.rmtree(self.tmp, ignore_errors=True)


def _reg(name, base, model, key=None):
    row = {"api_base": base, "model": model, "name": name.upper()}
    if key:
        row["default_key"] = key
    PROVIDER_REGISTRY[name] = row


# ── checklist_pick: the [X] box state machine ──────────────────────

ROWS3 = [
    {"label": "koboldcpp-95", "mid": "qwen2.5-coder-32b", "right": "192.168.0.95:8080"},
    {"label": "llamacpp-147", "mid": "gemma3-27b", "right": "192.168.0.147:8080"},
    {"label": "strata-local", "mid": "strata-1.7b", "right": "localhost:7860"},
]


def test_checklist_space_toggles():
    ok, sel = checklist_pick("Select subagent models:", ROWS3,
                             checked=[], input_fn=ScriptedInput(["space", "enter"]))
    assert ok and sel == [0]


def test_checklist_space_toggles_twice_back_off():
    ok, sel = checklist_pick("Pick:", ROWS3, checked=[],
                             input_fn=ScriptedInput(["space space", "enter"]))
    assert ok and sel == []


def test_checklist_arrows_move_and_wrap():
    ok, sel = checklist_pick("Pick:", ROWS3, checked=[],
                             input_fn=ScriptedInput(["up space", "enter"]))   # wraps to last
    assert ok and sel == [2]
    ok, sel = checklist_pick("Pick:", ROWS3, checked=[],
                             input_fn=ScriptedInput(["down down space", "enter"]))
    assert ok and sel == [2]


def test_checklist_all_and_none():
    ok, sel = checklist_pick("Pick:", ROWS3, checked=[],
                             input_fn=ScriptedInput(["a", "enter"]))
    assert ok and sel == [0, 1, 2]
    ok, sel = checklist_pick("Pick:", ROWS3, checked=[0, 1],
                             input_fn=ScriptedInput(["n", "enter"]))
    assert ok and sel == []


def test_checklist_digit_jump():
    ok, sel = checklist_pick("Pick:", ROWS3, checked=[],
                             input_fn=ScriptedInput(["3 space", "enter"]))
    assert ok and sel == [2]


def test_checklist_empty_line_is_enter():
    ok, sel = checklist_pick("Pick:", ROWS3, checked=[1],
                             input_fn=ScriptedInput([""]))
    assert ok and sel == [1]


def test_checklist_esc_cancels():
    ok, sel = checklist_pick("Pick:", ROWS3, checked=[],
                             input_fn=ScriptedInput(["esc"]))
    assert not ok and sel == []
    ok, sel = checklist_pick("Pick:", ROWS3, checked=[],
                             input_fn=ScriptedInput(["q"]))
    assert not ok


def test_checklist_exhausted_scripted_input_cancels():
    ok, sel = checklist_pick("Pick:", ROWS3, checked=[],
                             input_fn=ScriptedInput([]))
    assert not ok and sel == []


def test_checklist_single_select_radio():
    # default check on row 0; 'down space' moves the single [X] to row 1
    ok, sel = checklist_pick("Select main provider + model:", ROWS3,
                             multi=False, checked=[0],
                             input_fn=ScriptedInput(["down space", "enter"]))
    assert ok and sel == [1]
    # plain Enter keeps the pre-checked row
    ok, sel = checklist_pick("Select main provider + model:", ROWS3,
                             multi=False, checked=[2],
                             input_fn=ScriptedInput(["enter"]))
    assert ok and sel == [2]


def test_checklist_allow_empty_false_blocks_bare_enter():
    calls = ScriptedInput(["enter", "space", "enter"])
    ok, sel = checklist_pick("Pick:", ROWS3, multi=True, checked=[],
                             allow_empty=False, input_fn=calls)
    assert ok and sel == [0]
    assert len(calls.seen) == 3   # rejected Enter re-prompted, didn't confirm


def test_checklist_windowing_long_lists(capsys):
    rows = [{"label": "m%d" % i, "mid": "", "right": ""} for i in range(1, 41)]
    capsys.readouterr()
    ok, sel = checklist_pick("Pick:", rows, checked=[],
                             max_visible=4,
                             input_fn=ScriptedInput(["down down down down down",
                                                     "space", "enter"]))
    assert ok and sel == [5]      # cursor scrolled past the window edge
    out = capsys.readouterr().out
    assert "of 40" in out         # window hint rendered
    assert "rows 2-5" in out or "rows 3-6" in out


def test_checklist_renders_box_marks_and_footer(capsys):
    capsys.readouterr()
    ok, sel = checklist_pick("Select subagent models:", ROWS3,
                             checked=[1], input_fn=ScriptedInput(["up space", "enter"]))
    assert ok and sel == [0, 1]
    out = capsys.readouterr().out
    assert "[X]" in out and "[ ]" in out
    assert "koboldcpp-95" in out and "qwen2.5-coder-32b" in out
    assert "192.168.0.95:8080" in out
    assert "move" in out and "Space toggle" in out and "Enter confirm" in out
    assert "a all" in out and "n none" in out


def test_checklist_default_all_checked_for_multi():
    ok, sel = checklist_pick("Pick:", ROWS3, input_fn=ScriptedInput(["enter"]))
    assert ok and sel == [0, 1, 2]


def test_scripted_keys_parser():
    assert prism32._checklist_scripted_keys("") == ["enter"]
    assert prism32._checklist_scripted_keys("down space enter") == ["down", "space", "enter"]
    assert prism32._checklist_scripted_keys("a") == ["a"]
    assert prism32._checklist_scripted_keys("n c") == ["n", "n"]
    assert prism32._checklist_scripted_keys("7") == ["num7"]
    assert prism32._checklist_scripted_keys("junk") == [] or \
        prism32._checklist_scripted_keys("junk") == ["enter"]  # unknown tokens ignored


# ── /swarm: checklist flow ─────────────────────────────────────────

def _scan_two():
    return [
        {"suggest": "llamacpp-42", "label": "llama.cpp server @ 192.168.1.42:8080 (LAN)",
         "api_base": "http://192.168.1.42:8080/v1"},
        {"suggest": "ollama-7", "label": "Ollama @ 192.168.1.7:11434 (LAN)",
         "api_base": "http://192.168.1.7:11434/v1"},
        {"suggest": "strata-9", "label": "Strata @ 192.168.1.9:8080 (LAN)",
         "api_base": "http://192.168.1.9:8080/v1"},
    ]


def test_swarm_pool_checklist_subset(capsys):
    """The pool step is a real multi-select: unchecking a row drops that
    provider from SUBAGENT_FALLBACKS while the rest stay."""
    env = _Env()
    try:
        Config.PROVIDER = ""
        # main = default (first). Pool rows default all-checked
        # [ollama-7, strata-9]; 'down space' unchecks strata-9.
        si = ScriptedInput(["", "down space", "enter"])
        members = cmd_swarm("", input_fn=si, scan_fn=_scan_two,
                            models_fn=lambda b: ["m"])
        assert members == ["llamacpp-42", "ollama-7"]
        assert Config.SUBAGENT_FALLBACKS == ["ollama-7"]
        assert "strata-9" in PROVIDER_REGISTRY  # provider kept, just not pooled
    finally:
        env.close()


def test_swarm_main_checklist_cancel_changes_nothing(capsys):
    env = _Env()
    try:
        Config.PROVIDER = ""
        Config.SUBAGENT_FALLBACKS = ["old-pool"]
        si = ScriptedInput(["esc"])
        members = cmd_swarm("", input_fn=si, scan_fn=_scan_two,
                            models_fn=lambda b: ["m"])
        assert members == []
        assert Config.SUBAGENT_FALLBACKS == ["old-pool"]
        out = capsys.readouterr().out
        assert "Cancelled" in out
    finally:
        env.close()


def test_swarm_pool_checklist_cancel_changes_nothing(capsys):
    env = _Env()
    try:
        Config.PROVIDER = ""
        Config.SUBAGENT_FALLBACKS = ["old-pool"]
        si = ScriptedInput(["", "esc"])
        members = cmd_swarm("", input_fn=si, scan_fn=_scan_two,
                            models_fn=lambda b: ["m"])
        assert members == []
        assert Config.SUBAGENT_FALLBACKS == ["old-pool"]
    finally:
        env.close()


def test_swarm_empty_pool_is_valid(capsys):
    """Unchecking everything = single-provider swarm (like /swarm reset)."""
    env = _Env()
    try:
        Config.PROVIDER = ""
        si = ScriptedInput(["", "n", "enter"])
        members = cmd_swarm("", input_fn=si, scan_fn=_scan_two,
                            models_fn=lambda b: ["m"])
        assert members == ["llamacpp-42"]
        assert Config.SUBAGENT_FALLBACKS == []
        out = capsys.readouterr().out
        assert "single provider" in out
    finally:
        env.close()


def test_swarm_keyed_factory_note(capsys, monkeypatch):
    """Untouched keyed cloud factories stay OUT of the pool with an
    honest note + the fix command (never silently, never auto-polled)."""
    env = _Env()
    try:
        monkeypatch.setattr(prism32, "_validate_ai_endpoint",
                            lambda base, key="", timeout=4: (True, "m"))
        _reg("llamacpp-1", "http://192.168.1.1:8080/v1", "m")
        Config.set_provider_entry("llamacpp-1", api_base="http://192.168.1.1:8080/v1",
                                  model="m")
        # a factory cloud row with an https base and no key
        PROVIDER_REGISTRY["cloudy"] = {
            "api_base": "https://api.cloud.example/v1", "model": "cm",
            "name": "Cloudy"}
        prism32._BUILTIN_PROVIDER_DEFAULTS["cloudy"] = dict(
            PROVIDER_REGISTRY["cloudy"])
        Config.PROVIDER = ""
        members = cmd_swarm("", input_fn=ScriptedInput(["", ""]),
                            scan_fn=lambda: [_scan_two()[0]],
                            models_fn=lambda b: ["m"])
        # scanned row is main; the configured row joins the pool
        assert members == ["llamacpp-42", "llamacpp-1"]
        assert "cloudy" not in members
        out = capsys.readouterr().out
        assert "no key" in out
        assert "cloudy" in out
    finally:
        prism32._BUILTIN_PROVIDER_DEFAULTS.pop("cloudy", None)
        env.close()


# ── Strata-class keyed servers (Bug 5) ──────────────────────────────

class _StrataHandler(http.server.BaseHTTPRequestHandler):
    """Strata-shaped fixture: /v1/models 401s without the Bearer key,
    /health self-identifies keylessly."""
    key = "sk-test-strata-key"

    def do_GET(self):
        if self.path.endswith("/health"):
            body = json.dumps({"status": "ok", "service": "strata",
                               "model": "strata-1.7b", "max_context": 131072,
                               "loaded": True, "api_key": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return
        auth = self.headers.get("Authorization") or ""
        if auth != f"Bearer {type(self).key}":
            body = json.dumps({"error": {"type": "authentication_error",
                                         "message": "missing or wrong API key"}}).encode()
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.endswith("/models"):
            body = json.dumps({"object": "list", "data": [
                {"id": "strata-1.7b", "context_length": 131072,
                 "meta": {"n_ctx": 131072}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, *a):
        pass


def _serve_strata():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StrataHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, srv.server_address[1]


def test_validate_reports_needs_api_key_for_keyed_server():
    srv, port = _serve_strata()
    try:
        ok, info = _validate_ai_endpoint(f"http://127.0.0.1:{port}/v1")
        assert not ok
        assert info == "needs API key"
    finally:
        srv.shutdown()
        prism32._ENDPOINT_HEALTH_CACHE.clear()


def test_validate_retries_stored_key_for_keyed_server():
    """A keyless probe must retry keys stored for the endpoint — the
    strata box validates once its key lands in config.json."""
    srv, port = _serve_strata()
    env = _Env()
    try:
        base = f"http://127.0.0.1:{port}/v1"
        Config.set_provider_entry("strata-local", api_base=base,
                                  model="strata-1.7b",
                                  api_key=_StrataHandler.key)
        ok, info = _validate_ai_endpoint(base)   # keyless call
        assert ok, info
        assert info == "strata-1.7b"
    finally:
        srv.shutdown()
        prism32._ENDPOINT_HEALTH_CACHE.clear()
        env.close()


def test_filter_ai_endpoints_keeps_needs_key_rows(capsys):
    srv, port = _serve_strata()
    try:
        kept = _filter_ai_endpoints([
            {"suggest": "strata-local", "label": "Strata",
             "api_base": f"http://127.0.0.1:{port}/v1"}])
        assert len(kept) == 1
        assert kept[0].get("needs_key") is True
        assert kept[0].get("model") == "strata-1.7b"   # from /health
        out = capsys.readouterr().out
        assert "not an AI server" not in out
    finally:
        srv.shutdown()
        prism32._ENDPOINT_HEALTH_CACHE.clear()


def test_swarm_prompts_for_scanned_keyed_server(capsys):
    """/swarm hits a Strata-class endpoint (401 /v1/models, /health says
    AI): the key prompt fires BEFORE the checklist, the pasted key is
    stored, and the endpoint becomes a selectable swarm row."""
    srv, port = _serve_strata()
    env = _Env()
    try:
        Config.PROVIDER = ""
        base = f"http://127.0.0.1:{port}/v1"

        def _scan():
            return [{"suggest": "strata-local", "label": "Strata box",
                     "api_base": base}]   # raw scan: no needs_key flag

        # models_of (keyless) fails for the strata box -> /health detects
        # it -> key prompt ("sk-test-strata-key") -> row joins. Then the
        # two checklist Enters (main pick + pool).
        si = ScriptedInput([_StrataHandler.key, "", ""])
        members = cmd_swarm("", input_fn=si, scan_fn=_scan,
                            models_fn=lambda b: [])
        assert members == ["strata-local"]
        assert PROVIDER_REGISTRY["strata-local"]["api_base"] == base
        assert PROVIDER_REGISTRY["strata-local"]["model"] == "strata-1.7b"
        keys = prism32._row_key_list(PROVIDER_REGISTRY["strata-local"])
        assert keys == [_StrataHandler.key]
        # persisted to config.json too
        with open(Config.CONFIG_FILE) as f:
            disk = json.load(f)
        assert disk["providers"]["strata-local"]["api_key"] == _StrataHandler.key
        # the prompt had the right shape
        assert any("needs an API key" in p for p, _ in si.seen)
    finally:
        srv.shutdown()
        prism32._ENDPOINT_HEALTH_CACHE.clear()
        env.close()


def test_swarm_keyed_server_skip_stays_out_with_note(capsys):
    srv, port = _serve_strata()
    env = _Env()
    try:
        Config.PROVIDER = ""

        def _scan():
            return [{"suggest": "strata-local", "label": "Strata box",
                     "api_base": f"http://127.0.0.1:{port}/v1"}]

        si = ScriptedInput(["", ""])   # Enter=skip on the key prompt... then
        members = cmd_swarm("", input_fn=si, scan_fn=_scan,
                            models_fn=lambda b: [])
        # nothing else exists -> no rows -> helpful empty message
        assert members == []
        out = capsys.readouterr().out
        assert "no API key" in out
    finally:
        srv.shutdown()
        prism32._ENDPOINT_HEALTH_CACHE.clear()
        env.close()


def test_swarm_usable_providers_key_prompt_flow(capsys):
    """A CONFIGURED provider that 401s gets the key prompt through the
    merge validator — paste the key, it stores + re-validates + joins."""
    srv, port = _serve_strata()
    env = _Env()
    try:
        base = f"http://127.0.0.1:{port}/v1"
        _reg("mystrata", base, "strata-1.7b")
        Config.set_provider_entry("mystrata", api_base=base, model="strata-1.7b")
        asked = []

        def _kp(name, b):
            asked.append((name, b))
            return _StrataHandler.key

        got = _swarm_usable_providers(verify=True, key_prompt_fn=_kp)
        assert got == ["mystrata"]
        assert asked == [("mystrata", base)]
        keys = prism32._row_key_list(PROVIDER_REGISTRY["mystrata"])
        assert keys == [_StrataHandler.key]
    finally:
        srv.shutdown()
        prism32._ENDPOINT_HEALTH_CACHE.clear()
        env.close()


# ── SubAgent pool round-robin (Bug 2) ──────────────────────────────

def _routing_env(pnames):
    env = _Env()
    for i, p in enumerate(pnames, 1):
        _reg(p, f"http://{p}.example/v1", f"model-{p}", key=f"sk-{p}")
    Config.PROVIDER = pnames[0]
    Config.MODEL = f"model-{pnames[0]}"
    Config.API_KEY = f"sk-{pnames[0]}"
    Config.API_BASE = f"http://{pnames[0]}.example/v1"
    Config.SUBAGENT_MODEL = ""
    Config.SUBAGENT_PROVIDER = ""
    Config.SUBAGENT_FALLBACKS = pnames[1:]
    prism32._reset_subagent_rotation()
    return env


def test_three_subagents_land_on_three_pool_providers(monkeypatch):
    """The exact live complaint: /swarm set a 3-box pool but every
    subagent started on the main provider. Now: 3 spawns -> 3 different
    pool providers, in rotation order main -> worker1 -> worker2."""
    env = _routing_env(["p1", "p2", "p3"])
    try:
        starts = []
        models_used = []

        def fake_ask_ai(messages, stream=None, api_base=None, model=None, **k):
            starts.append(api_base)
            models_used.append(model)
            return "task done"

        monkeypatch.setattr(prism32, "ask_ai", fake_ask_ai)
        monkeypatch.setattr(prism32, "check_endpoint_reachable",
                            lambda *a, **k: (True, ""))
        for _ in range(3):
            sa = SubAgent("t", max_steps=1)   # no explicit provider -> pool mode
            sa._run_loop()
            assert sa.done and not sa.error, sa.error
        assert starts == ["http://p1.example/v1", "http://p2.example/v1",
                          "http://p3.example/v1"]
        assert len(set(starts)) == 3
        # rotated runs use the target provider's OWN registered model
        assert models_used == ["model-p1", "model-p2", "model-p3"]
    finally:
        env.close()


def test_rotated_subagent_failover_chain_is_the_rest_of_the_pool(monkeypatch):
    env = _routing_env(["p1", "p2", "p3"])
    try:
        monkeypatch.setattr(prism32, "ask_ai", lambda *a, **k: "ok")
        monkeypatch.setattr(prism32, "check_endpoint_reachable",
                            lambda *a, **k: (True, ""))
        sa1 = SubAgent("t", max_steps=1)
        sa2 = SubAgent("t", max_steps=1)
        sa3 = SubAgent("t", max_steps=1)
        sa1._run_loop()
        sa2._run_loop()
        sa3._run_loop()
        # slot 1: start p1, failover [p2, p3]; slot 2: start p2, [p3, p1]...
        assert sa1.resolved_provider == "p1"
        assert sa2.resolved_provider == "p2"
        assert sa3.resolved_provider == "p3"
    finally:
        env.close()


def test_rotation_resets_when_pool_changes(monkeypatch):
    env = _routing_env(["p1", "p2", "p3"])
    try:
        monkeypatch.setattr(prism32, "ask_ai", lambda *a, **k: "ok")
        monkeypatch.setattr(prism32, "check_endpoint_reachable",
                            lambda *a, **k: (True, ""))
        SubAgent("t", max_steps=1)._run_loop()
        SubAgent("t", max_steps=1)._run_loop()
        # re-wire the pool (a /swarm re-run): rotation restarts at main
        Config.SUBAGENT_FALLBACKS = ["p3", "p2"]
        sa = SubAgent("t", max_steps=1)
        sa._run_loop()
        assert sa.resolved_provider == "p1"
    finally:
        env.close()


def test_explicit_provider_skips_rotation(monkeypatch):
    env = _routing_env(["p1", "p2", "p3"])
    try:
        monkeypatch.setattr(prism32, "ask_ai", lambda *a, **k: "ok")
        monkeypatch.setattr(prism32, "check_endpoint_reachable",
                            lambda *a, **k: (True, ""))
        sa = SubAgent("t", max_steps=1, provider="p1")
        sa._run_loop()
        assert sa.resolved_provider == "p1"
        sa2 = SubAgent("t", max_steps=1, provider="p1")
        sa2._run_loop()
        assert sa2.resolved_provider == "p1"   # no rotation for pins
    finally:
        env.close()


def test_subagent_pin_slot_skips_rotation(monkeypatch):
    env = _routing_env(["p1", "p2", "p3"])
    try:
        monkeypatch.setattr(prism32, "ask_ai", lambda *a, **k: "ok")
        monkeypatch.setattr(prism32, "check_endpoint_reachable",
                            lambda *a, **k: (True, ""))
        Config.SUBAGENT_PROVIDER = "p3"
        Config.SUBAGENT_MODEL = "model-p3"
        sa = SubAgent("t", max_steps=1)
        sa._run_loop()
        assert sa.resolved_provider == "p3"
    finally:
        env.close()


def test_no_pool_keeps_classic_behavior(monkeypatch):
    env = _routing_env(["p1"])
    Config.SUBAGENT_FALLBACKS = []
    try:
        monkeypatch.setattr(prism32, "ask_ai", lambda *a, **k: "ok")
        monkeypatch.setattr(prism32, "check_endpoint_reachable",
                            lambda *a, **k: (True, ""))
        sa = SubAgent("t", max_steps=1)
        sa._run_loop()
        assert sa.resolved_provider == "p1"
    finally:
        env.close()


# ── /sam: all providers + pool reflection (Bug 3) ──────────────────

def _fake_catalog():
    return ([
        {"id": "qwen3-7b", "provider": "boxA", "pricing": None, "ctx": 32768},
        {"id": "gemma3-27b", "provider": "boxB", "pricing": None, "ctx": 8192},
        {"id": "strata-1.7b", "provider": "strata-local", "pricing": None, "ctx": 131072},
        {"id": "glm-5.3", "provider": "keyrow", "pricing": None, "ctx": None},
    ], [])


def test_sam_lists_models_from_every_usable_provider(capsys, monkeypatch):
    """/sam must show models from ALL usable providers — including a
    keyed registry row with no config.json entry (the 'only showed one
    endpoint' live complaint)."""
    env = _Env()
    try:
        _reg("boxA", "http://boxa.example/v1", "qwen3-7b")
        _reg("boxB", "http://boxb.example/v1", "gemma3-27b")
        _reg("strata-local", "http://strata.example/v1", "strata-1.7b")
        _reg("keyrow", "https://keyrow.example/v1", "glm-5.3", key="sk-keyrow")
        Config.PROVIDER = "boxA"
        Config.MODEL = "qwen3-7b"
        monkeypatch.setattr(prism32, "_fetch_catalog_entries", _fake_catalog)
        cmd_sam("", input_fn=ScriptedInput(["esc"]))
        out = capsys.readouterr().out
        for prov in ("boxA", "boxB", "strata-local", "keyrow"):
            assert prov in out, prov
        for mid in ("qwen3-7b", "gemma3-27b", "strata-1.7b", "glm-5.3"):
            assert mid in out, mid
        # ctx tags render next to the models
        assert "32K" in out and "128K" in out
    finally:
        env.close()


def test_sam_reflects_pool_checked_entries(capsys, monkeypatch):
    """After /swarm, /sam opens with the pool members pre-checked."""
    env = _Env()
    try:
        _reg("boxA", "http://boxa.example/v1", "qwen3-7b")
        _reg("boxB", "http://boxb.example/v1", "gemma3-27b")
        _reg("strata-local", "http://strata.example/v1", "strata-1.7b")
        Config.PROVIDER = "boxA"
        Config.MODEL = "qwen3-7b"
        Config.SUBAGENT_FALLBACKS = ["boxB", "strata-local"]
        monkeypatch.setattr(prism32, "_fetch_catalog_entries", _fake_catalog)
        cmd_sam("", input_fn=ScriptedInput(["esc"]))
        out = capsys.readouterr().out
        # boxB + strata rows checked, boxA (main) not
        lines = out.split("\n")
        checked = [ln for ln in lines if "[X]" in ln]
        assert len(checked) == 2
        assert any("gemma3-27b" in ln for ln in checked)
        assert any("strata-1.7b" in ln for ln in checked)
        assert not any("qwen3-7b" in ln for ln in checked)
    finally:
        env.close()


def test_sam_confirm_wires_pool(capsys, monkeypatch):
    env = _Env()
    try:
        _reg("boxA", "http://boxa.example/v1", "qwen3-7b")
        _reg("boxB", "http://boxb.example/v1", "gemma3-27b")
        _reg("strata-local", "http://strata.example/v1", "strata-1.7b")
        Config.PROVIDER = "boxA"
        Config.MODEL = "qwen3-7b"
        Config.SUBAGENT_FALLBACKS = ["boxB", "strata-local"]
        Config.SUBAGENT_PROVIDER = "old-pin"
        Config.SUBAGENT_MODEL = "old.gguf"
        monkeypatch.setattr(prism32, "_fetch_catalog_entries", _fake_catalog)
        # pre-checked boxB + strata (pool) -> Enter confirms as-is
        cmd_sam("", input_fn=ScriptedInput(["enter"]))
        assert Config.SUBAGENT_FALLBACKS == ["boxB", "strata-local"]
        assert Config.SUBAGENT_MODEL == ""
        assert Config.SUBAGENT_PROVIDER == ""
        out = capsys.readouterr().out
        assert "Subagent pool" in out
    finally:
        env.close()


def test_sam_uncheck_all_clears_pool(capsys, monkeypatch):
    env = _Env()
    try:
        _reg("boxA", "http://boxa.example/v1", "qwen3-7b")
        _reg("boxB", "http://boxb.example/v1", "gemma3-27b")
        Config.PROVIDER = "boxA"
        Config.MODEL = "qwen3-7b"
        Config.SUBAGENT_FALLBACKS = ["boxB"]
        monkeypatch.setattr(prism32, "_fetch_catalog_entries", _fake_catalog)
        cmd_sam("", input_fn=ScriptedInput(["n", "enter"]))
        assert Config.SUBAGENT_FALLBACKS == []
        out = capsys.readouterr().out
        assert "cleared" in out
    finally:
        env.close()


def test_sam_clear_word_and_model_pin():
    env = _Env()
    try:
        _reg("boxA", "http://boxa.example/v1", "qwen3-7b")
        Config.PROVIDER = "boxA"
        Config.SUBAGENT_FALLBACKS = ["boxA"]
        cmd_sam("clear")
        assert Config.SUBAGENT_MODEL == ""
        assert Config.SUBAGENT_PROVIDER == ""
        assert Config.SUBAGENT_FALLBACKS == []
        cmd_sam("some-model")
        assert Config.SUBAGENT_MODEL == "some-model"
        assert Config.SUBAGENT_PROVIDER == ""
    finally:
        env.close()


# ── /model: cross-provider listing + ctx (Bug 4) ────────────────────

def test_catalog_includes_keyed_registry_rows(monkeypatch):
    """Scope fix: a keyed registry row with NO config.json entry stays
    in the catalog after a provider switch (the 'hid the models of the
    other one' complaint)."""
    env = _Env()
    try:
        _reg("activep", "http://active.example/v1", "m-a")
        Config.set_provider_entry("activep", api_base="http://active.example/v1",
                                   model="m-a")
        _reg("cfgp", "http://cfg.example/v1", "m-c")
        Config.set_provider_entry("cfgp", api_base="http://cfg.example/v1",
                                  model="m-c")
        _reg("keyrow", "https://keyrow.example/v1", "m-k", key="sk-kr")
        _reg("bare", "https://bare.example/v1", "m-b")   # keyless: excluded
        Config.PROVIDER = "activep"
        Config.MODEL = "m-a"
        Config.API_BASE = "http://active.example/v1"
        polled = []

        def fake_fetch(base, key=None, timeout=15):
            polled.append(base)
            who = "active" if "active" in base else \
                "cfg" if "cfg." in base else "keyrow" if "keyrow" in base else "bare"
            return [{"id": "m-" + who, "pricing": None, "ctx": None}]

        monkeypatch.setattr(prism32, "fetch_models_from", fake_fetch)
        monkeypatch.setattr(prism32, "_provider_ctx_probe",
                            lambda base, key=None, timeout=4: {"server": None,
                                                               "models": {}})
        entries, fails = prism32._fetch_catalog_entries()
        polled_provs = {e["provider"] for e in entries}
        assert polled_provs == {"activep", "cfgp", "keyrow"}
        assert "bare" not in polled_provs
        assert not fails
    finally:
        env.close()


def test_model_browser_shows_all_providers_and_ctx(capsys, monkeypatch):
    env = _Env()
    try:
        _reg("boxA", "http://boxa.example/v1", "qwen3-7b")
        _reg("boxB", "http://boxb.example/v1", "gemma3-27b")
        Config.PROVIDER = "boxA"
        Config.MODEL = "qwen3-7b"
        Config.API_BASE = "http://boxa.example/v1"
        monkeypatch.setattr(prism32, "_fetch_catalog_entries", _fake_catalog)
        monkeypatch.setattr(prism32, "_pick_model_from_catalog",
                            lambda *a, **k: "")
        prism32.cmd_model_list(input_fn=ScriptedInput(["q"]))
        out = capsys.readouterr().out
        assert "[boxA]" in out and "[boxB]" in out \
            and "[strata-local]" in out and "[keyrow]" in out
        assert "32K" in out and "8K" in out and "128K" in out
        assert "ctx = context size" in out
    finally:
        env.close()


def test_model_pick_persists_provider_max_ctx(monkeypatch):
    env = _Env()
    try:
        _reg("strata-local", "http://strata.example/v1", "strata-1.7b")
        _reg("boxA", "http://boxa.example/v1", "qwen3-7b")
        Config.PROVIDER = "boxA"
        Config.MODEL = "qwen3-7b"
        Config.API_BASE = "http://boxa.example/v1"
        monkeypatch.setattr(prism32, "_fetch_catalog_entries", _fake_catalog)
        monkeypatch.setattr(prism32, "_pick_model_from_catalog",
                            lambda *a, **k: "")
        # pick entry 3 (strata-1.7b) as main; Enter=main role; N=sub-prompt
        prism32.cmd_model_list(input_fn=ScriptedInput(["3", "", "n"]))
        assert Config.PROVIDER == "strata-local"
        assert Config.MODEL == "strata-1.7b"
        # ctx persisted: registry row + config.json providers entry
        assert PROVIDER_REGISTRY["strata-local"].get("max_ctx") == 131072
        with open(Config.CONFIG_FILE) as f:
            disk = json.load(f)
        assert disk["providers"]["strata-local"]["max_ctx"] == 131072
    finally:
        env.close()


def test_set_provider_entry_max_ctx_roundtrip():
    env = _Env()
    try:
        _reg("boxA", "http://boxa.example/v1", "m")
        Config.set_provider_entry("boxA", api_base="http://boxa.example/v1",
                                  model="m", max_ctx=262144)
        with open(Config.CONFIG_FILE) as f:
            disk = json.load(f)
        assert disk["providers"]["boxA"]["max_ctx"] == 262144
        # reload merges it into the registry row
        Config.load_config()
        assert PROVIDER_REGISTRY["boxA"].get("max_ctx") == 262144
        # zero clears
        Config.set_provider_entry("boxA", max_ctx=0)
        with open(Config.CONFIG_FILE) as f:
            disk = json.load(f)
        assert "max_ctx" not in disk["providers"]["boxA"]
    finally:
        env.close()


def test_resolve_context_window_uses_provider_max_ctx():
    env = _Env()
    try:
        _reg("weirdbox", "http://weird.example/v1", "totally-unknown-model-xyz")
        Config.PROVIDER = "weirdbox"
        Config.MODEL = "totally-unknown-model-xyz"
        assert Config.resolve_context_window() == 176000  # fallback
        Config.MAX_CONTEXT_TOKENS = 0
        PROVIDER_REGISTRY["weirdbox"]["max_ctx"] = 100000
        assert Config.resolve_context_window() == 80000   # 100K * 0.80
    finally:
        env.close()


def test_ctx_from_model_entry_shapes():
    assert prism32._ctx_from_model_entry({"context_length": 4096}) == 4096
    assert prism32._ctx_from_model_entry({"max_model_len": 8192}) == 8192
    assert prism32._ctx_from_model_entry({"meta": {"n_ctx": 262144}}) == 262144
    assert prism32._ctx_from_model_entry({"limit": {"context": 131072}}) == 131072
    assert prism32._ctx_from_model_entry({"id": "x"}) is None
    assert prism32._ctx_from_model_entry({"context_length": 0}) is None


def test_provider_ctx_probe_llamacpp_props_and_ollama_tags():
    """llama.cpp /props → default_generation_settings.n_ctx; Ollama
    /api/tags → details.context_length (both verified live)."""
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.endswith("/props"):
                body = json.dumps({"default_generation_settings": {"n_ctx": 200192}}).encode()
            elif self.path.endswith("/api/tags"):
                body = json.dumps({"models": [
                    {"name": "qwen2.5vl:3b", "model": "qwen2.5vl:3b",
                     "details": {"context_length": 128000}}]}).encode()
            elif self.path.endswith("/models"):
                body = b'{"data": [{"id": "qwen2.5vl:3b"}]}'
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.0", 0) if False else ("127.0.0.1", 0), H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        port = srv.server_address[1]
        got = prism32._provider_ctx_probe(f"http://127.0.0.1:{port}/v1")
        assert got["server"] == 200192
        assert got["models"].get("qwen2.5vl:3b") == 128000
        # cached: a second probe does not refetch
        again = prism32._provider_ctx_probe(f"http://127.0.0.1:{port}/v1")
        assert again is got
    finally:
        srv.shutdown()
        prism32._PROVIDER_CTX_CACHE.clear()


# ── live Strata (skippable — only runs on the lab box) ─────────────

def _real_home():
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_dir
    except Exception:
        return os.path.expanduser("~")


def _strata_live_info():
    """(base, key) for the live Strata server on this machine, or None."""
    import urllib.request
    try:
        with urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=2) as r:
            health = json.loads(r.read().decode())
        if not (isinstance(health, dict) and health.get("service") == "strata"):
            return None
    except Exception:
        return None
    key = ""
    try:
        cfg_path = os.path.join(_real_home(), ".prism32", "config.json")
        with open(cfg_path) as f:
            provs = (json.load(f) or {}).get("providers") or {}
        for row in provs.values():
            if not isinstance(row, dict):
                continue
            base = row.get("api_base") or ""
            if _base_endpoint_ok(base) == ("127.0.0.1", 8080):
                ks = prism32._as_key_list(row.get("api_key"))
                if ks:
                    key = ks[0]
                    break
    except Exception:
        key = ""
    return ("http://127.0.0.1:8080/v1", key) if key else None


def _base_endpoint_ok(url):
    try:
        return prism32._base_endpoint(url)
    except Exception:
        return None


@pytest.mark.skipif(_strata_live_info() is None,
                    reason="live Strata server/key not present on this machine")
def test_live_strata_end_to_end():
    base, key = _strata_live_info()
    # 1. detection: keyless probe reports needs-key (not "not an AI server")
    ok, info = _validate_ai_endpoint(base)
    if ok:
        pass  # a stored key already unlocked it via the retry path — fine
    else:
        assert info == "needs API key"
    # 2. key unlocks the catalog, models carry ctx
    models = prism32.fetch_models_from(base, key, timeout=6)
    assert models, "strata /v1/models came back empty with the key"
    assert any(m.get("ctx") for m in models), \
        "strata models should volunteer context size"
    # 3. a real completion goes through with the key (validates
    #    detection + key + routing end to end)
    req = urllib.request.Request(
        base.replace("/v1", "") + "/v1/chat/completions",
        data=json.dumps({"model": models[0]["id"],
                         "messages": [{"role": "user",
                                       "content": "Reply with exactly: OK"}],
                         "max_tokens": 8}).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}"})
    with prism32.urlopen_with_ssl(req, timeout=60) as resp:
        data = json.loads(resp.read().decode())
    assert data.get("choices"), "strata chat completion returned no choices"
