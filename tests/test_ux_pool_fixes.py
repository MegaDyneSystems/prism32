"""UX fixes 2026-12 — provider pool + model-selection flows.

- Subagent model pick asks "Also add as fallback for main model?" (mirror
  of "Set as subagent model too?") and feeds the shared failover chain
- /model browser lists models from ALL providers with provider tags
- a typed message after an Escape-stop resumes the stopped subagents
"""
import inspect
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import prism32
from prism32 import (
    Config,
    PROVIDER_REGISTRY,
    SubAgent,
    cmd_model_list,
    resume_stopped_subagents,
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
        self.tmp = tempfile.mkdtemp(prefix="prism32_ux_")
        self._orig_file = Config.CONFIG_FILE
        Config.CONFIG_FILE = os.path.join(self.tmp, "config.json")
        self._fb = list(Config.SUBAGENT_FALLBACKS or [])
        self._slots = (Config.MODEL, Config.PROVIDER, Config.SUBAGENT_MODEL,
                       Config.SUBAGENT_PROVIDER)

    def close(self):
        Config.CONFIG_FILE = self._orig_file
        Config.SUBAGENT_FALLBACKS = self._fb
        (Config.MODEL, Config.PROVIDER,
         Config.SUBAGENT_MODEL, Config.SUBAGENT_PROVIDER) = self._slots
        shutil.rmtree(self.tmp, ignore_errors=True)


def _fake_catalog():
    return ([{"id": "cloud-model", "provider": "openai", "pricing": None},
             {"id": "local-model", "provider": "llamacpp", "pricing": None}], [])


def test_subagent_pick_offers_main_fallback(monkeypatch):
    """Picking a model FOR SUBAGENTS asks the mirror question and a yes
    adds the provider to Config.SUBAGENT_FALLBACKS (main failover chain)."""
    env = _Env()
    try:
        monkeypatch.setattr(prism32, "_fetch_catalog_entries", _fake_catalog)
        si = ScriptedInput(["2", "2", "y"])   # pick local-model, subagent, yes
        cmd_model_list(input_fn=si)
        assert Config.SUBAGENT_MODEL == "local-model"
        assert Config.SUBAGENT_PROVIDER == "llamacpp"
        assert "llamacpp" in (Config.SUBAGENT_FALLBACKS or [])
        assert any("Also add as fallback for main model" in (p or "")
                   for p, _a in si.seen)
    finally:
        env.close()


def test_subagent_pick_fallback_prompt_declines(monkeypatch):
    env = _Env()
    try:
        monkeypatch.setattr(prism32, "_fetch_catalog_entries", _fake_catalog)
        si = ScriptedInput(["1", "2", "n"])
        cmd_model_list(input_fn=si)
        assert Config.SUBAGENT_MODEL == "cloud-model"
        assert not (Config.SUBAGENT_FALLBACKS or [])
    finally:
        env.close()


def test_main_pick_still_offers_subagent_too(monkeypatch):
    """The reverse prompt (main → subagent) is preserved."""
    env = _Env()
    try:
        monkeypatch.setattr(prism32, "_fetch_catalog_entries", _fake_catalog)
        si = ScriptedInput(["1", "1", "y"])   # pick, main, set-sub-too=yes
        cmd_model_list(input_fn=si)
        assert Config.MODEL == "cloud-model"
        assert Config.SUBAGENT_MODEL == "cloud-model"
        assert any("Set as subagent model too" in (p or "") for p, _a in si.seen)
    finally:
        env.close()


def test_main_pick_f_option_adds_subagent_fallback(monkeypatch):
    env = _Env()
    try:
        monkeypatch.setattr(prism32, "_fetch_catalog_entries", _fake_catalog)
        si = ScriptedInput(["1", "", "f"])    # pick, main (Enter), fallback
        cmd_model_list(input_fn=si)
        assert Config.MODEL == "cloud-model"
        assert "openai" in (Config.SUBAGENT_FALLBACKS or [])
    finally:
        env.close()


def test_model_browser_shows_all_providers_tagged(monkeypatch, capsys):
    """/model is the combined pool browser: every provider's models in one
    list with [provider] tags."""
    env = _Env()
    try:
        monkeypatch.setattr(prism32, "_fetch_catalog_entries", _fake_catalog)
        cmd_model_list(input_fn=ScriptedInput(["q"]))
        out = capsys.readouterr().out
        assert "cloud-model" in out and "local-model" in out
        assert "[openai]" in out and "[llamacpp]" in out
    finally:
        env.close()


def test_offer_main_fallback_helper_idempotent():
    env = _Env()
    try:
        si = ScriptedInput(["y", "y"])
        from prism32 import _offer_main_fallback
        assert _offer_main_fallback("llamacpp", input_fn=si) is True   # added
        assert Config.SUBAGENT_FALLBACKS == ["llamacpp"]
        # second yes on the same provider must not duplicate the chain
        assert _offer_main_fallback("llamacpp", input_fn=si) is False  # already there
        assert Config.SUBAGENT_FALLBACKS == ["llamacpp"]
    finally:
        env.close()


# ── Issue 2: a typed message resumes Escape-stopped subagents ─────────

def test_typed_message_resumes_stopped_subagents(monkeypatch):
    """The contract the REPL message path relies on: resume_stopped_subagents
    relaunches Escape-stopped runs with the typed text as steering note."""
    launched = []
    monkeypatch.setattr(SubAgent, "run_async",
                        lambda self, quiet=False: launched.append(self.id) or self.id)
    sa = SubAgent("a stopped task")
    sa._history = [{"role": "system", "content": "s"},
                   {"role": "user", "content": "Task: x"},
                   {"role": "assistant", "content": "half done"}]
    sa.done = True
    sa.result = "[SUBAGENT CANCELLED] Agent stopped by Escape"
    sa.error = "Agent stopped by Escape"
    prism32._SUBAGENTS[sa.id] = sa
    try:
        resumed = resume_stopped_subagents("keep going")
        assert resumed == [sa.id]
        assert sa._resume is True
        assert sa._resume_note == "keep going"
        assert len(sa._history) == 3, "resume must keep the work log"
    finally:
        prism32._SUBAGENTS.pop(sa.id, None)


def test_main_loop_message_path_resumes_swarm():
    """Wiring guard: the default AI interaction in main() must call
    resume_stopped_subagents on the typed message after an Escape-stop."""
    src = inspect.getsource(prism32.main)
    assert "resume_stopped_subagents(user_input)" in src


def test_main_loop_fails_over_to_fallbacks():
    """Wiring guard: the main retry loop rotates to the configured fallback
    chain instead of parking 30 minutes on a dead endpoint."""
    src = inspect.getsource(prism32.main)
    assert "_fallback_chain(Config.PROVIDER)" in src
    assert "_failover_tried" in src
