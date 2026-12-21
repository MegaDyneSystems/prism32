"""Tests for the /update no-git fallback (_do_raw_update and helpers).

Verified against Synology DSM 7.x field reports: DSM ships a git without
the remote-https helper, so `git clone/fetch` fails there — /update must
still work by fetching prism32.py + plugins straight from
raw.githubusercontent.com, replacing files atomically, and leaving
config.json / sessions untouched.

All network access is mocked: _fetch_url is monkeypatched per test; no
test may open a socket.
"""
import contextlib
import io
import os
import shutil
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import prism32


OLD_RUNTIME = '''#!/usr/bin/env python3
"""Prism32 v7.10.0 - MegaDyne Systems Terminal Agent"""
def old_marker():
    return "old"
'''

NEW_RUNTIME = '''#!/usr/bin/env python3
"""Prism32 v7.11.0 - MegaDyne Systems Terminal Agent"""
def new_marker():
    return "new"
'''

PLUGIN_V1 = "def plugin_cmd():\n    return 1\n"
PLUGIN_V2 = "def plugin_cmd():\n    return 2\n"

GARBAGE_404 = b"404: Not Found\n"


class RawUpdateTestCase(unittest.TestCase):
    """Sandbox: point prism32's home resolution at a temp dir with a fake
    runtime + config + sessions, then drive _do_raw_update with a mocked
    _fetch_url (restored in tearDown — the module is shared across tests)."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="prism32_selfupdate_test_")
        self._home = os.path.join(self._tmp, "home")
        os.makedirs(os.path.join(self._home, "plugins"), exist_ok=True)
        # Runtime at v7.10.0, executable like install.sh leaves it
        self._runtime = os.path.join(self._home, "prism32.py")
        with open(self._runtime, "w") as f:
            f.write(OLD_RUNTIME)
        os.chmod(self._runtime, 0o755)
        # Config + sessions must survive the update untouched
        self._config = os.path.join(self._home, "config.json")
        with open(self._config, "w") as f:
            f.write('{"provider": "ollama", "model": "test"}')
        self._sessions = os.path.join(self._home, "sessions", "sess_abc.json")
        os.makedirs(os.path.dirname(self._sessions), exist_ok=True)
        with open(self._sessions, "w") as f:
            f.write('{"id": "abc", "history": []}')
        # A user-authored plugin that is NOT bundled: must never be touched
        self._user_plugin = os.path.join(self._home, "plugins", "my_custom.py")
        with open(self._user_plugin, "w") as f:
            f.write("def mine():\n    return 42\n")
        # Stale bundled plugin, should be refreshed by the update
        self._stale_plugin = os.path.join(self._home, "plugins", "web_scraper.py")
        with open(self._stale_plugin, "w") as f:
            f.write(PLUGIN_V1)
        # Redirect prism32's home resolution at the sandbox + mock fetch
        self._orig_resolver = prism32._resolve_prism32_home
        self._orig_fetch = prism32._fetch_url
        prism32._resolve_prism32_home = lambda: self._home
        self._fetched = []

    def tearDown(self):
        prism32._resolve_prism32_home = self._orig_resolver
        prism32._fetch_url = self._orig_fetch
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _mock_fetch(self, url, timeout=20):
        """Serve the fake upstream: main prism32.py at v7.11.0, plugins
        at v2. Records every URL requested."""
        self._fetched.append(url)
        if url.endswith("/prism32.py"):
            return NEW_RUNTIME.encode()
        if "/plugins/" in url:
            return PLUGIN_V2.encode()
        raise AssertionError("unexpected url: " + url)

    def _no_tmp_leftovers(self):
        return [f for f in os.listdir(self._home)
                if f.startswith(".") and ".tmp." in f]

    # ── version parsing ────────────────────────────────────────

    def test_parse_version_from_docstring(self):
        self.assertEqual(prism32._parse_prism32_version(OLD_RUNTIME), "7.10.0")

    def test_parse_version_from_banner_line(self):
        self.assertEqual(
            prism32._parse_prism32_version("Prism32 v7.9.1 — MegaDyne Systems"),
            "7.9.1")

    def test_parse_version_garbage_is_empty(self):
        self.assertEqual(prism32._parse_prism32_version(""), "")
        self.assertEqual(prism32._parse_prism32_version("404: Not Found"), "")
        self.assertEqual(prism32._parse_prism32_version(None), "")

    # ── atomic replace ──────────────────────────────────────────

    def test_atomic_replace_swaps_content_and_mode(self):
        dest = os.path.join(self._tmp, "atomic_dest.py")
        with open(dest, "w") as f:
            f.write("old")
        os.chmod(dest, 0o755)
        prism32._atomic_replace(dest, b"new data")
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), b"new data")
        self.assertEqual(stat.S_IMODE(os.stat(dest).st_mode), 0o755)
        # no temp files left behind
        self.assertEqual(
            [f for f in os.listdir(self._tmp) if ".tmp." in f], [])

    def test_atomic_replace_missing_dest_gets_default_mode(self):
        dest = os.path.join(self._tmp, "brand_new.py")
        prism32._atomic_replace(dest, b"data")
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), b"data")
        self.assertTrue(os.path.exists(dest))

    # ── _do_raw_update: full success path ──────────────────────

    def test_raw_update_replaces_runtime_and_keeps_config(self):
        prism32._fetch_url = self._mock_fetch
        result = prism32._do_raw_update()
        self.assertEqual(result, "updated")
        # runtime actually replaced with the new version
        with open(self._runtime) as f:
            self.assertIn("v7.11.0", f.read())
        # config and sessions untouched
        with open(self._config) as f:
            self.assertEqual(f.read(), '{"provider": "ollama", "model": "test"}')
        with open(self._sessions) as f:
            self.assertIn('"abc"', f.read())
        # user plugin untouched, stale bundled plugin refreshed
        with open(self._user_plugin) as f:
            self.assertIn("return 42", f.read())
        with open(self._stale_plugin) as f:
            self.assertIn("return 2", f.read())
        # every bundled plugin fetched from the raw URL
        for name in prism32.BUNDLED_PLUGIN_FILES:
            self.assertIn(prism32.RAW_BASE + "/plugins/" + name, self._fetched)
        # no temp files left behind
        self.assertEqual(self._no_tmp_leftovers(), [])

    def test_raw_update_prints_old_to_new_versions(self):
        prism32._fetch_url = self._mock_fetch
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = prism32._do_raw_update()
        self.assertEqual(result, "updated")
        out = buf.getvalue()
        self.assertIn("v7.10.0 -> v7.11.0", out)
        self.assertIn("Plugins refreshed:", out)

    def test_raw_update_preserves_executable_mode(self):
        prism32._fetch_url = self._mock_fetch
        prism32._do_raw_update()
        self.assertEqual(stat.S_IMODE(os.stat(self._runtime).st_mode), 0o755)

    def test_raw_update_plugin_failure_does_not_block_core(self):
        # One plugin URL fails hard — the core update must still land.
        def flaky_fetch(url, timeout=20):
            if "social_agent.py" in url:
                raise OSError("connection reset")
            return self._mock_fetch(url, timeout)
        prism32._fetch_url = flaky_fetch
        result = prism32._do_raw_update()
        self.assertEqual(result, "updated")
        with open(self._runtime) as f:
            self.assertIn("v7.11.0", f.read())
        # the other plugins still refreshed
        with open(self._stale_plugin) as f:
            self.assertIn("return 2", f.read())

    # ── _do_raw_update: already latest ──────────────────────────

    def test_raw_update_already_latest_touches_nothing(self):
        with open(self._runtime, "r") as f:
            current = f.read()
        def same_fetch(url, timeout=20):
            if url.endswith("/prism32.py"):
                return current.encode()   # identical to installed runtime
            return PLUGIN_V1.encode()
        prism32._fetch_url = same_fetch
        before_mtime = os.stat(self._runtime).st_mtime_ns
        result = prism32._do_raw_update()
        self.assertEqual(result, "latest")
        self.assertEqual(os.stat(self._runtime).st_mtime_ns, before_mtime)
        # plugins NOT touched when the core is already latest
        with open(self._stale_plugin) as f:
            self.assertIn("return 1", f.read())
        self.assertEqual(self._no_tmp_leftovers(), [])

    # ── _do_raw_update: failure paths never damage the runtime ──

    def test_raw_update_rejects_404_garbage(self):
        prism32._fetch_url = lambda url, timeout=20: GARBAGE_404
        result = prism32._do_raw_update()
        self.assertEqual(result, "error")
        with open(self._runtime) as f:
            self.assertIn("v7.10.0", f.read())   # runtime untouched

    def test_raw_update_download_failure(self):
        def dead_fetch(url, timeout=20):
            raise OSError("network unreachable")
        prism32._fetch_url = dead_fetch
        result = prism32._do_raw_update()
        self.assertEqual(result, "error")
        with open(self._runtime) as f:
            self.assertIn("v7.10.0", f.read())

    # ── git-path failure signals the fallback (ladder trigger) ──

    def test_do_git_update_missing_git_reports_error(self):
        # git absent -> "error" so the REPL falls back to _do_raw_update.
        orig_which = shutil.which
        shutil.which = lambda name: None if name == "git" else orig_which(name)
        try:
            result = prism32._do_git_update(None)
        finally:
            shutil.which = orig_which
        self.assertEqual(result, "error")


if __name__ == "__main__":
    unittest.main()
