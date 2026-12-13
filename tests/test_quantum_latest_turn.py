"""Feature 4 — quantum context: latest turn access.

The quantum state keeps a `latest_turn` key holding the most recent
turn's output from the main agent. Subagents read it via
`/quantum latest_turn:` (or QuantumContext.get_latest_turn()).
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import prism32
from prism32 import QuantumContext, _quantum


def test_quantum_set_and_get_latest_turn():
    q = QuantumContext()
    q.set_latest_turn("step output: ran df -h")
    assert q.get_latest_turn() == "step output: ran df -h"
    assert q.get("latest_turn") == "step output: ran df -h"
    # rolling update: newest turn wins
    q.set_latest_turn("final answer")
    assert q.get_latest_turn() == "final answer"
    # empty output never clobbers the buffer
    q.set_latest_turn("   ")
    assert q.get_latest_turn() == "final answer"


def test_update_latest_turn_helper_updates_shared_state():
    _quantum.clear()
    try:
        prism32._update_latest_turn("main agent just finished a step")
        assert _quantum.get("latest_turn") == "main agent just finished a step"
    finally:
        _quantum.clear()


def test_latest_turn_readable_via_quantum_command():
    _quantum.clear()
    try:
        prism32._update_latest_turn("hello from the turn")
        out = prism32._try_plugin_cmd("/quantum latest_turn:")
        assert "hello from the turn" in out
    finally:
        _quantum.clear()


def test_latest_turn_is_not_bookkeeping():
    # must flow to subagents as a quantum DELTA (task data, not lifecycle noise)
    assert not prism32._is_quantum_bookkeeping("latest_turn")
