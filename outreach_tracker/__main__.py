"""Export the local application tracker workbook."""

import argparse
import os
import sqlite3
import stat
import sys
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile


def _error(message: str) -> int:
    print(f"outreach_tracker: {message}", file=sys.stderr)
    return 1


def _parse_date(value: str) -> date:
    if value == "today":
        return date.today()
    try:
        day = date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("use YYYY-MM-DD or 'today'") from exc
    if day.isoformat() != value:
        raise argparse.ArgumentTypeError("use YYYY-MM-DD or 'today'")
    return day


def _matches_date_scope(path: Path, history: Path, day: date) -> bool:
    from openpyxl import load_workbook
    from openpyxl.worksheet.worksheet import Worksheet

    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return path.name != history.name or path.parent.resolve() != history.parent.resolve()
    if not stat.S_ISREG(mode):
        return False
    try:
        if path.samefile(history):
            return False
    except FileNotFoundError:
        pass

    with path.open("rb") as stream, closing(load_workbook(stream)) as book:
        if "Applications" not in book.sheetnames:
            return False
        sheet = book["Applications"]
        if not isinstance(sheet, Worksheet) or sheet["A1"].value != "Date":
            return False
        for value, *rest in sheet.iter_rows(min_row=2, values_only=True):
            if value is None and all(cell is None for cell in rest):
                continue
            if isinstance(value, datetime):
                value = value.date()
            if value != day:
                return False
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m outreach_tracker", description=__doc__)
    parser.add_argument("--env", metavar="PATH", help="Path to a .env file.")
    parser.add_argument(
        "--date",
        type=_parse_date,
        metavar="YYYY-MM-DD|today",
        help="Export one local day (default: all history).",
    )
    parser.add_argument(
        "--research-emails",
        action="store_true",
        help="With --date, use the configured web research provider for companies missing a saved hiring email.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        metavar="PATH",
        help="Workbook path (default in reports: application-tracker.xlsx, "
             "or application-tracker-YYYY-MM-DD.xlsx with --date).",
    )
    args = parser.parse_args(argv)
    selected: date | None = args.date
    if args.research_emails and selected is None:
        parser.error("--research-emails requires --date")

    env: str | None = args.env
    db_path: Path | None = None
    if env is not None:
        try:
            from common.config import load_settings

            db_path = Path(load_settings(env).db_path)
        except (ImportError, OSError, ValueError, RuntimeError):
            return _error("Could not load tracker settings. Check --env and the project's base dependencies.")

    try:
        from common.paths import reports_dir, resolve

        override: Path | None = args.output
        configured_reports = os.getenv("REPORT_DIR")
        reports = resolve(configured_reports) if configured_reports else reports_dir()
        history = reports / "application-tracker.xlsx"
        if override is not None:
            output = override.expanduser()
        else:
            output = history if selected is None else reports / f"application-tracker-{selected.isoformat()}.xlsx"
    except (OSError, RuntimeError):
        return _error("Could not resolve the output location. Pass an explicit workbook path with --output.")
    if output.suffix.lower() != ".xlsx" or "\0" in str(output):
        return _error("Choose a valid workbook path ending in .xlsx with --output.")

    try:
        from openpyxl.utils.exceptions import IllegalCharacterError

        from .diagnostics import load_diagnose_summary
        from .sources import load_tracker_rows
        from .workbook import WorkbookFormatError, update_workbook
    except ImportError as exc:
        if exc.name and exc.name.split(".", 1)[0] in {"openpyxl", "et_xmlfile"}:
            return _error(
                "The workbook exporter needs openpyxl and its dependencies. "
                "From the project directory, run: python -m pip install -r requirements-tracker.txt"
            )
        return _error(
            "Could not load the tracker exporter. Check that the project and its base dependencies are installed."
        )

    try:
        rows = load_tracker_rows(day=selected, db_path=db_path)
    except ImportError:
        return _error("Could not load tracker settings. Check that the project's base dependencies are installed.")
    except FileNotFoundError:
        return _error("Application ledger not found. Check DB_PATH or MORROW_USER_DIR and make sure the ledger exists.")
    except (OSError, sqlite3.Error):
        return _error("Could not read the application ledger. Check that it is accessible and is a valid SQLite database.")

    try:
        if selected is not None and not _matches_date_scope(output, history, selected):
            return _error(
                f"Cannot refresh {selected}: the target is the all-history workbook or is not scoped to this date. "
                "Choose a new .xlsx path with --output."
            )
        if args.research_emails:
            try:
                from .contact_lookup import research_missing_emails
            except ImportError:
                print("Email research unavailable: check the project dependencies. Exporting saved rows.", file=sys.stderr)
            else:
                research_missing_emails(rows)
                try:
                    rows = load_tracker_rows(day=selected, db_path=db_path)
                except (OSError, sqlite3.Error):
                    return _error("Could not reload the application ledger after email research.")
                if selected is not None and not _matches_date_scope(output, history, selected):
                    return _error("The target workbook changed scope during research. Choose a new .xlsx path with --output.")
        output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        update_workbook(
            output, rows, summary=load_diagnose_summary(reports, day=selected),
            fill_missing_emails=args.research_emails,
        )
    except (WorkbookFormatError, IllegalCharacterError):
        return _error(
            "The workbook or source rows do not match the tracker format. "
            "Try a new .xlsx path with --output; if it still fails, check the ledger and saved Diagnose plan."
        )
    except (BadZipFile, KeyError, ParseError, ValueError):
        return _error("Could not read or write valid Excel data. Check the workbook or try a new .xlsx path with --output.")
    except OSError:
        return _error(
            "Could not access the workbook. Close it if open and check directory permissions, "
            "or choose another --output path."
        )

    print(f"Updated application tracker at {output} ({len(rows)} source rows).")
    if args.research_emails:
        missing = sum(not row.contact_email.strip() for row in rows)
        print(f"{missing} source rows still have no saved hiring email; missing addresses are left blank, not guessed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
