from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from common import ledger
from common.models import ApplyResult, ApplyStatus, JobPosting, LLMBackend, Profile, Settings
from pipeline import daily_careers as stage
from sites_bot import external
from sites_bot.platforms import HIRIST, board_job_id


def enqueue(settings: Settings, index: int, *, site: str = "", why: str = "") -> JobPosting:
    job = JobPosting(f"{index:012d}", f"https://www.naukri.com/job-listings-{index:012d}",
                     "Python Engineer", f"Company {index}")
    external.record_company_site(settings, job, external.ExternalResult(
        ApplyStatus.EXTERNAL_MANUAL, site or f"https://boards.greenhouse.io/example/jobs/{index}", detail=why,
    ))
    return job


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    result = Settings(db_path=str(tmp_path / "ledger.sqlite"), data_dir=str(tmp_path),
                      external_apply=True, external_apply_limit=None, llm_backend=LLMBackend.NONE,
                      min_llm_rank_coverage=0, min_score=1, run_window="")
    monkeypatch.setattr(stage.config, "load_settings", lambda env: result)
    monkeypatch.setattr(stage.profile, "load_profile", lambda settings: Profile(titles=["Python Engineer"]))
    monkeypatch.setattr(external, "resume_to_attach", lambda *args, **kwargs: None)
    monkeypatch.setattr(stage.browser, "create_driver", Mock(side_effect=AssertionError("unexpected browser")))
    return result


@pytest.fixture
def browser(monkeypatch: pytest.MonkeyPatch) -> Mock:
    driver = Mock(current_window_handle="home", window_handles=["home"])
    monkeypatch.setattr(stage.browser, "create_driver", lambda settings: driver)

    def navigate(driver: Mock, url: str) -> bool:
        driver.current_url = url
        return True

    monkeypatch.setattr(external, "safe_get", navigate)
    monkeypatch.setattr(external, "human_pause", lambda *args: None)
    return driver


def test_remaining_budget_counts_external_confirmations_not_native_board_submissions(
    settings: Settings, browser: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    board_url = f"{HIRIST.home.rstrip('/')}/j/python-engineer-123456.html"
    board_job = JobPosting(board_job_id(HIRIST, board_url), board_url, "Python Engineer", "Board referral")
    external.record_company_site(settings, board_job, external.ExternalResult(
        ApplyStatus.EXTERNAL_MANUAL, "https://boards.greenhouse.io/example/jobs/100"))
    for i in range(1, 4):
        enqueue(settings, i)
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    with ledger.open_ledger(settings) as book:
        with monkeypatch.context() as prior:
            prior.setattr(ledger, "_now", lambda: yesterday)
            book.record_attempt(ApplyResult("yesterday", "", ApplyStatus.APPLIED_EXTERNAL))
        for i in range(9):
            book.record_attempt(ApplyResult(f"confirmed-{i}", "", ApplyStatus.APPLIED_EXTERNAL))
        for i in range(4):
            book.record_attempt(ApplyResult(f"board-{i}", "", ApplyStatus.APPLIED_PLATFORM))

    monkeypatch.setattr(external, "apply_here", lambda driver, *a, **kw: external.ExternalResult(
        ApplyStatus.APPLIED_EXTERNAL, driver.current_url, detail="Application received"))
    assert stage.main([]) == 0

    with ledger.open_ledger(settings) as book:
        sent = [row for row in book.recent_applications() if row["status"] == ApplyStatus.APPLIED_EXTERNAL]
        assert {row["job_id"] for row in sent if row["url"]} == {board_job.job_id}
        newest = sent[0]
        assert (newest["url"], newest["quota_consumed"]) == (board_url, 0)
    assert len(external.pending_company_sites(settings)) == 3
    browser.quit.assert_called_once()


@pytest.mark.parametrize("configured, expected", [(None, 10), (3, 3)])
def test_failed_opens_consume_attempt_budget_and_log_shortfall(
    settings: Settings, browser: Mock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    configured: int | None, expected: int,
) -> None:
    settings = replace(settings, external_apply_limit=configured)
    monkeypatch.setattr(stage.config, "load_settings", lambda env: settings)
    for i in range(12):
        enqueue(settings, i)
    open_site = Mock(return_value=False)
    monkeypatch.setattr(external, "safe_get", open_site)

    assert stage.main([]) == 0

    assert open_site.call_count == expected
    assert "shortfall: 5" in caplog.text


def test_unsupported_capped_already_applied_and_held_jobs_do_not_open_browser(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    settings = replace(settings, max_per_company=1)
    monkeypatch.setattr(stage.config, "load_settings", lambda env: settings)
    enqueue(settings, 0, site="https://boards.greenhouse.io.other.test/jobs/0")
    enqueue(settings, 1, site="https://www.linkedin.com/jobs/1")
    enqueue(settings, 2, why="Submit was clicked but nothing appeared")
    enqueue(settings, 3, why="needs you for: human verification")
    dedup, held, capped = [enqueue(settings, i) for i in (4, 5, 6)]
    with ledger.open_ledger(settings) as book:
        book.record_attempt(ApplyResult(dedup.job_id, dedup.url, ApplyStatus.APPLIED_PLATFORM))
        book.record_attempt(ApplyResult(held.job_id, held.url, ApplyStatus.ERROR, detail="Submit was clicked"))
        book.record_attempt(ApplyResult("different-role", "", ApplyStatus.APPLIED_PLATFORM), company=capped.company)

    caplog.set_level("INFO")
    assert stage.main([]) == 0

    assert "No eligible pending career-site work" in caplog.text
    assert len(external.pending_company_sites(settings)) == 7


@pytest.mark.parametrize("argv, expected", [(["--dry-run"], 0), (["--date", "2000-01-01", "--ignore-window"], 1)])
def test_dry_run_and_non_today_exit_before_loading_settings(
    argv: list[str], expected: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(stage.config, "load_settings", Mock(side_effect=AssertionError("unexpected settings read")))
    assert stage.main(argv) == expected


@pytest.mark.parametrize("changes", [{"external_apply": False}, {"dry_run": True}, {"run_window": "01:00-01:00"}])
def test_disabled_stage_does_not_open_ledger(
    settings: Settings, changes: dict[str, bool | str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(stage.config, "load_settings", lambda env: replace(settings, **changes))
    assert stage.main(["--date", date.today().isoformat()]) == 0
    assert not Path(settings.db_path).exists()
