"""Session lifecycle management — "sessions run until you stop them".

Covers the redesigned session machinery:
- Lifecycle: active (attached, .live lock + heartbeat) → closed (clean
  exit paths, /stop) / interrupted (process died: stale lock + recent
  last_seen, detected on the next load).
- Reboot survival: pid recycling (a living FOREIGN process holding the
  old pid must read as stale — /proc cmdline verified), backwards
  clock jumps tolerated.
- The managed /resume screen: status icons, ordering (interrupted
  first, then recency), keys (open, stop-with-confirm, delete-with-
  confirm, archive, --archived view, refresh, quit) — and the STARTUP
  picker: Enter (empty input) = new session (the default action),
  [g] quick-resumes the most recent interrupted session.
- /stop REPL command: current session closes gracefully (saved,
  status=closed, lock released) and a NEW session starts in-place;
  agent-usable from execute blocks (main agent only).
- Interrupted resume: full working context (history, cwd, metrics),
  mission link prompt, dead background ops marked uncertain, recovery
  banner.
- No auto-deletion: old sessions stay listed until deleted/archived.
- Agent-prompt accuracy: SYSTEM_PROMPT describes the new lifecycle.
"""
import json
import os
import subprocess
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
                     session_startup_pick, stop_session, _extract_title)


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
    """Shift a session JSON timestamp into the past (negative delta:
    into the FUTURE — the clock-jumped-backwards case)."""
    from datetime import datetime, timedelta
    path = os.path.join(Config.SESSION_DIR, sid + ".json")
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    data[field] = (datetime.now() - timedelta(seconds=delta_seconds)).isoformat()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def _mark_interrupted(sid, age_seconds=600):
    """Craft a persisted interrupted session (what a crash + next-boot
    stale-lock scan leaves behind)."""
    from datetime import datetime, timedelta
    path = os.path.join(Config.SESSION_DIR, sid + ".json")
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    data["status"] = "interrupted"
    data["last_seen"] = (datetime.now()
                         - timedelta(seconds=age_seconds)).isoformat()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    lock = os.path.join(Config.SESSION_DIR, sid + ".live")
    if os.path.exists(lock):
        os.remove(lock)


def _script_picker(monkeypatch, replies):
    """Feed scripted lines to the session picker's input seam."""
    it = iter(replies)
    monkeypatch.setattr(prism32, "_session_picker_input",
                        lambda prompt: next(it))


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
        # keybar (mid-session /resume view): Enter is the default
        # dismiss, stop is a first-class action
        assert "[1-9] open" in text
        assert "[Enter] cancel" in text
        assert "[d] delete" in text and "[s] stop" in text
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


# ── Startup picker: Enter = new session (the default action) ────────

class TestStartupEnterDefault:
    def test_enter_empty_input_starts_new_session(self, sessions_dir,
                                                  monkeypatch):
        """Boot picker: an empty line (Enter) picks a NEW session — no
        explicit choice needed (user request: default to new)."""
        save_session("enter1", HIST, [])
        _script_picker(monkeypatch, [""])
        assert session_startup_pick() is None

    def test_enter_in_midsession_picker_dismisses(self, sessions_dir,
                                                  monkeypatch):
        """Mid-session /resume: Enter dismisses the picker and keeps the
        current session (the same return value as q — nothing loads)."""
        save_session("enter2", HIST, [])
        _script_picker(monkeypatch, [""])
        assert session_manager_ui() is None

    def test_startup_keybar_documents_enter_default(self, sessions_dir):
        save_session("enter3", HIST, [])
        text = "\n".join(strip_ansi(l) for l in
                         render_session_table(list_sessions(), startup=True))
        assert "[Enter] new session" in text
        assert "[s] stop" in text

    def test_midsession_keybar_shows_cancel(self, sessions_dir):
        save_session("enter4", HIST, [])
        text = "\n".join(strip_ansi(l)
                        for l in render_session_table(list_sessions()))
        assert "[Enter] cancel" in text

    def test_startup_picker_shows_enter_keybar_and_g_hint(
            self, sessions_dir, monkeypatch, capsys):
        save_session("enter5", HIST, [])
        _mark_interrupted("enter5", age_seconds=90)
        _script_picker(monkeypatch, ["q"])
        assert session_startup_pick() is None
        out = capsys.readouterr().out
        assert "[Enter] new session" in out
        assert "([g] resume last: netshare cloud build)" in out


# ── Reboot survival: pid recycling, recycled-pid trap, clock jumps ──

class TestRebootSurvival:
    def test_reboot_recycled_pid_marked_interrupted(self, sessions_dir):
        """The reboot trap: the lock's pid is ALIVE after the reboot —
        but it is a DIFFERENT process (the OS recycled the pid). A
        living foreign pid must not pass as the dead prism32 owner:
        the session reads interrupted and survives for a full-context
        resume."""
        sleeper = subprocess.Popen(["sleep", "30"])
        try:
            save_session("rb1", HIST, [])          # was active pre-reboot
            _backdate_json("rb1", "last_seen", 3600)  # recent heartbeat
            _write_lock("rb1", sleeper.pid)        # pid now owned by `sleep`
            assert prism32._pid_alive(sleeper.pid)
            by_id = {s["id"]: s for s in list_sessions()}
            assert by_id["rb1"]["status"] == "interrupted"
            # persisted, and the recycled lock is consumed
            assert load_session("rb1")["status"] == "interrupted"
            assert not os.path.exists(os.path.join(str(sessions_dir),
                                                   "rb1.live"))
        finally:
            sleeper.terminate()
            sleeper.wait()

    def test_pid_is_prism32_cmdline_verification(self, monkeypatch):
        """_pid_is_prism32 verifies the command line, not just liveness."""
        sleeper = subprocess.Popen(["sleep", "30"])
        try:
            assert prism32._pid_alive(sleeper.pid)
            # alive + prism32 cmdline → a real owner
            monkeypatch.setattr(prism32, "_pid_cmdline",
                                lambda pid: "python3 /opt/prism32.py --serve")
            assert prism32._pid_is_prism32(sleeper.pid) is True
            # alive + foreign cmdline → recycled pid, not an owner
            monkeypatch.setattr(prism32, "_pid_cmdline",
                                lambda pid: "/usr/lib/systemd/systemd --user")
            assert prism32._pid_is_prism32(sleeper.pid) is False
            # alive + uninspectable cmdline → liveness fallback
            monkeypatch.setattr(prism32, "_pid_cmdline", lambda pid: "")
            assert prism32._pid_is_prism32(sleeper.pid) is True
            # own pid → prism32 by definition (we ARE the process)
            assert prism32._pid_is_prism32(os.getpid()) is True
        finally:
            sleeper.terminate()
            sleeper.wait()
        # dead pid → never live
        gone = subprocess.Popen(["sleep", "0.05"])
        gone.wait()
        if not prism32._pid_alive(gone.pid):   # skip if instantly recycled
            assert prism32._pid_is_prism32(gone.pid) is False

    def test_lock_is_live_requires_prism32_pid(self, sessions_dir):
        sleeper = subprocess.Popen(["sleep", "30"])
        try:
            _write_lock("rb2", sleeper.pid)
            assert prism32._pid_alive(sleeper.pid)
            # alive-but-foreign pid in the lock → NOT live (rebooted)
            assert prism32._session_lock_is_live("rb2") is False
            # own pid (we are prism32) → live
            _write_lock("rb2", os.getpid())
            assert prism32._session_lock_is_live("rb2") is True
        finally:
            sleeper.terminate()
            sleeper.wait()

    def test_recycled_pid_stays_active_when_cmdline_is_prism32(
            self, sessions_dir, monkeypatch):
        """Only a genuine prism32 cmdline keeps a lock live — the
        resolver must not demote a real remote-owner session."""
        sleeper = subprocess.Popen(["sleep", "30"])
        try:
            save_session("rb3", HIST, [])
            _write_lock("rb3", sleeper.pid)
            monkeypatch.setattr(prism32, "_pid_cmdline",
                                lambda pid: "python3 /opt/prism32.py")
            by_id = {s["id"]: s for s in list_sessions()}
            assert by_id["rb3"]["status"] == "active"
            assert os.path.exists(os.path.join(str(sessions_dir), "rb3.live"))
        finally:
            sleeper.terminate()
            sleeper.wait()

    def test_pid1_style_recycled_lock_is_stale(self, sessions_dir):
        """PID 1 is alive after any reboot and is never prism32 — a
        lock naming it must read as stale (interrupted)."""
        if not os.path.isfile("/proc/1/cmdline"):
            pytest.skip("no /proc/1/cmdline on this platform")
        with open("/proc/1/cmdline", "rb") as f:
            cmd = f.read().decode("utf-8", "replace").replace("\x00", " ")
        if "prism32" in cmd.lower() or not cmd.strip():
            pytest.skip("pid 1 is not inspectable as a foreign process here")
        save_session("rb4", HIST, [])
        _backdate_json("rb4", "last_seen", 600)
        _write_lock("rb4", 1)
        assert prism32._session_lock_is_live("rb4") is False
        by_id = {s["id"]: s for s in list_sessions()}
        assert by_id["rb4"]["status"] == "interrupted"

    def test_backwards_clock_future_last_seen_is_interrupted(self, sessions_dir):
        """Clock jumped BACK over the reboot: last_seen sits in the
        FUTURE — that is 'recent', never closed-stale."""
        save_session("rb5", HIST, [])
        _backdate_json("rb5", "last_seen", -7200)   # 2h in the future
        _write_lock("rb5", 999999)
        by_id = {s["id"]: s for s in list_sessions()}
        assert by_id["rb5"]["status"] == "interrupted"
        assert load_session("rb5")["status"] == "interrupted"

    def test_interrupted_session_survives_reboot_listing_first(
            self, sessions_dir, monkeypatch):
        """End-to-end: after the reboot, the first launch's picker shows
        the previously-active session as ◔ interrupted (it survives)
        and the user resumes it with full context."""
        save_session("rb6", HIST, [])
        _backdate_json("rb6", "last_seen", 1800)
        _write_lock("rb6", 999999)          # dead pid: the crash
        _script_picker(monkeypatch, ["1"])
        data = session_startup_pick()
        assert data is not None and data["id"] == "rb6"
        assert data["history"] == HIST


# ── [g] quick-resume: most recent interrupted session ───────────────

class TestQuickResume:
    def test_g_opens_most_recent_interrupted(self, sessions_dir, monkeypatch):
        save_session("qa", HIST, [])
        _mark_interrupted("qa", age_seconds=7200)   # older crash
        save_session("qb", HIST, [])
        _mark_interrupted("qb", age_seconds=300)    # most recent crash
        _script_picker(monkeypatch, ["g"])
        data = session_startup_pick()
        assert data is not None and data["id"] == "qb"

    def test_g_hint_rendered_only_in_startup_table(self, sessions_dir):
        save_session("qc", HIST, [])
        _mark_interrupted("qc", age_seconds=60)
        sessions = list_sessions()
        startup_text = "\n".join(strip_ansi(l) for l in
                                 render_session_table(
                                     sessions, startup=True,
                                     quick_resume="netshare cloud build"))
        assert "([g] resume last: netshare cloud build)" in startup_text
        mid_text = "\n".join(strip_ansi(l) for l in
                             render_session_table(sessions))
        assert "[g] resume last" not in mid_text

    def test_g_without_interrupted_is_not_a_key(self, sessions_dir,
                                                monkeypatch, capsys):
        save_session("qd", HIST, [], status="closed")
        _script_picker(monkeypatch, ["g", "q"])
        assert session_startup_pick() is None
        # unknown key → the Keys help line, not a crash or a load
        assert "Keys:" in capsys.readouterr().out


# ── [s] stop key: graceful close without deleting ───────────────────

class TestStopKey:
    def test_stop_active_session_closes_keeps_file(self, sessions_dir,
                                                   monkeypatch):
        save_session("st1", HIST, [])
        _write_lock("st1", os.getpid())       # attached (own pid = prism32)
        _script_picker(monkeypatch, ["s 1", "y", "q"])
        session_manager_ui()
        # file KEPT, listed as ○ closed, lock gone
        assert os.path.exists(os.path.join(str(sessions_dir), "st1.json"))
        assert not os.path.exists(os.path.join(str(sessions_dir), "st1.live"))
        assert load_session("st1")["status"] == "closed"
        by_id = {s["id"]: s for s in list_sessions()}
        assert by_id["st1"]["status"] == "closed"

    def test_stop_requires_confirmation(self, sessions_dir, monkeypatch):
        save_session("st2", HIST, [])
        _write_lock("st2", os.getpid())
        _script_picker(monkeypatch, ["s 1", "n", "q"])
        session_manager_ui()
        assert load_session("st2")["status"] == "active"
        assert os.path.exists(os.path.join(str(sessions_dir), "st2.live"))

    def test_bare_s_prompts_for_number(self, sessions_dir, monkeypatch):
        save_session("st3", HIST, [])
        _script_picker(monkeypatch, ["s", "1", "y", "q"])
        session_manager_ui()
        assert load_session("st3")["status"] == "closed"

    def test_stop_interrupted_finalizes_closed(self, sessions_dir,
                                               monkeypatch):
        save_session("st4", HIST, [])
        _mark_interrupted("st4", age_seconds=600)
        _script_picker(monkeypatch, ["s 1", "y", "q"])
        session_manager_ui()
        assert load_session("st4")["status"] == "closed"
        assert os.path.exists(os.path.join(str(sessions_dir), "st4.json"))

    def test_stop_closed_session_stays_closed(self, sessions_dir,
                                              monkeypatch):
        save_session("st5", HIST, [], status="closed")
        _script_picker(monkeypatch, ["s 1", "y", "q"])
        session_manager_ui()
        assert load_session("st5")["status"] == "closed"
        assert os.path.exists(os.path.join(str(sessions_dir), "st5.json"))

    def test_stopped_session_owner_resave_reactivates(self, sessions_dir):
        """Documented behavior: a stop only marks the FILE — a
        still-running owner process re-marks the session active on its
        next save (its save_session defaults to active + re-locks)."""
        save_session("st6", HIST, [])
        _write_lock("st6", os.getpid())
        assert stop_session("st6") is True
        assert load_session("st6")["status"] == "closed"
        assert not os.path.exists(os.path.join(str(sessions_dir), "st6.live"))
        # the owner process's next save:
        save_session("st6", HIST + [{"role": "user", "content": "more"}], [])
        assert load_session("st6")["status"] == "active"
        assert os.path.exists(os.path.join(str(sessions_dir), "st6.live"))


# ── /stop command: REPL + agent (execute block) ──────────────────────

class TestStopCommand:
    def test_stop_current_closes_and_starts_new(self, sessions_dir):
        """The /stop REPL unit: the current session is saved, closed
        (status=closed, lock released, file kept) and the operator
        lands in a NEW session in the same process."""
        prism32._CURRENT_SESSION_ID = "cmd1"
        hist = list(HIST)
        cmdl = [("bash", "ls")]
        msg = prism32.cmd_session_stop_current(hist, cmdl)
        # old session: persisted BEFORE closing, then closed, lock gone
        data = load_session("cmd1")
        assert data["status"] == "closed"
        assert not os.path.exists(os.path.join(str(sessions_dir), "cmd1.live"))
        assert any(m.get("content") == "netshare cloud build"
                   for m in data["history"])
        # new session started in-place: fresh history, no current id
        assert prism32._CURRENT_SESSION_ID is None
        assert [m["role"] for m in hist] == ["system"]
        assert cmdl == []
        assert "New session started" in msg
        assert "cmd1" in msg

    def test_stop_current_with_nothing_running(self, sessions_dir):
        hist = [{"role": "system", "content": "sys"}]
        msg = prism32.cmd_session_stop_current(hist, [])
        assert "No session to stop" in msg

    def test_agent_stop_from_execute_block(self, sessions_dir):
        """The agent may stop its own session on operator request —
        from an execute block, via the agent command router."""
        prism32._CURRENT_SESSION_ID = "ag1"
        save_session("ag1", HIST, [])
        out = prism32._try_plugin_cmd("/stop", history=list(HIST), who="main")
        assert out and "stopped" in out.lower()
        assert load_session("ag1")["status"] == "closed"
        assert prism32._CURRENT_SESSION_ID is None
        assert not os.path.exists(os.path.join(str(sessions_dir), "ag1.live"))

    def test_subagent_cannot_stop_main_session(self, sessions_dir):
        """Subagents/shards must not close the operator's session."""
        prism32._CURRENT_SESSION_ID = "ag2"
        save_session("ag2", HIST, [])
        try:
            out = prism32._try_plugin_cmd("/stop", history=list(HIST),
                                          who="shard_sa_9")
            assert "main-agent only" in out
            assert load_session("ag2")["status"] == "active"
        finally:
            prism32._release_session_lock("ag2")

    def test_stop_routes_when_no_session(self):
        """The agent-command router must answer /stop (never fall
        through to the shell) even with nothing running."""
        out = prism32._try_plugin_cmd("/stop", history=None, who="main")
        assert out is not None and "no session running" in out

    def test_main_wiring_exists(self):
        """The REPL /stop handler and the startup-picker guards are
        wired in main() (source-level pin, like the surface test)."""
        src = os.path.join(os.path.dirname(__file__), "..", "prism32.py")
        with open(src, "r", encoding="utf-8") as f:
            source = f.read()
        assert "cmd_session_stop_current(history, cmd_log)" in source
        assert "session_manager_ui(startup=True)" in source
        # non-tty / --goal / --resume-mission runs skip the picker
        assert "not getattr(args, 'goal', None)" in source
        assert "not getattr(args, 'resume_mission', None)" in source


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
        assert "/resume screen (also shown at startup" in SYSTEM_PROMPT
        assert "FULL working context" in SYSTEM_PROMPT
        assert "Interrupted sessions sort first" in SYSTEM_PROMPT

    def test_system_prompt_documents_enter_default_and_quick_resume(self):
        assert "Enter starts a NEW session" in SYSTEM_PROMPT
        assert "[g] resumes the most recent interrupted one" in SYSTEM_PROMPT

    def test_system_prompt_advertises_stop(self):
        # agent-usable: the agent may stop its own session on request
        assert "/stop — stop the CURRENT session" in SYSTEM_PROMPT
        assert "main agent only" in SYSTEM_PROMPT
        assert "/stop (stop the current session on operator request" \
            in SYSTEM_PROMPT

    def test_help_lists_new_resume_behavior(self):
        help_text = prism32.get_cmd_help()
        assert "Session manager" in help_text
        assert "--archived" in help_text
        assert "/resume" in help_text
        assert "open/stop/delete/archive" in help_text

    def test_help_lists_stop_command(self):
        help_text = prism32.get_cmd_help()
        assert "/stop" in help_text
        assert "Stop the current session" in help_text
        assert "no exit needed" in help_text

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
                      "archive_session", "unarchive_session",
                      "stop_session", "_pid_is_prism32", "_pid_cmdline",
                      "cmd_session_stop_current"):
            assert ("def %s" % name) in source or ("%s =" % name) in source, name
