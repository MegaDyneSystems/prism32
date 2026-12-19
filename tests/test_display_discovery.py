"""Desktop display discovery (remote session 2026-12-18): /fox and
/chrome over SSH on a machine with a live desktop session died with
'no DISPLAY environment variable specified' — the agent had to
hand-discover DISPLAY=:1 and XAUTHORITY=/run/user/1000/xauth_*.
_discover_display_env() probes the standard sockets/paths so
_child_env() and the plugin spawn_env() fill the gaps automatically
(never overriding values the operator already has)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
exec(open(os.path.join(os.path.dirname(__file__), '..', 'prism32.py')).read().split("if __name__")[0])


def test_discover_display_env_finds_desktop(tmp_path):
    # X0 = greeter/leftover, X1 = the desktop session → highest wins
    xdir = tmp_path / "X11-unix"
    xdir.mkdir()
    (xdir / "X0").touch()
    (xdir / "X1").touch()
    rtdir = tmp_path / "run"
    rtdir.mkdir()
    (rtdir / "xauth_abc123").write_text("")
    out = _discover_display_env(environ={}, x_socket_dir=str(xdir),
                               runtime_dir=str(rtdir))
    assert out.get("DISPLAY") == ":1"
    assert out.get("XAUTHORITY", "").endswith("xauth_abc123")


def test_discover_display_env_never_overrides_operator():
    xdir = tmp_path = None  # noqa: F841 — unused, keep names clear
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        xdir = os.path.join(td, "X11-unix")
        os.makedirs(xdir)
        open(os.path.join(xdir, "X0"), "w").close()
        rtdir = os.path.join(td, "run")
        os.makedirs(rtdir)
        open(os.path.join(rtdir, "xauth_zzz"), "w").close()
        out = _discover_display_env(
            environ={"DISPLAY": ":9", "XAUTHORITY": "/custom/xauth"},
            x_socket_dir=xdir, runtime_dir=rtdir)
        assert out == {}, "must not override existing DISPLAY/XAUTHORITY"


def test_discover_display_env_no_sockets_is_noop():
    out = _discover_display_env(environ={},
                                x_socket_dir="/nonexistent-x11-unix",
                                runtime_dir="/nonexistent-run-user")
    assert out == {}


def test_discover_display_env_ignores_non_numeric_sockets(tmp_path):
    xdir = tmp_path / "X11-unix"
    xdir.mkdir()
    (xdir / "X0").touch()
    (xdir / "Xabstract_junk").touch()
    out = _discover_display_env(environ={}, x_socket_dir=str(xdir),
                                runtime_dir=str(tmp_path))
    assert out.get("DISPLAY") == ":0"


def test_child_env_merges_display_and_root_pass(monkeypatch):
    _saved_rp = Config.ROOT_PASS
    try:
        Config.ROOT_PASS = "pw123"
        monkeypatch.setattr(sys.modules[__name__], "_discover_display_env",
                            lambda **k: {"DISPLAY": ":1"})
        env = _child_env()
        assert env is not None
        assert env.get("ROOT_PASS") == "pw123"
        assert env.get("DISPLAY") == ":1"
    finally:
        Config.ROOT_PASS = _saved_rp


def test_child_env_none_when_nothing_to_add(monkeypatch):
    _saved_rp = Config.ROOT_PASS
    try:
        Config.ROOT_PASS = ""
        monkeypatch.setattr(sys.modules[__name__], "_discover_display_env",
                            lambda **k: {})
        assert _child_env() is None
    finally:
        Config.ROOT_PASS = _saved_rp


def test_spawn_env_api_includes_discovery():
    # PluginAPI.spawn_env: full dict (never None) with the discoveries.
    api = PluginAPI("_test_display_plugin")
    env = api.spawn_env()
    assert isinstance(env, dict)
    assert "PATH" in env


if __name__ == '__main__':
    import pytest
    raise SystemExit(pytest.main([__file__]))
