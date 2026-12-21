import sqlite3
import threading
from datetime import date
from pathlib import Path

import pytest

from common import ledger
from common.memory import DONE, Memory
from common.models import ApplyResult, ApplyStatus, Settings
from pipeline import native_budget, run


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    value = Settings(db_path=str(tmp_path / 'native.db'), dry_run=False, daily_quota=50,
                     target_applications=25, platform_limit=100, browser_profile_dir='')
    monkeypatch.setattr(run.config, 'load_settings', lambda *_: value)
    monkeypatch.setenv('PIPELINE_CONTAINERS', '0')
    monkeypatch.setattr(run.lanes_module, 'prepare', lambda site, _: {'BROWSER_PROFILE_DIR': site})
    monkeypatch.setattr(run, 'show', lambda *_: None)
    return value


def record(settings: Settings, board: str, start: int, end: int) -> None:
    status = ApplyStatus.APPLIED if board == 'naukri' else ApplyStatus.APPLIED_PLATFORM
    with ledger.open_ledger(settings) as db:
        for n in range(start, end):
            db.record_attempt(ApplyResult(f'{board}:{n}', 'https://example.test', status, quota_consumed=board == 'naukri'))


def native_stages(args, *boards: str) -> list[run.Stage]:
    args.today = args.date = date.today()
    return run.selected(run.build_stages(args, ['hirist', 'instahyre', 'cutshort', 'wellfound']),
                        [f'apply:{board}' for board in boards], [])


@pytest.mark.parametrize('route', ['process', 'container', 'one-bot'])
def test_partial_top_up_recounts_each_grant_in_the_original_lane_before_reports(
    route: str, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    args = run.parse_args(['--env', 'synthetic.env', '-v', '--ignore-window', '--bots',
                           '1' if route == 'one-bot' else '3'])
    args.containers = route == 'container'
    stages = native_stages(args, 'naukri', 'hirist', 'instahyre')
    record(settings, 'hirist', 0, 4)
    record(settings, 'wellfound', 0, 6)
    memory = Memory(tmp_path / 'memory', args.date)
    report = tmp_path / 'tracker.txt'
    report.write_text('stale')
    memory.mark('tracker', DONE, outputs=[report])
    gate = threading.Barrier(3, timeout=5)
    calls: dict[str, list[tuple[int, int]]] = {board: [] for board in ('naukri', 'hirist', 'instahyre')}

    def dispatch(flags) -> int:
        board, flag, target, *options = flags
        assert flag == '--target' and options[:4] == ['--env', 'synthetic.env', '-v', '--ignore-window']
        grant_flag, grant, *bounds = options[4:]
        start, end = native_budget.day_bounds(memory.day)
        assert grant_flag == '--grant' and bounds == [
            '--budget-start', start.isoformat(), '--budget-end', end.isoformat(), '--budget-day', memory.day.isoformat(),
            *(['--top-up'] if calls[board] else []),
        ]
        with native_budget.admission(args.env) as admitted:
            assert not admitted
        calls[board].append((int(target), int(grant)))
        first = len(calls[board]) == 1
        if first and route != 'one-bot':
            gate.wait()
        if board != 'instahyre':
            # A top-up grant of five only yields two confirmations on Naukri.
            count = (4 if board == 'hirist' else 0) if first else 20
            record(settings, board, count, 22 if not first and board == 'naukri' else int(target))
        return run.EXIT_OK

    def isolated(lane, command, overrides, container) -> int:
        assert route != 'one-bot' and container == args.containers
        assert tuple(command[:2]) == ('pipeline.daily_boards', lane)
        assert overrides == ({} if container else {'BROWSER_PROFILE_DIR': lane})
        return dispatch(command[1:])

    def write_report() -> int:
        report.write_text(str(native_budget.read_snapshot(args.env, memory.day).total))
        return run.EXIT_OK

    monkeypatch.setattr(run.lanes_module, 'run_isolated', isolated)
    monkeypatch.setattr(run.daily_boards, 'main', dispatch if route == 'one-bot' else
                        lambda _: pytest.fail('bypassed selected lane'))
    stages.append(run.Stage('tracker', write_report, outputs=[report], final=True))

    with caplog.at_level('INFO', logger=run.__name__):
        assert run.run_day(args, stages, memory) == run.EXIT_OK
    assert calls == {'naukri': [(20, 20), (25, 5)], 'hirist': [(20, 16), (38, 18)], 'instahyre': [(20, 20)]}
    assert report.read_text() == '66'
    assert 'all boards today): 66/100 confirmed; shortfall 34' in caplog.text
    assert memory.planned() == [stage.name for stage in stages]
    assert memory.stage('apply:hirist')['attempts'] == 2


def test_top_up_splits_shortfall_across_remaining_willing_boards(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    args = run.parse_args(['--ignore-window', '--bots', '1'])
    stages = native_stages(args, 'naukri', 'hirist', 'instahyre', 'cutshort')
    memory = Memory(tmp_path / 'memory', args.date)
    top_ups: list[tuple[str, int]] = []

    def dispatch(flags: list[str]) -> int:
        board = flags[0]
        grant = int(flags[flags.index('--grant') + 1])
        target = int(flags[flags.index('--target') + 1])
        if '--top-up' in flags:
            top_ups.append((board, grant))
        if board != 'cutshort':
            record(settings, board, target - grant, target)
        return run.EXIT_OK

    monkeypatch.setattr(run.daily_boards, 'main', dispatch)
    assert run.run_day(args, stages, memory) == run.EXIT_OK
    assert top_ups == [('naukri', 5), ('hirist', 8), ('instahyre', 7)]
    assert native_budget.read_snapshot(args.env, memory.day).total == 80


@pytest.mark.parametrize(('prior_board', 'prior_count', 'granted'), [
    ('wellfound', 93, 7), ('instahyre', 55, 5),
])
def test_parallel_initial_grants_share_one_remaining_budget(
    prior_board, prior_count, granted, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    args = run.parse_args(['--ignore-window', '--bots', '2'])
    stages = native_stages(args, 'naukri', 'hirist', 'instahyre')
    record(settings, prior_board, 0, prior_count)
    calls = []

    def dispatch(lane, command, *_):
        calls.append((lane, int(command[3])))
        record(settings, lane, 0, int(command[3]))
        return run.EXIT_OK

    monkeypatch.setattr(run.lanes_module, 'run_isolated', dispatch)
    memory = Memory(tmp_path / 'memory', args.date)
    assert run.run_day(args, stages, memory) == run.EXIT_OK
    assert calls == [('naukri', granted)]
    assert native_budget.read_snapshot(args.env, memory.day).total == prior_count + granted


@pytest.mark.parametrize('stop', ['failed', 'paused', 'checkpoint', 'window', 'underfilled', 'accounting', 'recount', 'summary'])
def test_ineligible_or_unaudited_lanes_do_not_receive_top_ups_but_reports_run(
    stop: str, settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    args = run.parse_args(['continue', '--bots', '1'])
    stages = native_stages(args, 'naukri', 'hirist')
    memory = Memory(tmp_path / 'memory', args.date)
    calls = []
    if stop == 'checkpoint':
        memory.mark('apply:naukri', DONE)
        record(settings, 'naukri', 0, 20)

    def dispatch(flags):
        board = flags[0]
        calls.append(board)
        if board == 'naukri':
            record(settings, board, 0, 19 if stop == 'underfilled' else 20)
            return {'failed': run.EXIT_FAILED, 'paused': run.EXIT_QUOTA}.get(stop, run.EXIT_OK)
        return run.EXIT_OK

    if stop in ('accounting', 'recount', 'summary'):
        read = native_budget.read_snapshot

        def unreadable(env, day):
            if stop != 'accounting' and not calls:
                return read(env, day)
            raise sqlite3.DatabaseError('synthetic ledger error')
        monkeypatch.setattr(native_budget, 'read_snapshot', unreadable)
    monkeypatch.setattr(run, 'outside_run_window', lambda _: 'closed' if stop in ('window', 'summary') else None)
    monkeypatch.setattr(run.daily_boards, 'main', dispatch)
    stages.append(run.Stage('tracker', lambda: calls.append('tracker') or run.EXIT_OK, final=True))

    expected = run.EXIT_FAILED if stop in ('failed', 'accounting', 'recount', 'summary') else run.EXIT_OK
    assert run.run_day(args, stages, memory) == expected
    assert calls == (['tracker'] if stop == 'accounting' else
                     ['hirist', 'tracker'] if stop == 'checkpoint' else ['naukri', 'hirist', 'tracker'])
    if stop == 'summary':
        assert all(memory.is_done(s.name) for s in stages)


def test_contending_native_coordinator_cannot_reset_the_checkpoint(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    args = run.parse_args(['--fresh', '--bots', '1'])
    stages = native_stages(args, 'hirist')
    memory = Memory(tmp_path / 'memory', args.date)
    memory.mark('profile:hirist', DONE)
    checkpoint = memory.path.read_bytes()
    monkeypatch.setattr(run.daily_boards, 'main', lambda _: pytest.fail('dispatched without admission'))

    with native_budget.admission(args.env) as admitted:
        assert admitted
        assert run.run_day(args, stages, memory) == run.EXIT_FAILED
    assert memory.path.read_bytes() == checkpoint
