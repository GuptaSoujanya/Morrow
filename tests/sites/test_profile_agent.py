import json

from common import browser as common_browser
from common.models import Settings
from common.profile_plan import ProfilePlan
from sites_bot import browser_agent, profile_agent
from sites_bot.board import Board
from sites_bot.profile_agent import Section

BOARD = Board(name="naukri", label="Naukri", home="https://www.naukri.com/", feeds=(), search="",
              job_link="", job_id="", apply="", applied="", profile_url="https://www.naukri.com/mnjuser/profile")


class Body:
    def __init__(self, text):
        self.text = text


class FakeDriver:
    def __init__(self, page):
        self.page = page

    def execute_cdp_cmd(self, name, args):
        raise RuntimeError("no devtools here")

    def save_screenshot(self, path):
        open(path, "wb").write(b"png")
        return True

    def execute_script(self, script):
        return self.page if "createTreeWalker" in script else None

    def find_element(self, by, value):
        return Body(self.page)


def _report(**extra):
    report = {"status": "done", "why": "saved", "completeness_before": "82%", "completeness_after": "100%",
              "board_confirmation": "Profile updated successfully", "notes": "all good",
              "sections": [
                  {"name": "Resume headline", "action": "updated", "before": "old",
                   "after": "AI Engineer | LLM Evaluation | LangChain | Python", "verified": True},
                  {"name": "Key skills", "action": "filled", "after": "LangChain, FastAPI, AWS Bedrock",
                   "verified": True},
              ]}
    report.update(extra)
    return report


def test_daily_profile_update_stops_before_preparing_an_edit(monkeypatch, tmp_path):
    monkeypatch.setenv("MORROW_DAILY_CODEX", "1")
    reports = tmp_path / "reports"

    saved, why = profile_agent.run(None, BOARD, Settings(report_dir=str(reports)), None,
                                   "synthetic profile update", (), None, "profile")

    assert not saved
    assert "Daily Flow requires Codex" in why
    assert not reports.exists()


def test_daily_profile_repair_leaves_unverified_edit_for_review(monkeypatch, tmp_path):
    monkeypatch.setenv("MORROW_DAILY_CODEX", "1")
    section = Section("Resume headline", "updated", after="Synthetic headline", on_page=False)
    before = profile_agent.ProfileCheck(False, "Headline not seen after reload", sections=[section])

    result = profile_agent.repair(None, BOARD, Settings(profile_repair_passes=1), before,
                                  None, "", "", (), tmp_path)

    assert not result.saved
    assert "Daily Flow requires Codex" in result.why
    assert result.unverified == [section]
    assert not (tmp_path / "repair-1").exists()


def test_verify_tolerates_layout_but_not_missing_text():
    page = "Resume headline AI Engineer | LLM Evaluation | LangChain | Python  Key skills LangChain FastAPI"
    assert profile_agent.verify("AI Engineer | LLM Evaluation | LangChain | Python", page)[0] is True
    assert profile_agent.verify("Senior Data Scientist with Spark and Hadoop", page)[0] is False


def test_short_skills_are_checked_instead_of_passing_for_free():
    """"Go", "R" and "C#" are too short for a 3-letter pattern, so they used to count as found."""
    assert profile_agent.verify("Go, R, C#", "a page about none of them") == (False, ["Go", "R", "C#"])
    assert profile_agent.verify("Go, Python", "I use Go and Python daily") == (True, [])
    assert profile_agent.verify("Go", "Django Golang gone") == (False, ["Go"])


def test_a_skill_the_board_spells_its_own_way_still_counts():
    """Naukri saves "FastAPI" as "Fast API", "Next.js" as "Nextjs" and "React" as "React.js"; a live run
    sent every one of them back for repair as "not on the page"."""
    page = "Key skills Python, Fast API, Nextjs, React.js, Langchain, Node.js, Pytest"
    assert profile_agent.verify("FastAPI, Next.js, React, LangChain, Node.js, pytest", page, "Key skills") == (True, [])
    assert profile_agent.verify("FastAPI, Go", page, "Key skills") == (False, ["Go"])
    assert profile_agent.verify("AWS Bedrock", "Key skills AWSBedrock")[0] is True
    assert profile_agent.verify("AWS", "Key skills AWSBedrock") == (False, ["AWS"])      # not a prefix match


def test_a_list_value_names_the_items_that_did_not_land():
    assert profile_agent.verify("LangChain, FastAPI, AWS Bedrock",
                                "Key skills LangChain FastAPI AWS Bedrock") == (True, [])
    assert profile_agent.verify("LangChain, FastAPI, AWS Bedrock",
                                "Key skills LangChain FastAPI") == (False, ["AWS Bedrock"])


def test_prose_has_to_match_in_order_not_as_a_bag_of_words():
    page = "Senior Engineer python aws docker leading teams building scalable systems"
    assert profile_agent.verify("Building scalable python systems on aws", page) == (False, [])


def test_a_value_only_counts_where_its_own_section_is():
    """AWS Bedrock in the headline must not confirm the skills section, which never got it."""
    page = ("Resume headline AI Engineer | LangChain | Python | AWS Bedrock "
            "Key skills LangChain FastAPI Education B.Tech")
    assert profile_agent.verify("LangChain, FastAPI, AWS Bedrock, Go", page, "Key skills") \
        == (False, ["AWS Bedrock", "Go"])
    assert profile_agent.verify("LangChain, FastAPI, AWS Bedrock, Go", page)[0] is False


def test_a_short_sentence_with_a_comma_is_prose_not_two_things_to_find_word_for_word():
    """Its clauses are short enough to look like list items, so they used to be demanded verbatim."""
    assert profile_agent._items("Building scalable python systems on aws, with a focus on retrieval.") == []
    assert profile_agent._items("Python, Go.") == ["Python", "Go"]
    assert profile_agent._items("LangChain, Natural Language Processing, Node.js") == [
        "LangChain", "Natural Language Processing", "Node.js"]
    page = "I write python systems that run on aws with a focus on retrieval at scale"
    assert profile_agent.verify("Building python systems on aws, with a focus on retrieval.", page)[0] is False


def test_the_best_matching_place_for_a_heading_wins_not_the_first():
    """The menu entry comes first and has none of the skills; the section itself has them all."""
    page = ("Key skills Profile Settings Logout " + "x" * 1400
            + " Key skills LangChain FastAPI AWS Bedrock")
    assert profile_agent.verify("LangChain, FastAPI, AWS Bedrock", page, "Key skills") == (True, [])
    partial = ("Key skills LangChain FastAPI Education " + "x" * 1400
               + " Key skills LangChain FastAPI AWS Bedrock")
    assert profile_agent.verify("LangChain, FastAPI, AWS Bedrock", partial, "Key skills") == (True, [])


def test_a_heading_repeated_in_the_navigation_still_finds_the_section():
    page = "Key skills Profile Resume .... Key skills LangChain FastAPI AWS Bedrock"
    assert profile_agent.verify("LangChain, FastAPI, AWS Bedrock", page, "Key skills") == (True, [])


def test_a_heading_the_page_does_not_use_falls_back_to_the_whole_page():
    page = "Skills & expertise LangChain FastAPI"
    assert profile_agent.verify("LangChain, FastAPI", page, "Key skills") == (True, [])


def test_nothing_to_compare_is_unknown_never_a_free_pass():
    assert profile_agent.verify("", "a page") == (None, [])
    assert profile_agent.verify("a headline", "") == (None, [])
    assert profile_agent.verify("", "a page", "Key skills") == (None, [])


def test_agent_settings_turn_on_vision_and_give_more_room():
    settings = profile_agent.agent_settings(Settings(browser_agent_timeout_s=900, browser_agent_budget_usd=5))
    assert "--caps vision" in settings.browser_agent_mcp and "--save-session" in settings.browser_agent_mcp
    assert settings.browser_agent_timeout_s == 2400 and settings.browser_agent_budget_usd == 10
    assert profile_agent.agent_settings(settings).browser_agent_mcp.count("--caps") == 1


def test_each_board_agent_gets_its_own_system_prompt_with_the_skill():
    system = profile_agent.system_prompt(BOARD)
    assert system.startswith("# Naukri profile agent") and "Phase 1 - Audit" in system and '"sections"' in system
    linkedin = Board(name="linkedin", label="LinkedIn", home="", feeds=(), search="", job_link="", job_id="",
                     apply="", applied="", profile_url="")
    assert "Share with network" in profile_agent.system_prompt(linkedin)
    for name in ("hirist", "instahyre", "cutshort", "wellfound"):
        assert profile_agent.board_prompt(Board(name=name, label=name, home="", feeds=(), search="", job_link="",
                                                job_id="", apply="", applied="", profile_url="")) \
            != profile_agent.board_prompt(Board(name="nowhere", label="x", home="", feeds=(), search="",
                                                job_link="", job_id="", apply="", applied="", profile_url=""))
    text = profile_agent.prompt("Board task.", BOARD.profile_url, "facts", "a@b.c", (), True,
                                [{"name": "Resume headline", "action": "update", "current": "old",
                                  "target": "AI Engineer | Python", "why": "adds Python"}])
    assert text.count("Board task.") == 1 and "Phase 1 - Audit" not in text and "Your report" in text
    assert "1. Resume headline - update\n   now: old\n   write: AI Engineer | Python" in text


class FakeClient:
    def __init__(self, reply):
        self.reply, self.prompts = reply, []

    def available(self):
        return True

    def complete_json(self, prompt, schema):
        self.prompts.append(prompt)
        return self.reply


def test_the_edit_plan_compares_the_live_page_with_the_plan():
    client = FakeClient({"sections": [
        {"name": "Resume headline", "current": "Old headline", "target": "AI Engineer | Python",
         "action": "update", "why": "adds Python"},
        {"name": "Profile summary", "current": "", "target": "I led 40 engineers.", "action": "fill"},
        {"name": "Education", "current": "B.Tech", "target": "", "action": "keep"},
        {"name": "Date of birth", "action": "invent"},
    ]})
    plan = ProfilePlan(headline="AI Engineer | Python", summary="I build LLM apps.")
    edits = profile_agent.edit_plan(Settings(), BOARD, plan, "facts: Python, 5 years", "Old headline B.Tech",
                                    client=client)
    assert [(e["name"], e["action"]) for e in edits] == [
        ("Resume headline", "update"), ("Profile summary", "skip"), ("Education", "keep"), ("Date of birth", "skip")]
    asked = client.prompts[0]
    assert "# Naukri profile agent" in asked and "Old headline B.Tech" in asked and plan.headline in asked
    assert profile_agent.edit_plan(Settings(), BOARD, plan, "facts", "", client=client) == []


def _run(monkeypatch, tmp_path, page, report):
    monkeypatch.setattr(common_browser, "safe_get", lambda driver, url: True)
    monkeypatch.setattr(profile_agent, "_SETTLE_S", 0)
    monkeypatch.setattr(profile_agent.time, "sleep", lambda s: None)
    monkeypatch.setattr(browser_agent, "facts_text", lambda profile, settings: "facts")
    monkeypatch.setattr(browser_agent, "workdir_for", lambda settings, label: tmp_path / "run")
    monkeypatch.setattr(profile_agent, "_vision_check", lambda settings, image, plan: {"completeness": "100%"})
    monkeypatch.setattr(profile_agent, "edit_plan", lambda settings, board, plan, facts, current:
                        [{"name": "Resume headline", "action": "update", "current": current[:20],
                          "target": plan.headline, "why": ""}])
    monkeypatch.setattr(browser_agent, "run_agent", lambda driver, settings, prompt, workdir, files=(), system="":
                        browser_agent.AgentRun(report=report, workdir=workdir, seconds=1.0))
    plan = ProfilePlan(headline="AI Engineer | LLM Evaluation | LangChain | Python")
    settings = Settings(report_dir=str(tmp_path / "reports"), profile_repair_passes=0)
    return profile_agent.run(FakeDriver(page), BOARD, settings, None, "task", (), plan, "profile")


def test_a_run_counts_only_what_the_reloaded_page_shows(monkeypatch, tmp_path):
    page = "AI Engineer | LLM Evaluation | LangChain | Python  Key skills LangChain FastAPI AWS Bedrock"
    saved, notes = _run(monkeypatch, tmp_path, page, _report())
    assert saved and "2/2 changed sections confirmed" in notes and "82% -> 100%" in notes
    data = json.loads((tmp_path / "run" / "profile-report.json").read_text())
    assert [s["confirmed"] for s in data["sections"]] == [True, True]
    assert (tmp_path / "run" / "before.png").exists() and (tmp_path / "run" / "after.png").exists()
    assert "Key skills LangChain" in (tmp_path / "run" / "before.txt").read_text()
    assert json.loads((tmp_path / "run" / "edit-plan.json").read_text())[0]["action"] == "update"
    assert "| Resume headline | updated | yes |" in (tmp_path / "run" / "profile-report.md").read_text()


def test_every_run_lands_in_the_shared_index(monkeypatch, tmp_path):
    page = "AI Engineer | LLM Evaluation | LangChain | Python  Key skills LangChain FastAPI AWS Bedrock"
    _run(monkeypatch, tmp_path, page, _report())
    latest = json.loads((tmp_path / "reports" / "profile" / "latest.json").read_text())
    assert list(latest) == ["naukri"]
    assert latest["naukri"]["saved"] is True and latest["naukri"]["confirmed"] == 2
    assert latest["naukri"]["unconfirmed"] == [] and latest["naukri"]["ats_score"] is None
    assert latest["naukri"]["report"].endswith("profile-report.md")
    assert len((tmp_path / "reports" / "profile" / "history.jsonl").read_text().splitlines()) == 1


def test_claimed_changes_missing_after_reload_are_not_counted(monkeypatch, tmp_path):
    saved, notes = _run(monkeypatch, tmp_path, "Some unrelated old profile text", _report())
    assert not saved and "NOT on the page: Resume headline, Key skills" in notes
    report = (tmp_path / "run" / "profile-report.md").read_text()
    assert "**NO**" in report and "missing: LangChain, FastAPI, AWS Bedrock" in report
    latest = json.loads((tmp_path / "reports" / "profile" / "latest.json").read_text())
    assert latest["naukri"]["saved"] is False
    assert latest["naukri"]["unconfirmed"] == ["Resume headline", "Key skills"]
    assert "AWS Bedrock" in latest["naukri"]["missing"]


def test_a_section_the_page_did_not_show_gets_a_second_targeted_pass(monkeypatch, tmp_path):
    """The first pass claims two sections; only the headline is really there, so the skills are redone."""
    pages = iter(["AI Engineer | LLM Evaluation | LangChain | Python",
                  "AI Engineer | LLM Evaluation | LangChain | Python Key skills LangChain FastAPI AWS Bedrock"])
    driver = FakeDriver(next(pages))
    monkeypatch.setattr(common_browser, "safe_get", lambda d, url: True)
    monkeypatch.setattr(profile_agent, "_SETTLE_S", 0)
    monkeypatch.setattr(profile_agent.time, "sleep", lambda s: None)
    monkeypatch.setattr(browser_agent, "facts_text", lambda profile, settings: "facts")
    monkeypatch.setattr(browser_agent, "workdir_for", lambda settings, label: tmp_path / "run")
    monkeypatch.setattr(profile_agent, "_vision_check", lambda settings, image, plan: {})
    monkeypatch.setattr(profile_agent, "edit_plan", lambda *a, **k: [])
    asked = []

    def agent(driver_, settings, prompt_text, workdir, files=(), system=""):
        asked.append(prompt_text)
        if len(asked) > 1:
            driver_.page = next(pages)
        return browser_agent.AgentRun(report=_report(), workdir=workdir, seconds=1.0)

    monkeypatch.setattr(browser_agent, "run_agent", agent)
    plan = ProfilePlan(headline="AI Engineer | LLM Evaluation | LangChain | Python")
    settings = Settings(report_dir=str(tmp_path / "reports"), profile_repair_passes=1)
    saved, notes = profile_agent.run(driver, BOARD, settings, None, "task", (), plan, "profile")

    assert len(asked) == 2, "the agent should be sent back for the section the page did not show"
    assert "Key skills" in asked[1] and "AWS Bedrock" in asked[1]
    assert "Resume headline" not in asked[1], "a repair pass must not touch sections that were fine"
    assert saved and "2/2 changed sections confirmed" in notes
    assert (tmp_path / "run" / "repair-1").is_dir()


def test_a_skill_that_did_not_land_is_redone_even_though_the_section_is_there(monkeypatch, tmp_path):
    """Three of four skills is over the threshold, so the section counted as saved and was left alone."""
    page = ("AI Engineer | LLM Evaluation | LangChain | Python "
            "Key skills LangChain FastAPI Go Education B.Tech")
    report = _report(sections=[
        {"name": "Resume headline", "action": "updated",
         "after": "AI Engineer | LLM Evaluation | LangChain | Python", "verified": True},
        {"name": "Key skills", "action": "filled", "after": "LangChain, FastAPI, AWS Bedrock, Go",
         "verified": True},
    ])
    asked = []
    monkeypatch.setattr(common_browser, "safe_get", lambda d, url: True)
    monkeypatch.setattr(profile_agent, "_SETTLE_S", 0)
    monkeypatch.setattr(profile_agent.time, "sleep", lambda s: None)
    monkeypatch.setattr(browser_agent, "facts_text", lambda profile, settings: "facts")
    monkeypatch.setattr(browser_agent, "workdir_for", lambda settings, label: tmp_path / "run")
    monkeypatch.setattr(profile_agent, "_vision_check", lambda settings, image, plan: {})
    monkeypatch.setattr(profile_agent, "edit_plan", lambda *a, **k: [])

    def agent(driver_, settings, prompt_text, workdir, files=(), system=""):
        asked.append(prompt_text)
        return browser_agent.AgentRun(report=report, workdir=workdir, seconds=1.0)

    monkeypatch.setattr(browser_agent, "run_agent", agent)
    plan = ProfilePlan(headline="AI Engineer | LLM Evaluation | LangChain | Python")
    settings = Settings(report_dir=str(tmp_path / "reports"), profile_repair_passes=1)
    saved, notes = profile_agent.run(FakeDriver(page), BOARD, settings, None, "task", (), plan, "profile")

    assert len(asked) == 2 and "AWS Bedrock" in asked[1], "the skill that did not land must be redone"
    assert "Resume headline" not in asked[1]
    assert not saved and "NOT on the page: Key skills" in notes
    latest = json.loads((tmp_path / "reports" / "profile" / "latest.json").read_text())
    assert latest["naukri"]["missing"] == ["AWS Bedrock"]
    assert latest["naukri"]["why"] == "Key skills still not on the reloaded page"


def test_sections_the_bot_could_not_check_do_not_count_as_missing():
    """One real confirmation plus three sections with no value to look for is not "1 of 4"."""
    sections = [Section(name="Headline", action="updated", after="x", on_page=True)]
    sections += [Section(name=name, action="updated") for name in ("Summary", "Skills", "Projects")]
    result = profile_agent.ProfileCheck(saved=False, why="", sections=sections)
    assert profile_agent._verdict(result) == (False, "unconfirmed: Summary, Skills, Projects")
    result.sections[1].on_page = False
    assert profile_agent._verdict(result) == (False, "Summary still not on the reloaded page")


def test_the_run_folder_and_the_index_agree_on_the_same_run(monkeypatch, tmp_path):
    page = "AI Engineer | LLM Evaluation | LangChain | Python  Key skills LangChain FastAPI AWS Bedrock"
    _run(monkeypatch, tmp_path, page, _report())
    run_json = json.loads((tmp_path / "run" / "profile-report.json").read_text())
    indexed = json.loads((tmp_path / "reports" / "profile" / "latest.json").read_text())["naukri"]
    assert run_json["at"] == indexed["at"]
    assert {key: run_json[key] for key in indexed} == indexed
    assert "plan_source" in run_json and "plan_source" not in indexed


def test_a_repair_keeps_each_section_its_own(monkeypatch, tmp_path):
    """Two sections whose names differ only in case used to end up as one object in both slots."""
    first = profile_agent.ProfileCheck(saved=False, why="", sections=[
        Section(name="Skills", action="updated", after="one", note="first"),
        Section(name="skills", action="updated", after="two"),
    ])
    repaired = profile_agent.ProfileCheck(saved=False, why="", sections=[
        Section(name="Skills", action="updated", after="fixed", on_page=True),
    ])
    merged = profile_agent._merge(first, repaired)
    assert merged.sections[0] is not merged.sections[1]
    assert merged.sections[0].note == "first" and merged.sections[1].note == ""


def test_repair_passes_can_be_turned_off(monkeypatch, tmp_path):
    saved, _ = _run(monkeypatch, tmp_path, "Some unrelated old profile text", _report())
    assert not saved and not (tmp_path / "run" / "repair-1").exists()


def test_needs_you_is_reported_with_its_sections(monkeypatch, tmp_path):
    saved, reason = _run(monkeypatch, tmp_path, "Existing profile", _report(status="needs_you", why="OTP asked"))
    assert not saved and reason == "OTP asked"
    assert "OTP asked" in (tmp_path / "run" / "profile-report.md").read_text()


# --- a run that stops short is finished, not lost ------------------------------------


def _staged(monkeypatch, tmp_path, pages, reports, edits, passes=1, files=(), opens=None):
    """Drive profile_agent.run with a page per agent pass and a report per pass; returns (saved, notes, asked).

    `opens` stands in for common.browser.safe_get (every navigation succeeds when it is not given).
    """
    pages, reports = iter(pages), iter(reports)
    driver = FakeDriver(next(pages))
    monkeypatch.setattr(common_browser, "safe_get", opens or (lambda d, url: True))
    monkeypatch.setattr(profile_agent, "_SETTLE_S", 0)
    monkeypatch.setattr(profile_agent.time, "sleep", lambda s: None)
    monkeypatch.setattr(browser_agent, "facts_text", lambda profile, settings: "facts")
    monkeypatch.setattr(browser_agent, "workdir_for", lambda settings, label: tmp_path / "run")
    monkeypatch.setattr(profile_agent, "_vision_check", lambda settings, image, plan: {})
    monkeypatch.setattr(profile_agent, "edit_plan", lambda *a, **k: list(edits))
    asked = []

    def agent(driver_, settings, prompt_text, workdir, files=(), system=""):
        asked.append((prompt_text, files))
        if len(asked) > 1:
            driver_.page = next(pages)
        run = next(reports)
        if isinstance(run, browser_agent.AgentRun):
            return run
        return browser_agent.AgentRun(report=run, workdir=workdir, seconds=1.0)

    monkeypatch.setattr(browser_agent, "run_agent", agent)
    plan = ProfilePlan(headline="AI Engineer | LLM Evaluation | LangChain | Python")
    settings = Settings(report_dir=str(tmp_path / "reports"), profile_repair_passes=passes)
    saved, notes = profile_agent.run(driver, BOARD, settings, None, "task", files, plan, "profile")
    return saved, notes, asked


HEADLINE = "AI Engineer | LLM Evaluation | LangChain | Python"
_EDITS = [{"name": "Resume headline", "action": "update", "current": "old", "target": HEADLINE, "why": ""},
          {"name": "Key skills", "action": "update", "current": "Python", "target": "LangChain, FastAPI, AWS Bedrock",
           "why": "adds the planned skills"},
          ]
_HEADLINE_ONLY = {"status": "done", "why": "saved", "sections": [
    {"name": "Resume headline", "action": "updated", "after": HEADLINE, "verified": True}]}
_SKILLS_DONE = {"status": "done", "why": "saved", "sections": [
    {"name": "Key skills", "action": "updated", "after": "LangChain, FastAPI, AWS Bedrock", "verified": True}]}


def test_the_agent_is_told_the_copy_in_its_run_folder_not_the_original(monkeypatch, tmp_path):
    """The browser tool may only upload from the run folder; the original path is refused."""
    original = tmp_path / "private" / "resume.pdf"
    original.parent.mkdir()
    original.write_bytes(b"%PDF")
    saved, notes, asked = _staged(monkeypatch, tmp_path, ["Resume headline " + HEADLINE + " Key skills LangChain "
                                                          "FastAPI AWS Bedrock"], [_report()], _EDITS,
                                  files=(original,))
    prompt_text, files = asked[0]
    copy = tmp_path / "run" / "resume.pdf"
    assert copy.is_file() and files == (copy.resolve(),)
    assert str(copy.resolve()) in prompt_text and str(original) not in prompt_text


def test_a_planned_section_the_agent_never_reported_is_finished_by_the_repair_pass(monkeypatch, tmp_path):
    """The agent ran out of turns after the headline; the plan still wanted the skills."""
    saved, notes, asked = _staged(
        monkeypatch, tmp_path,
        ["Resume headline " + HEADLINE + " Key skills Python",
         "Resume headline " + HEADLINE + " Key skills Python LangChain FastAPI AWS Bedrock"],
        [_HEADLINE_ONLY, _SKILLS_DONE], _EDITS)
    assert len(asked) == 2
    repair_prompt = asked[1][0]
    assert "Key skills" in repair_prompt and "not done yet" in repair_prompt and "AWS Bedrock" in repair_prompt
    assert "Resume headline" not in repair_prompt.split("Fix ONLY")[1].split("For each one")[0]
    assert saved and "2/2 changed sections confirmed" in notes
    record = json.loads((tmp_path / "reports" / "profile" / "latest.json").read_text())["naukri"]
    assert [(s["name"], s["action"], s["confirmed"]) for s in record["sections"]] == [
        ("Resume headline", "updated", True), ("Key skills", "updated", True)]


def test_a_planned_section_the_page_already_shows_is_not_redone(monkeypatch, tmp_path):
    page = "Resume headline " + HEADLINE + " Key skills LangChain FastAPI AWS Bedrock"
    saved, notes, asked = _staged(monkeypatch, tmp_path, [page], [_HEADLINE_ONLY], _EDITS)
    assert len(asked) == 1 and saved
    record = json.loads((tmp_path / "reports" / "profile" / "latest.json").read_text())["naukri"]
    assert ("Key skills", "already_ok", True) in [(s["name"], s["action"], s["confirmed"]) for s in record["sections"]]


def test_an_agent_that_died_without_a_report_still_has_its_plan_finished(monkeypatch, tmp_path):
    """Out of budget before the JSON report: the plan says what was wanted, the page says what landed."""
    died = browser_agent.AgentRun(report=None, workdir=tmp_path / "run", seconds=600.0,
                                  problem="claude stopped: error_max_budget_usd")
    saved, notes, asked = _staged(
        monkeypatch, tmp_path,
        ["Resume headline " + HEADLINE + " Key skills Python",
         "Resume headline " + HEADLINE + " Key skills Python LangChain FastAPI AWS Bedrock"],
        [died, _SKILLS_DONE], _EDITS)
    assert len(asked) == 2 and "Key skills" in asked[1][0]
    assert "Resume headline" not in asked[1][0].split("Fix ONLY")[1].split("For each one")[0]
    assert saved
    record = json.loads((tmp_path / "reports" / "profile" / "latest.json").read_text())["naukri"]
    assert record["saved"] is True and ("Key skills", "updated") in [(s["name"], s["action"]) for s in record["sections"]]


def test_without_a_repair_pass_a_dead_agent_leaves_an_honest_record(monkeypatch, tmp_path):
    died = browser_agent.AgentRun(report=None, workdir=tmp_path / "run", seconds=600.0,
                                  problem="claude stopped: error_max_budget_usd")
    saved, notes, asked = _staged(monkeypatch, tmp_path, ["Resume headline " + HEADLINE + " Key skills Python"],
                                  [died], _EDITS, passes=0)
    assert not saved and len(asked) == 1
    record = json.loads((tmp_path / "reports" / "profile" / "latest.json").read_text())["naukri"]
    assert record["saved"] is False
    assert record["why"].startswith("not done: Key skills") and "error_max_budget_usd" in record["why"]
    assert ("Key skills", "pending", False) in [(s["name"], s["action"], s["confirmed"]) for s in record["sections"]]
    assert "not done: Key skills" in (tmp_path / "run" / "profile-report.md").read_text()


def test_a_section_the_agent_reports_failed_is_sent_back(monkeypatch, tmp_path):
    first = {"status": "failed", "why": "ran low on turns", "sections": [
        {"name": "Resume headline", "action": "updated", "after": HEADLINE, "verified": True},
        {"name": "Key skills", "action": "failed", "note": "not reached"}]}
    saved, notes, asked = _staged(
        monkeypatch, tmp_path,
        ["Resume headline " + HEADLINE + " Key skills Python",
         "Resume headline " + HEADLINE + " Key skills Python LangChain FastAPI AWS Bedrock"],
        [first, _SKILLS_DONE], _EDITS)
    assert len(asked) == 2
    assert "could not save it: not reached" in asked[1][0] and "AWS Bedrock" in asked[1][0]
    assert saved and "2/2 changed sections confirmed" in notes


def test_a_failed_section_the_repair_pass_skips_stops_being_counted(monkeypatch, tmp_path):
    first = {"status": "failed", "why": "ran low on turns", "sections": [
        {"name": "Resume headline", "action": "updated", "after": HEADLINE, "verified": True},
        {"name": "Key skills", "action": "failed", "note": "not reached"}]}
    skipped = {"status": "done", "why": "no such field", "sections": [
        {"name": "Key skills", "action": "skipped", "note": "the board has no skills section"}]}
    saved, notes, asked = _staged(
        monkeypatch, tmp_path, ["Resume headline " + HEADLINE, "Resume headline " + HEADLINE],
        [first, skipped], _EDITS)
    assert not saved and "1/1 changed sections confirmed" in notes


def test_a_run_the_agent_could_not_start_is_still_recorded(monkeypatch, tmp_path):
    dead = browser_agent.AgentRun(report=None, workdir=tmp_path / "run", seconds=0.1,
                                  problem="the claude command is not on PATH")
    saved, notes, asked = _staged(monkeypatch, tmp_path, ["whatever"], [dead], [])
    assert not saved and notes == "the claude command is not on PATH"
    record = json.loads((tmp_path / "reports" / "profile" / "latest.json").read_text())["naukri"]
    assert record["saved"] is False and record["why"] == "the claude command is not on PATH"


def test_needs_you_is_recorded_with_what_landed_but_not_sent_back(monkeypatch, tmp_path):
    report = _report(status="needs_you", why="OTP asked")
    page = "Resume headline " + HEADLINE + " Key skills LangChain FastAPI AWS Bedrock"
    saved, notes, asked = _staged(monkeypatch, tmp_path, [page], [report], _EDITS)
    assert not saved and notes == "OTP asked" and len(asked) == 1
    record = json.loads((tmp_path / "reports" / "profile" / "latest.json").read_text())["naukri"]
    assert record["saved"] is False and record["confirmed"] == 2


def test_years_are_matched_the_way_the_board_shows_them():
    """Naukri shows "2.5 years" as "2 Years 6 Months" (or "2 Year(s) 6 Month(s)"); a live run sent every
    IT skill back as "not on the page: 2.5 years"."""
    assert profile_agent._forms("2.5 years") == ["2.5 years", "2 years 6 months", "2.5 years"]
    assert profile_agent._forms("2 yrs")[:2] == ["2 yrs", "2 years 0 months"]
    page = "IT skills Python 2 Years 6 Months Last used 2026 editOneTheme FastAPI 2 Year(s) 0 Month(s) 2026"
    assert profile_agent.verify("Python, 2.5 years, 2026", page, "IT skills") == (True, [])
    assert profile_agent.verify("FastAPI, 2 years, 2026", page, "IT skills") == (True, [])
    assert profile_agent.verify("Docker, 3 years", page, "IT skills") == (False, ["Docker", "3 years"])


def test_the_reload_unfolds_read_more_before_the_page_is_read(monkeypatch):
    """Naukri folds the summary and each job profile behind "Read More"; the bot used to read the cut
    text and report both as not on the page."""
    monkeypatch.setattr(profile_agent.time, "sleep", lambda s: None)

    class Recorder(FakeDriver):
        scripts = []

        def execute_script(self, script):
            self.scripts.append(script)
            return 2 if "more" in script else None

    driver = Recorder("page")
    profile_agent._load_all(driver)
    unfold = [script for script in driver.scripts if "more" in script]
    assert len(unfold) == 1 and "el.click()" in unfold[0]
    assert driver.scripts.index(unfold[0]) < driver.scripts.index("window.scrollTo(0, 0);")


def test_a_repair_pass_that_finds_a_section_already_there_leaves_page_evidence(monkeypatch, tmp_path):
    """The repair agent reported Key skills "already_ok" (the first save had taken effect); the merged
    record then showed it as never checked, and the run as not saved."""
    first = _report()
    again = _report(sections=[{"name": "Key skills", "action": "already_ok",
                               "after": "LangChain, FastAPI, AWS Bedrock",
                               "note": "all three were already on the page"}])
    folded = "AI Engineer | LLM Evaluation | LangChain | Python  Key skills (folded)"
    unfolded = folded + " LangChain FastAPI AWS Bedrock"
    driver = FakeDriver(folded)

    def agent(driver, settings, prompt, workdir, files=(), system=""):
        if "An agent already worked on this profile" in prompt:
            driver.page = unfolded
            return browser_agent.AgentRun(report=again, workdir=workdir, seconds=1.0)
        return browser_agent.AgentRun(report=first, workdir=workdir, seconds=1.0)

    monkeypatch.setattr(common_browser, "safe_get", lambda d, url: True)
    monkeypatch.setattr(profile_agent, "_SETTLE_S", 0)
    monkeypatch.setattr(profile_agent.time, "sleep", lambda s: None)
    monkeypatch.setattr(browser_agent, "facts_text", lambda profile, settings: "facts")
    monkeypatch.setattr(browser_agent, "workdir_for", lambda settings, label: tmp_path / "run")
    monkeypatch.setattr(profile_agent, "_vision_check", lambda settings, image, plan: {})
    monkeypatch.setattr(profile_agent, "edit_plan", lambda *a, **k: [])
    monkeypatch.setattr(browser_agent, "run_agent", agent)
    plan = ProfilePlan(headline="AI Engineer | LLM Evaluation | LangChain | Python")
    settings = Settings(report_dir=str(tmp_path / "reports"), profile_repair_passes=1)
    saved, notes = profile_agent.run(driver, BOARD, settings, None, "task", (), plan, "profile")
    assert saved and "2/2 changed sections confirmed" in notes
    data = json.loads((tmp_path / "run" / "profile-report.json").read_text())
    skills = next(s for s in data["sections"] if s["name"] == "Key skills")
    assert skills["action"] == "filled" and skills["confirmed"] is True
    assert "all three were already on the page" in skills["note"]


def _full_plan():
    return ProfilePlan(
        headline="AI Engineer | LLM Evaluation | LangChain | Python",
        key_skills=["LangChain", "FastAPI", "AWS Bedrock", "Docker"],
        summary="Built an agent evaluation platform that benchmarks 5 sub-agents in 600 seconds.",
        experience=[{"title": "Software Engineer", "company": "Ethara AI", "start": "Mar 2024", "end": "Present",
                     "description": "Built 101 FastAPI mock services and a three judge council.", "skills": "Python"}],
        projects=[{"name": "EvalAgentFlow", "description": "Multi provider agent evaluation with a judge council."}],
        it_skills=[{"name": "Python", "years": "2.5", "last_used": "2026"}],
        certifications=["AWS Academy Cloud Architecting"],
        links=["https://github.com/GuptaSoujanya"],
    )


def test_the_score_checks_every_part_of_the_plan_made_from_the_resume():
    names = [section.name for section in profile_agent.planned_sections(_full_plan())]
    assert names == ["Resume headline", "Key skills", "Profile summary", "Employment: Ethara AI",
                     "Job profile: Ethara AI", "Project: EvalAgentFlow", "IT skill: Python",
                     "Certifications", "Online profiles"]
    assert all(section.action == profile_agent.SCORED for section in profile_agent.planned_sections(_full_plan()))
    it_skill = profile_agent.planned_sections(_full_plan())[6]
    assert it_skill.wanted == "Python, 2.5 years, 2026"
    assert profile_agent.planned_sections(ProfilePlan()) == []


def test_the_score_names_what_the_profile_lacks_and_reads_the_completeness(monkeypatch, tmp_path):
    """The page has the headline, three of four skills, the job and the certification; the summary, the
    job profile, the project, the IT skill and the link are not there."""
    page = ("9 1 85% Soujanya Gupta Resume headline AI Engineer | LLM Evaluation | LangChain | Python "
            "Key skills LangChain Fast API Docker Employment Software Engineer Ethara AI Mar 2024 to Present "
            "Certifications AWS Academy Cloud Architecting")
    monkeypatch.setattr(common_browser, "safe_get", lambda d, url: True)
    monkeypatch.setattr(profile_agent, "_SETTLE_S", 0)
    monkeypatch.setattr(profile_agent.time, "sleep", lambda s: None)
    result = profile_agent.score(FakeDriver(page), BOARD, _full_plan(), tmp_path)
    assert result.completeness_after == "85%"
    assert not result.saved
    assert result.why.startswith("3 of 9 planned sections are on the profile; not on it: Key skills, Profile summary, "
                                 "Job profile: Ethara AI, Project: EvalAgentFlow, IT skill: Python, Online profiles")
    assert "AWS Bedrock" in next(s for s in result.sections if s.name == 'Key skills').missing
    assert (tmp_path / "page.txt").read_text() == page and (tmp_path / "profile.png").exists()
    text = profile_agent.score_text(BOARD, result, _full_plan())
    assert "Completeness shown by Naukri: 85%" in text and "NO  Profile summary" in text
    assert "not on the page: AWS Bedrock" in text


def test_a_profile_that_matches_the_whole_plan_scores_full(monkeypatch, tmp_path):
    plan = ProfilePlan(headline="AI Engineer | LangChain", key_skills=["LangChain", "Python"])
    monkeypatch.setattr(common_browser, "safe_get", lambda d, url: True)
    monkeypatch.setattr(profile_agent, "_SETTLE_S", 0)
    monkeypatch.setattr(profile_agent.time, "sleep", lambda s: None)
    result = profile_agent.score(FakeDriver("93% Resume headline AI Engineer | LangChain Key skills LangChain Python"),
                                 BOARD, plan, tmp_path)
    assert result.saved and result.why == "2 of 2 planned sections are on the profile"
    assert result.completeness_after == "93%"


def test_a_score_that_cannot_read_the_page_says_so(monkeypatch, tmp_path):
    monkeypatch.setattr(common_browser, "safe_get", lambda d, url: False)
    result = profile_agent.score(FakeDriver(""), BOARD, _full_plan(), tmp_path)
    assert not result.saved and result.why == "could not read the profile page"
    assert all(section.on_page is None for section in result.sections)


def test_a_score_is_recorded_in_the_index_as_a_score_not_a_run(monkeypatch, tmp_path):
    monkeypatch.setattr(common_browser, "safe_get", lambda d, url: True)
    monkeypatch.setattr(profile_agent, "_SETTLE_S", 0)
    monkeypatch.setattr(profile_agent.time, "sleep", lambda s: None)
    settings = Settings(report_dir=str(tmp_path / "reports"))
    plan = ProfilePlan(headline="AI Engineer | LangChain", key_skills=["LangChain", "Python"])
    (tmp_path / "run").mkdir()
    result = profile_agent.score(FakeDriver("Resume headline AI Engineer | LangChain Key skills LangChain"),
                                 BOARD, plan, tmp_path / "run")
    report = profile_agent.keep_score(tmp_path / "run", BOARD, result, plan, settings)
    assert report.exists()
    latest = json.loads((tmp_path / "reports" / "profile" / "latest.json").read_text())
    assert latest["naukri"]["kind"] == "score" and latest["naukri"]["saved"] is False
    assert latest["naukri"]["changed"] == 2 and latest["naukri"]["confirmed"] == 1
    assert latest["naukri"]["unconfirmed"] == ["Key skills"] and latest["naukri"]["missing"] == ["Python"]


def test_the_page_is_read_only_once_its_sections_have_rendered(monkeypatch):
    """Naukri draws the menu first and fetches the profile afterwards; a score read 3 seconds after the
    navigation saw only "Jobs Companies Services Search jobs here" and marked all 22 sections missing."""
    monkeypatch.setattr(common_browser, "safe_get", lambda d, url: True)
    monkeypatch.setattr(profile_agent, "_SETTLE_S", 0)
    monkeypatch.setattr(profile_agent.time, "sleep", lambda s: None)
    header = "Jobs 1 Companies Services 1 Search jobs here 9 1 ;"
    full = (header + " 93% Soujanya Gupta Resume headline AI Engineer | LangChain " + "Key skills Python " * 20).strip()

    class Loading(FakeDriver):
        reads = 0

        def execute_script(self, script):
            if 'createTreeWalker' in script:
                self.reads += 1
                return header if self.reads < 3 else full
            return None

    driver = Loading(header)
    assert profile_agent._read_profile(driver, BOARD) == full

    class Short(FakeDriver):
        reads = 0

        def execute_script(self, script):
            if 'createTreeWalker' in script:
                self.reads += 1
                return self.page
            return None

    short = Short("a profile with little on it")
    assert profile_agent._read_profile(short, BOARD) == short.page
    assert short.reads == profile_agent._STABLE_READS + 1, "three unchanged reads end the wait; one more after unfolding"


# --- the page cannot be re-read after the run ----------------------------------------


def test_an_unreadable_page_after_the_run_is_said_so_and_not_sent_to_repair(monkeypatch, tmp_path):
    """The network dropped right after the agent: nothing on the page can be confirmed or denied."""
    calls = []
    def opens(d, url):
        calls.append(url)
        return len(calls) == 1  # the initial audit succeeds, later reloads fail
    saved, notes, asked = _staged(monkeypatch, tmp_path, ["Resume headline old Key skills Python"],
                                  [_HEADLINE_ONLY], _EDITS, opens=opens)
    assert not saved
    assert "the page could not be re-read; unconfirmed: Resume headline, Key skills" in notes
    assert "not done" not in notes, "absence from a page the bot never read is not evidence"
    assert len(asked) == 1, "a repair pass against a page the bot cannot read would only spend budget"
    report = (tmp_path / "run" / "profile-report.md").read_text()
    assert "the profile page could not be re-read after the run; unconfirmed: Resume headline, Key skills" in report
    record = json.loads((tmp_path / "reports" / "profile" / "latest.json").read_text())["naukri"]
    assert record["confirmed"] == 0 and all(s["confirmed"] is None for s in record["sections"])


def test_the_page_is_read_once_more_before_giving_up_on_it(monkeypatch, tmp_path):
    """The first reload fails, the second (after a pause) works: the run is confirmed as usual."""
    attempts = []

    def opens(driver, url):
        attempts.append(url)
        return len(attempts) != 2

    page = "Resume headline " + HEADLINE + " Key skills Python LangChain FastAPI AWS Bedrock"
    saved, notes, asked = _staged(monkeypatch, tmp_path, [page], [_report()], _EDITS, opens=opens)
    assert saved and len(attempts) == 3 and len(asked) == 1
    assert "2/2 changed sections confirmed" in notes


def test_a_check_with_no_page_keeps_its_sections_unverified_and_skips_repair():
    result = profile_agent.ProfileCheck(saved=False, why="", page_read=False, sections=[
        Section(name="Resume headline", action="updated", after=HEADLINE)])
    assert result.needs_repair == []
    assert profile_agent._verdict(result) == (
        False, "the profile page could not be re-read after the run; unconfirmed: Resume headline")


# --- reading a board's page the way a person sees it ---------------------------------


def test_the_page_is_read_with_a_space_between_chips():
    """Selenium's body text runs Naukri's skill chips together ("PythonJavascriptMongoDB"); the live
    score found 1 of 22 sections because no chip could be matched."""
    class Chips(FakeDriver):
        def execute_script(self, script):
            return "Key skills Python Javascript MongoDB" if "createTreeWalker" in script else None

    assert profile_agent.page_text(Chips("Key skills PythonJavascriptMongoDB")) == \
        "Key skills Python Javascript MongoDB"
    class NoScripts(FakeDriver):
        def execute_script(self, script):
            return None
    assert profile_agent.page_text(NoScripts("Key skills PythonJavascriptMongoDB")) == "", \
        "body text does not prove which form values were selected"
    class BrokenScripts(FakeDriver):
        def execute_script(self, script):
            raise RuntimeError('script evaluation failed')
    assert profile_agent.page_text(BrokenScripts('Notice period 15 days 30 days')) == ''
    spaced, run_together = "Key skills Python Javascript MongoDB", "Key skills PythonJavascriptMongoDB"
    assert profile_agent.verify("Python, Javascript, MongoDB", spaced, "Key skills") == (True, [])
    assert profile_agent.verify("Python, Javascript, MongoDB", run_together, "Key skills")[0] is False


def test_the_page_is_scrolled_a_screen_at_a_time_so_sections_that_render_on_sight_do(monkeypatch):
    """Naukri draws IT skills, projects, the summary and accomplishments only when they scroll into
    view; a jump to the bottom left them out of the text."""
    monkeypatch.setattr(profile_agent.time, "sleep", lambda s: None)

    class Recorder(FakeDriver):
        def __init__(self, page):
            super().__init__(page)
            self.scripts = []

        def execute_script(self, script):
            self.scripts.append(script)
            if "scrollBy" in script:
                return len([s for s in self.scripts if "scrollBy" in s]) >= 3
            return None

    driver = Recorder("page")
    profile_agent._load_all(driver)
    steps = [s for s in driver.scripts if "scrollBy" in s]
    assert len(steps) == 3 and "innerHeight" in steps[0]
    assert driver.scripts[-1] == "window.scrollTo(0, 0);"


def test_the_score_wants_the_company_name_the_board_shows_and_the_year_a_skill_was_last_used():
    """Naukri shows "Ethara AI", not the resume's "Ethara AI (formerly Green Rider Technology)", and
    lists an IT skill as a row "React - 2026 2 Years 6 Months" under the headings Last used / Experience."""
    plan = ProfilePlan(
        experience=[{"title": "Software Engineer", "company": "Ethara AI (formerly Green Rider Technology)",
                     "description": "Built 101 FastAPI mock services."}],
        it_skills=[{"name": "React", "years": "2.5", "last_used": "2026"}])
    sections = profile_agent.planned_sections(plan)
    assert [s.name for s in sections] == ["Employment: Ethara AI", "Job profile: Ethara AI", "IT skill: React"]
    assert sections[0].wanted == "Software Engineer, Ethara AI"
    page = ("IT skills Skills Version Last used Experience React - 2026 2 Years 6 Months editOneTheme "
            "Next.Js - 2026 2 Years 6 Months editOneTheme Employment Software Engineer editOneTheme Ethara AI Full-time")
    assert profile_agent.verify(sections[2].wanted, page, "IT skills") == (True, [])
    assert profile_agent.verify(sections[0].wanted, page, "Employment") == (True, [])


# --- each planned section is looked for where the board puts it ------------------------


def test_the_completeness_figure_is_not_the_promotion_banner():
    assert profile_agent.completeness_on("Flat 25% off on Naukri 360 Search jobs here 9 1 93 % Soujanya") == "93%"
    assert profile_agent.completeness_on("no figure here") == ""


def test_a_job_a_project_and_an_it_skill_are_looked_for_under_their_own_heading():
    """"IT skill: TypeScript" is not a heading on any page, so the check fell back to the whole page and
    found TypeScript among the key skills, "2 Years 6 Months" in another row and 2026 in the resume date."""
    assert profile_agent._locate("IT skill: Python") == ("IT skills", 0)
    assert profile_agent._locate("Employment: Ethara AI") == ("Ethara AI", profile_agent._LEAD_CHARS)
    assert profile_agent._locate("Job profile: Ethara AI") == ("Ethara AI", profile_agent._LEAD_CHARS)
    assert profile_agent._locate("Project: RideMate") == ("RideMate", 0)
    assert profile_agent._locate("Key skills") == ("Key skills", 0)
    page = ("Key skills editOneTheme Python Javascript TypeScript Fast API Resume Uploaded on Oct 26, 2026 "
            "Employment Software Engineer editOneTheme Ethara AI Full-time Mar 2024 to Oct 2026 "
            "IT skills Skills Version Last used Experience React - 2026 2 Years 6 Months editOneTheme "
            "Python - 2026 2 Years 6 Months editOneTheme")
    assert profile_agent.verify("TypeScript, 2.5 years, 2026", page,
                                *profile_agent._locate("IT skill: TypeScript")) == (False, ["TypeScript"])
    assert profile_agent.verify("Python, 2.5 years, 2026", page, *profile_agent._locate("IT skill: Python")) == (True, [])


def test_a_job_title_just_before_its_company_counts_for_that_job():
    """Naukri lists "Full Stack Developer editOneTheme Robotronix Engineering Tech": the title comes before
    the company the section is found by, and the second job sits past the first job's long profile."""
    page = ("Employment Add employment Software Engineer editOneTheme Ethara AI Full-time Mar 2024 to Oct 2026 "
            + "word " * 300
            + "Full Stack Developer editOneTheme Robotronix Engineering Tech Internship Feb 2021 to Apr 2021 "
            "Sole developer on Indore Carbonic, a carbon-product ordering platform.")
    assert profile_agent.verify("Full Stack Developer, Robotronix Engineering Tech", page,
                                *profile_agent._locate("Employment: Robotronix Engineering Tech")) == (True, [])
    assert profile_agent.verify("Sole developer on Indore Carbonic, a carbon-product ordering platform.", page,
                                *profile_agent._locate("Job profile: Robotronix Engineering Tech")) == (True, [])
    assert profile_agent.verify("Software Engineer, Ethara AI", page,
                                *profile_agent._locate("Employment: Ethara AI")) == (True, [])


def test_headings_match_in_the_singular_or_the_plural_and_links_are_checked_one_by_one():
    """Naukri heads the sections "Online profile" and "Certification"; the plan says "Online profiles" and
    "Certifications". A URL longer than a label used to turn the whole link list into prose."""
    page = ("Accomplishments Add Online profile Add link to online professional profiles LinkedIn editOneTheme "
            "https://linkedin.com/in/soujanya-gupta-0224621ba Portfolio editOneTheme https://soujanyalab.in "
            "Add Work sample GitHub editOneTheme https://github.com/GuptaSoujanya Duration: - "
            "Certification Add details of certifications AWS Academy Cloud Architecting editOneTheme AWS Academy "
            "AWS Academy Cloud Foundations editOneTheme AWS Academy")
    links = "https://soujanyalab.in, https://github.com/GuptaSoujanya, https://linkedin.com/in/soujanya-gupta-0224621ba"
    assert profile_agent._items(links) == links.split(", ")
    assert profile_agent.verify(links, page, "Online profiles") == (True, [])
    assert profile_agent.verify(links + ", https://x.dev/me", page, "Online profiles") == (False, ["https://x.dev/me"])
    assert profile_agent.verify("AWS Academy Cloud Architecting, AWS Academy Cloud Foundations", page,
                                "Certifications") == (True, [])
    assert profile_agent._windows("Key skills", "Key skill Python") and not profile_agent._windows("Key skills",
                                                                                                   "Keys killset")


# --- a board that spreads the profile over form pages ----------------------------------


def _wizard(monkeypatch, pages):
    class Wizard(FakeDriver):
        opened = []

        def get(self, url):
            self.opened.append(url)
            self.page = pages.get(url, "")

    monkeypatch.setattr(common_browser, "safe_get", lambda d, url: (d.get(url), url in pages)[1])
    monkeypatch.setattr(profile_agent, "_SETTLE_S", 0)
    monkeypatch.setattr(profile_agent.time, "sleep", lambda s: None)
    return Wizard("")


def test_a_board_spread_over_form_pages_is_read_page_by_page(monkeypatch):
    """Hirist's My Profile lists roles and projects; the About text and the skills used sit on its
    registration steps, so a verifier that read one page called a saved summary NOT on the page."""
    from dataclasses import replace

    pages = {"https://b/myprofile": "Soujanya Gupta Professional Details Software Engineer Ethara AI",
             "https://b/registration/addAdditionalDetails": "About I build agent-evaluation systems for frontier models.",
             "https://b/registration/addWorkExperience": "Skills Used Python LangChain"}
    board = replace(BOARD, profile_url="https://b/myprofile",
                    profile_pages=("https://b/registration/addWorkExperience",
                                   "https://b/registration/addAdditionalDetails",
                                   "https://b/registration/gone"))
    driver = _wizard(monkeypatch, pages)
    text = profile_agent._read_profile(driver, board)
    assert driver.opened == ["https://b/myprofile", "https://b/registration/addWorkExperience",
                             "https://b/registration/addAdditionalDetails", "https://b/registration/gone"]
    assert profile_agent.verify("I build agent-evaluation systems for frontier models.", text, "About") == (True, [])
    assert profile_agent.verify("Python, LangChain", text, "Skills Used") == (True, [])
    assert "Software Engineer Ethara AI" in text, "a form page that cannot be opened does not void the rest"

    nothing = _wizard(monkeypatch, {"https://b/registration/addAdditionalDetails": "About all of it"})
    assert profile_agent._read_profile(nothing, board) == "", "without the profile page itself there is no read"


def test_a_sentence_written_around_the_value_is_checked_by_its_quoted_part():
    """The Hirist agent reported `after` as "After reload, My Profile shows '...'" for every section;
    the sentence is on no page, so eleven saved sections were recorded as NOT on it."""
    page = ("Professional Details Software Engineer Ethara AI (formerly Green Rider Technology) Mar 2024 to Present "
            "Educational Details B Tech / BE (Full Time) Medi-Caps University, Indore 2020 - 2024 "
            "Skills Used Python LangChain")
    told = "After reload, My Profile shows 'B Tech / BE (Full Time) — Medi-Caps University, Indore — 2020 - 2024'"
    assert profile_agent.verify(told, page)[0] is False
    assert profile_agent.confirm(Section(name="Education", action="already_ok", evidence=told), page)[0] is False
    assert profile_agent._quoted("Hirist's rows couldn't hold it; she said \"fine\" and 'ok go'") == "fine, ok go"
    projects = Section(name="AI Projects", action="already_ok",
                       evidence="My Profile lists all three projects ending 'Role: Developer.' and 'Open project'")
    assert profile_agent.confirm(projects, page + " EvalAgentFlow ... Role: Developer. Python Open project")[0] is False

    skills = Section(name="Key skills (Skills Used)", action="already_ok",
                     after="Skills Used chips on registration/addWorkExperience: Python, LangChain, RAG",
                     evidence="Python, LangChain, RAG")
    assert profile_agent.confirm(skills, page)[0] is False, "shorter evidence cannot replace the saved value"
    assert profile_agent.confirm(Section(name="Resume", action="updated"), page) == (None, [])


def test_the_page_the_verdict_rests_on_is_kept_in_the_run_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(common_browser, "safe_get", lambda d, url: True)
    monkeypatch.setattr(profile_agent, "_SETTLE_S", 0)
    monkeypatch.setattr(profile_agent.time, "sleep", lambda s: None)
    page = "Resume headline AI Engineer | LLM Evaluation | LangChain | Python Key skills LangChain FastAPI AWS Bedrock"
    result = profile_agent.check(FakeDriver(page), BOARD, Settings(), _report(), None, tmp_path)
    assert result.saved and (tmp_path / "page-after.txt").read_text() == page


def test_long_about_is_not_cut_to_a_1200_character_verification_window():
    # Unique phrases: repeating the same sentence could also pass with only the
    # first 1,200 characters present, hiding the original regression.
    about = ' '.join('word%d' % number for number in range(420))
    assert len(about) > 2200
    page = 'About ' + about + ' Experience Example Company'
    assert profile_agent.verify(about, page, 'About') == (True, [])
    assert profile_agent.verify(about, page[:1200], 'About')[0] is False


def test_naukri_edit_icons_do_not_break_correct_it_skill_rows():
    expected = 'React - 2026 3 Years 0 Month | Docker - 2026 2 Years 6 Months | Python - 2026 1 Year 0 Month'
    page = 'IT skills Skills Version Last used Experience ' + expected.replace(' | ', ' editOneTheme ') + ' editOneTheme Projects'
    assert profile_agent.verify(expected, page, 'IT skills') == (True, [])
    assert profile_agent.verify(expected.replace('3 Years', '7 Years'), page, 'IT skills')[0] is False


def test_employment_and_experience_names_match_without_duplicate_tasks():
    assert profile_agent._same_section('Employment: Example Co — job profile / description',
                                       'Experience: Example Co - job profile / description')
    assert profile_agent._locate('Experience: Example Co - job profile / description') == ('Example Co', profile_agent._LEAD_CHARS)
    assert not profile_agent._same_section('Employment: Example Co — skills used', 'Experience: Example Co - dates')


def test_unsupported_fields_and_missing_required_facts_are_not_repaired():
    from sites_bot.platforms import HIRIST, INSTAHYRE
    assert profile_agent.unsupported_section(INSTAHYRE, 'Basic info: Expected CTC')
    assert profile_agent.unsupported_section(INSTAHYRE, 'Work experience: Engineer, Example Co (2024 - Present)')
    assert profile_agent.unsupported_section(HIRIST, 'Employment: Example Co — Skills used')
    assert not profile_agent.unsupported_section(INSTAHYRE, 'Basic info: Total experience')
    assert not profile_agent.unsupported_section(HIRIST, 'Employment: Example Co')
    result = profile_agent.ProfileCheck(False, '', sections=[
        profile_agent.Section('Expected salary', 'unsupported', note='No editor exists'),
        profile_agent.Section('Certification', 'needs_input', note='Course dates are missing'),
        profile_agent.Section('About', 'updated', after='A saved summary', on_page=True),
    ])
    assert result.needs_repair == []
    saved, why = profile_agent._verdict(result)
    assert not saved and 'needs your input' in why
    assert 'Certification' in why


def test_facts_the_board_wants_but_the_file_lacks_are_reported_not_failed():
    """Naukri wanted a salary breakdown and project dates that profile.yaml does not hold; the agent
    asked instead of inventing them. The profile is intact and a retry would ask the same, so the
    pipeline must not mark the stage FAILED and retry it every day: the verdict names the facts."""
    Section, ProfileCheck, verdict = profile_agent.Section, profile_agent.ProfileCheck, profile_agent._verdict
    asked = [Section('Employment: Ethara AI', 'needs_input', note='needs salary breakdown'),
             Section('Project: EvalAgentFlow', 'needs_input', note='needs client and start date')]
    untouched = ProfileCheck(False, '', sections=asked + [Section('Key skills', 'already_ok')])
    assert verdict(untouched) == (
        False, 'needs your input: Employment: Ethara AI, Project: EvalAgentFlow')

    confirmed = ProfileCheck(False, '', sections=asked[:1] + [
        Section('About', 'updated', after='A saved summary', on_page=True)])
    assert verdict(confirmed) == (False, 'needs your input: Employment: Ethara AI')

    # A section the agent tried and could not save is still a failure, whatever else it asked for.
    broken = ProfileCheck(False, '', sections=asked[:1] + [Section('About', 'failed')])
    assert verdict(broken) == (False, 'not done: About')
    unseen = ProfileCheck(False, '', sections=asked[:1] + [
        Section('About', 'updated', after='A saved summary', on_page=False)])
    assert verdict(unseen)[0] is False


def test_linkedin_reads_only_own_profile_detail_links(monkeypatch):
    from sites_bot.board import Board
    board = Board('linkedin', 'LinkedIn', 'https://www.linkedin.com/in/me/', (), '', '', '', '', '',
                  profile_url='https://www.linkedin.com/in/me/')
    class Driver:
        current_url = 'https://www.linkedin.com/in/example-person/'
        def execute_script(self, script):
            return ['https://www.linkedin.com/in/example-person/details/skills/',
                    'https://www.linkedin.com/in/example-person/details/experience/',
                    'https://www.linkedin.com:8443/in/example-person/details/skills/',
                    'https://evil.example/in/example-person/details/skills/',
                    'https://www.linkedin.com/in/someone-else/details/skills/',
                    'https://www.linkedin.com/in/example-person/details/experience/edit/']
    calls = []
    def read(driver, url):
        calls.append(url)
        return 'Saved profile text'
    monkeypatch.setattr(profile_agent, '_read_page', read)
    profile_agent._read_profile(Driver(), board)
    assert calls == [board.profile_url, 'https://www.linkedin.com/in/example-person/details/skills/',
                     'https://www.linkedin.com/in/example-person/details/experience/',
                     'https://www.linkedin.com/in/example-person/details/projects/',
                     'https://www.linkedin.com/in/example-person/details/certifications/',
                     'https://www.linkedin.com/in/example-person/details/education/', board.profile_url]


def test_repair_matches_the_exact_employment_field_before_a_general_label():
    first = profile_agent.ProfileCheck(False, '', sections=[
        Section('Employment: Example Co - skills used', 'updated', after='Python'),
    ])
    repaired = profile_agent.ProfileCheck(False, '', sections=[
        Section('Experience: Example Co', 'updated', after='General job details'),
        Section('Experience: Example Co — skills used', 'already_ok', after='Python', on_page=True),
    ])
    merged = profile_agent._merge(first, repaired)
    assert merged.sections[0].after == 'Python' and merged.sections[0].on_page is True


def test_a_value_shown_under_the_boards_own_label_still_counts_when_it_is_specific_enough():
    """Hirist names the section "Resume Attached" in its status card and shows the file under
    "Attach Resume" on a form page; the window after the heading never has the file name."""
    page = ("Profile Status 70% Personal Details Resume Attached Follow Keywords Profile Picture " + "x" * 1300
            + " Attach Resume* soujanya-gupta.pdf (Uploaded On: 27-10-2026 17:02:12) Upload new resume")
    assert profile_agent.verify("soujanya-gupta.pdf (Uploaded On: 27-10-2026 17:02:12)", page, "Resume Attached") \
        == (True, [])
    assert profile_agent.verify("other-file.pdf (Uploaded On: 01-01-2026 09:00:00)", page, "Resume Attached")[0] is False
    # A lone short value keeps to its own section: "Python" in the headline is not a key skill.
    skills = "Resume headline Python " + "x" * 1300 + " Key skills LangChain FastAPI Education"
    assert profile_agent.verify("Python", skills, "Key skills")[0] is False


def test_linkedin_detail_pages_are_read_even_when_the_overview_shows_no_link_to_them(monkeypatch):
    """The overview drew no Experience card at all, so every changed position looked missing."""
    from sites_bot.board import Board
    board = Board('linkedin', 'LinkedIn', 'https://www.linkedin.com/in/me/', (), '', '', '', '', '',
                  profile_url='https://www.linkedin.com/in/me/')

    class Driver:
        current_url = 'https://www.linkedin.com/in/example-person/'

    calls = []

    def read(driver, url):
        calls.append(url)
        return 'Saved profile text'
    monkeypatch.setattr(profile_agent, '_read_page', read)
    profile_agent._read_profile(Driver(), board)
    assert calls == [board.profile_url, 'https://www.linkedin.com/in/example-person/details/skills/',
                     'https://www.linkedin.com/in/example-person/details/experience/',
                     'https://www.linkedin.com/in/example-person/details/projects/',
                     'https://www.linkedin.com/in/example-person/details/certifications/',
                     'https://www.linkedin.com/in/example-person/details/education/', board.profile_url]

    class Elsewhere(Driver):
        current_url = 'https://www.linkedin.com/feed/'
    calls.clear()
    profile_agent._read_profile(Elsewhere(), board)
    assert calls == [board.profile_url], "no own profile, no detail pages to guess at"


def test_linkedin_projects_are_verified_on_their_detail_page(monkeypatch):
    from sites_bot.board import Board
    board = Board('linkedin', 'LinkedIn', 'https://www.linkedin.com/in/me/', (), '', '', '', '', '',
                  profile_url='https://www.linkedin.com/in/me/')
    class Driver:
        current_url = 'https://www.linkedin.com/in/example-person/'

    description = 'A local career workspace with specialist agents and a study plan.'
    def read(driver, url):
        if url.endswith('details/projects/'):
            return 'Projects Morrow ' + description
        if url.endswith('details/certifications/'):
            return 'Licenses & certifications AWS Academy Cloud Architecting'
        if url.endswith('details/education/'):
            return 'Education B.Tech Computer Science Example University'
        return 'Profile Headline'
    monkeypatch.setattr(profile_agent, '_read_page', read)
    page = profile_agent._read_profile(Driver(), board)
    assert profile_agent.verify(description, page, *profile_agent._locate('Project: Morrow'))[0] is True
    assert profile_agent.verify('AWS Academy Cloud Architecting', page)[0] is True
    assert profile_agent.verify('B.Tech Computer Science Example University', page)[0] is True
    assert profile_agent.verify('A completely different trading platform with automated market analysis.',
                                page, *profile_agent._locate('Project: Morrow'))[0] is False


def test_cutshort_reads_own_talent_card_and_survey_not_only_dashboard(monkeypatch):
    from cutshort_bot.board import BOARD as cutshort
    card_id = '1234567890abcdef12345678'
    edit = 'https://cutshort.io/profile/edit-signal/' + card_id
    survey = 'https://cutshort.io/profile/matches/c/' + card_id + '?view=survey'
    pages = {cutshort.profile_url: 'Your talent card ' + edit + ' Edit talent card Skills Python 12 More',
             cutshort.profile_pages[0]: 'Headline AI Engineer',
             edit: 'Skills Python LangChain FastAPI Resume onboarding.pdf',
             survey: 'Your achievements I build reliable AI applications.'}
    driver = _wizard(monkeypatch, pages)
    page = profile_agent._read_profile(driver, cutshort)
    assert driver.opened == [cutshort.profile_url, cutshort.profile_pages[0], edit, survey, cutshort.profile_url]
    assert profile_agent.verify('Python, LangChain, FastAPI', page, 'Skills') == (True, [])
    assert profile_agent.verify('I build reliable AI applications.', page)[0] is True
    assert profile_agent.verify('An unsaved summary.', page)[0] is False


def test_cutshort_does_not_guess_a_talent_card_or_follow_another_host(monkeypatch):
    from cutshort_bot.board import BOARD as cutshort
    card = 'https://cutshort.io/profile/edit-signal/'
    for text in ('https://evil.example/profile/edit-signal/1234567890abcdef12345678',
                 card + '1234567890abcdef12345678 ' + card + '2234567890abcdef12345678'):
        driver = _wizard(monkeypatch, {cutshort.profile_url: text, cutshort.profile_pages[0]: 'Headline Saved'})
        profile_agent._read_profile(driver, cutshort)
        assert driver.opened == [cutshort.profile_url, cutshort.profile_pages[0], cutshort.profile_url]


def test_wellfound_reads_preferences_and_resume_and_returns_to_overview(monkeypatch):
    from wellfound_bot.board import BOARD as wellfound
    pages = {wellfound.profile_url: 'About Saved bio',
             'https://wellfound.com/profile/edit/preferences': 'Desired salary INR 2000000',
             'https://wellfound.com/profile/edit/resume': 'Resume onboarding.pdf'}
    driver = _wizard(monkeypatch, pages)
    page = profile_agent._read_profile(driver, wellfound)
    assert driver.opened == [wellfound.profile_url, *wellfound.profile_pages, wellfound.profile_url]
    assert 'Desired salary INR 2000000' in page and 'Resume onboarding.pdf' in page


def test_absent_board_fields_are_unsupported_but_real_unknown_fields_still_block(monkeypatch, tmp_path):
    from wellfound_bot.board import BOARD as wellfound
    monkeypatch.setattr(profile_agent, '_read_profile', lambda *args: 'About Saved bio')
    monkeypatch.setattr(profile_agent, 'screenshot', lambda *args: None)
    monkeypatch.setattr(profile_agent, '_viewport', lambda *args: None)
    report = {'sections': [dict(name='About', action='updated', after='Saved bio'),
                           dict(name='Project: Example', action='needs_input'),
                           dict(name='Current salary', action='needs_input'),
                           dict(name='Social Profiles: Twitter', action='needs_input', note='No account supplied')]}
    checked = profile_agent.check(object(), wellfound, Settings(), report, None, tmp_path)
    assert checked.sections[1].action == checked.sections[2].action == 'unsupported'
    assert checked.coverage['total'] == 2
    assert not checked.saved and checked.needs_input[0].name == 'Social Profiles: Twitter'


def test_updated_supported_targets_do_not_inherit_stale_missing_input_holds():
    assert not profile_agent._same_blocked_target('Description not supported', 'Example company')
    assert profile_agent._same_blocked_target('Example company', 'Example company')
    assert profile_agent._same_blocked_target('A long unchanged target...', 'A long unchanged target with more words')
    assert not profile_agent._same_blocked_target('', 'A newly supplied target')
    assert profile_agent._same_section('About / summary', 'Profile summary')


def test_yes_no_values_require_their_own_question_and_selected_answer():
    section = Section('Additional information: Have you handled a team?', 'already_ok', after='No')
    assert profile_agent.confirm(section, 'Are you willing to relocate? No')[0] is None
    assert profile_agent.confirm(section, 'Have you handled a team? Yes Are you willing to relocate? No')[0] is False
    assert profile_agent.confirm(section, 'Have you handled a team? No Are you willing to relocate? Yes')[0] is True
    # Both choices are visible, but their selected state was unavailable.
    assert profile_agent.confirm(section, 'Have you handled a team? Yes No')[0] is None
    assert profile_agent.confirm(section, 'Have you handled a team? No Yes')[0] is None


def test_cutshort_supported_company_chip_is_verified_but_unsourced_experience_is_not(monkeypatch, tmp_path):
    from common.models import Profile
    from cutshort_bot.board import BOARD as cutshort
    monkeypatch.setattr(profile_agent, '_read_profile', lambda *args: 'Your current company Example AI Past companies Old Co Full time experience only, excluding internships 2.5 years')
    monkeypatch.setattr(profile_agent, 'screenshot', lambda *args: None)
    monkeypatch.setattr(profile_agent, '_viewport', lambda *args: None)
    report = {'sections': [dict(name='Employment: Example AI', action='unsupported', after='Example AI'),
                           dict(name='Full time experience only, excluding internships', action='already_ok', after='2.5 years'),
                           dict(name='Job-search status', action='needs_input', after='Actively interviewing'),
                           dict(name='Desired job titles', action='needs_input')]}
    edits = [dict(name='Employment: Example AI', action='update', target='Example AI')]
    result = profile_agent.check(object(), cutshort, Settings(), report, None, tmp_path, edits,
                                 profile=Profile(total_experience_years=2.9))
    assert result.sections[0].action == 'already_ok' and result.sections[0].on_page is True
    assert result.sections[1].action == 'needs_input' and result.sections[1].on_page is None
    assert result.sections[2].action == 'excluded'
    assert result.sections[3].action == 'unsupported'
    assert not result.saved


def test_cutshort_experience_aliases_cannot_verify_old_values_without_supplied_facts(monkeypatch, tmp_path):
    from common.models import Profile
    from cutshort_bot.board import BOARD as cutshort
    from sites_bot import profile_contract
    page = 'Full time experience only, excluding internships 2.5 years Internship experience 3 months'
    monkeypatch.setattr(profile_agent, '_read_profile', lambda *args: page)
    monkeypatch.setattr(profile_agent, 'screenshot', lambda *args: None)
    monkeypatch.setattr(profile_agent, '_viewport', lambda *args: None)
    report = {'sections': [dict(name='Work experience: Full time experience only, excluding internships', action='already_ok', after='2.5 years'),
                           dict(name='Work experience: Internship experience', action='already_ok', after='3 months')]}
    profile = Profile(total_experience_years=2.9)
    result = profile_agent.check(object(), cutshort, Settings(), report, None, tmp_path,
                                 profile_contract.fact_edits(profile, 'cutshort'), profile=profile)
    assert all(s.action == 'needs_input' and s.on_page is None for s in result.sections[:2])
    assert not result.coverage['complete']


def test_successful_empty_dom_read_does_not_restore_hidden_values_from_body_text():
    class HiddenPage(FakeDriver):
        def execute_script(self, script):
            return ''
    assert profile_agent.page_text(HiddenPage('Hidden old summary and salary 16 LPA')) == ''


def test_naukri_it_skill_rows_as_the_agent_describes_them():
    """The agent reported "Python, 3 years 0 months, last used 2026"; Naukri shows the row as
    "Python - 2026 3 Years 0 Month", so every kept IT skill came back as not on the page."""
    page = ('IT skills Skills Version Last used Experience Agent Benchmarking - 2026 2 Years 6 Months editOneTheme '
            'Langchain - 2026 2 Years 8 Months editOneTheme Python - 2026 3 Years 0 Month editOneTheme Projects')
    assert profile_agent.verify('Python, 3 years 0 months, last used 2026', page, 'IT skills') == (True, [])
    assert profile_agent.verify('LangChain, 2 years 8 months, last used 2026', page, 'IT skills') == (True, [])
    assert profile_agent.verify('Agent Benchmarking, last used 2026, 2 Years 6 Months', page, 'IT skills') == (True, [])
    assert profile_agent.verify('Python, 2 years 0 months, last used 2026', page, 'IT skills') == (False, ['2 years 0 months'])
    assert profile_agent.verify('Docker, 2 years 8 months, last used 2026', page, 'IT skills') == (False, ['Docker'])


def test_a_semicolon_list_is_checked_item_by_item_across_the_page():
    """Basic details have no heading of their own on Naukri and the phone number sits between the
    salary and the notice period, so the one-phrase comparison never found them."""
    page = ('Gurugram, INDIA 2 Years 11 Months ₹ 16,00,000 9999999999 verifiedOneTheme a@b.c '
            '15 Days or less notice period Quick links')
    assert profile_agent.verify('Gurugram, INDIA; 2 Years 11 Months; ₹ 16,00,000; 15 Days or less notice period',
                                page, 'Basic details: current location, total experience') == (True, [])
    assert profile_agent.verify('Gurugram, INDIA; 2 Years 11 Months; 30 Days notice period', page,
                                'Basic details')[1] == ['30 Days notice period']


def test_an_entry_name_followed_by_its_dates_matches_across_the_boards_own_labels():
    page = ('Projects Add project llm-eval-harness editOneTheme Self (Offsite) Sep 2026 to Sep 2026 ( Full Time ) '
            'Built a CLI prototype. Morrow editOneTheme Self (Offsite) Aug 2026 to Oct 2026 ( Full Time ) Built a workspace.')
    assert profile_agent.verify('llm-eval-harness Sep 2026 to Sep 2026; Morrow Aug 2026 to Oct 2026', page,
                                'Projects (6) and project dates') == (True, [])
    assert profile_agent.verify('llm-eval-harness Sep 2026 to Sep 2026; Morrow Aug 2026 to Nov 2026', page,
                                'Projects (6) and project dates') == (False, ['Morrow Aug 2026 to Nov 2026'])


def test_a_jobs_skills_count_after_a_long_job_profile_and_under_the_boards_own_label():
    """The agent wrote "Skills used: Python" while Naukri lists them as "Top 5 key skills: Python" some
    1,800 characters after the company name, past the old 1,200-character window."""
    page = ('Employment Add employment Software Engineer editOneTheme Ethara AI Full-time Mar 2024 to Present '
            '(2 years 9 months) ' + 'word ' * 400
            + 'Top 5 key skills: Python,LLM Evaluation,LangChain Full Stack Developer editOneTheme Robotronix')
    heading, lead = profile_agent._locate('Employment: Software Engineer, Ethara AI')
    assert (heading, lead) == ('Software Engineer, Ethara AI', profile_agent._LEAD_CHARS)
    assert profile_agent.verify('Software Engineer, Ethara AI, Full-time, Mar 2024 to Present; '
                                'Skills used: Python,LLM Evaluation,LangChain', page, 'Ethara AI', lead) == (True, [])
    assert profile_agent.verify('Software Engineer, Ethara AI, Full-time, Mar 2024 to Present; Skills used: Python,Go',
                                page, 'Ethara AI', lead) == (False, ['Go'])


def test_a_skipped_edit_that_resembles_two_reported_sections_is_no_conflict():
    """The plan skipped "Resume" (no file was given); the agent reported "Resume headline" and a merged
    "Resume / Diversity / Class X-XII" row. The name matched both and the whole run was sent back
    as "needs review: Ambiguous section match: Resume" although nothing was in conflict."""
    sections = [Section('Resume headline', 'already_ok', after='Software Engineer | LangChain'),
                Section('Resume / Diversity / Class X-XII', 'needs_input', note='No resume file was given')]
    result = profile_agent.ProfileCheck(False, '', sections=list(sections))
    profile_agent.add_planned(result, [{'name': 'Resume', 'action': 'skip', 'current': 'a.pdf', 'target': '',
                                        'why': 'No resume file was given'}], 'Resume headline Software Engineer')
    assert result.issues == [] and [s.name for s in result.sections] == [s.name for s in sections]
    update = profile_agent.ProfileCheck(False, '', sections=list(sections))
    profile_agent.add_planned(update, [{'name': 'Resume', 'action': 'update', 'current': '', 'target': 'new.pdf',
                                        'why': ''}], 'Resume headline Software Engineer')
    assert update.issues == ['Ambiguous section match: Resume']


def test_a_profile_confirmed_except_for_facts_only_the_user_can_give_is_not_a_failure():
    """Naukri asks for a reservation category and two IT skills that do not fit its table; the facts
    file has none of that. The stage failed every day for it, although every other section was on the page."""
    ProfileCheck = profile_agent.ProfileCheck
    waiting = ProfileCheck(False, '', sections=[
        Section('Key skills', 'already_ok', after='Python, Go', on_page=True),
        Section('Personal details', 'needs_input', note='The facts do not give a category'),
        Section('Expected salary', 'unsupported', note='No editor exists'),
    ])
    assert waiting.waiting_on_facts
    assert profile_agent._verdict(waiting)[1].startswith('needs your input')
    unconfirmed = ProfileCheck(False, '', sections=[
        Section('Key skills', 'already_ok', after='Python, Go', on_page=False, missing=['Go']),
        Section('Personal details', 'needs_input', note='The facts do not give a category'),
    ])
    assert not unconfirmed.waiting_on_facts
    failed = ProfileCheck(False, '', sections=[
        Section('Key skills', 'failed', after='Python, Go', note='the box is full'),
        Section('Personal details', 'needs_input'),
    ])
    assert not failed.waiting_on_facts
    nothing_asked = ProfileCheck(False, '', sections=[Section('Key skills', 'already_ok', after='Python', on_page=True)])
    assert not nothing_asked.waiting_on_facts
    unread = ProfileCheck(False, '', page_read=False, sections=[Section('Personal details', 'needs_input')])
    assert not unread.waiting_on_facts


def test_a_board_aside_in_brackets_and_a_salary_in_lakhs_match_the_boards_own_rendering():
    page = ("Software Engineer editOneTheme Ethara AI Full-time Mar 2024 to Present (2 years 9 months) "
            "Gurugram, INDIA 2 Years 11 Months ₹ 16,00,000 9993350887 15 Days or less notice period")
    assert profile_agent._compare("Software Engineer, Ethara AI, Mar 2024 - Present (current)", page) == (True, [])
    assert profile_agent._compare("Gurugram; 2.9 years; 16 LPA; 15 days", page) == (True, [])
    assert profile_agent._compare("Gurugram; 2.9 years; 18 LPA; 15 days", page) == (False, ["18 LPA"])
    assert profile_agent._indian(1650000) == "16,50,000"


def test_an_internship_the_agent_names_as_intern_matches_the_boards_role_and_type():
    page = ("Full Stack Developer editOneTheme Robotronix Engineering Tech Internship Feb 2021 to Apr 2021 (3 months) "
            "Education Add education")
    assert profile_agent._compare("Full-Stack Developer Intern, Robotronix Engineering Tech, Feb 2021 - Apr 2021", page) == (True, [])
    assert profile_agent._compare("Backend Developer Intern, Robotronix Engineering Tech, Feb 2021 - Apr 2021", page) == (
        False, ["Backend Developer Intern"])


def test_a_skill_the_board_had_no_room_for_waits_for_the_user_instead_of_failing_the_run(monkeypatch, tmp_path):
    """The agent wrote the skill that did not fit ("CI/CD") where the field's value belongs, with the
    note explaining the full box; the verifier looked CI/CD up on the page and failed the run for it."""
    monkeypatch.setattr(common_browser, "safe_get", lambda d, url: True)
    monkeypatch.setattr(profile_agent, "_SETTLE_S", 0)
    monkeypatch.setattr(profile_agent.time, "sleep", lambda s: None)
    page = "Resume headline AI Engineer | LLM Evaluation Key skills Python LangChain FastAPI AWS Bedrock"
    report = {"status": "needs_input", "sections": [
        {"name": "Resume headline", "action": "already_ok", "after": "AI Engineer | LLM Evaluation"},
        {"name": "Key skills", "action": "already_ok", "after": "CI/CD",
         "note": "Planned skill CI/CD did not fit: the box is full (the input's maxlength dropped to 2 characters)."},
        {"name": "Personal details", "action": "needs_input", "note": "The facts do not give a category."},
    ]}
    result = profile_agent.check(FakeDriver(page), BOARD, Settings(), report, None, tmp_path)
    skills = next(s for s in result.sections if s.name == "Key skills")
    assert skills.action == profile_agent.NEEDS_INPUT
    assert not result.unverified and result.waiting_on_facts
    # The same words as the field's real value are still looked up on the page.
    report["sections"][1] = {"name": "Key skills", "action": "already_ok", "after": "Python, CI/CD",
                             "note": "Both chips are on the page."}
    result = profile_agent.check(FakeDriver(page), BOARD, Settings(), report, None, tmp_path)
    skills = next(s for s in result.sections if s.name == "Key skills")
    assert skills.action == profile_agent.ALREADY_OK and skills.missing == ["CI/CD"]


def test_a_partial_report_with_nothing_failed_is_judged_by_the_reloaded_page(monkeypatch, tmp_path):
    """The skill tells the agent to report `partial` whenever a field is outstanding; the run treated
    that word as a stop and failed a profile the page confirmed, with only user facts outstanding."""
    page = "Resume headline AI Engineer | LLM Evaluation | LangChain | Python Personal details Add Category"
    report = {"status": "partial", "why": "The category is not in the facts.", "sections": [
        {"name": "Resume headline", "action": "already_ok", "after": "AI Engineer | LLM Evaluation | LangChain | Python"},
        {"name": "Personal details", "action": "needs_input", "note": "The facts do not give a category."},
    ]}
    saved, notes = _run(monkeypatch, tmp_path, page, report)
    assert saved
    saved, notes = _run(monkeypatch, tmp_path, page.replace("| LangChain | Python", ""), report)
    assert not saved
    report["status"] = "failed"
    saved, notes = _run(monkeypatch, tmp_path, page, report)
    assert not saved


def test_a_keep_edits_planner_paraphrase_does_not_override_what_the_agent_read_back(tmp_path):
    """The planner wrote "DOB 05 Apr 2003" and "Languages English Expert R/W/S"; the agent read
    "Date of birth 05 Apr 2003" and "English Expert" off the page. The planner's words were looked up."""
    page = ("Personal details editOneTheme Personal male, Single / unmarried, Date of birth 05 Apr 2003 Category Add Category "
            "Work permit India Address Aravali Prishar, Indore Languages Proficiency Read Write Speak English Expert Hindi Expert")
    result = profile_agent.ProfileCheck(False, "", sections=[
        Section("Personal details", "already_ok", after="male, Single / unmarried; 05 Apr 2003; India; English Expert; Hindi Expert")])
    edits = [{"name": "Personal details", "action": "keep", "target": "",
              "current": "Male, Single / unmarried, DOB 05 Apr 2003, Work permit India; Languages English Expert R/W/S, Hindi Expert R/W/S"}]
    profile_agent.add_planned(result, edits, page)
    section = result.sections[0]
    assert section.target == ""
    assert profile_agent.confirm(section, page) == (True, [])
    # Without the agent's own reading, a told-apart field name still matches the board's label.
    assert profile_agent._compare("DOB 05 Apr 2003; Hindi Expert R/W/S", page) == (True, [])
    assert profile_agent._unlabelled("Preferred roles Machine Learning Engineer") == ["Machine Learning Engineer"]
    assert profile_agent._unlabelled("Senior Software Engineer") == []
    assert "Software Engineer" not in profile_agent._forms("Senior Software Engineer")


def test_an_update_the_board_had_no_room_for_waits_for_the_user_even_when_after_lists_the_chips(tmp_path):
    """The agent now reports the full chip list in `after`, as asked; the planned "CI/CD" target
    replaced it and was looked up on the page, so the full box failed the run again."""
    page = "Key skills Python LangChain FastAPI AWS Bedrock Education Add education"
    result = profile_agent.ProfileCheck(False, "", sections=[
        Section("Key skills", "already_ok", after="Python, LangChain, FastAPI, AWS Bedrock",
                note="CI/CD did not fit: the box is full and every chip is a planned skill.")])
    profile_agent.add_planned(result, [{"name": "Key skills", "action": "update", "target": "CI/CD", "current": "Python"}], page)
    section = result.sections[0]
    assert section.action == profile_agent.NEEDS_INPUT and section.target == "CI/CD"
    assert result.waiting_on_facts
    result = profile_agent.ProfileCheck(False, "", sections=[
        Section("Key skills", "already_ok", after="Python, LangChain, FastAPI, AWS Bedrock", note="Added it.")])
    profile_agent.add_planned(result, [{"name": "Key skills", "action": "update", "target": "CI/CD", "current": "Python"}], page)
    assert result.sections[0].action == profile_agent.ALREADY_OK and result.sections[0].target == "CI/CD"


def test_a_planned_skip_that_leaves_a_field_alone_asks_nothing_of_the_user(tmp_path):
    """No resume file was supplied, so the plan skipped the upload; the skip counted as a fact the user
    owed and kept every run on "needs your input: Resume"."""
    result = profile_agent.ProfileCheck(False, "", sections=[
        Section("Resume", "skipped", after="Soujanya_Gupta_Resume.pdf", note="No resume file was given.")])
    profile_agent.add_planned(result, [
        {"name": "Resume", "action": "skip", "target": "", "current": "Soujanya_Gupta_Resume.pdf",
         "why": "No resume file was given, so the upload must not be touched"},
        {"name": "Current salary", "action": "skip", "target": "", "current": "",
         "why": "needs input: profile.yaml has no current_ctc_lpa"},
    ], "Resume Soujanya_Gupta_Resume.pdf")
    assert [s.action for s in result.sections] == [profile_agent.EXCLUDED, profile_agent.NEEDS_INPUT]
    assert result.required[0].name == "Current salary"


def test_a_still_blocked_edit_does_not_wrap_last_runs_reason_once_more():
    first = profile_agent._blocked_why(['the table is full at 10 entries'])
    assert first == 'needs input (facts unchanged; do not reopen this form): the table is full at 10 entries'
    again = profile_agent._blocked_why([first, first])
    assert again == first
    third = profile_agent._blocked_why([again, 'the box is full'])
    assert third == first + '; the box is full'


def test_a_boards_own_name_with_a_dash_and_ampersand_is_a_list_item_not_prose():
    value = ('IT Services & Consulting, Engineering - Software & QA, Software Development, '
             'Full Stack Developer, Gurgaon/Gurugram, Delhi / NCR')
    assert profile_agent._items(value) == ['IT Services & Consulting', 'Engineering - Software & QA',
                                           'Software Development', 'Full Stack Developer',
                                           'Gurgaon/Gurugram', 'Delhi / NCR']
    page = ('Career profile IT Services & Consulting Engineering - Software & QA Software Development '
            'Full Stack Developer Gurgaon/Gurugram Delhi / NCR')
    assert profile_agent.verify(value, page, 'Career profile') == (True, [])
    assert profile_agent._items('I build evaluation harnesses, with a focus on retrieval quality') == []


def test_a_list_of_entries_each_described_on_the_page_is_not_cut_off_by_the_window():
    names = ['llm-eval-harness', 'Morrow', 'agentic-rag-benchmark', 'inference-latency-profiler',
             'Cohart Study Guide', 'RideMate']
    page = 'Quick links Employment Projects Personal details ' + 'x' * 3000 + ' Projects '
    page += ' '.join('%s Self (Offsite) Sep 2026 to Sep 2026 %s' % (name, 'd' * 220) for name in names)
    assert profile_agent.verify(', '.join(names), page, 'Projects') == (True, [])


def test_a_planned_edit_named_parent_and_child_belongs_to_the_child_section():
    result = profile_agent.ProfileCheck(saved=False, why="", sections=[
        profile_agent.Section(name='Personal details', action=profile_agent.NEEDS_INPUT),
        profile_agent.Section(name='Languages', action=profile_agent.ALREADY_OK, on_page=True,
                              target='English Expert, Hindi Expert', after='English Expert, Hindi Expert'),
    ])
    edits = [{'name': 'Personal details: Languages', 'action': 'keep',
              'target': 'English Expert, Hindi Expert', 'current': 'Languages English Expert'}]
    profile_agent.add_planned(result, edits, 'Languages Proficiency English Expert Hindi Expert')
    assert result.issues == []
    assert [s.name for s in result.sections] == ['Personal details', 'Languages']


def test_a_section_named_only_by_the_add_button_under_its_entries_is_still_checked():
    page = ('B Tech / BE (Full Time) Medi-Caps University, Indore 2020 - 2024 Add Education Details '
            'Certification Details')
    assert profile_agent.verify('B Tech / BE, Full Time, Medi-Caps University, Indore, 2020 - 2024',
                                page, 'Education') == (True, [])


def test_a_bracketed_note_beside_a_name_is_part_of_the_item_not_prose():
    value = 'Software Engineer, Ethara AI (formerly Green Rider Technology), Mar 2024 - Present'
    assert profile_agent._items(value) == ['Software Engineer', 'Ethara AI (formerly Green Rider Technology)',
                                           'Mar 2024 - Present']
    page = ('Experience Software Engineer Ethara AI (formerly Green Rider Technology) Mar 2024 to Present '
            'Full-stack Developer Intern Robotronix Engineering Tech Feb 2021 to Apr 2021')
    assert profile_agent.verify(value, page, 'Experience', profile_agent._LEAD_CHARS) == (True, [])
    assert profile_agent._items('I build evaluation harnesses for retrieval systems (with a focus on recall)') == []


def test_duplicate_entries_and_values_a_board_refuses_wait_for_the_user_instead_of_failing_daily():
    """LinkedIn lists a certificate twice and Hirist will not take a 15-day notice period or 0%
    variable pay. Only the user can settle either, so the stage failed every run for them."""
    ProfileCheck = profile_agent.ProfileCheck
    waiting = ProfileCheck(False, '', sections=[
        Section('Skills', 'already_ok', after='Python, Go', on_page=True),
        Section('Notice period', 'needs_review', after='15 days', note='the board offers 1 month'),
        Section('Twitter', 'needs_input'),
    ], issues=['Duplicate needs review: AWS Academy Cloud Foundations'])
    assert waiting.waiting_on_you
    for blocked in (
        ProfileCheck(False, '', sections=[Section('Notice period', 'needs_review')],
                     issues=['Ambiguous section match: Employment']),
        ProfileCheck(False, '', sections=[Section('Notice period', 'needs_review')],
                     issues=['Factual conflict reported; compare the live profile with profile.yaml']),
        ProfileCheck(False, '', sections=[Section('Skills', 'updated', after='Go', on_page=False),
                                          Section('Twitter', 'needs_input')]),
        ProfileCheck(False, '', sections=[Section('Skills', 'pending', after='Go'),
                                          Section('Twitter', 'needs_input')]),
    ):
        assert not blocked.waiting_on_you
    done = ProfileCheck(False, '', sections=[Section('Skills', 'already_ok', after='Go', on_page=True)])
    assert not done.waiting_on_you


def test_an_upload_the_board_re_stores_under_its_own_name_is_found_on_the_page():
    page = 'Resume Soujanya_Gupta_Resume_Xwcy.pdf Change Headline Software Engineer'
    assert profile_agent.verify('Soujanya_Gupta_Resume.pdf', page, 'Resume') == (True, [])
    assert profile_agent.verify('Cover_Letter.pdf', page, 'Resume')[0] is not True


def test_a_board_that_shows_only_an_update_date_proves_todays_upload_but_not_an_older_one():
    from datetime import date
    today = date.today().strftime('%b %d, %Y').replace(' 0', ' ')
    assert profile_agent._uploaded_today('Resume', 'Resume Last updated: %s Links' % today)
    assert not profile_agent._uploaded_today('Resume', 'Resume Last updated: Jan 2, 2001 Links')
    assert not profile_agent._uploaded_today('Resume', 'Resume Links Last updated: nothing here')


def test_a_city_a_board_still_calls_by_its_former_name_counts():
    page = 'Job Preferences Currently located in Gurgaon Only willing to work in Delhi / NCR, Gurgaon, Indore'
    assert profile_agent.verify('Gurugram, Delhi (NCR), Indore', page, 'Job Preferences') == (True, [])
    assert profile_agent.verify('Chandigarh', page, 'Job Preferences')[0] is not True


def test_a_value_the_report_cut_short_is_matched_without_its_half_word():
    page = 'Skills Software engineering Python FastAPI LiteLLM Docker pytest'
    assert profile_agent.verify('Software engineering, Python, FastAPI, LiteLLM, Lite...', page, 'Skills') == (True, [])
    assert profile_agent.verify('Software engineering, Kubernetes, Lite...', page, 'Skills') == (False, ['Kubernetes'])


def test_a_tick_the_page_draws_as_a_control_counts_by_its_label():
    page = 'Office preference Work remotely In any timezone Within 3-4 hrs of my timezone GMT+05:30 (Asia/Kolkata)'
    value = 'Work remotely: selected; Within 3-4 hrs of my timezone; GMT+05:30 (Asia/Kolkata)'
    assert profile_agent.verify(value, page, 'Office preference') == (True, [])
    assert profile_agent.verify('Six day week: selected', page, 'Office preference')[0] is not True


def test_a_name_and_its_bracketed_note_match_with_the_boards_words_between_them():
    page = ('Education Medi-Caps University Bachelor of Technology (B.Tech), Computer Science '
            'and Engineering 2020 - 2024 Grade: 8.9 CGPA')
    assert profile_agent.verify('Medi-Caps University (2020 - 2024)', page, 'Education') == (True, [])
    assert profile_agent.verify('Medi-Caps University (2015 - 2019)', page, 'Education')[0] is not True


def test_each_part_of_an_abbreviated_quote_has_to_be_on_the_page():
    page = 'About I build evaluation harnesses at Ethara AI across Python and FastAPI. Notice period is 15 days.'
    assert profile_agent.verify('I build evaluation harnesses at Ethara AI ... Notice period is 15 days.',
                                page, 'About') == (True, [])
    assert profile_agent.verify('I build evaluation harnesses at Ethara AI ... Notice period is 2 months.',
                                page, 'About')[0] is not True


def test_a_yes_or_no_answer_counts_only_under_its_own_question():
    page = ('US work authorization Do you or will you require sponsorship for a US employment visa '
            '(e.g. H-1B)? Yes Are you legally authorized to work in the United States? No')
    value = 'Requires sponsorship: Yes; Legally authorized to work in the US: No'
    assert profile_agent.verify(value, page, 'US work authorization') == (True, [])
    wrong = 'Requires sponsorship: No; Legally authorized to work in the US: Yes'
    assert profile_agent.verify(wrong, page, 'US work authorization')[0] is False
    unasked = profile_agent.verify('Holds a security clearance: Yes', page, 'US work authorization')
    assert unasked[0] is None
    both = 'Open to relocation? Yes No'
    assert profile_agent._answered('Open to relocation', 'Yes', both) is None


def test_an_entry_written_as_its_fields_and_then_its_description_is_checked_as_both():
    page = ('Experience ethara-ai Ethara AI Mar 2024 to Present Expanded the WildClawBench fork '
            'into a multi-provider platform Software Engineer')
    value = 'Ethara AI, Mar 2024 - Present; Expanded the WildClawBench fork into a multi-provider platform'
    assert profile_agent.verify(value, page, 'Experience') == (True, [])
    wrong = 'Ethara AI, Mar 2024 - Present; Ran payroll for a team of forty in Berlin every month'
    assert profile_agent.verify(wrong, page, 'Experience')[0] is False


def test_the_agents_own_joining_words_are_not_demanded_of_the_page():
    page = 'What type of job are you interested in? Full-time Employee Also open to the following job types: Contractor'
    assert profile_agent.verify('Full-time Employee; also open to Contractor', page,
                                'What type of job are you interested in?') == (True, [])
    assert profile_agent.verify('Full-time Employee; also open to Internship', page,
                                'What type of job are you interested in?')[0] is not True


def test_an_entry_written_as_one_line_is_checked_field_by_field_against_the_page():
    page = ('Work experience Robotronix Engineering Tech Full-Stack Developer Intern Feb 2021 to '
            'Apr 2021 Shipped Indore Carbonic, a carbon-processing portal, using React.js')
    value = ('Full-Stack Developer Intern, Feb 2021 - Apr 2021, Shipped Indore Carbonic, '
             'a carbon-processing portal, using React.js')
    assert profile_agent.verify(value, page, 'Work experience') == (True, [])
    invented = 'Full-Stack Developer Intern, Feb 2021 - Apr 2021, Ran payroll in Berlin for forty staff'
    assert profile_agent.verify(invented, page, 'Work experience')[0] is not True


def test_a_question_under_a_group_heading_is_answered_by_its_own_answer():
    page = ('US work authorization Do you or will you require sponsorship for a US employment visa '
            '(e.g. H-1B)? Yes Are you legally authorized to work in the United States? No')
    assert profile_agent.verify('No', page, 'US work authorization: legally authorized to work in the US') == (True, [])
    assert profile_agent.verify('Yes', page, 'US work authorization: requires sponsorship') == (True, [])
    assert profile_agent.verify('Yes', page, 'US work authorization: legally authorized to work in the US')[0] is False
