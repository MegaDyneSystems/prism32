"""Every command the SYSTEM_PROMPT advertises for execute blocks must
actually route in _try_plugin_cmd.

The subagent audit (v7.2) found /remember /recall /memories /forget
advertised to agents but falling through to the shell — the prompt was
lying to the agent. This test verifies each canonical agent command
routes (returns a usage/answer string instead of None) AND is mentioned
in SYSTEM_PROMPT, so a new advertised-but-dead command — or a routed
but unadvertised one — fails here before it can confuse an agent
(or poison RL training).
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import prism32
from prism32 import SYSTEM_PROMPT, _try_plugin_cmd

# Canonical agent-usable commands inside execute blocks. Keep in sync
# with SYSTEM_PROMPT's "Commands you can use inside execute blocks" list.
AGENT_COMMANDS = [
    "quantum", "board", "delegate", "spawn", "collect", "wait", "subagents",
    "bg", "remember", "recall", "memories", "forget",
    "auto", "skill-list", "skill-load", "shard",
    "harness", "evolve", "extend", "memory", "json", "stop",
]


def test_advertised_commands_route_in_execute_blocks():
    dead = [c for c in AGENT_COMMANDS
            if _try_plugin_cmd(f"/{c}") is None]
    assert not dead, f"advertised to agents but fall through to the shell: {dead}"


def test_every_agent_command_is_advertised_in_prompt():
    missing = [c for c in AGENT_COMMANDS
               if f"/{c}" not in SYSTEM_PROMPT]
    assert not missing, f"routed for agents but never advertised in prompt: {missing}"


def test_ltm_commands_full_round_trip_from_execute_blocks():
    # /remember → /memories → /recall → /forget, all via the agent router
    r = _try_plugin_cmd("/remember smoke-ltm-entry: the kettle is blue --tag smoke")
    assert r and "Remembered" in r
    m = re.search(r"mem_(\d+)", r)
    assert m, f"no memory id in {r!r}"
    mid = m.group(1)

    listing = _try_plugin_cmd("/memories")
    assert listing and "smoke-ltm-entry" in listing

    hit = _try_plugin_cmd("/recall kettle")
    assert hit and "kettle is blue" in hit

    d = _try_plugin_cmd(f"/forget {mid}")
    assert d and "Deleted" in d
    d2 = _try_plugin_cmd(f"/forget {mid}")
    assert "not found" in d2


def test_board_attribution_from_router():
    from prism32 import Mission, mission_board_read, _mission_ws_expire
    prism32._ACTIVE_MISSION = None
    m = Mission("attribution test")
    prism32._ACTIVE_MISSION = m
    try:
        _try_plugin_cmd("/board hello from the router", who="shard_sa_9")
        content = mission_board_read()
        assert "shard_sa_9" in content and "hello from the router" in content
    finally:
        prism32._ACTIVE_MISSION = None
        _mission_ws_expire(m)


# ── Captured dispatch must never block on the keyboard ────────────────
# Remote incident 2026-12: an agent's ```execute /fox enable``` parked
# the whole session in input() — the prompt was captured (invisible),
# the operator saw "no prompt, no output, no window", and Escape was
# dead because the interjection reader was already stopped.

def test_dispatch_capture_disables_input():
    """A plugin that calls input() during a captured dispatch gets
    EOFError (its documented non-interactive path) instead of hanging
    the agent loop; builtins.input is restored afterwards."""
    import builtins
    from prism32 import registry

    def fake_enable(args_str, history, cmd_log):
        try:
            input("answer: ")
        except EOFError:
            print("defaulted: EOF from captured dispatch")
            return
        print("SHOULD NOT GET HERE")

    cmd = registry.register("tmpinputtest", fake_enable)
    real_input = builtins.input
    try:
        out = registry.dispatch_capture("tmpinputtest", "")
    finally:
        registry._cmds.pop("tmpinputtest", None)
        for alias in getattr(cmd, "aliases", []):
            registry._cmds.pop(alias, None)
    assert "defaulted: EOF from captured dispatch" in out
    assert builtins.input is real_input


def test_dispatch_capture_input_guard_is_scoped():
    """The disabled input() applies only INSIDE the captured window —
    before and after, builtins.input is the real one."""
    import builtins
    from prism32 import registry

    seen = []

    def probe(args_str, history, cmd_log):
        seen.append(builtins.input.__name__ if hasattr(builtins.input, "__name__") else "?")

    registry.register("tmpprobe", probe)
    real_input = builtins.input
    try:
        before = builtins.input
        registry.dispatch_capture("tmpprobe", "")
        after = builtins.input
    finally:
        registry._cmds.pop("tmpprobe", None)
    assert before is real_input and after is real_input
    assert seen and seen[0] == "_no_input"


# ── Compound lines: plugin commands chained with shell parts ──────────
# Remote session 2026-12: `/fox status 2>/dev/null; /chrome status
# 2>/dev/null; echo "---"; which firefox ...` was claimed WHOLE by the
# /fox router — the echo/which parts never ran.

def test_split_plugin_block_chains_on_later_plugin_segment():
    from prism32 import _split_plugin_block, registry

    def noop(args_str, history, cmd_log):
        pass

    cmd = registry.register("tmpchain", noop)
    try:
        block = ("/tmpchain status 2>/dev/null; /tmpchain status 2>/dev/null; "
                 'echo "---"; which firefox 2>/dev/null')
        segs = _split_plugin_block(block)
        assert len(segs) == 4, f"compound not split: {segs}"
        assert segs[0].startswith("/tmpchain status")
        assert segs[2] == 'echo "---"'
        # shell-first, plugin-second also chains
        segs2 = _split_plugin_block("echo hi; /tmpchain status")
        assert len(segs2) == 2 and segs2[1].startswith("/tmpchain")
    finally:
        registry._cmds.pop("tmpchain", None)
        for alias in getattr(cmd, "aliases", []):
            registry._cmds.pop(alias, None)


def test_split_plugin_block_keeps_semicolons_in_plugin_args():
    """First-segment plugin commands whose ARGS contain top-level `;`
    stay whole — `/fox js alert(1); console.log(2)` must not be split
    into a bogus shell segment."""
    from prism32 import _split_plugin_block, registry

    def noop(args_str, history, cmd_log):
        pass

    cmd = registry.register("tmpargs", noop)
    try:
        block = "/tmpargs js alert(1); console.log(2)"
        assert _split_plugin_block(block) == [block]
    finally:
        registry._cmds.pop("tmpargs", None)
        for alias in getattr(cmd, "aliases", []):
            registry._cmds.pop(alias, None)
