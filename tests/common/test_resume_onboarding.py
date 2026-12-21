"""Resume-first intake, grounded drafts, retry and review boundaries."""
import base64
import json
import os
from pathlib import Path
import shutil
import sys
import threading
from typing import TypedDict, Unpack

import pytest
import yaml
from dotenv import dotenv_values

sys.path.insert(0, str(Path(__file__).parents[1]))
from pdf_helpers import pdf_bytes
from common.answers import AnswerEngine
from common.local_setup import LocalSetup, SetupError, resume_profile
from common.models import Settings
from common.profile import load_profile

RESUME = '''Example Candidate
candidate@example.com | +91 5555555555 | Pune
Software Engineer at Example Ltd, Jan 2022 - Present
4 years of experience
Skills: Python, SQL, React
BSc Computer Science
linkedin.com/in/example-candidate
'''
FIELDS = [
    ('full_name', 'Example Candidate', 'Example Candidate'),
    ('email', 'candidate@example.com', 'candidate@example.com'),
    ('phone', '+91 5555555555', '+91 5555555555'),
    ('current_location', 'Pune', 'Pune'),
    ('titles', ['Software Engineer', 'Backend Engineer'], 'Software Engineer'),
    ('preferred_locations', ['Pune'], 'Pune'),
    ('skills', ['Python', 'SQL', 'React'], 'Skills: Python, SQL, React'),
    ('total_experience_years', 4, '4 years of experience'),
    ('highest_qualification', 'BSc Computer Science', 'BSc Computer Science'),
    ('current_company', 'Example Ltd', 'Software Engineer at Example Ltd, Jan 2022 - Present'),
    ('current_designation', 'Software Engineer', 'Software Engineer'),
    ('employment_history', 'Software Engineer at Example Ltd, Jan 2022 - Present', 'Software Engineer at Example Ltd, Jan 2022 - Present'),
    ('linkedin_url', 'linkedin.com/in/example-candidate', 'linkedin.com/in/example-candidate'),
]


class AskOptions(TypedDict):
    timeout_s: int
    cancel_event: threading.Event


def result(fields=FIELDS):
    return json.dumps({'fields': [{'field': k, 'value': v, 'evidence': e} for k, v, e in fields]})


@pytest.fixture
def setup(tmp_path):
    return LocalSetup(tmp_path, ask=lambda *a, **kw: result())


def upload(setup, text=RESUME, provider='kiro'):
    return setup.upload_resume({'revision': setup.status()['revision'], 'provider': provider,
                               'filename': 'candidate.pdf', 'content_base64': base64.b64encode(pdf_bytes(text)).decode()})


def wait(setup):
    setup.extraction_worker.join(5)
    assert not setup.extraction_worker.is_alive()
    return setup.status()


def test_resume_is_first_input_and_prefills_all_review_steps(setup):
    upload(setup)
    status = wait(setup)
    draft = status['profile_draft']
    assert status['profile'] == {} and status['provider'] == 'kiro'
    assert status['extraction']['state'] == 'ready'
    assert status['extraction']['sources']['titles'] == 'suggested'
    assert draft['full_name'] == 'Example Candidate'
    assert draft['skills'] == ['Python', 'SQL', 'React']
    assert draft['total_experience_years'] == 4
    assert draft['titles'] == ['Software Engineer', 'Backend Engineer']
    assert draft['preferred_locations'] == ['Pune']
    assert draft['extra_facts']['current_company'] == 'Example Ltd'
    assert draft['extra_facts']['linkedin_url'].startswith('https://')
    assert 'expected_ctc_lpa' not in draft and 'notice_period_days' not in draft
    assert not setup.path('user/inputs/profile.yaml').exists() and not setup.path('.env').exists()
    for path in ['user/resume/onboarding.pdf', 'user/inputs/setup.json']:
        assert setup.path(path).stat().st_mode & 0o777 == 0o600
    reopened = LocalSetup(setup.root).status()
    assert reopened['profile_draft'] == draft and reopened['review_step'] == 'profile'
    draft['full_name'] = 'Reviewed Candidate'
    draft['titles'] = ['Backend Engineer']
    status = setup.save_draft({'revision': status['revision'], 'profile': draft})
    assert status['review_step'] == 'preferences' and status['profile'] == {}
    assert LocalSetup(setup.root).status()['profile_draft']['full_name'] == 'Reviewed Candidate'
    status = setup.save({'revision': status['revision'], 'profile': draft})
    assert status['profile']['full_name'] == 'Reviewed Candidate'
    assert status['profile']['titles'] == ['Backend Engineer']
    assert 'RESUME_PATH' in setup.path('.env').read_text()


def test_grounding_and_validation_drop_bad_fields_without_losing_good_ones():
    fields = FIELDS + [
        ('skills', ['Python', 'InventedTech'], 'Python, SQL, React'),
        ('expected_ctc_lpa', 75, 'invented salary quote'),
        ('notice_period_days', -1, 'Pune'),
        ('work_authorization', 'Citizen', ''),
        ('has_passport', 'true', 'Pune'),
        ('phone', '+1 2222222222', '+91 5555555555'),
        ('api_key', 'secret', 'Pune'),
    ]
    profile, sources = resume_profile(result(fields), RESUME)
    assert profile['skills'] == ['Python', 'SQL', 'React']
    assert profile['phone'] == '+91 5555555555'
    assert not {'expected_ctc_lpa', 'notice_period_days', 'work_authorization', 'has_passport', 'api_key'} & profile.keys()
    assert 'api_key' not in sources


def test_failure_keeps_resume_and_contacts_then_retry_recovers(setup):
    setup.ask = lambda *a, **kw: 'not JSON'
    upload(setup)
    status = wait(setup)
    assert status['extraction']['state'] == 'error'
    assert status['resume']['filename'] == 'candidate.pdf'
    assert status['profile_draft']['email'] == 'candidate@example.com'
    assert status['profile_draft']['phone'] == '+91 5555555555'
    assert 'total_experience_years' not in status['profile_draft']
    assert 'full_name' not in status['profile_draft']
    setup.ask = lambda *a, **kw: result()
    setup.extract_resume({'revision': status['revision'], 'provider': 'claude'})
    assert wait(setup)['extraction']['state'] == 'ready'
    assert setup.status()['provider'] == 'claude'


def test_retry_saved_pdf_with_codex_then_prepare_grounded_answers(setup, tmp_path, monkeypatch):
    setup.path('.env').write_text('PIPELINE_AI_CLI=kiro\nLLM_BACKEND=claude-cli\n')
    setup.ask = lambda *a, **kw: 'not JSON'
    upload(setup, provider='claude')
    failed = wait(setup)
    assert failed['extraction']['state'] == 'error'

    binary = tmp_path / 'codex'
    binary.write_text(f'''#!{sys.executable}
import os, sys
prompt = sys.stdin.read()
if 'NAUKRI_PASSWORD' in os.environ or os.path.isfile('.env') or 'Example Candidate' in str(sys.argv):
    sys.exit(1)
if 'RESUME:' in prompt and 'Example Candidate' in prompt:
    print({result()!r} if 'FACTS:' not in prompt else '{{"questions":[{{"field":"phone","question":"Which number should we call?"}}]}}')
''')
    binary.chmod(0o700)
    monkeypatch.setenv('PATH', str(tmp_path) + os.pathsep + os.environ['PATH'])
    monkeypatch.setenv('NAUKRI_PASSWORD', 'synthetic')
    reopened = LocalSetup(setup.root)
    reopened.extract_resume({'revision': failed['revision'], 'provider': 'codex'})
    state = wait(reopened)
    assert state['extraction']['state'] == 'ready' and state['resume'] == failed['resume']
    saved = reopened.save({'revision': state['revision'], 'profile': state['profile_draft']})
    assert saved['provider'] == 'codex' and reopened.runtime_environment()['LLM_BACKEND'] == 'codex-cli'
    assert reopened.runtime_environment()['PIPELINE_AI_CLI'] == 'kiro'
    reopened.start({'revision': saved['revision']})
    reopened.worker.join(5)
    assert reopened.status()['complete']
    settings = Settings(profile_path=str(reopened.path('user/inputs/profile.yaml')),
                        resume_path=str(reopened.path('user/resume/onboarding.pdf')),
                        data_dir=str(reopened.path('user/inputs')))
    resolver = AnswerEngine(None, None, load_profile(settings), settings)
    resolver._refresh_fingerprint()
    assert resolver.book.answer_for('Which number should we call?') == '+91 5555555555'


def test_go_upload_and_retry_before_save_then_prepare_answers(
        setup: LocalSetup, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    pdf_reader = shutil.which('pdftotext')
    monkeypatch.setattr(shutil, 'which', lambda binary: pdf_reader if binary == 'pdftotext' else None)
    for name in ('LLM_MODEL', 'LLM_API_KEY', 'LLM_BASE_URL', 'OPENCODE_GO_MODEL'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('OPENCODE_GO_API_KEY', 'synthetic-stale-process-key')
    first_key, edited_key = 'synthetic-initial-go-key', 'synthetic-edited-go-key'
    env = setup.path('.env')
    env.write_text(f'LLM_BACKEND=claude-cli\nPIPELINE_AI_CLI=kiro\nOPENCODE_GO_API_KEY={first_key}\n')
    calls: list[tuple[str, bool, str, str]] = []

    def ask(prompt: str, *, cli: str, web: bool, settings: Settings, **_kwargs: Unpack[AskOptions]) -> str:
        calls.append((cli, web, settings.opencode_go_api_key, settings.opencode_go_model))
        assert settings.llm_backend == 'opencode-go'
        assert not (settings.llm_base_url or settings.llm_api_key or settings.llm_model)
        if settings.opencode_go_api_key == first_key:
            raise RuntimeError(f'Synthetic provider failure with {first_key}')
        if 'FACTS:' in prompt:
            return '{"questions":[{"field":"phone","question":"Which number should we call?"}]}'
        return result()

    setup.ask = ask
    initial = setup.status()
    assert initial['provider'] == 'claude' and initial['providers']['opencode-go'] is True
    assert initial['providers']['openai'] is False
    upload(setup, provider='opencode-go')
    failed = wait(setup)
    assert calls == [('opencode-go', False, first_key, '')]
    assert failed['extraction']['state'] == 'error'
    assert 'https://opencode.ai/console' in failed['extraction']['message']
    assert failed['profile_draft']['email'] == 'candidate@example.com'

    env.write_text(f'LLM_BACKEND=claude-cli\nPIPELINE_AI_CLI=kiro\nOPENCODE_GO_API_KEY={edited_key}\n'
                   'OPENCODE_GO_MODEL=edited-go-model\n')
    reopened = LocalSetup(setup.root, ask=ask)
    reopened.extract_resume({'revision': failed['revision']})
    state = wait(reopened)
    assert state['extraction']['state'] == 'ready' and state['resume'] == failed['resume']
    assert state['provider'] == 'opencode-go' and not state['providers']['openai']
    assert dotenv_values(env)['LLM_BACKEND'] == 'claude-cli'

    saved = reopened.save({'revision': state['revision'], 'profile': state['profile_draft']})
    runtime = reopened.runtime_environment()
    assert runtime['LLM_BACKEND'] == 'opencode-go' and runtime['PIPELINE_AI_CLI'] == 'kiro'
    assert dotenv_values(env)['BROWSER_AGENT'] == 'false'
    reopened.start({'revision': saved['revision']})
    reopened.worker.join(5)
    final = reopened.status()
    assert final['complete'] and final['generation']['state'] == 'ready'
    settings = Settings(profile_path=str(reopened.path('user/inputs/profile.yaml')),
                        resume_path=str(reopened.path('user/resume/onboarding.pdf')),
                        data_dir=str(reopened.path('user/inputs')))
    resolver = AnswerEngine(None, None, load_profile(settings), settings)
    resolver._refresh_fingerprint()
    assert resolver.book.answer_for('Which number should we call?') == '+91 5555555555'
    assert calls == [('opencode-go', False, first_key, ''),
                     ('opencode-go', False, edited_key, 'edited-go-model'),
                     ('opencode-go', False, edited_key, 'edited-go-model')]
    manifest = reopened.path('user/inputs/setup.json').read_text()
    for payload in (failed, final, runtime, manifest, caplog.text):
        assert first_key not in str(payload) and edited_key not in str(payload)
    assert 'OPENCODE_GO_API_KEY' not in runtime


def test_go_missing_key_does_not_use_generic_api_or_codex(
        setup: LocalSetup, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('OPENCODE_GO_API_KEY', 'synthetic-stale-process-key')
    assert setup.status()['providers']['opencode-go'] is True
    setup.path('.env').write_text('LLM_BACKEND=opencode-go\nOPENCODE_GO_API_KEY=\n'
                                 'LLM_MODEL=generic-model\nLLM_API_KEY=synthetic-generic-key\n')
    real_which = shutil.which
    monkeypatch.setattr(shutil, 'which', lambda binary: '/test/codex' if binary == 'codex' else real_which(binary))
    calls: list[str] = []

    def ask(_prompt: str, *, cli: str, web: bool, settings: Settings | None, **_kwargs: Unpack[AskOptions]) -> str:
        calls.append(cli)
        return result()

    setup.ask = ask
    initial = setup.status()
    assert initial['provider'] == 'opencode-go'
    assert initial['providers']['opencode-go'] is False
    assert initial['providers']['openai'] is True and initial['providers']['codex'] is True

    upload(setup, provider='opencode-go')
    state = wait(setup)
    assert state['extraction']['state'] == 'error'
    assert 'OPENCODE_GO_API_KEY' in state['extraction']['message']
    profile, _ = resume_profile(result(), RESUME)
    saved = setup.save({'revision': state['revision'], 'profile': profile})
    with pytest.raises(SetupError, match=r'OPENCODE_GO_API_KEY.*https://opencode\.ai/console') as blocked:
        setup.start({'revision': saved['revision']})
    assert blocked.value.status == 400
    assert not calls


def test_inflight_is_deduplicated_and_cannot_race_profile_writes(setup):
    entered, release = threading.Event(), threading.Event()
    calls = []
    def ask(prompt, **kw):
        calls.append(kw)
        entered.set()
        release.wait(5)
        return result()
    setup.ask = ask
    status = upload(setup)
    try:
        assert entered.wait(2)
        assert status['extraction']['state'] == 'running'
        assert setup.extract_resume({'revision': status['revision']})['extraction']['id'] == status['extraction']['id']
        with pytest.raises(SetupError, match='being read'):
            setup.save_draft({'revision': status['revision'], 'profile': {}})
        with pytest.raises(SetupError, match='being read'):
            upload(setup)
        assert LocalSetup(setup.root).status()['extraction']['state'] == 'error'
    finally:
        release.set()
        wait(setup)
    assert len(calls) == 1 and calls[0]['web'] is False and calls[0]['timeout_s'] == 180
    with pytest.raises(SetupError, match='another tab'):
        setup.save_draft({'revision': status['revision'], 'profile': setup.status()['profile_draft']})


def test_new_resume_replaces_draft_but_keeps_reviewed_profile_until_confirmation(setup):
    upload(setup)
    status = wait(setup)
    original = {**status['profile_draft'], 'current_ctc_lpa': 10}
    setup.save({'revision': status['revision'], 'profile': original})
    setup.ask = lambda *a, **kw: result([('full_name', 'New Candidate', 'New Candidate')])
    upload(setup, 'New Candidate\nnew@example.com')
    status = wait(setup)
    assert status['profile']['full_name'] == 'Example Candidate'
    assert status['profile_draft']['full_name'] == 'New Candidate'
    assert 'skills' not in status['profile_draft']
    assert 'current_ctc_lpa' not in status['profile_draft']
    with pytest.raises(SetupError, match='Review your resume'):
        setup.start({'revision': status['revision']})
    with pytest.raises(SetupError, match='phone'):
        setup.save_draft({'revision': status['revision'], 'profile': status['profile_draft']})
    reviewed = {**original, 'full_name': 'New Candidate'}
    reviewed.pop('current_ctc_lpa')
    status = setup.save({'revision': status['revision'], 'profile': reviewed})
    assert status['profile']['full_name'] == 'New Candidate'
    assert 'current_ctc_lpa' not in status['profile']


def test_incomplete_fields_remain_editable_without_invented_defaults(setup):
    setup.ask = lambda *a, **kw: result([('email', 'candidate@example.com', 'candidate@example.com')])
    upload(setup)
    status = wait(setup)
    assert status['extraction']['state'] == 'ready'
    assert 'total_experience_years' not in status['profile_draft']
    assert 'titles' not in status['profile_draft']
    with pytest.raises(SetupError, match='full name'):
        setup.save({'revision': status['revision'], 'profile': status['profile_draft']})


def test_interrupted_extraction_retry_and_manual_fallback(setup):
    upload(setup)
    status = wait(setup)
    data = setup._manifest()
    data['extraction']['state'] = 'running'
    setup._save_manifest(data)
    reopened = LocalSetup(setup.root, ask=setup.ask)
    assert reopened.status()['extraction']['state'] == 'error'
    reopened.extract_resume({'revision': reopened.status()['revision']})
    status = wait(reopened)
    assert status['extraction']['state'] == 'ready'
    # AI failures do not prevent a user from completing a reviewed profile.
    reopened.ask = lambda *a, **kw: 'bad output'
    reopened.extract_resume({'revision': status['revision']})
    failed = wait(reopened)
    saved = reopened.save_draft({'revision': failed['revision'], 'profile': status['profile_draft']})
    assert saved['review_step'] == 'preferences'


def test_close_cancels_resume_reading_without_publishing_draft(setup):
    entered = threading.Event()
    def ask(*a, cancel_event, **kw):
        entered.set()
        cancel_event.wait(3)
        return result()
    setup.ask = ask
    upload(setup)
    assert entered.wait(2)
    setup.close()
    assert not setup.extraction_worker.is_alive()
    assert setup.status()['extraction']['state'] == 'error'
    assert not setup.status()['complete']
    assert 'full_name' not in setup.status()['profile_draft']
