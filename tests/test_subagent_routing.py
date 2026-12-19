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


# ── Issue 5: faster failover on dead endpoints (2026-12 UX fixes) ─────

def test_fallback_chain_excludes_primary_and_unknown():
    snapshot = {k: dict(v) for k, v in PROVIDER_REGISTRY.items()}
    fb = list(Config.SUBAGENT_FALLBACKS or [])
    try:
        PROVIDER_REGISTRY.clear()
        PROVIDER_REGISTRY["p1"] = {"api_base": "http://p1.example/v1", "name": "P1"}
        PROVIDER_REGISTRY["p2"] = {"api_base": "http://p2.example/v1", "name": "P2"}
        Config.SUBAGENT_FALLBACKS = ["p1", "p2", "ghost", "p2"]
        assert prism32._fallback_chain("p1") == ["p2"]   # primary + unknown dropped
        assert prism32._fallback_chain("p2") == ["p1"]
        Config.SUBAGENT_FALLBACKS = []
        assert prism32._fallback_chain("p1") == []
    finally:
        Config.SUBAGENT_FALLBACKS = fb
        PROVIDER_REGISTRY.clear()
        PROVIDER_REGISTRY.update(snapshot)


def test_seed_subagent_fallbacks_prefers_configured_chain():
    snapshot = {k: dict(v) for k, v in PROVIDER_REGISTRY.items()}
    fb = list(Config.SUBAGENT_FALLBACKS or [])
    try:
        PROVIDER_REGISTRY.clear()
        # keyless-but-configured fallback must still seed (the autoscan
        # swarm pool is keyless) even though the auto-derive skips it
        PROVIDER_REGISTRY["p1"] = {"api_base": "http://p1.example/v1",
                                   "default_key": "sk-1", "name": "P1"}
        PROVIDER_REGISTRY["pool"] = {"api_base": "http://pool.example/v1", "name": "POOL"}
        Config.SUBAGENT_FALLBACKS = ["pool"]
        assert prism32._seed_subagent_fallbacks("p1") == ["pool"]
        Config.SUBAGENT_FALLBACKS = []
        assert prism32._seed_subagent_fallbacks("p1") == []   # pool is keyless
    finally:
        Config.SUBAGENT_FALLBACKS = fb
        PROVIDER_REGISTRY.clear()
        PROVIDER_REGISTRY.update(snapshot)


def test_failover_budget_is_small():
    # The dead-endpoint failover must fire in seconds, not the 30-minute park
    assert 0 < prism32._FAILOVER_PROVIDER_BUDGET <= 60


def test_subagent_rotates_after_budget_on_slow_failure(monkeypatch):
    """500s are NOT rate-limited yet a dead endpoint must still rotate once
    the per-provider retry budget (~30s) is burned."""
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

        monkeypatch.setattr(prism32, "ask_ai",
                            lambda *a, **k: "[HTTP ERROR 500] boom")
        monkeypatch.setattr(prism32, "check_endpoint_reachable", lambda *a, **k: (True, ""))
        monkeypatch.setattr(prism32, "_SA_RETRY_DELAY_BASE", 0)
        # budget already burned: the first failure must rotate
        monkeypatch.setattr(prism32, "_FAILOVER_PROVIDER_BUDGET", -1)

        sa = SubAgent("doomed", max_steps=4, provider="p1",
                      fallback_providers=["p2"])
        sa._run_loop()
        assert sa.used_providers == ["p1", "p2"]
    finally:
        PROVIDER_REGISTRY.clear()
        PROVIDER_REGISTRY.update(snapshot)
        (Config.PROVIDER, Config.MODEL, Config.API_KEY, Config.API_BASE) = orig


def test_subagent_empty_ladder_exhaustion_rotates(monkeypatch):
    """ollama-163 compat incident 2026-12-18: an endpoint that answers
    HTTP 200 with an empty body ('' — /v1/models fine, completions {})
    burned the 3-retry 'empty' ladder in ~6s, far under the 30s elapsed
    failover budget, and the run DIED with [SUBAGENT ERROR] No response
    without ever rotating to the healthy fallback. Ladder exhaustion must
    be a failover trigger when fallback providers remain."""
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

        calls = {"bases": []}

        def fake_ask_ai(messages, stream=None, api_base=None, **k):
            calls["bases"].append(api_base)
            # p1 answers empty 200s forever; p2 works
            if "p1.example" in str(api_base):
                return ""
            return "task complete: fixed"

        monkeypatch.setattr(prism32, "ask_ai", fake_ask_ai)
        monkeypatch.setattr(prism32, "check_endpoint_reachable", lambda *a, **k: (True, ""))
        monkeypatch.setattr(prism32, "_SA_EMPTY_RETRY_DELAY", 0)
        # Realistic budget: elapsed-time branch must NOT fire (~6s of
        # zero-delay retries < 30) — only ladder exhaustion rotates.
        monkeypatch.setattr(prism32, "_FAILOVER_PROVIDER_BUDGET", 30)

        sa = SubAgent("t", max_steps=8, provider="p1", fallback_providers=["p2"])
        sa._run_loop()
        assert sa.used_providers == ["p1", "p2"], (
            "empty-200 endpoint must rotate to the fallback, got %r" % (sa.used_providers,))
        assert sa.resolved_provider == "p2"
        assert not str(sa.result or "").startswith("[SUBAGENT ERROR]")
        assert sa.result == "task complete: fixed"
        # p1 was tried, retried, then abandoned for p2 — never re-visited
        assert calls["bases"].count("http://p1.example/v1") >= 3
        assert calls["bases"].count("http://p2.example/v1") >= 1
    finally:
        PROVIDER_REGISTRY.clear()
        PROVIDER_REGISTRY.update(snapshot)
        (Config.PROVIDER, Config.MODEL, Config.API_KEY, Config.API_BASE) = orig


def test_subagent_preflight_fails_over_to_fallback(monkeypatch):
    """A disappeared local endpoint must route the run to the fallback
    pool at the pre-flight instead of dying with 'unreachable'."""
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

        monkeypatch.setattr(prism32, "ask_ai", lambda *a, **k: "task done")
        monkeypatch.setattr(
            prism32, "check_endpoint_reachable",
            lambda base, **k: (False, "refused") if "p1" in str(base) else (True, ""))

        sa = SubAgent("t", max_steps=2, provider="p1", fallback_providers=["p2"])
        sa._run_loop()
        assert sa.used_providers == ["p1", "p2"]
        assert sa.resolved_provider == "p2"
        assert not str(sa.result or "").startswith("[SUBAGENT ERROR]")
    finally:
        PROVIDER_REGISTRY.clear()
        PROVIDER_REGISTRY.update(snapshot)
        (Config.PROVIDER, Config.MODEL, Config.API_KEY, Config.API_BASE) = orig


def test_subagent_seeds_fallbacks_from_configured_chain(monkeypatch):
    """Config.SUBAGENT_FALLBACKS (the swarm pool registered by autoscan /
    the fallback prompt) drives the auto-failover — not just keyed
    alternates."""
    snapshot = {k: dict(v) for k, v in PROVIDER_REGISTRY.items()}
    orig = (Config.PROVIDER, Config.MODEL, Config.API_KEY, Config.API_BASE)
    fb = list(Config.SUBAGENT_FALLBACKS or [])
    try:
        PROVIDER_REGISTRY.clear()
        PROVIDER_REGISTRY["p1"] = {"api_base": "http://p1.example/v1", "model": "m",
                                   "default_key": "sk-1", "name": "P1"}
        PROVIDER_REGISTRY["pool"] = {"api_base": "http://pool.example/v1", "model": "m",
                                     "name": "POOL"}
        Config.PROVIDER = "p1"
        Config.MODEL = "m"
        Config.API_KEY = "sk-1"
        Config.API_BASE = "http://p1.example/v1"
        Config.SUBAGENT_FALLBACKS = ["pool"]

        monkeypatch.setattr(prism32, "ask_ai",
                            lambda *a, **k: "[HTTP ERROR 429] slow down")
        monkeypatch.setattr(prism32, "check_endpoint_reachable", lambda *a, **k: (True, ""))
        monkeypatch.setattr(prism32, "_SA_RETRY_DELAY_BASE", 0)

        sa = SubAgent("doomed", max_steps=6, provider="p1")   # fallbacks auto
        sa._run_loop()
        assert sa.used_providers == ["p1", "pool"]
    finally:
        Config.SUBAGENT_FALLBACKS = fb
        PROVIDER_REGISTRY.clear()
        PROVIDER_REGISTRY.update(snapshot)
        (Config.PROVIDER, Config.MODEL, Config.API_KEY, Config.API_BASE) = orig
