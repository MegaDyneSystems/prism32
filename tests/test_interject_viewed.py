"""Feature 2 — /interject sends to the viewed agent.

`/interject <msg>` (no subagent id) delivers the steering message to the
session currently viewed with the Left/Right arrows (Feature 1). The
classic `/interject <id> <msg>` form is unchanged.
"""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import prism32
from prism32 import _interject_subagent


class _FakeSA:
    def __init__(self, sid="sa_7", done=False):
        self.id = sid
        self.done = done
        self.result = None
        self.error = None
        self._history = [{"role": "assistant", "content": "working"}]
        self._steered = []

    def steer(self, message):
        self._steered.append(message)
        self._history.append({"role": "user",
                              "content": f"[STEER — from the captain agent] {message}"})


class TestInterjectViewed:
    def setup_method(self):
        self._saved_subs = dict(prism32._SUBAGENTS)
        self._saved_viewed = prism32._VIEWED_SESSION
        self._saved_result = prism32._INTERJECTION_RESULT
        prism32._SUBAGENTS.clear()
        prism32._VIEWED_SESSION = "main"
        prism32._INTERJECTION_RESULT = None

    def teardown_method(self):
        prism32._SUBAGENTS.clear()
        prism32._SUBAGENTS.update(self._saved_subs)
        prism32._VIEWED_SESSION = self._saved_viewed
        prism32._INTERJECTION_RESULT = self._saved_result

    def test_no_id_sends_to_viewed_subagent(self):
        sa = _FakeSA("sa_7")
        prism32._SUBAGENTS["sa_7"] = sa
        prism32._VIEWED_SESSION = "sa_7"
        out = _interject_subagent("the config file moved to /etc/app.conf")
        assert "sa_7" in out
        assert sa._steered == ["the config file moved to /etc/app.conf"]

    def test_no_id_single_word_sends_to_viewed_subagent(self):
        sa = _FakeSA("sa_7")
        prism32._SUBAGENTS["sa_7"] = sa
        prism32._VIEWED_SESSION = "sa_7"
        out = _interject_subagent("status?")
        assert sa._steered == ["status?"]
        assert "sa_7" in out

    def test_with_id_classic_form_still_works(self):
        sa = _FakeSA("sa_7")
        prism32._SUBAGENTS["sa_7"] = sa
        out = _interject_subagent("sa_7 keep going north")
        assert sa._steered == ["keep going north"]
        assert "sa_7" in out

    def test_with_id_requires_a_message(self):
        prism32._SUBAGENTS["sa_7"] = _FakeSA("sa_7")
        out = _interject_subagent("sa_7")
        assert "Usage" in out
        assert not prism32._SUBAGENTS["sa_7"]._steered

    def test_unknown_id_shaped_target_reports_missing(self):
        out = _interject_subagent("sa_99 hello there")
        assert "No subagent" in out

    def test_finished_subagent_reports_collected(self):
        prism32._SUBAGENTS["sa_7"] = _FakeSA("sa_7", done=True)
        out = _interject_subagent("sa_7 wrap up")
        assert "finished" in out or "/collect" in out

    def test_viewing_main_queues_message_to_captain(self):
        prism32._VIEWED_SESSION = "main"
        out = _interject_subagent("continue with the audit")
        assert prism32._INTERJECTION_RESULT == "continue with the audit"
        assert "main" in out.lower() or "captain" in out.lower()

    def test_empty_args_shows_usage_mentioning_viewed_form(self):
        out = _interject_subagent("")
        assert "Usage" in out
        assert "view" in out.lower()
