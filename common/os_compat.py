"""What differs between macOS, Linux and Windows, kept in one place.

The POSIX branch of every helper is exactly the call it replaced, so macOS and Linux
behave as they always did. Windows gets the nearest equivalent that is as strict:

* file locks: flock on POSIX; LockFileEx on Windows, on one byte far past the end of
  the file, so a lock never stops anyone reading the data it guards;
* process groups: a new session on POSIX; on Windows a new console process group (so
  Ctrl+Break, which interrupt_on_break turns into KeyboardInterrupt, reaches all of it)
  inside a Job Object, which reaches every process a run started even after the first
  one has exited. The child starts suspended and joins the job before it runs a single
  instruction, so nothing it starts can escape;
* ownership and privacy: st_uid and the mode bits on POSIX; the owner SID and the DACL
  on Windows, where only this user, SYSTEM and Administrators may hold access;
* links: open_no_follow and Directory never follow a symlink, and on Windows not a
  junction either; Directory uses names relative to one open directory, by dir_fd on
  POSIX and, as Windows has no dir_fd, through a handle that keeps the directory from
  being renamed or replaced. Windows files are opened with delete sharing, so a file one
  process holds open can still be unlinked or replaced by another, as on POSIX.

Nothing here imports ctypes or msvcrt on POSIX.
"""
from __future__ import annotations

import errno
import functools
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Dict, FrozenSet, List, Optional, Sequence, Union

WINDOWS = os.name == "nt"
SIGKILL = getattr(signal, "SIGKILL", 9)
O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
O_BINARY = getattr(os, "O_BINARY", 0)

CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_SUSPENDED = 0x00000004
CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
#: Symlinks and junctions carry this bit in their reparse tag; OneDrive placeholders do not.
_NAME_SURROGATE = 0x20000000

_JOB = "_os_compat_job"
# What cmd.exe reads as its own syntax in the arguments of a .cmd or .bat it runs.
_CMD_SYNTAX = re.compile(r"[%!^&|<>\r\n]")
_REPLACE_RETRY_S = 1.0

PathArg = Union[str, "os.PathLike[str]"]


# --- file locks ---------------------------------------------------------------------------------


def _fd(file) -> int:
    return file if isinstance(file, int) else file.fileno()


def lock(file, *, shared: bool = False, blocking: bool = True) -> None:
    """flock() an open file or descriptor; BlockingIOError when not blocking and someone holds it."""
    if WINDOWS:
        _win().lock(_fd(file), shared, blocking)
        return
    import fcntl

    fcntl.flock(_fd(file), (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | (0 if blocking else fcntl.LOCK_NB))


def unlock(file) -> None:
    if WINDOWS:
        _win().unlock(_fd(file))
        return
    import fcntl

    fcntl.flock(_fd(file), fcntl.LOCK_UN)


# --- process groups -----------------------------------------------------------------------------


def popen_group(args, **kwargs) -> subprocess.Popen:
    """subprocess.Popen in a process group of its own, which killpg() then signals as a whole."""
    if not WINDOWS:
        return subprocess.Popen(args, start_new_session=True, **kwargs)
    kwargs["creationflags"] = kwargs.get("creationflags", 0) | CREATE_NEW_PROCESS_GROUP | CREATE_SUSPENDED
    process = subprocess.Popen(args, **kwargs)
    try:
        job = _win().Job()
        try:
            job.add(process.pid)
            _win().resume(process.pid)
        except BaseException:
            job.close()
            raise
    except BaseException:
        process.kill()
        process.wait()
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()
        raise
    setattr(process, _JOB, job)
    return process


def command(argv: Sequence[str]) -> List[str]:
    """argv with its program found on PATH the way a shell finds it.

    Only Windows changes anything: CreateProcess finds .exe files alone, while npm installs
    tools such as codex and npx as .cmd scripts. cmd.exe reads the arguments of a script
    again, so one holding %, ^, &, |, <, > or a line break would run as cmd.exe syntax;
    such a call raises OSError instead.
    """
    argv = list(argv)
    if not WINDOWS or not argv:
        return argv
    program = shutil.which(argv[0])
    if program is None:
        return argv  # Popen raises FileNotFoundError, naming it.
    if Path(program).suffix.lower() in (".cmd", ".bat") and any(_CMD_SYNTAX.search(arg) for arg in argv[1:]):
        raise OSError(errno.EINVAL, "%s is a cmd.exe script, which would misread these arguments; "
                      "install its .exe build" % argv[0], program)
    return [program, *argv[1:]]


def probe(pid: int) -> None:
    """os.kill(pid, 0): ProcessLookupError when no such process is running, PermissionError
    when it is not this user's. On Windows os.kill(pid, 0) is no probe: it ends the process."""
    if not WINDOWS:
        os.kill(pid, 0)
        return
    _win().probe(pid)


def popen_detached(args) -> subprocess.Popen:
    """Start a program, such as a browser for the person, that outlives this process and its group.

    killpg() of the group this process runs in never reaches it. On Windows that means
    breaking away from the job, which popen_group's jobs allow; a job some other tool
    put this process in may not, and then the program stays in that job.
    """
    quiet = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if not WINDOWS:
        return subprocess.Popen(args, start_new_session=True, **quiet)
    flags = CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS
    try:
        return subprocess.Popen(args, creationflags=flags | CREATE_BREAKAWAY_FROM_JOB, **quiet)
    except PermissionError:
        return subprocess.Popen(args, creationflags=flags, **quiet)


def killpg(process: subprocess.Popen, sig: int) -> None:
    """os.killpg(process.pid, sig) for a process popen_group started; sig 0 only probes.

    ProcessLookupError when no process of the group is left. On Windows SIGKILL ends every
    process in the job; any other signal is a Ctrl+Break to the group, and ends the job
    when this process has no console to send one from.
    """
    if not WINDOWS:
        os.killpg(process.pid, sig)
        return
    job = getattr(process, _JOB, None)
    alive = job.active() if job is not None else process.poll() is None
    if not alive:
        raise ProcessLookupError(errno.ESRCH, "No such process group", process.pid)
    if sig == 0:
        return
    if sig != SIGKILL:
        try:
            os.kill(process.pid, signal.CTRL_BREAK_EVENT)
            return
        except OSError:
            pass
    if job is not None:
        job.terminate()
    else:
        process.kill()


_break_handler = None


def interrupt_on_break() -> None:
    """Deliver Ctrl+Break, which is how killpg asks a Windows group to stop, as SIGINT.

    A SIGBREAK handler would only run once the main thread wakes up by itself, as Python
    wakes a sleeping main thread for SIGINT alone; raising SIGINT from the console's
    handler thread interrupts time.sleep and waits as it does on POSIX.
    """
    global _break_handler
    if not WINDOWS or _break_handler is not None or threading.current_thread() is not threading.main_thread():
        return
    import ctypes
    from ctypes import wintypes

    routine = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

    def on_event(event: int) -> bool:
        if event != 1:  # CTRL_BREAK_EVENT; leave Ctrl+C and closing to Python's own handling
            return False
        signal.raise_signal(signal.SIGINT)
        return True

    handler = routine(on_event)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.SetConsoleCtrlHandler.argtypes = (routine, wintypes.BOOL)
    kernel32.SetConsoleCtrlHandler.restype = wintypes.BOOL
    if kernel32.SetConsoleCtrlHandler(handler, True):
        _break_handler = handler  # keep the callback alive for the life of the process


# --- ownership and privacy ----------------------------------------------------------------------

_SID_ALIASES = {"SY": "S-1-5-18", "BA": "S-1-5-32-544", "OW": "S-1-3-4"}
#: Besides the user: SYSTEM, Administrators and the owner-rights principal, which root and
#: the owner are on POSIX too.
_TRUSTED = frozenset(("S-1-5-18", "S-1-5-32-544", "S-1-3-4"))
_ALLOW = frozenset(("A", "OA", "XA", "ZA"))
_DENY = frozenset(("D", "OD", "XD"))


def _sid(alias: str) -> str:
    return _SID_ALIASES.get(alias, alias)


def _is_me(trustee: str, me: FrozenSet[str]) -> bool:
    trustee = _sid(trustee)
    # SDDL names the machine's built-in Administrator account (RID 500) "LA".
    return trustee in me or (trustee == "LA" and any(sid.endswith("-500") for sid in me))


def sddl_owner(sddl: str) -> str:
    match = re.match(r"O:(.+?)(?=G:|D:|S:|$)", sddl)
    return match.group(1) if match else ""


def sddl_private(sddl: str, me: FrozenSet[str]) -> bool:
    """True when `me` owns the object and its DACL allows no one but `me`, SYSTEM and Administrators.

    Anything this cannot read for certain (no DACL, a NULL DACL, conditional ACEs, unknown
    ACE types) counts as not private.
    """
    if not _is_me(sddl_owner(sddl), me):
        return False
    dacl = re.search(r"D:([A-Z]*)((?:\([^()]*\))*)(?=[OGS]:|$)", sddl)
    if dacl is None:
        return False
    for ace in re.findall(r"\(([^()]*)\)", dacl.group(2)):
        fields = ace.split(";")
        if len(fields) < 6:
            return False
        kind, flags, trustee = fields[0], fields[1], fields[5]
        if kind in _DENY or "IO" in (flags[i:i + 2] for i in range(0, len(flags), 2)):
            continue
        if kind not in _ALLOW:
            return False
        if not _is_me(trustee, me) and _sid(trustee) not in _TRUSTED:
            return False
    return True


def _stat(target) -> os.stat_result:
    return os.fstat(target) if isinstance(target, int) else os.lstat(target)


def owned(target, info: Optional[os.stat_result] = None) -> bool:
    """Whether this user owns a path (not followed) or an open descriptor; POSIX may pass its stat."""
    if WINDOWS:
        return _is_me(sddl_owner(_win().sddl(target)), _win().me)
    return (info or _stat(target)).st_uid == os.getuid()


def private(target, info: Optional[os.stat_result] = None) -> bool:
    """owned() and open to no one else: no group/other mode bits, or on Windows the DACL above."""
    if WINDOWS:
        return sddl_private(_win().sddl(target), _win().me)
    info = info or _stat(target)
    return info.st_uid == os.getuid() and not info.st_mode & 0o077


def file_mode(path: PathArg) -> int:
    """stat.S_IMODE of a path, where Windows reports a private file without group and other bits."""
    mode = stat.S_IMODE(os.stat(path).st_mode)
    if WINDOWS and private(path):
        mode &= ~0o077
    return mode


def chmod(path: PathArg, mode: int, *, fd: Optional[int] = None) -> None:
    """os.chmod (os.fchmod with fd), where Windows honours the group and other bits too.

    A mode without them gives the file a protected DACL for this user and SYSTEM only;
    os.chmod alone would just set the read-only flag and leave it open to every local account.
    """
    if not WINDOWS:
        if fd is not None:
            os.fchmod(fd, mode)
        else:
            os.chmod(path, mode)
        return
    os.chmod(path, mode)
    if not mode & 0o077:
        _win().protect(os.fspath(path))


# --- links and directories ----------------------------------------------------------------------


def is_link(target) -> bool:
    """Path.is_symlink() for a path or an lstat result, counting Windows junctions as links too."""
    if isinstance(target, os.stat_result):
        info = target
    else:
        try:
            info = os.lstat(target)
        except (OSError, ValueError):
            return False
    if stat.S_ISLNK(info.st_mode):
        return True
    return bool(getattr(info, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT
                and getattr(info, "st_reparse_tag", 0) & _NAME_SURROGATE)


def open_no_follow(path: PathArg, flags: int, mode: int = 0o777) -> int:
    """os.open(path, flags | O_NOFOLLOW): a link at path raises OSError instead of being followed."""
    if WINDOWS:
        return _win().open_file(os.fspath(path), flags, mode)
    return os.open(path, flags | os.O_NOFOLLOW, mode)




class Directory:
    """An open directory whose entries are used by name, never through a link.

    POSIX keeps an O_DIRECTORY|O_NOFOLLOW descriptor and passes dir_fd to every call.
    Windows keeps a handle without delete sharing, so the directory cannot be renamed or
    replaced while it is open, and refuses reparse points (links, junctions) by name.
    Pair it with private() before trusting what is inside: in a directory no other
    account may write, nobody else can swap an entry between a check and a use.
    """

    def __init__(self, path: PathArg) -> None:
        self.path = os.fspath(path)
        if WINDOWS:
            self._handle = _win().open_directory(self.path)
        else:
            self.fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

    def __enter__(self) -> "Directory":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        if WINDOWS:
            if self._handle is not None:
                _win().close(self._handle)
                self._handle = None
        elif self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def _child(self, name: str) -> str:
        if not name or name in (".", "..") or any(part in name for part in "\\/:"):
            raise ValueError("Not a plain file name: %r" % name)
        return os.path.join(self.path, name)

    def private(self) -> bool:
        if WINDOWS:
            return sddl_private(_win().sddl_of_handle(self._handle), _win().me)
        return private(self.fd)

    def owned(self) -> bool:
        if WINDOWS:
            return _is_me(sddl_owner(_win().sddl_of_handle(self._handle)), _win().me)
        return owned(self.fd)

    def fstat(self) -> os.stat_result:
        return os.lstat(self.path) if WINDOWS else os.fstat(self.fd)

    def names(self) -> List[str]:
        return os.listdir(self.path if WINDOWS else self.fd)

    def stat(self, name: str) -> os.stat_result:
        if WINDOWS:
            return os.lstat(self._child(name))
        return os.stat(name, dir_fd=self.fd, follow_symlinks=False)

    def open(self, name: str, flags: int, mode: int = 0o777) -> int:
        if WINDOWS:
            return _win().open_file(self._child(name), flags, mode)
        return os.open(name, flags | os.O_NOFOLLOW, mode, dir_fd=self.fd)

    def subdirectory(self, name: str) -> "Directory":
        if WINDOWS:
            return Directory(self._child(name))
        child = Directory.__new__(Directory)
        child.path = os.path.join(self.path, name)
        child.fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.fd)
        return child

    def unlink(self, name: str) -> None:
        if WINDOWS:
            os.unlink(self._child(name))
        else:
            os.unlink(name, dir_fd=self.fd)

    def replace(self, source: str, destination: str) -> None:
        if WINDOWS:
            replace(self._child(source), self._child(destination))
        else:
            os.replace(source, destination, src_dir_fd=self.fd, dst_dir_fd=self.fd)

    def link(self, source: str, destination: str) -> None:
        """A hard link; FileExistsError when the destination exists, links included."""
        if WINDOWS:
            os.link(self._child(source), self._child(destination))
        else:
            os.link(source, destination, src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)


# --- small portable helpers ---------------------------------------------------------------------


def replace(source: PathArg, destination: PathArg) -> None:
    """os.replace; Windows retries for up to a second while a reader has the destination open.

    Python opens files on Windows without delete sharing, so a reader that is just then
    reading the old file makes an atomic replace fail with PermissionError.
    """
    if not WINDOWS:
        os.replace(source, destination)
        return
    deadline, delay = time.monotonic() + _REPLACE_RETRY_S, 0.01
    while True:
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.1)


def fsync_directory(path: PathArg) -> None:
    """Flush a rename into path to disk.

    Windows cannot open a directory with os.open, and NTFS journals the rename itself.
    """
    if WINDOWS:
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def venv_python(root: PathArg) -> Path:
    """The interpreter of root/venv: venv/bin/python, or venv\\Scripts\\python.exe on Windows."""
    if WINDOWS:
        return Path(root, "venv", "Scripts", "python.exe")
    return Path(root, "venv", "bin", "python")


def open_path(target: str) -> None:
    """Open a folder, file or link the way a double click would; OSError when nothing can."""
    if WINDOWS:
        os.startfile(target)  # noqa: S606 - the person asked to open it
        return
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    subprocess.Popen([opener, target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# --- Windows-only process queries for the launcher ------------------------------------------------


def process_started(pid: int) -> str:
    """A Windows process's creation time as text, "" when it is gone; with the PID it names one process."""
    return _win().process_started(pid)


def process_parents() -> Dict[int, int]:
    """{pid: parent pid} for every Windows process."""
    return _win().process_parents()


def process_names() -> Dict[int, str]:
    """{pid: executable name} for every Windows process."""
    return _win().process_names()


def tcp_listeners(port: int) -> List[int]:
    """PIDs listening on 127.0.0.1/0.0.0.0:port (Windows)."""
    return _win().tcp_listeners(port)


def terminate(pid: int) -> None:
    """End one Windows process at once; ProcessLookupError when it is gone."""
    _win().terminate(pid)


def send_ctrl_break(group: int, via: Optional[int] = None) -> bool:
    """Ctrl+Break to a Windows process group on another console (a detached one, say).

    A process may attach to only one console, so a short-lived helper attaches to the
    console of `via` (a live member; the group's first process by default) and sends
    the event from there.
    """
    code = ("import ctypes,sys;k=ctypes.WinDLL('kernel32',use_last_error=True);g,v=map(int,sys.argv[1:3]);"
            "k.FreeConsole();sys.exit(0 if k.AttachConsole(v) and k.SetConsoleCtrlHandler(None,True)"
            " and k.GenerateConsoleCtrlEvent(1,g) else 1)")
    try:
        result = subprocess.run([sys.executable, "-c", code, str(group), str(via or group)],
                                creationflags=CREATE_NO_WINDOW,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


# --- Windows bindings ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=None)
def _win() -> "_Windows":
    if not WINDOWS:
        raise OSError(errno.ENOSYS, "Windows-only call on %s" % sys.platform)
    return _Windows()


class _Windows:
    """ctypes bindings to kernel32, advapi32 and iphlpapi, created on first use."""

    # Far past any file this locks, so a lock never blocks reading or writing its data.
    LOCK_OFFSET = 0x40000000

    def __init__(self) -> None:
        import ctypes
        import msvcrt
        from ctypes import wintypes as w

        self.ctypes, self.msvcrt = ctypes, msvcrt
        P, H, D, B, V = ctypes.POINTER, w.HANDLE, w.DWORD, w.BOOL, ctypes.c_void_p

        class OVERLAPPED(ctypes.Structure):
            _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                        ("Offset", D), ("OffsetHigh", D), ("hEvent", H)]

        class ACCOUNTING(ctypes.Structure):
            _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
                        ("ThisPeriodTotalUserTime", ctypes.c_int64), ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                        ("TotalPageFaultCount", D), ("TotalProcesses", D), ("ActiveProcesses", D),
                        ("TotalTerminatedProcesses", D)]

        class THREADENTRY32(ctypes.Structure):
            _fields_ = [("dwSize", D), ("cntUsage", D), ("th32ThreadID", D), ("th32OwnerProcessID", D),
                        ("tpBasePri", w.LONG), ("tpDeltaPri", w.LONG), ("dwFlags", D)]

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [("dwSize", D), ("cntUsage", D), ("th32ProcessID", D), ("th32DefaultHeapID", ctypes.c_size_t),
                        ("th32ModuleID", D), ("cntThreads", D), ("th32ParentProcessID", D),
                        ("pcPriClassBase", w.LONG), ("dwFlags", D), ("szExeFile", w.WCHAR * 260)]

        class FILE_INFORMATION(ctypes.Structure):
            _fields_ = [("dwFileAttributes", D), ("ftCreationTime", w.FILETIME), ("ftLastAccessTime", w.FILETIME),
                        ("ftLastWriteTime", w.FILETIME), ("dwVolumeSerialNumber", D), ("nFileSizeHigh", D),
                        ("nFileSizeLow", D), ("nNumberOfLinks", D), ("nFileIndexHigh", D), ("nFileIndexLow", D)]

        class TAG_INFO(ctypes.Structure):
            _fields_ = [("FileAttributes", D), ("ReparseTag", D)]

        class BASIC_LIMIT(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", D), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", D),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", D), ("SchedulingClass", D)]

        class TCPROW(ctypes.Structure):
            _fields_ = [("dwState", D), ("dwLocalAddr", D), ("dwLocalPort", D), ("dwRemoteAddr", D),
                        ("dwRemotePort", D), ("dwOwningPid", D)]

        self.OVERLAPPED, self.ACCOUNTING, self.THREADENTRY32 = OVERLAPPED, ACCOUNTING, THREADENTRY32
        self.PROCESSENTRY32W, self.FILE_INFORMATION, self.TCPROW = PROCESSENTRY32W, FILE_INFORMATION, TCPROW
        self.TAG_INFO, self.BASIC_LIMIT = TAG_INFO, BASIC_LIMIT

        k = ctypes.WinDLL("kernel32", use_last_error=True)
        a = ctypes.WinDLL("advapi32", use_last_error=True)
        i = ctypes.WinDLL("iphlpapi", use_last_error=True)
        for dll, name, restype, argtypes in (
            (k, "LockFileEx", B, (H, D, D, D, D, P(OVERLAPPED))),
            (k, "UnlockFileEx", B, (H, D, D, D, P(OVERLAPPED))),
            (k, "CreateJobObjectW", H, (V, w.LPCWSTR)),
            (k, "AssignProcessToJobObject", B, (H, H)),
            (k, "TerminateJobObject", B, (H, w.UINT)),
            (k, "QueryInformationJobObject", B, (H, ctypes.c_int, V, D, P(D))),
            (k, "SetInformationJobObject", B, (H, ctypes.c_int, V, D)),
            (k, "OpenProcess", H, (D, B, D)),
            (k, "OpenThread", H, (D, B, D)),
            (k, "ResumeThread", D, (H,)),
            (k, "TerminateProcess", B, (H, w.UINT)),
            (k, "GetExitCodeProcess", B, (H, P(D))),
            (k, "GetProcessTimes", B, (H, P(w.FILETIME), P(w.FILETIME), P(w.FILETIME), P(w.FILETIME))),
            (k, "CloseHandle", B, (H,)),
            (k, "CreateToolhelp32Snapshot", H, (D, D)),
            (k, "Thread32First", B, (H, P(THREADENTRY32))),
            (k, "Thread32Next", B, (H, P(THREADENTRY32))),
            (k, "Process32FirstW", B, (H, P(PROCESSENTRY32W))),
            (k, "Process32NextW", B, (H, P(PROCESSENTRY32W))),
            (k, "CreateFileW", H, (w.LPCWSTR, D, D, V, D, D, H)),
            (k, "GetFileInformationByHandle", B, (H, P(FILE_INFORMATION))),
            (k, "GetFileInformationByHandleEx", B, (H, ctypes.c_int, V, D)),
            (k, "GetCurrentProcess", H, ()),
            (k, "LocalFree", V, (V,)),
            (a, "OpenProcessToken", B, (H, D, P(H))),
            (a, "GetTokenInformation", B, (H, ctypes.c_int, V, D, P(D))),
            (a, "ConvertSidToStringSidW", B, (V, P(V))),
            (a, "GetSecurityInfo", D, (H, ctypes.c_int, D, P(V), P(V), P(V), P(V), P(V))),
            (a, "SetSecurityInfo", D, (H, ctypes.c_int, D, V, V, V, V)),
            (a, "ConvertSecurityDescriptorToStringSecurityDescriptorW", B, (V, D, D, P(V), P(w.ULONG))),
            (a, "ConvertStringSecurityDescriptorToSecurityDescriptorW", B, (w.LPCWSTR, D, P(V), P(w.ULONG))),
            (a, "GetSecurityDescriptorDacl", B, (V, P(B), P(V), P(B))),
            (i, "GetExtendedTcpTable", D, (V, P(D), B, w.ULONG, ctypes.c_int, w.ULONG)),
        ):
            function = getattr(dll, name)
            function.restype, function.argtypes = restype, argtypes
            setattr(self, name, function)
        self.INVALID = ctypes.c_void_p(-1).value

    # errors and handles

    def error(self, code: Optional[int] = None) -> OSError:
        return self.ctypes.WinError(self.ctypes.get_last_error() if code is None else code)

    def close(self, handle) -> None:
        self.CloseHandle(handle)

    def _handle(self, handle):
        if handle in (None, 0, self.INVALID):
            raise self.error()
        return handle

    def _open(self, path: str, access: int, share: int = 7):
        # OPEN_EXISTING; BACKUP_SEMANTICS opens directories, OPEN_REPARSE_POINT opens a link itself.
        return self._handle(self.CreateFileW(path, access, share, None, 3, 0x02000000 | 0x00200000, None))

    # locks

    def _overlapped(self):
        overlapped = self.OVERLAPPED()
        overlapped.Offset = self.LOCK_OFFSET
        return overlapped

    def lock(self, fd: int, shared: bool, blocking: bool) -> None:
        flags = (0 if shared else 0x2) | (0 if blocking else 0x1)  # EXCLUSIVE_LOCK, FAIL_IMMEDIATELY
        if not self.LockFileEx(self.msvcrt.get_osfhandle(fd), flags, 0, 1, 0, self.ctypes.byref(self._overlapped())):
            code = self.ctypes.get_last_error()
            if code == 33 and not blocking:  # ERROR_LOCK_VIOLATION
                raise BlockingIOError(errno.EAGAIN, "The file is locked")
            raise self.error(code)

    def unlock(self, fd: int) -> None:
        if not self.UnlockFileEx(self.msvcrt.get_osfhandle(fd), 0, 1, 0, self.ctypes.byref(self._overlapped())):
            code = self.ctypes.get_last_error()
            if code != 158:  # ERROR_NOT_LOCKED: flock(LOCK_UN) of an unlocked file is no error either
                raise self.error(code)

    # jobs and processes

    class Job:
        def __init__(self) -> None:
            win = _win()
            self._win, self.handle = win, win._handle(win.CreateJobObjectW(None, None))
            # BREAKAWAY_OK: only a process started with CREATE_BREAKAWAY_FROM_JOB (popen_detached) leaves.
            limit = win.BASIC_LIMIT(LimitFlags=0x00000800)
            if not win.SetInformationJobObject(self.handle, 2, win.ctypes.byref(limit), win.ctypes.sizeof(limit)):
                error = win.error()
                self.close()
                raise error

        def add(self, pid: int) -> None:
            process = self._win._handle(self._win.OpenProcess(0x0100 | 0x0001, False, pid))  # SET_QUOTA, TERMINATE
            try:
                if not self._win.AssignProcessToJobObject(self.handle, process):
                    raise self._win.error()
            finally:
                self._win.close(process)

        def active(self) -> int:
            info = self._win.ACCOUNTING()
            size = self._win.ctypes.sizeof(info)
            if not self._win.QueryInformationJobObject(self.handle, 1, self._win.ctypes.byref(info), size, None):
                raise self._win.error()
            return info.ActiveProcesses

        def terminate(self) -> None:
            if not self._win.TerminateJobObject(self.handle, 1):
                raise self._win.error()

        def close(self) -> None:
            if self.handle is not None:
                self._win.close(self.handle)
                self.handle = None

        def __del__(self) -> None:
            self.close()

    def _snapshot(self, kind: int, entry, first, following):
        snapshot = self._handle(self.CreateToolhelp32Snapshot(kind, 0))
        try:
            entry.dwSize = self.ctypes.sizeof(entry)
            more = first(snapshot, self.ctypes.byref(entry))
            while more:
                yield entry
                more = following(snapshot, self.ctypes.byref(entry))
        finally:
            self.close(snapshot)

    def resume(self, pid: int) -> None:
        resumed = 0
        for entry in self._snapshot(0x4, self.THREADENTRY32(), self.Thread32First, self.Thread32Next):
            if entry.th32OwnerProcessID != pid:
                continue
            thread = self._handle(self.OpenThread(0x0002, False, entry.th32ThreadID))  # SUSPEND_RESUME
            try:
                if self.ResumeThread(thread) == 0xFFFFFFFF:
                    raise self.error()
                resumed += 1
            finally:
                self.close(thread)
        if not resumed:
            raise OSError(errno.ESRCH, "The new process has no thread to resume", pid)

    def process_parents(self) -> Dict[int, int]:
        return {entry.th32ProcessID: entry.th32ParentProcessID
                for entry in self._snapshot(0x2, self.PROCESSENTRY32W(), self.Process32FirstW, self.Process32NextW)}

    def process_names(self) -> Dict[int, str]:
        return {entry.th32ProcessID: entry.szExeFile
                for entry in self._snapshot(0x2, self.PROCESSENTRY32W(), self.Process32FirstW, self.Process32NextW)}

    def probe(self, pid: int) -> None:
        process = self.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not process:
            code = self.ctypes.get_last_error()
            if code == 87:  # ERROR_INVALID_PARAMETER: no such process
                raise ProcessLookupError(errno.ESRCH, "No such process", pid)
            raise self.error(code)  # ERROR_ACCESS_DENIED is PermissionError
        try:
            status = self.ctypes.wintypes.DWORD()
            if not self.GetExitCodeProcess(process, self.ctypes.byref(status)):
                raise self.error()
            if status.value != 259:  # STILL_ACTIVE; an exited process lingers while a handle is open
                raise ProcessLookupError(errno.ESRCH, "No such process", pid)
        finally:
            self.close(process)

    def process_started(self, pid: int) -> str:
        process = self.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not process:
            code = self.ctypes.get_last_error()
            if code == 87:  # ERROR_INVALID_PARAMETER: no such process
                return ""
            raise self.error(code)
        try:
            times = [self.ctypes.wintypes.FILETIME() for _ in range(4)]
            if not self.GetProcessTimes(process, *(self.ctypes.byref(time_) for time_ in times)):
                raise self.error()
            return str(times[0].dwHighDateTime << 32 | times[0].dwLowDateTime)
        finally:
            self.close(process)

    def terminate(self, pid: int) -> None:
        process = self.OpenProcess(0x0001, False, pid)  # TERMINATE
        if not process:
            code = self.ctypes.get_last_error()
            if code == 87:
                raise ProcessLookupError(errno.ESRCH, "No such process", pid)
            raise self.error(code)
        try:
            if not self.TerminateProcess(process, 1):
                raise self.error()
        finally:
            self.close(process)

    def tcp_listeners(self, port: int) -> List[int]:
        ctypes, size = self.ctypes, self.ctypes.wintypes.DWORD(0)
        for _ in range(5):
            buffer = ctypes.create_string_buffer(max(size.value, 4))
            # AF_INET, TCP_TABLE_OWNER_PID_LISTENER
            code = self.GetExtendedTcpTable(buffer, ctypes.byref(size), False, 2, 3, 0)
            if code == 0:
                break
            if code != 122:  # ERROR_INSUFFICIENT_BUFFER: the table grew, ask again
                raise self.error(code)
        else:
            raise self.error(122)
        count = ctypes.wintypes.DWORD.from_buffer(buffer).value
        rows = (self.TCPROW * count).from_buffer(buffer, ctypes.sizeof(ctypes.wintypes.DWORD))
        return sorted({row.dwOwningPid for row in rows if socket.ntohs(row.dwLocalPort & 0xFFFF) == port})

    # security

    def _wide(self, pointer) -> str:
        try:
            return self.ctypes.wstring_at(pointer)
        finally:
            self.LocalFree(pointer)

    def _token_sid(self, token, information: int) -> str:
        ctypes, size = self.ctypes, self.ctypes.wintypes.DWORD(0)
        self.GetTokenInformation(token, information, None, 0, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        if not self.GetTokenInformation(token, information, buffer, size, ctypes.byref(size)):
            raise self.error()
        sid, text = ctypes.c_void_p.from_buffer(buffer).value, ctypes.c_void_p()
        if not self.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise self.error()
        return self._wide(text.value)

    @functools.cached_property
    def _sids(self):
        token = self.ctypes.wintypes.HANDLE()
        if not self.OpenProcessToken(self.GetCurrentProcess(), 0x0008, self.ctypes.byref(token)):  # TOKEN_QUERY
            raise self.error()
        try:
            return self._token_sid(token, 1), self._token_sid(token, 4)  # TokenUser, TokenOwner
        finally:
            self.close(token)

    @property
    def me(self) -> FrozenSet[str]:
        """This user's SID and the token's default owner (Administrators when elevated)."""
        return frozenset(self._sids)

    def sddl_of_handle(self, handle) -> str:
        ctypes, descriptor = self.ctypes, self.ctypes.c_void_p()
        information = 0x1 | 0x4  # OWNER, DACL
        code = self.GetSecurityInfo(handle, 1, information, None, None, None, None, ctypes.byref(descriptor))
        if code:
            raise self.error(code)
        try:
            text = ctypes.c_void_p()
            if not self.ConvertSecurityDescriptorToStringSecurityDescriptorW(descriptor, 1, information,
                                                                             ctypes.byref(text), None):
                raise self.error()
            return self._wide(text.value)
        finally:
            self.LocalFree(descriptor)

    def sddl(self, target) -> str:
        if isinstance(target, int):
            return self.sddl_of_handle(self.msvcrt.get_osfhandle(target))
        handle = self._open(os.fspath(target), 0x00020000)  # READ_CONTROL
        try:
            return self.sddl_of_handle(handle)
        finally:
            self.close(handle)

    def protect(self, path: str) -> None:
        """A protected DACL: full control for this user and SYSTEM, inherited by a directory's contents."""
        ctypes = self.ctypes
        inherit = "OICI" if stat.S_ISDIR(os.lstat(path).st_mode) else ""
        text = "D:P(A;%s;FA;;;%s)(A;%s;FA;;;SY)" % (inherit, self._sids[0], inherit)
        descriptor = ctypes.c_void_p()
        if not self.ConvertStringSecurityDescriptorToSecurityDescriptorW(text, 1, ctypes.byref(descriptor), None):
            raise self.error()
        try:
            present, dacl, defaulted = ctypes.wintypes.BOOL(), ctypes.c_void_p(), ctypes.wintypes.BOOL()
            if not self.GetSecurityDescriptorDacl(descriptor, ctypes.byref(present), ctypes.byref(dacl),
                                                  ctypes.byref(defaulted)):
                raise self.error()
            handle = self._open(path, 0x00020000 | 0x00040000)  # READ_CONTROL, WRITE_DAC
            try:
                # DACL plus PROTECTED_DACL: drop what was inherited from the parent.
                code = self.SetSecurityInfo(handle, 1, 0x4 | 0x80000000, None, None, dacl, None)
                if code:
                    raise self.error(code)
            finally:
                self.close(handle)
        finally:
            self.LocalFree(descriptor)

    def _information(self, handle):
        info = self.FILE_INFORMATION()
        if not self.GetFileInformationByHandle(handle, self.ctypes.byref(info)):
            raise self.error()
        return info

    def _create(self, path: str, access: int, share: int, disposition: int, attributes: int, follow: bool):
        flags = attributes | 0x02000000 | (0 if follow else 0x00200000)  # BACKUP_SEMANTICS, OPEN_REPARSE_POINT
        return self._handle(self.CreateFileW(path, access, share, None, disposition, flags, None))

    def open_no_follow(self, path: str, access: int, share: int, disposition: int, attributes: int = 0):
        """CreateFileW that refuses symlinks and junctions; other reparse points (OneDrive
        placeholders) are reopened as the file they stand for, which must be the same file."""
        handle = self._create(path, access, share, disposition, attributes, follow=False)
        try:
            tag = self.TAG_INFO()
            if not self.GetFileInformationByHandleEx(handle, 9, self.ctypes.byref(tag), self.ctypes.sizeof(tag)):
                raise self.error()  # 9: FileAttributeTagInfo
            if not tag.FileAttributes & FILE_ATTRIBUTE_REPARSE_POINT:
                return handle
            if tag.ReparseTag & _NAME_SURROGATE:
                raise OSError(errno.ELOOP, "Refusing to follow a link", path)
            first = self._information(handle)
        except BaseException:
            self.close(handle)
            raise
        self.close(handle)
        # The reparse point existed, so open it again as an existing file (OPEN_EXISTING or,
        # for a truncating open, TRUNCATE_EXISTING).
        handle = self._create(path, access, share, 5 if disposition in (2, 5) else 3, attributes, follow=True)
        second = self._information(handle)
        if ((first.dwVolumeSerialNumber, first.nFileIndexHigh, first.nFileIndexLow)
                != (second.dwVolumeSerialNumber, second.nFileIndexHigh, second.nFileIndexLow)):
            self.close(handle)
            raise OSError(errno.ELOOP, "The file changed while it was being opened", path)
        return handle

    def open_directory(self, path: str):
        # LIST_DIRECTORY, READ_ATTRIBUTES, READ_CONTROL; shared for reading and writing but not
        # deleting, which keeps the directory from being renamed or removed while it is open.
        handle = self.open_no_follow(path, 0x0001 | 0x0080 | 0x00020000, 0x1 | 0x2, 3)
        try:
            if not self._information(handle).dwFileAttributes & 0x10:  # DIRECTORY
                raise NotADirectoryError(errno.ENOTDIR, "Not a directory", path)
        except BaseException:
            self.close(handle)
            raise
        return handle

    def open_file(self, path: str, flags: int, mode: int) -> int:
        """os.open without following links, sharing read, write and delete as POSIX files do."""
        access = (0x80000000, 0x40000000, 0xC0000000)[flags & 3]  # GENERIC_READ, _WRITE, both
        access |= 0x00020000 | 0x0080  # READ_CONTROL (for private()), READ_ATTRIBUTES
        if flags & os.O_CREAT:
            disposition = 1 if flags & os.O_EXCL else 2 if flags & os.O_TRUNC else 4  # NEW, ALWAYS, OPEN_ALWAYS
        else:
            disposition = 5 if flags & os.O_TRUNC else 3  # TRUNCATE_EXISTING, OPEN_EXISTING
        attributes = 0x1 if flags & os.O_CREAT and not mode & 0o200 else 0x80  # READONLY, NORMAL
        handle = self.open_no_follow(path, access, 0x1 | 0x2 | 0x4, disposition, attributes)
        try:
            if self._information(handle).dwFileAttributes & 0x10:
                raise IsADirectoryError(errno.EISDIR, "Is a directory", path)
            return self.msvcrt.open_osfhandle(handle, flags & os.O_APPEND)
        except BaseException:
            self.close(handle)
            raise
