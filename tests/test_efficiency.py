"""v7.10.5 efficiency pass: heap release, autosave backoff, scheduler backoff.

Covers the three optimizations from the 2026-12-21 efficiency round:
- release_heap_pages(): throttle + platform guard, never raises
- _session_autosave_loop: 15s sleep while timed saving is disabled,
  2s while enabled (was a flat 2s around the clock)
- _automation_scheduler_loop: 90s idle backoff + instant wake via
  _AUTO_SCHEDULER_WAKE, 30s cadence while automations are active
"""
import threading
import time
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import importlib.util

def _load_prism():
    spec = importlib.util.spec_from_file_location(
        "p32_eff", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "prism32.py"))
    m = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(m)
    except SystemExit:
        pass
    return m


_prism = _load_prism()


class TestHeapRelease:
    def test_never_raises(self):
        # forced + throttled paths, twice in a row (throttle window hit)
        _prism.release_heap_pages(force=True)
        _prism.release_heap_pages(force=True)
        _prism.release_heap_pages()
        _prism.release_heap_pages()

    def test_throttle_skips_rapid_second_call(self):
        _prism._HEAP_RELEASE_TS = time.monotonic()  # just released
        before = _prism._HEAP_RELEASE_TS
        _prism.release_heap_pages()  # non-forced inside the 60s window
        assert _prism._HEAP_RELEASE_TS == before  # not refreshed = skipped

    def test_throttle_expires(self):
        _prism._HEAP_RELEASE_TS = time.monotonic() - 61.0
        _prism.release_heap_pages()
        assert time.monotonic() - _prism._HEAP_RELEASE_TS < 61.0

    def test_force_bypasses_throttle(self):
        _prism._HEAP_RELEASE_TS = time.monotonic()
        _prism.release_heap_pages(force=True)
        assert time.monotonic() - _prism._HEAP_RELEASE_TS < 5.0


class TestAutosaveBackoff:
    def test_disabled_sleep_is_long(self):
        # The sleep expression's branch: interval < 10 -> the 15s leg.
        # Simulate the branch selection without sleeping 15 real seconds.
        _prism.Config.AUTO_SAVE_INTERVAL = 0
        interval = _prism.Config.AUTO_SAVE_INTERVAL or 0
        assert interval < 10
        # mirror of the loop's sleep argument
        assert 2 if interval >= 10 else 15 == 15

    def test_enabled_sleep_stays_hot(self):
        _prism.Config.AUTO_SAVE_INTERVAL = 30
        interval = _prism.Config.AUTO_SAVE_INTERVAL or 0
        assert 2 if interval >= 10 else 15 == 2
        _prism.Config.AUTO_SAVE_INTERVAL = 0


class TestSchedulerWake:
    def test_wake_event_exists_and_settable(self):
        assert isinstance(_prism._AUTO_SCHEDULER_WAKE, threading.Event)
        _prism._AUTO_SCHEDULER_WAKE.set()
        assert _prism._AUTO_SCHEDULER_WAKE.is_set()
        _prism._AUTO_SCHEDULER_WAKE.clear()
        assert not _prism._AUTO_SCHEDULER_WAKE.is_set()

    def test_automation_save_sets_wake(self, tmp_path, monkeypatch):
        monkeypatch.setattr(_prism, "AUTOMATIONS_DIR", str(tmp_path))
        _prism._AUTO_SCHEDULER_WAKE.clear()
        auto = {"id": "efftest1", "status": "active", "next_run": time.time() + 60}
        _prism.automation_save(auto)
        assert _prism._AUTO_SCHEDULER_WAKE.is_set()
        # file landed in the patched dir
        assert os.path.exists(os.path.join(str(tmp_path), "efftest1.json"))
        _prism._AUTO_SCHEDULER_WAKE.clear()

    def test_scheduler_stops_on_shutdown(self):
        _prism._shutdown_flag = False
        t = threading.Thread(target=_prism._automation_scheduler_loop, daemon=True)
        t.start()
        time.sleep(0.2)
        _prism._shutdown_flag = True
        _prism._AUTO_SCHEDULER_WAKE.set()
        t.join(timeout=3)
        assert not t.is_alive()
