"""The outreach round with a fake browser agent: who is chosen, what is recorded, what is never repeated."""
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from common import company_outreach, company_store
from common.ledger import Ledger
from common.models import JobPosting, Profile, Settings
from leads import store as leads_store
from outreach import flow, linkedin, store

MONDAY = datetime(2026, 12, 7, 10, 0).timestamp()
DAY = 86400
BETA_JOB = {"job_id": "b1", "title": "Backend Engineer", "url": "https://beta.example/jobs/9"}


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.delenv("MORROW_DAILY_CODEX", raising=False)
    monkeypatch.setenv("LINKEDIN_BROWSER_PROFILE_DIR", str(tmp_path / "linkedin"))
    settings = Settings(db_path=str(tmp_path / "jobs.db"), data_dir=str(tmp_path / "inputs"),
                        report_dir=str(tmp_path / "reports"), resume_path=str(tmp_path / "Resume.pdf"),
                        google_email="applicant@gmail.com", env_file=str(tmp_path / ".env"), min_score=65)
    Path(settings.resume_path).write_bytes(b"%PDF-1.4 resume")
    profile = Profile(full_name="Asha Rao", titles=["Backend Engineer"], total_experience_years=4,
                      skills=["Python", "Go", "Kafka"], preferred_locations=["Bengaluru"],
                      extra_facts={"current_company": "Current Employer"})
    with Ledger(settings.db_path) as ledger:
        ledger.record_seen(JobPosting("a1", "https://acme.example/jobs/1", company="Acme Labs", title="Platform Engineer"), score=50)
        ledger.record_seen(JobPosting("b1", BETA_JOB["url"], company="Beta Systems", title="Backend Engineer"), score=82)
        ledger.record_seen(JobPosting("c1", "https://gamma.example/jobs/3", company="Gamma Retail", title="Store Manager"), score=20)
        ledger.record_seen(JobPosting("d1", "https://current.example/jobs/1", company="Current Employer", title="Backend Engineer"), score=95)
    companies = {company["name"]: company for company in company_store.catalog(settings.db_path)}
    # Acme was emailed (a Gmail draft) about its Platform Engineer job, although that job scores low.
    company_outreach.initialize(settings.db_path)
    key, _ = company_outreach.claim(settings.db_path, companies["Acme Labs"], "careers@acme.example", "applicant@gmail.com")
    company_outreach.update(settings.db_path, key, "gmail", {"written_at": 1.0, "job_id": "a1", "title": "Platform Engineer",
                                                             "job_url": "https://acme.example/jobs/1"})
    return settings, profile, companies


def agent(*reports):
    """A browser agent that gives these reports in turn and keeps each task it was given."""
    given = []

    def task(driver, settings, label, prompt, resume=None):
        given.append(prompt(Path("/agent/Resume.pdf") if resume else None))
        return reports[len(given) - 1], "", Path("/agent")

    task.given = given
    return task


def slugs(db):
    return {person["person_id"].split("/")[-2]: person["state"] for person in store.people(db)}


def test_targets_are_emailed_companies_first_then_strong_jobs_never_the_employer(world):
    settings, profile, _ = world
    chosen = flow.targets(settings, profile)
    assert [(company["name"], job["job_id"]) for company, job in chosen] == [("Acme Labs", "a1"), ("Beta Systems", "b1")]
    # A company the agent failed at is tried once more, then left alone.
    for _ in range(2):
        assert len(flow.targets(settings, profile)) == 2
        store.set_company(settings.db_path, chosen[0][0], "failed", "The agent gave no report.")
    assert [company["name"] for company, _ in flow.targets(settings, profile)] == ["Beta Systems"]


def test_message_names_the_job_and_only_saved_facts(world):
    _, profile, _ = world
    text = linkedin.message(profile, {"name": "Priya Sharma"}, "Beta Systems", BETA_JOB)
    assert text.startswith("Hi Priya, thank you for connecting!")
    assert "I'm Asha Rao, Backend Engineer with 4 years of experience in Python, Go and Kafka." in text
    assert "Backend Engineer role at Beta Systems (job ID b1): https://beta.example/jobs/9" in text
    assert linkedin.message(Profile(), {"name": "Dr. X"}, "Beta Systems", {}).startswith("Hi, thank you")


def test_prompts_never_add_a_note_and_a_preview_clicks_nothing(world):
    _, _, companies = world
    live = linkedin.invite_prompt(companies["Beta Systems"], BETA_JOB, 2, 3, [], "Bengaluru", preview=False)
    assert "Send without a note" in live and "up to 2 in recruiting" in live and "at most 2 connection requests" in live
    preview = linkedin.invite_prompt(companies["Beta Systems"], BETA_JOB, 2, 3, [], "Bengaluru", preview=True)
    assert "Do NOT click Connect" in preview and "Send without a note" not in preview
    assert "Never add a note" in linkedin.SYSTEM
    person = {"name": "Priya", "company": "Beta Systems", "profile_url": "https://www.linkedin.com/in/priya-s/",
              "message": "Hi Priya"}
    follow_up = linkedin.follow_up_prompt([dict(person, withdraw=True)], Path("/agent/Resume.pdf"), preview=False)
    assert "-----\nHi Priya\n-----" in follow_up and "/agent/Resume.pdf" in follow_up and "Withdraw" in follow_up
    assert "do NOT send" in linkedin.follow_up_prompt([person], None, preview=True)


def test_reports_keep_real_profiles_and_known_actions_only():
    company = {"company_id": "x", "name": "Beta Systems"}
    status, people = linkedin.invited_people({"status": "done", "people": [
        {"name": "Priya Sharma", "title": "Recruiter", "profile_url": "https://in.linkedin.com/in/Priya-S/?trk=x",
         "group": "hr", "action": "invited"},
        {"name": "Priya Sharma", "profile_url": "https://www.linkedin.com/in/priya-s/", "action": "invited"},
        {"name": "Somebody", "profile_url": "https://example.com/in/somebody", "action": "invited"},
        {"name": "Raj", "profile_url": "https://www.linkedin.com/in/raj/", "action": "liked"},
        "not a person"]}, company)
    assert status == "done"
    assert [(p["profile_url"], p["action"], p["group"]) for p in people] == [
        ("https://www.linkedin.com/in/priya-s/", "invited", "hr")]
    assert linkedin.invited_people({"status": "anything"}, company) == ("", [])
    status, results = linkedin.follow_up_results({"status": "limit", "people": [
        {"profile_url": "https://www.linkedin.com/in/raj", "result": "messaged"},
        {"profile_url": "https://www.linkedin.com/in/x/", "result": "deleted"}]})
    assert status == "limit" and results == {"https://www.linkedin.com/in/raj/": {"result": "messaged", "why": ""}}


def test_a_person_is_recorded_once_and_shown_on_their_company(world):
    settings, _, companies = world
    beta = companies["Beta Systems"]
    person = {"name": "Priya Sharma", "title": "Recruiter", "profile_url": "https://in.linkedin.com/in/Priya-S"}
    assert store.add(settings.db_path, beta, BETA_JOB, person, "invited", now=MONDAY)
    assert not store.add(settings.db_path, beta, BETA_JOB, dict(person, profile_url="https://www.linkedin.com/in/priya-s/"), "invited")
    assert not store.add(settings.db_path, beta, BETA_JOB, dict(person, profile_url="https://example.com/priya"), "invited")
    rows = store.attach(settings.db_path, [dict(beta), dict(companies["Acme Labs"])])
    assert [(p["name"], p["state"]) for p in rows[0]["linkedin"]] == [("Priya Sharma", "invited")]
    assert rows[1]["linkedin"] == []


def test_invites_are_recorded_capped_by_the_days_room_and_a_warning_pauses_linkedin(world):
    settings, profile, _ = world
    task = agent(
        {"status": "done", "people": [
            {"name": "Priya Sharma", "title": "Recruiter", "profile_url": "https://www.linkedin.com/in/priya-s/",
             "group": "hr", "action": "invited"},
            {"name": "Raj Mehta", "title": "Engineering Manager", "profile_url": "https://www.linkedin.com/in/raj-m/",
             "group": "team", "action": "already_connected"}]},
        {"status": "limit", "why": "You've reached the weekly invitation limit", "people": [
            {"name": "Anu K", "title": "HR", "profile_url": "https://www.linkedin.com/in/anu-k/", "group": "hr",
             "action": "invited"}]})
    counts = flow.invite(None, settings, profile, room=3, preview=False, now=MONDAY, task=task)
    assert counts == {"companies": 2, "invited": 2, "connected": 1, "would_invite": 0}
    assert "at most 3 connection requests" in task.given[0] and "at most 2 connection requests" in task.given[1]
    people = {person["name"]: person for person in store.people(settings.db_path)}
    assert (people["Priya Sharma"]["state"], people["Priya Sharma"]["job_id"]) == ("invited", "a1")
    assert people["Raj Mehta"]["state"] == "connected" and people["Anu K"]["job_id"] == "b1"
    assert store.invites_since(settings.db_path, MONDAY) == 2
    assert "weekly invitation limit" in store.paused(settings.db_path, MONDAY + DAY)
    assert store.paused(settings.db_path, MONDAY + 4 * DAY) == ""


def test_accepted_people_get_one_message_and_an_unclear_send_is_never_repeated(world):
    settings, profile, companies = world
    beta = companies["Beta Systems"]
    for slug, name, invited in (("priya-s", "Priya Sharma", MONDAY - 2 * DAY), ("raj-m", "Raj Mehta", MONDAY - 2 * DAY),
                                ("anu-k", "Anu K", MONDAY - 30 * DAY), ("new-one", "New One", MONDAY)):
        store.add(settings.db_path, beta, BETA_JOB, {"name": name, "profile_url": "https://www.linkedin.com/in/%s/" % slug},
                  "invited", now=invited)
    due = flow.follow_ups(settings, profile, MONDAY + 3600)
    # Asked today: checked from tomorrow. Pending for more than OUTREACH_WITHDRAW_AFTER_DAYS: withdrawn.
    assert {p["person_id"].split("/")[-2]: p["withdraw"] for p in due} == {"priya-s": False, "raj-m": False, "anu-k": True}
    task = agent({"status": "done", "people": [
        {"profile_url": "https://www.linkedin.com/in/priya-s/", "result": "messaged"},
        {"profile_url": "https://www.linkedin.com/in/anu-k/", "result": "withdrawn"}]})  # Raj is missing from the report
    counts = flow.check_and_message(None, settings, profile, due, preview=False, now=MONDAY + 3600, task=task)
    assert counts == {"messaged": 1, "withdrawn": 1, "unknown": 1}
    assert "Backend Engineer role at Beta Systems (job ID b1)" in task.given[0] and "/agent/Resume.pdf" in task.given[0]
    assert slugs(settings.db_path) == {"priya-s": "messaged", "raj-m": "uncertain", "anu-k": "withdrawn", "new-one": "invited"}
    assert [p["person_id"] for p in flow.follow_ups(settings, profile, MONDAY + DAY)] == ["https://www.linkedin.com/in/new-one/"]


def test_nobody_is_messaged_at_a_company_that_answered_the_email(world):
    settings, profile, companies = world
    store.add(settings.db_path, companies["Acme Labs"], {}, {"name": "Priya", "profile_url": "https://www.linkedin.com/in/priya-s/"},
              "connected", now=MONDAY - DAY)
    leads_store.record(settings, [{"id": "m1", "source": "mail", "sender": "Hiring Team <jobs@acme.example>",
                                   "subject": "Re: Platform Engineer"}])
    assert flow.follow_ups(settings, profile, MONDAY) == []
    assert slugs(settings.db_path) == {"priya-s": "company_replied"}


@pytest.mark.parametrize("daily_codex", [False, True])
def test_dry_run_plans_the_round_without_a_browser_or_any_record(world, monkeypatch, daily_codex):
    settings, profile, _ = world
    if daily_codex:
        monkeypatch.setenv("MORROW_DAILY_CODEX", "1")

    def no_browser(_settings):
        raise AssertionError("a dry run opened a browser")

    summary = flow.run(settings, profile, None, dry_run=True, now=MONDAY, browser=no_browser)
    assert summary["sessions"] == {"gmail": "not connected", "linkedin": "not connected"}
    assert summary["email"]["preview"] is True and summary["email"]["mode"] == "drafts"
    assert summary["linkedin"]["invites_left"] == 10
    assert [item["company"] for item in summary["linkedin"]["next_companies"]] == ["Acme Labs", "Beta Systems"]
    assert store.people(settings.db_path) == [] and company_outreach.records(settings.db_path)[0]["state"] == "gmail"


def test_daily_codex_skips_linkedin_before_claude_lookup_or_browser(world, monkeypatch: pytest.MonkeyPatch) -> None:
    settings, profile, _ = world
    monkeypatch.setenv("MORROW_DAILY_CODEX", "1")
    lookups: list[str] = []
    monkeypatch.setattr(flow, "shutil", SimpleNamespace(which=lookups.append))

    def no_browser(_settings: Settings) -> None:
        raise AssertionError("Daily Flow opened the LinkedIn browser")

    summary = flow.run(settings, profile, None, email=False, now=MONDAY, browser=no_browser)

    reason = summary["linkedin"]["skipped"]
    assert "Daily Flow requires Codex" in reason and "install claude" not in reason
    assert lookups == []


def test_weekends_rest_and_a_failed_email_part_still_runs_linkedin(world, monkeypatch):
    settings, profile, _ = world
    assert flow.run(settings, profile, None, now=MONDAY + 5 * DAY, browser=None)["skipped"].startswith("it is the weekend")

    def broken(*args):
        raise RuntimeError("the Gmail tab crashed")

    invited = []
    monkeypatch.setattr(flow, "send_email", broken)
    monkeypatch.setattr(flow, "shutil", SimpleNamespace(which=lambda name: "/usr/local/bin/" + name))
    monkeypatch.setattr(flow, "invite", lambda driver, settings, profile, room, preview, now: invited.append((driver, room)) or {})

    @contextmanager
    def browser(_settings):
        yield "driver"

    summary = flow.run(settings, profile, None, now=MONDAY, browser=browser)
    assert summary["email"] == {"failed": "RuntimeError"} and invited == [("driver", 10)]


def test_status_counts_today_against_the_limits_and_creates_nothing(world, tmp_path):
    settings, profile, companies = world
    empty = Settings(db_path=str(tmp_path / "none.db"), report_dir=str(tmp_path / "reports"), env_file=settings.env_file)
    assert flow.status(empty, now=MONDAY)["people"] == [] and not Path(empty.db_path).exists()
    beta = companies["Beta Systems"]
    for slug, state, invited in (("priya-s", "invited", MONDAY - 3600), ("raj-m", "invited", MONDAY - 3 * DAY),
                                 ("anu-k", "invited", MONDAY - 9 * DAY)):
        store.add(settings.db_path, beta, BETA_JOB, {"name": slug, "profile_url": "https://www.linkedin.com/in/%s/" % slug},
                  state, now=invited)
    store.set_state(settings.db_path, "https://www.linkedin.com/in/raj-m/", "messaged", data={"message": "Hi Raj"}, now=MONDAY - DAY)
    store.pause(settings.db_path, 3, "LinkedIn warned: weekly limit", now=MONDAY)
    status = flow.status(settings, now=MONDAY + 3600)
    assert status["today"] == {"emails": 0, "invites": 1, "invites_week": 2}
    assert status["limits"]["invites_per_day"] == 10 and status["enabled"] is False and status["rest_day"] is False
    assert status["paused"] == "LinkedIn warned: weekly limit" and status["paused_until"] == MONDAY + 3 * DAY
    assert [(p["name"], p["state"], p["message"]) for p in status["people"]] == [
        ("priya-s", "invited", ""), ("raj-m", "messaged", "Hi Raj"), ("anu-k", "invited", "")]
    email = status["emails"][0]
    assert (email["company"], email["recipient"], email["state"]) == ("Acme Labs", "careers@acme.example", "gmail")
    assert "eml" not in email and "data" not in email and email["written_at"] == 1.0
    assert flow.status(settings, now=MONDAY + 5 * DAY)["rest_day"] is True and flow.status(settings, now=MONDAY + 5 * DAY)["paused"] == ""
