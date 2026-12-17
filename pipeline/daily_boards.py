"""Run one native job-board application stage for the current local day."""

import argparse
import logging
import sqlite3
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta, timezone
from typing import Final

from common import config
from common.ledger import Ledger, open_ledger
from common.models import ApplyStatus
from common.run import EXIT_CONFIG, EXIT_FAILED, EXIT_OK, configure_logging
from naukri_bot.quota import NAUKRI_ACCOUNT_QUOTA, effective_quota

logger = logging.getLogger(__name__)
DAILY_TARGET: Final = 100


def allocate(boards: Sequence[str]) -> dict[str, int]:
    """Share the target evenly with Naukri, breaking ties in input order after Naukri."""
    names = tuple(dict.fromkeys(("naukri", *boards)))
    share, extra = divmod(DAILY_TARGET, len(names))
    targets = {name: share + (index < extra) for index, name in enumerate(names)}
    targets["naukri"] = min(targets["naukri"], NAUKRI_ACCOUNT_QUOTA)
    return targets


def _confirmed(ledger: Ledger, board: str, day: date) -> int:
    start = datetime.combine(day, time.min).astimezone(timezone.utc).isoformat()
    end = datetime.combine(day + timedelta(days=1), time.min).astimezone(timezone.utc).isoformat()
    rows = ledger.applications_between(start, end)
    if board == "naukri":
        return sum(
            row["status"] == ApplyStatus.APPLIED
            and not (row["detail"] or "").startswith("dry_run")
            for row in rows
        )
    return sum(
        row["status"] == ApplyStatus.APPLIED_PLATFORM and row["job_id"].partition(":")[0] == board
        for row in rows
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Apply with today's remaining target; do not run a profile or company-site stage."""
    from sites_bot import platforms

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("board", choices=["naukri", *platforms.BOARDS])
    parser.add_argument("--target", required=True, type=int, help="today's total target for this board")
    parser.add_argument("--env", metavar="PATH")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--ignore-window", action="store_true")
    args = parser.parse_args(argv)
    if args.target < 0:
        parser.error("--target must be non-negative")

    configure_logging(args.verbose)
    board: str = args.board
    is_naukri = board == "naukri"
    platform = None if is_naukri else platforms.BOARDS[board]
    target = min(args.target, NAUKRI_ACCOUNT_QUOTA if is_naukri else DAILY_TARGET)
    day = date.today()
    try:
        settings = config.load_settings(args.env)
    except (ImportError, OSError, ValueError) as exc:
        logger.error("Could not load settings: %s", exc)
        return EXIT_CONFIG

    dry_run = args.dry_run or settings.dry_run
    flags: list[str] = []
    if args.env is not None:
        flags.extend(["--env", args.env])
    if dry_run:
        flags.append("--dry-run")
    if args.verbose:
        flags.append("-v")
    if args.ignore_window:
        flags.append("--ignore-window")

    try:
        with open_ledger(settings) as ledger:
            before = _confirmed(ledger, board, day)
            limit = max(0, target - before)
            configured = settings.target_applications if is_naukri else settings.platform_limit
            if configured is not None:
                limit = min(limit, configured)
            if is_naukri and not dry_run:
                limit = min(limit, ledger.quota_remaining(effective_quota(settings.daily_quota)))
            if platform is not None and platform.risky and not dry_run:
                logger.warning("%s: board terms prohibit automated applications", board)
                limit = 0

            def remaining() -> int:
                if date.today() != day:
                    return 0
                return max(0, before + limit - _confirmed(ledger, board, day))

            exit_code = EXIT_OK
            initial_remaining = min(limit, remaining()) if limit > 0 else 0
            if initial_remaining > 0:
                flags.extend(["--limit", str(initial_remaining)])
                if is_naukri:
                    from naukri_bot import cli

                    exit_code = cli.main(flags, native_only=True)
                else:
                    exit_code = platforms.main(flags, only=platform, native_budget=remaining)

            confirmed = _confirmed(ledger, board, day)
            shortfall = max(0, target - confirmed)
            log = logger.warning if shortfall else logger.info
            log(
                "%s %s%s: %d/%d native applications confirmed today; shortfall %d",
                day, board, " (dry run)" if dry_run else "", confirmed, target, shortfall,
            )
            return exit_code
    except sqlite3.Error:
        logger.error("%s: unable to account for today's native applications", board)
        return EXIT_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
