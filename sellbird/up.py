"""`sellbird up` and `sellbird down`: the loop and the dashboard in one command.

`up` starts whichever of the two isn't running yet, in the background, with
their output in data/logs/, then copies the dashboard's unlock link to the
clipboard. The link carries the dashboard token, so it is never printed: it
goes to the clipboard, or nowhere (with a pointer to `sellbird dashboard --url`).

`down` stops what is running: the loop only while it holds the loop lock (so a
stale PID file never signals some other program), and the dashboard only when
the process on its port answers with the instance id that data/dashboard.json
names.
"""

from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

from sellbird import dashboard_instance, pidfile
from sellbird.paths import PROJECT_ROOT

DATA_DIR = PROJECT_ROOT / "data"
LOG_DIR = DATA_DIR / "logs"


def port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def loop_running() -> int | None:
    """The running loop's PID (0 if unknown), or None when no loop holds the lock."""
    if not pidfile.loop_lock_held():
        return None
    return pidfile.read_pid() or 0


def _instance_at(host: str, port: int) -> str | None:
    import httpx
    try:
        r = httpx.get(f"http://{host}:{port}/api/instance", timeout=2)
        return r.json().get("instance") if r.status_code == 200 else None
    except Exception:
        return None


def dashboard_running(data_dir: Path = DATA_DIR) -> dashboard_instance.DashboardInfo | None:
    """The running dashboard's published info, checked against the live server."""
    info = dashboard_instance.read(data_dir)
    if info is None or not pidfile.pid_alive(info.pid):
        return None
    if _instance_at(info.host, info.port) != info.instance:
        return None
    return info


def _spawn(args: list[str], log_name: str) -> int:
    """Start a sellbird subcommand detached from this terminal; its output goes to a log."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log = open(LOG_DIR / log_name, "ab")
    kwargs: dict = {"stdout": log, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL,
                    "cwd": str(PROJECT_ROOT)}
    if os.name == "nt":
        kwargs["creationflags"] = (subprocess.CREATE_NEW_PROCESS_GROUP
                                   | getattr(subprocess, "DETACHED_PROCESS", 0))
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen([sys.executable, "-m", "sellbird", *args], **kwargs)
    finally:
        log.close()
    return proc.pid


def _clipboard_command() -> list[str] | None:
    if sys.platform == "darwin":
        return ["pbcopy"]
    if os.name == "nt":
        return ["clip"]
    for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
        if shutil.which(cmd[0]):
            return cmd
    return None


def copy_to_clipboard(text: str) -> bool:
    cmd = _clipboard_command()
    if cmd is None:
        return False
    try:
        subprocess.run(cmd, input=text.encode("utf-8"), check=True, timeout=5,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def _wait_for(check: Callable[[], object], seconds: float) -> object:
    deadline = time.monotonic() + seconds
    while True:
        result = check()
        if result or time.monotonic() >= deadline:
            return result
        time.sleep(0.25)


def up(host: str = "127.0.0.1", port: int = 5555, *, copy: Callable[[str], bool] = copy_to_clipboard,
       spawn: Callable[[list[str], str], int] = _spawn) -> int:
    """Start the loop and the dashboard if they aren't running, and copy the link."""
    from sellbird.dashboard import dashboard_url

    pid = loop_running()
    if pid is not None:
        print(f"  Sellbird is already running{f' (pid {pid})' if pid else ''}.")
    else:
        spawn(["run"], "sellbird-run.log")
        started = _wait_for(lambda: loop_running() is not None, 15)
        if started:
            print("  Sellbird started. Its log: data/logs/sellbird-run.log")
        else:
            print("  Sellbird didn't start. See data/logs/sellbird-run.log")

    info = dashboard_running()
    if info is not None:
        host, port = info.host, info.port
        print(f"  The dashboard is already running on port {port}.")
    elif port_open(host, port):
        print(f"  Port {port} is taken by something other than a Sellbird dashboard.")
        print("  Try: sellbird up --port 5556")
        return 1
    else:
        spawn(["dashboard", "--host", host, "--port", str(port)], "sellbird-dashboard.log")
        if not _wait_for(lambda: dashboard_running() is not None, 20):
            print("  The dashboard didn't start. See data/logs/sellbird-dashboard.log")
            return 1
        print(f"  Dashboard started on port {port}. Its log: data/logs/sellbird-dashboard.log")

    if copy(dashboard_url(host, port)):
        print("\n  The dashboard link is on your clipboard: paste it into your browser.")
    else:
        print("\n  Couldn't reach the clipboard. Run 'sellbird dashboard --url' for the link.")
    print("  Keep the link private: anyone with it can use your dashboard.")
    print("  Stop both with: sellbird down\n")
    return 0


def _stop(pid: int, gone: Callable[[], bool], what: str) -> None:
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as e:
        print(f"  Couldn't stop {what} (pid {pid}): {e}")
        return
    if _wait_for(gone, 15):
        print(f"  Stopped {what}.")
    else:
        print(f"  Asked {what} (pid {pid}) to stop; it is still finishing up.")


def down() -> int:
    """Stop the loop and the dashboard, whichever are running."""
    pid = loop_running()
    if pid is None:
        print("  Sellbird isn't running.")
    elif not pid:
        print("  Sellbird is running but its PID file is missing; stop it where it was started.")
    else:
        _stop(pid, lambda: loop_running() is None, "Sellbird")

    info = dashboard_running()
    if info is None:
        print("  The dashboard isn't running.")
    else:
        _stop(info.pid, lambda: not pidfile.pid_alive(info.pid), "the dashboard")
    return 0
