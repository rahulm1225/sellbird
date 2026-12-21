"""`sellbird up` / `down`: start what isn't running, never print the token, never
signal a process that isn't provably Sellbird's."""

import pytest

import sellbird.dashboard as dash
import sellbird.up as up
from sellbird.dashboard_instance import DashboardInfo

TOKEN = "secret-token-value"
INFO = DashboardInfo(host="127.0.0.1", port=5555, instance="abc", pid=4321)


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(up.time, "sleep", lambda s: None)
    monkeypatch.setattr(dash, "dashboard_url", lambda host="127.0.0.1", port=5555:
                        f"http://{host}:{port}/#token={TOKEN}")


def _no_kill(*a, **k):
    raise AssertionError("must not signal anything")


def test_up_starts_both_and_copies_link_without_printing_it(monkeypatch, capsys):
    state = {"loop": False, "dash": False}
    spawned, copied = [], []

    def spawn(args, log):
        spawned.append(args[0])
        state["loop" if args[0] == "run" else "dash"] = True
        return 1

    monkeypatch.setattr(up, "loop_running", lambda: 99 if state["loop"] else None)
    monkeypatch.setattr(up, "dashboard_running", lambda: INFO if state["dash"] else None)
    monkeypatch.setattr(up, "port_open", lambda h, p: False)

    assert up.up(copy=lambda t: copied.append(t) or True, spawn=spawn) == 0
    assert spawned == ["run", "dashboard"]
    assert copied == [f"http://127.0.0.1:5555/#token={TOKEN}"]
    out = capsys.readouterr().out
    assert TOKEN not in out
    assert "clipboard" in out


def test_up_starts_nothing_already_running(monkeypatch, capsys):
    monkeypatch.setattr(up, "loop_running", lambda: 99)
    monkeypatch.setattr(up, "dashboard_running", lambda: INFO)
    spawn = lambda *a: pytest.fail("nothing should be started")
    assert up.up(copy=lambda t: True, spawn=spawn) == 0
    assert "already running" in capsys.readouterr().out


def test_up_refuses_a_port_someone_else_holds(monkeypatch, capsys):
    monkeypatch.setattr(up, "loop_running", lambda: 99)
    monkeypatch.setattr(up, "dashboard_running", lambda: None)
    monkeypatch.setattr(up, "port_open", lambda h, p: True)
    copied = []
    assert up.up(copy=lambda t: copied.append(t) or True, spawn=lambda *a: 1) == 1
    assert copied == []


def test_up_without_clipboard_points_to_url_command(monkeypatch, capsys):
    monkeypatch.setattr(up, "loop_running", lambda: 99)
    monkeypatch.setattr(up, "dashboard_running", lambda: INFO)
    assert up.up(copy=lambda t: False, spawn=lambda *a: 1) == 0
    out = capsys.readouterr().out
    assert TOKEN not in out
    assert "sellbird dashboard --url" in out


def test_down_signals_nothing_when_nothing_runs(monkeypatch, capsys):
    monkeypatch.setattr(up, "loop_running", lambda: None)
    monkeypatch.setattr(up, "dashboard_running", lambda: None)
    monkeypatch.setattr(up.os, "kill", _no_kill)
    assert up.down() == 0


def test_down_never_signals_a_loop_without_a_pid(monkeypatch):
    monkeypatch.setattr(up, "loop_running", lambda: 0)
    monkeypatch.setattr(up, "dashboard_running", lambda: None)
    monkeypatch.setattr(up.os, "kill", _no_kill)
    assert up.down() == 0


def test_down_stops_loop_and_dashboard(monkeypatch):
    killed = []
    monkeypatch.setattr(up.os, "kill", lambda pid, sig: killed.append(pid))
    monkeypatch.setattr(up, "loop_running", lambda: None if 99 in killed else 99)
    monkeypatch.setattr(up, "dashboard_running", lambda: INFO)
    monkeypatch.setattr(up.pidfile, "pid_alive", lambda pid: pid not in killed)
    assert up.down() == 0
    assert killed == [99, 4321]


def test_dashboard_running_needs_matching_instance(monkeypatch, tmp_path):
    monkeypatch.setattr(up.dashboard_instance, "read", lambda d: INFO)
    monkeypatch.setattr(up.pidfile, "pid_alive", lambda pid: True)
    monkeypatch.setattr(up, "_instance_at", lambda h, p: "someone-else")
    assert up.dashboard_running(tmp_path) is None
    monkeypatch.setattr(up, "_instance_at", lambda h, p: "abc")
    assert up.dashboard_running(tmp_path) == INFO
