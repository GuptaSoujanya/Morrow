"""Synthetic Chrome ownership checks; never touch a real profile or process."""
import errno
from pathlib import Path

import pytest

from common import connections


@pytest.fixture
def profile(tmp_path, monkeypatch):
    base = tmp_path / "private-linkedin"
    (base / "chrome").mkdir(parents=True)
    monkeypatch.setattr(connections.socket, "gethostname", lambda: "test-machine.local")
    monkeypatch.setattr(connections.os, "kill", lambda *_: pytest.fail("Unexpected process probe"))
    return base


def add_lock(profile, target="test-machine.local-12345"):
    lock = profile / "chrome" / "SingletonLock"
    lock.symlink_to(target)
    return lock


def test_unused_profile_has_no_lock(profile):
    assert connections.profile_locked(profile) is False


def test_dead_local_browser_allows_chrome_recovery_without_deleting_files(profile, monkeypatch):
    lock = add_lock(profile)
    socket_file = profile / "retained-socket"
    socket_file.write_bytes(b"left after crash")
    (profile / "chrome" / "SingletonSocket").symlink_to(socket_file)
    cookie = profile / "chrome" / "SingletonCookie"
    cookie.symlink_to("old-random-cookie")
    saved_session = profile / "chrome" / "Cookies"
    saved_session.write_bytes(b"synthetic saved sign-in")
    probes = []

    def dead(pid, sig):
        probes.append((pid, sig))
        raise ProcessLookupError(errno.ESRCH, "No such process")

    monkeypatch.setattr(connections.os, "kill", dead)
    assert connections.profile_locked(profile) is False
    assert probes == [(12345, 0)]
    assert lock.readlink() == Path("test-machine.local-12345")
    assert (profile / "chrome" / "SingletonSocket").readlink() == socket_file
    assert cookie.readlink() == Path("old-random-cookie")
    assert socket_file.read_bytes() == b"left after crash"
    assert saved_session.read_bytes() == b"synthetic saved sign-in"


def test_live_local_browser_stays_locked(profile, monkeypatch):
    add_lock(profile)
    probes = []
    monkeypatch.setattr(connections.os, "kill", lambda pid, sig: probes.append((pid, sig)))
    assert connections.profile_locked(profile) is True
    assert probes == [(12345, 0)]


@pytest.mark.parametrize("error", [
    PermissionError(errno.EPERM, "Permission denied"),
    OSError(errno.EIO, "Cannot inspect process"),
])
def test_uninspectable_process_remains_locked(profile, monkeypatch, error):
    add_lock(profile)

    def unavailable(*_):
        raise error

    monkeypatch.setattr(connections.os, "kill", unavailable)
    assert connections.profile_locked(profile) is True


@pytest.mark.parametrize("target", [
    "another-machine.local-12345",
    "test-machine.local", "test-machine.local-zero", "test-machine.local-0",
    "test-machine.local--1", "test-machine.local-012345",
    "test-machine.local-2147483648", "test-machine.local-9999999999999999999999",
    "test-machine.local-１２３４５", "/tmp/test-machine.local-12345",
])
def test_foreign_or_malformed_lock_is_not_probed_or_reclaimed(profile, target):
    add_lock(profile, target)
    assert connections.profile_locked(profile) is True


@pytest.mark.parametrize("name", ["SingletonSocket", "SingletonCookie"])
def test_orphan_marker_without_owner_evidence_stays_locked(profile, name):
    (profile / "chrome" / name).symlink_to("unknown-target")
    assert connections.profile_locked(profile) is True


def test_legacy_regular_lock_file_stays_locked(profile):
    (profile / "chrome" / "SingletonLock").write_text("legacy lock")
    assert connections.profile_locked(profile) is True


def test_new_owner_during_process_probe_is_not_treated_as_stale(profile, monkeypatch):
    lock = add_lock(profile)

    def changed(*_):
        lock.unlink()
        lock.symlink_to("test-machine.local-12346")
        raise ProcessLookupError(errno.ESRCH, "No such process")

    monkeypatch.setattr(connections.os, "kill", changed)
    assert connections.profile_locked(profile) is True
    assert lock.readlink() == Path("test-machine.local-12346")


def test_unreadable_owner_is_not_reclaimed(profile, monkeypatch):
    add_lock(profile)

    def denied(*_):
        raise PermissionError(errno.EACCES, "Cannot read owner")

    monkeypatch.setattr(connections.os, "readlink", denied)
    assert connections.profile_locked(profile) is True


def test_uninspectable_marker_is_not_treated_as_absent(profile, monkeypatch):
    original = Path.lstat

    def denied(path, *args, **kwargs):
        if path == profile / "chrome" / "SingletonLock":
            raise PermissionError(errno.EACCES, "Cannot inspect marker")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", denied)
    assert connections.profile_locked(profile) is True


def test_a_dead_browser_that_wrote_this_machines_other_name_is_not_a_foreign_owner(profile, monkeypatch):
    """Chrome wrote the Bonjour name; gethostname() now answers with the computer name."""
    add_lock(profile, target="Soujanya-Mac.local-41602")
    monkeypatch.setattr(connections, "local_hostnames",
                        lambda: {"test-machine.local", "test-machine", "soujanya-mac.local", "soujanya-mac", "macbookpro"})

    def dead(pid, sig):
        raise ProcessLookupError(errno.ESRCH, "No such process")

    monkeypatch.setattr(connections.os, "kill", dead)
    assert connections.profile_locked(profile) is False
    lock = profile / "chrome" / "SingletonLock"
    lock.unlink()
    lock.symlink_to("someone-elses-laptop.local-41602")
    assert connections.profile_locked(profile) is True, "a name this machine never had is still foreign"


def test_local_hostnames_collect_every_name_macos_can_write(monkeypatch):
    class Done:
        def __init__(self, stdout):
            self.stdout = stdout
            self.returncode = 0

    answers = {"LocalHostName": "Soujanya-Mac\n", "ComputerName": "Soujanya Mac\n", "HostName": "HostName: not set\n",
               "hw.model": "MacBookPro18,1\n"}

    def fake_run(argv, **kwargs):
        return Done(answers[argv[-1]])

    monkeypatch.setattr(connections.subprocess, "run", fake_run)
    monkeypatch.setattr(connections.socket, "gethostname", lambda: "MacBookPro")
    names = connections.local_hostnames()
    assert {"macbookpro", "soujanya-mac", "soujanya-mac.local", "soujanya mac"} <= names
    assert not any("not set" in name for name in names)

    def broken(argv, **kwargs):
        raise OSError("no scutil here")

    monkeypatch.setattr(connections.subprocess, "run", broken)
    assert connections.local_hostnames() == {"macbookpro"}


def test_failed_hostname_command_output_is_not_a_hostname(monkeypatch):
    from subprocess import CompletedProcess

    monkeypatch.setattr(connections.socket, "gethostname", lambda: "this-mac")
    monkeypatch.setattr(connections.subprocess, "run", lambda *a, **k:
                        CompletedProcess(a, 1, "AuthorizationCreate() failed: status = -60008", ""))
    assert connections.local_hostnames() == {"this-mac"}


def test_foreign_lock_error_does_not_claim_browser_is_running(profile, monkeypatch):
    from common.models import Settings

    add_lock(profile, "old-machine-7349")
    with pytest.raises(connections.BrowserProfileLocked) as error:
        connections.create_driver(Settings(browser_profile_dir=str(profile)))
    assert "old-machine" in str(error.value)
    assert "may be stale" in str(error.value)
    assert "already open" not in str(error.value)


def test_model_name_fallback_hostname_counts_as_local(monkeypatch):
    class Done:
        returncode = 0

        def __init__(self, stdout):
            self.stdout = stdout

    def fake_run(cmd, **_):
        if cmd[0] == "sysctl":
            return Done("MacBookPro18,1\n")
        return Done("Soujanya-Mac\n")

    monkeypatch.setattr(connections.socket, "gethostname", lambda: "Soujanya-Mac.local")
    monkeypatch.setattr(connections.subprocess, "run", fake_run)
    names = connections.local_hostnames()
    assert "macbookpro" in names
    assert "soujanya-mac" in names and "soujanya-mac.local" in names


class _Chrome:
    def __init__(self, service=None, options=None):
        self.quits = 0

    def quit(self):
        self.quits += 1


@pytest.fixture
def chrome(monkeypatch):
    from selenium import webdriver
    from common import browser

    monkeypatch.setattr(webdriver, "Chrome", _Chrome)
    monkeypatch.setattr(browser, "chromedriver_service", lambda options: None)
    monkeypatch.setattr(browser, "_configure_driver", lambda driver: driver)
    monkeypatch.setattr(browser, "_position_visible_window", lambda driver, settings: driver)
    monkeypatch.setattr(connections, "chrome_binary", lambda: "")


def test_a_runs_browser_holds_the_run_lease_until_it_quits(profile, chrome):
    """Studio reads the lease to keep its tabs out of a bot's window; a second run's browser never starts."""
    from common.models import Settings

    settings = Settings(browser_profile_dir=str(profile))
    driver = connections.create_driver(settings, run_lease=True)
    assert connections.run_active(profile) is True
    with pytest.raises(connections.BrowserProfileLocked):
        connections.create_driver(settings, run_lease=True)
    driver.quit()
    driver.quit()
    assert driver.quits == 2
    assert connections.run_active(profile) is False


def test_the_connections_browser_takes_no_run_lease(profile, chrome):
    from common.models import Settings

    connections.create_driver(Settings(browser_profile_dir=str(profile)))
    assert connections.run_active(profile) is False
