"""Feature 3 — multi-provider routing for subagents.

SubAgents carry a fallback provider list; when the primary provider fails
with 429/timeout after 2 retries, the run routes to the next provider.
Each subagent tracks which provider(s) it used and shows them in
/subagents (status_str).
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import prism32
from prism32 import Config, PROVIDER_REGISTRY, SubAgent, _resp_rate_limited


def _rate_limited_ai(*a, **k):
    return "[HTTP ERROR 429] rate limit exceeded"


def test_resp_rate_limited_classification():
    assert _resp_rate_limited("[HTTP ERROR 429] slow down")
    assert _resp_rate_limited("[NETWORK ERROR] timed out")
    assert not _resp_rate_limited("[HTTP ERROR 401] bad key")
    assert not _resp_rate_limited("[HTTP ERROR 402] billing")
    assert not _resp_rate_limited("normal content")


def test_subagent_init_accepts_fallback_list():
    sa = SubAgent("task", fallback_providers=["p2", "p3"])
    assert sa.fallback_providers == ["p2", "p3"]
    assert sa.used_providers == []
    sa2 = SubAgent("task")
    assert sa2.fallback_providers == []


def test_subagent_status_str_shows_provider(monkeypatch):
    sa = SubAgent("queued-ish")
    sa.used_providers = ["openrouter"]
    assert "prov: openrouter" in sa.status_str()
    sa.used_providers = ["openrouter", "neuralwatt"]
    s = sa.status_str()
    assert "openrouter" in s and "neuralwatt" in s


def test_subagent_switches_provider_after_retries(monkeypatch):
    snapshot = {k: dict(v) for k, v in PROVIDER_REGISTRY.items()}
    orig = (Config.PROVIDER, Config.MODEL, Config.API_KEY, Config.API_BASE)
    try:
        PROVIDER_REGISTRY.clear()
        PROVIDER_REGISTRY["p1"] = {"api_base": "http://p1.example/v1", "model": "m",
                                   "default_key": "sk-1", "name": "P1"}
        PROVIDER_REGISTRY["p2"] = {"api_base": "http://p2.example/v1", "model": "m",
                                   "default_key": "sk-2", "name": "P2"}
        Config.PROVIDER = "p1"
        Config.MODEL = "m"
        Config.API_KEY = "sk-1"
        Config.API_BASE = "http://p1.example/v1"

        monkeypatch.setattr(prism32, "ask_ai", _rate_limited_ai)
        monkeypatch.setattr(prism32, "check_endpoint_reachable", lambda *a, **k: (True, ""))
        # zero backoff so the retry ladder runs instantly
        monkeypatch.setattr(prism32, "_SA_RETRY_DELAY_BASE", 0)

        sa = SubAgent("doomed", max_steps=6, provider="p1",
                      fallback_providers=["p2"])
        sa._run_loop()
        assert sa.used_providers == ["p1", "p2"]
        assert "p1" in sa.status_str() and "p2" in sa.status_str()
        assert sa.done
    finally:
        PROVIDER_REGISTRY.clear()
        PROVIDER_REGISTRY.update(snapshot)
        (Config.PROVIDER, Config.MODEL, Config.API_KEY, Config.API_BASE) = orig


def test_subagent_no_fallback_stays_on_primary(monkeypatch):
    snapshot = {k: dict(v) for k, v in PROVIDER_REGISTRY.items()}
    orig = (Config.PROVIDER, Config.MODEL, Config.API_KEY, Config.API_BASE)
    try:
        PROVIDER_REGISTRY.clear()
        PROVIDER_REGISTRY["p1"] = {"api_base": "http://p1.example/v1", "model": "m",
                                   "default_key": "sk-1", "name": "P1"}
        Config.PROVIDER = "p1"
        Config.MODEL = "m"
        Config.API_KEY = "sk-1"
        Config.API_BASE = "http://p1.example/v1"

        monkeypatch.setattr(prism32, "ask_ai", _rate_limited_ai)
        monkeypatch.setattr(prism32, "check_endpoint_reachable", lambda *a, **k: (True, ""))
        monkeypatch.setattr(prism32, "_SA_RETRY_DELAY_BASE", 0)

        sa = SubAgent("doomed", max_steps=6, provider="p1", fallback_providers=[])
        sa._run_loop()
        assert sa.used_providers == ["p1"]
    finally:
        PROVIDER_REGISTRY.clear()
        PROVIDER_REGISTRY.update(snapshot)
        (Config.PROVIDER, Config.MODEL, Config.API_KEY, Config.API_BASE) = orig


def test_default_subagent_fallbacks_require_key_and_base():
    snapshot = {k: dict(v) for k, v in PROVIDER_REGISTRY.items()}
    try:
        PROVIDER_REGISTRY.clear()
        PROVIDER_REGISTRY["keyed"] = {"api_base": "http://k.example/v1",
                                      "default_key": "sk", "name": "K"}
        PROVIDER_REGISTRY["keyless"] = {"api_base": "http://n.example/v1", "name": "N"}
        PROVIDER_REGISTRY["baseless"] = {"default_key": "sk", "name": "B"}
        got = prism32._default_subagent_fallbacks("keyed")
        assert got == []
        got = prism32._default_subagent_fallbacks("other")
        assert got == ["keyed"]
    finally:
        PROVIDER_REGISTRY.clear()
        PROVIDER_REGISTRY.update(snapshot)
