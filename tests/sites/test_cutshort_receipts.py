from types import SimpleNamespace

import pytest
from selenium.common.exceptions import TimeoutException, WebDriverException

from common import browser, config, profile, run
from common.models import ApplyStatus, JobPosting, Profile, Settings
from cutshort_bot import cli, questionnaires as q
from cutshort_bot.board import BOARD
from sites_bot import application_brain, browser_agent, external as ext, platforms


_JOB_URL = "https://cutshort.io/job/Example-Engineer-A1b2C3d4"
_VIEW = "https://cutshort.io/profile/all-jobs?jobid=abc123"
_THREAD = q.PENDING_URL + "&thread=" + "a" * 24


def test_cutshort_standalone_fails_before_opening_browser_without_verifier(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(q, "verify_application", raising=False)
    monkeypatch.setattr(config, "load_settings", lambda *_: Settings())
    monkeypatch.setattr(profile, "load_profile", lambda _: Profile())
    monkeypatch.setattr(run, "keep_log", lambda *_: None)
    monkeypatch.setattr(browser, "create_driver", lambda _: pytest.fail("browser opened without a verifier"))

    assert cli.main(["--ignore-window"]) == run.EXIT_FAILED


@pytest.mark.parametrize(("companies", "lines"), [
    pytest.param(["Example", "Another employer"], ["Your application was submitted"], id="ambiguous-employer"),
    pytest.param(["Example"], ["Your application was submitted", "Your application was not submitted"],
                 id="conflicting-statuses"),
    pytest.param(["Example"], ['The recruiter wrote: "Your application was submitted"'], id="quoted-receipt"),
])
def test_cutshort_rejects_ambiguous_thread_evidence(
    monkeypatch: pytest.MonkeyPatch, companies: list[str], lines: list[str],
) -> None:
    job = JobPosting("cutshort:A1b2C3d4", _VIEW, title="Engineer", company="Example")
    payloads = {q._CONTEXT_SCRIPT: {"companies": companies, "titles": ["Engineer"], "jobs": [_JOB_URL]},
                q._APPLICATION_PROOF_SCRIPT: lines}
    page = SimpleNamespace(current_url=_THREAD, execute_script=payloads.__getitem__)
    monkeypatch.setattr(q, "safe_get", lambda _, url: url == _THREAD)
    monkeypatch.setattr(q, "time", SimpleNamespace(sleep=lambda _: None))

    assert not q.verify_application(page, job)


def test_cutshort_preserves_submit_hold_when_last_tab_closes(
    monkeypatch: pytest.MonkeyPatch, cutshort_page: SimpleNamespace,
) -> None:
    job = JobPosting("cutshort:A1b2C3d4", _JOB_URL, title="Engineer", company="Example")
    def click() -> None:
        if cutshort_page.current_url == _JOB_URL:
            cutshort_page.current_url = _VIEW
        else:
            cutshort_page.current_url = ""
            cutshort_page.window_handles.clear()

    cutshort_page.apply_button.click = click
    monkeypatch.setattr(platforms, "_wait_after_click", lambda *_: "")

    result = platforms.apply_to(cutshort_page, BOARD, job, Profile(), None, Settings(), None, False)

    assert result.status == ApplyStatus.ERROR
    assert result.detail.startswith("Submit was clicked")


@pytest.fixture
def cutshort_page(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    control = SimpleNamespace(get_attribute=lambda _: None)
    page = SimpleNamespace(current_url=_JOB_URL, current_window_handle="home", window_handles=["home"],
                           title="", execute_script=lambda *_: [], switch_to=SimpleNamespace(window=lambda _: None),
                           apply_button=control)
    monkeypatch.setattr(platforms, "safe_get", lambda _, url: url == _JOB_URL)
    monkeypatch.setattr(platforms, "PAGE_WAIT_S", 0)
    monkeypatch.setattr(platforms, "_wait_for_controls", lambda *_: [control])
    monkeypatch.setattr(platforms, "_controls", lambda *_: [])
    monkeypatch.setattr(platforms, "_field_labels", lambda _: set())
    monkeypatch.setattr(application_brain, "blocked", lambda *_: None)
    monkeypatch.setattr(ext, "_control_text", lambda _: "Apply")
    monkeypatch.setattr(ext, "_page_text", lambda _: "")
    monkeypatch.setattr(platforms, "_company_site", lambda *_: pytest.fail("company-site handoff after submit"))
    monkeypatch.setattr(ext, "native_referral", lambda *_, **kw: pytest.fail("referral after submit"))
    monkeypatch.setattr(browser_agent, "take_over", lambda *_: pytest.fail("agent launched after submit"))
    return page


@pytest.mark.parametrize("native", [False, True], ids=["standalone", "native"])
@pytest.mark.parametrize("landing", ["https://employer.example/form", "https://cutshort.io:444/form"])
def test_cutshort_holds_off_origin_landing_after_signed_in_apply(
    monkeypatch: pytest.MonkeyPatch, cutshort_page: SimpleNamespace, native: bool, landing: str,
) -> None:
    job = JobPosting("cutshort:A1b2C3d4", _JOB_URL, title="Engineer", company="Example")

    def click() -> None:
        cutshort_page.current_url = _VIEW if cutshort_page.current_url == _JOB_URL else landing

    cutshort_page.apply_button.click = click
    monkeypatch.setattr(platforms, "_field_labels", lambda d: {"Email"} if d.current_url == landing else set())
    monkeypatch.setattr(platforms, "answer_form", lambda *_: pytest.fail("second form opened after submit"))

    result = platforms.apply_to(cutshort_page, BOARD, job, Profile(), None,
                                Settings(native_board_only=native), None, False)

    assert result.status == ApplyStatus.ERROR
    assert result.detail.startswith("Submit was clicked")


@pytest.mark.parametrize("failure", [platforms.TransportError, TimeoutException, TimeoutError])
def test_cutshort_receipt_connection_loss_returns_hold_even_if_cleanup_fails(
    monkeypatch: pytest.MonkeyPatch, cutshort_page: SimpleNamespace, failure: type[Exception],
) -> None:
    job = JobPosting("cutshort:A1b2C3d4", _JOB_URL, title="Engineer", company="Example")

    def click() -> None:
        cutshort_page.current_url = _VIEW if cutshort_page.current_url == _JOB_URL else _THREAD

    def read_receipt_page(_: SimpleNamespace, url: str) -> bool:
        assert url == _THREAD
        raise failure("driver stopped answering during receipt navigation")

    def return_to(_: SimpleNamespace, __: str, ___: list[str]) -> None:
        raise platforms.TransportError("driver stopped answering during cleanup")

    cutshort_page.apply_button.click = click
    monkeypatch.setattr(q, "safe_get", read_receipt_page)
    monkeypatch.setattr(ext, "return_to", return_to)

    result = platforms.apply_to(cutshort_page, BOARD, job, Profile(), None, Settings(), None, False)

    assert result.status == ApplyStatus.ERROR
    assert result.detail.startswith("Submit was clicked")


@pytest.mark.parametrize("authority", ["cutshort.io:444", "cutshort.io:bad", "[cutshort.io", "elsewhere.example"])
def test_cutshort_job_view_rejects_invalid_conversation_links(authority: str) -> None:
    candidate = _THREAD.replace("cutshort.io", authority)
    page = SimpleNamespace(current_url=_VIEW, execute_script=lambda _: [candidate])

    assert not q.application_conversation(page)


@pytest.fixture
def cutshort_form(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    form = SimpleNamespace(submit=None)
    monkeypatch.setattr(platforms, "_wait_after_click", lambda *_: "form")
    monkeypatch.setattr(platforms, "human_pause", lambda *_: None)
    monkeypatch.setattr(ext, "long_answer_writer", lambda *_: None)
    monkeypatch.setattr(ext, "settled_fields", lambda _: [])
    monkeypatch.setattr(ext, "fill_form", lambda *_: SimpleNamespace(filled=[], missing=[], skipped=[]))
    monkeypatch.setattr(ext, "challenge_shown", lambda _: False)
    monkeypatch.setattr(ext, "find_next", lambda _: None)
    monkeypatch.setattr(ext, "disabled_step", lambda _: "")
    monkeypatch.setattr(ext, "find_submit", lambda _: form.submit)
    return form


@pytest.mark.parametrize("stage", ["second-apply", "form-after-second-apply", "form-without-second-apply"])
def test_cutshort_ambiguous_submit_uses_one_low_level_click(
    monkeypatch: pytest.MonkeyPatch, cutshort_page: SimpleNamespace, cutshort_form: SimpleNamespace, stage: str,
) -> None:
    job = JobPosting("cutshort:A1b2C3d4", _JOB_URL, title="Engineer", company="Example")
    sends: list[str] = []

    def fail_after_send() -> None:
        sends.append("element.click")
        raise WebDriverException("driver lost the click response")

    def execute_script(script: str, *_: SimpleNamespace) -> list[str]:
        if script == ext._CLICK_SCRIPT:
            sends.append("DOM click")
            raise WebDriverException("driver lost the fallback response too")
        return []

    page = cutshort_page
    page.execute_script = execute_script
    page.apply_button.click = lambda: setattr(page, "current_url", _VIEW)
    second = SimpleNamespace(click=fail_after_send if stage == "second-apply" else lambda: None)
    cutshort_form.submit = SimpleNamespace(click=fail_after_send)
    monkeypatch.setattr(platforms, "_wait_for_controls", lambda _, pattern, __: (
        [page.apply_button] if pattern == BOARD.apply else [] if stage == "form-without-second-apply" else [second]
    ))

    result = platforms.apply_to(page, BOARD, job, Profile(), None, Settings(), None, False)

    assert sends == ["element.click"]
    assert result.status == ApplyStatus.ERROR
    assert result.detail.startswith("Submit was clicked")


@pytest.mark.parametrize(("scenario", "expected", "expected_clicks"), [
    ("receipt", ApplyStatus.APPLIED_PLATFORM, ["public apply", "signed-in apply", "submit"]),
    ("missing-submit", ApplyStatus.EXTERNAL_MANUAL, ["public apply", "signed-in apply"]),
    ("dry-run", platforms.DRY_RUN, []),
])
def test_cutshort_clickable_form_preserves_normal_outcomes(
    monkeypatch: pytest.MonkeyPatch, cutshort_page: SimpleNamespace, cutshort_form: SimpleNamespace,
    scenario: str, expected: str, expected_clicks: list[str],
) -> None:
    job = JobPosting("cutshort:A1b2C3d4", _JOB_URL, title="Engineer", company="Example")
    page = cutshort_page
    clicks: list[str] = []

    def public_apply() -> None:
        clicks.append("public apply")
        page.current_url = _VIEW

    def submit() -> None:
        clicks.append("submit")
        page.current_url = _THREAD

    def execute_script(script: str, *_: SimpleNamespace) -> list[str] | dict[str, list[str]]:
        if script == ext._CLICK_SCRIPT:
            pytest.fail("unexpected DOM click")
        if script == q._CONTEXT_SCRIPT and page.current_url == _THREAD:
            return {"companies": ["Example"], "titles": ["Engineer"], "jobs": [_JOB_URL]}
        if script == q._APPLICATION_PROOF_SCRIPT and page.current_url == _THREAD:
            return ["Your application was submitted"]
        return []

    page.execute_script = execute_script
    page.apply_button.click = public_apply
    second = SimpleNamespace(click=lambda: clicks.append("signed-in apply"))
    if scenario == "receipt":
        cutshort_form.submit = SimpleNamespace(click=submit)
    monkeypatch.setattr(platforms, "_wait_for_controls", lambda _, pattern, __: (
        [page.apply_button] if pattern == BOARD.apply else [second]
    ))
    monkeypatch.setattr(q, "safe_get", lambda d, url: url == d.current_url == _THREAD)

    result = platforms.apply_to(page, BOARD, job, Profile(), None, Settings(), None, scenario == "dry-run")

    assert result.status == expected
    assert clicks == expected_clicks
