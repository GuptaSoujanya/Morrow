from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from common import assist, browser, config, ledger, llm, profile, report
from common.models import ApplyResult, ApplyStatus, JobPosting, LoginResult, Profile, ScoredJob, Settings
from naukri_bot import apply, auth, cli, early_access, ranking, sources, update_profile
from pipeline import daily_boards
from sites_bot import cold_email, external


@pytest.fixture
def planned_profile(monkeypatch: pytest.MonkeyPatch) -> Mock:
    step = Mock(return_value=cli.EXIT_OK)
    monkeypatch.setattr(update_profile, "_run_planned_headline", step)
    monkeypatch.setattr(update_profile, "configure_logging", Mock())
    return step


@pytest.fixture
def saved_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    saved = Settings(
        session_only=True, llm_backend="codex-cli", run_window="", target_applications=1,
        external_apply=True, browser_agent=True, any_location=True, dry_run=False,
        db_path=str(tmp_path / "test.db"), data_dir=str(tmp_path), tailor_resume=False,
    )
    monkeypatch.setattr(config, "load_settings", lambda env, overrides: replace(saved, **overrides))
    monkeypatch.setattr(cli, "configure_logging", Mock())
    monkeypatch.setattr(cli, "keep_log", Mock())
    monkeypatch.setattr(assist, "run_pass", Mock())
    monkeypatch.setattr(profile, "load_profile", Mock(return_value=Profile()))
    monkeypatch.setattr(report, "update_quietly", Mock())
    monkeypatch.setattr(browser, "create_driver", Mock(side_effect=AssertionError("unexpected browser")))
    return saved


@pytest.mark.parametrize("exit_code", [cli.EXIT_CONFIG, cli.EXIT_LOGIN, cli.EXIT_FAILED, cli.EXIT_BROWSER_LOCKED])
def test_profile_failure_exits_before_run(
    saved_settings: Settings, monkeypatch: pytest.MonkeyPatch, exit_code: int,
) -> None:
    updater = Mock(return_value=exit_code)
    run = Mock(side_effect=AssertionError("run before profile verification"))
    monkeypatch.setattr(update_profile, "main", updater)
    monkeypatch.setattr(cli, "run", run)

    assert cli.main(["--planned-headline-first"]) == exit_code
    updater.assert_called_once()
    run.assert_not_called()


@pytest.mark.parametrize("guard", ["closed", "cli-zero", "saved-zero", "quota", "config"])
def test_preflight_stops_before_profile_or_run(
    saved_settings: Settings, planned_profile: Mock, monkeypatch: pytest.MonkeyPatch, guard: str,
) -> None:
    args = ["--planned-headline-first"]
    if guard == "closed":
        saved_settings.run_window = "00:00-00:00"
    if guard == "cli-zero":
        args += ["--limit", "0"]
    if guard == "saved-zero":
        saved_settings.target_applications = 0
    if guard == "quota":
        saved_settings.daily_quota = 1
        with ledger.open_ledger(saved_settings) as db:
            db.record_attempt(ApplyResult("previous", "https://example.test", ApplyStatus.APPLIED, quota_consumed=True))
    if guard == "config":
        saved_settings.session_only = False
        saved_settings.email = saved_settings.password = ""
    run = Mock(side_effect=AssertionError("run bypassed preflight"))
    monkeypatch.setattr(cli, "run", run)

    assert cli.main(args) == (cli.EXIT_CONFIG if guard == "config" else cli.EXIT_OK)
    planned_profile.assert_not_called()
    run.assert_not_called()


@pytest.mark.parametrize("flags", [["--early-access"], ["--early-access-only"], ["--llm-backend", "claude-cli"]])
def test_incompatible_flags_are_rejected_before_profile(
    saved_settings: Settings, planned_profile: Mock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], flags: list[str],
) -> None:
    load = Mock(side_effect=AssertionError("incompatible flags must be rejected before loading settings"))
    monkeypatch.setattr(config, "load_settings", load)

    with pytest.raises(SystemExit) as failure:
        cli.main(["--planned-headline-first", *flags])

    assert failure.value.code == 2
    assert "cannot be combined" in capsys.readouterr().err
    load.assert_not_called()
    planned_profile.assert_not_called()


def test_standalone_parser_selects_opencode_go() -> None:
    args = cli.parse_args(["--llm-backend", "opencode-go"])
    assert cli.build_overrides(args)["llm_backend"] == "opencode-go"


@pytest.mark.parametrize("mode", ["live", "cli-preview", "saved-preview", "ranking-outage"])
def test_verified_headline_runs_only_native_lane_and_reports(
    saved_settings: Settings, planned_profile: Mock, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    saved_settings.dry_run = mode == "saved-preview"
    saved_settings.min_llm_rank_coverage = 0
    preview = mode in ("cli-preview", "saved-preview")
    args = ["--planned-headline-first", "--env", "synthetic.env", "--headless"]
    if mode == "cli-preview":
        args.append("--dry-run")
    load = Mock(wraps=config.load_settings)
    refresh = Mock()
    monkeypatch.setattr(config, "load_settings", load)
    monkeypatch.setattr(report, "update_quietly", refresh)
    jobs = [
        JobPosting(job_id=key, url=f"https://example.test/{key}", title=key, posted_days_ago=1)
        for key in ("redirect", "native", "over-saved-limit")
    ]
    ranked = [ScoredJob(job=job, score=99 - index, llm_score=None if mode == "ranking-outage" else 99 - index)
              for index, job in enumerate(jobs)]
    driver = SimpleNamespace(window_handles=["main"], quit=Mock())
    progress = Mock(wraps=ledger.Ledger.progress_run)
    monkeypatch.setattr(ledger.Ledger, "progress_run", progress)

    def build_client(settings: Settings) -> llm.LLMClient:
        assert settings.llm_backend == "codex-cli"
        assert settings.headless
        assert not settings.external_apply and not settings.browser_agent
        return Mock(spec=llm.LLMClient, **{"available.return_value": True})

    def search() -> list[JobPosting]:
        planned_profile.assert_called_once()
        plan_settings = planned_profile.call_args.args[0]
        assert plan_settings.llm_backend == "codex-cli" and plan_settings.headless
        assert planned_profile.call_args.kwargs["dry_run"] == preview
        return jobs

    def attempt(job: JobPosting) -> ApplyResult:
        status = ApplyStatus.EXTERNAL_SKIPPED if job.job_id == "redirect" else ApplyStatus.APPLIED
        return ApplyResult(job.job_id, job.url, status, quota_consumed=status == ApplyStatus.APPLIED)

    simulate_apply = Mock(side_effect=attempt)
    monkeypatch.setattr(llm, "build_client", build_client)
    monkeypatch.setattr(browser, "create_driver", Mock(return_value=driver))
    monkeypatch.setattr(auth, "ensure_logged_in", Mock(return_value=LoginResult(ok=True)))
    monkeypatch.setattr(sources, "collect_candidates", lambda *args: search())
    monkeypatch.setattr(ranking, "rank", Mock(return_value=ranked))
    def apply_with_policy(driver, job, profile, engine, settings):
        assert not settings.native_board_only and not engine.settings.native_board_only
        return simulate_apply(job)

    monkeypatch.setattr(apply, "apply_to_job", apply_with_policy)
    monkeypatch.setattr(external, "apply_on_company_site", Mock(side_effect=AssertionError("company fallback")))
    monkeypatch.setattr(external.browser_agent, "take_over", Mock(side_effect=AssertionError("browser takeover")))
    monkeypatch.setattr(early_access, "share_all", Mock(side_effect=AssertionError("early access share")))
    monkeypatch.setattr(cold_email, "record_contacts", Mock(side_effect=AssertionError("outreach lead recorded")))

    assert cli.main(args) == cli.EXIT_OK
    assert [call.args[0].job_id for call in simulate_apply.call_args_list] == (
        ["redirect", "native"] if mode == "live" else []
    )
    assert [call.args[0] for call in load.call_args_list] == ["synthetic.env", "synthetic.env"]
    refresh.assert_called_once()
    assert refresh.call_args.args[0].dry_run == preview
    assert saved_settings.external_apply and saved_settings.browser_agent
    assist.run_pass.assert_not_called()
    progress.assert_not_called()
    with ledger.open_ledger(saved_settings) as db:
        record, = db.runs_between("0000", "9999")
    assert record["finished_at"] and not record["summary"]["native_board_only"]


@pytest.mark.parametrize(
    ("model_scores", "threshold", "quota", "expected_exit"),
    [
        pytest.param((None,), 0.0, False, cli.EXIT_FAILED, id="zero-model-scores"),
        pytest.param((90.0, None), 0.75, False, cli.EXIT_FAILED, id="partial-coverage"),
        pytest.param((), 0.75, False, cli.EXIT_OK, id="no-matching-roles"),
        pytest.param((None,), 0.0, True, cli.EXIT_QUOTA, id="quota-takes-priority"),
    ],
)
def test_daily_naukri_reports_ranking_block_without_applying(
    saved_settings: Settings, monkeypatch: pytest.MonkeyPatch,
    model_scores: tuple[float | None, ...], threshold: float, quota: bool, expected_exit: int,
) -> None:
    saved_settings.min_llm_rank_coverage = threshold
    monkeypatch.chdir(Path(saved_settings.data_dir))
    monkeypatch.setattr(config, "load_settings", lambda env, overrides=None: replace(saved_settings, **(overrides or {})))
    monkeypatch.setattr(daily_boards, "configure_logging", Mock())
    jobs = [
        JobPosting(job_id=str(i), url=f"https://example.test/{i}", title="Role", posted_days_ago=1)
        for i in range(max(1, len(model_scores)))
    ]
    ranked = [ScoredJob(job=job, score=90.0, llm_score=score) for job, score in zip(jobs, model_scores)]
    simulate_apply = Mock(side_effect=AssertionError("unexpected application"))
    refresh = Mock()
    monkeypatch.setattr(llm, "build_client", Mock(return_value=Mock(**{"available.return_value": True})))
    monkeypatch.setattr(llm, "browser_quota", Mock(return_value=quota))
    monkeypatch.setattr(browser, "create_driver", Mock(return_value=SimpleNamespace(window_handles=["main"], quit=Mock())))
    monkeypatch.setattr(auth, "ensure_logged_in", Mock(return_value=LoginResult(ok=True)))
    monkeypatch.setattr(sources, "collect_candidates", Mock(return_value=jobs))
    monkeypatch.setattr(ranking, "rank", Mock(return_value=ranked))
    monkeypatch.setattr(apply, "apply_to_job", simulate_apply)
    monkeypatch.setattr(report, "update_quietly", refresh)

    assert daily_boards.main(["naukri", "--target", "1", "--ignore-window"]) == expected_exit
    simulate_apply.assert_not_called()
    if not quota:
        refresh.assert_called_once()


def test_daily_naukri_persists_partial_attempts_and_reports_expired_login(
    saved_settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved_settings.target_applications = 2
    saved_settings.apply_delay_min_s = saved_settings.apply_delay_max_s = 0
    monkeypatch.chdir(Path(saved_settings.data_dir))
    monkeypatch.setattr(config, "load_settings", lambda env, overrides=None: replace(saved_settings, **(overrides or {})))
    monkeypatch.setattr(daily_boards, "configure_logging", Mock())
    jobs = [JobPosting(key, f"https://example.test/{key}", title=key, company=key)
            for key in ("submitted", "signed-out", "untouched")]
    driver = SimpleNamespace(window_handles=["main"], quit=Mock())
    monkeypatch.setattr(llm, "build_client", Mock(return_value=Mock(**{"available.return_value": True})))
    monkeypatch.setattr(browser, "create_driver", Mock(return_value=driver))
    monkeypatch.setattr(auth, "ensure_logged_in", Mock(return_value=LoginResult(ok=True)))
    monkeypatch.setattr(sources, "collect_candidates", Mock(return_value=jobs))
    monkeypatch.setattr(ranking, "rank", Mock(return_value=[ScoredJob(job, 90., llm_score=90.) for job in jobs]))
    visited = []

    def attempt(driver, job, profile, engine, settings):
        assert settings.native_board_only and engine.settings.native_board_only
        visited.append(job.job_id)
        if job.job_id == "submitted":
            return ApplyResult(job.job_id, job.url, ApplyStatus.APPLIED, quota_consumed=True)
        return ApplyResult(job.job_id, job.url, ApplyStatus.SESSION_EXPIRED)

    monkeypatch.setattr(apply, "apply_to_job", attempt)

    exit_code = daily_boards.main(["naukri", "--target", "2", "--ignore-window"])

    assert visited == ["submitted", "signed-out"]
    driver.quit.assert_called_once()
    report.update_quietly.assert_called_once()
    with ledger.open_ledger(saved_settings) as db:
        record, = db.runs_between("0000", "9999")
        assert db.attempt_count("submitted") == db.attempt_count("signed-out") == 1
        assert db.attempt_count("untouched") == 0
    assert record["finished_at"]
    assert record["summary"]["login_required"] and record["summary"]["applied"] == 1
    assert exit_code == cli.EXIT_LOGIN
