"""Other job boards: cards read the same way everywhere, applied only when the board says so."""

import os
import re
import runpy
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Optional
from urllib.parse import urlparse

import pytest
from dataclasses import replace
from selenium.common.exceptions import InvalidSessionIdException, TimeoutException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from sites_bot import browser_agent
from sites_bot import external as ext
from sites_bot import platforms as pf
from common.ledger import Ledger
from common.models import ApplyStatus, JobPosting, Profile, RunSummary, ScoredJob, Settings
from common.run import EXIT_FAILED, EXIT_LOGIN, EXIT_OK, EXIT_QUOTA

HIRIST = pf.BOARDS["hirist"]
INSTAHYRE = pf.BOARDS["instahyre"]


def test_hirist_cards_read_into_jobs():
    job = pf.card_to_job(
        HIRIST,
        "https://www.hirist.tech/j/eucloid-ai-engineer-1677001",
        "Eucloid - AI Engineer",
        ["Eucloid - AI Engineer", "3 - 6 yrs", "Chennai", "3.8", "23+ Reviews", "Artificial Intelligence",
         "Generative AI", "+1", "Posted 5 days ago"],
    )
    assert job.job_id == "hirist:1677001"
    assert (job.company, job.title, job.experience, job.location) == ("Eucloid", "AI Engineer", "3 - 6 yrs", "Chennai")
    assert job.tags == ["Artificial Intelligence", "Generative AI"]
    assert (job.posted_label, job.posted_days_ago) == ("5 days ago", 5.0)


def test_instahyre_cards_keep_the_company_blurb_as_description():
    blurb = ("Swimlane is a tech-led startup that provides cloud-scale, low-code security automation for "
             "security-forward organizations worldwide.")
    job = pf.card_to_job(
        INSTAHYRE,
        "https://www.instahyre.com/job-427622-ai-engineer-ai-ml-at-swimlane-work-from-home/",
        "Swimlane - AI Engineer (AI / ML)",
        ["Swimlane - AI Engineer (AI / ML)", "Work From Home", "Founded in 2014", "200-500 employees",
         "View job »", blurb, "Machine Learning", "Agentic AI"],
    )
    assert job.job_id == "instahyre:427622"
    assert (job.company, job.title, job.location) == ("Swimlane", "AI Engineer (AI / ML)", "Work From Home")
    assert job.description == blurb
    assert job.tags == ["Machine Learning", "Agentic AI"]
    assert job.posted_days_ago is None


def test_search_pages_follow_each_boards_address_scheme():
    assert pf.search_url(HIRIST, "LLM evaluation") == "https://www.hirist.com/search/llm-evaluation"
    assert pf.search_url(INSTAHYRE, "AI Engineer") == "https://www.instahyre.com/ai-engineer-jobs/"


def test_boards_come_from_the_flag_then_the_setting():
    settings = Settings(platforms="instahyre, nope")
    assert [b.name for b in pf.chosen_boards(None, settings)] == ["instahyre"]
    assert [b.name for b in pf.chosen_boards(["hirist"], settings)] == ["hirist"]
    assert {b.name for b in pf.chosen_boards(["all"], settings)} == set(pf.BOARDS)


# ---------------------------------------------------------------------------
# One job
# ---------------------------------------------------------------------------


class _Switch:
    def window(self, handle):
        pass


class _Driver:
    current_window_handle = "board"
    window_handles = ["board"]
    switch_to = _Switch()


@pytest.fixture
def board_page(monkeypatch, tmp_path):
    """A board job page whose behaviour each test sets: what the Apply click leads to, and the reload."""
    state = {"applied_before": False, "landed": "applied", "verified": True, "form": (True, ["Phone"], []),
             "clicks": 0, "buttons": ["Apply"]}
    monkeypatch.setattr(pf, "safe_get", lambda driver, url: True)
    monkeypatch.setattr(pf, "PAGE_WAIT_S", 0)
    monkeypatch.setattr(pf, "human_pause", lambda *a: None)
    monkeypatch.setattr(pf, "shows_applied", lambda driver, board: state["applied_before"])
    monkeypatch.setattr(pf, "signed_out", lambda driver, board: False)
    monkeypatch.setattr(pf, "_controls", lambda driver, pattern: list(state["buttons"]) if "apply" in pattern else [])
    monkeypatch.setattr(pf, "_field_labels", lambda driver: set())
    monkeypatch.setattr(pf, "_wait_after_click", lambda *a: state["landed"])
    monkeypatch.setattr(pf, "_verified", lambda driver, board, job: state["verified"])
    monkeypatch.setattr(pf, "answer_form", lambda *a: state["form"])
    monkeypatch.setattr(ext, "_page_text", lambda driver: "AI Engineer at Acme")
    monkeypatch.setattr(ext, "_control_text", lambda control: control)
    monkeypatch.setattr(ext, "_current_url", lambda driver: "https://www.hirist.com/j/acme-ai-engineer-1")
    monkeypatch.setattr(ext, "return_to", lambda *a: None)
    monkeypatch.setattr(pf, "_names_from_page", lambda *a: None)

    def click(driver, element):
        state["clicks"] += 1

    monkeypatch.setattr(ext, "_click", click)
    browser_agent.reset()
    return state


def _settings(tmp_path, **values):
    return Settings(data_dir=str(tmp_path / "user" / "inputs"), report_dir=str(tmp_path / "reports"), **values)


def _job(number="1"):
    return JobPosting(job_id="hirist:%s" % number, url="https://www.hirist.com/j/acme-ai-engineer-%s" % number,
                      title="AI Engineer", company="Acme")


def _apply(tmp_path, dry_run=False, **values):
    return pf.apply_to(_Driver(), HIRIST, _job(), Profile(full_name="Jane"), None, _settings(tmp_path, **values),
                       None, dry_run)


def test_a_one_click_apply_counts_only_after_the_reload_shows_applied(board_page, tmp_path):
    result = _apply(tmp_path)
    assert result.status == ApplyStatus.APPLIED_PLATFORM
    assert result.quota_consumed is False
    assert board_page["clicks"] == 1

    board_page["verified"] = False
    result = _apply(tmp_path)
    assert result.status == ApplyStatus.ERROR
    assert result.detail.startswith("Submit was clicked")


def test_a_dry_run_finds_the_button_and_clicks_nothing(board_page, tmp_path):
    result = _apply(tmp_path, dry_run=True)
    assert result.status == pf.DRY_RUN
    assert "'Apply'" in result.detail
    assert board_page["clicks"] == 0


def test_a_job_already_applied_to_is_left_alone(board_page, tmp_path):
    board_page["applied_before"] = True
    assert _apply(tmp_path).status == ApplyStatus.ALREADY_APPLIED
    assert board_page["clicks"] == 0


def test_the_boards_own_form_is_answered_then_verified(board_page, tmp_path):
    board_page["landed"] = "form"
    result = _apply(tmp_path)
    assert result.status == ApplyStatus.APPLIED_PLATFORM
    assert result.questions_answered == 1


def test_a_form_question_without_an_answer_goes_to_her_list(board_page, tmp_path):
    board_page["landed"] = "form"
    board_page["form"] = (False, ["Phone"], ["Notice period buyout amount*"])
    result = _apply(tmp_path)
    assert result.status == ApplyStatus.EXTERNAL_MANUAL
    assert "Notice period buyout amount*" in result.detail
    entry = ext.pending_company_sites(_settings(tmp_path))[0]
    assert entry["company"] == "Acme" and entry["left for you"] == "Notice period buyout amount*"


def test_a_company_site_redirect_is_listed_when_company_sites_are_off(board_page, tmp_path):
    board_page["landed"] = "site"
    result = _apply(tmp_path, external_apply=False)
    assert result.status == ApplyStatus.EXTERNAL_SKIPPED
    assert "EXTERNAL_APPLY is off" in ext.pending_company_sites(_settings(tmp_path))[0]["why"]


def test_a_company_site_is_kept_for_the_next_run_while_the_model_is_out(board_page, tmp_path):
    from common import llm

    board_page["landed"] = "site"
    llm.note_out_of_quota("You've hit your session limit · resets 3pm (Asia/Calcutta)")
    result = _apply(tmp_path, external_apply=True)
    assert result.status == ApplyStatus.EXTERNAL_SKIPPED
    entry = ext.pending_company_sites(_settings(tmp_path))[0]
    assert "waiting for the model" in entry["why"]
    assert ext.retryable(entry), "it waits for the model, not for you"


def test_no_apply_button_is_reported_with_what_was_there(board_page, tmp_path, monkeypatch):
    board_page["buttons"] = []
    monkeypatch.setattr(ext, "_visible_controls", lambda driver: ["Save", "Share"])
    result = _apply(tmp_path)
    assert result.status == ApplyStatus.NO_APPLY_BUTTON
    assert "Save, Share" in result.detail


# ---------------------------------------------------------------------------
# A run on one board
# ---------------------------------------------------------------------------


def test_a_board_run_applies_up_to_the_limit_without_touching_naukri_quota(board_page, tmp_path, monkeypatch, caplog):
    from naukri_bot import ranking
    from common import report

    jobs = [_job(str(n)) for n in range(1, 5)]
    monkeypatch.setattr(pf, "collect", lambda driver, board, keywords, limit, pages=1, locations=(): jobs)
    monkeypatch.setattr(ranking, "rank", lambda profile, found, client, settings, source="": [
        ScoredJob(job=job, score=80.0 - i, reasons=[]) for i, job in enumerate(found)])
    monkeypatch.setattr("naukri_bot.cli._pause_between_applications", lambda settings: None)
    settings = _settings(tmp_path, db_path=str(tmp_path / "t.db"), min_score=50.0)
    ledger = Ledger(settings.db_path)

    with caplog.at_level('INFO'):
        summary = pf.run_board(_Driver(), HIRIST, settings, Profile(full_name="Jane"), ledger, None, None, 2, False, None)
    assert 'eligible for a target of 2' in caplog.text
    assert 'short of the target of 50' not in caplog.text

    assert (summary.collected, summary.applied, summary.attempted) == (4, 2, 2)
    assert ledger.has_applied("hirist:1") and ledger.has_applied("hirist:2") and not ledger.has_applied("hirist:3")
    assert ledger.quota_used() == 0
    ledger.close()
    text = report.build_report(settings, date.today())
    assert "- Applied: 0 on Naukri, 2 on other job boards, 0 on company sites" in text
    assert "| Hirist | [job](https://www.hirist.com/j/acme-ai-engineer-1) |" in text


def test_a_signed_out_board_stops_before_collecting(board_page, tmp_path, monkeypatch):
    monkeypatch.setattr(pf, "signed_out", lambda driver, board: True)
    monkeypatch.setattr(pf, "collect", lambda *a: pytest.fail("collected while signed out"))
    settings = _settings(tmp_path, db_path=str(tmp_path / "t.db"))
    ledger = Ledger(settings.db_path)
    assert pf.run_board(_Driver(), HIRIST, settings, Profile(), ledger, None, None, 2, False, None).collected == 0
    ledger.close()


def test_a_similar_job_called_applied_scientist_is_not_an_applied_marker():
    import re

    assert re.search(HIRIST.applied, "Applied", re.I)
    assert re.search(HIRIST.applied, "Applied on 10 Oct", re.I)
    assert not re.search(HIRIST.applied, "Applied Scientist - Agentic AI 4 - 11 yrs Mumbai Posted 1 week ago", re.I)


def test_the_job_page_title_gives_the_real_company():
    class _Titled:
        title = "LLM Engineer - RAG/Prompt Engineering - HiringBlaze | hirist.com"

    job = JobPosting(job_id="hirist:1", url="u", title="RAG/Prompt Engineering", company="LLM Engineer")
    pf._names_from_page(_Titled(), HIRIST, job)
    assert (job.title, job.company) == ("LLM Engineer - RAG/Prompt Engineering", "HiringBlaze")


def test_a_page_title_that_repeats_the_company_keeps_it_once():
    class _Titled:
        title = "SMARTnCODE - Generative AI Engineer/LLM Integration Specialist - SMARTnCODE | hirist.tech"

    job = JobPosting(job_id="hirist:2", url="u", title="Generative AI Engineer", company="SMARTnCODE")
    pf._names_from_page(_Titled(), HIRIST, job)
    assert (job.title, job.company) == ("Generative AI Engineer/LLM Integration Specialist", "SMARTnCODE")


class _ClosedDriver(_Driver):
    @property
    def window_handles(self):
        from selenium.common.exceptions import InvalidSessionIdException

        raise InvalidSessionIdException("invalid session id: the browser has closed the connection")


def test_a_browser_that_closed_mid_run_is_reopened_and_the_run_goes_on(board_page, tmp_path, monkeypatch):
    from naukri_bot import ranking

    jobs = [_job(str(n)) for n in range(1, 4)]
    monkeypatch.setattr(pf, "collect", lambda driver, board, keywords, limit, pages=1, locations=(): jobs)
    monkeypatch.setattr(ranking, "rank", lambda profile, found, client, settings, source="": [
        ScoredJob(job=job, score=80.0 - i, reasons=[]) for i, job in enumerate(found)])
    monkeypatch.setattr("naukri_bot.cli._pause_between_applications", lambda settings: None)
    used = []
    real_apply = pf.apply_to
    monkeypatch.setattr(pf, "apply_to", lambda driver, *a: used.append(driver) or real_apply(driver, *a))
    settings = _settings(tmp_path, db_path=str(tmp_path / "t.db"), min_score=50.0)
    ledger = Ledger(settings.db_path)
    fresh = _Driver()

    summary = pf.run_board(_ClosedDriver(), HIRIST, settings, Profile(full_name="Jane"), ledger, None, None, 2, False,
                           None, restart=lambda: fresh)

    assert summary.applied == 2 and used == [fresh, fresh]
    ledger.close()


def test_without_a_way_to_reopen_the_browser_the_board_stops(board_page, tmp_path, monkeypatch):
    from naukri_bot import ranking

    monkeypatch.setattr(pf, "collect", lambda driver, board, keywords, limit, pages=1, locations=(): [_job("1")])
    monkeypatch.setattr(ranking, "rank", lambda profile, found, client, settings, source="": [
        ScoredJob(job=job, score=80.0, reasons=[]) for job in found])
    monkeypatch.setattr(pf, "apply_to", lambda *a: pytest.fail("applied without a browser"))
    settings = _settings(tmp_path, db_path=str(tmp_path / "t.db"), min_score=50.0)
    ledger = Ledger(settings.db_path)

    summary = pf.run_board(_ClosedDriver(), HIRIST, settings, Profile(full_name="Jane"), ledger, None, None, 2, False,
                           None, restart=lambda: None)

    assert summary.attempted == 0
    ledger.close()


def test_hirists_applied_address_counts_as_applied(monkeypatch):
    monkeypatch.setattr(pf, "shows_applied", lambda driver, board: False)
    monkeypatch.setattr(pf, "_field_labels", lambda driver: set())
    monkeypatch.setattr(ext, "_current_url", lambda driver: "https://www.hirist.com/job/applied?jobId=1677301")
    assert pf._wait_after_click(_Driver(), HIRIST, ["board"], 1.0, set()) == "applied"


def test_instahyres_application_sent_button_is_the_applied_marker():
    instahyre = pf.BOARDS["instahyre"]
    assert re.search(instahyre.applied, "Application sent!", re.I)
    assert not re.search(instahyre.applied, "Apply", re.I)


def test_an_instahyre_page_title_gives_title_and_company():
    class _Titled:
        title = "Staff LLM Data Scientist job at TIFIN - Instahyre"

    job = JobPosting(job_id="instahyre:1", url="u", title="Staff", company="?")
    pf._names_from_page(_Titled(), pf.BOARDS["instahyre"], job)
    assert (job.title, job.company) == ("Staff LLM Data Scientist", "TIFIN")


def test_two_applications_the_board_never_confirmed_stop_the_board(board_page, tmp_path, monkeypatch):
    from naukri_bot import ranking

    jobs = [_job(str(n)) for n in range(1, 5)]
    monkeypatch.setattr(pf, "collect", lambda driver, board, keywords, limit, pages=1, locations=(): jobs)
    monkeypatch.setattr(ranking, "rank", lambda profile, found, client, settings, source="": [
        ScoredJob(job=job, score=80.0 - i, reasons=[]) for i, job in enumerate(found)])
    board_page["landed"], board_page["verified"] = "applied", False
    settings = _settings(tmp_path, db_path=str(tmp_path / "t.db"), min_score=50.0)
    ledger = Ledger(settings.db_path)

    summary = pf.run_board(_Driver(), HIRIST, settings, Profile(full_name="Jane"), ledger, None, None, 2, False, None)

    assert (summary.attempted, summary.errors, summary.applied) == (2, 2, 0)
    ledger.close()


class _MarkerPage(_Driver):
    """What _MARKERS_SCRIPT returns: the texts of shown controls outside the navigation."""

    def __init__(self, texts):
        self.texts = texts

    def execute_script(self, script, *args):
        assert script == pf._MARKERS_SCRIPT
        return self.texts


def test_a_disabled_application_sent_button_shows_the_job_applied():
    instahyre = pf.BOARDS["instahyre"]
    assert pf.shows_applied(_MarkerPage(["Application sent!"]), instahyre)
    assert not pf.shows_applied(_MarkerPage(["Apply"]), instahyre)


def test_the_applied_tab_in_the_top_bar_is_not_counted():
    assert "nav, header" in pf._MARKERS_SCRIPT and "[role='navigation']" in pf._MARKERS_SCRIPT
    assert not pf.shows_applied(_MarkerPage(["Save", "Apply"]), pf.BOARDS["wellfound"])


def test_cutshort_cards_read_company_meta_line_and_date():
    cutshort = pf.BOARDS["cutshort"]
    href = "https://cutshort.io/job/Data-Scientist-Agentic-AI-Bengaluru-VY-SYSTEMS-PRIVATE-LIMITED-Z13Xrplb"
    lines = ["Data Scientist – Agentic AI", "at VY SYSTEMS PRIVATE LIMITED", "Posted by Vaishnavi E", "Apply now",
             "Bengaluru (Bangalore), Hyderabad · 5 - 8 years · ₹2L - ₹15L / yr · Profitable · Posted 7 Oct 2026",
             "Python", "GenAI/LLM", "+8 more"]
    job = pf.card_to_job(cutshort, href, "Data Scientist – Agentic AI", lines)
    assert job.job_id == "cutshort:Z13Xrplb"
    assert (job.title, job.company) == ("Data Scientist – Agentic AI", "VY SYSTEMS PRIVATE LIMITED")
    assert (job.location, job.experience, job.posted_label) == ("Bengaluru (Bangalore), Hyderabad", "5 - 8 years", "7 Oct 2026")
    assert job.posted_days_ago is not None and job.tags == ["Profitable", "Python", "GenAI/LLM"]
    assert re.search(cutshort.apply, "Apply to this job", re.I) and not re.search(cutshort.apply, "Apply now", re.I)


def test_a_cutshort_page_title_gives_title_and_company():
    class _Titled:
        title = "VY SYSTEMS PRIVATE LIMITED is hiring Data Scientist – Agentic AI job in Bengaluru (Bangalore), Hyderabad | Cutshort"

    job = JobPosting(job_id="cutshort:1", url="u", title="?", company="?")
    pf._names_from_page(_Titled(), pf.BOARDS["cutshort"], job)
    assert (job.title, job.company) == ("Data Scientist – Agentic AI", "VY SYSTEMS PRIVATE LIMITED")


class _CutshortControl:
    def __init__(self, text: str, on_click: Callable[[], None]) -> None:
        self.text = text
        self.click = on_click

    def get_attribute(self, _name: str) -> None:
        return None


def _click_cutshort_public_apply(_driver: _Driver, control: _CutshortControl) -> None:
    if control.text != "Apply to this job":
        pytest.fail("signed-in Apply and Submit must use the direct click")
    control.click()


def test_cutshorts_second_apply_is_clicked_and_checked_on_its_own_job_view(board_page, tmp_path, monkeypatch):
    cutshort = pf.BOARDS["cutshort"]
    view = "https://cutshort.io/profile/all-jobs?jobid=6ac4"
    board_page["buttons"] = ["Apply to this job"]
    record_click = ext._click

    def controls(driver: _Driver, pattern: str) -> list[_CutshortControl]:
        if pattern == cutshort.second_apply:
            return [_CutshortControl("Apply now", lambda: record_click(driver, "Apply now"))]
        names = board_page["buttons"] if "apply" in pattern else []
        return [_CutshortControl(name, lambda name=name: record_click(driver, name)) for name in names]

    monkeypatch.setattr(pf, "_controls", controls)
    monkeypatch.setattr(ext, "_control_text", lambda control: control.text)
    monkeypatch.setattr(ext, "_click", _click_cutshort_public_apply)
    monkeypatch.setattr(ext, "_current_url", lambda driver: view)
    checked = []
    monkeypatch.setattr(pf, "_verified", lambda driver, board, job: checked.append(job.url) or True)
    settings = _settings(tmp_path)
    job = JobPosting(job_id="cutshort:D0w2CmQz", url="https://cutshort.io/job/Python-AI-Developer-Wissen-D0w2CmQz",
                     title="Python + AI Developer", company="Wissen Technology")

    result = pf.apply_to(_Driver(), cutshort, job, Profile(full_name="Jane"), None, settings, None, False)

    assert result.status == ApplyStatus.APPLIED_PLATFORM
    assert board_page["clicks"] == 2 and checked == [view]


def test_update_profile_needs_the_agent_to_say_done(monkeypatch):
    from sites_bot import browser_agent, platforms, profile_agent

    board = platforms.BOARDS["hirist"]
    monkeypatch.setattr(platforms, "safe_get", lambda driver, url: True)
    monkeypatch.setattr(platforms, "signed_out", lambda driver, b: False)
    monkeypatch.setattr(platforms.time, "sleep", lambda s: None)
    monkeypatch.setattr(browser_agent, "facts_text", lambda profile, settings: "facts")
    monkeypatch.setattr(profile_agent, '_read_profile', lambda driver, board: 'About Verified profile')
    prompts, systems = [], []

    def agent(status):
        def run_agent(driver, settings, prompt, workdir, files=(), system=""):
            prompts.append(prompt)
            systems.append(system)
            return browser_agent.AgentRun(report={"status": status, "why": "w", "notes": "n",
                                                  "sections": [{"name": "About", "action": "already_ok",
                                                                "after": "Verified profile"}]},
                                          workdir=workdir, seconds=1.0)
        return run_agent

    settings = Settings(report_dir="reports")
    monkeypatch.setattr(browser_agent, "run_agent", agent("done"))
    assert platforms.update_profile(object(), board, settings, None)
    assert "Do not apply to any job" in prompts[0] and systems[0].startswith("# Hirist profile agent")
    monkeypatch.setattr(browser_agent, "run_agent", agent("needs_you"))
    assert not platforms.update_profile(object(), board, settings, None)
    assert platforms.update_profile(object(), board, settings, None, dry_run=True)

    from linkedin_bot import update_profile as linkedin_profile
    from naukri_bot import update_profile as naukri_profile

    monkeypatch.setattr(browser_agent, "run_agent", agent("done"))
    for site in (linkedin_profile, naukri_profile):
        assert platforms.update_profile(object(), site.PROFILE_BOARD, settings, None, extra="EXTRA-%s" % site.__name__)
        assert prompts[-1].count("EXTRA-%s" % site.__name__) == 1 and urlparse(site.PROFILE_URL).netloc in prompts[-1]
        assert systems[-1].startswith("# %s profile agent" % site.PROFILE_BOARD.label)

    # With her facts but no LLM-written plan, the profile is not touched with canned text.
    calls = len(prompts)
    monkeypatch.setattr(platforms.profile_plan, "plan_for", lambda profile, settings: None)
    assert not platforms.update_profile(object(), board, settings, object())
    assert len(prompts) == calls


def test_a_signed_out_board_gets_its_profile_created_and_tracked_in_memory(monkeypatch):
    from common import memory
    from sites_bot import browser_agent, platforms, profile_agent

    board = platforms.BOARDS["hirist"]
    # signed out on the page and again after a reload, twice; signed in once the agent has run
    sessions = iter([True, True, True, True, False])
    monkeypatch.setattr(platforms, "safe_get", lambda driver, url: True)
    monkeypatch.setattr(platforms, "signed_out", lambda driver, b: next(sessions))
    monkeypatch.setattr(platforms.time, "sleep", lambda s: None)
    monkeypatch.setattr(browser_agent, "facts_text", lambda profile, settings: "facts")
    monkeypatch.setattr(profile_agent, '_read_profile', lambda driver, board: 'About Verified profile')
    prompts = []

    def run_agent(driver, settings, prompt, workdir, files=(), system=""):
        prompts.append(prompt)
        notes = "Account created. Profile at https://www.hirist.com/profile/me" if len(prompts) == 1 else "saved"
        return browser_agent.AgentRun(report={"status": "done", "why": "", "notes": notes,
                                              "sections": [{"name": "About", "action": "already_ok",
                                                            "after": "Verified profile"}]},
                                      workdir=workdir, seconds=1.0)

    monkeypatch.setattr(browser_agent, "run_agent", run_agent)
    settings = Settings(report_dir="reports")
    assert not platforms.update_profile(object(), board, settings, None, create=False)
    assert prompts == []
    assert platforms.update_profile(object(), board, settings, None, create=True)
    assert "create the account" in prompts[0] and "Do not apply to any job" in prompts[1]
    tracked = memory.load_profiles()["hirist"]
    assert tracked["url"] == "https://www.hirist.com/profile/me"
    assert tracked["created_at"] and tracked["last_action"] == memory.PROFILE_UPDATED
    assert [h["action"] for h in tracked["history"]] == [memory.PROFILE_CREATED, memory.PROFILE_UPDATED]


def test_every_board_is_its_own_bot(monkeypatch):
    import importlib

    for name in ("hirist", "instahyre", "cutshort", "wellfound"):
        bot = importlib.import_module("%s_bot.cli" % name)
        assert pf.BOARDS[name] is bot.BOARD and bot.BOARD.name == name
        seen = []
        monkeypatch.setattr(pf, "main", lambda argv=None, only=None: seen.append((argv, only)) or 0)
        assert bot.main(["--dry-run"]) == 0
        assert seen == [(["--dry-run"], bot.BOARD)]
        profile = importlib.import_module("%s_bot.update_profile" % name)
        seen.clear()
        profile.main(["-v"])
        assert seen == [(["-v", "--profile-only"], bot.BOARD)]


def test_a_board_that_restores_its_session_on_the_first_page_is_signed_in(monkeypatch):
    """Hirist answers a new browser's first visit with its Login page and shows the job feed on the next."""
    shown, loads = [["Login"], []], []
    monkeypatch.setattr(pf, "_controls", lambda driver, pattern: shown.pop(0))
    monkeypatch.setattr(pf, "safe_get", lambda driver, url: loads.append(url) or True)
    monkeypatch.setattr(pf, "PAGE_WAIT_S", 0)
    assert pf.still_signed_out(object(), HIRIST, HIRIST.home) is False
    assert loads == [HIRIST.home]
    shown[:] = [["Login"], ["Login"]]
    assert pf.still_signed_out(object(), HIRIST, HIRIST.home) is True


def test_a_run_started_by_hand_opens_each_board_in_its_own_browser_profile(tmp_path, monkeypatch):
    """Not the main profile Naukri, Morrow Connections and Studio share, and not one Chrome for every board."""
    from types import SimpleNamespace
    from common import answers, browser, ledger as ledger_module, llm, profile as profile_module
    from common import resume as resume_module, run as run_module
    from common.browser import BrowserError

    main = tmp_path / "browser" / "naukri"
    monkeypatch.setenv("BROWSER_PROFILE_DIR", str(main))
    monkeypatch.setattr(profile_module, "load_profile", lambda settings: Profile(full_name="T"))
    monkeypatch.setattr(run_module, "keep_log", lambda settings, name: None)
    monkeypatch.setattr(ledger_module, "open_ledger", lambda settings: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(llm, "build_client", lambda settings: None)
    monkeypatch.setattr(answers, "AnswerEngine", lambda *args: None)
    monkeypatch.setattr(resume_module, "build_base_pdf", lambda settings: None)
    opened = []

    def no_browser(settings):
        opened.append(settings.browser_profile_dir)
        raise BrowserError("no browser in tests")

    monkeypatch.setattr(browser, "create_driver", no_browser)
    assert pf.main(["--site", "hirist", "--site", "instahyre", "--dry-run"]) == run_module.EXIT_FAILED
    assert opened == [str((tmp_path / "browser" / "lanes" / name).resolve()) for name in ("hirist", "instahyre")]


@pytest.fixture
def offline_board_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Settings:
    from common import browser, config, llm, profile, report, resume, run

    settings = _settings(tmp_path, db_path=str(tmp_path / "boards.db"), browser_profile_dir="", min_score=50)
    monkeypatch.setattr(config, "load_settings", lambda *args: settings)
    monkeypatch.setattr(profile, "load_profile", lambda settings: Profile(full_name="Jane"))
    monkeypatch.setattr(run, "keep_log", lambda *args: None)
    monkeypatch.setattr(llm, "build_client", lambda settings: None)
    monkeypatch.setattr(resume, "build_base_pdf", lambda settings: None)
    monkeypatch.setattr(report, "update_quietly", lambda settings: None)
    monkeypatch.setattr(_Driver, "quit", lambda self: None, raising=False)
    monkeypatch.setattr(browser, "create_driver", lambda settings: _Driver())
    monkeypatch.setattr(pf, "safe_get", lambda *args, **kwargs: True)
    monkeypatch.setattr(pf, "PAGE_WAIT_S", 0)
    monkeypatch.setattr(pf, "signed_out", lambda *args: False)
    monkeypatch.setattr(pf, "apply_to", lambda *args: pytest.fail("unexpected application attempt"))
    return settings


@pytest.mark.parametrize("lost_at", ["navigation", "timeout probe", "scroll", "cards", "next"])
def test_board_cli_fails_incomplete_collection_without_replaying_clicks(
    offline_board_cli: Settings, monkeypatch: pytest.MonkeyPatch, lost_at: str,
) -> None:
    from common import browser
    from instahyre_bot import questionnaires
    from naukri_bot import ranking

    settings = offline_board_cli
    settings.keywords = ["AI Engineer", "Data Scientist"]
    settings.pages_per_keyword = 2 if lost_at == "next" else 1
    feed = INSTAHYRE.feeds[0]
    search = pf.search_url(INSTAHYRE, settings.keywords[0])
    commands_after_loss: list[str] = []
    followups: list[int] = []
    ranked: list[JobPosting] = []

    class Driver(_Driver):
        page = ""
        closed = False

        def command(self, operation: str, *, lose_session: bool = False) -> None:
            if self.closed:
                commands_after_loss.append(operation)
            if self.closed or lose_session:
                self.closed = True
                raise InvalidSessionIdException("invalid session id")

        def get(self, url: str) -> None:
            self.command(url, lose_session=url == search and lost_at == "navigation")
            if url == search and lost_at == "timeout probe":
                raise TimeoutException("page load timed out")
            self.page = url

        @property
        def current_url(self) -> str:
            self.command("timeout probe", lose_session=True)
            return self.page

        def execute_script(self, script: str, *args: str) -> int | list[dict[str, str]]:
            if script == INSTAHYRE.next_script:
                self.command("next", lose_session=lost_at == "next")
                return 0
            if "window.scrollBy" in script:
                self.command("scroll", lose_session=self.page == search and lost_at == "scroll")
                return 100
            if args:
                self.command("cards", lose_session=self.page == search and lost_at == "cards")
                if self.page == feed:
                    return [{"href": "https://www.instahyre.com/job-1-ai-engineer/", "heading": "AI Engineer"}]
            return []

    monkeypatch.setattr(browser, "create_driver", lambda settings: Driver())
    monkeypatch.setattr(pf, "safe_get", browser.safe_get)
    monkeypatch.setattr(browser.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(questionnaires, "finish_pending", lambda *args, limit: followups.append(limit))
    monkeypatch.setattr(ranking, "rank", lambda profile, jobs, *args, **kwargs: ranked.extend(jobs) or [])

    assert pf.main(["--ignore-window", "--limit", "1"], only=INSTAHYRE, native_budget=lambda: 1) == EXIT_FAILED
    assert commands_after_loss == []
    assert followups == [1]
    assert ranked == []
    with Ledger(settings.db_path) as ledger:
        [run] = ledger.runs_between("2000-01-01", "9999-01-01")
    assert run["summary"]["failed_stage"] == "candidate_collection"


def test_board_cli_reports_confirmed_sign_out_and_finishes_other_boards(
    offline_board_cli: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pf, "signed_out", lambda driver, board: board is INSTAHYRE)

    def collect_empty(driver: _Driver, board: pf.Board, *args: str | int | list[str]) -> list[JobPosting]:
        assert board is HIRIST, "collected while signed out"
        return []

    monkeypatch.setattr(pf, "collect", collect_empty)
    code = pf.main(["--ignore-window", "--site", "instahyre", "--site", "hirist"])

    with Ledger(offline_board_cli.db_path) as ledger:
        runs = ledger.runs_between("0000", "9999")
    assert [(row["summary"]["board"], row["collected"], row["attempted"]) for row in runs] == [
        ("instahyre", 0, 0), ("hirist", 0, 0),
    ]
    assert all(row["finished_at"] for row in runs)
    assert code == EXIT_LOGIN


def test_board_cli_reports_expired_session_and_keeps_confirmed_counts(
    offline_board_cli: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hirist_bot.cli import main
    from naukri_bot import ranking

    jobs = [_job(str(n)) for n in (1, 2, 3)]
    monkeypatch.setattr(pf, "collect", lambda *args: jobs)
    monkeypatch.setattr(ranking, "rank", lambda profile, found, *args, **kwargs: [
        ScoredJob(job=job, score=80.0 - i, reasons=[]) for i, job in enumerate(found)])
    monkeypatch.setattr("naukri_bot.cli._pause_between_applications", lambda settings: None)
    statuses = {jobs[0].job_id: ApplyStatus.APPLIED_PLATFORM, jobs[1].job_id: ApplyStatus.SESSION_EXPIRED}
    monkeypatch.setattr(pf, "apply_to", lambda driver, board, job, *args: pf._result(job, statuses[job.job_id], ""))

    code = main(["--ignore-window", "--limit", "3"])

    with Ledger(offline_board_cli.db_path) as ledger:
        record, = ledger.runs_between("0000", "9999")
        assert ledger.has_applied(jobs[0].job_id)
    assert record["finished_at"]
    assert (record["collected"], record["attempted"], record["applied"], record["summary"]["errors"]) == (3, 2, 1, 1)
    assert code == EXIT_LOGIN


def test_board_cli_returns_ok_when_empty_search_completes(
    offline_board_cli: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hirist_bot.cli import main

    monkeypatch.setattr(pf, "collect", lambda *args: [])
    assert main(["--ignore-window"]) == EXIT_OK


@pytest.mark.parametrize("rated,score,quota,expected_exit", [
    pytest.param(9, 80, False, EXIT_FAILED, id="below-coverage"),
    pytest.param(9, 80, True, EXIT_QUOTA, id="actual-quota"),
    pytest.param(10, 40, False, EXIT_OK, id="coverage-met-no-eligible-jobs"),
])
def test_instahyre_command_distinguishes_rank_coverage_from_no_eligible_jobs(
    offline_board_cli: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    rated: int, score: int, quota: bool, expected_exit: int,
) -> None:
    from common import llm
    from instahyre_bot import questionnaires
    from naukri_bot import ranking

    offline_board_cli.min_llm_rank_coverage = 0.5
    jobs = [_job(str(n)) for n in range(20)]
    monkeypatch.setattr(pf, "collect", lambda *args: jobs)
    monkeypatch.setattr(llm, "build_client", lambda settings: SimpleNamespace())
    monkeypatch.setattr(questionnaires, "finish_pending", lambda *args, **kwargs: None)

    def rank(
        profile: Profile, found: list[JobPosting], client: SimpleNamespace, settings: Settings, *, source: str,
    ) -> list[ScoredJob]:
        if quota:
            llm.note_out_of_quota("Test model session limit reached")
        return [ScoredJob(job=job, score=score, reasons=[], llm_score=score if i < rated else None)
                for i, job in enumerate(found)]

    monkeypatch.setattr(ranking, "rank", rank)
    monkeypatch.setattr(sys, "argv", ["instahyre_bot", "--ignore-window"])

    with pytest.raises(SystemExit) as exc:
        runpy.run_module("instahyre_bot", run_name="__main__")

    assert exc.value.code == expected_exit
    with Ledger(offline_board_cli.db_path) as ledger:
        record, = ledger.runs_between("0000", "9999")
    assert (record["collected"], record["attempted"], record["applied"]) == (20, 0, 0)
    if rated == 9:
        assert "Instahyre" in caplog.text and "45%" in caplog.text and "50%" in caplog.text


def test_model_limit_pauses_only_the_affected_pipeline_lane(offline_board_cli, tmp_path, monkeypatch):
    from common import llm
    from common.memory import Memory
    from pipeline import run

    seen = []
    def update(driver, board, *args, **kwargs):
        seen.append(board.name)
        assert not llm.browser_quota()
        if seen == ["hirist"]:
            llm.note_out_of_quota("You've hit your session limit · resets 3pm", browser=True)
            return False
        return True

    monkeypatch.setattr(pf, "update_profile", update)
    monkeypatch.setattr(run, "sync_applied", lambda *args: None)
    args = run.parse_args(["--bots", "1"])
    day = date(2026, 1, 2)
    stages = [run.Stage("profile:hirist", lambda: pf.main(["--profile-only"], only=HIRIST)),
              run.Stage("apply:hirist", lambda: seen.append("apply") or 0),
              run.Stage("profile:instahyre", lambda: pf.main(["--profile-only"], only=INSTAHYRE))]
    assert run.run_day(args, stages, Memory(tmp_path, day)) == EXIT_OK
    checkpoint = Memory(tmp_path, day)
    assert checkpoint.stage("profile:hirist")["status"] == "pending"
    assert "out of quota" in checkpoint.stage("profile:hirist")["detail"]
    assert checkpoint.left() == ["profile:hirist", "apply:hirist"]
    assert seen == ["hirist", "instahyre"]
    assert run.run_day(run.parse_args(["continue", "--bots", "1"]), stages, checkpoint) == EXIT_OK
    assert seen == ["hirist", "instahyre", "hirist", "apply"]


def test_first_browser_quota_stops_board_job_loop(offline_board_cli, monkeypatch):
    from common import llm
    from common.run import EXIT_QUOTA
    from naukri_bot import ranking

    jobs = [_job(str(n)) for n in range(3)]
    monkeypatch.setattr(pf, "collect", lambda *args: jobs)
    monkeypatch.setattr(ranking, "rank", lambda *args, **kw: [ScoredJob(job=j, score=85, reasons=[]) for j in jobs])
    visited = []
    def apply(driver, board, job, *args):
        visited.append(job.job_id)
        llm.note_out_of_quota("You've hit your session limit", browser=True)
        return pf._result(job, ApplyStatus.EXTERNAL_MANUAL, "Check the application before retrying")

    monkeypatch.setattr(pf, "apply_to", apply)
    assert pf.main(["--ignore-window"], only=HIRIST) == EXIT_QUOTA
    assert len(visited) == 1
    with Ledger(offline_board_cli.db_path) as ledger:
        record, = ledger.runs_between("0000", "9999")
    assert record["attempted"] == 1 and record["summary"]["errors"] == 0


@pytest.mark.parametrize("limit_flag,saved_limit,saved_dry_run,target,followups,attempted,applied", [
    (None, None, False, None, [10], 3, 2),
    (" ", 1, False, 1, [1], 2, 1),
    ("15", 1, False, 15, [10], 3, 2),
    ("0", None, False, 0, [], 0, 0),
    (None, None, True, None, [], 3, 0),
])
def test_board_cli_uses_its_own_budget_and_leaves_held_jobs_alone(
    offline_board_cli: Settings, monkeypatch: pytest.MonkeyPatch, limit_flag: Optional[str],
    saved_limit: Optional[int], saved_dry_run: bool, target: Optional[int], followups: list[int],
    attempted: int, applied: int,
) -> None:
    from common import report
    from cutshort_bot import questionnaires
    from naukri_bot import ranking

    settings = offline_board_cli
    settings.platform_limit = saved_limit
    settings.dry_run = saved_dry_run
    settings.max_candidates = 17
    board = pf.BOARDS["cutshort"]
    jobs = [replace(_job(str(n)), job_id="cutshort:%d" % n) for n in range(5)]
    held, manual, first, second, low = jobs
    pending: list[int] = []
    visited: list[str] = []

    def collect(driver: _Driver, board: pf.Board, keywords: list[str], limit: int, *unused: object) -> list[JobPosting]:
        assert limit == 17
        return jobs

    def apply(driver: _Driver, board: pf.Board, job: JobPosting, profile: Profile, engine: object,
              settings: Settings, resume: Optional[Path], dry_run: bool) -> pf.ApplyResult:
        visited.append(job.job_id)
        assert dry_run == saved_dry_run
        if dry_run:
            return pf._result(job, pf.DRY_RUN, "previewed")
        status = ApplyStatus.EXTERNAL_MANUAL if job is manual else ApplyStatus.APPLIED_PLATFORM
        return pf._result(job, status, "offline result")

    monkeypatch.setattr(pf, "collect", collect)
    monkeypatch.setattr(pf, "apply_to", apply)
    monkeypatch.setattr(ranking, "rank", lambda profile, found, *args, **kwargs: [
        ScoredJob(job=job, score=40 if job is low else 90 - i) for i, job in enumerate(found)])
    monkeypatch.setattr(questionnaires, "finish_pending", lambda *args, limit: pending.append(limit))
    monkeypatch.setattr("naukri_bot.cli._pause_between_applications", lambda settings: None)
    if saved_dry_run:
        monkeypatch.setattr(report, "update_quietly", lambda settings: pytest.fail("reported a dry run as live"))

    with Ledger(settings.db_path) as ledger:
        ledger.record_attempt(pf._result(held, ApplyStatus.ERROR, "Submit was clicked but not confirmed"))
        argv = ["--ignore-window"] if limit_flag is None else ["--ignore-window", "--limit", limit_flag]
        assert pf.main(argv, only=board) == EXIT_OK
        record, = ledger.runs_between("0000", "9999")
        assert ledger.quota_used() == 0

    assert pending == followups
    assert visited == [job.job_id for job in (manual, first, second)[:attempted]]
    assert record["summary"]["target"] == target
    assert record["summary"]["dry_run"] == saved_dry_run
    assert (record["attempted"], record["applied"]) == (attempted, applied)


def test_one_board_bot_has_no_site_flag():
    args = pf.parse_args(["--limit", "3"], only=pf.BOARDS["hirist"])
    assert args.limit == 3 and not hasattr(args, "site")
    with pytest.raises(SystemExit):
        pf.parse_args(["--site", "instahyre"], only=pf.BOARDS["hirist"])
    with pytest.raises(SystemExit) as exc:
        pf.parse_args(["--limit", "-1"], only=HIRIST)
    assert exc.value.code == 2


def test_the_hirist_profile_lives_at_myprofile():
    """hirist.tech/profile answers a nginx 504 after a minute for a signed-in person; the jobfeed's own
    "Update" links point at /myprofile, which opens in seconds."""
    assert HIRIST.profile_url == "https://www.hirist.com/myprofile"


def test_the_hirist_profile_is_also_read_on_its_registration_steps():
    """My Profile shows roles, education and projects; the About text, skills used, resume and work
    preferences are only on the registration steps, which the verifier reads after it."""
    assert len(HIRIST.profile_pages) == 4
    assert all(url.startswith("https://www.hirist.com/registration/add") for url in HIRIST.profile_pages)


def test_hirist_salary_is_not_the_location():
    job = pf.card_to_job(HIRIST, 'https://www.hirist.com/j/acme-engineer-1234', 'Acme - AI Engineer',
                         ['Acme - AI Engineer', '12-15 LPA', '3 - 5 yrs', 'Pune', 'Python'])
    assert job.location == 'Pune'
    assert '12-15 LPA' not in job.tags


@pytest.mark.parametrize('heading', ['Data Scientist - AI/ML Solutions',
    'Associate Lead AI/ML Engineer - NLP/Deep Learning', 'AI Backend Engineer - Node.js/Python'])
def test_hirist_role_specialization_does_not_become_a_company(heading):
    job = pf.card_to_job(HIRIST, 'https://www.hirist.tech/j/engineer-1234', heading,
                         [heading, '2-4 yrs', 'Pune'])
    assert job.title == heading
    assert job.company == ''


def test_a_tick_or_icon_around_applied_still_shows_the_job_applied():
    """Wellfound renders "✓ Applied" (with a no-break space); two real applications were logged as errors."""
    wellfound = pf.BOARDS["wellfound"]
    assert pf.shows_applied(_MarkerPage(["✓\xa0 Applied"]), wellfound)
    assert pf.shows_applied(_MarkerPage(["• Application sent"]), wellfound)
    assert not pf.shows_applied(_MarkerPage(["Apply", "✓ Saved"]), wellfound)


def test_search_pages_are_turned_until_one_adds_nothing(monkeypatch):
    opened = []
    on_page = {
        "https://www.hirist.com/jobfeed": ["f1"],
        "https://www.hirist.com/search/ai-engineer": ["a1", "a2"],
        "https://www.hirist.com/search/ai-engineer?page=2": ["a2", "a3"],
        "https://www.hirist.com/search/ai-engineer?page=3": ["a3"],
        "https://www.hirist.com/search/ai-engineer?page=4": ["a9"],
    }
    monkeypatch.setattr(pf, "safe_get", lambda driver, url, **kwargs: opened.append(url) or True)
    monkeypatch.setattr(pf, "PAGE_WAIT_S", 0)
    monkeypatch.setattr(pf, "_scroll", lambda driver: None)
    monkeypatch.setattr(pf, "read_cards", lambda driver, board: [_job(n) for n in on_page.get(opened[-1], [])])

    jobs = pf.collect(_Driver(), HIRIST, ["AI Engineer"], 50, pages=5)

    assert opened == list(on_page)[:4], "page 3 added nothing, so page 4 is never opened"
    assert sorted(job.job_id for job in jobs) == ["hirist:a1", "hirist:a2", "hirist:a3", "hirist:f1"]
    assert {job.source for job in jobs} == {"hirist:feed", "hirist:search:AI Engineer"}


def test_a_board_without_numbered_pages_reads_one_search_page(monkeypatch):
    opened = []
    monkeypatch.setattr(pf, "safe_get", lambda driver, url, **kwargs: opened.append(url) or True)
    monkeypatch.setattr(pf, "PAGE_WAIT_S", 0)
    monkeypatch.setattr(pf, "_scroll", lambda driver: None)
    monkeypatch.setattr(pf, "read_cards", lambda driver, board: [_job(str(len(opened)))])

    pf.collect(_Driver(), replace(INSTAHYRE, next_script=""), ["AI Engineer"], 50, pages=5)

    assert opened == ["https://www.instahyre.com/candidate/opportunities/?matching=true",
                      "https://www.instahyre.com/ai-engineer-jobs/"]


def test_a_form_whose_last_next_sent_the_application_counts_as_submitted(monkeypatch):
    """Hirist's final Next lands on /job/applied with no Submit button anywhere."""
    from types import SimpleNamespace

    urls = iter(["https://www.hirist.com/job/1680685/screening?", "https://www.hirist.com/job/applied?jobId=1680685"])
    monkeypatch.setattr(ext, "_current_url", lambda driver: next(urls))
    monkeypatch.setattr(ext, "long_answer_writer", lambda *a: None)
    monkeypatch.setattr(ext, "settled_fields", lambda driver, settle_s=None: [])
    monkeypatch.setattr(ext, "application_fields", lambda fields: [])
    monkeypatch.setattr(ext, "fill_form", lambda *a, **k: SimpleNamespace(filled=["Current CTC?"], missing=[], skipped=[]))
    monkeypatch.setattr(ext, "challenge_shown", lambda driver: False)
    monkeypatch.setattr(ext, "find_next", lambda driver: None)
    monkeypatch.setattr(ext, "find_submit", lambda driver: None)
    monkeypatch.setattr(ext, "disabled_step", lambda driver: None)
    monkeypatch.setattr(pf, "shows_applied", lambda driver, board: False)

    sent, filled, missing = pf.answer_form(_Driver(), HIRIST, _job(), Profile(full_name="Jane"), None,
                                           Settings(email="t@example.com", password="secret"), None)

    assert (sent, filled, missing) == (True, ["Current CTC?"], [])


def test_a_form_still_on_its_page_with_no_submit_needs_a_person(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(ext, "_current_url", lambda driver: "https://www.hirist.com/job/1680685/screening?")
    monkeypatch.setattr(ext, "long_answer_writer", lambda *a: None)
    monkeypatch.setattr(ext, "settled_fields", lambda driver, settle_s=None: [])
    monkeypatch.setattr(ext, "application_fields", lambda fields: [])
    monkeypatch.setattr(ext, "fill_form", lambda *a, **k: SimpleNamespace(filled=[], missing=[], skipped=[]))
    monkeypatch.setattr(ext, "challenge_shown", lambda driver: False)
    monkeypatch.setattr(ext, "find_next", lambda driver: None)
    monkeypatch.setattr(ext, "find_submit", lambda driver: None)
    monkeypatch.setattr(ext, "disabled_step", lambda driver: None)
    monkeypatch.setattr(pf, "shows_applied", lambda driver, board: False)

    sent, _, missing = pf.answer_form(_Driver(), HIRIST, _job(), Profile(full_name="Jane"), None,
                                      Settings(email="t@example.com", password="secret"), None)

    assert (sent, missing) == (False, ["no Submit button on the form"])


def test_instahyre_feed_rows_without_links_are_read_through_the_boards_own_script():
    class _Feed:
        def execute_script(self, script, *args):
            if script is pf._CARDS_SCRIPT:
                return []
            assert "angular" in script
            return [{"href": "https://www.instahyre.com/job-431952-node-js-developer-at-convegenius-noida/",
                     "heading": "ConveGenius - Node.js Developer",
                     "lines": ["ConveGenius - Node.js Developer", "Noida", "JavaScript", "Node.js", "Express"]}]

    jobs = pf.read_cards(_Feed(), INSTAHYRE)

    assert [(job.job_id, job.company, job.title, job.location, job.tags) for job in jobs] == [
        ("instahyre:431952", "ConveGenius", "Node.js Developer", "Noida", ["JavaScript", "Node.js", "Express"])]


def test_a_card_seen_both_as_a_link_and_through_the_script_is_read_once():
    class _Both:
        def execute_script(self, script, *args):
            return [{"href": "https://www.instahyre.com/job-1-x/", "heading": "Acme - AI Engineer", "lines": []}]

    assert [job.job_id for job in pf.read_cards(_Both(), INSTAHYRE)] == ["instahyre:1"]


def test_a_board_whose_browser_stopped_answering_is_tried_once_more_after_a_reopen():
    from urllib3.exceptions import MaxRetryError

    calls = []
    reopened = []

    def run():
        calls.append(1)
        if len(calls) == 1:
            raise MaxRetryError(None, "/session/x", "connection refused")
        return RunSummary(applied=1)

    summary = pf.attempt_board(HIRIST, run, lambda: reopened.append(1) or object())

    assert summary is not None and summary.applied == 1
    assert len(calls) == 2 and reopened == [1]


def test_a_board_is_given_up_when_no_browser_can_be_reopened():
    from urllib3.exceptions import ReadTimeoutError

    def run():
        raise ReadTimeoutError(None, "/session/x", "read timed out")

    assert pf.attempt_board(HIRIST, run, lambda: None) is None


def test_a_board_that_fails_twice_is_given_up_after_one_reopen():
    from selenium.common.exceptions import WebDriverException

    calls = []

    def run():
        calls.append(1)
        raise WebDriverException("chrome not reachable")

    assert pf.attempt_board(HIRIST, run, lambda: object()) is None
    assert len(calls) == 2


class _PagedDriver(_Driver):
    def __init__(self, pages):
        self.pages = list(pages)
        self.shown = 0
        self.clicks = 0

    def execute_script(self, script, *args):
        if script == INSTAHYRE.next_script:
            self.clicks += 1
            if self.shown + 1 >= len(self.pages):
                return False
            self.shown += 1
            return True
        return []


def test_a_board_that_turns_pages_by_clicking_reads_until_next_is_gone(monkeypatch):
    opened = []
    driver = _PagedDriver([["a1", "a2"], ["a3"], ["a4"]])
    monkeypatch.setattr(pf, "safe_get", lambda d, url, **kwargs: opened.append(url) or True)
    monkeypatch.setattr(pf, "PAGE_WAIT_S", 0)
    monkeypatch.setattr(pf, "_scroll", lambda d: None)
    monkeypatch.setattr(pf, "read_cards", lambda d, board: [_job(n) for n in d.pages[d.shown]])
    board = replace(INSTAHYRE, feeds=(), search_in_city="")

    jobs = pf.collect(driver, board, ["LLM Engineer"], 50, pages=5)

    assert opened == ["https://www.instahyre.com/llm-engineer-jobs/"]
    assert sorted(job.job_id for job in jobs) == ["hirist:a1", "hirist:a2", "hirist:a3", "hirist:a4"]
    assert {job.source for job in jobs} == {"instahyre:search:LLM Engineer"}
    assert driver.clicks == 3, "the third click found no Next control"


def test_clicking_stops_at_the_page_limit_and_at_a_page_that_adds_nothing(monkeypatch):
    driver = _PagedDriver([["a1"], ["a2"], ["a2"], ["a9"]])
    monkeypatch.setattr(pf, "safe_get", lambda d, url, **kwargs: True)
    monkeypatch.setattr(pf, "PAGE_WAIT_S", 0)
    monkeypatch.setattr(pf, "_scroll", lambda d: None)
    monkeypatch.setattr(pf, "read_cards", lambda d, board: [_job(n) for n in d.pages[d.shown]])
    board = replace(INSTAHYRE, feeds=(), search_in_city="")

    jobs = pf.collect(driver, board, ["LLM Engineer"], 50, pages=10)
    assert sorted(job.job_id for job in jobs) == ["hirist:a1", "hirist:a2"], "page 3 repeated page 2"

    driver = _PagedDriver([["b1"], ["b2"], ["b3"], ["b4"]])
    jobs = pf.collect(driver, board, ["LLM Engineer"], 50, pages=2)
    assert sorted(job.job_id for job in jobs) == ["hirist:b1", "hirist:b2"] and driver.clicks == 1


def test_boards_with_a_city_in_the_search_address_are_searched_per_preferred_location(monkeypatch):
    opened = []
    monkeypatch.setattr(pf, "safe_get", lambda d, url, **kwargs: opened.append(url) or True)
    monkeypatch.setattr(pf, "PAGE_WAIT_S", 0)
    monkeypatch.setattr(pf, "_scroll", lambda d: None)
    monkeypatch.setattr(pf, "read_cards", lambda d, board: [_job(str(len(opened)))])
    board = replace(INSTAHYRE, feeds=(), next_script="")

    jobs = pf.collect(_Driver(), board, ["Software Engineer"], 50, pages=3, locations=["Pune", "Delhi (NCR)", "Gurugram", "Remote"])

    assert opened == [
        "https://www.instahyre.com/software-engineer-jobs/",
        "https://www.instahyre.com/software-engineer-jobs-in-pune/",
        "https://www.instahyre.com/software-engineer-jobs-in-delhi/",
        "https://www.instahyre.com/software-engineer-jobs-in-gurgaon/",
        "https://www.instahyre.com/software-engineer-jobs-in-remote/",
    ]
    assert {job.source for job in jobs} == {"instahyre:search:Software Engineer", "instahyre:search:Software Engineer in Pune",
                                            "instahyre:search:Software Engineer in Delhi (NCR)",
                                            "instahyre:search:Software Engineer in Gurugram",
                                            "instahyre:search:Software Engineer in Remote"}


def test_a_board_without_city_addresses_ignores_the_locations(monkeypatch):
    opened = []
    monkeypatch.setattr(pf, "safe_get", lambda d, url, **kwargs: opened.append(url) or True)
    monkeypatch.setattr(pf, "PAGE_WAIT_S", 0)
    monkeypatch.setattr(pf, "_scroll", lambda d: None)
    monkeypatch.setattr(pf, "read_cards", lambda d, board: [])
    pf.collect(_Driver(), HIRIST, ["AI Engineer"], 50, pages=1, locations=["Pune"])
    assert opened == ["https://www.hirist.com/jobfeed", "https://www.hirist.com/search/ai-engineer"]


@pytest.mark.parametrize("city, slug", [("Pune", "pune"), ("Delhi (NCR)", "delhi"), ("Gurugram", "gurgaon"),
                                        ("Bengaluru", "bangalore"), ("Navi Mumbai", "navi-mumbai"), ("Remote", "remote")])
def test_city_slugs(city, slug):
    assert pf.city_slug(city) == slug


def test_a_board_whose_pages_come_up_empty_pauses_once_then_stops(board_page, tmp_path, monkeypatch):
    from naukri_bot import ranking

    jobs = [_job(str(n)) for n in range(1, 13)]
    monkeypatch.setattr(pf, "collect", lambda driver, board, keywords, limit, pages=1, locations=(): jobs)
    monkeypatch.setattr(ranking, "rank", lambda profile, found, client, settings, source="": [
        ScoredJob(job=job, score=80.0, reasons=[]) for job in found])
    monkeypatch.setattr("naukri_bot.cli._pause_between_applications", lambda settings: None)
    monkeypatch.setattr(pf, "apply_to", lambda driver, board, job, *a: pf._result(
        job, ApplyStatus.NO_APPLY_BUTTON, "no Apply button (controls: )"))
    waited = []
    monkeypatch.setattr(pf.time, "sleep", lambda seconds: waited.append(seconds))
    settings = _settings(tmp_path, db_path=str(tmp_path / "t.db"), min_score=50.0)
    ledger = Ledger(settings.db_path)

    summary = pf.run_board(_Driver(), HIRIST, settings, Profile(full_name="Jane"), ledger, None, None, 100, False, None)

    assert summary.attempted == pf.BLANK_PAGES_BEFORE_STOP, "the board was given up after a run of empty pages"
    assert waited.count(pf.BLANK_PAGE_COOLOFF_S) == 1, "one pause in case the board was throttling"
    ledger.close()


def test_a_page_with_no_apply_button_but_other_controls_is_just_skipped(board_page, tmp_path, monkeypatch):
    from naukri_bot import ranking

    jobs = [_job(str(n)) for n in range(1, 13)]
    monkeypatch.setattr(pf, "collect", lambda driver, board, keywords, limit, pages=1, locations=(): jobs)
    monkeypatch.setattr(ranking, "rank", lambda profile, found, client, settings, source="": [
        ScoredJob(job=job, score=80.0, reasons=[]) for job in found])
    monkeypatch.setattr("naukri_bot.cli._pause_between_applications", lambda settings: None)
    monkeypatch.setattr(pf, "apply_to", lambda driver, board, job, *a: pf._result(
        job, ApplyStatus.NO_APPLY_BUTTON, "no Apply button (controls: Save, Share)"))
    monkeypatch.setattr(pf.time, "sleep", lambda seconds: None)
    settings = _settings(tmp_path, db_path=str(tmp_path / "t.db"), min_score=50.0)
    ledger = Ledger(settings.db_path)

    summary = pf.run_board(_Driver(), HIRIST, settings, Profile(full_name="Jane"), ledger, None, None, 100, False, None)

    assert summary.attempted == 12
    ledger.close()


def test_a_disabled_send_button_is_reported_instead_of_clicking_the_page_top_apply(monkeypatch):
    """Wellfound: 'Send application' stays disabled behind a location question while a page-top Apply exists."""
    from types import SimpleNamespace

    clicked = []
    monkeypatch.setattr(ext, "_current_url", lambda driver: "https://wellfound.com/jobs/4853811-software-engineer")
    monkeypatch.setattr(ext, "long_answer_writer", lambda *a: None)
    monkeypatch.setattr(ext, "settled_fields", lambda driver, settle_s=None: [])
    monkeypatch.setattr(ext, "application_fields", lambda fields: [SimpleNamespace(question="I am currently in…", name="", value="")])
    monkeypatch.setattr(ext, "fill_form", lambda *a, **k: SimpleNamespace(filled=[], missing=[], skipped=[]))
    monkeypatch.setattr(ext, "challenge_shown", lambda driver: False)
    monkeypatch.setattr(ext, "find_next", lambda driver: None)
    monkeypatch.setattr(ext, "find_submit", lambda driver: "page-top Apply")
    monkeypatch.setattr(ext, "_click", lambda driver, control: clicked.append(control))
    monkeypatch.setattr(ext, "disabled_step", lambda driver: "Send application")
    monkeypatch.setattr(pf, "shows_applied", lambda driver, board: False)

    sent, _, missing = pf.answer_form(_Driver(), pf.BOARDS["wellfound"], _job(), Profile(full_name="Jane"), None,
                                      Settings(email="t@example.com", password="secret"), None)

    assert sent is False and clicked == []
    assert missing == ["the 'Send application' button stays disabled until every question is answered; still blank: I am currently in…"]


def _submitting(monkeypatch, fields, applied=False):
    """answer_form on a one-page form that reaches Submit; `fields` is what the page still shows."""
    from types import SimpleNamespace

    monkeypatch.setattr(pf, "SUBMIT_SETTLE_S", 0.0)
    monkeypatch.setattr(ext, "_current_url", lambda driver: "https://wellfound.com/jobs/1610860-python-developer")
    monkeypatch.setattr(ext, "_confirmation_url", lambda url: False)
    monkeypatch.setattr(ext, "long_answer_writer", lambda *a: None)
    monkeypatch.setattr(ext, "settled_fields", lambda driver, settle_s=None: [])
    monkeypatch.setattr(ext, "application_fields", lambda raw: list(fields))
    monkeypatch.setattr(ext, "fill_form", lambda *a, **k: SimpleNamespace(filled=["Email"], missing=[], skipped=[]))
    monkeypatch.setattr(ext, "challenge_shown", lambda driver: False)
    monkeypatch.setattr(ext, "find_next", lambda driver: None)
    monkeypatch.setattr(ext, "disabled_step", lambda driver: None)
    monkeypatch.setattr(ext, "find_submit", lambda driver: "Send application")
    state = {"clicked": False}
    monkeypatch.setattr(ext, "_click", lambda driver, control: state.__setitem__("clicked", True))
    monkeypatch.setattr(pf, "shows_applied", lambda driver, board: applied and state["clicked"])
    return pf.answer_form(_Driver(), pf.BOARDS["wellfound"], _job(), Profile(full_name="Jane"), None,
                          Settings(email="t@example.com", password="secret"), None)


def test_a_submit_the_site_turns_down_is_reported_unfinished_not_sent_blind(monkeypatch):
    """Wellfound keeps its apply box open when the location question is unanswered: nothing was sent."""
    from types import SimpleNamespace

    still_there = [SimpleNamespace(question="I can relocate to…", name="", value=""),
                   SimpleNamespace(question="Email", name="", value="jane@example.com")]

    sent, _, missing = _submitting(monkeypatch, still_there)

    assert sent is False
    assert missing == ["the form is still on screen after the Submit click; still blank: I can relocate to…"]


def test_a_submit_that_closes_the_form_is_taken_as_sent(monkeypatch):
    assert _submitting(monkeypatch, []) == (True, ["Email"], [])


def test_the_applied_marker_right_after_the_click_counts_as_sent(monkeypatch):
    """The marker settles the question even while the form is still drawn on the page."""
    from types import SimpleNamespace

    left_on_screen = [SimpleNamespace(question="I can relocate to…", name="", value="")]

    assert _submitting(monkeypatch, left_on_screen, applied=True) == (True, ["Email"], [])


def test_job_pages_that_will_not_open_count_as_a_stall_too(board_page, tmp_path, monkeypatch):
    """Instahyre served 38 unopenable pages in a row once the bot had applied about a hundred times."""
    from naukri_bot import ranking

    jobs = [_job(str(n)) for n in range(1, 13)]
    monkeypatch.setattr(pf, "collect", lambda driver, board, keywords, limit, pages=1, locations=(): jobs)
    monkeypatch.setattr(ranking, "rank", lambda profile, found, client, settings, source="": [
        ScoredJob(job=job, score=80.0, reasons=[]) for job in found])
    monkeypatch.setattr("naukri_bot.cli._pause_between_applications", lambda settings: None)
    monkeypatch.setattr(pf, "apply_to", lambda driver, board, job, *a: pf._result(
        job, ApplyStatus.ERROR, "could not open the job page"))
    waited = []
    monkeypatch.setattr(pf.time, "sleep", lambda seconds: waited.append(seconds))
    settings = _settings(tmp_path, db_path=str(tmp_path / "t.db"), min_score=50.0)
    ledger = Ledger(settings.db_path)

    summary = pf.run_board(_Driver(), HIRIST, settings, Profile(full_name="Jane"), ledger, None, None, 100, False, None)

    assert summary.attempted == pf.BLANK_PAGES_BEFORE_STOP
    assert waited.count(pf.BLANK_PAGE_COOLOFF_S) == 1
    ledger.close()


def test_a_board_form_is_read_once_it_has_finished_drawing(monkeypatch):
    """Hirist draws its screening tick boxes after the text boxes; one early look missed the question."""
    from types import SimpleNamespace

    looked = []
    monkeypatch.setattr(ext, "_current_url", lambda driver: "https://www.hirist.com/job/1680509/screening?")
    monkeypatch.setattr(ext, "long_answer_writer", lambda *a: None)
    monkeypatch.setattr(ext, "settled_fields", lambda driver, settle_s=None: looked.append(1) or [
        SimpleNamespace(question="Years of experience in NODE.JS?", name="", value=""),
        SimpleNamespace(question="Are you currently living in Gurgaon/Gurugram?", name="", value="")])
    monkeypatch.setattr(ext, "application_fields", lambda fields: fields)
    monkeypatch.setattr(ext, "fill_form", lambda *a, **k: SimpleNamespace(filled=["Years of experience in NODE.JS?"], missing=[], skipped=[]))
    monkeypatch.setattr(ext, "challenge_shown", lambda driver: False)
    monkeypatch.setattr(ext, "find_next", lambda driver: None)
    monkeypatch.setattr(ext, "find_submit", lambda driver: None)
    monkeypatch.setattr(ext, "disabled_step", lambda driver: "Next")
    monkeypatch.setattr(pf, "shows_applied", lambda driver, board: False)

    sent, filled, missing = pf.answer_form(_Driver(), HIRIST, _job(), Profile(full_name="Jane"), None,
                                           Settings(email="t@example.com", password="secret"), None)

    assert looked, "the form is read through settled_fields, which waits for it to stop growing"
    assert sent is False and filled == ["Years of experience in NODE.JS?"]
    assert missing == ["the 'Next' button stays disabled until every question is answered; "
                       "still blank: Are you currently living in Gurgaon/Gurugram?"]


class _Clock:
    """Stands in for the time module: sleeping moves the clock, nothing really waits."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.mark.parametrize("evidence,expected", [
    ("receipt", ApplyStatus.APPLIED_PLATFORM),
    ("direct-thread", ApplyStatus.APPLIED_PLATFORM),
    ("form-receipt", ApplyStatus.APPLIED_PLATFORM),
    ("form-unconfirmed", ApplyStatus.ERROR),
    ("link-not-ready", ApplyStatus.ERROR),
    ("card-only", ApplyStatus.ERROR),
    ("no-landing", ApplyStatus.ERROR),
    ("wrong-thread", ApplyStatus.ERROR),
    ("wrong-company", ApplyStatus.ERROR),
    ("wrong-role", ApplyStatus.ERROR),
    ("same-title-other-posting", ApplyStatus.ERROR),
    ("questionnaire", ApplyStatus.ERROR),
    ("negative-receipt", ApplyStatus.ERROR),
    ("dry-run", pf.DRY_RUN),
])
def test_cutshort_waits_for_its_job_thread_and_requires_a_matching_submission_receipt(
        tmp_path, monkeypatch, evidence, expected):
    from cutshort_bot import questionnaires as q

    board = pf.BOARDS["cutshort"]
    job = JobPosting("cutshort:12345678", "https://cutshort.io/job/Virtana-UI-Engineer-12345678",
                     title="Software Engineer- UI", company="Virtana")
    view = "https://cutshort.io/profile/all-jobs?jobid=6adcb18b69c2ccfd11e7159a"
    alias = "https://cutshort.io/profile/conversations/candidate?i=all&stage=awaiting&thread=" + "a" * 24
    thread = q.PENDING_URL + "&thread=" + "a" * 24
    clock = _Clock()
    opened, clicked = [], []
    form = evidence.startswith("form-")

    class Page(_Driver):
        current_url = "about:blank"
        title = ""

        def execute_script(self, script):
            if script == pf._MARKERS_SCRIPT:
                return ["Applied"] if not form and len(clicked) == 2 and evidence != "no-landing" else []
            if script == q._CONVERSATION_SCRIPT:
                shows_after = 60 if evidence == "link-not-ready" else 16
                return [alias] if len(clicked) == (3 if form else 2) and clock.now >= shows_after and evidence not in {
                    "card-only", "no-landing"} else []
            if script == q._CONTEXT_SCRIPT:
                assert self.current_url.startswith(q.PENDING_URL) and opened[-1] in (alias, thread)
                return {"titles": ["Other role" if evidence == "wrong-role" else job.title],
                        "companies": ["Other employer" if evidence == "wrong-company" else job.company],
                        "jobs": [job.url.replace("12345678", "87654321")
                                 if evidence == "same-title-other-posting" else job.url]}
            if script == q._APPLICATION_PROOF_SCRIPT:
                if evidence == "form-unconfirmed":
                    return []
                return [{"questionnaire": "Questionnaire answers submitted",
                         "negative-receipt": "Your application was not submitted"}.get(
                             evidence, "Your application was submitted")]
            pytest.fail("Verification must not fall back to generic page text")

    def get(driver, url):
        opened.append(url)
        driver.current_url = (thread.replace("a" * 24, "b" * 24) if evidence == "wrong-thread" else thread
                              ) if url == alias else url
        return True

    def click(driver: Page, control: str) -> None:
        clicked.append(control)
        if control == "Apply to this job":
            driver.current_url = view
        elif evidence == "direct-thread":
            driver.current_url = thread

    def control(driver: Page, name: str) -> _CutshortControl:
        return _CutshortControl(name, lambda: click(driver, name))

    def controls(driver: Page, pattern: str) -> list[_CutshortControl]:
        if driver.current_url == job.url and pattern == board.apply:
            return [control(driver, "Apply to this job")]
        if driver.current_url == view and pattern == board.second_apply:
            return [control(driver, "Apply now")]
        return []

    monkeypatch.setattr(pf, "time", clock)
    monkeypatch.setattr(q, "time", clock)
    monkeypatch.setattr(pf, "safe_get", get)
    monkeypatch.setattr(q, "safe_get", get)
    monkeypatch.setattr(pf, "_controls", controls)
    monkeypatch.setattr(pf, "_field_labels", lambda d: {"Phone"} if form and clicked[-1:] == ["Apply now"] else set())
    if form:
        monkeypatch.setattr(pf, "human_pause", lambda *a: None)
        monkeypatch.setattr(ext, "long_answer_writer", lambda *a: None)
        monkeypatch.setattr(ext, "settled_fields", lambda d: [])
        monkeypatch.setattr(ext, "fill_form", lambda *a: SimpleNamespace(filled=["Phone"], missing=[], skipped=[]))
        monkeypatch.setattr(ext, "challenge_shown", lambda d: False)
        monkeypatch.setattr(ext, "find_next", lambda d: None)
        monkeypatch.setattr(ext, "disabled_step", lambda d: "")
        monkeypatch.setattr(ext, "find_submit", lambda d: control(d, "Submit"))
    monkeypatch.setattr(ext, "_page_text", lambda d: "Virtana Software Engineer- UI I am interested in this role")
    monkeypatch.setattr(ext, "_control_text", lambda control: control.text)
    monkeypatch.setattr(ext, "_click", _click_cutshort_public_apply)
    monkeypatch.setattr(browser_agent, "take_over", lambda *a: pytest.fail("must not retry an ambiguous submit"))

    result = pf.apply_to(Page(), board, job, Profile(), None, _settings(tmp_path), None, evidence == "dry-run")

    assert result.status == expected
    if evidence == "dry-run":
        assert not clicked and opened == [job.url]
    else:
        assert clicked == ["Apply to this job", "Apply now"] + (["Submit"] if form else [])
        assert result.questions_answered == int(form)
        if evidence == "direct-thread":
            assert opened == [job.url, thread]
        elif evidence in {"card-only", "link-not-ready", "no-landing"}:
            assert opened == [job.url, view]
        else:
            assert opened == [job.url, view, alias] and clock.now >= 16
        if expected == ApplyStatus.ERROR:
            assert result.detail.startswith("Submit was clicked")
