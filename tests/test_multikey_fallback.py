"""Feature 1 — multi-key provider fallback.

A provider's `api_key` may be a single string OR a list of strings (the
fallback chain). When a request hits 429 (rate limit) / 402 (payment
required) and more keys are configured, ask_ai retries with the next key.
`/provider key <name> add <key>` appends a fallback key and
`/provider list` shows the key count (e.g. "openrouter (2 keys)").
"""
import io
import json
import os
import shutil
import sys
import tempfile
import urllib.error
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import prism32
from prism32 import (
    Config,
    PROVIDER_REGISTRY,
    _as_key_list,
    _row_key_list,
    _set_row_keys,
    _store_key_value,
    key_fallback_chain,
)


def _http_error(code, body=b'{"error":"x"}'):
    import email.message
    hdrs = email.message.Message()
    return urllib.error.HTTPError("http://x/v1/chat/completions", code,
                                  "err", hdrs, io.BytesIO(body))


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _KeyRoutingEnv:
    """Fake urlopen that 429/402s every request made with a denied key and
    answers 200 for the rest. Records the Authorization header per call."""

    def __init__(self, denied, code=429):
        self.denied = set(denied)
        self.code = code
        self.seen = []

    def __call__(self, req, **kwargs):
        hdrs = {k.lower(): v for k, v in (req.headers or {}).items()}
        key = (hdrs.get("authorization") or "").replace("Bearer ", "")
        self.seen.append(key)
        if key in self.denied:
            raise _http_error(self.code)
        return _FakeResp({"choices": [{"message": {"content": "ok"}}]})


class _Env:
    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="prism32_multikey_")
        self._orig = (Config.CONFIG_FILE, Config.PROVIDER, Config.API_KEY,
                      Config.API_BASE, Config.MODEL)
        Config.CONFIG_FILE = os.path.join(self.tmp, "config.json")
        self._registry_snapshot = {k: dict(v) for k, v in PROVIDER_REGISTRY.items()}

    def close(self):
        (Config.CONFIG_FILE, Config.PROVIDER, Config.API_KEY,
         Config.API_BASE, Config.MODEL) = self._orig
        PROVIDER_REGISTRY.clear()
        PROVIDER_REGISTRY.update(self._registry_snapshot)
        shutil.rmtree(self.tmp, ignore_errors=True)


# ── schema: str | list ──────────────────────────────────────────

def test_as_key_list_normalizes_str_and_list():
    assert _as_key_list("k1") == ["k1"]
    assert _as_key_list(["k1", "k2", "k1"]) == ["k1", "k2"]
    assert _as_key_list(["", " k2 ", None]) == ["k2"]
    assert _as_key_list(None) == []
    assert _as_key_list("") == []


def test_store_key_value_keeps_string_for_single():
    assert _store_key_value(["k1"]) == "k1"
    assert _store_key_value([]) == ""
    assert _store_key_value(["k1", "k2"]) == ["k1", "k2"]


def test_row_keys_from_list_and_default_key():
    row = {}
    _set_row_keys(row, ["k1", "k2"])
    assert row["default_key"] == "k1"
    assert row["api_keys"] == ["k1", "k2"]
    assert _row_key_list(row) == ["k1", "k2"]
    # legacy shape: only default_key set (possibly a list)
    assert _row_key_list({"default_key": "solo"}) == ["solo"]
    assert _row_key_list({"default_key": ["a", "b"]}) == ["a", "b"]
    _set_row_keys(row, ["only"])
    assert row["default_key"] == "only"
    assert "api_keys" not in row


def test_load_config_accepts_list_api_key():
    env = _Env()
    try:
        with open(Config.CONFIG_FILE, "w") as f:
            json.dump({
                "provider": "neuralwatt",
                "api_key": ["sk-top-1", "sk-top-2"],
                "providers": {
                    "neuralwatt": {"api_base": "https://api.neuralwatt.com/v1",
                                   "api_key": ["sk-p1", "sk-p2"]},
                },
            }, f)
        Config.API_KEY = ""
        Config.API_KEYS = []
        Config.load_config()
        assert Config.API_KEY == "sk-top-1"
        assert _as_key_list(Config.API_KEYS) == ["sk-top-1", "sk-top-2"]
        assert _row_key_list(PROVIDER_REGISTRY["neuralwatt"]) == ["sk-p1", "sk-p2"]
    finally:
        env.close()


def test_load_config_provider_list_lifted_when_toplevel_empty():
    env = _Env()
    try:
        with open(Config.CONFIG_FILE, "w") as f:
            json.dump({
                "provider": "neuralwatt",
                "api_key": "",
                "providers": {
                    "neuralwatt": {"api_base": "https://api.neuralwatt.com/v1",
                                   "api_key": ["sk-p1", "sk-p2"]},
                },
            }, f)
        Config.API_KEY = ""
        Config.API_KEYS = []
        Config.load_config()
        assert Config.API_KEY == "sk-p1"
        assert _as_key_list(Config.API_KEYS) == ["sk-p1", "sk-p2"]
    finally:
        env.close()


# ── /provider key <name> add <key> ──────────────────────────────

def test_add_provider_key_promotes_to_list_on_disk():
    env = _Env()
    try:
        Config.PROVIDER = "other"
        Config.set_provider_entry("openrouter", api_base="https://openrouter.ai/api/v1",
                                  api_key="sk-first")
        assert Config.add_provider_key("openrouter", "sk-second") is True
        with open(Config.CONFIG_FILE) as f:
            disk = json.load(f)
        assert disk["providers"]["openrouter"]["api_key"] == ["sk-first", "sk-second"]
        assert _row_key_list(PROVIDER_REGISTRY["openrouter"]) == ["sk-first", "sk-second"]
        # adding a duplicate does not grow the chain
        Config.add_provider_key("openrouter", "sk-second")
        with open(Config.CONFIG_FILE) as f:
            disk = json.load(f)
        assert disk["providers"]["openrouter"]["api_key"] == ["sk-first", "sk-second"]
    finally:
        env.close()


def test_add_provider_key_active_provider_wires_chain():
    env = _Env()
    try:
        Config.PROVIDER = "openrouter"
        Config.API_KEY = "sk-first"
        Config.set_provider_entry("openrouter", api_base="https://openrouter.ai/api/v1",
                                  api_key="sk-first")
        Config.add_provider_key("openrouter", "sk-second")
        assert Config.API_KEY == "sk-first"          # primary unchanged
        assert _as_key_list(Config.API_KEYS) == ["sk-first", "sk-second"]
        with open(Config.CONFIG_FILE) as f:
            disk = json.load(f)
        assert disk["api_key"] == ["sk-first", "sk-second"]
    finally:
        env.close()


# ── key_fallback_chain ──────────────────────────────────────────

def test_key_fallback_chain_primary_leads():
    env = _Env()
    try:
        _set_row_keys(PROVIDER_REGISTRY.setdefault("provx", {}),
                      ["sk-1", "sk-2", "sk-3"])
        assert key_fallback_chain("sk-1", provider="provx") == ["sk-1", "sk-2", "sk-3"]
        # mid-chain primary keeps only the UNUSED keys behind it
        assert key_fallback_chain("sk-2", provider="provx") == ["sk-2", "sk-3"]
    finally:
        env.close()


def test_key_fallback_chain_matches_registry_by_key():
    env = _Env()
    try:
        _set_row_keys(PROVIDER_REGISTRY.setdefault("provx", {}), ["sk-a", "sk-b"])
        assert key_fallback_chain("sk-a") == ["sk-a", "sk-b"]
        assert key_fallback_chain("sk-unknown") == ["sk-unknown"]
    finally:
        env.close()


# ── 429/402 failover inside ask_ai ──────────────────────────────

def test_ask_ai_retries_next_key_on_429(monkeypatch):
    env = _Env()
    fake = _KeyRoutingEnv(denied={"sk-1"}, code=429)
    monkeypatch.setattr(prism32, "urlopen_with_ssl", fake)
    monkeypatch.setattr(prism32, "agent_cancel_requested", lambda *a, **k: False)
    try:
        _set_row_keys(PROVIDER_REGISTRY.setdefault("provx", {}), ["sk-1", "sk-2"])
        out = prism32.ask_ai([{"role": "user", "content": "hi"}], stream=False,
                             retry=0, api_key="sk-1")
        assert out == "ok"
        assert fake.seen == ["sk-1", "sk-2"]
    finally:
        env.close()


def test_ask_ai_retries_next_key_on_402(monkeypatch):
    env = _Env()
    fake = _KeyRoutingEnv(denied={"sk-1"}, code=402)
    monkeypatch.setattr(prism32, "urlopen_with_ssl", fake)
    monkeypatch.setattr(prism32, "agent_cancel_requested", lambda *a, **k: False)
    try:
        _set_row_keys(PROVIDER_REGISTRY.setdefault("provx", {}), ["sk-1", "sk-2"])
        out = prism32.ask_ai([{"role": "user", "content": "hi"}], stream=False,
                             retry=0, api_key="sk-1")
        assert out == "ok"
        assert fake.seen == ["sk-1", "sk-2"]
    finally:
        env.close()


def test_ask_ai_single_key_keeps_429_error(monkeypatch):
    env = _Env()
    fake = _KeyRoutingEnv(denied={"sk-1"}, code=429)
    monkeypatch.setattr(prism32, "urlopen_with_ssl", fake)
    monkeypatch.setattr(prism32, "agent_cancel_requested", lambda *a, **k: False)
    try:
        out = prism32.ask_ai([{"role": "user", "content": "hi"}], stream=False,
                             retry=0, api_key="sk-1")
        assert out.startswith("[HTTP ERROR 429]")
        assert fake.seen == ["sk-1"]
    finally:
        env.close()


def test_anthropic_native_falls_back_to_next_key(monkeypatch):
    env = _Env()
    fake = _KeyRoutingEnv(denied={"sk-1"}, code=429)

    def _fake_headers(key):
        return {"x-api-key": key or ""}

    # the anthropic path reads the raw HTTPError code and its own headers
    class _AnthropicEnv(_KeyRoutingEnv):
        def __call__(self, req, **kwargs):
            hdrs = {k.lower(): v for k, v in (req.headers or {}).items()}
            key = hdrs.get("x-api-key") or ""
            self.seen.append(key)
            if key in self.denied:
                raise _http_error(self.code)
            return _FakeResp({"content": [{"type": "text", "text": "ok"}]})

    fake = _AnthropicEnv(denied={"sk-1"}, code=429)
    monkeypatch.setattr(prism32, "urlopen_with_ssl", fake)
    monkeypatch.setattr(prism32, "agent_cancel_requested", lambda *a, **k: False)
    monkeypatch.setattr(prism32, "_resolve_cache_support",
                        lambda **k: "anthropic")
    try:
        _set_row_keys(PROVIDER_REGISTRY.setdefault("provx", {}), ["sk-1", "sk-2"])
        out = prism32.ask_ai([{"role": "user", "content": "hi"}], stream=False,
                             retry=0, api_key="sk-1",
                             api_base="https://api.anthropic.com/v1")
        assert out == "ok"
        assert fake.seen == ["sk-1", "sk-2"]
    finally:
        env.close()


# ── /provider list shows key count ──────────────────────────────

def test_provider_list_shows_key_count():
    env = _Env()
    try:
        _set_row_keys(PROVIDER_REGISTRY.setdefault("openrouter", {}),
                      ["sk-1", "sk-2"])
        buf = io.StringIO()
        with redirect_stdout(buf):
            prism32.cmd_provider_list()
        out = buf.getvalue()
        assert "2 keys" in out
    finally:
        env.close()


def test_provider_key_add_subcommand_dispatch():
    env = _Env()
    try:
        Config.PROVIDER = "zzz-unused"
        Config.set_provider_entry("openrouter", api_base="https://openrouter.ai/api/v1",
                                  api_key="sk-first")
        # drive the real /provider key handler with 'add' syntax
        prism32.cmd_provider_key(["openrouter", "add", "sk-second"])
        assert _row_key_list(PROVIDER_REGISTRY["openrouter"]) == ["sk-first", "sk-second"]
        # legacy set syntax still replaces the chain with a single key
        prism32.cmd_provider_key(["openrouter", "sk-only"])
        assert _row_key_list(PROVIDER_REGISTRY["openrouter"]) == ["sk-only"]
    finally:
        env.close()
