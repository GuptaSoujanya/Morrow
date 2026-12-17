from contextlib import closing
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

openpyxl = pytest.importorskip("openpyxl")

from outreach_tracker.workbook import TrackerRow, WorkbookFormatError, update_workbook


@pytest.fixture
def listing() -> TrackerRow:
    return TrackerRow(
        key="attempt-1", date=date(2026, 2, 3), company="Example Labs", role="Engineer",
        platform="Job board", job_url="", contact_email="", email_source="", application_status="Submitted",
        diagnose_status="No diagnosis", linkedin_draft="", job_id="00042", match_score=80,
        apply_url="https://example.test/listings/42",
    )


@pytest.mark.parametrize(("platform", "expected"), [
    (" Job board ", "Board only"), ("LINKEDIN", "Board only"),
    ("LinkedIn partner", "Saved listing"), ("Company site", "Saved listing"),
])
def test_saved_reference_is_not_an_employer_requisition(
    tmp_path: Path, listing: TrackerRow, platform: str, expected: str,
) -> None:
    path = tmp_path / "tracker.xlsx"
    update_workbook(path, [replace(listing, platform=platform)])
    with closing(openpyxl.load_workbook(path)) as book:
        headers, cells = book["Applications"].rows
        row = {h.value: c for h, c in zip(headers, cells, strict=True)}
        assert row["Reference type"].value == expected
        assert row["Job ID"].value == "00042"
        assert row["Apply URL"].hyperlink.target == listing.apply_url
        assert row["Employer Job ID"].value is row["Employer Job URL"].value is None
        assert row["Job ID"].fill.fgColor.rgb == ("FFFFC000" if expected == "Board only" else "FFC6EFCE")
        assert row["Reference type"].fill.fgColor.rgb == "FFC6EFCE"


def test_blank_source_preserves_manual_id_and_verified_link(tmp_path: Path, listing: TrackerRow) -> None:
    path = tmp_path / "tracker.xlsx"
    url = "https://careers.example.test/openings/7"
    update_workbook(path, [replace(listing, employer_job_url=url)])
    with closing(openpyxl.load_workbook(path)) as book:
        headers, cells = book["Applications"].rows
        row = {h.value: c for h, c in zip(headers, cells, strict=True)}
        assert row["Reference type"].value == "Verified employer posting"
        assert row["Employer Job ID"].value is None
        row["Employer Job ID"].value = "0007"
        book.save(path)

    update_workbook(path, [replace(listing, employer_job_id=" ")])
    with closing(openpyxl.load_workbook(path)) as book:
        headers, cells = book["Applications"].rows
        row = {h.value: c for h, c in zip(headers, cells, strict=True)}
        assert row["Employer Job ID"].value == "0007"
        assert row["Employer Job URL"].hyperlink.target == url
        assert row["Reference type"].value == "Verified employer posting"
        assert row["Job ID"].fill.fgColor.rgb == "FFC6EFCE"


def test_employer_link_guard_replaces_old_target(tmp_path: Path, listing: TrackerRow) -> None:
    path = tmp_path / "tracker.xlsx"
    update_workbook(path, [replace(listing, employer_job_url="https://example.test/job")])
    update_workbook(path, [replace(listing, employer_job_url="file:///private/job")])
    with closing(openpyxl.load_workbook(path)) as book:
        headers, cells = book["Applications"].rows
        row = {h.value: c for h, c in zip(headers, cells, strict=True)}
        assert row["Employer Job URL"].hyperlink is None
        assert row["Reference type"].value == "Board only"


def test_migrate_19_column_workbook_without_current_source(tmp_path: Path, listing: TrackerRow) -> None:
    path = tmp_path / "legacy.xlsx"
    with closing(openpyxl.Workbook()) as book:
        sheet = book.active
        sheet.title = "Applications"
        sheet.append(["Date", "Company", "Role", "Platform", "Job URL", "Application status", "Diagnose status",
                      "Outreach status", "Contact name", "Contact email", "Email source", "LinkedIn URL",
                      "LinkedIn DM", "Last contact date", "Notes", "Attempt ID", "Job ID", "Apply URL", "Match score"])
        sheet.append([listing.date, listing.company, listing.role, "Hirist", None, "Submitted", "No diagnosis",
                      "Replied", None, None, None, None, None, None, "Keep note", listing.key, listing.job_id,
                      listing.apply_url, listing.match_score])
        sheet["T2"] = "Unlabeled user data"
        book.save(path)
    original = path.read_bytes()
    with pytest.raises(WorkbookFormatError, match="without a header"):
        update_workbook(path, [])
    assert path.read_bytes() == original

    with closing(openpyxl.load_workbook(path)) as book:
        book["Applications"]["T2"].value = None
        book.save(path)
    update_workbook(path, [])
    with closing(openpyxl.load_workbook(path)) as book:
        headers, cells = book["Applications"].rows
        row = {h.value: c for h, c in zip(headers, cells, strict=True)}
        assert row["Reference type"].value == "Board only"
        assert row["Job ID"].fill.fgColor.rgb == "FFFFC000"
        assert row["Notes"].value == "Keep note"
        assert row["Outreach status"].value == "Replied"
        assert all(h.comment for h in headers if h.value in ("Job ID", "Apply URL"))
