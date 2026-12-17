"""Local Excel persistence for ledger applications and manual outreach."""

from __future__ import annotations

import datetime as dt
import math
import os
import stat
import warnings
from collections import Counter
from collections.abc import Iterable
from contextlib import closing
from copy import copy
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Final
from urllib.parse import urlsplit

from openpyxl import Workbook, load_workbook
from openpyxl.cell.cell import Cell
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.worksheet import Worksheet

from .diagnostics import DiagnoseSummary


@dataclass(frozen=True, slots=True)
class TrackerRow:
    """A ledger attempt with optional initial contact and draft suggestions."""

    key: str
    date: dt.date
    company: str
    role: str
    platform: str
    job_url: str
    contact_email: str
    email_source: str
    application_status: str
    diagnose_status: str
    linkedin_draft: str
    job_id: str = ""
    apply_url: str = ""
    match_score: float | None = None
    employer_job_id: str = ""
    employer_job_url: str = ""


class WorkbookFormatError(ValueError):
    """The path, worksheet schema, or row data is unsuitable for the tracker."""


class SkippedEnrichmentWarning(UserWarning):
    """An import suggestion was skipped to protect possible intentional clears."""


_SHEET_TITLE: Final = "Applications"
_LAYOUT: Final = (
    ("Date", 14),
    ("Company", 25),
    ("Role", 30),
    ("Platform", 16),
    ("Job URL", 35),
    ("Application status", 23),
    ("Diagnose status", 24),
    ("Outreach status", 19),
    ("Contact name", 24),
    ("Contact email", 30),
    ("Email source", 25),
    ("LinkedIn URL", 32),
    ("LinkedIn DM", 58),
    ("Last contact date", 21),
    ("Notes", 42),
    ("Attempt ID", 20),
    ("Job ID", 24),
    ("Apply URL", 35),
    ("Match score", 16),
    ("Reference type", 28),
    ("Employer Job ID", 24),
    ("Employer Job URL", 35),
)
_HEADERS: Final = tuple(label for label, _ in _LAYOUT)
_COLUMN: Final = {label: col for col, label in enumerate(_HEADERS, start=1)}
_ID_COLUMN: Final = _COLUMN["Attempt ID"]
_LEGACY_WIDTHS: Final = (_COLUMN["Match score"], _ID_COLUMN)
_BOARD_PLATFORMS: Final = {"naukri", "hirist", "instahyre", "cutshort", "wellfound", "linkedin", "job board"}
_AMBER: Final = PatternFill("solid", fgColor="FFFFC000")
_GREEN: Final = PatternFill("solid", fgColor="FFC6EFCE")
_YELLOW: Final = PatternFill("solid", fgColor="FFFFEB9C")
_RED: Final = PatternFill("solid", fgColor="FFFFC7CE")
_NO_FILL: Final = PatternFill()
_NOT_STARTED: Final = "Not started"
_DRAFT_READY: Final = "Draft ready"
_OUTREACH: Final = (_NOT_STARTED, _DRAFT_READY, "Sent", "Replied", "Follow up", "Closed")
_DIAGNOSE: Final = ("No diagnosis", "Review needed", "Follow-up suggested")
_DATE_FORMAT: Final = "yyyy-mm-dd"
_MAX_TEXT: Final = 32_767
_MAX_ROW: Final = 1_048_576


def _set_value(cell: Cell, value: str | dt.date) -> None:
    """Write literal text, including values that Excel would recognize as formulas."""
    if isinstance(value, str):
        if len(value) > _MAX_TEXT:
            raise WorkbookFormatError(f"Text in {cell.coordinate} exceeds Excel's cell limit")
        cell.value = value or None
        if value:
            cell.data_type = "s"
    else:
        cell.value = value


def _applications(book: Workbook, *, new: bool) -> Worksheet:
    if new:
        sheet = book.create_sheet(_SHEET_TITLE)
        sheet.row_dimensions[1].height = 21
        existing = 0
    else:
        if _SHEET_TITLE not in book.sheetnames:
            raise WorkbookFormatError("Existing workbook has no Applications worksheet")
        sheet = book[_SHEET_TITLE]
        if not isinstance(sheet, Worksheet):
            raise WorkbookFormatError("Applications must be a worksheet")
        header = next(sheet.iter_rows(min_row=1, max_row=1, values_only=True))
        if header[:len(_HEADERS)] == _HEADERS and not any(v is not None for v in header[len(_HEADERS):]):
            return sheet
        for existing in _LEGACY_WIDTHS:
            if header[:existing] == _HEADERS[:existing] and all(v is None for v in header[existing:]):
                break
        else:
            raise WorkbookFormatError("Unrecognized Applications headers")
        if len(header) > existing:
            for number, extra in enumerate(sheet.iter_rows(min_row=2, min_col=existing + 1, values_only=True), 2):
                if any(v is not None for v in extra):
                    raise WorkbookFormatError(f"Applications row {number} contains data without a header")

    for column, label in enumerate(_HEADERS[existing:], start=existing + 1):
        cell = sheet.cell(1, column)
        _set_value(cell, label)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="25435C")
    for label, note in (
        ("Job ID", "ID of the saved listing. Amber marks a board-only ID, not a verified employer requisition."),
        ("Apply URL", "Saved application link. It may point to a board rather than the employer posting."),
        ("Match score", "Green: 75 or higher\nYellow: 50 to below 75\nRed: below 50\nNo fill: not scored"),
        ("Reference type", "Board only or Saved listing unless a verified employer ID or posting URL is recorded."),
        ("Employer Job ID", "Enter the requisition ID confirmed by the employer; otherwise leave blank."),
        ("Employer Job URL", "Enter the confirmed employer posting URL; otherwise leave blank."),
    ):
        cell = sheet.cell(1, _COLUMN[label])
        if cell.comment is None:
            cell.comment = Comment(note, "Morrow")
    return sheet


def _existing_ids(sheet: Worksheet) -> dict[str, int]:
    indexes: dict[str, int] = {}
    for number, cells in enumerate(sheet.iter_rows(min_row=2), start=2):
        if any(cell.value is not None for cell in cells[len(_HEADERS) :]):
            raise WorkbookFormatError(f"Applications row {number} contains data without a header")
        if all(cell.value is None for cell in cells):
            continue
        id_cell = cells[_ID_COLUMN - 1]
        key = id_cell.value
        if not isinstance(key, str) or not key.strip() or id_cell.data_type != "s":
            raise WorkbookFormatError(f"Applications row {number} needs a text attempt ID")
        if key in indexes:
            raise WorkbookFormatError(f"Duplicate attempt ID in Applications row {number}")
        indexes[key] = number
    return indexes


def _web_link(value: str) -> str | None:
    if not value or "\\" in value or any(c.isspace() or not c.isprintable() for c in value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme in ("http", "https") and url.hostname and url.username is None:
            _ = url.port  # urlsplit defers validation of malformed or out-of-range ports.
            return value
    except ValueError:
        pass
    return None


def _write_row(sheet: Worksheet, number: int, row: TrackerRow) -> None:
    """Refresh the ledger-owned cells only; status labels are mapped upstream."""
    if row.diagnose_status not in _DIAGNOSE:
        raise WorkbookFormatError(f"Applications row {number} has an unrecognized Diagnose status")
    for label, value in (
        ("Date", row.date),
        ("Company", row.company),
        ("Role", row.role),
        ("Platform", row.platform),
        ("Job URL", row.job_url),
        ("Application status", row.application_status),
        ("Diagnose status", row.diagnose_status),
        ("Job ID", row.job_id),
        ("Apply URL", row.apply_url),
    ):
        _set_value(sheet.cell(number, _COLUMN[label]), value)
    sheet.cell(number, _COLUMN["Date"]).number_format = _DATE_FORMAT
    sheet.cell(number, _COLUMN["Apply URL"]).hyperlink = _web_link(row.apply_url)
    for label, value in (("Employer Job ID", row.employer_job_id), ("Employer Job URL", row.employer_job_url)):
        if value.strip():
            _set_value(sheet.cell(number, _COLUMN[label]), value)
    score = row.match_score
    if score is None:
        fill = _NO_FILL
    elif not math.isfinite(score):
        raise WorkbookFormatError(f"Applications row {number} needs a finite Match score")
    else:
        fill = _GREEN if score >= 75 else _YELLOW if score >= 50 else _RED
    sheet.cell(number, _COLUMN["Match score"]).value = score
    for column in range(1, len(_HEADERS) + 1):
        if column != _ID_COLUMN:
            sheet.cell(number, column).fill = fill


def _refresh_reference(sheet: Worksheet, number: int) -> None:
    employer_id = sheet.cell(number, _COLUMN["Employer Job ID"]).value
    url = sheet.cell(number, _COLUMN["Employer Job URL"])
    link = _web_link(url.value) if isinstance(url.value, str) else None
    url.hyperlink = link
    platform = sheet.cell(number, _COLUMN["Platform"]).value
    if (employer_id is not None and str(employer_id).strip()) or link:
        reference = "Verified employer posting"
    elif isinstance(platform, str) and platform.strip().casefold() in _BOARD_PLATFORMS:
        reference = "Board only"
    else:
        reference = "Saved listing"
    _set_value(sheet.cell(number, _COLUMN["Reference type"]), reference)
    score_fill = copy(sheet.cell(number, _COLUMN["Match score"]).fill)
    for label in ("Reference type", "Employer Job ID", "Employer Job URL"):
        sheet.cell(number, _COLUMN[label]).fill = score_fill
    job_id = sheet.cell(number, _COLUMN["Job ID"])
    job_id.fill = _AMBER if reference == "Board only" and job_id.value is not None else score_fill


def _seed_manual_cells(sheet: Worksheet, number: int, row: TrackerRow) -> None:
    for label, value in (
        ("Attempt ID", row.key),
        ("Contact email", row.contact_email),
        ("Email source", row.email_source),
        ("LinkedIn DM", row.linkedin_draft),
        ("Outreach status", _DRAFT_READY if row.linkedin_draft.strip() else _NOT_STARTED),
    ):
        _set_value(sheet.cell(number, _COLUMN[label]), value)
    for label in ("Contact name", "Contact email", "LinkedIn URL", "LinkedIn DM", "Notes"):
        cell = sheet.cell(number, _COLUMN[label])
        cell.number_format = "@"
        if label in ("LinkedIn DM", "Notes"):
            cell.alignment = Alignment(wrap_text=True, vertical="top")
    sheet.cell(number, _COLUMN["Last contact date"]).number_format = _DATE_FORMAT


def _refresh_rows(sheet: Worksheet, rows: Iterable[TrackerRow], *, fill_missing_emails: bool) -> None:
    indexes = _existing_ids(sheet)
    seen: set[str] = set()
    skipped: Counter[str] = Counter()
    next_row = sheet.max_row + 1
    for input_number, row in enumerate(rows, start=1):
        if not row.key.strip():
            raise WorkbookFormatError(f"Missing attempt ID in input row {input_number}")
        if row.key in seen:
            raise WorkbookFormatError(f"Duplicate attempt ID in input row {input_number}")
        seen.add(row.key)
        number = indexes.get(row.key)
        if number is None:
            if next_row > _MAX_ROW:
                raise WorkbookFormatError("Applications has reached Excel's row limit")
            number = next_row
            next_row += 1
            _seed_manual_cells(sheet, number, row)
        else:
            if fill_missing_emails and row.contact_email.strip() and row.email_source.strip():
                email = sheet.cell(number, _COLUMN["Contact email"])
                source = sheet.cell(number, _COLUMN["Email source"])
                if email.value in (None, "") and source.value in (None, ""):
                    _set_value(email, row.contact_email)
                    _set_value(source, row.email_source)
            # Excel doesn't record whether a blank was never filled or later cleared.
            suggestions = (("Contact email", row.contact_email), ("LinkedIn DM", row.linkedin_draft))
            for label, incoming in suggestions:
                if incoming.strip() and sheet.cell(number, _COLUMN[label]).value in (None, ""):
                    skipped[label] += 1
        _write_row(sheet, number, row)
        _refresh_reference(sheet, number)

    # A dated import can omit rows that still need migration or have manual employer edits.
    for key in indexes.keys() - seen:
        _refresh_reference(sheet, indexes[key])

    if skipped:
        counts = ", ".join(f"{label}: {count}" for label, count in skipped.items())
        warnings.warn(
            f"Preserved blank outreach cells; skipped import suggestions ({counts}).",
            SkippedEnrichmentWarning,
            stacklevel=3,
        )


def _present(sheet: Worksheet) -> None:
    sheet.freeze_panes = "A2"
    for column, (_, width) in enumerate(_LAYOUT, start=1):
        sheet.column_dimensions[get_column_letter(column)].width = width
    id_letter = get_column_letter(_ID_COLUMN)
    sheet.column_dimensions[id_letter].hidden = True
    last_cell = f"{get_column_letter(len(_HEADERS))}{sheet.max_row}"
    sheet.auto_filter.ref = f"A1:{last_cell}"
    if sheet.auto_filter.sortState is not None:
        sheet.auto_filter.sortState.ref = f"A2:{last_cell}"

    for label, choices in (("Outreach status", _OUTREACH), ("Diagnose status", _DIAGNOSE)):
        column = get_column_letter(_COLUMN[label])
        target = f"{column}2:{column}{_MAX_ROW}"
        for validation in tuple(sheet.data_validations.dataValidation):
            if str(validation.sqref) == target:
                sheet.data_validations.dataValidation.remove(validation)
        validation = DataValidation(
            type="list",
            formula1='"' + ",".join(choices) + '"',
            showErrorMessage=True,
            errorTitle="Invalid status",
            error="Choose a status from the list.",
            allow_blank=True,
        )
        validation.add(target)
        sheet.add_data_validation(validation)


def _save_atomic(book: Workbook, path: Path, mode: int) -> None:
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            dir=path.parent, prefix=".outreach-", suffix=".xlsx", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            book.save(stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.chmod(mode)
        temporary.replace(path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _refresh_summary(book: Workbook, summary: DiagnoseSummary) -> None:
    marker = "MorrowTrackerDiagnoseV1"
    owned = [ws for ws in book.worksheets if ws.sheet_properties.codeName == marker]
    if len(owned) > 1:
        raise WorkbookFormatError("Multiple worksheets claim the tracker Diagnose summary")
    sheet = owned[0] if owned else book.create_sheet("Diagnose summary")
    sheet.sheet_properties.codeName = marker
    sheet.column_dimensions["A"].width = 23
    sheet.column_dimensions["B"].width = 85
    previous_end = sheet.max_row
    for number, (label, value) in enumerate(summary.rows(), start=1):
        _set_value(sheet.cell(number, 1), label)
        cell = sheet.cell(number, 2)
        _set_value(cell, value)
        cell.number_format = _DATE_FORMAT if isinstance(value, dt.date) else "@"
        cell.alignment = Alignment(wrap_text=True, vertical="top")
    for number in range(number + 1, previous_end + 1):
        if sheet.cell(number, 1).value not in ("Report date", "Today", "Week", "Code"):
            break
        sheet.cell(number, 1).value = sheet.cell(number, 2).value = None


def update_workbook(path: Path, rows: Iterable[TrackerRow], *, private: bool = True,
                    summary: DiagnoseSummary | None = None, fill_missing_emails: bool = False) -> None:
    """Refresh an XLSX by attempt ID without overwriting manual cells or dropping rows.

    New files use owner-only permissions (0600 on POSIX) unless opted out with
    ``private=False`` (0644). Updates retain the existing file's mode. The parent
    directory must already exist. Diagnose status must be a display label from
    the upstream mapping. Ambiguous blank suggestions produce a warning.
    With ``fill_missing_emails=True``, a verified email and its source may be
    backfilled together on an existing row only when both cells are blank.
    """
    if path.suffix.lower() != ".xlsx":
        raise WorkbookFormatError("Workbook path must have an .xlsx extension")
    try:
        current_mode = path.lstat().st_mode
    except FileNotFoundError:
        current_mode = None

    new = current_mode is None
    if current_mode is None:
        mode = 0o600 if private else 0o644
        book = Workbook(iso_dates=True)
        book.remove(book.worksheets[0])
    else:
        if not stat.S_ISREG(current_mode):
            raise WorkbookFormatError("Workbook path must be a regular file")
        mode = stat.S_IMODE(current_mode)
        with path.open("rb") as stream:
            book = load_workbook(stream)
        book.iso_dates = True

    with closing(book):
        sheet = _applications(book, new=new)
        _refresh_rows(sheet, rows, fill_missing_emails=fill_missing_emails)
        _present(sheet)
        if summary is not None:
            _refresh_summary(book, summary)
        _save_atomic(book, path, mode)
