import sqlite3
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path

import pytest

from common import ledger, native_pass
from common.models import ApplyResult, ApplyStatus, Settings
from naukri_bot import cli
from pipeline import daily_boards
from sites_bot import platforms


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    value = Settings(db_path=str(tmp_path / 'native.db'), dry_run=False, daily_quota=2, platform_limit=100)
    monkeypatch.setattr(daily_boards.config, 'load_settings', lambda *_: value)
    return value


def test_board_pass_recounts_grant_and_all_boards_and_expires_in_worker(
    settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = datetime(2026, 11, 3, 10, tzinfo=timezone.utc)
    end = start + timedelta(days=1)
    now = start
    closed = False

    class Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return now.astimezone(tz)

    monkeypatch.setattr(daily_boards, 'datetime', Clock)
    monkeypatch.setattr(daily_boards, 'outside_run_window', lambda _: 'closed' if closed else '')
    monkeypatch.setattr(ledger, '_now', lambda: now.isoformat())

    def worker(flags: list[str], *, only: platforms.Board, native_budget: Callable[[], int]) -> int:
        nonlocal now, closed
        ctx = native_pass.current()
        assert ctx is not None and ctx.top_up and ctx.day == date(2026, 11, 4)
        assert only.name == 'hirist' and flags == ['--limit', '3']
        assert ctx.remaining is native_budget and ctx.remaining() == 3
        with ledger.open_ledger(settings) as db:
            db.record_attempt(ApplyResult('hirist:1', '', ApplyStatus.APPLIED_PLATFORM))
            assert ctx.remaining() == 2
            for n in range(98):
                db.record_attempt(ApplyResult(f'cutshort:{n}', '', ApplyStatus.APPLIED_PLATFORM))
        assert ctx.remaining() == 1
        closed = True
        assert ctx.remaining() == 0
        closed = False
        now = end
        assert ctx.remaining() == 0
        return 19

    monkeypatch.setattr(platforms, 'main', worker)
    assert daily_boards.main(['hirist', '--target', '50', '--grant', '3', '--top-up', '--budget-day', '2026-11-04',
                              '--budget-start', start.isoformat(), '--budget-end', end.isoformat()]) == 19
    assert native_pass.current() is None


def test_naukri_pass_rechecks_click_quota_and_propagates_unreadable_accounting(
    settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unreadable(*_):
        raise sqlite3.DatabaseError('unreadable')

    def worker(flags: list[str], *, native_only: bool) -> int:
        ctx = native_pass.current()
        assert native_only and ctx is not None and not ctx.top_up and ctx.day == date.today()
        assert ctx.remaining() == 2
        with ledger.open_ledger(settings) as db:
            db.record_attempt(ApplyResult('unfinished', '', ApplyStatus.CHATBOT_TIMEOUT, quota_consumed=True))
        assert ctx.remaining() == 1
        monkeypatch.setattr(daily_boards, 'confirmed_counts', unreadable)
        ctx.remaining()
        pytest.fail('accounting error did not reach the worker')

    monkeypatch.setattr(cli, 'main', worker)
    assert daily_boards.main(['naukri', '--target', '10', '--ignore-window']) == daily_boards.EXIT_FAILED
    assert native_pass.current() is None


def test_practice_worker_has_scoped_context_without_rolling_quota(
    settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ledger.Ledger, 'quota_remaining', lambda *_: pytest.fail('practice read live quota'))

    def worker(flags: list[str], *, native_only: bool) -> int:
        ctx = native_pass.current()
        assert native_only and ctx is not None and not ctx.top_up
        assert '--dry-run' in flags and ctx.remaining() == 3
        raise RuntimeError('synthetic worker failure')

    monkeypatch.setattr(cli, 'main', worker)
    with pytest.raises(RuntimeError, match='synthetic worker failure'):
        daily_boards.main(['naukri', '--target', '3', '--dry-run'])
    assert native_pass.current() is None
