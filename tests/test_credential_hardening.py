"""Credential hardening tests: /provider key --secure (libsecret via
secret-tool), the Config.resolve_api_key request-time resolver, the
on-disk marker, 0600 chmod after key writes, masked output, and the
degrade paths (no secret-tool / failed lookup / --clear-secure).

The real secret-tool binary is never invoked: presence is forced via
prism32._SECRET_TOOL_BIN and subprocess calls go through the
prism32._subprocess_run test seam.
"""
import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import prism32
from prism32 import (
    Config,
    PROVIDER_REGISTRY,
    cmd_provider_key,
    mask_key,
)


class FakeSecretTool(object):
    """In-memory secret-tool: records every invocation, stores keys
    per account, and can be told to fail lookups."""

    def __init__(self, stored=None, fail_lookup=False):
        self.calls = []              # (argv_list, kwargs)
        self.stored = dict(stored or {})
        self.fail_lookup = fail_lookup

    def __call__(self, args, **kwargs):
        argv = list(args or [])
        self.calls.append((argv, kwargs))
        sub = argv[1] if len(argv) > 1 else ""
        if sub == "store":
            self.stored[argv[-1]] = \
                (kwargs.get("input") or b"").decode("utf-8").strip()
            return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        if sub == "lookup":
            if self.fail_lookup or argv[-1] not in self.stored:
                return types.SimpleNamespace(returncode=1, stdout=b"",
                                             stderr=b"no secret")
            return types.SimpleNamespace(
                returncode=0,
                stdout=(self.stored[argv[-1]] + "\n").encode("utf-8"),
                stderr=b"")
        if sub == "clear":
            self.stored.pop(argv[-1], None)
            return types.SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        return types.SimpleNamespace(returncode=2, stdout=b"", stderr=b"bad")

    def argvs(self):
        return [argv for argv, _ in self.calls]


class Env(object):
    """Snapshot + restore everything the key flows touch."""

    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="prism32_credhard_")
        self.orig = (
            Config.CONFIG_FILE, Config.PROVIDER, Config.API_KEY,
            Config.API_KEYS, Config.MODEL, Config.API_BASE, Config.STREAM,
            set(Config.SESSION_ONLY_KEYS),
            dict(PROVIDER_REGISTRY),
            prism32._SECRET_TOOL_BIN,
            dict(prism32._SECRET_TOOL_CACHE),
            set(prism32._SECRET_TOOL_FAILED),
            prism32._subprocess_run,
        )
        Config.CONFIG_FILE = os.path.join(self.tmp, "config.json")
        Config.PROVIDER = "testprov"
        Config.API_KEY = ""
        Config.API_KEYS = []
        Config.MODEL = "test-model"
        Config.STREAM = False
        Config.SESSION_ONLY_KEYS = set()
        PROVIDER_REGISTRY.clear()
        prism32._SECRET_TOOL_CACHE.clear()
        prism32._SECRET_TOOL_FAILED.clear()

    def write_config(self, cfg):
        with open(Config.CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f)

    def disk(self):
        with open(Config.CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)

    def raw_disk(self):
        with open(Config.CONFIG_FILE, "r", encoding="utf-8") as f:
            return f.read()

    def file_mode(self):
        return stat.S_IMODE(os.stat(Config.CONFIG_FILE).st_mode)

    def restore(self):
        (Config.CONFIG_FILE, Config.PROVIDER, Config.API_KEY, Config.API_KEYS,
         Config.MODEL, Config.API_BASE, Config.STREAM,
         sess_keys, registry, bin_state, cache, failed, run_fn) = self.orig
        Config.SESSION_ONLY_KEYS = set(sess_keys)
        PROVIDER_REGISTRY.clear()
        PROVIDER_REGISTRY.update(registry)
        prism32._SECRET_TOOL_BIN = bin_state
        prism32._SECRET_TOOL_CACHE.clear()
        prism32._SECRET_TOOL_CACHE.update(cache)
        prism32._SECRET_TOOL_FAILED.clear()
        prism32._SECRET_TOOL_FAILED.update(failed)
        prism32._subprocess_run = run_fn
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)


def run_key(tokens):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        cmd_provider_key(tokens)
    return buf.getvalue()


@pytest.fixture
def env():
    e = Env()
    yield e
    e.restore()


def use_secret_tool(fake):
    """Force 'secret-tool present' and route subprocess calls to fake."""
    prism32._SECRET_TOOL_BIN = "/usr/bin/secret-tool"
    prism32._subprocess_run = fake


def no_secret_tool():
    """Force 'secret-tool absent'."""
    prism32._SECRET_TOOL_BIN = False


class TestPlainStoreChmod(object):
    def test_plain_key_write_chmods_0600(self, env):
        no_secret_tool()
        out = run_key(["provplain", "sk-plain-key-123456"])
        assert "provplain key set" in out
        assert env.disk()["providers"]["provplain"]["api_key"] == \
            "sk-plain-key-123456"
        assert env.file_mode() == 0o600

    def test_main_key_write_chmods_0600(self, env):
        no_secret_tool()
        out = run_key(["sk-main-key-abcdef"])
        assert "Main API key set" in out
        assert env.disk()["api_key"] == "sk-main-key-abcdef"
        assert env.file_mode() == 0o600

    def test_fallback_key_add_chmods_0600(self, env):
        no_secret_tool()
        env.write_config({"provider": "provfb", "providers": {}})
        run_key(["provfb", "sk-first-key-123456"])
        out = run_key(["provfb", "add", "sk-second-key-123"])
        assert "fallback key added" in out
        assert env.file_mode() == 0o600


class TestSecureDegrade(object):
    def test_secure_without_secret_tool_falls_back(self, env):
        """No secret-tool → honest message + plain store (0600), NOT a
        marker."""
        no_secret_tool()
        out = run_key(["provdeg", "sk-degrade-key-999", "--secure"])
        assert "libsecret (secret-tool) not found" in out
        assert "storing in config.json (0600)" in out
        disk = env.disk()
        assert disk["providers"]["provdeg"]["api_key"] == "sk-degrade-key-999"
        assert "secret-tool:" not in env.raw_disk()
        assert env.file_mode() == 0o600
        # never the raw key in the output
        assert "sk-degrade-key-999" not in out

    def test_secure_with_empty_key_errors(self, env):
        use_secret_tool(FakeSecretTool())
        out = run_key(["provx", "", "--secure"])
        assert "Empty key" in out

    def test_secure_flag_without_enough_args_shows_usage(self, env):
        out = run_key(["--secure"])
        assert "Usage" in out
        out = run_key(["provonly", "--secure"])
        assert "Usage" in out
        # the provider name must NOT have been stored as a main key
        assert Config.API_KEY == ""


class TestSecureStore(object):
    def test_store_argv_input_and_marker(self, env):
        fake = FakeSecretTool()
        use_secret_tool(fake)
        out = run_key(["provsec", "sk-real-secret-42", "--secure"])
        # exact secret-tool store invocation per spec
        assert fake.argvs()[0] == [
            "secret-tool", "store", "--label=Prism32 provsec",
            "service", "prism32", "account", "provsec"]
        # key fed on stdin, never on the command line
        store_kwargs = fake.calls[0][1]
        assert b"sk-real-secret-42" in (store_kwargs.get("input") or b"")
        assert "sk-real-secret-42" not in fake.argvs()[0]
        # config.json holds ONLY the marker
        assert env.disk()["providers"]["provsec"]["api_key"] == \
            "secret-tool:provsec"
        raw = env.raw_disk()
        assert "sk-real-secret-42" not in raw
        assert env.file_mode() == 0o600
        # confirmation never prints the key
        assert "sk-real-secret-42" not in out
        assert "stored in libsecret" in out

    def test_active_provider_gets_marker_wired(self, env):
        fake = FakeSecretTool()
        use_secret_tool(fake)
        Config.PROVIDER = "provsec"
        run_key(["provsec", "sk-active-secret-1", "--secure"])
        assert Config.API_KEY == "secret-tool:provsec"
        assert env.disk()["api_key"] == "secret-tool:provsec"

    def test_store_failure_is_honest(self, env):
        fake = FakeSecretTool()
        use_secret_tool(fake)

        def failing_store(args, **kwargs):
            argv = list(args or [])
            if len(argv) > 1 and argv[1] == "store":
                return types.SimpleNamespace(
                    returncode=1, stdout=b"",
                    stderr=b"keyring locked")
            return fake(args, **kwargs)

        prism32._subprocess_run = failing_store
        out = run_key(["provsad", "sk-unstorable-1", "--secure"])
        assert "secret-tool store failed" in out
        assert "keyring locked" in out
        # nothing persisted: no config file at all, or no entry in it
        assert (not os.path.exists(Config.CONFIG_FILE)
                or "provsad" not in env.disk().get("providers", {}))


class TestResolveApiKey(object):
    def test_roundtrip_through_lookup(self, env):
        fake = FakeSecretTool(stored={"provsec": "sk-looked-up-777"})
        use_secret_tool(fake)
        # marker string
        assert Config.resolve_api_key("secret-tool:provsec") == \
            "sk-looked-up-777"
        # provider entry dict (config.json shape)
        assert Config.resolve_api_key(
            {"api_key": "secret-tool:provsec"}) == "sk-looked-up-777"
        # registry-row shape (default_key / api_keys)
        assert Config.resolve_api_key(
            {"default_key": "secret-tool:provsec"}) == "sk-looked-up-777"
        # plain keys pass through untouched
        assert Config.resolve_api_key("sk-plain") == "sk-plain"
        assert Config.resolve_api_key("") == ""
        assert Config.resolve_api_key(None) == ""
        # lists resolve element-wise
        assert Config.resolve_api_key(
            ["secret-tool:provsec", "sk-other"]) == ["sk-looked-up-777",
                                                     "sk-other"]
        # successful lookups are cached (no second subprocess call)
        n_calls = len(fake.calls)
        Config.resolve_api_key("secret-tool:provsec")
        assert len(fake.calls) == n_calls

    def test_lookup_failure_honest_error_once(self, env, capsys):
        fake = FakeSecretTool(fail_lookup=True)
        use_secret_tool(fake)
        assert Config.resolve_api_key("secret-tool:missing") == ""
        out1 = capsys.readouterr().out
        assert "stored credential unavailable" in out1
        assert "secret-tool/unlocked keyring" in out1
        # second resolve: no key, and the error is NOT printed twice
        assert Config.resolve_api_key("secret-tool:missing") == ""
        out2 = capsys.readouterr().out
        assert "stored credential unavailable" not in out2

    def test_lookup_without_secret_tool_returns_empty(self, env, capsys):
        no_secret_tool()
        capsys.readouterr()
        assert Config.resolve_api_key("secret-tool:anything") == ""
        assert "stored credential unavailable" not in capsys.readouterr().out

    def test_build_headers_resolves_marker(self, env):
        fake = FakeSecretTool(stored={"provsec": "sk-header-key-1"})
        use_secret_tool(fake)
        Config.API_KEY = "secret-tool:provsec"
        h = prism32.build_headers(api_key=None, api_base="https://x/v1")
        assert h["Authorization"] == "Bearer sk-header-key-1"
        h2 = prism32.build_headers(api_key="secret-tool:provsec",
                                   api_base="https://x/v1")
        assert h2["Authorization"] == "Bearer sk-header-key-1"

    def test_fetch_models_from_resolves_marker(self, env):
        fake = FakeSecretTool(stored={"provsec": "sk-models-key-1"})
        use_secret_tool(fake)
        Config.API_KEY = "secret-tool:provsec"

        seen = {}

        class _Resp(object):
            def read(self):
                return json.dumps(
                    {"data": [{"id": "m1"}]}).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, **kwargs):
            seen["auth"] = {k.lower(): v
                            for k, v in (req.headers or {}).items()
                            }.get("authorization", "")
            return _Resp()

        orig = prism32.urlopen_with_ssl
        prism32.urlopen_with_ssl = fake_urlopen
        try:
            models = prism32.fetch_models_from("https://api.example.com/v1")
        finally:
            prism32.urlopen_with_ssl = orig
        assert [m["id"] for m in models] == ["m1"]
        assert seen["auth"] == "Bearer sk-models-key-1"

    def test_ask_ai_auth_header_uses_resolved_key(self, env):
        """The request path: a marker in Config.API_KEY + the registry
        chain must reach the wire as the REAL key (never the marker)."""
        fake = FakeSecretTool(stored={"testprov": "sk-wire-key-42"})
        use_secret_tool(fake)
        Config.PROVIDER = "testprov"
        Config.API_BASE = "https://api.example.com/v1"
        Config.API_KEY = "secret-tool:testprov"
        PROVIDER_REGISTRY["testprov"] = {
            "api_base": "https://api.example.com/v1",
            "default_key": "secret-tool:testprov"}

        seen = {}

        class _Resp(object):
            def read(self):
                return json.dumps(
                    {"choices": [{"message": {"content": "ok"}}],
                     "usage": {}}).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, **kwargs):
            seen["auth"] = {k.lower(): v
                            for k, v in (req.headers or {}).items()
                            }.get("authorization", "")
            return _Resp()

        orig = prism32.urlopen_with_ssl
        prism32.urlopen_with_ssl = fake_urlopen
        try:
            out = prism32.ask_ai(
                [{"role": "user", "content": "hi"}], stream=False, retry=0)
        finally:
            prism32.urlopen_with_ssl = orig
        assert out == "ok"
        assert seen["auth"] == "Bearer sk-wire-key-42"
        assert "secret-tool:" not in seen["auth"]

    def test_resolve_runtime_resolves_marker(self, env):
        fake = FakeSecretTool(stored={"foreign": "sk-foreign-9"})
        use_secret_tool(fake)
        PROVIDER_REGISTRY["foreign"] = {
            "api_base": "https://foreign.example.com/v1",
            "default_key": "secret-tool:foreign"}
        base, key, model = prism32.resolve_runtime("foreign")
        assert base == "https://foreign.example.com/v1"
        assert key == "sk-foreign-9"


class TestClearSecure(object):
    def test_clear_removes_both_stores(self, env):
        fake = FakeSecretTool()
        use_secret_tool(fake)
        run_key(["provclr", "sk-clearable-key-1", "--secure"])
        assert fake.stored.get("provclr") == "sk-clearable-key-1"
        assert env.disk()["providers"]["provclr"]["api_key"] == \
            "secret-tool:provclr"

        out = run_key(["provclr", "--clear-secure"])
        assert fake.argvs()[-1] == [
            "secret-tool", "clear", "service", "prism32", "account",
            "provclr"]
        assert "provclr" not in fake.stored
        # marker removed from config.json too
        assert env.disk()["providers"]["provclr"]["api_key"] == ""
        assert "cleared" in out

    def test_clear_leaves_plain_keys_alone(self, env):
        fake = FakeSecretTool()
        use_secret_tool(fake)
        run_key(["provkeep", "sk-plain-keep-1"])
        out = run_key(["provkeep", "--clear-secure"])
        assert "plain key" in out
        assert env.disk()["providers"]["provkeep"]["api_key"] == \
            "sk-plain-keep-1"

    def test_clear_unknown_provider(self, env):
        use_secret_tool(FakeSecretTool())
        out = run_key(["nosuchprov", "--clear-secure"])
        assert "Unknown provider" in out


class TestMaskedOutput(object):
    def test_display_masks_keys(self, env):
        no_secret_tool()
        run_key(["provmask", "sk-mask-me-please-123456"])
        out = run_key([])
        assert "sk-mask-me-please-123456" not in out
        assert mask_key("sk-mask-me-please-123456") in out

    def test_display_shows_marker_as_libsecret(self, env):
        fake = FakeSecretTool()
        use_secret_tool(fake)
        run_key(["provmark", "sk-marked-key-999", "--secure"])
        out = run_key([])
        assert "libsecret:provmark" in out
        assert "sk-marked-key-999" not in out

    def test_secure_confirmation_masks(self, env):
        fake = FakeSecretTool()
        use_secret_tool(fake)
        out = run_key(["provcm", "sk-confirm-mask-778899", "--secure"])
        assert "sk-confirm-mask-778899" not in out

    def test_provider_list_masks_marker(self, env):
        fake = FakeSecretTool()
        use_secret_tool(fake)
        run_key(["provlst", "sk-list-mark-31337", "--secure"])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            prism32.cmd_provider_list()
        out = buf.getvalue()
        assert "sk-list-mark-31337" not in out
        assert "libsecret:provlst" in out
