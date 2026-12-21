from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from unittest.mock import Mock

import pytest
from urllib3.exceptions import ProtocolError

from common.ledger import Ledger
from common.models import ApplyStatus, JobPosting, Profile, Settings
from sites_bot import application_brain, cold_email, external as ext


JOB = JobPosting('hirist:74', 'https://www.hirist.tech/j/python-engineer-74', 'Python Engineer', 'Example')
SITE = 'https://boards.greenhouse.io/example/jobs/123'
LossAt = Literal['click', 'receipt', 'verification']


class CareerDriver:
    current_window_handle = 'main'
    window_handles = ['main']

    def __init__(self, loss_at: LossAt, error: type[Exception]) -> None:
        self.loss_at = loss_at
        self.error = error
        self.visits: list[str] = []
        self.sends = 0
        self.verification_shown = False

    def get(self, url: str) -> None:
        self.visits.append(url)
        self.verification_shown = False

    @property
    def current_url(self) -> str:
        if self.verification_shown:
            raise self.error('lost browser connection reading verification URL')
        return self.visits[-1] if self.visits else 'about:blank'

    def click(self) -> None:
        self.sends += 1
        if self.loss_at == 'click':
            raise self.error('lost browser connection awaiting click result')

    def find_element(self, by: str, value: str) -> SimpleNamespace:
        return SimpleNamespace(text='Apply for Python Engineer')

    def find_elements(self, by: str, value: str) -> list[SimpleNamespace]:
        if not self.sends or "[role='alert']" not in value:
            return []
        if self.loss_at == 'receipt':
            raise self.error('lost browser connection reading receipt')
        self.verification_shown = True
        return [SimpleNamespace(text='Verify you are human', is_displayed=lambda: True)]


@pytest.mark.parametrize(('loss_at', 'error'), [
    ('click', ConnectionError),
    ('receipt', TimeoutError),
    ('receipt', ProtocolError),
    ('verification', ConnectionError),
])
def test_careers_pass_holds_transport_loss_after_submit_without_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, loss_at: LossAt, error: type[Exception],
) -> None:
    settings = Settings(data_dir=str(tmp_path / 'inputs'), native_board_only=True, external_apply=True,
                        min_llm_rank_coverage=0, min_score=1)
    profile = Profile(titles=[JOB.title], skills=['Python'])
    ext.native_referral(settings, JOB, profile, url=SITE)
    driver = CareerDriver(loss_at, error)
    fields = [ext.Field(None, 'text', 'Name', True), ext.Field(None, 'email', 'Email', True)]

    monkeypatch.setattr(ext, 'human_pause', lambda *_: None)
    monkeypatch.setattr(ext, 'discover_fields', lambda *_: fields)
    monkeypatch.setattr(cold_email, 'harvest_contacts', lambda *_: None)
    monkeypatch.setattr(application_brain, 'mailbox', lambda *_: '')
    monkeypatch.setattr(ext, 'reveal_form', lambda *_: fields)
    monkeypatch.setattr(ext, 'fill_form', lambda *_, **__: ext.FormOutcome(filled=['Name', 'Email']))
    monkeypatch.setattr(ext, 'find_next', lambda *_: None)
    monkeypatch.setattr(ext, 'find_submit', lambda _: driver)

    client = Mock(available=lambda: False)
    with Ledger(':memory:') as book:
        ranked = ext.ranked_pending_careers(settings, profile, book, client)
        assert [(job.job_id, entry['site']) for job, entry in ranked] == [(JOB.job_id, SITE)]
        policy = ext.CareerPass(ranked, 1, 1, lambda: True)
        counts = ext.retry_pending(driver, settings, profile, None, book, None, False, career_pass=policy)

        assert (counts['tried'], counts['applied'], counts['still waiting']) == (1, 0, 1)
        assert driver.sends == 1
        [held] = ext.pending_company_sites(settings)
        assert held['status'] == ApplyStatus.ERROR
        assert 'Submit was clicked' in held['why']
        assert book.sent_unconfirmed() == {JOB.job_id}
        assert ext.ranked_pending_careers(settings, profile, book, client) == []

        second = CareerDriver(loss_at, error)
        retry = ext.CareerPass([(JOB, held)], 1, 1, lambda: True)
        assert ext.retry_pending(second, settings, profile, None, book, None, False, career_pass=retry)['tried'] == 0
        assert second.visits == []
