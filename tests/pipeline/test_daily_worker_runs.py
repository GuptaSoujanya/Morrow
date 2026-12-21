from collections.abc import Callable
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from common import answers, browser, discovery, guardrails, llm, native_pass
from common.ledger import Ledger
from common.models import ApplyResult, ApplyStatus, JobPosting, LoginResult, Profile, RunSummary, ScoredJob, Settings
from naukri_bot import apply, auth, cli, ranking, sources
from sites_bot import platforms


class Worker:
    def __init__(self, name: str, tmp_path: Path, patch: pytest.MonkeyPatch):
        self.name = name
        self.settings = Settings(db_path=str(tmp_path / 'jobs.db'), data_dir=str(tmp_path),
                                 keywords=['Backend', 'Systems', 'Product'], any_location=True,
                                 apply_delay_min_s=0, apply_delay_max_s=0, max_per_company=1)
        self.profile = Profile(full_name='Private candidate')
        self.jobs: list[JobPosting] = []
        self.ranked: list[str] = []
        self.visited: list[str] = []
        self.search: list[str] = []
        self.prep: Callable[[JobPosting], None] = lambda job: None
        self.remaining = lambda: 5
        self.day = date(2026, 8, 4)
        self.client = SimpleNamespace(available=lambda: True)
        self.driver = SimpleNamespace(window_handles=['test'], quit=lambda: None)
        patch.setattr(browser, 'create_driver', lambda settings: self.driver)
        patch.setattr(auth, 'ensure_logged_in', lambda *args: LoginResult(ok=True))
        patch.setattr(llm, 'build_client', lambda settings: self.client)
        patch.setattr(platforms, 'safe_get', lambda *args: True)
        patch.setattr(platforms, 'still_signed_out', lambda *args: False)
        patch.setattr(platforms, 'PAGE_WAIT_S', 0)
        patch.setattr(sources, 'collect_candidates', lambda driver, settings, terms, location: self.collect(terms))
        patch.setattr(platforms, 'collect', lambda driver, board, terms, *args: self.collect(terms))
        patch.setattr(ranking, 'rank', self.rank)
        patch.setattr(cli, '_upload_tailored_resume', lambda driver, settings, client, job, *args: self.prep(job))
        patch.setattr(platforms, '_resume_for', lambda settings, client, job, *args: self.prep(job))
        patch.setattr(apply, 'apply_to_job', lambda driver, job, profile, engine, settings:
                      self.outcome(job, settings, ApplyStatus.APPLIED, engine))
        patch.setattr(platforms, 'apply_to', lambda driver, board, job, profile, engine, settings, pdf, dry_run:
                      self.outcome(job, settings, platforms.DRY_RUN if dry_run else ApplyStatus.APPLIED_PLATFORM))

    def collect(self, terms: list[str]) -> list[JobPosting]:
        self.search = terms
        return self.jobs

    def populate(self, *ids: str) -> None:
        self.jobs = [JobPosting(i, 'https://example.test/' + i, title=i, company=i) for i in ids]

    def rank(self, profile, candidates, client, settings, source):
        self.ranked.extend(job.job_id for job in candidates)
        return [ScoredJob(job, 95-i, llm_score=90) for i, job in enumerate(self.jobs)]

    def outcome(self, job, settings, status, engine=None):
        assert settings.native_board_only
        if engine is not None:
            assert engine.settings.native_board_only
        self.visited.append(job.job_id)
        if job.job_id == 'redirect' and status != platforms.DRY_RUN:
            status = ApplyStatus.EXTERNAL_SKIPPED
        return ApplyResult(job.job_id, job.url, status, quota_consumed=status == ApplyStatus.APPLIED)

    def run(self, dry_run: bool = False) -> RunSummary:
        self.settings.dry_run = dry_run
        with native_pass.scope(native_pass.NativePass(self.day, True, self.remaining)):
            if self.name == 'naukri':
                return cli.run(self.settings, self.profile, native_only=True)
            with Ledger(self.settings.db_path) as ledger:
                return platforms.run_board(self.driver, platforms.BOARDS[self.name], self.settings, self.profile,
                                           ledger, None, self.client, 5, dry_run, None)


@pytest.fixture(params=['naukri', 'hirist'])
def worker(request, tmp_path, monkeypatch):
    return Worker(request.param, tmp_path, monkeypatch)


@pytest.mark.parametrize('tie', [False, True])
def test_history_filters_before_rank_and_dispatches_score_first(worker, monkeypatch, tie):
    worker.populate('confirmed', 'already', 'uncertain', 'waiting', 'full', 'seen', 'redirect', 'new')
    facts = answers.facts_fingerprint(worker.profile, worker.settings)
    with Ledger(worker.settings.db_path) as ledger:
        for job in worker.jobs[:-2]:
            ledger.record_seen(job)
        for jid, status, detail in [('confirmed', ApplyStatus.APPLIED_PLATFORM, ''),
                                    ('already', ApplyStatus.ALREADY_APPLIED, ''),
                                    ('uncertain', ApplyStatus.ERROR, 'Submit was clicked'),
                                    ('waiting', ApplyStatus.EXTERNAL_MANUAL, 'needs you for: answer')]:
            ledger.record_attempt(ApplyResult(jid, '', status, detail), facts=facts)
        ledger.record_attempt(ApplyResult('other-role', '', ApplyStatus.APPLIED_PLATFORM), company='full')

        def snapshot():
            row, = ledger.runs_between('0000', '9999')
            assert not row['finished_at']
            return row['summary']

        original_guard = guardrails.drop_own_company

        def filter_collected(*args, **kwargs):
            partial = snapshot()
            assert (partial['phase'], partial['fresh'], partial['collected']) == ('collected', 2, 8)
            return original_guard(*args, **kwargs)

        def rank(*args, **kwargs):
            partial = snapshot()
            assert (partial['board'], partial['native_board_only'], partial['dry_run']) == (worker.name, True, False)
            assert (partial['collected'], partial['fresh'], partial['ranked']) == (8, 2, 0)
            assert (partial['already_applied'], partial['held_back'], partial['capped']) == (2, 2, 1)
            ranked = worker.rank(*args, **kwargs)
            if tie:
                ranked[5].score = ranked[7].score
            return ranked

        monkeypatch.setattr(guardrails, 'drop_own_company', filter_collected)
        monkeypatch.setattr(ranking, 'rank', rank)
        partials = []
        worker.settings.tailor_resume = True
        worker.prep = lambda job: partials.append(snapshot())
        summary = worker.run()
        record, = ledger.runs_between('0000', '9999')

    assert record['finished_at']
    assert worker.search == discovery.search_order(worker.settings.keywords, worker.name, worker.day, True)
    assert worker.ranked == ['redirect', 'new', 'seen']
    assert worker.visited == (['redirect', 'new', 'seen'] if tie else ['seen', 'redirect', 'new'])
    assert [(p['eligible'], p['attempted'], p['applied'], p['skipped_external']) for p in partials] == [
        (3, 0, 0, 0), (3, 1, 0, 1) if tie else (3, 1, 1, 0), (3, 2, 1, 1)]
    assert (summary.ranked, summary.not_ranked, summary.attempted, summary.applied) == (3, 0, 3, 2)
    assert not {'results', 'profile', 'facts', 'keywords'} & record['summary'].keys()


@pytest.mark.parametrize('expiry', ['during-prep', 'after-outcome', 'unreadable'])
def test_grant_expiry_stops_before_next_dispatch(worker, expiry):
    worker.populate('first', 'second', 'third')
    worker.settings.tailor_resume = True
    prepared = []
    worker.prep = lambda job: prepared.append(job.job_id)

    def remaining():
        if expiry == 'after-outcome' and worker.visited:
            return 0
        if 'second' in prepared:
            if expiry == 'unreadable':
                raise OSError('unavailable')
            return 0
        return 5

    worker.remaining = remaining
    if expiry == 'unreadable':
        with pytest.raises(RuntimeError, match='daily application budget'):
            worker.run()
    else:
        assert worker.run().attempted == 1
    assert prepared == (['first'] if expiry == 'after-outcome' else ['first', 'second'])
    assert worker.visited == ['first']
    with Ledger(worker.settings.db_path) as ledger:
        record, = ledger.runs_between('0000', '9999')
        assert record['finished_at']
        assert record['summary']['attempted'] == record['summary']['applied'] == 1
        assert ledger.attempt_count('first') == 1
        assert ledger.attempt_count('second') == ledger.attempt_count('third') == 0
    assert record['summary'].get('failed_stage') == ('native_budget' if expiry == 'unreadable' else None)


def test_history_changed_during_preparation_prevents_send(worker):
    worker.populate('confirmed', 'uncertain', 'waiting')
    worker.settings.tailor_resume = True
    facts = answers.facts_fingerprint(worker.profile, worker.settings)
    statuses = {'confirmed': ApplyStatus.ALREADY_APPLIED, 'uncertain': ApplyStatus.NAUKRI_APPLY_UNCONFIRMED,
                'waiting': ApplyStatus.EXTERNAL_MANUAL}

    def prepare(job):
        with Ledger(worker.settings.db_path) as ledger:
            ledger.record_attempt(ApplyResult(job.job_id, job.url, statuses[job.job_id], 'needs you for: field'), facts=facts)

    worker.prep = prepare
    summary = worker.run()
    assert worker.visited == []
    assert (summary.already_applied, summary.held_back, summary.attempted) == (1, 2, 0)


def test_empty_ranked_pool_is_not_a_model_failure(worker, monkeypatch):
    worker.populate('not-rankable')
    monkeypatch.setattr(ranking, 'rank', lambda *args, **kwargs: [])
    summary = worker.run()
    assert (summary.not_ranked, summary.attempted, summary.ranking_coverage_blocked) == (1, 0, False)


def test_manual_answer_change_releases_job_and_preview_uses_no_grant(worker):
    worker.populate('waiting')
    worker.remaining = lambda: pytest.fail('preview requested a live grant')
    facts = answers.facts_fingerprint(worker.profile, worker.settings)
    with Ledger(worker.settings.db_path) as ledger:
        ledger.record_attempt(ApplyResult('waiting', '', ApplyStatus.EXTERNAL_MANUAL, 'needs you for: Notice period?'), facts=facts)
        held = worker.run(dry_run=True)
        assert worker.ranked == [] and not held.ranking_coverage_blocked
        Path(answers.answers_file_path(worker.settings)).write_text('Q: Notice period?\nA: 7 days\n')
        worker.run(dry_run=True)
        preview = ledger.runs_between('0000', '9999')[-1]['summary']
        assert ledger.attempt_count('waiting') == 1
    assert worker.ranked == ['waiting']
    assert worker.visited == ([] if worker.name == 'naukri' else ['waiting'])
    assert (preview['dry_run'], preview['eligible'], preview['attempted'], preview['applied']) == (True, 1, 0, 0)


def test_naukri_only_releases_the_question_with_verified_skill_years(tmp_path, monkeypatch):
    worker = Worker('naukri', tmp_path, monkeypatch)
    worker.populate('python', 'rust')
    facts = answers.facts_fingerprint(worker.profile, worker.settings)
    with Ledger(worker.settings.db_path) as ledger:
        for job in worker.jobs:
            question = f'How many years of experience do you have in {job.title}?'
            ledger.record_attempt(ApplyResult(job.job_id, '', ApplyStatus.ABSTAINED, question), facts=facts)
    worker.profile.skill_years = {'Python': 0}
    summary = worker.run()
    assert worker.ranked == worker.visited == ['python']
    assert summary.held_back == 1
