"""Feature 2 — /provider autoscan (also /lan scan).

Sweeps the local subnet for OpenAI-compatible servers (llama.cpp, ollama,
vLLM, LocalAI, KoboldCpp, ...) on ports 8080/8000/8081/5000/11434/8090,
lists each server's available models, and lets the user add any found
server as a provider.
"""
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import prism32
from prism32 import (
    AUTOSCAN_PORTS,
    Config,
    PROVIDER_REGISTRY,
    cmd_provider_autoscan,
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
    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="prism32_autoscan_")
        self._orig = (Config.CONFIG_FILE, Config.PROVIDER)
        Config.CONFIG_FILE = os.path.join(self.tmp, "config.json")
        self._registry_snapshot = {k: dict(v) for k, v in PROVIDER_REGISTRY.items()}
        self._fb_snapshot = list(Config.SUBAGENT_FALLBACKS or [])

    def close(self):
        (Config.CONFIG_FILE, Config.PROVIDER) = self._orig
        PROVIDER_REGISTRY.clear()
        PROVIDER_REGISTRY.update(self._registry_snapshot)
        Config.SUBAGENT_FALLBACKS = self._fb_snapshot
        shutil.rmtree(self.tmp, ignore_errors=True)


def _scan_stub():
    return [
        {"suggest": "llamacpp-42", "label": "llama.cpp server @ 192.168.1.42:8080 (LAN)",
         "api_base": "http://192.168.1.42:8080/v1"},
        {"suggest": "ollama-7", "label": "Ollama @ 192.168.1.7:11434 (LAN)",
         "api_base": "http://192.168.1.7:11434/v1"},
    ]


def _models_stub(api_base):
    return ["qwen3-7b", "qwen3-14b"]


def test_autoscan_covers_required_ports():
    ports = [p for p, _s, _l in AUTOSCAN_PORTS]
    for required in (8080, 8000, 8081, 5000, 11434, 8090):
        assert required in ports


def test_autoscan_lists_servers_with_models():
    env = _Env()
    try:
        # "4" = pick individually mode (multi-endpoint prompt), "q" = quit
        added = cmd_provider_autoscan(input_fn=ScriptedInput(["4", "q"]),
                                      scan_fn=_scan_stub, models_fn=_models_stub)
        assert added == []
    finally:
        env.close()


def test_autoscan_adds_found_server_as_provider():
    env = _Env()
    try:
        si = ScriptedInput(["4", "1", "q"])
        added = cmd_provider_autoscan(input_fn=si, scan_fn=_scan_stub,
                                      models_fn=_models_stub)
        # UX fix: configuring ONE endpoint wires the REST as the subagent
        # swarm + fallback chain automatically (no separate prompt).
        assert sorted(added) == ["llamacpp-42", "ollama-7"]
        assert "llamacpp-42" in PROVIDER_REGISTRY
        assert PROVIDER_REGISTRY["llamacpp-42"]["api_base"] == "http://192.168.1.42:8080/v1"
        assert PROVIDER_REGISTRY["llamacpp-42"]["model"] == "qwen3-7b"
        # the others become subagent providers + fallbacks
        assert "ollama-7" in PROVIDER_REGISTRY
        assert "ollama-7" in (Config.SUBAGENT_FALLBACKS or [])
    finally:
        env.close()


def test_autoscan_add_all():
    env = _Env()
    try:
        si = ScriptedInput(["4", "a"])
        added = cmd_provider_autoscan(input_fn=si, scan_fn=_scan_stub,
                                      models_fn=_models_stub)
        assert sorted(added) == ["llamacpp-42", "ollama-7"]
    finally:
        env.close()


def test_autoscan_empty_scan():
    env = _Env()
    try:
        added = cmd_provider_autoscan(input_fn=ScriptedInput([]),
                                      scan_fn=lambda: [], models_fn=_models_stub)
        assert added == []
    finally:
        env.close()
