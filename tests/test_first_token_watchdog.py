"""Tests for the SSE first-token watchdog (remote incident 2026-12-18
"network issue"): a streaming response that stays silent before its FIRST
line must trip TimeoutError at Config.SSE_FIRST_TOKEN_TIMEOUT (0 = off),
carry the budget on the exception for ask_ai's hint, and never fire once
the first line has arrived (thinking models pause mid-stream)."""
import sys, os, time, tempfile, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
exec(open(os.path.join(os.path.dirname(__file__), '..', 'prism32.py')).read().split("if __name__")[0])


class _FakeResp:
    """File-like stand-in whose line iteration blocks `delay` seconds
    before the first line, then yields the given lines."""

    def __init__(self, delay, lines=(b'data: {"choices": []}\n\n',)):
        self._delay = delay
        self._lines = list(lines)

    def __iter__(self):
        if self._delay:
            time.sleep(self._delay)
        for ln in self._lines:
            yield ln


class _SilentResp:
    """Never yields a line and never ends (wedged endpoint)."""

    def __iter__(self):
        while True:
            time.sleep(30)
            yield b''


class FirstTokenWatchdogTestCase(unittest.TestCase):

    def setUp(self):
        self._saved = Config.SSE_FIRST_TOKEN_TIMEOUT

    def tearDown(self):
        Config.SSE_FIRST_TOKEN_TIMEOUT = self._saved

    def test_budget_helper_values(self):
        Config.SSE_FIRST_TOKEN_TIMEOUT = 600
        self.assertEqual(_sse_first_token_budget(), 600)
        Config.SSE_FIRST_TOKEN_TIMEOUT = 0
        self.assertIsNone(_sse_first_token_budget())
        Config.SSE_FIRST_TOKEN_TIMEOUT = -5
        self.assertIsNone(_sse_first_token_budget())
        Config.SSE_FIRST_TOKEN_TIMEOUT = "bogus"
        self.assertIsNone(_sse_first_token_budget())

    def test_watchdog_fires_on_silence_before_first_line(self):
        Config.SSE_FIRST_TOKEN_TIMEOUT = 1
        t0 = time.monotonic()
        with self.assertRaises(TimeoutError) as cm:
            for _line in _iter_resp_lines_cancelable(_SilentResp()):
                pass
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 10, "watchdog must fire near the 1s budget")
        self.assertEqual(getattr(cm.exception, 'first_token_budget', None), 1)
        self.assertIn('sse_first_token_timeout=1', str(cm.exception))

    def test_watchdog_disabled_by_zero(self):
        Config.SSE_FIRST_TOKEN_TIMEOUT = 0
        # 1.5s of pre-first-line silence with the watchdog off: lines
        # still flow through (no TimeoutError) and iteration completes.
        out = list(_iter_resp_lines_cancelable(
            _FakeResp(delay=1.5, lines=(b'data: a\n\n', b'data: b\n\n'))))
        self.assertEqual(out, [b'data: a\n\n', b'data: b\n\n'])

    def test_no_timeout_after_first_line(self):
        # Silence AFTER the first line is legal (thinking models pause
        # mid-stream): 2s gap between lines with a 1s budget must pass.
        Config.SSE_FIRST_TOKEN_TIMEOUT = 1

        class _GapResp:
            def __iter__(self):
                yield b'data: first\n\n'
                time.sleep(2)
                yield b'data: second\n\n'

        out = list(_iter_resp_lines_cancelable(_GapResp()))
        self.assertEqual(out, [b'data: first\n\n', b'data: second\n\n'])

    def test_config_roundtrip_persists_watchdog(self):
        tmp = tempfile.mkdtemp(prefix="prism32_ftw_test_")
        orig_file = Config.CONFIG_FILE
        try:
            Config.CONFIG_FILE = os.path.join(tmp, 'config.json')
            Config.SSE_FIRST_TOKEN_TIMEOUT = 240
            Config.save_config()
            Config.SSE_FIRST_TOKEN_TIMEOUT = 600
            Config.load_config()
            self.assertEqual(Config.SSE_FIRST_TOKEN_TIMEOUT, 240)
        finally:
            Config.CONFIG_FILE = orig_file
            Config.load_config()

    def test_default_budget_is_600(self):
        self.assertEqual(Config.SSE_FIRST_TOKEN_TIMEOUT, 600)


if __name__ == '__main__':
    unittest.main()
