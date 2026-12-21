# Spawn-banner truthfulness + deterministic round-robin (live report
# 2026-12-21, v7.9.7): the pool rotation claim ran inside _run_loop
# (thread body), so the SPAWNED SUBAGENT banner raced the routing and
# printed the MAIN provider's inherited model name (and no Provider:
# line) for a subagent that actually started on a rotated worker —
# live evidence: sa_0 started on llamacpp8082-167 while its banner said
# "Model: qwen4-35b-a3b-gsq-rco-iq3_s" (strata's model). Routing now
# resolves at SPAWN time (_resolve_pool_routing) — banner truthful,
# rapid spawns keep deterministic slot order.
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import prism32
from prism32 import Config, PROVIDER_REGISTRY, SubAgent


def _setup_pool(monkeypatch):
    snapshot = {k: dict(v) for k, v in PROVIDER_REGISTRY.items()}
    orig = (Config.PROVIDER, Config.MODEL, Config.API_KEY, Config.API_BASE,
            Config.SUBAGENT_FALLBACKS, Config.SUBAGENT_PROVIDER)
    PROVIDER_REGISTRY.clear()
    PROVIDER_REGISTRY["mainprov"] = {
        "api_base": "http://main.example/v1", "model": "main-model-9b",
        "default_key": "sk-m", "name": "Main"}
    PROVIDER_REGISTRY["worker1"] = {
        "api_base": "http://w1.example/v1", "model": "worker1-model",
        "default_key": "sk-1", "name": "W1"}
    PROVIDER_REGISTRY["worker2"] = {
        "api_base": "http://w2.example/v1", "model": "worker2-model",
        "default_key": "sk-2", "name": "W2"}
    Config.PROVIDER = "mainprov"
    Config.MODEL = "main-model-9b"
    Config.API_KEY = "sk-m"
    Config.API_BASE = "http://main.example/v1"
    Config.SUBAGENT_FALLBACKS = ["worker1", "worker2"]
    Config.SUBAGENT_PROVIDER = ""
    prism32._reset_subagent_rotation()
    return snapshot, orig


def _teardown(snapshot, orig):
    Config.PROVIDER, Config.MODEL, Config.API_KEY, Config.API_BASE = orig[:4]
    Config.SUBAGENT_FALLBACKS, Config.SUBAGENT_PROVIDER = orig[4:]
    PROVIDER_REGISTRY.clear()
    PROVIDER_REGISTRY.update(snapshot)
    prism32._reset_subagent_rotation()


def test_pool_routing_resolves_at_spawn_time(monkeypatch):
    """run_async resolves the rotation slot BEFORE the thread starts, so
    the banner can print the real provider+model (no race)."""
    snapshot, orig = _setup_pool(monkeypatch)
    try:
        sa = SubAgent("banner task")
        assert not getattr(sa, "_routing_resolved", False)
        sa._resolve_pool_routing()
        # first claim = slot 0 = main provider
        assert sa.resolved_provider == "mainprov"
        assert sa._rt[2] == "main-model-9b"
        # second spawn claims the next slot (worker1) — at spawn time
        sa2 = SubAgent("banner task 2")
        sa2._resolve_pool_routing()
        assert sa2.resolved_provider == "worker1"
        assert sa2._rt[2] == "worker1-model", (
            "rotated run must use the target provider's registered model")
        # fallback chain = the pool behind the slot
        assert sa2.fallback_providers == ["worker2", "mainprov"] or \
            sa2.fallback_providers == ["mainprov", "worker2"], sa2.fallback_providers
    finally:
        _teardown(snapshot, orig)


def test_spawn_banner_shows_resolved_model_and_provider(monkeypatch, capsys):
    """The SPAWNED SUBAGENT banner must show the model the run will
    actually use (the rotated worker's model), plus a Provider: line —
    not the main box's inherited model name."""
    snapshot, orig = _setup_pool(monkeypatch)
    try:
        # claim slot 0 on main first so sa_banner lands on worker1
        prism32._claim_subagent_pool_slot()
        sa = SubAgent("banner truth test")
        sa.run_async(quiet=False)
        out = capsys.readouterr().out
        assert "SPAWNED SUBAGENT" in out
        assert "worker1-model" in out, (
            "banner must show the rotated provider's model, got:\n" + out)
        assert "main-model-9b" not in out, (
            "banner must not show the main box's inherited model, got:\n" + out)
        assert "Provider: worker1" in out, (
            "banner must disclose the rotated provider, got:\n" + out)
    finally:
        _teardown(snapshot, orig)


def test_rapid_spawns_keep_deterministic_rotation(monkeypatch):
    """Spawn order = slot order: 4 rapid spawns cover the pool in order
    (main, w1, w2, main) instead of racing thread starts."""
    snapshot, orig = _setup_pool(monkeypatch)
    try:
        order = []
        for i in range(4):
            sa = SubAgent(f"task {i}")
            sa._resolve_pool_routing()
            order.append(sa.resolved_provider)
        assert order == ["mainprov", "worker1", "worker2", "mainprov"], order
    finally:
        _teardown(snapshot, orig)


def test_midrun_failover_uses_target_model_not_main_model(monkeypatch):
    """A run without an EXPLICIT model that fails over mid-run must use
    the TARGET provider's model — not drag the main box's model id to a
    foreign endpoint (404s there)."""
    snapshot, orig = _setup_pool(monkeypatch)
    try:
        monkeypatch.setattr(prism32, "ask_ai",
                            lambda *a, **k: "[HTTP ERROR 429] slow down")
        monkeypatch.setattr(prism32, "check_endpoint_reachable",
                            lambda *a, **k: (True, ""))
        monkeypatch.setattr(prism32, "_SA_RETRY_DELAY_BASE", 0)
        monkeypatch.setattr(prism32, "_FAILOVER_PROVIDER_BUDGET", -1)
        # sa starts pinned to worker1 (not the main provider) with NO
        # explicit model arg — self.model is mainprov's model name.
        sa = SubAgent("failover model test", max_steps=4, provider="worker1",
                      fallback_providers=["worker2"])
        seen = {}
        orig_rt = prism32.resolve_runtime

        def spy_rt(prov, model=None):
            seen[prov] = model
            return orig_rt(prov, model)

        monkeypatch.setattr(prism32, "resolve_runtime", spy_rt)
        sa._run_loop()
        # worker2 was resolved WITHOUT the main model dragged along
        assert "worker2" in seen, seen
        assert seen["worker2"] in (None, "worker2-model"), (
            "failover must use the target's registered model, got %r" % seen["worker2"])
    finally:
        _teardown(snapshot, orig)
