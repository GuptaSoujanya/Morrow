"""Run one native job-board application stage for the current local day."""

import argparse
import logging
import sqlite3
from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone

from common import config, native_pass
from common.ledger import open_ledger
from common.run import EXIT_CONFIG, EXIT_FAILED, EXIT_OK, configure_logging, outside_run_window
from naukri_bot.quota import NAUKRI_ACCOUNT_QUOTA, effective_quota
from pipeline.native_budget import DAILY_TARGET, confirmed_counts, day_bounds

logger = logging.getLogger(__name__)


def allocate(boards: Sequence[str]) -> dict[str, int]:
    """Share the target evenly with Naukri, breaking ties in input order after Naukri."""
    names = tuple(dict.fromkeys(("naukri", *boards)))
    share, extra = divmod(DAILY_TARGET, len(names))
    targets = {name: share + (index < extra) for index, name in enumerate(names)}
    targets["naukri"] = min(targets["naukri"], NAUKRI_ACCOUNT_QUOTA)
    return targets


def _utc_timestamp(value: str) -> datetime:
    instant = datetime.fromisoformat(value)
    if instant.utcoffset() != timedelta(0):
        raise argparse.ArgumentTypeError("expected an ISO timestamp with UTC offset +00:00 or Z")
    return instant


def main(argv: Sequence[str] | None = None) -> int:
    """Apply with today's remaining target; do not run a profile or company-site stage."""
    from sites_bot import platforms

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("board", choices=["naukri", *platforms.BOARDS])
    parser.add_argument("--target", type=int, help="today's total target for this board")
    parser.add_argument("--grant", type=int, help="maximum additional confirmations for this worker")
    parser.add_argument("--top-up", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--budget-day", type=date.fromisoformat, help=argparse.SUPPRESS)
    parser.add_argument("--budget-start", type=_utc_timestamp, metavar="ISO", help="inclusive UTC start")
    parser.add_argument("--budget-end", type=_utc_timestamp, metavar="ISO", help="exclusive UTC end")
    parser.add_argument("--env", metavar="PATH")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--ignore-window", action="store_true")
    args = parser.parse_args(argv)
    if args.target is not None and args.target < 0:
        parser.error("--target must be non-negative")
    grant: int | None = args.grant
    day = date.today()
    if grant is None:
        if args.top_up or args.budget_day is not None:
            parser.error("--top-up and --budget-day require --grant")
        if args.budget_start is not None or args.budget_end is not None or args.target is None:
            parser.error("supply --target or a --grant with both budget bounds")
        bounds = day_bounds(day)
    else:
        if grant < 0 or args.budget_start is None or args.budget_end is None or args.budget_start >= args.budget_end:
            parser.error("--grant requires a non-negative count and ordered --budget-start and --budget-end")
        bounds = (args.budget_start, args.budget_end)
        day = args.budget_day or (bounds[0] + (bounds[1] - bounds[0]) / 2).date()

    configure_logging(args.verbose)
    board: str = args.board
    is_naukri = board == "naukri"
    platform = None if is_naukri else platforms.BOARDS[board]
    target = NAUKRI_ACCOUNT_QUOTA if is_naukri else DAILY_TARGET
    if args.target is not None:
        target = min(target, args.target)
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
            before = confirmed_counts(ledger, bounds)[board]
            if grant is not None:
                target = min(target, before + grant)
            limit = max(0, target - before)
            configured = settings.target_applications if is_naukri else settings.platform_limit
            if configured is not None:
                limit = min(limit, configured if grant is None else max(0, configured - before))
            if platform is not None and platform.risky and not dry_run:
                logger.warning("%s: board terms prohibit automated applications", board)
                limit = 0

            def remaining() -> int:
                if grant is None and date.today() != day:
                    return 0
                if grant is not None and not bounds[0] <= datetime.now(timezone.utc) < bounds[1]:
                    return 0
                if not dry_run and not args.ignore_window and outside_run_window(settings):
                    return 0
                counts = confirmed_counts(ledger, bounds)
                available = min(limit, before + limit - counts[board], DAILY_TARGET - sum(counts.values()))
                if is_naukri and not dry_run:
                    available = min(available, ledger.quota_remaining(effective_quota(settings.daily_quota)))
                return max(0, available)

            exit_code = EXIT_OK
            limit = remaining() if limit > 0 else 0
            if limit > 0:
                flags.extend(["--limit", str(limit)])
                with native_pass.scope(native_pass.NativePass(day, args.top_up, remaining)):
                    if is_naukri:
                        from naukri_bot import cli

                        exit_code = cli.main(flags, native_only=True)
                    else:
                        exit_code = platforms.main(flags, only=platform, native_budget=remaining)

            count = confirmed_counts(ledger, bounds)[board]
            shortfall = max(0, target - count)
            log = logger.warning if shortfall else logger.info
            log(
                "%s %s%s: %d/%d native applications confirmed today; shortfall %d",
                day if grant is None else f"[{bounds[0].isoformat()}, {bounds[1].isoformat()})",
                board, " (dry run)" if dry_run else "", count, target, shortfall,
            )
            return exit_code
    except sqlite3.Error:
        logger.error("%s: unable to account for today's native applications", board)
        return EXIT_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
