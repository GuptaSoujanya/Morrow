import sqlite3
import subprocess
import sys
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pytest

from common import ledger
from common.models import ApplyResult, ApplyStatus, Settings
from pipeline import native_budget
from sites_bot import platforms


DAY = date(2026, 11, 4)
MIDNIGHT = datetime.combine(DAY, time.min).astimezone(timezone.utc)
NOW = MIDNIGHT + timedelta(hours=1)


class LedgerClock(datetime):
    @classmethod
    def now(cls, tz: timezone | None = None) -> datetime:
        return NOW.astimezone(tz) if tz is not None else NOW.astimezone().replace(tzinfo=None)


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    result = Settings(db_path=str(tmp_path / "applications.db"), platforms="hirist")
    monkeypatch.setattr(native_budget.config, "load_settings", lambda _: result)
    monkeypatch.setattr(ledger, "datetime", LedgerClock)
    return result


def test_snapshot_counts_unique_jobs_across_boards_within_local_midnights(
    settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    next_midnight = datetime.combine(DAY + timedelta(days=1), time.min).astimezone(timezone.utc)
    with ledger.open_ledger(settings) as book:
        monkeypatch.setattr(ledger, "_now", lambda: (MIDNIGHT - timedelta(microseconds=1)).isoformat())
        book.record_attempt(ApplyResult("naukri:previous", "", ApplyStatus.APPLIED, quota_consumed=True))
        monkeypatch.setattr(ledger, "_now", lambda: MIDNIGHT.isoformat())
        for attempt in (
            ApplyResult("1", "https://example.test/a", ApplyStatus.APPLIED, quota_consumed=True),
            ApplyResult("1", "https://example.test/b", ApplyStatus.APPLIED, quota_consumed=True),
            ApplyResult("2", "https://example.test/a", ApplyStatus.APPLIED, quota_consumed=True),
            ApplyResult("3", "", ApplyStatus.APPLIED, detail="dry_run_no_navigation_or_click"),
            ApplyResult("hirist:1", "", ApplyStatus.APPLIED_PLATFORM),
            ApplyResult("hirist:1", "", ApplyStatus.APPLIED_PLATFORM),
            ApplyResult("hirist:2", "", ApplyStatus.APPLIED_PLATFORM, detail="dry_run"),
            ApplyResult("hirist:3", "", ApplyStatus.ALREADY_APPLIED),
            ApplyResult("cutshort:1", "", ApplyStatus.APPLIED_PLATFORM),
            ApplyResult("wellfound:1", "", platforms.DRY_RUN),
            ApplyResult("careers:1", "", ApplyStatus.APPLIED_EXTERNAL),
            ApplyResult("startup:1", "", ApplyStatus.APPLIED_EXTERNAL),
            ApplyResult("startup:2", "", ApplyStatus.APPLIED_PLATFORM),
        ):
            book.record_attempt(attempt)
        monkeypatch.setattr(ledger, "_now", lambda: (next_midnight - timedelta(microseconds=1)).isoformat())
        book.record_attempt(ApplyResult("instahyre:1", "", ApplyStatus.APPLIED_PLATFORM))
        monkeypatch.setattr(ledger, "_now", next_midnight.isoformat)
        book.record_attempt(ApplyResult("wellfound:next", "", ApplyStatus.APPLIED_PLATFORM))

    snapshot = native_budget.read_snapshot("synthetic.env", DAY)

    assert snapshot.total == 5
    boards = ("naukri", "hirist", "cutshort", "instahyre", "wellfound", "startup", "careers")
    assert [snapshot.count(board) for board in boards] == [2, 1, 1, 1, 0, 0, 0]


@pytest.mark.parametrize(("target", "limit", "expected"), [
    (4, 3, (3, 2, 3)),
    (0, 0, (0, 0, 0)),
    (None, None, (49, 99, 100)),
])
def test_configured_limits_are_absolute_and_risky_boards_have_no_headroom(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, target: int | None, limit: int | None,
    expected: tuple[int, int, int],
) -> None:
    configured = replace(settings, target_applications=target, platform_limit=limit)
    monkeypatch.setattr(native_budget.config, "load_settings", lambda _: configured)
    monkeypatch.setitem(platforms.BOARDS, "cutshort", replace(platforms.BOARDS["cutshort"], risky=True))
    with ledger.open_ledger(configured) as book:
        book.record_attempt(ApplyResult("1", "", ApplyStatus.APPLIED, quota_consumed=True))
        book.record_attempt(ApplyResult("hirist:1", "", ApplyStatus.APPLIED_PLATFORM))
        book.record_attempt(ApplyResult("cutshort:1", "", ApplyStatus.APPLIED_PLATFORM))

    snapshot = native_budget.read_snapshot(None, DAY)

    assert tuple(snapshot.headroom(board) for board in ("naukri", "hirist", "instahyre")) == expected
    assert snapshot.count("cutshort") == 1
    assert snapshot.headroom("cutshort") == snapshot.headroom("startup") == 0


@pytest.mark.parametrize(("daily_quota", "expected"), [(100, 1), (45, 0), (0, 1)])
def test_rolling_quota_includes_unconfirmed_debits_from_previous_local_date(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, daily_quota: int, expected: int,
) -> None:
    configured = replace(settings, daily_quota=daily_quota, target_applications=None)
    monkeypatch.setattr(native_budget.config, "load_settings", lambda _: configured)
    with ledger.open_ledger(configured) as book:
        debit = ApplyResult("unfinished", "", ApplyStatus.CHATBOT_TIMEOUT, quota_consumed=True)
        monkeypatch.setattr(ledger, "_now", lambda: (NOW - timedelta(hours=25)).isoformat())
        book.record_attempt(debit)
        monkeypatch.setattr(ledger, "_now", lambda: (NOW - timedelta(hours=2)).isoformat())
        for _ in range(49):
            book.record_attempt(debit)

    snapshot = native_budget.read_snapshot(None, DAY)

    assert snapshot.count("naukri") == 0
    assert snapshot.headroom("naukri") == expected


def test_naukri_calendar_cap_applies_even_when_rolling_window_is_empty(
    settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    historical_day = DAY - timedelta(days=2)
    then = datetime.combine(historical_day, time(12)).astimezone(timezone.utc)
    configured = replace(settings, daily_quota=100, target_applications=100)
    monkeypatch.setattr(native_budget.config, "load_settings", lambda _: configured)
    monkeypatch.setattr(ledger, "_now", then.isoformat)
    with ledger.open_ledger(configured) as book:
        for index in range(50):
            book.record_attempt(ApplyResult(str(index), "", ApplyStatus.APPLIED, quota_consumed=True))

    snapshot = native_budget.read_snapshot(None, historical_day)

    assert snapshot.count("naukri") == 50
    assert snapshot.headroom("naukri") == 0


def test_corrupt_ledger_never_returns_headroom(settings: Settings) -> None:
    Path(settings.db_path).write_bytes(b"not a SQLite database")

    with pytest.raises(sqlite3.DatabaseError):
        native_budget.read_snapshot(None, DAY)


def test_admission_is_nonblocking_and_shared_by_coordinator_processes(
    settings: Settings, tmp_path: Path,
) -> None:
    probe = (
        "import sys\n"
        "from common.models import Settings\n"
        "from pipeline import native_budget\n"
        "native_budget.config.load_settings = lambda _: Settings(db_path=sys.argv[1])\n"
        "with native_budget.admission('other.env') as admitted:\n"
        "    print(admitted)\n"
    )

    def coordinator(db_path: Path) -> str:
        return subprocess.run(
            [sys.executable, "-c", probe, str(db_path)], check=True, capture_output=True,
            text=True, timeout=10, cwd=Path(__file__).resolve().parents[2],
        ).stdout.strip()

    with native_budget.admission(None) as admitted:
        assert admitted
        assert coordinator(Path(settings.db_path)) == "False"
        assert coordinator(tmp_path / "other.db") == "True"
        with ledger.open_ledger(settings) as book:
            book.record_attempt(ApplyResult("hirist:1", "", ApplyStatus.APPLIED_PLATFORM))

    assert coordinator(Path(settings.db_path)) == "True"
