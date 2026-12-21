from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from common.ledger import Ledger
from common.models import ApplyResult, ApplyStatus, JobPosting, Profile, Settings
from naukri_bot import apply
from sites_bot import application_brain, cold_email, external as ext, platforms


JOB = JobPosting("100000000001", "https://www.naukri.com/job-listings-100000000001", "Python Engineer", "Example")
SITE = "https://boards.greenhouse.io/example/jobs/123"
HIRIST = JobPosting("hirist:74", "https://www.hirist.tech/j/python-engineer-74", JOB.title, JOB.company)
PROFILE = Profile(titles=[JOB.title], skills=["Python"])


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=str(tmp_path / 'inputs'), native_board_only=True, external_apply=False,
                    min_llm_rank_coverage=0, min_score=1)


@pytest.mark.parametrize('native, external_apply', [(False, False), (False, True), (True, False), (True, True)])
def test_naukri_handoff_only_records_in_native_mode(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, native: bool, external_apply: bool,
) -> None:
    settings = replace(settings, native_board_only=native, external_apply=external_apply)
    opened = []
    monkeypatch.setattr(apply, 'safe_get', lambda driver, url: opened.append(url) or True)
    monkeypatch.setattr(apply, '_wait_for_apply_controls', lambda driver: True)
    monkeypatch.setattr(apply, '_looks_logged_out', lambda driver: False)
    button = SimpleNamespace(text='Apply at Example', get_attribute=lambda name: SITE + '?gh_src=board')
    monkeypatch.setattr(apply, 'classify_apply_button', lambda driver: (button, 'external'))

    result = apply.apply_to_job(SimpleNamespace(current_url=JOB.url), JOB, PROFILE, None, settings)

    assert opened == [JOB.url]
    assert (result.status, result.quota_consumed) == (ApplyStatus.EXTERNAL_SKIPPED, False)
    if not native:
        assert result.detail == 'external button: Apply at Example'
        assert not Path(settings.data_dir).exists()
        return
    [entry] = ext.pending_company_sites(settings)
    assert (entry['site'], entry['naukri'], entry['company'], entry['title']) == (SITE, JOB.url, JOB.company, JOB.title)


@pytest.mark.parametrize('redirect', [False, True])
def test_board_captures_only_the_observed_control_or_landing(settings, monkeypatch, redirect):
    driver = SimpleNamespace(current_window_handle='main', window_handles=['main'], current_url=SITE if redirect else HIRIST.url)
    opened = []
    monkeypatch.setattr(platforms, 'safe_get', lambda driver, url: opened.append(url) or True)
    monkeypatch.setattr(platforms, 'PAGE_WAIT_S', 0)
    monkeypatch.setattr(platforms, '_names_from_page', lambda *_: None)
    monkeypatch.setattr(platforms, 'shows_applied', lambda *_: False)
    monkeypatch.setattr(platforms, 'signed_out', lambda *_: False)
    monkeypatch.setattr(ext, '_page_text', lambda _: '')
    monkeypatch.setattr(ext, 'return_to', lambda *_: None)
    monkeypatch.setattr(platforms, '_wait_for_controls', lambda *_: [SimpleNamespace(get_attribute=lambda _: SITE)])

    result = platforms.apply_to(driver, platforms.HIRIST, HIRIST, PROFILE, None, settings, None, False)

    assert result.status == ApplyStatus.EXTERNAL_SKIPPED and not result.quota_consumed
    assert opened == [HIRIST.url]
    [entry] = ext.pending_company_sites(settings)
    assert (entry['naukri'], entry['site']) == (HIRIST.url, SITE)


@pytest.mark.parametrize('target', ['', 'mailto:jobs@example.test', 'javascript:void(0)',
    'https://127.0.0.1/jobs/123', 'https://jobs.greenhouse.io.evil.test/example/jobs/123',
    'https://private@boards.greenhouse.io/example/jobs/123', SITE + '?token=private',
    SITE + '#private', SITE.replace('.io/', '.io:8443/'), SITE.replace('https:', 'http:'),
    'https://example.test\\@boards.greenhouse.io/example/jobs/123', 'https://boards.greenhouse.io/login',
    'https://[invalid', 'https://www.naukri.com/redirect?url=' + SITE])
def test_unsafe_or_missing_link_only_keeps_manual_origin(settings, target, caplog):
    result = ext.native_referral(settings, JOB, PROFILE, url=target)

    [entry] = ext.pending_company_sites(settings)
    assert entry['naukri'] == JOB.url and not ext.retryable(entry, agent=True)
    assert entry['site'] == '-'
    if target:
        assert target not in (Path(settings.data_dir) / 'company_sites.md').read_text() + result.detail + caplog.text


def test_duplicate_origin_or_target_does_not_replace_the_first_resolved_referral(settings):
    ext.native_referral(settings, JOB, PROFILE)
    ext.native_referral(settings, JOB, PROFILE, url=SITE)
    ext.native_referral(settings, replace(JOB, title='Changed title'), PROFILE, url=SITE + '4')
    ext.native_referral(settings, HIRIST, PROFILE, url=SITE + '?utm_source=hirist')

    [entry] = ext.pending_company_sites(settings)
    assert (entry['site'], entry['title'], entry['naukri']) == (SITE, JOB.title, JOB.url)


@pytest.mark.parametrize('reason', ['Submit was clicked but no confirmation', 'needs you for: Notice period',
                                   'needs you for: human verification'])
def test_discovery_cannot_replace_prior_work_or_its_hold(settings, reason):
    path = ext.record_company_site(settings, JOB, ext.ExternalResult(ApplyStatus.EXTERNAL_MANUAL, SITE,
                                   detail=reason, filled=['Name'], missing=['Notice period']))
    before = path.read_bytes()
    ext.native_referral(settings, JOB, PROFILE, url=SITE + '4')
    ext.native_referral(settings, HIRIST, PROFILE, url=SITE)
    assert path.read_bytes() == before


def test_only_guarded_careers_pass_can_consume_a_native_referral(settings):
    ext.native_referral(settings, HIRIST, PROFILE, url=SITE)
    opted_in = replace(settings, external_apply=True)
    client = Mock(available=lambda: False)
    driver = SimpleNamespace(current_window_handle='main')
    with Ledger(':memory:') as book:
        assert not book.has_applied(HIRIST.job_id) and book.quota_used() == 0
        ranked = ext.ranked_pending_careers(opted_in, PROFILE, book, client)
        assert [(job.job_id, entry['site']) for job, entry in ranked] == [(HIRIST.job_id, SITE)]
        policy = ext.CareerPass(ranked, 1, 1, lambda: True)
        assert ext.retry_pending(driver, settings, PROFILE, None, book, None, False, career_pass=policy)['tried'] == 0
        assert ext.retry_pending(driver, opted_in, PROFILE, None, book, None, False)['tried'] == 0
        book.record_attempt(ApplyResult(HIRIST.job_id, HIRIST.url, ApplyStatus.ERROR, 'Submit was clicked'))
        assert ext.ranked_pending_careers(opted_in, PROFILE, book, client) == []
        assert ext.retry_pending(driver, opted_in, PROFILE, None, book, None, False, career_pass=policy)['tried'] == 0


@pytest.mark.parametrize('landing, at_submit, fills, submits', [
    (SITE.replace('.io/', '.io:443/') + '/?gh_src=board#app', SITE, 1, 1),
    (SITE.replace('/example/', '/other/'), SITE, 0, 0),
    (SITE + '4', SITE, 0, 0),
    (SITE + '?token=private', SITE, 0, 0),
    (SITE, SITE + '4', 1, 0),
])
def test_ranked_native_referral_only_fills_and_submits_the_saved_posting(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, landing: str, at_submit: str, fills: int, submits: int,
) -> None:
    ext.native_referral(settings, HIRIST, PROFILE, url=SITE)
    settings = replace(settings, external_apply=True)
    driver = SimpleNamespace(current_window_handle='main', window_handles=['main'], current_url=landing)
    entered: list[str] = []
    submit = Mock()
    fields = [ext.Field(None, 'text', 'Name', True), ext.Field(None, 'email', 'Email', True)]

    def fill_form() -> ext.FormOutcome:
        entered.append(driver.current_url)
        return ext.FormOutcome(filled=['Name', 'Email'])

    def find_submit() -> Mock:
        driver.current_url = at_submit
        return submit

    monkeypatch.setattr(ext, 'safe_get', lambda *_: True)
    monkeypatch.setattr(ext, 'human_pause', lambda *_: None)
    monkeypatch.setattr(ext, 'return_to', lambda *_: None)
    monkeypatch.setattr(ext, 'discover_fields', lambda *_: fields)
    monkeypatch.setattr(ext, '_require_no_human_check', lambda *_: None)
    monkeypatch.setattr(cold_email, 'harvest_contacts', lambda *_: None)
    monkeypatch.setattr(application_brain, 'mailbox', lambda *_: '')
    monkeypatch.setattr(ext, 'already_applied', lambda *_: '')
    monkeypatch.setattr(ext, 'reveal_form', lambda *_: fields)
    monkeypatch.setattr(ext, 'fill_form', lambda *_, **__: fill_form())
    monkeypatch.setattr(ext, 'find_next', lambda *_: None)
    monkeypatch.setattr(ext, 'find_submit', lambda _: find_submit())
    monkeypatch.setattr(ext, 'wait_for_confirmation', lambda *_: (True, 'Application received'))

    with Ledger(':memory:') as book:
        ranked = ext.ranked_pending_careers(settings, PROFILE, book, Mock(available=lambda: False))
        policy = ext.CareerPass(ranked, 1, 1, lambda: True)
        counts = ext.retry_pending(driver, settings, PROFILE, None, book, None, False, career_pass=policy)

        assert entered == ([landing] if fills else [])
        assert submit.click.call_count == submits
        assert (counts['applied'], book.has_applied(HIRIST.job_id)) == (submits, bool(submits))
    pending = ext.pending_company_sites(settings)
    assert [(entry['status'], entry['site']) for entry in pending] == ([] if submits else [(ext.NATIVE_REFERRAL, SITE)])


@pytest.mark.parametrize('configured', [False, True])
def test_either_dry_run_flag_creates_no_worklist_or_lock(settings, configured):
    ext.native_referral(replace(settings, dry_run=configured), JOB, PROFILE, url=SITE, dry_run=not configured)
    assert not Path(settings.data_dir).exists()


def test_protected_target_is_not_offered_even_under_an_unrelated_board_company(settings):
    profile = Profile(extra_facts={'never_apply_to': ['Example']})
    result = ext.native_referral(settings, replace(JOB, company='Agency'), profile, url=SITE)
    assert result.status == ApplyStatus.OWN_COMPANY and not Path(settings.data_dir).exists()


@pytest.mark.parametrize('ranked_retry', [False, True], ids=['ordinary-opted-out', 'ranked-wrong-job'])
def test_unfinished_referral_retains_its_retry_boundary(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, ranked_retry: bool,
) -> None:
    folder = Path(settings.data_dir)
    folder.mkdir()
    (folder / 'company_sites.md').write_text(
        f'## yesterday | {HIRIST.company} | {HIRIST.title}\n- Status: native referral\n'
        f'- Site: {SITE}\n- Naukri: {HIRIST.url}\n- Job ID: {HIRIST.job_id}\n')
    opted_in = replace(settings, external_apply=True)
    driver = SimpleNamespace(current_window_handle='main', window_handles=['main'], current_url=SITE)
    opened: list[str] = []
    why = 'every field is filled but no Submit button was found'
    attempt = Mock(return_value=ext.ExternalResult(ApplyStatus.EXTERNAL_MANUAL, SITE + '/?gh_src=test', detail=why))
    monkeypatch.setattr(ext, 'safe_get', lambda _, url: opened.append(url) or True)
    monkeypatch.setattr(ext, 'apply_here', attempt)
    monkeypatch.setattr(ext, 'human_pause', lambda *_: None)
    monkeypatch.setattr(ext, 'return_to', lambda *_: None)
    client = Mock(available=lambda: False)
    with Ledger(':memory:') as book:
        def rank() -> ext.CareerPass:
            return ext.CareerPass(ext.ranked_pending_careers(opted_in, PROFILE, book, client), 1, 1, lambda: True)

        first = ext.retry_pending(driver, opted_in, PROFILE, None, book, None, False, career_pass=rank())
        assert first['still waiting'] == 1
        driver.current_url = SITE + '4'
        ext.retry_pending(driver, opted_in if ranked_retry else settings, PROFILE, None, book, None, False,
                          career_pass=rank() if ranked_retry else None)
        assert opened == ([SITE, SITE] if ranked_retry else [SITE])
        assert attempt.call_count == 1
    [entry] = ext.pending_company_sites(settings)
    assert (entry['site'], entry['job id'], entry['naukri']) == (SITE, HIRIST.job_id, HIRIST.url)
    assert (entry['status'], entry['why']) == ('needs you', why)


def test_unconfirmed_referral_hold_survives_multiline_labels_and_later_updates(settings: Settings) -> None:
    ext.native_referral(settings, HIRIST, PROFILE, url=SITE)
    why = 'Submit was clicked but no confirmation appeared'
    ext.record_company_site(settings, HIRIST, ext.ExternalResult(ApplyStatus.ERROR, SITE, detail=why,
                            filled=['Contact details\n- Why: optional']))
    [held] = ext.pending_company_sites(settings)
    assert not ext.retryable(held, agent=True)
    ext.record_company_site(settings, HIRIST, ext.ExternalResult(ApplyStatus.EXTERNAL_MANUAL, SITE, detail='no form'))
    ext.native_referral(settings, JOB, PROFILE, url=SITE)
    assert ext.pending_company_sites(settings) == [held]
    assert held['why'] == why and held['job id'] == HIRIST.job_id
