from pathlib import Path

import pytest

from common.models import ApplyStatus, JobPosting, Profile, Settings
from common.run import EXIT_CONFIG
from cutshort_bot import questionnaires as cutshort
from instahyre_bot import questionnaires as instahyre
from leads import boards, mail
from sites_bot import application_brain, browser_agent, platforms, profile_agent
from sites_bot.external import ExternalResult


def forbidden(*args, **kwargs):
    pytest.fail("Grok refusal must precede browser, credential, journal and process access")


@pytest.fixture
def settings(tmp_path, monkeypatch):
    settings = Settings(llm_backend="grok-cli", report_dir=str(tmp_path / "reports"), browser_agent=True)
    monkeypatch.setattr(Settings, "company_site_password", property(forbidden))
    monkeypatch.setattr(browser_agent.subprocess, "Popen", forbidden)
    monkeypatch.setattr(browser_agent, "_started", 0)
    return settings


@pytest.mark.parametrize("budget", [0, 5])
def test_application_refuses_without_claiming_or_consuming_a_task(settings, monkeypatch, budget):
    settings.browser_agent_budget_usd = budget
    job = JobPosting(job_id="synthetic", url="https://example.test/job")
    previous = ExternalResult(ApplyStatus.EXTERNAL_MANUAL, job.url, detail="page two stalled")
    monkeypatch.setattr(application_brain, "blocked", forbidden)
    monkeypatch.setattr(application_brain, "claim", forbidden)
    result = browser_agent.take_over(None, job, Profile(), settings, None, False, previous)
    assert result.status == ApplyStatus.EXTERNAL_MANUAL
    assert previous.detail in result.detail and "LLM_BACKEND=claude-cli" in result.detail
    assert not browser_agent.should_take_over(settings, previous)
    assert not browser_agent.reserve_task(settings)
    assert browser_agent.tasks_left(settings) == settings.browser_agent_limit
    assert not Path(settings.report_dir).exists()


def test_direct_executor_refuses_before_creating_task_folder(settings, monkeypatch, tmp_path):
    monkeypatch.setattr(browser_agent, "cdp_endpoint", forbidden)
    folder = tmp_path / "task"
    run = browser_agent.run_agent(None, settings, "synthetic", folder)
    assert run.report is None and "Grok" in run.problem and "budget" in run.problem
    assert not folder.exists()


@pytest.mark.parametrize("module", [cutshort, instahyre])
def test_questionnaire_refuses_before_reading_facts_or_claiming_thread(settings, monkeypatch, module, caplog):
    monkeypatch.setattr(module, "facts_fingerprint", forbidden)
    monkeypatch.setattr(module, "_claim", forbidden)
    assert module.finish_pending(None, Profile(), settings) == []
    assert "Grok" in caplog.text


def test_board_profile_paths_refuse_before_navigation_or_staging(settings, monkeypatch):
    board = platforms.BOARDS["hirist"]
    monkeypatch.setattr(platforms, "safe_get", forbidden)
    monkeypatch.setattr(browser_agent, "stage_files", forbidden)
    assert not platforms.create_profile(None, board, settings, Profile())
    assert not platforms.update_profile(None, board, settings, Profile())
    saved, why = profile_agent.run(None, board, settings, Profile(), "edit", (), None, "profile")
    assert not saved and "Grok" in why
    assert not Path(settings.report_dir).exists()


def test_lead_agents_refuse_before_opening_inbox_or_claiming(settings, monkeypatch):
    monkeypatch.setattr(boards, "read_inbox", forbidden)
    result = boards.process_board(None, "naukri", settings, Profile(), 1, False)
    assert result["state"] == "agent_unavailable" and result["answered"] == 0
    assert "Grok" in mail.browser_send(None, settings, Profile(), None, "synthetic")


@pytest.mark.parametrize("entry,args", [
    (browser_agent.main, ["--url", "https://example.test"]),
    (browser_agent.main, ["--url", "https://example.test", "--task", "inspect"]),
    (platforms.main, ["--site", "hirist", "--profile-only"]),
])
def test_agent_cli_stops_before_profile_and_browser(settings, monkeypatch, entry, args, caplog):
    from common import browser, config, profile

    monkeypatch.setattr(config, "load_settings", lambda *args: settings)
    monkeypatch.setattr(profile, "load_profile", forbidden)
    monkeypatch.setattr(browser, "create_driver", forbidden)
    assert entry(args) == EXIT_CONFIG
    assert "LLM_BACKEND=claude-cli" in caplog.text
