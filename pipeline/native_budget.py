"""Ledger-backed confirmation budgets and coordinator admission for Daily Flow."""

import os
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from sqlite3 import DataError, Row
from stat import S_ISREG
from types import MappingProxyType
from typing import Final

from common import config, os_compat
from common.ledger import Ledger, open_ledger
from common.models import ApplyStatus
from naukri_bot.quota import NAUKRI_ACCOUNT_QUOTA, effective_quota

DAILY_TARGET: Final = 100


@dataclass(frozen=True, slots=True)
class NativeSnapshot:
    """All native board counts and per-board headroom, regardless of selection."""

    _counts: Mapping[str, int]
    _room: Mapping[str, int]

    @property
    def total(self) -> int:
        return sum(self._counts.values())

    def count(self, board: str) -> int:
        return self._counts.get(board, 0)

    def headroom(self, board: str) -> int:
        """Further confirmations this board can supply, before the aggregate target."""
        return self._room.get(board, 0)


class NativeLedgerPathError(OSError):
    """A path cannot safely identify a shared, on-disk ledger or its lock."""


def day_bounds(day: date) -> tuple[datetime, datetime]:
    """Return the inclusive start and exclusive end of a local day as UTC instants."""
    # Convert the two midnights separately so DST days aren't forced to 24 hours.
    start = datetime.combine(day, time.min).astimezone(timezone.utc)
    end = datetime.combine(day + timedelta(days=1), time.min).astimezone(timezone.utc)
    return start, end


def confirmed_counts(ledger: Ledger, day: date | tuple[datetime, datetime]) -> Mapping[str, int]:
    """Count distinct native job IDs within a local date or explicit UTC interval."""
    start, end = day_bounds(day) if isinstance(day, date) else day
    if start.utcoffset() != timedelta(0) or end.utcoffset() != timedelta(0) or start >= end:
        raise DataError("native budget bounds must be ordered UTC timestamps")
    return confirmed_counts_from_rows(ledger.applications_between(start.isoformat(), end.isoformat()))


def confirmed_counts_from_rows(rows: Iterable[Mapping[str, str | None] | Row]) -> Mapping[str, int]:
    from sites_bot.platforms import BOARDS

    jobs: dict[str, set[str]] = {board: set() for board in ("naukri", *BOARDS)}
    for row in rows:
        status = row["status"]
        if status not in (ApplyStatus.APPLIED, ApplyStatus.APPLIED_PLATFORM):
            continue
        detail = row["detail"]
        if detail is not None and not isinstance(detail, str):
            raise DataError("native confirmation detail is not text")
        if detail and detail.startswith("dry_run"):
            continue
        job_id = row["job_id"]
        if not isinstance(job_id, str) or not job_id:
            raise DataError("native confirmation has no job ID")
        if status == ApplyStatus.APPLIED:
            jobs["naukri"].add(job_id)
        else:
            board = job_id.partition(":")[0]
            if board in BOARDS:
                jobs[board].add(job_id)
    return {board: len(ids) for board, ids in jobs.items()}


def _ledger_path(db_path: str) -> Path:
    if db_path in ("", ":memory:"):
        raise NativeLedgerPathError("Daily Flow needs an on-disk ledger")
    path = Path(db_path).resolve()
    try:
        info = path.stat()
    except FileNotFoundError:
        return path  # First use: the Ledger will create the database.
    if not S_ISREG(info.st_mode) or info.st_nlink > 1:
        raise NativeLedgerPathError("Daily Flow needs a regular ledger file without hard links")
    return path


def read_snapshot(env: str | None, day: date) -> NativeSnapshot:
    """Read the day's native confirmations and current rolling quota, or raise.

    Settings and ledger errors propagate; callers must stop dispatch on failure.
    """
    from sites_bot.platforms import BOARDS

    settings = config.load_settings(env)
    _ledger_path(settings.db_path)
    with open_ledger(settings) as ledger:
        counts = confirmed_counts(ledger, day)
        rolling = ledger.quota_remaining(effective_quota(settings.daily_quota))

    naukri_cap = NAUKRI_ACCOUNT_QUOTA
    if settings.target_applications is not None:
        naukri_cap = min(naukri_cap, settings.target_applications)
    platform_cap = DAILY_TARGET
    if settings.platform_limit is not None:
        platform_cap = min(platform_cap, settings.platform_limit)
    room = {
        name: 0 if board.risky else max(0, platform_cap - counts[name])
        for name, board in BOARDS.items()
    }
    room["naukri"] = min(rolling, max(0, naukri_cap - counts["naukri"]))
    return NativeSnapshot(MappingProxyType(counts), MappingProxyType(room))


@contextmanager
def admission(env: str | None) -> Iterator[bool]:
    """Yield True holding the coordinator lease, or False immediately on contention.

    Other errors propagate. Child stages and standalone bots do not take this lock.
    """
    target = _ledger_path(config.load_settings(env).db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(f".{target.name}.daily-native.lock")
    descriptor = os_compat.open_no_follow(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if not S_ISREG(os.fstat(descriptor).st_mode):
            raise NativeLedgerPathError("Daily Flow needs a regular coordinator lock file")
        try:
            os_compat.lock(descriptor, blocking=False)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        # Keep the sidecar inode stable for other coordinators; close releases the lease.
        os.close(descriptor)
