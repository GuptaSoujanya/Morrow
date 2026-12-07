"""The one place that knows macOS, Linux and Windows apart behaves the same on each."""
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

from common import os_compat

ROOT = Path(__file__).resolve().parents[2]
ME = frozenset(("S-1-5-21-1-2-3-1001",))
USER = "S-1-5-21-1-2-3-1001"


@pytest.mark.parametrize("sddl, private", [
    # A folder in the user's profile: inherited user, SYSTEM and Administrators.
    ("O:%sG:%sD:AI(A;OICIID;FA;;;SY)(A;OICIID;FA;;;BA)(A;OICIID;FA;;;%s)" % (USER, USER, USER), True),
    # What os_compat.chmod(path, 0o600) sets.
    ("O:%sD:P(A;;FA;;;%s)(A;;FA;;;SY)" % (USER, USER), True),
    # Inherit-only and deny entries grant nothing on the object itself.
    ("O:%sD:P(A;OICIIO;GA;;;CO)(D;;FA;;;WD)(A;;FA;;;%s)" % (USER, USER), True),
    # A checkout under C:\\ inherits access for every signed-in account.
    ("O:%sD:AI(A;OICIID;FA;;;%s)(A;OICIID;0x1301bf;;;AU)" % (USER, USER), False),
    ("O:%sD:(A;;FR;;;BU)(A;;FA;;;%s)" % (USER, USER), False),
    ("O:%sD:(A;;FA;;;WD)" % USER, False),
    ("O:S-1-5-21-9-9-9-1002D:P(A;;FA;;;S-1-5-21-9-9-9-1002)", False),  # someone else's
    ("O:%sD:NO_ACCESS_CONTROL" % USER, False),  # a NULL DACL lets everyone in
    ("O:%s" % USER, False),  # no DACL to judge
    ("O:%sD:(XA;;FA;;;WD;(@User.x == 1))" % USER, False),  # conditional entries are not read
])
def test_windows_privacy_means_only_this_user_system_and_administrators(sddl, private):
    assert os_compat.sddl_private(sddl, ME) is private


def test_an_elevated_owner_and_the_builtin_administrator_count_as_this_user():
    assert os_compat.sddl_private("O:BAD:P(A;;FA;;;BA)", frozenset((USER, "S-1-5-32-544")))
    assert os_compat.sddl_private("O:LAD:P(A;;FA;;;LA)", frozenset(("S-1-5-21-1-2-3-500",)))
    assert not os_compat.sddl_private("O:BAD:P(A;;FA;;;BA)", ME)


def test_an_exclusive_lock_excludes_every_other_open_and_shared_locks_coexist(tmp_path):
    path = tmp_path / "file.lock"
    with open(path, "a") as first, open(path, "a") as second:
        os_compat.lock(first)
        with pytest.raises(BlockingIOError):
            os_compat.lock(second, blocking=False)
        os_compat.unlock(first)
        os_compat.lock(second, blocking=False)
        os_compat.unlock(second)
        os_compat.lock(first, shared=True)
        os_compat.lock(second, shared=True, blocking=False)
        with pytest.raises(BlockingIOError):
            with open(path, "a") as third:
                os_compat.lock(third, blocking=False)


def test_a_lock_never_blocks_reading_the_data_it_guards(tmp_path):
    path = tmp_path / "data.json"
    path.write_text('{"ok": true}')
    with open(path, "r+") as holder:
        os_compat.lock(holder)
        assert path.read_text() == '{"ok": true}'


def _group(code):
    """A process group whose leader starts a grandchild sharing its stdout, then reports both are up."""
    child = ("import subprocess, sys, time\n"
             "grandchild = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
             + code)
    process = os_compat.popen_group([sys.executable, "-c", child], stdout=subprocess.PIPE, text=True,
                                    env={**os.environ, "PYTHONPATH": str(ROOT)})
    assert process.stdout.readline().strip() == "ready"
    return process


def test_killing_a_group_ends_the_grandchildren_too():
    process = _group("print('ready', flush=True)\ntime.sleep(120)\n")
    os_compat.killpg(process, 0)
    os_compat.killpg(process, os_compat.SIGKILL)
    # stdout reaches EOF only once every process holding it, the grandchild included, is gone.
    assert process.communicate(timeout=30)[0] == ""


def test_a_detached_program_leaves_the_group_that_started_it():
    starter = os_compat.popen_group(
        [sys.executable, "-c", "import sys\nfrom common import os_compat\n"
         "child = os_compat.popen_detached([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
         "print(child.pid, flush=True)\n"],
        cwd=str(ROOT), stdout=subprocess.PIPE, text=True)
    pid = int(starter.stdout.readline())
    starter.communicate(timeout=30)
    try:
        # The runner only kills a group that still has a member; the detached program is not one.
        with pytest.raises(ProcessLookupError):
            os_compat.killpg(starter, 0)
        if not os_compat.WINDOWS:
            assert os.getsid(pid) == pid
    finally:
        if os_compat.WINDOWS:
            os_compat.terminate(pid)
        else:
            os.kill(pid, signal.SIGKILL)


@pytest.mark.skipif(os_compat.WINDOWS and not __import__("ctypes").windll.kernel32.GetConsoleWindow(),
                    reason="Ctrl+Break needs a console")
def test_interrupting_a_group_raises_keyboard_interrupt_even_mid_sleep():
    # A shell starts a background job with SIGINT ignored, and Python then installs no handler;
    # put the default back so the test does not depend on how pytest was started.
    process = _group("import common, signal\nsignal.signal(signal.SIGINT, signal.default_int_handler)\n"
                     "print('ready', flush=True)\n"
                     "try:\n    time.sleep(120)\nexcept KeyboardInterrupt:\n    print('interrupted', flush=True)\n"
                     "grandchild.kill()\n")
    os_compat.killpg(process, signal.SIGINT)
    assert process.communicate(timeout=30)[0].strip() == "interrupted"


def test_a_private_directory_resolves_names_without_following_links(tmp_path):
    folder = tmp_path / "private"
    folder.mkdir()
    os_compat.chmod(folder, 0o700)
    (tmp_path / "elsewhere").write_text("secret")
    try:
        (folder / "link").symlink_to(tmp_path / "elsewhere")
    except OSError:
        pytest.skip("this account may not create symbolic links")
    with os_compat.Directory(folder) as opened:
        assert opened.private() and opened.owned()
        descriptor = opened.open("new.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            stream.write("{}")
        opened.link("new.json", "published.json")
        with pytest.raises(FileExistsError):
            opened.link("new.json", "published.json")
        opened.replace("new.json", "moved.json")
        opened.unlink("published.json")
        assert sorted(opened.names()) == ["link", "moved.json"]
        assert os_compat.is_link(opened.stat("link")) and not os_compat.is_link(opened.stat("moved.json"))
        with pytest.raises(OSError):
            opened.open("link", os.O_RDONLY)
    with pytest.raises(OSError):
        os_compat.open_no_follow(folder / "link", os.O_RDONLY)
    with pytest.raises(OSError):
        os_compat.Directory(folder / "link")


def test_private_chmod_is_what_private_checks(tmp_path):
    path = tmp_path / "secret.env"
    path.write_text("TOKEN=x")
    os_compat.chmod(path, 0o600)
    assert os_compat.private(path) and os_compat.owned(path)
    assert os_compat.file_mode(path) & 0o077 == 0
    if not os_compat.WINDOWS:
        os_compat.chmod(path, 0o644)
        assert not os_compat.private(path) and os_compat.owned(path)


@pytest.mark.skipif(not os_compat.WINDOWS, reason="junctions exist only on Windows")
def test_a_junction_is_a_link(tmp_path):
    import _winapi

    (tmp_path / "target").mkdir()
    _winapi.CreateJunction(str(tmp_path / "target"), str(tmp_path / "junction"))
    assert os_compat.is_link(tmp_path / "junction")
    with pytest.raises(OSError):
        os_compat.Directory(tmp_path / "junction")


def test_a_directory_rename_can_be_flushed_on_every_system(tmp_path):
    (tmp_path / "new").write_text("x", encoding="utf-8")
    os_compat.replace(tmp_path / "new", tmp_path / "file")
    os_compat.fsync_directory(tmp_path)
    assert (tmp_path / "file").read_text(encoding="utf-8") == "x"


def test_probing_a_process_never_signals_it():
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        os_compat.probe(process.pid)
        # On Windows os.kill(pid, 0) would have ended it.
        assert process.poll() is None
    finally:
        process.kill()
        process.wait()
    with pytest.raises(ProcessLookupError):
        os_compat.probe(process.pid)


def test_windows_commands_find_cmd_scripts_but_never_hand_them_cmd_syntax(monkeypatch):
    from common import codex_cli

    if not os_compat.WINDOWS:
        assert os_compat.command(["claude", "-p"]) == ["claude", "-p"]
    monkeypatch.setattr(os_compat, "WINDOWS", True)
    found = {"claude": r"C:\Users\me\.local\bin\claude.EXE", "codex": r"C:\npm\codex.CMD"}
    monkeypatch.setattr(os_compat.shutil, "which", found.get)
    assert os_compat.command(["claude", "-p", "a & b"]) == [found["claude"], "-p", "a & b"]
    # The real Codex call is safe to hand its npm script.
    assert os_compat.command(codex_cli.command("gpt-5"))[0] == found["codex"]
    with pytest.raises(OSError):
        os_compat.command(["codex", "exec", "100% & calc"])
    assert os_compat.command(["missing", "x"]) == ["missing", "x"]


def test_venv_python_names_the_interpreter_of_this_system(tmp_path):
    expected = ("venv", "Scripts", "python.exe") if os_compat.WINDOWS else ("venv", "bin", "python")
    assert os_compat.venv_python(tmp_path) == tmp_path.joinpath(*expected)
