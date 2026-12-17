from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

import pytest

from common.ledger import Ledger
from common.models import ApplyResult, ApplyStatus, JobPosting

openpyxl = pytest.importorskip("openpyxl")

from outreach_tracker.workbook import TrackerRow, update_workbook


def test_daily_cli_exports_only_selected_day_with_apply_links_and_score_fills(tmp_path: Path) -> None:
    day = "2026-02-03"
    db = tmp_path / "user" / "db" / "naukri_bot.db"
    reports = tmp_path / "reports"
    selected = (
        ("strong", 82, "C6EFCE"),
        ("medium", 63, "FFEB9C"),
        ("weak", 40, "FFC7CE"),
        ("unscored", None, None),
    )
    attempts = [(slug, score, f"{day}T12:00:00+00:00") for slug, score, _ in selected]
    attempts.extend((
        ("previous", 82, "2026-02-02T23:59:59+00:00"),
        ("next", 40, "2026-02-04T00:00:00+00:00"),
    ))
    fixed_attempt_timestamps = []
    with Ledger(str(db)) as ledger:
        for slug, score, timestamp in attempts:
            job = JobPosting(
                f"hirist:{slug}", f"https://example.test/jobs/{slug}",
                "Engineer", "Example Labs", source="hirist:cards",
            )
            ledger.record_seen(job, score=score)
            ledger.record_attempt(
                ApplyResult(job.job_id, f"https://example.test/apply/{slug}", ApplyStatus.EXTERNAL_MANUAL),
                job.title, job.company,
            )
            fixed_attempt_timestamps.append((timestamp, job.job_id))
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.executemany("UPDATE applications SET at = ? WHERE job_id = ?", fixed_attempt_timestamps)

    repo = Path(__file__).resolve().parents[2]
    workbook_packages = Path(openpyxl.__file__).resolve().parents[1]
    env = {
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "MORROW_USER_DIR": str(tmp_path / "user"),
        "MORROW_DATABASE_DIR": str(tmp_path / "database"),
        "REPORT_DIR": str(reports),
        "PYTHON_DOTENV_DISABLED": "1",
        "PYTHONPATH": os.pathsep.join((str(repo), str(workbook_packages))),
        "TZ": "UTC",
    }
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]

    result = subprocess.run(
        [sys.executable, "-B", "-m", "outreach_tracker", "--date", day],
        cwd=tmp_path, env=env, capture_output=True, text=True, check=False, timeout=30,
    )

    assert result.returncode == 0, result.stderr
    with closing(openpyxl.load_workbook(reports / f"application-tracker-{day}.xlsx")) as book:
        sheet = book["Applications"]
        headers = next(sheet.values)
        rows = [dict(zip(headers, row, strict=True)) for row in sheet.iter_rows(min_row=2)]
        assert len(rows) == len(selected)
        by_id = {row["Job ID"].value: row for row in rows}
        assert by_id.keys() == {f"hirist:{slug}" for slug, _, _ in selected}
        for slug, score, rgb in selected:
            row = by_id[f"hirist:{slug}"]
            assert row["Date"].value in (date.fromisoformat(day), datetime.fromisoformat(day))
            apply_cell = row["Apply URL"]
            assert apply_cell.value == f"https://example.test/apply/{slug}"
            assert apply_cell.hyperlink is not None
            assert apply_cell.hyperlink.target == apply_cell.value
            assert row["Match score"].value == score
            for label in ("Company", "Match score"):
                fill = row[label].fill
                assert fill.fill_type == (None if rgb is None else "solid"), (slug, label)
                if rgb is not None:
                    assert fill.fgColor.type == "rgb"
                    assert fill.fgColor.rgb[-6:] == rgb, (slug, label)


def test_legacy_workbook_migration_backfills_new_columns_on_existing_attempt(tmp_path: Path) -> None:
    path = tmp_path / "legacy.xlsx"
    day = date(2026, 2, 3)
    attempt = TrackerRow(
        key="attempt-1", date=day, company="Example Labs", role="Engineer",
        platform="Hirist", job_url="https://example.test/jobs/1", contact_email="",
        email_source="", application_status="Submitted", diagnose_status="No diagnosis",
        linkedin_draft="", job_id="hirist:1", apply_url="https://example.test/apply/1", match_score=82,
    )
    legacy_headers = [
        "Date", "Company", "Role", "Platform", "Job URL", "Application status", "Diagnose status",
        "Outreach status", "Contact name", "Contact email", "Email source", "LinkedIn URL",
        "LinkedIn DM", "Last contact date", "Notes", "Attempt ID",
    ]
    with closing(openpyxl.Workbook()) as book:
        sheet = book.active
        sheet.title = "Applications"
        sheet.append(legacy_headers)
        sheet.append([
            day, attempt.company, attempt.role, attempt.platform, attempt.job_url, "Submitted", "No diagnosis",
            "Not started", None, None, None, None, None, None, "Legacy follow-up note", attempt.key,
        ])
        book.save(path)

    update_workbook(path, [attempt])

    with closing(openpyxl.load_workbook(path)) as book:
        headers, values = book["Applications"].values
        row = dict(zip(headers, values, strict=True))
        assert row["Attempt ID"] == attempt.key
        assert row["Notes"] == "Legacy follow-up note"
        assert (row["Job ID"], row["Apply URL"], row["Match score"]) == (
            attempt.job_id, attempt.apply_url, attempt.match_score,
        )
