#!/usr/bin/env python3
"""Start and stop this checkout's complete local beta, without account services."""
import argparse
from collections import deque
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from common import os_compat  # noqa: E402 - needs ROOT on sys.path

RUNTIME = ROOT / "reports" / "morrow"
START_TIMEOUT = 60
STOP_TIMEOUT = 10


class LauncherError(Exception):
    pass


def state_path():
    return RUNTIME / "launcher.json"


@contextmanager
def locked():
    RUNTIME.mkdir(parents=True, exist_ok=True)
    with (RUNTIME / "launcher.lock").open("a") as handle:
        os_compat.lock(handle)
        yield


def process_started(pid):
    if os_compat.WINDOWS:
        return os_compat.process_started(pid)
    result = subprocess.run(
        ["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True
    )
    if result.returncode and result.stderr.strip():
        raise LauncherError(result.stderr.strip())
    return result.stdout.strip()


def owned_process(state):
    if not state or state.get("root") != str(ROOT):
        return False
    pid = state.get("pid")
    if type(pid) is not int or pid <= 1 or not state.get("started"):
        return False
    for member, started in ((pid, state["started"]), (state.get("server_pid"), state.get("server_started"))):
        if type(member) is not int or member <= 1 or not started:
            continue
        try:
            if in_group(member, pid, leader_started=state["started"]) and process_started(member) == started:
                return True
        except ProcessLookupError:
            pass
    return False


def _created(pid):
    """A Windows process's creation time as a number, None when it is gone or cannot be read."""
    try:
        return int(process_started(pid) or 0) or None
    except (OSError, ValueError):
        return None


def in_group(member, group, parents=None, leader_started=None):
    """Whether member is in the process group the launcher started; ProcessLookupError when it is gone.

    Windows has no process groups to ask, so the parent chain stands in: each live parent
    must be older than its child, otherwise its PID was reused and the real parent is gone.
    A child whose real parent is gone belongs to the group when that parent was its leader,
    which keeps the server owned after node has exited, as the POSIX group does. A live
    leader counts only while it is the process started at leader_started, when that is known.
    """
    if not os_compat.WINDOWS:
        return os.getpgid(member) == group
    parents = os_compat.process_parents() if parents is None else parents
    created = _created(member) if member in parents else None
    if created is None:
        raise ProcessLookupError(member)
    seen = set()
    while member not in seen:
        if member == group:
            return not leader_started or str(created) == leader_started
        seen.add(member)
        parent = parents.get(member)
        parent_created = _created(parent) if parent in parents else None
        if parent_created is None or parent_created > created:
            return parent == group
        member, created = parent, parent_created
    return False


def windows_group(pid, leader_started):
    """The live processes of the group: its leader while it is the process we started, and its descendants."""
    parents = os_compat.process_parents()
    members = [member for member in parents if member not in (0, pid) and _member(member, pid, parents, leader_started)]
    if pid in parents and leader_started and process_started(pid) == leader_started:
        members.append(pid)
    return members


def _member(member, group, parents, leader_started):
    try:
        return in_group(member, group, parents, leader_started)
    except ProcessLookupError:
        return False


def load_state():
    try:
        state = json.loads(state_path().read_text())
    except FileNotFoundError:
        return None
    except ValueError as error:
        raise LauncherError(f"Cannot read launcher state: {state_path()}") from error
    if not isinstance(state, dict) or type(state.get("port")) is not int or not 1 <= state["port"] <= 65535:
        raise LauncherError(f"Invalid launcher state: {state_path()}")
    return state


def write_state(state):
    pending = RUNTIME / "launcher.tmp"
    with pending.open("w") as handle:
        os_compat.chmod(pending, 0o600)
        json.dump(state, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os_compat.replace(pending, state_path())


def port_in_use(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except ConnectionRefusedError:
        return False


def beta_ready(port):
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/api/session", timeout=1) as response:
            data = json.load(response)
        return data.get("mode") == "local" and data.get("legacy_access") is True and data.get("user") is None
    except (OSError, ValueError, AttributeError, urllib.error.URLError):
        return False


def listener_pids(port):
    if os_compat.WINDOWS:
        return os_compat.tcp_listeners(port)
    result = subprocess.run(
        ["lsof", "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"],
        capture_output=True, text=True,
    )
    return [int(pid) for pid in result.stdout.split()]


def describe_listener(port):
    """(pid, command) of the process listening on the port, or None when nothing can be told."""
    try:
        for pid in listener_pids(port):
            if os_compat.WINDOWS:
                return pid, os_compat.process_names().get(pid, "")
            result = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True)
            return pid, " ".join(result.stdout.split())[:120]
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return None


def listener_hint(port):
    """How to free a port morrow did not claim, naming the process so the person is not guessing."""
    holder = describe_listener(port)
    if holder is None:
        return ""
    pid, command = holder
    what = f"PID {pid} ({command})" if command else f"PID {pid}"
    kill = f"taskkill /PID {pid}" if os_compat.WINDOWS else f"kill {pid}"
    return f"It belongs to {what}, which morrow did not start, so morrow stop will not touch it. Stop it with: {kill}"


def foreign_morrow_root(port):
    """The checkout whose dashboard server holds the port, when it is not this one."""
    if os_compat.WINDOWS:
        return None  # Windows keeps other users' command lines private; the generic port message applies.
    for pid in listener_pids(port):
        result = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True)
        for argument in result.stdout.split():
            if argument.endswith("froned-dashbord/server.py"):
                root = Path(argument).parent.parent
                if root != ROOT:
                    return root
    return None


def listener_owned(port, group):
    """A racing server must not satisfy our readiness check."""
    pids = listener_pids(port)
    if not pids:
        return False
    try:
        return all(in_group(int(pid), group) for pid in pids)
    except (ProcessLookupError, ValueError):
        return False


def group_alive(pid):
    try:
        os.killpg(pid, 0)
        return True
    except ProcessLookupError:
        return False


def stop_group(pid):
    # This is called only for a verified group or a child we just started.
    if os_compat.WINDOWS:
        stop_windows_group(pid)
        return
    for sig, timeout in ((signal.SIGINT, STOP_TIMEOUT), (signal.SIGTERM, 5), (signal.SIGKILL, 2)):
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass
            if not group_alive(pid):
                return
            time.sleep(0.1)
    raise LauncherError(f"Process group {pid} did not stop. See {RUNTIME / 'dashboard.log'}.")


def stop_windows_group(pid):
    """Ctrl+Break first (the dashboard closes its runs as on SIGINT), then end what is left."""
    leader = process_started(pid)
    members = windows_group(pid, leader)
    if any(os_compat.send_ctrl_break(pid, via=member) for member in members):
        if wait_windows_group(pid, leader, STOP_TIMEOUT):
            return
    for member in windows_group(pid, leader):
        try:
            os_compat.terminate(member)
        except ProcessLookupError:
            pass
    if not wait_windows_group(pid, leader, 2):
        raise LauncherError(f"Process group {pid} did not stop. See {RUNTIME / 'dashboard.log'}.")


def wait_windows_group(pid, leader, timeout):
    deadline = time.monotonic() + timeout
    while windows_group(pid, leader):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def check_dependencies():
    if not shutil.which("node") or not shutil.which("npm"):
        raise LauncherError("Install Node.js 22.19 or newer, then run morrow start again.")
    version = subprocess.run(["node", "--version"], capture_output=True, text=True, check=True)
    try:
        supported = tuple(int(part) for part in version.stdout.strip().lstrip("v").split(".")[:2]) >= (22, 19)
    except ValueError:
        supported = False
    if not supported:
        raise LauncherError("Morrow needs Node.js 22.19 or newer.")
    if not os_compat.WINDOWS and not shutil.which("lsof"):
        raise LauncherError("Install lsof so Morrow can verify which server it starts.")
    frontend = ROOT / "froned-dashbord"
    if not (frontend / "package.json").exists():
        raise LauncherError("Dashboard files are missing. Run git submodule update --init --recursive.")
    if not (frontend / "node_modules" / ".bin" / "esbuild").exists():
        print("Installing dashboard dependencies…", flush=True)
        subprocess.run([shutil.which("npm"), "ci"], cwd=frontend, check=True)


def start(port):
    state = load_state()
    if owned_process(state):
        if state["port"] != port:
            raise LauncherError(f"Morrow is already using port {state['port']}. Run morrow stop first.")
        if not listener_owned(port, state["pid"]) or not beta_ready(port):
            raise LauncherError("Morrow is running but is not ready. Check morrow logs, then morrow restart.")
        print(f"Morrow beta is already running: http://127.0.0.1:{port}")
        return
    if port_in_use(port):
        other = foreign_morrow_root(port)
        if other is not None:
            raise LauncherError(
                f"Port {port} is held by Morrow from another checkout: {other}\n"
                f"Stop it there (morrow stop in that checkout, or kill its server), then run morrow start again."
            )
        hint = listener_hint(port)
        raise LauncherError(
            f"Port {port} is used by another server. {hint + ' Or' if hint else 'Stop that server, or'} use morrow start --port 8116."
        )
    check_dependencies()
    env = os.environ.copy()
    env.update(MORROW_MODE="beta", DASHBOARD_PYTHON=sys.executable, PYTHONUNBUFFERED="1")
    log_path = RUNTIME / "dashboard.log"
    print("Starting Morrow beta · building the dashboard and starting local tools…", flush=True)
    # Windows: a hidden console of its own, so closing this terminal does not stop it.
    detached = {"creationflags": os_compat.CREATE_NO_WINDOW} if os_compat.WINDOWS else {}
    with log_path.open("w") as log:
        process = os_compat.popen_group(
            ["node", "scripts/start.mjs", "--mode", "beta", "--port", str(port)],
            cwd=ROOT / "froned-dashbord", env=env, stdin=subprocess.DEVNULL,
            stdout=log, stderr=subprocess.STDOUT, **detached,
        )
    try:
        started = process_started(process.pid)
        if not started:
            raise LauncherError(f"Morrow exited during startup. See {log_path}.")
        state = {"pid": process.pid, "started": started, "root": str(ROOT), "port": port, "mode": "beta"}
        write_state(state)
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise LauncherError(f"Morrow could not start (exit {process.returncode}). See {log_path}.")
            if beta_ready(port) and listener_owned(port, process.pid):
                # Keep ownership verifiable even if the Node parent later dies.
                server_pids = listener_pids(port)
                if not server_pids:
                    continue
                server_started = process_started(server_pids[0])
                if not server_started:
                    continue
                state.update(server_pid=server_pids[0], server_started=server_started)
                write_state(state)
                print(f"Morrow beta is ready: http://127.0.0.1:{port}\nStop: morrow stop · Logs: morrow logs")
                return
            time.sleep(0.25)
        raise LauncherError(f"Morrow did not become ready within {START_TIMEOUT}s. See {log_path}.")
    except BaseException:
        stop_group(process.pid)
        state_path().unlink(missing_ok=True)
        raise


def stop():
    state = load_state()
    if not owned_process(state):
        state_path().unlink(missing_ok=True)
        print("Morrow beta is stopped.")
        port = state.get("port") if isinstance(state, dict) else None
        hint = listener_hint(port or 8100) if port_in_use(port or 8100) else ""
        if hint:
            print(f"Port {port or 8100} is still in use. {hint}")
        return
    print("Stopping Morrow beta and its local tasks…", flush=True)
    stop_group(state["pid"])
    state_path().unlink(missing_ok=True)
    print("Morrow beta is stopped.")


def status():
    state = load_state()
    if not owned_process(state):
        print("Morrow beta is stopped. Start it with: morrow start")
        return 0
    if not listener_owned(state["port"], state["pid"]) or not beta_ready(state["port"]):
        print("Morrow is running but is not ready. Check: morrow logs")
        return 1
    print(f"Morrow beta is running: http://127.0.0.1:{state['port']}\nCheckout: {ROOT}")
    return 0


def other_checkout(path):
    path = Path(path)
    if path.name == "morrow" and path.parent.name == "scripts" and path.parent.parent != ROOT:
        return path.parent.parent
    return None


def install():
    if os_compat.WINDOWS:
        install_windows()
        return
    target = Path.home() / ".local" / "bin" / "morrow"
    source = ROOT / "scripts" / "morrow"
    if target.exists() or target.is_symlink():
        current = target.resolve()
        if current != source:
            previous = other_checkout(current) if target.is_symlink() else None
            if previous is None:
                raise LauncherError(f"{target} already points elsewhere; it has not been changed.")
            # A link into another checkout (an old worktree, a moved clone) keeps
            # `morrow start` running stale code. This checkout takes the command over.
            target.unlink()
            target.symlink_to(source)
            print(f"{target} pointed at the other checkout {previous}; it now runs this checkout.")
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(source)
    print(f"Installed {target}\nStart Morrow beta with: morrow start")
    if str(target.parent) not in os.environ.get("PATH", "").split(os.pathsep):
        print('Add this to your shell profile: export PATH="$HOME/.local/bin:$PATH"')


def windows_shim(source):
    # cmd expands %NAME% even inside quotes; %% keeps a literal percent sign in the path.
    return '@echo off\r\n"%s" %%*\r\n' % str(source).replace("%", "%%")


def install_windows():
    """%USERPROFILE%\\.local\\bin\\morrow.cmd, which runs this checkout's scripts\\morrow.cmd."""
    target = Path.home() / ".local" / "bin" / "morrow.cmd"
    source = ROOT / "scripts" / "morrow.cmd"
    shim = windows_shim(source)
    if target.exists():
        current = target.read_bytes().decode(errors="replace")
        if current != shim:
            previous = re.fullmatch(r'@echo off\r?\n"(.+)\\scripts\\morrow\.cmd" %\*\r?\n', current)
            if previous is None:
                raise LauncherError(f"{target} already exists and runs something else; it has not been changed.")
            target.write_text(shim, newline="")
            print(f"{target} pointed at the other checkout {previous.group(1).replace('%%', '%')}; it now runs this checkout.")
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(shim, newline="")
    print(f"Installed {target}\nStart Morrow beta with: morrow start")
    if str(target.parent).lower() not in (part.lower() for part in os.environ.get("PATH", "").split(os.pathsep)):
        print(f"Add {target.parent} to your user PATH, then open a new terminal.")


def follow_log(log_path, lines=40):
    """tail -n 40 -f for Windows, which has no tail: the last lines, then what is appended, until Ctrl+C."""
    with log_path.open("rb") as stream:
        sys.stdout.write(b"".join(deque(stream, maxlen=lines)).decode(errors="replace"))
        sys.stdout.flush()
        while True:
            chunk = stream.read()
            if chunk:
                sys.stdout.write(chunk.decode(errors="replace"))
                sys.stdout.flush()
            else:
                time.sleep(0.5)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run the complete local Morrow beta.")
    parser.add_argument("command", nargs="?", default="start", choices=("start", "stop", "restart", "status", "logs", "install"))
    parser.add_argument("mode", nargs="?", choices=("beta",), help="The launcher always uses beta mode.")
    parser.add_argument("--port", type=int, help="Local port for start/restart (default: 8100).")
    args = parser.parse_args(argv)
    if args.port is not None and (args.command not in ("start", "restart") or not 1 <= args.port <= 65535):
        parser.error("--port must be 1–65535 and is only available with start or restart.")
    try:
        if args.command == "install":
            install()
        elif args.command == "logs":
            log_path = RUNTIME / "dashboard.log"
            if not log_path.exists():
                raise LauncherError("No startup log yet. Run morrow start first.")
            if os_compat.WINDOWS:
                return follow_log(log_path)
            return subprocess.call(["tail", "-n", "40", "-f", str(log_path)])
        else:
            with locked():
                if args.command == "status":
                    return status()
                if args.command == "stop":
                    stop()
                else:
                    state = load_state()
                    port = args.port or (state["port"] if owned_process(state) else 8100)
                    if args.command == "restart":
                        stop()
                    start(port)
    except (LauncherError, OSError, subprocess.SubprocessError) as error:
        print(f"Morrow: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
