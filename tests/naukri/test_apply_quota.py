"""Naukri's page blames itself; its apply call names the real reason.

A live check on 2026-10-28 recorded
POST /cloudgateway-workflow/workflow-services/apply-workflow/v1/apply
-> 403 {"message": "Daily quota of jobs exceeded", "validationErrors":
        [{"field": "Apply Quota", "customErrorCode": 403009}]}
while the page showed only "There was an error while processing your request".
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from common.models import ApplyStatus
from naukri_bot import apply as apply_module


class _Driver:
    def __init__(self, recorded):
        self.recorded = recorded

    def execute_script(self, script, *args):
        if script is apply_module._WATCH_APPLY_SCRIPT:
            return True
        return self.recorded


def test_the_daily_quota_is_named_and_ends_the_run():
    driver = _Driver({"status": 403, "message": "Daily quota of jobs exceeded", "body": "{}"})

    _, status, said = apply_module._apply_response(driver)

    assert status == ApplyStatus.QUOTA_EXPIRED, "a used-up quota must stop the run, not look like a hiccup"
    assert status in ApplyStatus.TERMINAL
    assert "Daily quota of jobs exceeded" in said and "403" in said


def test_any_other_refusal_keeps_naukris_own_words():
    driver = _Driver({"status": 500, "message": "Service unavailable", "body": "{}"})

    _, status, said = apply_module._apply_response(driver)

    assert status == ApplyStatus.NAUKRI_REFUSED and status not in ApplyStatus.TERMINAL
    assert said == "Naukri says: Service unavailable (500)"


def test_a_refusal_without_a_message_still_reports_the_code():
    _, status, said = apply_module._apply_response(_Driver({"status": 403, "message": "", "body": ""}))
    assert (status, said) == (ApplyStatus.NAUKRI_REFUSED, "Naukri says: no reason given (403)")


@pytest.mark.parametrize("recorded", [None, {}, {"status": 200, "message": "ok"}, "nonsense"])
def test_an_apply_that_went_through_is_not_a_refusal(recorded):
    assert apply_module._apply_response(_Driver(recorded))[1:] == ("", "")


def test_the_watcher_survives_a_browser_that_will_not_run_it():
    class _Broken:
        def execute_script(self, script, *args):
            from selenium.common.exceptions import WebDriverException
            raise WebDriverException("no such window")

    apply_module._watch_apply_calls(_Broken())
    assert apply_module._apply_response(_Broken()) == (False, "", "")


def test_the_quota_code_alone_ends_the_run_when_the_message_moved():
    body = '{"message": "", "validationErrors": [{"field": "Apply Quota", "customErrorCode": 403009}]}'
    _, status, said = apply_module._apply_response(_Driver({"status": 403, "message": "", "body": body}))
    assert status == ApplyStatus.QUOTA_EXPIRED
    assert "403009" in said
    assert apply_module.QUOTA_ERROR_CODE == 403009


def test_other_error_codes_are_not_the_quota():
    body = '{"message": "Something else", "validationErrors": [{"customErrorCode": 403001}]}'
    _, status, _ = apply_module._apply_response(_Driver({"status": 403, "message": "Something else", "body": body}))
    assert status == ApplyStatus.NAUKRI_REFUSED


def test_a_quota_refusal_after_the_questionnaire_stops_naukri_instead_of_reading_as_an_error(monkeypatch, tmp_path):
    """The questionnaire's last answer sends the application. When Naukri refuses that with 403009
    the page shows only a generic toast, and without this check the job was recorded as an
    unverified error, which never stops the run, so Apply was pressed again on the next job."""
    from common.models import ChatbotOutcome, JobPosting, Profile, Settings

    submitted = []

    class _Page:
        def execute_script(self, script, *args):
            if script is apply_module._WATCH_APPLY_SCRIPT:
                return True
            return {"status": 403, "message": "Daily quota of jobs exceeded", "body": ""} if submitted else None

    class _Button:
        def click(self):
            pass

    monkeypatch.setattr(apply_module, "safe_get", lambda driver, url: True)
    monkeypatch.setattr(apply_module, "_on_job_page", lambda driver: True)
    monkeypatch.setattr(apply_module, "_looks_logged_out", lambda driver: False)
    monkeypatch.setattr(apply_module, "_wait_for_apply_controls", lambda driver: True)
    monkeypatch.setattr(apply_module, "classify_apply_button", lambda driver: (_Button(), "native"))
    monkeypatch.setattr(apply_module, "_visible_message", lambda driver, xpath: "")
    monkeypatch.setattr(apply_module, "_find_visible", lambda driver, by, selector: object())
    monkeypatch.setattr(apply_module, "verify_applied", lambda driver: (False, "no confirmation"))
    monkeypatch.setattr(apply_module, "_reload_and_check_applied", lambda driver, job: "")

    def _questionnaire(driver, profile, engine, settings):
        submitted.append(True)
        return ChatbotOutcome(completed=True, answered=3)

    monkeypatch.setattr(apply_module, "handle_chatbot", _questionnaire)
    job = JobPosting("j1", "https://www.naukri.com/job-listings-j1", title="AI Engineer", company="Acme")

    result = apply_module.apply_to_job(_Page(), job, Profile(full_name="T"), object(),
                                       Settings(dry_run=False, data_dir=str(tmp_path)))

    assert result.status == ApplyStatus.QUOTA_EXPIRED, result.detail
    assert result.status in ApplyStatus.TERMINAL
    assert result.questions_answered == 3 and not result.quota_consumed


def _page_that_accepted(status):
    class _Page:
        def execute_script(self, script, *args):
            if script is apply_module._WATCH_APPLY_SCRIPT:
                return True
            return status
    return _Page()


def _stub_job_page(monkeypatch):
    class _Button:
        def click(self):
            pass

    monkeypatch.setattr(apply_module, "safe_get", lambda driver, url: True)
    monkeypatch.setattr(apply_module, "_on_job_page", lambda driver: True)
    monkeypatch.setattr(apply_module, "_looks_logged_out", lambda driver: False)
    monkeypatch.setattr(apply_module, "_wait_for_apply_controls", lambda driver: True)
    monkeypatch.setattr(apply_module, "classify_apply_button", lambda driver: (_Button(), "native"))
    monkeypatch.setattr(apply_module, "_visible_message", lambda driver, xpath: "")
    monkeypatch.setattr(apply_module, "_find_visible", lambda driver, by, selector: object())
    monkeypatch.setattr(apply_module, "verify_applied", lambda driver: (False, "no confirmation"))
    monkeypatch.setattr(apply_module, "_reload_and_check_applied", lambda driver, job: "")


@pytest.mark.parametrize("accepted, spent", [
    ({"status": 200, "message": "", "body": '{"status":"success"}'}, True),
    (None, False),
])
def test_a_questionnaire_abandoned_after_naukri_took_the_click_still_spent_the_slot(monkeypatch, tmp_path, accepted, spent):
    """Naukri debits the day's allowance when it accepts the Apply click, not when the
    questionnaire ends. Recorded as free, the same unanswerable job was clicked again on
    every run of 2026-11-05: 22 of the day's 49 slots went to seven jobs that never applied."""
    from common.models import ChatbotOutcome, JobPosting, Profile, Settings

    _stub_job_page(monkeypatch)
    question = "How many years of experience do you have in AI Agents?"
    monkeypatch.setattr(apply_module, "handle_chatbot",
                        lambda driver, profile, engine, settings: ChatbotOutcome(False, 1, 1, question))
    job = JobPosting("j2", "https://www.naukri.com/job-listings-j2", title="AI Engineer", company="Acme")

    result = apply_module.apply_to_job(_page_that_accepted(accepted), job, Profile(full_name="T"), object(),
                                       Settings(dry_run=False, data_dir=str(tmp_path)))

    assert result.status == ApplyStatus.ABSTAINED and result.detail == question
    assert result.quota_consumed is spent


def test_a_stalled_questionnaire_after_an_accepted_click_spent_the_slot_too(monkeypatch, tmp_path):
    from common.models import ChatbotOutcome, JobPosting, Profile, Settings

    _stub_job_page(monkeypatch)
    monkeypatch.setattr(apply_module, "handle_chatbot",
                        lambda driver, profile, engine, settings: ChatbotOutcome(False, 0, 0, "stalled; question='In which domain?' controls={}"))
    job = JobPosting("j3", "https://www.naukri.com/job-listings-j3", title="AI Engineer", company="Acme")

    result = apply_module.apply_to_job(_page_that_accepted({"status": 200, "message": "", "body": ""}), job,
                                       Profile(full_name="T"), object(), Settings(dry_run=False, data_dir=str(tmp_path)))

    assert result.status == ApplyStatus.CHATBOT_TIMEOUT and result.quota_consumed


@pytest.mark.parametrize("phase, receipt, expected", [
    ("watch", None, ApplyStatus.ERROR),
    ("click", None, "naukri_apply_unconfirmed"),
    ("drawer", None, "naukri_apply_unconfirmed"),
    ("drawer", {"status": 200}, "naukri_apply_unconfirmed"),
])
def test_session_loss_respects_click_boundary_and_observed_quota(monkeypatch, tmp_path, phase, receipt, expected):
    from selenium.common.exceptions import InvalidSessionIdException
    from common.models import JobPosting, Profile, Settings

    _stub_job_page(monkeypatch)
    clicks = []

    class Page:
        dead = False

        def execute_script(self, script, *args):
            if self.dead or phase == "watch":
                raise InvalidSessionIdException("session closed")
            return receipt if clicks else None

        def click(self):
            clicks.append(1)
            if phase == "click":
                raise InvalidSessionIdException("click response lost")

        def find_element(self, *args):
            self.dead = True
            raise InvalidSessionIdException("drawer connection lost")

    page = Page()
    monkeypatch.setattr(apply_module, "classify_apply_button", lambda driver: (page, "native"))
    result = apply_module.apply_to_job(page, JobPosting("j", "https://example.test/j"), Profile(), object(),
                                       Settings(data_dir=str(tmp_path), dry_run=False))
    assert (result.status, result.quota_consumed, clicks) == (expected, receipt is not None, [] if phase == "watch" else [1])
