"""Session lifecycle management — "sessions run until you stop them".

Covers the redesigned session machinery:
- Lifecycle: active (attached, .live lock + heartbeat) → closed (clean
  exit paths) / interrupted (process died: stale lock + recent
  last_seen, detected on the next load).
- The managed /resume screen: status icons, ordering (interrupted
  first, then recency), keys (open, delete-with-confirm, archive,
  --archived view, refresh, quit).
- Interrupted resume: full working context (history, cwd, metrics),
  mission link prompt, dead background ops marked uncertain, recovery
  banner.
- No auto-deletion: old sessions stay listed until deleted/archived.
- Agent-prompt accuracy: SYSTEM_PROMPT describes the new lifecycle.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

import prism32
from prism32 import (Config, SYSTEM_PROMPT, strip_ansi,
                     save_session, load_session, list_sessions,
                     delete_session, archive_session, unarchive_session,
                     list_archived_sessions, save_current_session,
                     render_session_table, session_manager_ui,
                     session_startup_pick, _extract_title)


HIST = [
    {"role": "system", "content": "You are Prism32."},
    {"role": "user", "content": "netshare cloud build"},
    {"role": "assistant", "content": "on it"},
]


@pytest.fixture
def sessions_dir(tmp_path, monkeypatch):
    """Isolated sessions dir (+ fresh session id)."""
    d = tmp_path / "sessions"
    d.mkdir()
    monkeypatch.setattr(Config, "SESSION_DIR", str(d))
    saved_id = prism32._CURRENT_SESSION_ID
    prism32._CURRENT_SESSION_ID = None
    yield d
    prism32._CURRENT_SESSION_ID = saved_id


@pytest.fixture
def missions_dir(tmp_path, monkeypatch):
    """Isolated mission state dir (for the session↔mission link)."""
    d = tmp_path / "missions"
    d.mkdir()
    saved = prism32.MISSIONS_DIR
    monkeypatch.setattr(prism32, "MISSIONS_DIR", str(d))
    yield d
    prism32.MISSIONS_DIR = saved


@pytest.fixture
def clean_bg_jobs():
    """Isolated background-op registry (uncertain-op marking)."""
    saved = dict(prism32._BG_JOBS)
    prism32._BG_JOBS.clear()
    yield prism32._BG_JOBS
    prism32._BG_JOBS.clear()
    prism32._BG_JOBS.update(saved)


def _write_lock(sid, pid):
    with open(os.path.join(Config.SESSION_DIR, sid + ".live"), "w") as f:
        f.write("%d\n" % pid)


def _read_lock(sid):
    with open(os.path.join(Config.SESSION_DIR, sid + ".live")) as f:
        return f.read().strip()


def _backdate_json(sid, field, delta_seconds):
    """Shift a session JSON timestamp into the past."""
    from datetime import datetime, timedelta
    path = os.path.join(Config.SESSION_DIR, sid + ".json")
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    data[field] = (datetime.now() - timedelta(seconds=delta_seconds)).isoformat()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


# ── Lifecycle: active / closed / interrupted ────────────────────────

class TestLifecycle:
    def test_active_save_writes_lock_and_heartbeat(self, sessions_dir):
        path = save_session("s1", HIST, [])
        data = json.load(open(path))
        assert data["status"] == "active"
        assert data["last_seen"]
        assert data["attached_pid"] == os.getpid()
        assert os.path.exists(os.path.join(str(sessions_dir), "s1.live"))
        assert _read_lock("s1") == str(os.getpid())

    def test_closed_save_writes_no_lock(self, sessions_dir):
        path = save_session("s2", HIST, [], status="closed")
        assert json.load(open(path))["status"] == "closed"
        assert not os.path.exists(os.path.join(str(sessions_dir), "s2.live"))

    def test_exit_path_closes_session(self, sessions_dir):
        """save_current_session(closing=True) — the /exit, q, EOF unit:
        status flips to closed and the lock is released."""
        prism32._CURRENT_SESSION_ID = "s3"
        save_current_session(HIST, [])          # active save → lock
        assert os.path.exists(os.path.join(str(sessions_dir), "s3.live"))
        save_current_session(HIST, [], closing=True)
        data = load_session("s3")
        assert data["status"] == "closed"
        assert not os.path.exists(os.path.join(str(sessions_dir), "s3.live"))

    def test_stale_lock_plus_recent_last_seen_is_interrupted(self, sessions_dir):
        """Crash detection: dead pid in the lock + recent heartbeat →
        the NEXT startup marks the session interrupted (persisted)."""
        save_session("s4", HIST, [])
        _write_lock("s4", 999999)               # pid nothing owns
        sessions = list_sessions()
        by_id = {s["id"]: s for s in sessions}
        assert by_id["s4"]["status"] == "interrupted"
        # persisted into the JSON, and the lock is consumed
        assert load_session("s4")["status"] == "interrupted"
        assert not os.path.exists(os.path.join(str(sessions_dir), "s4.live"))

    def test_stale_lock_with_old_last_seen_is_closed_stale(self, sessions_dir):
        """A stale lock whose session was last seen long ago is NOT
        interrupted — it demotes to closed-stale."""
        save_session("s5", HIST, [])
        _backdate_json("s5", "last_seen", 3 * 86400)
        _write_lock("s5", 999999)
        by_id = {s["id"]: s for s in list_sessions()}
        assert by_id["s5"]["status"] == "closed"
        assert load_session("s5")["status"] == "closed"

    def test_live_pid_lock_keeps_session_active(self, sessions_dir):
        save_session("s6", HIST, [])
        _write_lock("s6", os.getpid())           # a living process owns it
        by_id = {s["id"]: s for s in list_sessions()}
        assert by_id["s6"]["status"] == "active"
        # lock survives (still attached)
        assert os.path.exists(os.path.join(str(sessions_dir), "s6.live"))

    def test_active_status_without_lock_shows_closed(self, sessions_dir):
        """JSON claiming active with no lock = nothing attached → closed."""
        save_session("s7", HIST, [])
        os.remove(os.path.join(str(sessions_dir), "s7.live"))
        by_id = {s["id"]: s for s in list_sessions()}
        assert by_id["s7"]["status"] == "closed"

    def test_orphaned_lock_without_json_is_removed(self, sessions_dir):
        _write_lock("ghost", 999999)
        _resolve = prism32._resolve_stale_locks
        _resolve()
        assert not os.path.exists(os.path.join(str(sessions_dir), "ghost.live"))

    def test_old_format_session_without_status_is_closed(self, sessions_dir):
        """Pre-lifecycle files (no status/last_seen fields) read as closed,
        aged by their timestamp — still listed, never dropped."""
        legacy = {
            "id": "old1", "title": "legacy session",
            "timestamp": "2026-01-01T00:00:00",
            "stats": {"messages": 5, "commands": 2},
            "history": HIST, "cmd_log": [],
        }
        with open(os.path.join(str(sessions_dir), "old1.json"), "w") as f:
            json.dump(legacy, f)
        by_id = {s["id"]: s for s in list_sessions()}
        assert by_id["old1"]["status"] == "closed"
        assert by_id["old1"]["last_seen"] == "2026-01-01T00:00:00"

    def test_no_auto_deletion_old_sessions_still_listed(self, sessions_dir):
        """Sessions run until you STOP them: even a month-old closed
        session stays listed until the user deletes/archives it."""
        for i, days in enumerate((1, 10, 40), 1):
            sid = "old_%d" % i
            save_session(sid, HIST, [])
            _backdate_json(sid, "last_seen", days * 86400)
        ids = {s["id"] for s in list_sessions()}
        assert {"old_1", "old_2", "old_3"} <= ids

    def test_clear_closes_saved_session_quietly(self, sessions_dir):
        """The /clear lifecycle: the old session is closed (not left
        active-stale) and its lock dropped."""
        save_session("s8", HIST, [])
        prism32._close_session_quietly("s8")
        assert load_session("s8")["status"] == "closed"
        assert not os.path.exists(os.path.join(str(sessions_dir), "s8.live"))

    def test_delete_removes_json_and_lock(self, sessions_dir):
        save_session("s9", HIST, [])
        assert delete_session("s9") is True
        assert not os.path.exists(os.path.join(str(sessions_dir), "s9.json"))
        assert not os.path.exists(os.path.join(str(sessions_dir), "s9.live"))
        assert delete_session("s9") is False


# ── Picker rendering ───────────────────────────────────────────────

class TestPickerRendering:
    def _make_sessions(self, sessions_dir):
        # closed old, active now (live pid), interrupted recent
        save_session("closed_old", HIST, [], status="closed")
        _backdate_json("closed_old", "last_seen", 5 * 86400)
        save_session("closed_new", HIST, [], status="closed")
        _backdate_json("closed_new", "last_seen", 2 * 86400)
        save_session("live_one", HIST, [])
        _write_lock("live_one", os.getpid())
        save_session("crashed", HIST, [])
        _backdate_json("crashed", "last_seen", 3 * 3600)
        _write_lock("crashed", 999999)
        return list_sessions()

    def test_ordering_interrupted_first_then_recency(self, sessions_dir):
        sessions = self._make_sessions(sessions_dir)
        statuses = [s["status"] for s in sessions]
        # interrupted surfaces first …
        assert statuses[0] == "interrupted"
        # … then the rest newest-first
        assert statuses[1:] == ["active", "closed", "closed"]
        assert sessions[2]["id"] == "closed_new"
        assert sessions[3]["id"] == "closed_old"

    def test_render_shows_icons_columns_and_keys(self, sessions_dir):
        sessions = self._make_sessions(sessions_dir)
        text = "\n".join(strip_ansi(l) for l in render_session_table(sessions))
        assert "Sessions (interrupted first, then newest)" in text
        assert "●" in text and "◔" in text and "○" in text
        assert "interrupted" in text and "active" in text and "closed" in text
        # columns: message count, topic title, age
        assert "3 msg" in text
        assert "netshare cloud build" in text
        assert "3h ago" in text and "5d ago" in text
        # keybar
        assert "[1-9] open" in text
        assert "[n] new" in text and "[d] delete" in text
        assert "[a] archive" in text and "[r] refresh" in text and "[q] quit" in text
        # box drawing
        assert "┌" in text and "└" in text

    def test_render_archived_view_swaps_keybar(self, sessions_dir):
        text = "\n".join(strip_ansi(l)
                         for l in render_session_table([], archived=True))
        assert "[u] unarchive" in text
        assert "[a] archive" not in text

    def test_title_derived_from_first_user_message(self, sessions_dir):
        hist = [
            {"role": "system", "content": "sys prompt"},
            {"role": "user", "content": "RGB lights controller build"},
            {"role": "assistant", "content": "ok"},
        ]
        assert _extract_title(hist) == "RGB lights controller build"
        path = save_session("t1", hist, [])
        assert json.load(open(path))["title"] == "RGB lights controller build"
        by_id = {s["id"]: s for s in list_sessions()}
        assert by_id["t1"]["title"] == "RGB lights controller build"

    def test_age_formatting(self):
        fmt = prism32._format_session_age
        from datetime import datetime, timedelta
        now = datetime.now()
        assert fmt((now - timedelta(seconds=30)).isoformat()) == "30s ago"
        assert fmt((now - timedelta(minutes=2)).isoformat()) == "2m ago"
        assert fmt((now - timedelta(hours=3)).isoformat()) == "3h ago"
        assert fmt((now - timedelta(days=2)).isoformat()) == "2d ago"
        assert fmt((now - timedelta(days=45)).isoformat()) == \
            (now - timedelta(days=45)).strftime("%Y-%m-%d")
        assert fmt("") == "?"


# ── Picker keys ─────────────────────────────────────────────────────

class TestPickerKeys:
    def _script(self, monkeypatch, replies):
        it = iter(replies)
        monkeypatch.setattr(prism32, "_session_picker_input",
                            lambda prompt: next(it))

    def test_open_by_number_returns_full_data(self, sessions_dir, monkeypatch):
        save_session("pickme", HIST, [])
        self._script(monkeypatch, ["1"])
        data = session_manager_ui()
        assert data is not None and data["id"] == "pickme"
        assert data["history"] == HIST

    def test_quit_returns_none(self, sessions_dir, monkeypatch):
        save_session("q1", HIST, [])
        self._script(monkeypatch, ["q"])
        assert session_manager_ui() is None

    def test_new_key_returns_none(self, sessions_dir, monkeypatch):
        save_session("n1", HIST, [])
        self._script(monkeypatch, ["n"])
        assert session_manager_ui() is None

    def test_eof_returns_none(self, sessions_dir, monkeypatch):
        save_session("e1", HIST, [])
        def _eof(prompt):
            raise EOFError()
        monkeypatch.setattr(prism32, "_session_picker_input", _eof)
        assert session_manager_ui() is None

    def test_delete_with_confirm_removes_file(self, sessions_dir, monkeypatch):
        save_session("del1", HIST, [])
        self._script(monkeypatch, ["d 1", "y", "q"])
        session_manager_ui()
        assert not os.path.exists(os.path.join(str(sessions_dir), "del1.json"))

    def test_delete_declined_keeps_file(self, sessions_dir, monkeypatch):
        save_session("del2", HIST, [])
        self._script(monkeypatch, ["d 1", "n", "q"])
        session_manager_ui()
        assert os.path.exists(os.path.join(str(sessions_dir), "del2.json"))

    def test_bare_delete_key_prompts_for_number(self, sessions_dir, monkeypatch):
        save_session("del3", HIST, [])
        self._script(monkeypatch, ["d", "1", "y", "q"])
        session_manager_ui()
        assert not os.path.exists(os.path.join(str(sessions_dir), "del3.json"))

    def test_archive_moves_and_hides(self, sessions_dir, monkeypatch):
        save_session("arch1", HIST, [])
        self._script(monkeypatch, ["a 1", "q"])
        session_manager_ui()
        arch = os.path.join(str(sessions_dir), "archive", "arch1.json")
        assert os.path.exists(arch)
        assert not os.path.exists(os.path.join(str(sessions_dir), "arch1.json"))
        # hidden from the default list …
        assert "arch1" not in {s["id"] for s in list_sessions()}
        # … visible in the archived view …
        assert "arch1" in {s["id"] for s in list_archived_sessions()}
        # … and still deletable from there.
        assert delete_session("arch1") is False  # not in the live dir

    def test_archived_view_shows_and_unarchives(self, sessions_dir, monkeypatch):
        save_session("arch2", HIST, [])
        archive_session("arch2")
        assert "arch2" in {s["id"] for s in list_archived_sessions()}
        self._script(monkeypatch, ["u 1", "q"])
        session_manager_ui(archived=True)
        assert "arch2" in {s["id"] for s in list_sessions()}
        assert "arch2" not in {s["id"] for s in list_archived_sessions()}

    def test_opening_from_archived_view_unarchives(self, sessions_dir, monkeypatch):
        save_session("arch3", HIST, [])
        archive_session("arch3")
        self._script(monkeypatch, ["1"])
        data = session_manager_ui(archived=True)
        assert data["id"] == "arch3"
        assert "arch3" in {s["id"] for s in list_sessions()}

    def test_refresh_relists(self, sessions_dir, monkeypatch, capsys):
        save_session("ref1", HIST, [])
        # r (refresh) then open 1 — the refresh must not lose the list
        self._script(monkeypatch, ["r", "1"])
        data = session_manager_ui()
        assert data["id"] == "ref1"

    def test_startup_pick_no_sessions_returns_none(self, sessions_dir, monkeypatch):
        assert session_startup_pick() is None

    def test_startup_pick_returns_choice(self, sessions_dir, monkeypatch):
        save_session("boot1", HIST, [])
        self._script(monkeypatch, ["1"])
        data = session_startup_pick()
        assert data["id"] == "boot1"


# ── Interrupted resume: full-context recovery ──────────────────────

class TestInterruptedResume:
    def _interrupted_session(self, sessions_dir, **extra):
        save_session("int1", HIST, [])
        data = load_session("int1")
        data["status"] = "interrupted"
        data.update(extra)
        path = os.path.join(str(sessions_dir), "int1.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        return data

    def test_recovery_banner_lists_restored_context(self, sessions_dir, capsys):
        data = self._interrupted_session(
            sessions_dir, cwd=os.getcwd(), turn_metrics=[{"tokens": 5}])
        prism32._session_apply_recovery(data)
        out = capsys.readouterr().out
        assert "RECOVERING FROM INTERRUPTION" in out
        assert "Conversation restored: 2 messages" in out
        assert "Working directory" in out
        assert "Token speed metrics restored" in out

    def test_recovery_flips_status_active_and_writes_lock(self, sessions_dir):
        data = self._interrupted_session(sessions_dir)
        prism32._session_apply_recovery(data)
        assert load_session("int1")["status"] == "active"
        assert os.path.exists(os.path.join(str(sessions_dir), "int1.live"))

    def test_non_interrupted_session_gets_no_banner(self, sessions_dir, capsys):
        save_session("plain1", HIST, [])
        data = load_session("plain1")
        assert prism32._session_apply_recovery(data) is False
        assert "RECOVERING" not in capsys.readouterr().out
        # but it still re-attaches
        assert load_session("plain1")["status"] == "active"

    def test_mission_link_prompted_on_recovery(self, sessions_dir, missions_dir,
                                               capsys):
        mission = {"id": "m1", "goal": "fix the RGB strip",
                   "state": "active", "root_id": "root",
                   "todos": {"root": {"id": "root", "label": "fix",
                                     "state": "done", "parent": None,
                                     "children": ["t1"], "result": "",
                                     "attempts": 0, "uncertain": False,
                                     "shard_id": None}},
                   "session_stem": "int1"}
        with open(os.path.join(str(missions_dir), "int1.json"), "w") as f:
            json.dump(mission, f)
        data = self._interrupted_session(sessions_dir)
        prism32._session_apply_recovery(data)
        out = capsys.readouterr().out
        assert "mission 'fix the RGB strip' has uncertain steps" in out
        assert "/mission resume" in out

    def test_no_mission_file_no_mission_line(self, sessions_dir, missions_dir,
                                             capsys):
        data = self._interrupted_session(sessions_dir)
        prism32._session_apply_recovery(data)
        assert "/mission resume" not in capsys.readouterr().out

    def test_dead_bg_ops_marked_uncertain(self, sessions_dir, missions_dir,
                                          clean_bg_jobs, capsys):
        data = self._interrupted_session(
            sessions_dir,
            bg_ops=[{"id": "bg_7", "cmd": "make flash"},
                    {"id": "bg_8", "cmd": "dd if=fw.bin of=/dev/sda"}])
        prism32._session_apply_recovery(data)
        out = capsys.readouterr().out
        assert "2 background op(s) died with the process" in out
        assert "make flash" in out
        # re-registered as uncertain ops, visible in /ops list
        assert "bg_7" in prism32._BG_JOBS
        assert prism32._BG_JOBS["bg_7"].op_state() == "uncertain"
        listing = prism32._ops_cmd_impl("list")
        assert "bg_7" in listing and "uncertain" in listing
        assert "UNCERTAIN EFFECT" in (prism32._BG_JOBS["bg_7"].result or "")

    def test_bg_ops_snapshot_saved_into_session(self, sessions_dir, clean_bg_jobs):
        job = prism32.BackgroundJob("long build")
        with prism32._bg_lock:
            prism32._BG_JOBS[job.id] = job
        try:
            path = save_session("bgtest", HIST, [])
            data = json.load(open(path))
            assert any("long build" in (o.get("cmd") or "")
                       for o in data["bg_ops"])
        finally:
            prism32._BG_JOBS.pop(job.id, None)

    def test_load_path_restores_cwd_and_metrics(self, sessions_dir, monkeypatch,
                                                tmp_path):
        workdir = tmp_path / "work"
        workdir.mkdir()
        hist = HIST + [{"role": "user", "content": "more"}]
        old_id = prism32._CURRENT_SESSION_ID
        prism32._CURRENT_SESSION_ID = "cwdtest"
        old_metrics = list(prism32._TURN_METRICS_LOG)
        orig_cwd = os.getcwd()
        try:
            save_session("cwdtest", hist, [])
        finally:
            prism32._CURRENT_SESSION_ID = old_id
        # fake a saved cwd + metrics by rewriting the file
        path = os.path.join(str(sessions_dir), "cwdtest.json")
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        data["cwd"] = str(workdir)
        data["turn_metrics"] = [{"tokens": 12}]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        prism32._TURN_METRICS_LOG.clear()
        try:
            history, cmd_log = prism32.cmd_session_load("cwdtest")
            assert history == hist
            assert os.getcwd() == str(workdir)
            assert prism32._TURN_METRICS_LOG == [{"tokens": 12}]
        finally:
            prism32._TURN_METRICS_LOG[:] = old_metrics
            os.chdir(orig_cwd)

    def test_resume_via_picker_applies_recovery(self, sessions_dir, missions_dir,
                                                monkeypatch, capsys):
        """End to end: pick an interrupted session by number → the
        recovery banner prints (main() wires _session_apply_recovery
        after the picker returns; this pins the load+recovery pair)."""
        data = self._interrupted_session(sessions_dir, bg_ops=[
            {"id": "bg_1", "cmd": "make flash"}])
        it = iter(["1"])
        monkeypatch.setattr(prism32, "_session_picker_input",
                            lambda prompt: next(it))
        picked = session_manager_ui()
        assert picked["id"] == "int1"
        prism32._restore_session_state(picked)
        prism32._session_apply_recovery(picked)
        out = capsys.readouterr().out
        assert "RECOVERING FROM INTERRUPTION" in out
        assert "make flash" in out


# ── Agent-prompt and /help accuracy ────────────────────────────────

class TestPromptAndHelpAccuracy:
    def test_system_prompt_describes_lifecycle(self):
        assert "SESSION PERSISTENCE" in SYSTEM_PROMPT
        assert "run until the operator stops them" in SYSTEM_PROMPT
        assert "active" in SYSTEM_PROMPT and "interrupted" in SYSTEM_PROMPT \
            and "closed" in SYSTEM_PROMPT
        assert "/mission resume" in SYSTEM_PROMPT
        assert "/ops list" in SYSTEM_PROMPT

    def test_system_prompt_rule_10_updated(self):
        assert "Sessions auto-save and run until the operator stops them" \
            in SYSTEM_PROMPT
        # the old bare claim is gone
        assert "10. Sessions auto-save. You" not in SYSTEM_PROMPT

    def test_system_prompt_resume_claims(self):
        assert "/resume screen (also shown at startup)" in SYSTEM_PROMPT
        assert "FULL working context" in SYSTEM_PROMPT
        assert "Interrupted sessions sort first" in SYSTEM_PROMPT

    def test_help_lists_new_resume_behavior(self):
        help_text = prism32.get_cmd_help()
        assert "Session manager" in help_text
        assert "--archived" in help_text
        assert "/resume" in help_text

    def test_no_stale_resume_claims_in_help(self):
        help_text = prism32.get_cmd_help()
        assert "Interactive session browser" not in help_text


# ── Python 3.7 compatibility ────────────────────────────────────────

class TestPy37Compliance:
    def test_module_parses_as_py37(self):
        """The whole file must stay py3.7-parseable (no walrus, no
        3.8+ syntax) — low-end targets run 3.7 builds."""
        import ast
        src = os.path.join(os.path.dirname(__file__), "..", "prism32.py")
        with open(src, "r", encoding="utf-8") as f:
            source = f.read()
        ast.parse(source, feature_version=(3, 7))

    def test_session_manager_surface_exists(self):
        """The session-lifecycle machinery is present by name (the ast
        check above guards whole-file 3.7 syntax)."""
        src = os.path.join(os.path.dirname(__file__), "..", "prism32.py")
        with open(src, "r", encoding="utf-8") as f:
            source = f.read()
        for name in ("SESSION_STATUS_INTERRUPTED", "_resolve_stale_locks",
                     "render_session_table", "session_manager_ui",
                     "session_startup_pick", "_session_apply_recovery",
                     "archive_session", "unarchive_session"):
            assert ("def %s" % name) in source or ("%s =" % name) in source, name
