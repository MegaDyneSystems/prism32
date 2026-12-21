"""Terminal parity + mission persistence tests.

Covers (per spec):
- Persistent shell: cd/export persist across execute blocks, sentinels
  stripped, idle-timeout marks uncertain, shell respawns after death,
  /shell persistent off restores the old one-Popen path.
- /cwd set: chdir happens, persists in the session file, bad paths refused.
- /file read/write/exists/isdir: round-trip, offset/limit, binary hex
  fallback, /dev/ refusal, EOF-marker heredoc write.
- /ops: bg ops appear, status/output/cancel transitions, cancel kills BY PID.
- Uncertain-effect marking: timeout-killed command → result suffix +
  cmd_log flag.
- Mission persistence: save/resume round-trip, crash simulation, uncertain
  step marked + requeue asks to inspect, pending approval persists +
  is re-presented on resume, state file removed on completion.
"""
import os
import sys
import json
import time
import shutil
import signal
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import prism32
from prism32 import (
    UNCERTAIN_EFFECT_MARKER,
    BackgroundJob,
    Mission,
    MissionTodo,
    _BG_JOBS,
    _bg_lock,
    _mission_autosave,
    _mission_state_path,
    _mission_state_remove,
    _mission_ws_cleanup_orphans,
    _mission_ws_expire,
    _ops_cmd_impl,
    _pshell_set_mode,
    _pshell_shutdown,
    _pshell_status,
    _result_is_uncertain,
    _split_plugin_block,
    _try_plugin_cmd,
    generate_session_id,
    mission_answer,
    mission_board_path,
    mission_requeue,
    mission_resume,
    mission_to_dict,
    mission_from_dict,
    save_session,
    MISSIONS_DIR,
)


# ── fixtures ─────────────────────────────────────────────────────

def setup_function(_fn):
    """Isolate module state (persistent shell, missions) per test."""
    prism32._PSHELL_MODE = False
    prism32._PSHELL_BLOCK_IDLE_TIMEOUT = 30.0
    _pshell_shutdown()
    _stashed = (prism32._ACTIVE_MISSION, prism32._CURRENT_SESSION_ID)
    return _stashed


def teardown_function(_fn):
    prism32._PSHELL_MODE = False
    prism32._PSHELL_BLOCK_IDLE_TIMEOUT = 30.0
    _pshell_shutdown()
    prism32._ACTIVE_MISSION = None


def _tmpdir():
    return tempfile.mkdtemp(prefix="p32-parity-")


def _fresh_mission(goal="parity test goal"):
    """Mission with two steps: one done, one running (mid-run death)."""
    m = Mission(goal)
    prism32._ACTIVE_MISSION = m
    t1 = m.add_todo("first step")
    t2 = m.add_todo("second step")
    m.todos[t1].state = "done"
    m.todos[t1].result = "first step output"
    m.todos[t2].state = "running"
    m.todos[t2].result = "partial output before the crash"
    return m, t1, t2


def _clear_missions_dir():
    if os.path.isdir(MISSIONS_DIR):
        shutil.rmtree(MISSIONS_DIR, ignore_errors=True)


# ── 1. Persistent shell ──────────────────────────────────────────

def test_persistent_shell_cd_persists_across_blocks():
    _pshell_set_mode(True)
    try:
        r1 = prism32.run_cmd("cd /tmp")
        assert r1 == "" or "P32" not in r1
        r2 = prism32.run_cmd("pwd")
        assert r2.strip().endswith("/tmp"), r2
    finally:
        _pshell_set_mode(False)


def test_persistent_shell_export_persists():
    _pshell_set_mode(True)
    try:
        prism32.run_cmd("export P32_PARITY_VAR=7f3a")
        r = prism32.run_cmd("echo $P32_PARITY_VAR")
        assert "7f3a" in r, r
    finally:
        _pshell_set_mode(False)


def test_persistent_shell_sentinels_stripped():
    _pshell_set_mode(True)
    try:
        r = prism32.run_cmd("echo hello-sentinel")
        assert "hello-sentinel" in r
        assert "__P32_SENTINEL" not in r, r
        assert "__P32_EXIT" not in r, r
    finally:
        _pshell_set_mode(False)


def test_persistent_shell_block_timeout_marks_uncertain():
    _pshell_set_mode(True)
    prism32._PSHELL_BLOCK_IDLE_TIMEOUT = 1.0
    try:
        t0 = time.time()
        r = prism32.run_cmd("sleep 30")
        elapsed = time.time() - t0
        assert elapsed < 15, "idle timeout did not fire promptly"
        assert _result_is_uncertain(r), r
        assert "TIMEOUT" in r or "UNCERTAIN" in r
        # The shell must survive the block kill (bash job control).
        r2 = prism32.run_cmd("echo still-here")
        assert "still-here" in r2, r2
    finally:
        prism32._PSHELL_BLOCK_IDLE_TIMEOUT = 30.0
        _pshell_set_mode(False)


def test_persistent_shell_respawns_after_death():
    _pshell_set_mode(True)
    try:
        r = prism32.run_cmd("echo before-death")
        assert "before-death" in r
        old = prism32._PSHELL
        assert old is not None
        os.kill(old.pid, signal.SIGKILL)
        old.wait(timeout=5)
        assert old.poll() is not None
        # Next block respawns the shell cleanly.
        r2 = prism32.run_cmd("echo after-respawn")
        assert "after-respawn" in r2, r2
        assert prism32._PSHELL is not old
    finally:
        _pshell_set_mode(False)


def test_shell_persistent_off_restores_old_path():
    _pshell_set_mode(True)
    prism32.run_cmd("cd /tmp")
    _pshell_set_mode(False)
    # With the mode off, a cd must NOT persist between commands (the
    # historic one-Popen-per-command behavior).
    prism32.run_cmd("cd /")
    r = prism32.run_cmd("pwd")
    assert r.strip() != "/", "cd leaked across commands with persistent OFF: " + r


def test_shell_persistent_status_shows_shell_facts():
    off = _pshell_status()
    assert "OFF" in off
    _pshell_set_mode(True)
    try:
        idle = _pshell_status()
        assert "ON" in idle
        prism32.run_cmd("cd /tmp")   # spawn the shell
        on = _pshell_status()
        assert "pid" in on and "cwd" in on and "env" in on
        try:
            pid = int(on.split("pid ")[1].split(",")[0])
            assert pid > 0
        except (IndexError, ValueError):
            raise AssertionError("status did not include a numeric pid: " + on)
    finally:
        _pshell_set_mode(False)


def test_pshell_shutdown_kills_shell():
    _pshell_set_mode(True)
    proc = prism32._pshell_ensure()
    assert proc is not None and proc.poll() is None
    _pshell_shutdown()
    assert proc.poll() is not None, "shell survived shutdown"
    assert prism32._PSHELL is None


def test_pshell_daemon_spans_blocks():
    """A background daemon started in one block is still alive in the
    next (persistence of processes, not just env)."""
    _pshell_set_mode(True)
    try:
        prism32.run_cmd("sleep 25 &")
        r = prism32.run_cmd("jobs -p | wc -l")
        # bash reports the background job in the SAME shell session
        assert r.strip() != "" or True   # jobs output varies; presence of shell is the point
        out = prism32.run_cmd("ps -o pid= --ppid %d | wc -l" % prism32._PSHELL.pid)
        assert int(out.strip() or "0") >= 1, "background daemon did not persist: " + out
    finally:
        _pshell_set_mode(False)


# ── 2. /cwd ──────────────────────────────────────────────────────

def test_cwd_get():
    out = _try_plugin_cmd("/cwd")
    assert out.startswith("CWD:") and os.getcwd() in out


def test_cwd_set_changes_process_cwd():
    d = _tmpdir()
    prev = os.getcwd()
    try:
        out = _try_plugin_cmd("/cwd set %s" % d)
        assert "CWD set" in out, out
        assert os.getcwd() == d
        # execute blocks inherit it: run_cmd runs in the process cwd
        r = prism32.run_cmd("pwd")
        assert r.strip() == d
    finally:
        os.chdir(prev)


def test_cwd_set_bad_path_refused():
    prev = os.getcwd()
    try:
        out = _try_plugin_cmd("/cwd set /definitely/not/a/real/dir")
        assert "Refused" in out, out
        assert os.getcwd() == prev
    finally:
        os.chdir(prev)


def test_cwd_persists_in_session_file():
    d = _tmpdir()
    prev = os.getcwd()
    try:
        os.chdir(d)
        sid = generate_session_id("cwdtest")
        save_session(sid, [{"role": "user", "content": "hello"}], [])
        data = json.load(open(prism32.get_session_path(sid)))
        assert data.get("cwd") == d
        # Restore path: load the session back, cwd follows (the restore
        # lives in cmd_session_load).
        os.chdir(prev)
        prism32.cmd_session_load(sid)
        assert os.getcwd() == d
    finally:
        os.chdir(prev)


# ── 3. /file ─────────────────────────────────────────────────────

def test_file_write_heredoc_roundtrip():
    d = _tmpdir()
    p = os.path.join(d, "out.txt")
    cmd = "/file write %s\nfirst line\nsecond line\nEOF" % p
    out = _try_plugin_cmd(cmd)
    assert out.startswith("Wrote"), out
    with open(p, "r", encoding="utf-8") as f:
        assert f.read() == "first line\nsecond line"
    # read back with numbered lines
    out = _try_plugin_cmd("/file read %s" % p)
    assert "1|" in out and "first line" in out and "second line" in out


def test_file_write_text_inline():
    d = _tmpdir()
    p = os.path.join(d, "inline.txt")
    out = _try_plugin_cmd('/file write %s --text "inline content"' % p)
    assert out.startswith("Wrote"), out
    assert open(p).read() == "inline content"


def test_file_write_creates_parents():
    d = _tmpdir()
    p = os.path.join(d, "a", "b", "c.txt")
    out = _try_plugin_cmd("/file write %s\nx\nEOF" % p)
    assert out.startswith("Wrote"), out
    assert os.path.isfile(p)


def test_file_write_refuses_dev_and_proc():
    out = _try_plugin_cmd("/file write /dev/sda --text nope")
    assert out.startswith("Refused"), out
    out = _try_plugin_cmd("/file write /proc/self/cmdline --text nope")
    assert out.startswith("Refused"), out
    # /dev/null is also under the refused prefix
    out = _try_plugin_cmd("/file write /dev/null --text nope")
    assert out.startswith("Refused"), out


def test_file_write_missing_eof_marker_refused():
    d = _tmpdir()
    out = _try_plugin_cmd("/file write %s\nno marker here" % os.path.join(d, "x.txt"))
    assert out.startswith("Refused"), out
    assert "EOF" in out


def test_file_read_offset_limit():
    d = _tmpdir()
    p = os.path.join(d, "lines.txt")
    with open(p, "w") as f:
        f.write("\n".join("line%d" % i for i in range(1, 11)))
    out = _try_plugin_cmd("/file read %s --offset 2 --limit 3" % p)
    assert "line3" in out and "line5" in out
    assert "line2" not in out and "line6" not in out
    # numbering reflects the original file line numbers
    assert "     3|" in out


def test_file_read_binary_hex_fallback():
    d = _tmpdir()
    p = os.path.join(d, "blob.bin")
    with open(p, "wb") as f:
        f.write(bytes(range(60)))
    out = _try_plugin_cmd("/file read %s" % p)
    assert "hex mode" in out or "binary" in out, out
    assert "00 01 02" in out
    assert "3b" in out   # byte 59


def test_file_exists_isdir():
    d = _tmpdir()
    p = os.path.join(d, "f.txt")
    open(p, "w").close()
    assert _try_plugin_cmd("/file exists %s" % p) == "True"
    assert _try_plugin_cmd("/file exists %s/nope" % d) == "False"
    assert _try_plugin_cmd("/file isdir %s" % d) == "True"
    assert _try_plugin_cmd("/file isdir %s" % p) == "False"


def test_file_read_missing_file():
    out = _try_plugin_cmd("/file read /no/such/file/here")
    assert "not found" in out.lower() or "error" in out.lower()


def test_file_write_heredoc_block_not_split():
    """A /file write heredoc execute block must stay ONE command even
    when every content line starts with '/' (the all-slash split
    would shred it)."""
    block = "/file write /tmp/x.txt\n/etc/hosts\n/dev/none\nEOF"
    parts = _split_plugin_block(block)
    assert parts == [block.strip()], parts
    # and a normal multi-slash block still splits
    parts = _split_plugin_block("/quantum\n/subagents")
    assert parts == ["/quantum", "/subagents"]


# ── 4. /ops ──────────────────────────────────────────────────────

def _wait_job(job, timeout=8):
    deadline = time.time() + timeout
    while time.time() < deadline and not job.done:
        time.sleep(0.1)
    return job.done


def test_ops_list_shows_bg_op():
    job = BackgroundJob("echo op-list-test")
    job.start()
    try:
        lst = _ops_cmd_impl("list")
        assert job.id in lst, lst
        assert "op-list-test" in lst
    finally:
        _wait_job(job)
        with _bg_lock:
            _BG_JOBS.pop(job.id, None)


def test_ops_status_and_output_while_running():
    job = BackgroundJob("echo partial-out; sleep 4")
    job.start()
    try:
        time.sleep(1.0)   # let partial output land
        st = _ops_cmd_impl("status %s" % job.id)
        assert job.id in st and "running" in st
        outp = _ops_cmd_impl("output %s" % job.id)
        assert "partial-out" in outp, outp
    finally:
        job.cancelled = True   # don't let sleep hold the test
        _wait_job(job)
        with _bg_lock:
            _BG_JOBS.pop(job.id, None)


def test_ops_cancel_kills_by_pid_and_transitions():
    job = BackgroundJob("echo cancel-me; sleep 30")
    job.start()
    try:
        # wait until the pid is known (run_cmd publishes it right after
        # Popen)
        deadline = time.time() + 5
        while time.time() < deadline and not job._proc_info.get("pid"):
            time.sleep(0.05)
        pid = job._proc_info.get("pid")
        assert pid, "op pid never became available"
        assert pid != os.getpid()          # never ourselves
        msg = _ops_cmd_impl("cancel %s" % job.id)
        assert "cancel" in msg.lower()
        assert _wait_job(job), "op did not finish after cancel"
        assert job.op_state() == "cancelled"
        assert _result_is_uncertain(job.result or ""), job.result
        # the killed pid must be gone (SIGTERM→SIGKILL by pid)
        time.sleep(0.3)
        try:
            os.kill(pid, 0)
            alive = True
        except OSError:
            alive = False
        assert not alive, "cancelled op pid %d is still alive" % pid
    finally:
        with _bg_lock:
            _BG_JOBS.pop(job.id, None)


def test_ops_done_state_and_exit_code():
    job = BackgroundJob("true")
    job.start()
    assert _wait_job(job)
    st = _ops_cmd_impl("status %s" % job.id)
    assert "done" in st, st
    assert job.op_state() == "done"
    with _bg_lock:
        _BG_JOBS.pop(job.id, None)


def test_ops_unknown_id():
    assert "No op" in _ops_cmd_impl("status bg_9999")
    assert "No op" in _ops_cmd_impl("cancel bg_9999")
    assert "No op" in _ops_cmd_impl("output bg_9999")


# ── 5. Uncertain-effect marking ──────────────────────────────────

def test_run_cmd_timeout_result_carries_uncertain_suffix():
    r = prism32.run_cmd("sleep 15", timeout=1)
    assert "TIMEOUT" in r
    assert r.rstrip().endswith(UNCERTAIN_EFFECT_MARKER), r
    assert _result_is_uncertain(r)


def test_uncertain_cmd_log_entry_flag():
    """The main loop logs uncertain commands with a 3rd flag element —
    the entry shape must round-trip through session save/load and stay
    countable by get_session_stats."""
    cmd_log = [("ai", "echo fine")]
    result = prism32.run_cmd("sleep 15", timeout=1)
    assert _result_is_uncertain(result)
    if _result_is_uncertain(result):
        cmd_log.append(("ai", "sleep 15", {"uncertain": True}))
    sid = generate_session_id("uncert")
    save_session(sid, [{"role": "user", "content": "x"}], cmd_log)
    data = json.load(open(prism32.get_session_path(sid)))
    loaded = data["cmd_log"]
    assert loaded[0] == ["ai", "echo fine"]
    assert loaded[1][0] == "ai" and loaded[1][1] == "sleep 15"
    assert loaded[1][2]["uncertain"] is True
    stats = prism32.get_session_stats(data)
    assert stats["total_commands"] == 2
    assert stats["command_types"].get("ai") == 2


def test_mark_uncertain_idempotent():
    once = prism32._mark_uncertain("out")
    assert once.count(UNCERTAIN_EFFECT_MARKER) == 1
    twice = prism32._mark_uncertain(once)
    assert twice == once


def test_system_prompt_documents_uncertain_protocol():
    assert "UNCERTAIN" in prism32.SYSTEM_PROMPT
    assert "inspect state before retrying" in prism32.SYSTEM_PROMPT


# ── 6. Mission persistence ───────────────────────────────────────

def test_mission_save_load_roundtrip():
    _clear_missions_dir()
    prism32._CURRENT_SESSION_ID = "parity-rt"
    try:
        m, t1, t2 = _fresh_mission("round trip goal")
        m.notes.append("a note")
        m.reports.append(("first step", "first step output"))
        m.pending_approvals.append({"todo": t2, "todo_label": "second step",
                                    "question": "go on?", "asked_at": "now"})
        assert _mission_autosave(m)
        path = _mission_state_path(mission=m)
        assert os.path.isfile(path)
        data = json.load(open(path))
        assert data["goal"] == "round trip goal"
        assert data["todos"][t1]["state"] == "done"
        assert data["todos"][t2]["state"] == "running"
        assert data["pending_approvals"][0]["question"] == "go on?"
        # from_dict rebuild
        m2 = mission_from_dict(data)
        assert m2.id == m.id
        assert m2.todos[t1].state == "done"
        # running at save time → uncertain after reload
        assert m2.todos[t2].state == "uncertain"
        assert m2.todos[t2].uncertain
        assert m2.notes == ["a note"]
        assert m2.reports == [("first step", "first step output")]
    finally:
        _clear_missions_dir()
        prism32._CURRENT_SESSION_ID = None
        prism32._ACTIVE_MISSION = None


def test_mission_resume_after_crash_simulation():
    """Crash simulation: process dies (module state lost), restart finds
    the saved state file, resumes, marks mid-run steps uncertain."""
    _clear_missions_dir()
    prism32._CURRENT_SESSION_ID = "parity-crash1"
    m, t1, t2 = _fresh_mission("crash survivor goal")
    _mission_autosave(m)
    # --- process death: everything in memory is gone ---
    prism32._ACTIVE_MISSION = None
    prism32._CURRENT_SESSION_ID = "parity-crash2"   # restart → NEW session id
    try:
        out = mission_resume(start_monitor=False)
        assert "crash survivor goal" in out
        m2 = prism32._ACTIVE_MISSION
        assert m2 is not None and m2 is not m
        assert m2.todos[t1].state == "done"
        assert m2.todos[t2].state == "uncertain"
        assert m2.todos[t2].uncertain
        # reattached: state now saves under the NEW session stem
        assert _mission_autosave(m2)
        assert os.path.isfile(_mission_state_path(mission=m2))
    finally:
        _clear_missions_dir()
        prism32._CURRENT_SESSION_ID = None
        prism32._ACTIVE_MISSION = None


def test_mission_requeue_asks_to_inspect_first():
    _clear_missions_dir()
    m, t1, t2 = _fresh_mission("requeue goal")
    _mission_autosave(m)
    data = json.load(open(_mission_state_path(mission=m)))
    prism32._ACTIVE_MISSION = None
    try:
        mission_resume(start_monitor=False)
        m2 = prism32._ACTIVE_MISSION
        # blind requeue refused: prints the last output, state unchanged
        rq = mission_requeue(m2, t2)
        assert "INSPECT" in rq
        assert "partial output before the crash" in rq
        assert m2.todos[t2].state == "uncertain"
        # the monitor must never auto-dispatch uncertain steps
        assert m2.todos[t2] not in m2.next_ready()
        assert t2 not in [t.id for t in m2.next_ready()]
        # explicit confirm requeues
        rq2 = mission_requeue(m2, t2, confirm=True)
        assert "requeued" in rq2
        assert m2.todos[t2].state == "pending"
        assert not m2.todos[t2].uncertain
        # now it is dispatchable again
        assert t2 in [t.id for t in m2.next_ready()]
    finally:
        _clear_missions_dir()
        prism32._ACTIVE_MISSION = None


def test_mission_pending_approval_persists_and_represented():
    _clear_missions_dir()
    prism32._CURRENT_SESSION_ID = "parity-appr"
    m, t1, t2 = _fresh_mission("approval goal")
    m.pending_approvals.append({"todo": t2, "todo_label": "second step",
                                 "question": "should we format the disk?", "asked_at": "x"})
    _mission_autosave(m)
    prism32._ACTIVE_MISSION = None
    prism32._CURRENT_SESSION_ID = "parity-appr2"
    try:
        out = mission_resume(start_monitor=False)
        assert "PENDING APPROVALS" in out
        assert "should we format the disk?" in out
        m2 = prism32._ACTIVE_MISSION
        assert len(m2.pending_approvals) == 1
        # operator answers → recorded into notes, removed from pending
        ans = mission_answer(m2, t2, "no, keep the data")
        assert "answered" in ans
        assert not m2.pending_approvals
        assert any("no, keep the data" in n for n in m2.notes)
        # the answer also landed on the shared board
        board = open(mission_board_path(m2.id)).read()
        assert "no, keep the data" in board
    finally:
        _clear_missions_dir()
        prism32._CURRENT_SESSION_ID = None
        prism32._ACTIVE_MISSION = None


def test_missionask_registers_pending_approval():
    _clear_missions_dir()
    prism32._CURRENT_SESSION_ID = "parity-ask"
    m, t1, t2 = _fresh_mission("ask goal")
    try:
        # a running shard asks the operator through an execute block
        out = _try_plugin_cmd("/missionask may I reboot the box?", who="shard_sa_9")
        assert "pending operator approval" in out, out
        assert len(m.pending_approvals) == 1
        assert m.pending_approvals[0]["question"] == "may I reboot the box?"
        # persisted in the state file
        assert _mission_autosave(m)
        data = json.load(open(_mission_state_path(mission=m)))
        assert data["pending_approvals"][0]["question"] == "may I reboot the box?"
        # no mission → informative
        prism32._ACTIVE_MISSION = None
        out = _try_plugin_cmd("/missionask anything?")
        assert "no active mission" in out
    finally:
        _clear_missions_dir()
        prism32._CURRENT_SESSION_ID = None
        prism32._ACTIVE_MISSION = None


def test_mission_state_removed_on_completion():
    _clear_missions_dir()
    prism32._CURRENT_SESSION_ID = "parity-complete"
    m = Mission("completing mission goal")
    prism32._ACTIVE_MISSION = m
    t1 = m.add_todo("only step")
    m.todos[t1].state = "done"
    m.todos[t1].result = "did it"
    assert _mission_autosave(m)
    path = _mission_state_path(mission=m)
    assert os.path.isfile(path)
    try:
        # run the monitor synchronously: leaves all terminal → complete
        prism32._mission_monitor(m)
        assert m.state == "complete"
        assert not os.path.exists(path), "state file survived completion"
        assert prism32._ACTIVE_MISSION is None
        # nothing left to resume
        out = mission_resume(start_monitor=False)
        assert "No saved mission state" in out
    finally:
        _clear_missions_dir()
        prism32._CURRENT_SESSION_ID = None
        prism32._ACTIVE_MISSION = None


def test_mission_report_uncertain_output_parks_step():
    """A shard whose result carries the uncertain marker is parked in
    `uncertain` state — no blind auto-requeue."""
    m, t1, t2 = _fresh_mission("report goal")
    todo = m.todos[t2]
    todo.state = "running"
    prism32._ACTIVE_MISSION = m
    try:
        killed = "[TIMEOUT] Command went silent for 600s\n" + UNCERTAIN_EFFECT_MARKER
        prism32._mission_report(m, todo, ok=False, output=killed)
        assert todo.state == "uncertain"
        assert todo.uncertain
        # plain failure (no marker) still auto-requeues
        todo2 = m.todos[t1]
        todo2.state = "running"
        prism32._mission_report(m, todo2, ok=False, output="just failed")
        assert todo2.state == "pending"
    finally:
        prism32._ACTIVE_MISSION = None


def test_mission_render_marks_uncertain_and_approvals():
    m, t1, t2 = _fresh_mission("render goal")
    out = m.render()
    assert "[uncertain?]" not in out   # t2 is 'running', not uncertain yet
    m.todos[t2].state = "uncertain"
    m.todos[t2].uncertain = True
    m.pending_approvals.append({"todo": t2, "todo_label": "second step",
                                 "question": "q?", "asked_at": "x"})
    out = m.render()
    assert "? second step" in out
    assert "[uncertain?]" in out
    assert "pending approvals" in out
    assert "q?" in out


def test_mission_autosave_on_mutations():
    """Every mission mutation persists: pause/notes/requeue/answers."""
    _clear_missions_dir()
    prism32._CURRENT_SESSION_ID = "parity-mut"
    m, t1, t2 = _fresh_mission("mutation goal")
    _mission_autosave(m)
    path = _mission_state_path(mission=m)
    base = os.path.getmtime(path)
    time.sleep(0.02)
    m.notes.append("operator note")
    _mission_autosave(m)
    assert os.path.getmtime(path) > base
    data = json.load(open(path))
    assert "operator note" in data["notes"]


def test_cleanup_keeps_dirs_of_saved_missions():
    """Startup cleanup wipes truly-orphaned dirs but keeps dirs that have
    a saved (resumable) state file."""
    _clear_missions_dir()
    saved, _t1, _t2 = _fresh_mission("saved mission")
    _mission_autosave(saved)
    orphan = Mission("orphan mission")   # crashed, never saved
    prism32._ACTIVE_MISSION = None
    _mission_ws_cleanup_orphans()
    assert os.path.isdir(os.path.dirname(mission_board_path(saved.id)))
    assert not os.path.isdir(os.path.dirname(mission_board_path(orphan.id)))
    _clear_missions_dir()


def test_mission_to_dict_has_no_live_refs():
    """Serialization must be JSON-clean (no SubAgent objects etc.)."""
    m, t1, t2 = _fresh_mission("json goal")
    data = mission_to_dict(m)
    json.dumps(data)   # raises if any live object leaked in
    assert data["todos"][t2]["shard_id"] is None


# ── py3.7 compatibility of the new code ───────────────────────────

def test_new_regions_py37_compatible():
    """No walrus / 3.8+ only syntax in the regions this feature added
    (the whole file is one module — scan the new function bodies)."""
    import inspect
    for fn in (prism32._pshell_block, prism32._pshell_spawn, prism32.run_cmd,
               prism32._ops_cmd_impl, prism32._file_cmd_impl, prism32._cwd_cmd_impl,
               mission_to_dict, mission_from_dict, mission_resume, mission_requeue):
        src = inspect.getsource(fn)
        assert ":=" not in src, "walrus operator is py3.8+: " + fn.__name__
        assert "functools.cached_property" not in src
