from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from openpyxl.worksheet.worksheet import Worksheet

openpyxl = pytest.importorskip("openpyxl")

from outreach_tracker.workbook import (
    SkippedEnrichmentWarning,
    TrackerRow,
    WorkbookFormatError,
    update_workbook,
)


@pytest.fixture
def attempt() -> TrackerRow:
    return TrackerRow(
        key="attempt-1",
        date=date(2026, 2, 3),
        company="Example Labs",
        role="Engineer",
        platform="Example Board",
        job_url="https://example.test/jobs/42",
        contact_email="original@example.test",
        email_source="Example posting",
        application_status="Submitted",
        diagnose_status="Review needed",
        linkedin_draft="Hello from the initial draft.",
    )


def _columns(sheet: Worksheet) -> Mapping[str, int]:
    return {
        title: column
        for column, title in enumerate(next(sheet.values), start=1)
        if isinstance(title, str)
    }


def test_generated_workbook_stores_the_application_date(
    tmp_path: Path, attempt: TrackerRow
) -> None:
    path = tmp_path / "tracker.xlsx"

    update_workbook(path, [attempt])

    with closing(openpyxl.load_workbook(path)) as book:
        sheet = book["Applications"]
        cell = sheet.cell(2, _columns(sheet)["Date"])
        assert cell.is_date
        assert cell.value in (attempt.date, datetime.combine(attempt.date, time.min))


@pytest.mark.parametrize(
    "dropdown_spec",
    [
        ("Diagnose status", {"No diagnosis", "Review needed", "Follow-up suggested"}),
        ("Outreach status", {"Not started", "Draft ready", "Sent", "Replied", "Follow up", "Closed"}),
    ],
)
def test_generated_status_cell_has_its_own_dropdown(
    tmp_path: Path, attempt: TrackerRow, dropdown_spec: tuple[str, set[str]]
) -> None:
    path = tmp_path / "tracker.xlsx"
    header, choices = dropdown_spec

    update_workbook(path, [attempt])

    with closing(openpyxl.load_workbook(path)) as book:
        sheet = book["Applications"]
        coordinate = sheet.cell(2, _columns(sheet)[header]).coordinate
        (dropdown,) = [rule for rule in sheet.data_validations.dataValidation if coordinate in rule]
        assert dropdown.type == "list"
        assert not dropdown.hide_drop_down
        assert dropdown.formula1 is not None
        assert set(dropdown.formula1.strip('"').split(",")) == choices


def test_imported_formula_like_values_are_saved_as_literal_text(
    tmp_path: Path, attempt: TrackerRow
) -> None:
    path = tmp_path / "tracker.xlsx"
    attempt = replace(attempt, company="=1+1", linkedin_draft='="Hello"')

    update_workbook(path, [attempt])

    with closing(openpyxl.load_workbook(path, data_only=False)) as book:
        sheet = book["Applications"]
        columns = _columns(sheet)
        for header, value in (("Company", attempt.company), ("LinkedIn DM", attempt.linkedin_draft)):
            cell = sheet.cell(2, columns[header])
            assert cell.value == value
            assert cell.data_type == "s"


@pytest.mark.parametrize("options", [{}, {"fill_missing_emails": True}], ids=["default", "opt-in"])
def test_refresh_preserves_manual_edits_and_intentional_clears(
    tmp_path: Path, attempt: TrackerRow, options: dict[str, bool]
) -> None:
    path = tmp_path / "tracker.xlsx"
    cleared_attempt = replace(attempt, key="attempt-to-clear")
    update_workbook(path, [attempt, cleared_attempt])
    edits = {
        "Outreach status": "Sent",
        "Contact email": "edited@example.test",
        "Email source": attempt.email_source,
        "LinkedIn DM": "Edited message",
        "Notes": "Sent a tailored introduction.",
    }
    clears = {
        "Outreach status": "Replied", "Contact email": None, "Email source": attempt.email_source,
        "LinkedIn DM": None, "Notes": None,
    }
    with closing(openpyxl.load_workbook(path)) as book:
        sheet = book["Applications"]
        columns = _columns(sheet)
        sheet.cell(3, columns["Notes"]).value = "Old note to remove"
        book.create_sheet("Scratch")["A1"] = "Keep this separate sheet."
        book.save(path)

    with closing(openpyxl.load_workbook(path)) as book:
        sheet = book["Applications"]
        columns = _columns(sheet)
        for number, values in ((2, edits), (3, clears)):
            for header, value in values.items():
                sheet.cell(number, columns[header]).value = value
        book.save(path)

    with pytest.warns(SkippedEnrichmentWarning):
        update_workbook(
            path,
            (
                replace(row, contact_email="refresh@example.test", email_source="New posting",
                        linkedin_draft="Refreshed suggestion")
                for row in (attempt, cleared_attempt)
            ),
            **options,
        )

    with closing(openpyxl.load_workbook(path)) as book:
        sheet = book["Applications"]
        columns = _columns(sheet)
        for number, values in ((2, edits), (3, clears)):
            assert {header: sheet.cell(number, columns[header]).value for header in values} == values
        assert book["Scratch"]["A1"].value == "Keep this separate sheet."


def test_refresh_backfills_only_complete_email_pairs_after_opt_in(
    tmp_path: Path, attempt: TrackerRow
) -> None:
    path = tmp_path / "tracker.xlsx"
    no_source = replace(attempt, key="no-source", email_source=" ")
    no_email = replace(attempt, key="no-email", contact_email=" ")
    incoming = [attempt, no_source, no_email]
    update_workbook(path, [replace(row, contact_email="", email_source="") for row in incoming])
    incoming[0] = replace(attempt, linkedin_draft="New suggestion")

    with pytest.warns(SkippedEnrichmentWarning):
        update_workbook(path, incoming)

    with closing(openpyxl.load_workbook(path)) as book:
        sheet = book["Applications"]
        columns = _columns(sheet)
        assert sheet.cell(2, columns["Contact email"]).value is None
        assert sheet.cell(2, columns["Email source"]).value is None

    with pytest.warns(SkippedEnrichmentWarning, match=r"Contact email: 1\)"):
        update_workbook(path, incoming, fill_missing_emails=True)

    with closing(openpyxl.load_workbook(path)) as book:
        sheet = book["Applications"]
        columns = _columns(sheet)
        assert sheet.cell(2, columns["Contact email"]).value == attempt.contact_email
        assert sheet.cell(2, columns["Email source"]).value == attempt.email_source
        assert sheet.cell(2, columns["LinkedIn DM"]).value == attempt.linkedin_draft
        assert sheet.cell(2, columns["Outreach status"]).value == "Draft ready"
        for number in (3, 4):
            assert sheet.cell(number, columns["Contact email"]).value is None
            assert sheet.cell(number, columns["Email source"]).value is None


def test_refresh_updates_the_same_attempt_and_adds_a_distinct_attempt(
    tmp_path: Path, attempt: TrackerRow
) -> None:
    path = tmp_path / "tracker.xlsx"
    update_workbook(path, [attempt])
    changed = replace(attempt, role="Senior Engineer")
    second = replace(attempt, key="attempt-2", role="Staff Engineer")

    update_workbook(path, [changed, second])

    with closing(openpyxl.load_workbook(path)) as book:
        sheet = book["Applications"]
        columns = _columns(sheet)
        attempts = Counter(
            (cells[columns["Attempt ID"] - 1], cells[columns["Role"] - 1])
            for cells in sheet.iter_rows(min_row=2, values_only=True)
            if any(value is not None for value in cells)
        )
        assert attempts == Counter([(changed.key, changed.role), (second.key, second.role)])


def test_rejects_unrelated_workbook_with_mismatched_headers_without_overwriting(
    tmp_path: Path, attempt: TrackerRow
) -> None:
    path = tmp_path / "unrelated.xlsx"
    with closing(openpyxl.Workbook()) as book:
        sheet = book.active
        sheet.title = "Applications"
        sheet.append(["Reference", "Description"])
        sheet.append(["TEST-42", "Unrelated workbook contents"])
        book.save(path)
    original = path.read_bytes()

    with pytest.raises(WorkbookFormatError):
        update_workbook(path, [attempt])

    assert path.read_bytes() == original
