"""On Windows the launcher still owns only the process tree it started, and installs a .cmd shim."""
import importlib.util
from pathlib import Path

import pytest

from common import os_compat

# pid: (parent pid, creation time). 10 is node, the group the launcher started at "100".
TABLE = {10: (1, 100), 11: (10, 110), 12: (11, 120), 20: (5, 50), 1: (0, 1), 5: (1, 5)}


@pytest.fixture
def launcher(tmp_path, monkeypatch):
    source = Path(__file__).resolve().parents[1] / 'scripts/morrow_launcher.py'
    spec = importlib.util.spec_from_file_location('morrow_launcher_windows_test', source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(os_compat, 'WINDOWS', True)
    module.table = dict(TABLE)
    monkeypatch.setattr(os_compat, 'process_parents', lambda: {pid: row[0] for pid, row in module.table.items()})
    monkeypatch.setattr(module, 'process_started', lambda pid: str(module.table[pid][1]) if pid in module.table else '')
    clock = [0.0]
    monkeypatch.setattr(module.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(module.time, 'sleep', lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(module, 'ROOT', tmp_path / 'checkout')
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path / 'home'))
    return module


def test_the_tree_below_node_is_the_group_and_nothing_else(launcher):
    assert launcher.in_group(11, 10) and launcher.in_group(12, 10)
    assert not launcher.in_group(20, 10)
    assert sorted(launcher.windows_group(10, '100')) == [10, 11, 12]
    with pytest.raises(ProcessLookupError):
        launcher.in_group(99, 10)


def test_the_server_stays_owned_after_node_exits_even_when_its_pid_is_reused(launcher):
    del launcher.table[10]
    assert launcher.in_group(11, 10, leader_started='100')
    launcher.table[10] = (5, 500)  # an unrelated, younger process now has node's PID
    launcher.table[40] = (10, 600)  # and a child of its own
    assert launcher.in_group(11, 10, leader_started='100')
    assert not launcher.in_group(40, 10, leader_started='100')
    assert sorted(launcher.windows_group(10, '100')) == [11, 12]


def test_stop_asks_with_ctrl_break_then_ends_only_what_is_left(launcher, monkeypatch):
    breaks, ended = [], []
    def ctrl_break(group, via=None):
        breaks.append((group, via))
        for pid in (12, 11):  # the server shuts down and takes its child with it
            launcher.table.pop(pid)
        return True
    monkeypatch.setattr(os_compat, 'send_ctrl_break', ctrl_break)
    monkeypatch.setattr(os_compat, 'terminate', lambda pid: ended.append(pid) or launcher.table.pop(pid))
    launcher.stop_group(10)
    assert breaks == [(10, 11)] and ended == [10]
    assert launcher.time.monotonic() >= launcher.STOP_TIMEOUT  # node was ended only after its grace period


def test_stop_ends_the_group_when_it_cannot_be_asked(launcher, monkeypatch):
    ended = []
    monkeypatch.setattr(os_compat, 'send_ctrl_break', lambda group, via=None: False)
    monkeypatch.setattr(os_compat, 'terminate', lambda pid: ended.append(pid) or launcher.table.pop(pid))
    launcher.stop_group(10)
    assert sorted(ended) == [10, 11, 12] and 20 in launcher.table


def test_install_writes_a_shim_and_repoints_only_one_from_another_checkout(launcher, capsys):
    target = launcher.Path.home() / '.local/bin/morrow.cmd'
    assert launcher.main(['install']) == 0
    shim = target.read_bytes()
    assert shim == ('@echo off\r\n"%s" %%*\r\n' % (launcher.ROOT / 'scripts' / 'morrow.cmd')).encode()
    assert launcher.main(['install']) == 0 and target.read_bytes() == shim
    target.write_bytes(b'@echo off\r\n"C:\\old\\checkout\\scripts\\morrow.cmd" %*\r\n')
    assert launcher.main(['install']) == 0 and target.read_bytes() == shim
    assert 'C:\\old\\checkout' in capsys.readouterr().out
    target.write_bytes(b'@echo off\r\necho something else\r\n')
    assert launcher.main(['install']) == 1
    assert target.read_bytes() == b'@echo off\r\necho something else\r\n'
