"""Final pipeline stage for supported applications on the pending careers list."""

import argparse
import logging
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from sqlite3 import Error as LedgerError
from typing import Final

from common import browser, config, ledger, llm, profile
from common.answers import AnswerEngine
from common.memory import day_bounds_utc
from common.models import ApplyStatus
from common.run import EXIT_CONFIG, EXIT_FAILED, EXIT_OK, configure_logging, outside_run_window
from common.shared_files import locked_file
from sites_bot import external

logger = logging.getLogger(__name__)
DAILY_LIMIT: Final = 10
MINIMUM_TARGET: Final = 5
PASS_ATTEMPT_LIMIT: Final = 10


def main(argv: Sequence[str] | None = None) -> int:
    """Run after all board drivers have released their browser profiles."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", metavar="PATH")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="skip all live careers work")
    parser.add_argument("--ignore-window", action="store_true")
    parser.add_argument("--date", type=date.fromisoformat, metavar="YYYY-MM-DD")
    args = parser.parse_args(argv)
    configure_logging(args.verbose)
    day = date.today()
    if args.date is not None and args.date != day:
        logger.error("Daily careers only runs for today's local date (%s).", day)
        return EXIT_CONFIG
    if args.dry_run:
        logger.info("Dry run: skipping live careers work.")
        return EXIT_OK
    try:
        settings = config.load_settings(args.env)
    except (ImportError, OSError, ValueError, TypeError) as exc:
        logger.error("Could not load careers settings: %s", exc)
        return EXIT_CONFIG
    if settings.dry_run or not settings.external_apply:
        logger.info("Daily careers skipped: dry run or EXTERNAL_APPLY is off.")
        return EXIT_OK
    closed = "" if args.ignore_window else outside_run_window(settings)
    if closed:
        logger.info("Daily careers skipped: %s.", closed)
        return EXIT_OK

    def allowed() -> bool:
        return (date.today() == day and (args.ignore_window or not outside_run_window(settings))
                and not llm.out_of_quota() and not llm.browser_quota())

    db_path = Path(settings.db_path)
    try:
        with locked_file(db_path.with_name(db_path.name + ".daily-careers")), ledger.open_ledger(settings) as book:
            start, end = day_bounds_utc(day)
            confirmed = sum(row["status"] == ApplyStatus.APPLIED_EXTERNAL for row in book.applications_between(start, end))
            remaining = max(0, DAILY_LIMIT - confirmed)
            if not remaining:
                logger.info("Daily careers budget exhausted: %d company-site confirmations today.", confirmed)
                return EXIT_OK
            cap = settings.external_apply_limit
            attempts = PASS_ATTEMPT_LIMIT if cap is None else min(PASS_ATTEMPT_LIMIT, cap)
            counts = {"tried": 0, "applied": 0}
            if attempts and allowed():
                candidate = profile.load_profile(settings)
                client = llm.build_client(settings)
                entries = external.ranked_pending_careers(settings, candidate, book, client)
                if not entries:
                    logger.info("No eligible pending career-site work; no browser opened.")
                elif allowed():
                    engine = AnswerEngine(book, client, candidate, settings)
                    pdf = external.resume_to_attach(settings, client, entries[0][0], no_tailor=True)
                    policy = external.CareerPass(entries, attempts, remaining, allowed)
                    if allowed():
                        driver = browser.create_driver(settings)
                        try:
                            counts = external.retry_pending(driver, settings, candidate, engine, book, pdf,
                                                            dry_run=False, career_pass=policy)
                        finally:
                            driver.quit()
            else:
                logger.info("No careers work attempted: attempt allowance, run window, or model quota is closed.")
            total = confirmed + counts["applied"]
            logger.info("Daily careers: %d attempted, %d newly confirmed, %d confirmed today (cap %d).",
                        counts["tried"], counts["applied"], total, DAILY_LIMIT)
            if total < MINIMUM_TARGET:
                logger.warning("Daily careers shortfall: %d below the target of %d confirmed applications.",
                               MINIMUM_TARGET - total, MINIMUM_TARGET)
    except profile.ProfileError as exc:
        logger.error("Could not load careers profile: %s", exc)
        return EXIT_CONFIG
    except (browser.BrowserError, external.WebDriverException, OSError, LedgerError) as exc:
        logger.error("Daily careers stopped: %s", exc)
        return EXIT_FAILED
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
