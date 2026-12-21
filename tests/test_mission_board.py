"""Tests for the mission workspace: shared info board + goals file.

The mission-scoped files (board.md, goals.md) must:
- be created when a mission starts
- accept appends from any agent (thread-safe)
- have their tail injected into every shard's context
- mirror the live step tree in goals.md
- expire (directory deleted) the instant the mission completes
- answer /board from execute blocks (append / read / clear / no-mission)
"""
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import prism32
from prism32 import (
    Config,
    Mission,
    MissionTodo,
    _ACTIVE_MISSION,
    _mission_ws_expire,
    _mission_ws_init,
    _mission_ws_sync,
    mission_board_append,
    mission_board_path,
    mission_board_read,
    mission_goals_path,
    _try_plugin_cmd,
    _mission_autosave,
    _mission_state_path,
    _mission_state_remove,
    _mission_ws_cleanup_orphans,
    mission_from_dict,
    mission_to_dict,
    MISSIONS_DIR,
)


def _fresh_mission(goal="test goal"):
    prism32._ACTIVE_MISSION = None
    m = Mission(goal)
    prism32._ACTIVE_MISSION = m
    return m


def test_mission_creates_workspace_files():
    m = _fresh_mission("check the disk")
    assert os.path.isfile(mission_board_path(m.id))
    assert os.path.isfile(mission_goals_path(m.id))
    with open(mission_goals_path(m.id)) as f:
        assert "check the disk" in f.read()
    prism32._ACTIVE_MISSION = None
    _mission_ws_expire(m)


def test_board_append_and_read():
    m = _fresh_mission()
    r = mission_board_append("ports 22 and 80 open", who="shard1")
    assert r.startswith("Board: noted")
    content = mission_board_read()
    assert "ports 22 and 80 open" in content
    assert "shard1" in content
    prism32._ACTIVE_MISSION = None
    _mission_ws_expire(m)


def test_board_concurrent_appends_all_land():
    m = _fresh_mission()
    errs = []
    def worker(i):
        try:
            mission_board_append(f"finding {i}", who=f"shard{i}")
        except Exception as e:  # pragma: no cover
            errs.append(e)
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for th in threads: th.start()
    for th in threads: th.join()
    assert not errs
    content = mission_board_read()
    for i in range(8):
        assert f"finding {i}" in content
    prism32._ACTIVE_MISSION = None
    _mission_ws_expire(m)


def test_board_requires_active_mission():
    prism32._ACTIVE_MISSION = None
    assert "no active mission" in mission_board_append("x")
    assert "no active mission" in mission_board_read()


def test_board_routed_from_execute_blocks():
    m = _fresh_mission()
    # append via the execute-block command router
    out = _try_plugin_cmd("/board service nginx is running")
    assert out and out.startswith("Board: noted")
    # read back
    out = _try_plugin_cmd("/board")
    assert "service nginx is running" in out
    # clear
    out = _try_plugin_cmd("/board clear")
    assert out == "Board: cleared."
    assert "(board cleared)" in _try_plugin_cmd("/board")
    # no mission → informative, not an error
    prism32._ACTIVE_MISSION = None
    assert "no active mission" in _try_plugin_cmd("/board")
    assert "no active mission" in _try_plugin_cmd("/board whatever")


def test_goals_file_mirrors_step_states():
    m = _fresh_mission("audit the prompt")
    t1 = m.add_todo("step one")
    t2 = m.add_todo("step two")
    _mission_ws_sync(m)
    with open(mission_goals_path(m.id)) as f:
        txt = f.read()
    assert "[ ] step one" in txt and "[ ] step two" in txt
    m.todos[t1].state = "done"
    m.todos[t2].state = "running"
    _mission_ws_sync(m)
    with open(mission_goals_path(m.id)) as f:
        txt = f.read()
    assert "[x] step one" in txt and "[~] step two" in txt
    prism32._ACTIVE_MISSION = None
    _mission_ws_expire(m)


def test_render_context_includes_board():
    m = _fresh_mission("boarded mission")
    t1 = m.add_todo("do the thing")
    mission_board_append("the answer is 42", who="shard0")
    ctx = m.render_context(m.todos[t1])
    assert "the answer is 42" in ctx
    assert "/board" in ctx          # instructions on how to post
    prism32._ACTIVE_MISSION = None
    _mission_ws_expire(m)


def test_render_context_empty_board_is_quiet():
    m = _fresh_mission("quiet mission")
    t1 = m.add_todo("solo step")
    ctx = m.render_context(m.todos[t1])
    assert "SHARED INFO BOARD" not in ctx   # header-only board → no noise
    assert "/board" in ctx                   # but usage hint stays
    prism32._ACTIVE_MISSION = None
    _mission_ws_expire(m)


def test_workspace_expires_on_completion():
    m = _fresh_mission("expiring mission")
    mission_board_append("ephemeral", who="x")
    d = os.path.dirname(mission_board_path(m.id))
    assert os.path.isdir(d)
    m.state = "complete"
    _mission_ws_expire(m)
    assert not os.path.exists(d)


def test_orphan_cleanup_wipes_stale_dirs():
    import shutil
    m = _fresh_mission("orphaned run")   # simulates a crashed mission
    d = os.path.dirname(mission_board_path(m.id))
    assert os.path.isdir(d)
    prism32._ACTIVE_MISSION = None       # process "died"
    prism32._mission_ws_cleanup_orphans()
    assert not os.path.isdir(d)


# ── Mission persistence extensions (terminal-parity spec) ────────

def test_report_autosaves_state():
    """_mission_report is a mission mutation — the durable state file
    must track it (crash recovery depends on fresh state)."""
    import json
    m = _fresh_mission("autosaving mission")
    t1 = m.add_todo("wobbly step")
    m.todos[t1].state = "running"
    assert _mission_autosave(m)
    path = _mission_state_path(mission=m)
    assert os.path.isfile(path)
    assert json.load(open(path))["todos"][t1]["state"] == "running"
    prism32._ACTIVE_MISSION = m
    prism32._mission_report(m, m.todos[t1], ok=True, output="step done")
    assert m.todos[t1].state == "done"
    assert json.load(open(path))["todos"][t1]["state"] == "done"
    prism32._ACTIVE_MISSION = None
    _mission_ws_expire(m)
    _mission_state_remove(m)


def test_goals_file_marks_uncertain_steps():
    m = _fresh_mission("uncertain goals")
    t1 = m.add_todo("died mid-run")
    m.todos[t1].state = "uncertain"
    _mission_ws_sync(m)
    with open(mission_goals_path(m.id)) as f:
        txt = f.read()
    assert "[?] died mid-run" in txt
    prism32._ACTIVE_MISSION = None
    _mission_ws_expire(m)


def test_resume_rebuilds_missing_workspace():
    """The board/goals workspace is scratch — after a crash+wipe the
    resumed mission recreates it (board findings were in the state file
    only if appended after resume; the workspace itself must exist)."""
    import shutil
    m = _fresh_mission("workspace rebuild")
    _mission_autosave(m)
    data = mission_to_dict(m)
    prism32._ACTIVE_MISSION = None
    # crash: workspace wiped, only the state json survives
    shutil.rmtree(os.path.join(MISSIONS_DIR, m.id), ignore_errors=True)
    m2 = mission_from_dict(data)
    assert m2.id == m.id
    assert os.path.isdir(os.path.join(MISSIONS_DIR, m.id))
    assert os.path.isfile(mission_board_path(m.id))
    prism32._ACTIVE_MISSION = None
    _mission_ws_expire(m2)
    _mission_state_remove(m2)


def test_state_survives_orphan_cleanup():
    """A saved mission's dir survives the startup cleanup (resumable)."""
    m = _fresh_mission("survivor")
    assert _mission_autosave(m)
    prism32._ACTIVE_MISSION = None
    _mission_ws_cleanup_orphans()
    assert os.path.isdir(os.path.dirname(mission_board_path(m.id)))
    assert os.path.isfile(_mission_state_path(mission=m))
    _mission_ws_expire(m)
    _mission_state_remove(m)
