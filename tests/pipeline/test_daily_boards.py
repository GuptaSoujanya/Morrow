from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from pathlib import Path
from types import SimpleNamespace

import pytest
from selenium.common.exceptions import WebDriverException

from common import browser, browser_lanes, ledger, llm, profile, report, resume, run
from common.models import ApplyResult, ApplyStatus, JobPosting, Profile, RunSummary, Settings
from naukri_bot import cli
from pipeline import daily_boards
from sites_bot import application_brain, platforms


class Today(date):
    @classmethod
    def today(cls) -> date:
        return date(2026, 11, 4)


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    config = Settings(db_path=str(tmp_path / "applications.db"), external_apply=True, browser_agent=True)
    monkeypatch.setattr(daily_boards, "date", Today)
    monkeypatch.setattr(ledger, "_now", lambda: _at(Today.today()))
    monkeypatch.setattr(daily_boards.config, "load_settings", lambda *args, **kwargs: config)
    return config


def _at(day: date) -> str:
    return datetime.combine(day, time(12)).astimezone(timezone.utc).isoformat()


class WorkerClock(datetime):
    @classmethod
    def now(cls, tz: tzinfo | None = None) -> datetime:
        local = datetime.combine(Today.today(), time(1), timezone(timedelta(hours=5, minutes=30)))
        return local.astimezone(tz) if tz is not None else local.replace(tzinfo=None)


def _record(db: ledger.Ledger, job_id: str, status: str, *, click: bool = False, detail: str = "") -> None:
    db.record_attempt(ApplyResult(job_id=job_id, url="https://example.test", status=status,
                                  quota_consumed=click, detail=detail))


@pytest.mark.parametrize(("boards", "expected"), [
    ([], {"naukri": 50}),
    (["hirist"], {"naukri": 50, "hirist": 50}),
    (["hirist", "cutshort", "hirist"], {"naukri": 34, "hirist": 33, "cutshort": 33}),
])
def test_allocate_balances_the_daily_total_without_exceeding_naukri_cap(
    boards: list[str], expected: dict[str, int],
) -> None:
    assert daily_boards.allocate(boards) == expected


@pytest.mark.parametrize("argv", [[], ["--target", "2", "--date", "2026-11-03"], ["--target", "-1"]])
def test_invalid_or_historical_invocations_do_not_load_settings(
    argv: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daily_boards.config, "load_settings", lambda *_: pytest.fail("settings loaded"))
    with pytest.raises(SystemExit, match="2"):
        daily_boards.main(["naukri", *argv])


@pytest.mark.parametrize("argv", [
    ["--grant", "1"],
    ["--target", "1", "--budget-start", "2026-11-03T00:00:00+00:00"],
    ["--grant", "-1", "--budget-start", "2026-11-03T00:00:00+00:00", "--budget-end", "2026-11-04T00:00:00+00:00"],
    ["--grant", "1", "--budget-start", "2026-11-03T00:00:00", "--budget-end", "2026-11-04T00:00:00+00:00"],
    ["--grant", "1", "--budget-start", "2026-11-03T00:00:00+00:00", "--budget-end", "invalid"],
    ["--grant", "1", "--budget-start", "2026-11-04T00:00:00+00:00", "--budget-end", "2026-11-03T00:00:00+00:00"],
])
def test_invalid_grant_flags_are_rejected_before_settings(argv: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(daily_boards.config, "load_settings", lambda *_: pytest.fail("settings loaded"))

    with pytest.raises(SystemExit, match="2"):
        daily_boards.main(["naukri", *argv])


@pytest.mark.parametrize(("start", "end"), [
    ("2026-11-02T00:00:00+00:00", "2026-11-03T19:30:00+00:00"),
    ("2026-11-04T00:00:00+00:00", "2026-11-05T00:00:00+00:00"),
])
def test_grant_does_not_launch_at_end_or_before_start(
    start: str, end: str, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(daily_boards, "datetime", WorkerClock)
    monkeypatch.setattr(cli, "main", lambda *args, **kwargs: pytest.fail("launched outside the grant window"))

    assert daily_boards.main(["naukri", "--grant", "3", "--budget-start", start, "--budget-end", end,
                              "--ignore-window"]) == run.EXIT_OK


def test_coordinated_naukri_uses_supplied_window_not_worker_date(
    settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = replace(settings, target_applications=2)
    monkeypatch.setattr(daily_boards.config, "load_settings", lambda *_: settings)
    monkeypatch.setattr(daily_boards, "datetime", WorkerClock)
    monkeypatch.setattr(ledger, "_now", lambda: "2026-11-03T10:00:00+00:00")
    with ledger.open_ledger(settings) as db:
        _record(db, "before", ApplyStatus.APPLIED, click=True)
    monkeypatch.setattr(ledger, "_now", lambda: WorkerClock.now(timezone.utc).isoformat())

    def apply(flags: list[str], *, native_only: bool) -> int:
        args = cli.parse_args(flags)
        assert native_only
        with ledger.open_ledger(settings) as db:
            for index in range(args.limit):
                _record(db, f"new:{index}", ApplyStatus.APPLIED, click=True)
        return run.EXIT_OK

    monkeypatch.setattr(cli, "main", apply)

    assert daily_boards.main(["naukri", "--target", "4", "--grant", "3", "--budget-start", "2026-11-03T00:00:00+00:00",
                              "--budget-end", "2026-11-04T00:00:00+00:00", "--ignore-window"]) == run.EXIT_OK
    with ledger.open_ledger(settings) as db:
        assert {row["job_id"] for row in db.recent_applications()} == {"before", "new:0"}


def test_naukri_dry_run_subtracts_only_todays_confirmed_native_outcomes(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    with ledger.open_ledger(settings) as db:
        with monkeypatch.context() as historical:
            historical.setattr(ledger, "_now", lambda: _at(Today.today() - timedelta(days=1)))
            _record(db, "old", ApplyStatus.APPLIED, click=True)
        _record(db, "native", ApplyStatus.APPLIED, click=True)
        _record(db, "site", ApplyStatus.APPLIED_EXTERNAL)
        _record(db, "preview", ApplyStatus.APPLIED, detail="dry_run_no_navigation_or_click")
        _record(db, "unfinished", ApplyStatus.ABSTAINED, click=True)
        _record(db, "hirist:1", ApplyStatus.APPLIED_PLATFORM)

    def preview(flags: list[str], *, native_only: bool) -> int:
        args = cli.parse_args(flags)
        assert (args.limit, args.dry_run, args.env) == (3, True, "synthetic.env")
        assert args.verbose and args.ignore_window and native_only and not args.planned_headline_first
        return run.EXIT_OK

    monkeypatch.setattr(cli, "main", preview)
    assert daily_boards.main([
        "naukri", "--target", "4", "--env", "synthetic.env", "--dry-run", "-v", "--ignore-window",
    ]) == run.EXIT_OK
    assert "1/4" in caplog.text and "shortfall 3" in caplog.text


def test_naukri_rolling_click_quota_can_block_even_without_confirmations(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    settings = replace(settings, daily_quota=1)
    monkeypatch.setattr(daily_boards.config, "load_settings", lambda *_: settings)
    monkeypatch.setattr(ledger, "_now", lambda: datetime.now(timezone.utc).isoformat())
    monkeypatch.setattr(cli, "main", lambda *args, **kwargs: pytest.fail("exhausted quota launched the bot"))
    with ledger.open_ledger(settings) as db:
        _record(db, "unfinished", ApplyStatus.CHATBOT_TIMEOUT, click=True)

    assert daily_boards.main(["naukri", "--target", "100"]) == run.EXIT_OK
    assert "0/50" in caplog.text and "shortfall 50" in caplog.text


@pytest.mark.parametrize("budget_case", [(None, 3, [3, 2]), (5, 3, [2, 1]), (2, None, [2, 1])])
def test_board_browser_restart_keeps_daily_and_per_run_budgets(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    budget_case: tuple[int | None, int | None, list[int]],
) -> None:
    grant, configured, expected = budget_case
    settings = replace(settings, platform_limit=configured)
    monkeypatch.setattr(daily_boards.config, "load_settings", lambda *_: settings)
    if grant is not None:
        monkeypatch.setattr(daily_boards, "datetime", WorkerClock)
        monkeypatch.setattr(ledger, "_now", lambda: WorkerClock.now(timezone.utc).isoformat())
    with ledger.open_ledger(settings) as db:
        _record(db, "hirist:before", ApplyStatus.APPLIED_PLATFORM)
        _record(db, "hirist:site", ApplyStatus.APPLIED_EXTERNAL)
        _record(db, "hirist:preview", platforms.DRY_RUN)
        _record(db, "cutshort:other", ApplyStatus.APPLIED_PLATFORM)

    monkeypatch.setattr(profile, "load_profile", lambda _: Profile())
    monkeypatch.setattr(browser_lanes, "own_profile", lambda board_settings, _: board_settings)
    monkeypatch.setattr(browser, "create_driver", lambda _: SimpleNamespace(quit=lambda: None))
    monkeypatch.setattr(llm, "build_client", lambda _: None)
    monkeypatch.setattr(resume, "build_base_pdf", lambda _: None)
    monkeypatch.setattr(run, "keep_log", lambda *_: None)
    monkeypatch.setattr(report, "update_quietly", lambda _: None)

    limits: list[int] = []

    def apply_until_browser_closes(
        driver: SimpleNamespace, board: platforms.Board, board_settings: Settings, candidate: Profile,
        db: ledger.Ledger, engine: SimpleNamespace, client: None, limit: int,
        dry_run: bool, pdf: None, restart: SimpleNamespace,
    ) -> RunSummary:
        assert board_settings.native_board_only and not board_settings.external_apply and not board_settings.browser_agent
        limits.append(limit)
        if len(limits) == 1:
            _record(db, f"{board.name}:first", ApplyStatus.APPLIED_PLATFORM)
            raise WebDriverException("simulated browser closure")
        for index in range(limit):
            _record(db, f"{board.name}:retry{index}", ApplyStatus.APPLIED_PLATFORM)
        return RunSummary(applied=limit)

    monkeypatch.setattr(platforms, "run_board", apply_until_browser_closes)

    budget = ["--target", "5"] if grant is None else [
        "--target", "10", "--grant", str(grant), "--budget-start", "2026-11-03T00:00:00+00:00",
        "--budget-end", "2026-11-04T00:00:00+00:00",
    ]
    assert daily_boards.main(["hirist", *budget, "--ignore-window"]) == run.EXIT_OK
    assert limits == expected
    if grant is None:
        assert "4/5" in caplog.text and "shortfall 1" in caplog.text


def test_board_terms_block_live_dispatch_even_when_named(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setitem(platforms.BOARDS, "hirist", replace(platforms.BOARDS["hirist"], risky=True))
    monkeypatch.setattr(platforms, "main", lambda *args, **kwargs: pytest.fail("terms-blocked board dispatched"))

    assert daily_boards.main(["hirist", "--target", "2", "--ignore-window"]) == run.EXIT_OK
    assert "shortfall 2" in caplog.text


def test_cutshort_does_not_open_a_browser_when_confirmation_is_unavailable(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from cutshort_bot import questionnaires

    monkeypatch.delattr(questionnaires, "verify_application", raising=False)
    monkeypatch.setattr(profile, "load_profile", lambda _: Profile())
    monkeypatch.setattr(browser, "create_driver", lambda _: pytest.fail("browser opened without confirmation"))

    assert daily_boards.main(["cutshort", "--target", "2", "--ignore-window"]) == run.EXIT_FAILED
    assert "shortfall 2" in caplog.text


def test_native_mode_never_hands_an_unexpected_redirect_to_company_site(
    settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    board = platforms.BOARDS["hirist"]
    job = JobPosting(job_id="hirist:1", url=board.home, title="Engineer")
    driver = SimpleNamespace(current_window_handle="home", window_handles=["home"], current_url=job.url)
    control = SimpleNamespace(get_attribute=lambda _: None)
    monkeypatch.setattr(application_brain, "blocked", lambda *_: None)
    monkeypatch.setattr(platforms, "safe_get", lambda *_: True)
    monkeypatch.setattr(platforms, "PAGE_WAIT_S", 0)
    monkeypatch.setattr(platforms, "AFTER_CLICK_WAIT_S", 1)
    monkeypatch.setattr(platforms, "_names_from_page", lambda *_: None)
    monkeypatch.setattr(platforms, "shows_applied", lambda *_: False)
    monkeypatch.setattr(platforms, "signed_out", lambda *_: False)
    monkeypatch.setattr(platforms.ext, "_page_text", lambda _: "")
    monkeypatch.setattr(platforms, "_wait_for_controls", lambda *_: [control])
    monkeypatch.setattr(platforms, "_field_labels", lambda _: set())
    monkeypatch.setattr(platforms.ext, "_control_text", lambda _: "Apply")
    monkeypatch.setattr(platforms.ext, "return_to", lambda *_: None)
    monkeypatch.setattr(platforms.ext, "_click", lambda *_: setattr(driver, "current_url", "https://hirist.com.example.test"))
    monkeypatch.setattr(platforms, "_company_site", lambda *_: pytest.fail("redirect handed off to company site"))

    result = platforms.apply_to(driver, board, job, Profile(), None, replace(settings, native_board_only=True), None, False)

    assert result.status == ApplyStatus.EXTERNAL_SKIPPED
