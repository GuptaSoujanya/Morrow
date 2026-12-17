import json
import sqlite3
import time
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

import pytest

from common import ai_cli, company_research, company_store
from common.ledger import Ledger
from common.models import ApplyResult, ApplyStatus, JobPosting
from outreach_tracker.__main__ import main

openpyxl = pytest.importorskip("openpyxl")

DAY = "2026-02-03"
EMAIL = "careers@labs.example.test"
SOURCE = "https://labs.example.test/careers"
EVIDENCE = f"Example Labs is hiring. Email {EMAIL} for careers inquiries."


@pytest.fixture
def tracker_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db = tmp_path / "ledger.db"
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.setenv("DB_PATH", str(db))
    monkeypatch.setenv("REPORT_DIR", str(tmp_path))
    monkeypatch.setattr(ai_cli, "shutdown_event", None)

    def unexpected_io(*args: str, **kwargs: str) -> None:
        pytest.fail("Unexpected provider or evidence fetch")

    monkeypatch.setattr(ai_cli, "ask", unexpected_io)
    monkeypatch.setattr(company_research, "fetch_page", unexpected_io)
    with Ledger(str(db)) as ledger, closing(sqlite3.connect(db)) as conn:
        for slug, company, day in (
            ("first", "Example Labs", DAY),
            ("duplicate", "EXAMPLE LABS", DAY),
            ("failure", "Offline Works", DAY),
            ("saved", "Saved Studio", DAY),
            ("unnamed", "", DAY),
            ("other-day", "Earlier Inc", "2026-02-02"),
        ):
            job = JobPosting(f"hirist:{slug}", f"https://example.test/apply/{slug}", "Engineer", company)
            ledger.record_seen(job)
            ledger.record_attempt(ApplyResult(job.job_id, job.url, ApplyStatus.EXTERNAL_MANUAL), job.title, company)
            with conn:
                stamp = datetime.fromisoformat(f"{day}T12:00:00").astimezone().isoformat()
                conn.execute("UPDATE applications SET at = ? WHERE job_id = ?", (stamp, job.job_id))
    return db


def test_opt_in_reloads_saved_research_and_exports_after_provider_failure(
    tracker_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    company_store.initialize(tracker_db)
    with closing(sqlite3.connect(tracker_db)) as conn, conn:
        for company, payload in (
            ("Example Labs", {"fields": {"about": [{"value": "Example"}]}}),
            ("Saved Studio", {"fields": {"email": [{
                "value": "jobs@saved.example.test", "source": "https://saved.example.test/careers",
                "evidence": "Hiring: jobs@saved.example.test", "source_checked": True,
            }]}}),
        ):
            conn.execute(
                "INSERT INTO company_research(company_id, name, status, data_json, updated_at, attempts) "
                "VALUES (?, ?, 'partial', ?, ?, 1)",
                (company_store.company_key(company), company, json.dumps(payload), time.time()),
            )

    def offline_provider(prompt: str, *, timeout_s: int, web: bool) -> str:
        assert "https://example.test/apply/" not in prompt
        if "Offline Works" in prompt:
            raise ai_cli.AIError("Synthetic provider failure")
        assert "Example Labs" in prompt
        return json.dumps({
            "identity": {"matched": True, "source": SOURCE},
            "fields": {"email": [
                {"value": EMAIL, "source": SOURCE},
                {"value": "jobs@unchecked.example.test", "source": "https://example.test/apply/first"},
            ]},
        })

    def offline_fetch(url: str) -> dict[str, str]:
        assert url == SOURCE
        return {"url": SOURCE, "text": EVIDENCE}

    monkeypatch.setattr(ai_cli, "ask", offline_provider)
    monkeypatch.setattr(company_research, "fetch_page", offline_fetch)
    output = tmp_path / "daily.xlsx"

    assert main(["--date", DAY, "--research-emails", "--output", str(output)]) == 0

    with closing(openpyxl.load_workbook(output)) as book:
        headers, *rows = book["Applications"].values
        actual = {row[headers.index("Job ID")]: row[headers.index("Contact email")] for row in rows}
        assert actual == {
            "hirist:first": EMAIL, "hirist:duplicate": EMAIL, "hirist:failure": None,
            "hirist:saved": "jobs@saved.example.test", "hirist:unnamed": None,
        }
    with closing(sqlite3.connect(tracker_db)) as conn:
        assert dict(conn.execute("SELECT name, attempts FROM company_research")) == {
            "Example Labs": 2, "Offline Works": 1, "Saved Studio": 1,
        }


@pytest.mark.parametrize("mode", ["offline", "wrong-date", "no-date"])
def test_research_requires_explicit_opt_in_and_daily_workbook_scope(
    tracker_db: Path, tmp_path: Path, mode: str,
) -> None:
    output = tmp_path / "daily.xlsx"
    args = ["--output", str(output)]
    if mode != "no-date":
        args.extend(["--date", DAY])
    if mode != "offline":
        args.append("--research-emails")
    if mode == "wrong-date":
        with closing(openpyxl.Workbook()) as book:
            book.active.title = "Applications"
            book.active.append(["Date"])
            book.active.append([date(2026, 2, 2)])
            book.save(output)
        before = output.read_bytes()

    if mode == "no-date":
        with pytest.raises(SystemExit) as exc:
            main(args)
        assert exc.value.code == 2
        assert not output.exists()
    elif mode == "wrong-date":
        assert main(args) == 1
        assert output.read_bytes() == before
    else:
        assert main(args) == 0
        assert output.is_file()
    with closing(sqlite3.connect(tracker_db)) as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'company_research'").fetchone() is None
