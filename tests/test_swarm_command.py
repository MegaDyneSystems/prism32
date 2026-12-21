"""/swarm — one command that sets up the whole provider swarm.

Covers:
- bare /swarm with mocked scan results → providers added, main agent
  set, SUBAGENT_FALLBACKS wired, at most ONE prompt asked
- /swarm status output format (main + model, workers with color names,
  fallback order)
- /swarm main <name> changes the main agent (old main joins the pool)
- /swarm add / remove (dedupe, unknown names, main protection)
- /swarm reset clears the pool, keeps the main
- single-endpoint case: configured with NO prompt at all
- empty case: no scan results + no usable providers → helpful /setup hint
- merge behavior: configured + keyed registry providers become candidates
- /provider menu [s]warm option wires into cmd_swarm
"""
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import prism32
from prism32 import (
    Config,
    PROVIDER_REGISTRY,
    cmd_provider_menu,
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
        self.tmp = tempfile.mkdtemp(prefix="prism32_swarm_")
        self._cfg = Config.CONFIG_FILE
        Config.CONFIG_FILE = os.path.join(self.tmp, "config.json")
        self._registry = {k: dict(v) for k, v in PROVIDER_REGISTRY.items()}
        self._state = (
            Config.PROVIDER, Config.MODEL, Config.API_BASE, Config.API_KEY,
            list(Config.API_KEYS or []), list(Config.SUBAGENT_FALLBACKS or []),
            Config.SUBAGENT_MODEL, Config.SUBAGENT_PROVIDER,
            Config.CUSTOM_API_BASE, set(Config.SESSION_ONLY_KEYS or set()),
        )
        PROVIDER_REGISTRY.clear()

    def close(self):
        (Config.CONFIG_FILE,) = (self._cfg,)
        PROVIDER_REGISTRY.clear()
        PROVIDER_REGISTRY.update(self._registry)
        (Config.PROVIDER, Config.MODEL, Config.API_BASE, Config.API_KEY,
         _keys, _fb, Config.SUBAGENT_MODEL, Config.SUBAGENT_PROVIDER,
         Config.CUSTOM_API_BASE, _sok) = self._state
        Config.API_KEYS = _keys
        Config.SUBAGENT_FALLBACKS = _fb
        Config.SESSION_ONLY_KEYS = _sok
        shutil.rmtree(self.tmp, ignore_errors=True)


def _reg(name, base, model, key=None):
    row = {"api_base": base, "model": model, "name": name.upper()}
    if key:
        row["default_key"] = key
    PROVIDER_REGISTRY[name] = row


def _scan_two():
    return [
        {"suggest": "llamacpp-42", "label": "llama.cpp server @ 192.168.1.42:8080 (LAN)",
         "api_base": "http://192.168.1.42:8080/v1"},
        {"suggest": "ollama-7", "label": "Ollama @ 192.168.1.7:11434 (LAN)",
         "api_base": "http://192.168.1.7:11434/v1"},
    ]


def _models_two(api_base):
    return ["qwen3-7b", "qwen3-14b"]


# ── bare /swarm ──────────────────────────────────────────────────

def test_bare_swarm_with_scan_results(capsys):
    env = _Env()
    try:
        Config.PROVIDER = ""
        # two checklist steps, both default: Enter keeps the first
        # scanned endpoint as main, Enter keeps every other endpoint in
        # the subagent pool.
        si = ScriptedInput(["", ""])
        members = cmd_swarm("", input_fn=si, scan_fn=_scan_two,
                            models_fn=_models_two)
        assert members == ["llamacpp-42", "ollama-7"]
        # every found endpoint auto-added with base + first model
        assert PROVIDER_REGISTRY["llamacpp-42"]["api_base"] == "http://192.168.1.42:8080/v1"
        assert PROVIDER_REGISTRY["ollama-7"]["api_base"] == "http://192.168.1.7:11434/v1"
        assert PROVIDER_REGISTRY["llamacpp-42"]["model"] == "qwen3-7b"
        # main agent wired (provider + model + base)
        assert Config.PROVIDER == "llamacpp-42"
        assert Config.MODEL == "qwen3-7b"
        assert Config.API_BASE == "http://192.168.1.42:8080/v1"
        # the rest = subagent pool + fallback chain
        assert Config.SUBAGENT_FALLBACKS == ["ollama-7"]
        # TWO checklist prompts: main pick + subagent pool pick
        assert len(si.seen) == 2
        assert "main" in si.seen[0][0].lower()
        assert "subagent" in si.seen[1][0].lower()
        # summary printed
        out = capsys.readouterr().out
        assert "SWARM" in out
        assert "llamacpp-42" in out and "ollama-7" in out
        assert "failover" in out.lower()
    finally:
        env.close()


def test_bare_swarm_enter_defaults_to_first_local(capsys):
    env = _Env()
    try:
        Config.PROVIDER = ""
        si = ScriptedInput(["", ""])   # plain Enter on both checklists
        members = cmd_swarm("", input_fn=si, scan_fn=_scan_two,
                            models_fn=_models_two)
        assert members[0] == "llamacpp-42"   # first scanned endpoint
        assert Config.PROVIDER == "llamacpp-42"
        assert Config.SUBAGENT_FALLBACKS == ["ollama-7"]
    finally:
        env.close()


def test_bare_swarm_single_endpoint_no_prompt(capsys):
    env = _Env()
    try:
        Config.PROVIDER = ""
        # ScriptedInput([]) raises StopIteration if input() is ever
        # called — proving the single-endpoint path asks NOTHING.
        si = ScriptedInput([])
        members = cmd_swarm("", input_fn=si,
                            scan_fn=lambda: [{"suggest": "solo-1",
                                              "label": "solo box",
                                              "api_base": "http://192.168.1.9:8080/v1"}],
                            models_fn=lambda base: ["m-x"])
        assert members == ["solo-1"]
        assert Config.PROVIDER == "solo-1"
        assert Config.MODEL == "m-x"
        assert Config.SUBAGENT_FALLBACKS == []
        assert si.seen == []
        out = capsys.readouterr().out
        assert "single provider" in out
    finally:
        env.close()


def test_bare_swarm_empty_case(capsys):
    env = _Env()
    try:
        Config.PROVIDER = ""
        members = cmd_swarm("", input_fn=ScriptedInput([]),
                            scan_fn=lambda: [], models_fn=lambda base: [])
        assert members == []
        out = capsys.readouterr().out
        assert "No endpoints found" in out
        assert "/setup" in out
    finally:
        env.close()


def test_bare_swarm_merges_configured_providers(capsys, monkeypatch):
    """No scan hits → already-configured providers (config.json) still
    form the swarm; the current provider is the default main."""
    env = _Env()
    try:
        # configured providers must pass the AI-ness check to join —
        # stub the validator (the fake domains serve nothing).
        monkeypatch.setattr(prism32, "_validate_ai_endpoint",
                            lambda base, key="", timeout=4: (True, "m"))
        _reg("cloudy", "https://api.cloud.example/v1", "cm")
        Config.set_provider_entry("cloudy", api_base="https://api.cloud.example/v1",
                                  model="cm")
        _reg("boxy", "http://192.168.1.5:8080/v1", "bm")
        Config.set_provider_entry("boxy", api_base="http://192.168.1.5:8080/v1",
                                  model="bm")
        Config.PROVIDER = "cloudy"
        Config.MODEL = "cm"
        # boxy as main: 'down' moves to the second row (boxy), space
        # radios the [X] onto it, Enter confirms; Enter on the pool
        # checklist keeps cloudy as the worker.
        si = ScriptedInput(["down space", "", ""])
        members = cmd_swarm("", input_fn=si, scan_fn=lambda: [],
                            models_fn=lambda b: [])
        assert members == ["boxy", "cloudy"]
        assert Config.PROVIDER == "boxy"
        assert Config.MODEL == "bm"
        assert Config.SUBAGENT_FALLBACKS == ["cloudy"]
        # Enter-only would have kept the current provider (cloudy) as main
        assert len(si.seen) == 3
    finally:
        env.close()


def test_bare_swarm_uses_keyed_registry_provider(capsys, monkeypatch):
    """A keyed registry row (cloud provider with a stored key, no scan)
    qualifies for the swarm even without a config.json entry."""
    env = _Env()
    try:
        monkeypatch.setattr(prism32, "_validate_ai_endpoint",
                            lambda base, key="", timeout=4: (True, "km"))
        _reg("keyed", "https://keyed.example/v1", "km", key="sk-9")
        Config.PROVIDER = ""
        members = cmd_swarm("", input_fn=ScriptedInput([]), scan_fn=lambda: [])
        assert members == ["keyed"]
        assert Config.PROVIDER == "keyed"
        assert Config.MODEL == "km"
    finally:
        env.close()


def test_bare_swarm_skips_keyless_factory_builtins(capsys):
    """Factory built-ins with no key and no config entry never auto-join."""
    env = _Env()
    try:
        _reg("bare", "http://bare.example/v1", "")   # keyless, no config entry
        Config.PROVIDER = ""
        members = cmd_swarm("", input_fn=ScriptedInput([]), scan_fn=lambda: [])
        assert members == []
        out = capsys.readouterr().out
        assert "No endpoints found" in out
    finally:
        env.close()


# ── /swarm status ────────────────────────────────────────────────

def test_swarm_status_format(capsys):
    env = _Env()
    try:
        _reg("p1", "http://p1.example/v1", "m1")
        _reg("p2", "http://p2.example/v1", "m2")
        _reg("p3", "http://p3.example/v1", "m3")
        Config.PROVIDER = "p1"
        Config.MODEL = "m1"
        Config.SUBAGENT_FALLBACKS = ["p2", "p3"]
        members = cmd_swarm("status")
        assert members == ["p1", "p2", "p3"]
        out = capsys.readouterr().out
        assert "main" in out
        assert "p1" in out and "p2" in out and "p3" in out
        assert "m1" in out                       # main model shown
        assert "p1 → p2 → p3" in out             # fallback order
        for cname in ("cyan", "pink"):           # worker color names shown
            assert cname in out
    finally:
        env.close()


def test_swarm_status_single_provider(capsys):
    env = _Env()
    try:
        _reg("only", "http://only.example/v1", "m1")
        Config.PROVIDER = "only"
        Config.MODEL = "m1"
        Config.SUBAGENT_FALLBACKS = []
        members = cmd_swarm("status")
        assert members == ["only"]
        out = capsys.readouterr().out
        assert "single provider" in out
        assert "/swarm" in out
    finally:
        env.close()


# ── /swarm main ──────────────────────────────────────────────────

def test_swarm_main_changes_main(capsys):
    env = _Env()
    try:
        _reg("p1", "http://p1.example/v1", "m1")
        _reg("p2", "http://p2.example/v1", "m2")
        _reg("p3", "http://p3.example/v1", "m3")
        Config.PROVIDER = "p1"
        Config.MODEL = "m1"
        Config.SUBAGENT_FALLBACKS = ["p2", "p3"]
        members = cmd_swarm("main p2")
        assert Config.PROVIDER == "p2"
        assert Config.MODEL == "m2"
        assert Config.API_BASE == "http://p2.example/v1"
        assert members[0] == "p2"
        # role swap: old main joined the pool, new main left it
        assert "p1" in Config.SUBAGENT_FALLBACKS
        assert "p2" not in Config.SUBAGENT_FALLBACKS
    finally:
        env.close()


def test_swarm_main_already_main(capsys):
    env = _Env()
    try:
        _reg("p1", "http://p1.example/v1", "m1")
        Config.PROVIDER = "p1"
        Config.MODEL = "m1"
        Config.SUBAGENT_FALLBACKS = []
        members = cmd_swarm("main p1")
        assert Config.PROVIDER == "p1"
        assert members == ["p1"]
        out = capsys.readouterr().out
        assert "already the main agent" in out
    finally:
        env.close()


def test_swarm_main_unknown(capsys):
    env = _Env()
    try:
        _reg("p1", "http://p1.example/v1", "m1")
        Config.PROVIDER = "p1"
        Config.MODEL = "m1"
        members = cmd_swarm("main nosuch")
        assert members == []
        assert Config.PROVIDER == "p1"
    finally:
        env.close()


# ── /swarm add / remove / reset ──────────────────────────────────

def test_swarm_add_and_remove(capsys):
    env = _Env()
    try:
        _reg("p1", "http://p1.example/v1", "m1")
        _reg("p2", "http://p2.example/v1", "m2")
        _reg("p3", "http://p3.example/v1", "m3")
        Config.PROVIDER = "p1"
        Config.MODEL = "m1"
        Config.SUBAGENT_FALLBACKS = ["p2"]

        members = cmd_swarm("add p3")
        assert Config.SUBAGENT_FALLBACKS == ["p2", "p3"]
        assert members == ["p1", "p2", "p3"]

        # duplicate add → no-op
        cmd_swarm("add p3")
        assert Config.SUBAGENT_FALLBACKS == ["p2", "p3"]

        # adding the main agent is a role question, not a pool add
        cmd_swarm("add p1")
        assert Config.SUBAGENT_FALLBACKS == ["p2", "p3"]

        # unknown provider → hint, nothing changes
        r = cmd_swarm("add nosuch")
        assert r == []
        assert Config.SUBAGENT_FALLBACKS == ["p2", "p3"]

        members = cmd_swarm("remove p3")
        assert Config.SUBAGENT_FALLBACKS == ["p2"]
        assert members == ["p1", "p2"]

        # not-in-swarm remove → no-op
        cmd_swarm("remove ghost")
        assert Config.SUBAGENT_FALLBACKS == ["p2"]

        # the MAIN agent cannot be removed from the swarm
        cmd_swarm("remove p1")
        assert Config.SUBAGENT_FALLBACKS == ["p2"]
        out = capsys.readouterr().out
        assert "MAIN agent" in out
    finally:
        env.close()


def test_swarm_reset(capsys):
    env = _Env()
    try:
        _reg("p1", "http://p1.example/v1", "m1")
        _reg("p2", "http://p2.example/v1", "m2")
        Config.PROVIDER = "p1"
        Config.MODEL = "m1"
        Config.SUBAGENT_FALLBACKS = ["p2"]
        members = cmd_swarm("reset")
        assert Config.SUBAGENT_FALLBACKS == []
        assert Config.PROVIDER == "p1"      # main unchanged
        assert members == ["p1"]
        out = capsys.readouterr().out
        assert "Swarm cleared" in out
    finally:
        env.close()


def test_swarm_unknown_subcommand_shows_usage(capsys):
    env = _Env()
    try:
        r = cmd_swarm("frobnicate")
        assert r == []
        out = capsys.readouterr().out
        assert "Unknown subcommand" in out
        assert "/swarm status" in out
    finally:
        env.close()


# ── /provider menu [s]warm wiring ─────────────────────────────────

def test_provider_menu_swarm_option(monkeypatch, capsys):
    env = _Env()
    try:
        calls = []

        def _fake_swarm(args_str="", input_fn=input, scan_fn=None, models_fn=None):
            calls.append(args_str)
            return []

        monkeypatch.setattr(prism32, "cmd_swarm", _fake_swarm)
        si = ScriptedInput(["s", "q"])
        cmd_provider_menu(input_fn=si, detect_fn=lambda: [])
        assert calls == [""]   # [s]warm runs the full auto swarm setup
        # the menu advertises the option in its prompt line
        assert any("[s]warm" in p for p, _a in si.seen)
    finally:
        env.close()
