from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from common import company_store
from common.ledger import Ledger
from common.models import ApplyResult, ApplyStatus, JobPosting

openpyxl = pytest.importorskip("openpyxl")


def _run_tracker(
    tmp_path: Path, *args: str, reports_dir: Path | None = None
) -> subprocess.CompletedProcess[str]:
    repo = Path(__file__).resolve().parents[2]
    workbook_packages = Path(openpyxl.__file__).resolve().parents[1]
    env = {
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "MORROW_USER_DIR": str(tmp_path / "user"),
        "MORROW_DATABASE_DIR": str(tmp_path / "database"),
        "PYTHON_DOTENV_DISABLED": "1",  # common.paths otherwise reads the checkout's .env.
        "PYTHONPATH": os.pathsep.join((str(repo), str(workbook_packages))),
    }
    if reports_dir is not None:
        env["REPORT_DIR"] = str(reports_dir)
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    return subprocess.run(
        [sys.executable, "-B", "-m", "outreach_tracker", *args],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def test_cli_exports_ledger_attempts_and_keeps_report_advice_separate(tmp_path: Path) -> None:
    user_dir = tmp_path / "user"
    db = user_dir / "db" / "naukri_bot.db"
    confirmed = JobPosting(
        "hirist:101", "https://example.com/jobs/101", "Backend Engineer", "Example Labs",
        source="hirist:cards",
    )
    uncertain = JobPosting(
        "cutshort:202", "https://example.com/jobs/202", "Data Engineer", "Example Works",
        source="cutshort:cards",
    )
    with Ledger(str(db)) as ledger:
        for job, status, detail in (
            (confirmed, ApplyStatus.APPLIED_PLATFORM, "Submission confirmed"),
            (uncertain, ApplyStatus.ERROR, "Submit was clicked but no confirmation appeared"),
        ):
            ledger.record_seen(job)
            ledger.record_attempt(ApplyResult(job.job_id, job.url, status, detail), job.title, job.company)

    public_email = "careers@labs.example.com"
    public_source = "https://labs.example.com/careers"
    company_store.initialize(db)
    for company in company_store.catalog(db):
        checked = company["name"] == confirmed.company
        email = public_email if checked else "careers@works.example.com"
        assert company_store.claim(db, company)
        company_store.finish(db, company["company_id"], {
            "fields": {"email": [{
                "value": email,
                "source": public_source if checked else "https://works.example.com/careers",
                "evidence": f"Careers inquiries: {email}",
                "source_checked": checked,
            }]},
        })

    advice = "Review resume keywords before the next batch."
    reports_dir = tmp_path / "configured-reports"
    report_dir = reports_dir / "2026-02-03"
    report_dir.mkdir(parents=True)
    (report_dir / "diagnostics.json").write_text(
        json.dumps({
            "generated_at": "2026-02-03T12:00:00+00:00",
            "causes": [{
                "id": "resume",
                "title": "Resume keywords",
                "severity": "medium",
                "evidence": ["Several recent postings use different terminology."],
                "fix_kind": "resume",
                "fix": [advice],
            }],
            "plan": {"today": [], "week": [advice], "code": []},
        }),
        encoding="utf-8",
    )

    result = _run_tracker(tmp_path, reports_dir=reports_dir)

    assert result.returncode == 0, result.stderr
    output = reports_dir / "application-tracker.xlsx"
    assert not (user_dir / "reports" / output.name).exists()
    with closing(openpyxl.load_workbook(output)) as book:
        cells = list(book["Applications"].values)
        headers, *body = cells
        assert len(body) == 2
        rows = {row[headers.index("Job URL")]: dict(zip(headers, row, strict=True)) for row in body}
        assert rows.keys() == {confirmed.url, uncertain.url}
        submitted = rows[confirmed.url]
        unconfirmed = rows[uncertain.url]
        for row, job, platform in ((submitted, confirmed, "Hirist"), (unconfirmed, uncertain, "Cutshort")):
            assert row["Company"] == job.company
            assert row["Role"] == job.title
            assert str(row["Platform"]).casefold() == platform.casefold()
        assert submitted["Application status"] == "Submitted"
        assert unconfirmed["Application status"] == "Submission unconfirmed"
        assert submitted["Diagnose status"] == "Follow-up suggested"
        assert unconfirmed["Diagnose status"] == "Review needed"
        assert submitted["Contact email"] == public_email
        assert public_source in str(submitted["Email source"])
        assert unconfirmed["Contact email"] is None
        assert unconfirmed["Email source"] is None
        draft = submitted["LinkedIn DM"]
        assert isinstance(draft, str)
        for token in (confirmed.title, confirmed.company, "Hirist"):
            assert token.casefold() in draft.casefold()
        assert unconfirmed["LinkedIn DM"] is None
        assert ("Week", advice) in book["Diagnose summary"].values
        assert all(advice not in str(value) for row in body for value in row)


def test_cli_reports_missing_ledger_without_creating_a_workbook(tmp_path: Path) -> None:
    output = tmp_path / "tracker.xlsx"

    result = _run_tracker(tmp_path, "--output", str(output))

    assert result.returncode != 0
    error = result.stderr.casefold()
    assert "ledger" in error and "not found" in error
    assert not list(tmp_path.rglob("*.xlsx"))
